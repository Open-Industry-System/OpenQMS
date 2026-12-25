import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.core.deps import get_request_scope
from app.core.factory_scope import ProductLineScope
from app.graph.jsonb_repository import JSONBRepository
from app.graph.neo4j_repository import Neo4jRepository
from app.main import app
from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine


@pytest.fixture
def graph():
    return {
        "nodes": [
            {"id": "m", "name": "失效", "type": "FailureMode"},
            {"id": "e", "name": "影响", "type": "FailureEffect", "severity": 4},
            {"id": "c", "name": "起因", "type": "FailureCause", "occurrence": 6},
            {"id": "d", "name": "控制", "type": "DetectionControl", "detection": 5},
        ],
        "edges": [
            {"type": "EFFECT_OF", "source": "m", "target": "e"},
            {"type": "CAUSE_OF", "source": "c", "target": "m"},
            {"type": "DETECTED_BY", "source": "c", "target": "d"},
        ],
    }


async def analyze(graph, start, field, value, kind="PFMEA", change="attribute"):
    repo = JSONBRepository(None)
    repo._get_fmea = AsyncMock(return_value=SimpleNamespace(graph_data=graph, fmea_type=kind))
    return await repo.analyze_change_impact(uuid.uuid4(), start, change, field, value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "field", "value", "direction", "path"), [
    ("e", "severity", "9", "upstream", ["影响", "失效"]),
    ("c", "occurrence", "9", "downstream", ["起因", "失效"]),
    ("d", "detection", "9", "upstream", ["控制", "起因", "失效"]),
])
async def test_rating_change_reaches_mode(graph, start, field, value, direction, path):
    if field == "detection":
        graph["nodes"][1]["severity"] = 9
        graph["nodes"][2]["occurrence"] = 3
    result = await analyze(graph, start, field, value)
    assert result.summary.failure_modes_affected == 1
    mode, = [node for node in result.affected_nodes if node.node_id == "m"]
    assert (mode.path, mode.hop_distance, mode.impact_type) == (path, len(path) - 1, direction)
    assert mode.risk_change["old_ap"] == "M"
    assert mode.risk_change["new_ap"] == "H"
    assert result.summary.ap_upgraded_count == 1


@pytest.mark.asyncio
async def test_impact_report_persists_score_and_audit(db, admin_client, admin_user, default_factory, graph):
    line = ProductLine(code="T" + uuid.uuid4().hex[:10], name="影响分析", factory_id=default_factory.id)
    db.add(line)
    await db.flush()
    doc = FMEADocument(fmea_id=uuid.uuid4(), document_no="F-" + uuid.uuid4().hex[:10],
                       title="影响分析", fmea_type="PFMEA", product_line_code=line.code,
                       factory_id=line.factory_id, created_by=admin_user.user_id, status="draft", graph_data=graph)
    db.add(doc)
    await db.flush()
    request = {
        "fmea_id": str(doc.fmea_id), "node_id": "e", "node_type": "FailureEffect", "node_name": "影响",
        "change_type": "attribute", "field_name": "severity", "new_value": "9",
    }
    response = await admin_client.post("/api/change-impact/analyze", json=request)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["impact_score"] == 5
    stored = await admin_client.get("/api/change-impact/" + report["id"])
    assert stored.json() == report
    history = await admin_client.get(f"/api/change-impact/fmea/{doc.fmea_id}")
    assert history.json()["items"] == [report]
    listing = await admin_client.get("/api/change-impact", params={"product_line_code": line.code})
    assert listing.json()["items"] == [report]
    audit = await db.scalar(select(AuditLog).where(AuditLog.record_id == uuid.UUID(report["id"])))
    assert audit.action == "ANALYZE" and audit.changed_fields["impact_score"] == 5
    assert audit.factory_id == default_factory.id
    await db.refresh(doc)
    assert doc.graph_data == graph

    scope = app.dependency_overrides[get_request_scope]()
    # Hide out-of-scope objects, including reports whose parent is no longer visible.
    scope.pl_scope = ProductLineScope(mode="EXPLICIT", codes=["other"])
    assert (await admin_client.post("/api/change-impact/analyze", json=request)).status_code == 404
    assert (await admin_client.get("/api/change-impact/" + report["id"])).status_code == 404
    assert (await admin_client.get(f"/api/change-impact/fmea/{doc.fmea_id}")).status_code == 404
    scope.pl_scope = ProductLineScope(mode="ALL", codes=None)
    scope.effective_factory_id = None
    scope.factory_scope.accessible_factory_ids = [uuid.uuid4()]
    assert (await admin_client.post("/api/change-impact/analyze", json=request)).status_code == 404
    assert (await admin_client.get("/api/change-impact/" + report["id"])).status_code == 404
    assert (await admin_client.get("/api/change-impact")).json()["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["PFMEA", "DFMEA"])
async def test_shared_effect_deduplicates_modes_and_respects_other_effects(graph, kind):
    graph["nodes"] += [
        {"id": "m2", "type": "FailureMode"},
        {"id": "other", "type": "FailureEffect", "severity": 10},
        {"id": "unrelated", "type": "FailureMode"},
    ]
    graph["edges"] += [
        graph["edges"][0],
        {"type": "EFFECT_OF", "source": "m2", "target": "e"},
        {"type": "EFFECT_OF", "source": "m2", "target": "other"},
        {"type": "CAUSE_OF", "source": "c", "target": "m2"},
        {"type": "CAUSE_OF", "source": "c", "target": "unrelated"},
    ]
    result = await analyze(graph, "e", "severity", "9", kind)
    modes = {n.node_id: n.risk_change for n in result.affected_nodes if n.node_type == "FailureMode"}
    assert result.summary.failure_modes_affected == 2
    assert result.summary.ap_upgraded_count == 1
    assert set(modes) == {"m", "m2"}
    assert modes["m"]["old_ap"] == "M" and modes["m"]["new_ap"] == "H"
    assert modes["m2"]["old_ap"] == modes["m2"]["new_ap"] == "H"


@pytest.mark.asyncio
async def test_shared_control_uses_shortest_path_and_only_the_effective_control(graph):
    graph["nodes"] += [
        {"id": "m2", "type": "FailureMode"},
        {"id": "c2", "type": "FailureCause", "occurrence": 3},
        {"id": "first", "type": "DetectionControl", "detection": 5},
    ]
    graph["nodes"][1]["severity"] = 9
    graph["nodes"][2]["occurrence"] = 3
    graph["edges"] += [
        {"type": "DETECTED_BY", "source": "m", "target": "d"},
        {"type": "CAUSE_OF", "source": "c2", "target": "m2"},
        {"type": "EFFECT_OF", "source": "m2", "target": "e"},
        {"type": "DETECTED_BY", "source": "c2", "target": "first"},
        {"type": "DETECTED_BY", "source": "c2", "target": "d"},
    ]
    result = await analyze(graph, "d", "detection", "8")
    nodes = {n.node_id: n for n in result.affected_nodes}
    assert nodes["m"].path == ["控制", "失效"]
    assert nodes["m"].risk_change["new_ap"] == "H"
    assert nodes["m2"].risk_change["new_ap"] == "M"
    assert result.summary.failure_modes_affected == 2
    assert result.summary.ap_upgraded_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "bad", "11", "0"])
async def test_invalid_proposal_reports_impact_without_inventing_priority(graph, value):
    result = await analyze(graph, "e", "severity", value)
    assert result.affected_nodes[0].risk_change["needs_reassessment"]
    assert result.summary.ap_upgraded_count == 0


@pytest.mark.asyncio
async def test_unconfirmed_pfmea_effect_does_not_reuse_scalar_severity(graph):
    graph["nodes"][1]["effect_assessments"] = {"plant": {"status": "pending_verification"}}
    result = await analyze(graph, "e", "severity", "9")
    assert result.affected_nodes[0].risk_change["needs_reassessment"]
    assert result.summary.ap_upgraded_count == 0


@pytest.mark.asyncio
async def test_structural_and_metadata_changes_do_not_gain_reverse_paths(graph):
    for field in ("name", "description"):
        assert not (await analyze(graph, "m", field, "更新")).affected_nodes
    assert not (await analyze(graph, "missing", "severity", "9")).affected_nodes
    result = await analyze(graph, "m", None, None, change="structural")
    assert [n.node_id for n in result.affected_nodes] == ["e"]


@pytest.mark.asyncio
async def test_design_change_stops_at_five_hops_and_excludes_cycle_start(graph):
    graph["nodes"] += [{"id": str(i), "type": "Component"} for i in range(5)]
    graph["edges"] += [
        {"source": str(i), "target": str((i + 1) % 5), "type": "HAS_CHILD"} for i in range(5)
    ] + [{"source": "4", "target": "m", "type": "HAS_FAILURE_MODE"}]
    result = await analyze(graph, "0", "design_parameter", "尺寸")
    assert [n.node_id for n in result.affected_nodes] == ["1", "2", "3", "4", "m"]
    assert result.affected_nodes[-1].risk_change["needs_reassessment"]
    assert result.summary.max_hop_distance == 5


@pytest.mark.asyncio
async def test_projection_uses_resolved_severity_and_skips_label_changes(graph):
    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    repo = Neo4jRepository(driver)
    fid = uuid.uuid4()
    assert not (await repo.analyze_change_impact(fid, "e", "attribute", "name", "改名")).affected_nodes
    session.run.assert_not_called()

    nodes = [dict(node, risk_severity=None) for node in graph["nodes"]]
    nodes[1].update(severity=10, severity_plant=3, severity_customer=10, severity_user=4, risk_severity=4)
    session.run.return_value.single.return_value = {"kind": "PFMEA", "nodes": nodes, "edges": graph["edges"]}
    result = await repo.analyze_change_impact(fid, "e", "attribute", "severity", "9")
    assert result == await analyze(graph, "e", "severity", "9")
    assert result.summary.ap_upgraded_count == 1
