# backend/tests/test_capa_recommendation.py
import uuid
import pytest
from app.models.capa import CAPAEightD
from app.services.agent import provider_adapter
from app.services.capa_recommendation_service import (
    get_d4_recommendations,
    get_d5_recommendations,
)


@pytest.fixture
def sample_graph():
    """FMEA graph with FailureMode, FailureCause, PreventionControl, DetectionControl."""
    fm_id = str(uuid.uuid4())
    cause_id = str(uuid.uuid4())
    prev_ctrl_id = str(uuid.uuid4())
    det_ctrl_id = str(uuid.uuid4())
    det_fm_ctrl_id = str(uuid.uuid4())
    func_id = str(uuid.uuid4())

    return {
        "nodes": [
            {"id": func_id, "type": "ProcessStepFunction", "name": "Welding function"},
            {"id": fm_id, "type": "FailureMode", "name": "Cold weld joint", "ap": "H"},
            {"id": cause_id, "type": "FailureCause", "name": "Welding parameter drift"},
            {"id": prev_ctrl_id, "type": "PreventionControl", "name": "Welding parameter monitoring"},
            {"id": det_ctrl_id, "type": "DetectionControl", "name": "AOIoptical inspection"},
            {"id": det_fm_ctrl_id, "type": "DetectionControl", "name": "X-Rayinspection"},
        ],
        "edges": [
            {"source": func_id, "target": fm_id, "type": "HAS_FAILURE_MODE"},
            {"source": cause_id, "target": fm_id, "type": "CAUSE_OF"},
            {"source": cause_id, "target": prev_ctrl_id, "type": "PREVENTED_BY"},
            {"source": cause_id, "target": det_ctrl_id, "type": "DETECTED_BY"},
            {"source": fm_id, "target": det_fm_ctrl_id, "type": "DETECTED_BY"},
        ],
    }


def _make_fmea_doc(fmea_id=None, graph=None, doc_no="PFMEA-2026-001"):
    return {
        "fmea_id": fmea_id or uuid.uuid4(),
        "document_no": doc_no,
        "graph_data": graph,
    }


# --- D4 Tests ---

def test_d4_linked_match_with_node_id(sample_graph):
    """CAPA with fmea_ref_id + fmea_node_id (FailureMode) returns linked FailureCause."""
    fmea_id = uuid.uuid4()
    fm_id = sample_graph["nodes"][1]["id"]
    capa_data = {
        "d2_description": "Cold weld joint; welding parameter drift",
        "d3_interim": "",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": fm_id,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    results = get_d4_recommendations(capa_data, fmea_docs)

    assert len(results) >= 1
    assert results[0]["failure_cause_name"] == "Welding parameter drift"
    assert results[0]["match_source"] == "linked"


def test_d4_linked_match_without_node_id(sample_graph):
    """CAPA with fmea_ref_id but no fmea_node_id searches by D2 keywords."""
    fmea_id = uuid.uuid4()
    capa_data = {
        "d2_description": "Welding parameter drift",
        "d3_interim": "",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    results = get_d4_recommendations(capa_data, fmea_docs)

    assert len(results) >= 1
    found_names = [r["failure_cause_name"] for r in results]
    assert "Welding parameter drift" in found_names


def test_d4_keyword_match_across_fmeas(sample_graph):
    """No linked FMEA — matches by keyword across all FMEAs."""
    capa_data = {
        "d2_description": "Welding parameter drift; cold weld joint",
        "d3_interim": "",
        "fmea_ref_id": None,
        "fmea_node_id": None,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(graph=sample_graph)]

    results = get_d4_recommendations(capa_data, fmea_docs)

    assert len(results) >= 1
    assert results[0]["match_source"] == "keyword"


def test_d4_empty_description_returns_empty():
    """Empty D2 description returns no recommendations."""
    capa_data = {
        "d2_description": "",
        "d3_interim": "",
        "fmea_ref_id": None,
        "fmea_node_id": None,
        "product_line_code": "DC-DC-100",
    }
    results = get_d4_recommendations(capa_data, [])
    assert results == []


def test_d4_no_match_returns_rule_fallback():
    """No FMEA match falls back to rule engine."""
    capa_data = {
        "d2_description": "Product seal failure",
        "d3_interim": "",
        "fmea_ref_id": None,
        "fmea_node_id": None,
        "product_line_code": "DC-DC-100",
    }
    results = get_d4_recommendations(capa_data, [])
    assert len(results) >= 1
    assert results[0]["match_source"] == "rule"


# --- D5 Tests ---

def test_d5_existing_controls_three_paths(sample_graph):
    """D5 finds PreventionControl, cause-level DetectionControl, and FM-level DetectionControl."""
    fmea_id = uuid.uuid4()
    capa_data = {
        "d4_root_cause": "Welding parameter drift",
        "d2_description": "Cold weld joint",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": sample_graph["nodes"][1]["id"],
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    result = get_d5_recommendations(capa_data, fmea_docs)

    controls = result["existing_controls"]
    assert len(controls) >= 3

    ctrl_types = {(c["control_node_id"], c["control_type"]) for c in controls}
    prevention = [c for c in controls if c["control_type"] == "prevention"]
    detection = [c for c in controls if c["control_type"] == "detection"]
    assert len(prevention) >= 1
    assert len(detection) >= 2  # cause-level + FM-level


def test_d5_general_suggestions(sample_graph):
    """D5 returns rule engine general suggestions."""
    fmea_id = uuid.uuid4()
    capa_data = {
        "d4_root_cause": "Welding parameter drift",
        "d2_description": "Cold weld joint",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": sample_graph["nodes"][1]["id"],
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    result = get_d5_recommendations(capa_data, fmea_docs)

    assert len(result["general_suggestions"]) >= 1
    # Verify "detection" category" mapping
    for s in result["general_suggestions"]:
        assert s["category"] in ("preventive", "detection")


def test_d5_empty_root_cause_falls_back_to_d2(sample_graph):
    """Empty D4 text falls back to D2 keywords for matching."""
    fmea_id = uuid.uuid4()
    capa_data = {
        "d4_root_cause": "",
        "d2_description": "Welding parameter drift",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": sample_graph["nodes"][1]["id"],
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    result = get_d5_recommendations(capa_data, fmea_docs)

    assert len(result["existing_controls"]) >= 1


def test_d5_cause_level_detection_control(sample_graph):
    """FailureCause --DETECTED_BY--> DetectionControl is found."""
    fmea_id = uuid.uuid4()
    capa_data = {
        "d4_root_cause": "Welding parameter drift",
        "d2_description": "Cold weld joint",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": sample_graph["nodes"][1]["id"],
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, sample_graph)]

    result = get_d5_recommendations(capa_data, fmea_docs)

    cause_det = [c for c in result["existing_controls"]
                 if c["control_type"] == "detection" and "cause level" in c.get("match_reason", "")]
    assert len(cause_det) >= 1
    assert cause_det[0]["control_name"] == "AOIoptical inspection"


def test_d5_fm_level_detection_without_cause():
    """D2/D4 hits FailureMode name but no FailureCause — still returns FM-level detection control."""
    import uuid as _uuid
    fm_id = str(_uuid.uuid4())
    det_ctrl_id = str(_uuid.uuid4())
    func_id = str(_uuid.uuid4())

    graph = {
        "nodes": [
            {"id": func_id, "type": "ProcessStepFunction", "name": "Sealing function"},
            {"id": fm_id, "type": "FailureMode", "name": "Seal failure"},
            {"id": det_ctrl_id, "type": "DetectionControl", "name": "Leak tightness test"},
        ],
        "edges": [
            {"source": func_id, "target": fm_id, "type": "HAS_FAILURE_MODE"},
            {"source": fm_id, "target": det_ctrl_id, "type": "DETECTED_BY"},
        ],
    }
    fmea_id = _uuid.uuid4()
    capa_data = {
        "d4_root_cause": "Seal failure",
        "d2_description": "Seal failure",
        "fmea_ref_id": fmea_id,
        "fmea_node_id": fm_id,
        "product_line_code": "DC-DC-100",
    }
    fmea_docs = [_make_fmea_doc(fmea_id, graph)]

    result = get_d5_recommendations(capa_data, fmea_docs)

    assert len(result["existing_controls"]) >= 1
    det = [c for c in result["existing_controls"] if c["control_type"] == "detection"]
    assert len(det) >= 1
    assert det[0]["control_name"] == "Leak tightness test"
    assert det[0]["failure_cause_node_id"] is None


@pytest.mark.asyncio
async def test_d4_route_passes_audit_ctx_and_commits(
    admin_client, db, default_factory, admin_user, monkeypatch
):
    """D4 route resolves pc via build_client, passes user/report_id/factory_id/
    tenant_schema to pipeline.recommend, and awaits db.commit()."""
    import app.api.capa as capa_api

    captured = {}

    class _FakePipeline:
        def __init__(self, db_arg, pc, embedding_provider, llm_timeout=None):
            captured["pc"] = pc
        async def recommend(self, context, *, user, report_id, factory_id, tenant_schema):
            captured["recommend_kwargs"] = {
                "user": user, "report_id": report_id,
                "factory_id": factory_id, "tenant_schema": tenant_schema,
            }
            from app.services.recommendation_types import RecommendationResult
            return RecommendationResult(items=[])

    monkeypatch.setattr(capa_api, "HybridRecommendationPipeline", _FakePipeline)

    class _PC:
        model = "test-model"
    async def _ok_client(db_arg):
        return _PC()
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)

    real_commit = db.commit
    commit_calls = []
    async def _spy_commit():
        commit_calls.append(True)
        await real_commit()
    monkeypatch.setattr(db, "commit", _spy_commit)

    capa = CAPAEightD(report_id=uuid.uuid4(), document_no="8D-2026-901", title="t",
                      factory_id=default_factory.id, product_line_code="DC-DC-100",
                      status="D2_DESCRIPTION")
    db.add(capa)
    await db.commit()
    commit_calls.clear()  # only count commits made by the route under test

    # Ensure app state attributes that lifespan normally sets exist.
    from app.main import app
    app.state.embedding_provider = None

    resp = await admin_client.get(f"/api/capa/{capa.report_id}/d4-fmea-recommendations")
    assert resp.status_code == 200, resp.text
    assert captured["recommend_kwargs"]["tenant_schema"] == "public"
    assert captured["recommend_kwargs"]["factory_id"] == default_factory.id
    assert captured["pc"] is not None
    assert len(commit_calls) >= 1, "route must await db.commit() (audit row depends on it)"


@pytest.mark.asyncio
async def test_d5_route_passes_audit_ctx_and_commits(
    admin_client, db, default_factory, admin_user, monkeypatch
):
    """D5 route resolves pc via build_client, passes user/report_id/factory_id/
    tenant_schema to pipeline.recommend, and awaits db.commit()."""
    import app.api.capa as capa_api

    captured = {}

    class _FakePipeline:
        def __init__(self, db_arg, pc, embedding_provider, llm_timeout=None):
            captured["pc"] = pc
        async def recommend(self, context, *, user, report_id, factory_id, tenant_schema):
            captured["recommend_kwargs"] = {
                "user": user, "report_id": report_id,
                "factory_id": factory_id, "tenant_schema": tenant_schema,
            }
            from app.services.recommendation_types import RecommendationResult
            return RecommendationResult(items=[])

    monkeypatch.setattr(capa_api, "HybridRecommendationPipeline", _FakePipeline)

    class _PC:
        model = "test-model"
    async def _ok_client(db_arg):
        return _PC()
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)

    real_commit = db.commit
    commit_calls = []
    async def _spy_commit():
        commit_calls.append(True)
        await real_commit()
    monkeypatch.setattr(db, "commit", _spy_commit)

    capa = CAPAEightD(report_id=uuid.uuid4(), document_no="8D-2026-902", title="t",
                      factory_id=default_factory.id, product_line_code="DC-DC-100",
                      status="D4_ROOT_CAUSE")
    db.add(capa)
    await db.commit()
    commit_calls.clear()  # only count commits made by the route under test

    # Ensure app state attributes that lifespan normally sets exist.
    from app.main import app
    app.state.embedding_provider = None

    resp = await admin_client.get(f"/api/capa/{capa.report_id}/d5-fmea-recommendations")
    assert resp.status_code == 200, resp.text
    assert captured["recommend_kwargs"]["tenant_schema"] == "public"
    assert captured["recommend_kwargs"]["factory_id"] == default_factory.id
    assert captured["pc"] is not None
    assert len(commit_calls) >= 1, "route must await db.commit() (audit row depends on it)"
