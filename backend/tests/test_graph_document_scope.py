"""Graph readers, impact history and CP validation share live document boundaries."""
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, update

from app.core.deps import get_request_scope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.graph.neo4j_repository import Neo4jRepository
from app.main import app
from app.models.change_impact import ChangeImpactAnalysis
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.cp_validation import CPValidationFinding, CPValidationRun
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.role import RolePermission
from tests.conftest import _scope_for

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def documents(admin_client, db, admin_user, default_factory):
    other = Factory(code="GRAPH-B", name="Other")
    db.add(other)
    await db.flush()
    docs = []
    for line, factory in [("GRAPH-1", default_factory), ("GRAPH-2", default_factory), ("GRAPH-3", other)]:
        db.add(ProductLine(code=line, name=line, factory_id=factory.id))
        doc = FMEADocument(
            document_no=f"GRAPH-{uuid.uuid4().hex}", title=line, status="approved",
            product_line_code=line, factory_id=factory.id, created_by=admin_user.user_id,
            graph_data={"nodes": [{"id": "fm", "type": "FailureMode", "name": "fault"}], "edges": []},
        )
        db.add(doc)
        docs.append(doc)
    await db.flush()
    scope = _scope_for(admin_user, default_factory, [default_factory.id], "EXPLICIT", ["GRAPH-1", "GRAPH-3"])
    scope.effective_factory_id = None
    app.dependency_overrides[get_request_scope] = lambda: scope
    return scope, docs


async def test_global_search_and_stats_intersect_scope(admin_client, db, documents):
    scope, docs = documents
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == scope.user.role_id, RolePermission.module == "knowledge_graph",
    ).values(permission_level=5))
    search = {"node_type": "FailureMode", "query_text": "fault", "scope": "global"}

    async def check(expected):
        response = await admin_client.post("/api/graph/similar-nodes", json=search)
        assert response.status_code == 200, response.text
        assert {x["product_line_code"] for x in response.json()["matches"]} == expected
        stats = await admin_client.get("/api/graph/global-stats")
        assert stats.status_code == 200, stats.text
        assert stats.json()["total_fmeas"] == stats.json()["total_nodes"] == len(expected)

    await check({"GRAPH-1"})
    for path in ("stats?product_line_code=GRAPH-3", "similar?product_line_code=GRAPH-3&node_type=FailureMode&name_keyword=fault"):
        assert (await admin_client.get(f"/api/graph/{path}")).status_code == 403
    scope.factory_scope = FactoryScope([docs[0].factory_id, docs[2].factory_id], docs[0].factory_id)
    await check({"GRAPH-1", "GRAPH-3"})
    scope.effective_factory_id = docs[2].factory_id
    await check({"GRAPH-3"})
    scope.pl_scope = ProductLineScope("NONE", [])
    await check(set())
    scope.effective_factory_id = None
    scope.pl_scope = ProductLineScope("ALL", None)
    scope.factory_scope = FactoryScope([], None)
    await check(set())


async def test_neo4j_scopes_every_aggregate_and_approved_match(db, documents):
    _, docs = documents
    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    session.run = AsyncMock()
    session.run.return_value.data.return_value = []
    repo = Neo4jRepository(driver, db)
    await repo.get_global_stats(["GRAPH-1"])
    await repo.find_similar_nodes_advanced("FailureMode", "fault", ["GRAPH-1"])
    assert session.run.await_count == 4
    for call in session.run.await_args_list:
        assert "IN $codes" in str(call.args[0]) and "$visible[" in str(call.args[0])
        assert call.kwargs["codes"] == ["GRAPH-1"]
        assert call.kwargs["visible"] == {str(docs[0].fmea_id): "GRAPH-1"}
    session.run.reset_mock()
    assert await repo.find_similar_nodes_advanced("FailureMode", "fault", []) == []
    session.run.assert_not_called()
    stats = await repo.get_global_stats([])
    assert stats["total_nodes"] == stats["total_fmeas"] == 0
    assert all(call.kwargs["codes"] == [] for call in session.run.await_args_list)


@pytest.mark.parametrize("direction", ["impact", "cause"])
async def test_chain_requires_access_to_parent(admin_client, documents, direction):
    _, docs = documents
    for doc, expected in zip(docs, [200, 404, 404], strict=True):
        resp = await admin_client.get(f"/api/graph/fmea/{doc.fmea_id}/{direction}/fm")
        assert resp.status_code == expected, resp.text
        if expected == 200:
            assert resp.json()["nodes"][0]["name"] == "fault"


async def test_change_impact_checks_live_and_recorded_scope(admin_client, db, documents):
    scope, (own, sibling, foreign) = documents
    payload = {"node_id": "fm", "node_type": "FailureMode", "node_name": "fault",
               "change_type": "attribute", "field_name": "name", "new_value": "new"}
    for doc in (sibling, foreign):
        resp = await admin_client.post("/api/change-impact/analyze", json={**payload, "fmea_id": str(doc.fmea_id)})
        assert resp.status_code == 404
        assert (await admin_client.get(f"/api/change-impact/fmea/{doc.fmea_id}")).status_code == 404
    assert await db.scalar(select(func.count()).select_from(ChangeImpactAnalysis)) == 0
    resp = await admin_client.post("/api/change-impact/analyze", json={**payload, "fmea_id": str(own.fmea_id)})
    assert resp.status_code == 200, resp.text
    detail = f"/api/change-impact/{resp.json()['id']}"
    history = f"/api/change-impact/fmea/{own.fmea_id}"
    assert (await admin_client.get(detail)).json()["old_value"] == "fault"
    assert (await admin_client.get(history)).json()["total"] == 1
    assert (await admin_client.get("/api/change-impact")).json()["total"] == 1
    own.product_line_code = sibling.product_line_code
    await db.flush()
    assert (await admin_client.get(detail)).status_code == 404
    assert (await admin_client.get(history)).status_code == 404
    assert (await admin_client.get("/api/change-impact")).json()["total"] == 0
    scope.pl_scope = ProductLineScope("EXPLICIT", ["GRAPH-2"])
    assert (await admin_client.get(history)).json()["total"] == 0
    assert (await admin_client.get(detail)).status_code == 404


async def test_cp_validation_parent_covers_every_read_and_write(admin_client, db, documents):
    scope, (own, sibling, _) = documents
    cp = ControlPlan(document_no=f"CP-{uuid.uuid4().hex}", title="plan",
                     factory_id=own.factory_id, product_line_code=own.product_line_code)
    db.add(cp)
    await db.flush()
    db.add(ControlPlanItem(cp_id=cp.cp_id, factory_id=cp.factory_id, step_no="10", control_method=""))
    await db.flush()
    base = f"/api/control-plans/{cp.cp_id}"
    run = await admin_client.post(f"{base}/validate")
    assert run.status_code == 200, run.text
    results = (await admin_client.get(f"{base}/validation-results")).json()["items"]
    finding_id = results[0]["finding_id"]
    endpoint = f"/api/validation-results/{finding_id}"
    for action in ("reject", "reopen", "resolve", "reopen"):
        assert (await admin_client.post(f"{endpoint}/{action}")).status_code == 200
    batch = "/api/control-plans/validation-summaries"
    req = {"cp_ids": [str(cp.cp_id)]}
    assert str(cp.cp_id) in (await admin_client.post(batch, json=req)).json()["summaries"]
    scope.pl_scope = ProductLineScope("EXPLICIT", [sibling.product_line_code])
    for suffix in ("validation-results", "validation-summary", "validation-runs"):
        assert (await admin_client.get(f"{base}/{suffix}")).status_code == 404
    assert (await admin_client.post(batch, json=req)).json()["summaries"] == {}
    assert (await admin_client.post(f"{base}/validate")).status_code == 404
    for action in ("resolve", "reject", "reopen"):
        assert (await admin_client.post(f"{endpoint}/{action}")).status_code == 404
    finding = await db.get(CPValidationFinding, uuid.UUID(finding_id), populate_existing=True)
    assert finding.status == "open" and finding.resolved_by is None
    assert await db.scalar(select(func.count()).select_from(CPValidationRun).where(CPValidationRun.cp_id == cp.cp_id)) == 1


@pytest.mark.parametrize("backend", ["jsonb", "neo4j"])
async def test_graph_sources_checked_before_repository_after_role_revocation(
    admin_client, db, documents, monkeypatch, backend,
):
    from app.config import settings
    from app.graph.deps import get_graph_repository

    scope, docs = documents
    monkeypatch.setattr(settings, "GRAPH_REPOSITORY", backend)
    line = docs[0].product_line_code
    query = {"node_type": "FailureMode", "query_text": "fault", "product_line_code": line}

    async def set_level(module, value):
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == scope.user.role_id, RolePermission.module == module,
        ).values(permission_level=value))

    if backend == "jsonb":
        assert (await admin_client.post("/api/graph/similar-nodes", json=query)).status_code == 200
    await set_level("fmea", 0)

    async def forbidden_repo():
        pytest.fail("repository must not be selected without FMEA VIEW")

    app.dependency_overrides[get_graph_repository] = forbidden_repo
    try:
        for kg in (0, 1, 5):
            await set_level("knowledge_graph", kg)
            assert (await admin_client.post("/api/graph/similar-nodes", json=query)).status_code == 403
            for name in ["similar?node_type=FailureMode&name_keyword=fault&product_line_code=" + line,
                         "stats?product_line_code=" + line, "global-stats"]:
                assert (await admin_client.get("/api/graph/" + name)).status_code == 403
            for state in ("draft", "rework", "approved"):
                docs[0].status = state
                await db.flush()
                for direction in ("impact", "cause"):
                    url = f"/api/graph/fmea/{docs[0].fmea_id}/{direction}/fm"
                    assert (await admin_client.get(url)).status_code == 403
    finally:
        app.dependency_overrides.pop(get_graph_repository, None)


@pytest.mark.parametrize("direction", ["impact", "cause"])
async def test_chain_shares_similarity_admission_and_deadline(admin_client, documents, direction, monkeypatch):
    import asyncio
    from app.graph import similarity
    from app.graph.jsonb_repository import JSONBRepository

    _, docs = documents
    prefix = uuid.uuid4().hex
    original = similarity.login_key
    monkeypatch.setattr(similarity, "login_key", lambda key: original(prefix + key))
    monkeypatch.setattr(similarity, "USER_RATE", 1)
    monkeypatch.setattr(similarity, "QUERY_SECONDS", 0.1)

    async def delayed(*args):
        await asyncio.sleep(0.5)
        return {"nodes": [], "edges": []}

    monkeypatch.setattr(JSONBRepository, f"get_{direction}_chain", delayed)
    path = f"/api/graph/fmea/{docs[0].fmea_id}/{direction}/fm"
    assert (await admin_client.get(path)).status_code == 503
    retry = await admin_client.get(path)
    assert retry.status_code == 429 and retry.headers["Retry-After"] == "60"
