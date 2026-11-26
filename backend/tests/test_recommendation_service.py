import os

os.environ.setdefault("SECRET_KEY", "test-secret-key")

import uuid

import pytest

from app.schemas.recommendation import RecommendRequest, SuggestionItem
from app.services.recommendation_service import RecommendationService, RuleEngine, _NullGraphRepo


class StubGraphRepo:
    async def find_similar_nodes_advanced(self, **kwargs):
        return [
            {
                "node_id": "fm_001",
                "name": "Cold weld joint",
                "type": "FailureMode",
                "fmea_id": str(uuid.uuid4()),
                "document_no": "PFMEA-2026-001",
                "product_line_code": "DC-DC-100",
                "product_line_name": "DC-DC power module",
                "similarity_score": 0.75,
                "match_reason": "substring_match",
            }
        ]

    async def get_impact_chain(self, *a, **kw):
        return {"nodes": [], "edges": []}

    async def get_cause_chain(self, *a, **kw):
        return {"nodes": [], "edges": []}

    async def get_cross_fmea_stats(self, *a, **kw):
        return {}

    async def get_global_stats(self):
        return {}

    async def analyze_change_impact(self, *a, **kw):
        from app.schemas.change_impact import ChangeImpactResult, ImpactSummary
        return ChangeImpactResult(affected_nodes=[], summary=ImpactSummary(
            total_affected=0, failure_modes_affected=0, controls_affected=0,
            ap_upgraded_count=0, max_hop_distance=0,
        ))


def test_default_llm_timeout_covers_normal_provider_latency(monkeypatch):
    """FMEA recommendations should not time out normal OpenAI-compatible calls.

    Ark/DeepSeek-compatible endpoints commonly take around 9s for the FMEA
    JSON prompt; the default must leave enough room or the UI falls back to
    "AI AI suggestions temporarily unavailable" despite a configured provider.
    """
    monkeypatch.setattr("app.services.recommendation_service.settings.LLM_TIMEOUT", 5)

    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())

    assert svc.llm_timeout >= 15


def test_merge_and_deduplicate_prefers_higher_confidence():
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    a = [SuggestionItem(name="Weld defect", confidence=0.7, source="rule")]
    b = [SuggestionItem(name="Weld defect", confidence=0.85, source="graph")]
    result = svc._merge_and_deduplicate(a, b)
    assert len(result) == 1
    assert result[0].source == "graph"
    assert result[0].confidence == 0.85


def test_merge_and_deduplicate_graph_wins_on_tie():
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    a = [SuggestionItem(name="A", confidence=0.7, source="rule")]
    b = [SuggestionItem(name="A", confidence=0.7, source="graph")]
    result = svc._merge_and_deduplicate(a, b)
    assert result[0].source == "graph"


def test_graph_matches_to_suggestions():
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    matches = [
        {
            "node_id": "n1",
            "name": "Weld defect",
            "type": "FailureMode",
            "fmea_id": "f1",
            "document_no": "PFMEA-001",
            "product_line_code": "DC-DC-100",
            "product_line_name": "DC-DC",
            "similarity_score": 0.75,
            "match_reason": "substring_match",
        }
    ]
    items = svc._graph_matches_to_suggestions(matches, "DC-DC-100")
    assert len(items) == 1
    assert items[0].name == "Weld defect"
    assert items[0].source == "graph"
    assert items[0].confidence == 0.88  # round(0.5 + 0.75 * 0.5, 2)
    assert items[0].source_document_no == "PFMEA-001"


def test_rule_engine_pfmea_cause_fallback_uses_4m_buckets():
    """PFMEA failure cause without graph match falls back to 4M-organized cause hints instead of the generic default."""
    engine = RuleEngine()
    result = engine.evaluate("failure_cause", {"failure_mode": "Unknown failure mode", "fmea_type": "PFMEA"})
    names = [s.name for s in result.suggestions]
    explanations = " ".join(s.explanation for s in result.suggestions)
    # at least one item of every 4M category
    assert any("SOP not followed" in n or "Insufficient training" in n for n in names)
    assert any("Equipment calibration drift" in n or "Equipment wear" in n for n in names)
    assert any("Incoming dimension out of tolerance" in n or "Wrong incoming material" in n for n in names)
    assert any("Temperature/humidity out of range" in n or "Insufficient cleanliness/dust" in n for n in names)
    # explanation explanation names the 4M category
    assert "Man" in explanations or "Machine" in explanations or "Material" in explanations or "Environment" in explanations


def test_rule_engine_dfmea_cause_fallback_keeps_generic_defaults():
    """DFMEA failure cause without graph match still uses the generic default causes."""
    engine = RuleEngine()
    result = engine.evaluate("failure_cause", {"failure_mode": "Unknown failure mode", "fmea_type": "DFMEA"})
    names = [s.name for s in result.suggestions]
    assert "Component aging" in names
    assert "Environmental factors" in names
    assert "Manufacturing defect" in names


def test_rule_engine_failure_mode():
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "Acquire data"})
    assert len(result.suggestions) > 0
    assert result.quality == "specific"


def test_rule_engine_generic_fallback():
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "Unknown operation"})
    assert len(result.suggestions) == 4
    assert result.quality == "generic"


def test_graph_matches_to_suggestions_with_parent_node():
    """neighbor_match result explanations must contain the parent node name."""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    matches = [{
        "node_id": "n1", "name": "Seal aging", "type": "FailureCause",
        "fmea_id": "f1", "document_no": "PFMEA-001",
        "product_line_code": "DC-DC-100", "product_line_name": "DC-DC",
        "similarity_score": 0.75, "match_reason": "substring_match_neighbor",
        "parent_node_name": "Seal failure",
    }]
    items = svc._graph_matches_to_suggestions(matches, "DC-DC-100")
    assert "Seal failure" in items[0].explanation
    assert items[0].source_node_type == "FailureCause"


def test_need_llm_generic_quality_with_four_suggestions():
    """generic rule returning 4 suggestions must still call the LLM (prevents regressing to the single len < 3 path)."""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=False,
        suggestion_count=4,
        rule_quality="generic",
    ) is True


def test_need_llm_len_threshold_without_generic():
    """Not generic + 4 suggestions: the LLM is not called."""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=False,
        suggestion_count=4,
        rule_quality="specific",
    ) is False


def test_need_llm_no_llm_available():
    """LLM unavailable: not called."""
    assert RecommendationService._need_llm(
        llm_available=False,
        has_specific=False,
        suggestion_count=1,
        rule_quality="generic",
    ) is False


def test_need_llm_has_specific_suggestions():
    """Specific high-confidence suggestions present: the LLM is not called."""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=True,
        suggestion_count=1,
        rule_quality="specific",
    ) is False


def test_need_llm_generic_quality_calls_llm_despite_high_confidence():
    """When the rule quality is generic (not specific to the failure mode, e.g. the AP-graded generic templates of measure/optimization),
    the LLM must be called for targeted suggestions even with confidence>=0.6 (has_specific)."""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=True,
        suggestion_count=7,
        rule_quality="generic",
    ) is True


def test_recommend_request_accepts_new_triggers():
    """RecommendRequest schema accepts the new trigger_type; the service raises no unrouted error."""
    req = RecommendRequest(trigger_type="prevention_control", context={"failure_mode": "Data acquisition failure", "ap": "H"})
    assert req.trigger_type == "prevention_control"
    engine = RuleEngine()
    result = engine.evaluate(req.trigger_type, req.context)
    assert len(result.suggestions) > 0


def test_rule_engine_prevention_control_returns_only_prevention():
    """prevention_control trigger must only return prevention items, no detection items mixed in."""
    engine = RuleEngine()
    result = engine.evaluate("prevention_control", {"failure_mode": "Data acquisition failure", "ap": "H"})
    assert len(result.suggestions) > 0
    # prevention items carry the "preventive" explanation; detection-only terms must not appear
    for s in result.suggestions:
        assert "Prevention" in s.explanation
    detection_only_keywords = ["Online real-time monitoring", "Self-diagnosis function", "100% functional test before shipment", "Sensor signal plausibility check", "Leak tightness test", "Contact resistance test"]
    names = [s.name for s in result.suggestions]
    for kw in detection_only_keywords:
        assert kw not in names, f"Detection item {kw} must not appear in prevention_control results"


def test_rule_engine_detection_control_returns_only_detection():
    """detection_control trigger must only return detection items."""
    engine = RuleEngine()
    result = engine.evaluate("detection_control", {"failure_mode": "Data acquisition failure", "ap": "H"})
    assert len(result.suggestions) > 0
    for s in result.suggestions:
        assert "detection" in s.explanation or "detection" in s.explanation
    prevention_only_keywords = ["Redundant design (dual channel/backup)", "Derating design", "Fail-safe design", "Redundant sensor arrangement", "Signal filter design", "Double sealing structure", "Anti-loosening design"]
    names = [s.name for s in result.suggestions]
    for kw in prevention_only_keywords:
        assert kw not in names, f"Prevention item {kw} must not appear in detection_control results"


def test_rule_engine_measure_still_returns_mixed():
    """The old measure trigger is unchanged: still returns prevention + detection mixed."""
    engine = RuleEngine()
    result = engine.evaluate("measure", {"failure_mode": "Data acquisition failure", "ap": "H"})
    assert len(result.suggestions) > 0
    explanations = " ".join(s.explanation for s in result.suggestions)
    assert "Prevention" in explanations
    assert "detection" in explanations


async def test_extract_neighbors_prevention_control_only_prevented_by():
    """prevention_control graph enrichment only takes PREVENTED_BY neighbors, not DETECTED_BY."""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    match = {
        "node_id": "fm1", "fmea_id": str(uuid.uuid4()),
    }
    # StubGraphRepo StubGraphRepo provides no graph_data; test the edge logic of _extract_neighbors_from_match directly
    # graph_data must be injected. Use a minimal stub overriding _get_graph_data_by_fmea_id.
    async def fake_graph_data(_fmea_id):
        return {
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "m"},
                {"id": "fc1", "type": "FailureCause", "name": "c"},
                {"id": "pc1", "type": "PreventionControl", "name": "PreventionA"},
                {"id": "dc1", "type": "DetectionControl", "name": "DetectionB"},
            ],
            "edges": [
                {"source": "fc1", "target": "fm1", "type": "CAUSE_OF"},
                {"source": "fc1", "target": "pc1", "type": "PREVENTED_BY"},
                {"source": "fc1", "target": "dc1", "type": "DETECTED_BY"},
            ],
        }
    svc._get_graph_data_by_fmea_id = fake_graph_data  # type: ignore[method-assign]

    nodes = await svc._extract_neighbors_from_match(match, "prevention_control")
    names = [n["name"] for n in nodes]
    assert "PreventionA" in names
    assert "DetectionB" not in names


async def test_extract_neighbors_detection_control_only_detected_by():
    """detection_control graph enrichment only takes DETECTED_BY neighbors."""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    match = {"node_id": "fm1", "fmea_id": str(uuid.uuid4())}
    async def fake_graph_data(_fmea_id):
        return {
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "m"},
                {"id": "fc1", "type": "FailureCause", "name": "c"},
                {"id": "pc1", "type": "PreventionControl", "name": "PreventionA"},
                {"id": "dc1", "type": "DetectionControl", "name": "DetectionB"},
            ],
            "edges": [
                {"source": "fc1", "target": "fm1", "type": "CAUSE_OF"},
                {"source": "fc1", "target": "pc1", "type": "PREVENTED_BY"},
                {"source": "fc1", "target": "dc1", "type": "DETECTED_BY"},
            ],
        }
    svc._get_graph_data_by_fmea_id = fake_graph_data  # type: ignore[method-assign]

    nodes = await svc._extract_neighbors_from_match(match, "detection_control")
    names = [n["name"] for n in nodes]
    assert "DetectionB" in names
    assert "PreventionA" not in names


async def test_invalidate_cache_for_fmea_with_null_repo_does_not_raise():
    """Regression: RecommendationService can be built with _NullGraphRepo and invalidate cache."""
    from unittest.mock import AsyncMock
    svc = RecommendationService(db=AsyncMock(), graph_repo=_NullGraphRepo())
    await svc.invalidate_cache_for_fmea(uuid.uuid4())


@pytest.mark.asyncio
async def test_recommend_writes_success_audit_on_llm_success(
    db, default_factory, admin_user, monkeypatch
):
    """need_llm=True + complete_json succeeds → audit row status=success."""
    from sqlalchemy import select

    from app.models.audit import AuditLog
    from app.models.fmea import FMEADocument
    from app.services.agent import provider_adapter

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no="PFMEA-2026-901", fmea_type="PFMEA",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        status="draft", graph_data={"nodes": [], "edges": []}, version=1,
    )
    db.add(fmea)
    await db.flush()

    async def _ok_client(db_arg):
        class _PC:
            pass
        return _PC()
    async def _ok_complete(pc, prompt, schema):
        return {"suggestions": [{"name": "Cold weld joint", "confidence": 0.9, "explanation": "x"}]}
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)
    monkeypatch.setattr(provider_adapter, "complete_json", _ok_complete)

    from app.core.deps import FactoryScope, ProductLineScope, RequestScope
    scope = RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=None, default_factory_id=default_factory.id),
        effective_factory_id=default_factory.id,
        pl_scope=ProductLineScope(mode="ALL", codes=None),
        user=admin_user,
    )
    from app.services.recommendation_service import RecommendationService, _NullGraphRepo
    svc = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Power conversion", "failure_mode": "Cold solder joint"},
        scope="current_product_line", include_graph=False,
    )
    res = await svc.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()

    assert res.source in ("hybrid", "graph_enriched")
    rows = (await db.execute(
        select(AuditLog).where(AuditLog.action == "llm_recommend")
        .where(AuditLog.record_id == fmea.fmea_id)
    )).scalars().all()
    assert any(r.new_values.get("status") == "success" for r in rows)
    assert rows[0].factory_id == default_factory.id
    assert rows[0].tenant_schema == "public"
    assert rows[0].record_id == fmea.fmea_id
    assert rows[0].correlation_id is not None


@pytest.mark.asyncio
async def test_recommend_writes_llm_failed_audit_on_exception(
    db, default_factory, admin_user, monkeypatch
):
    """need_llm=True + complete_json raises → source=rule_fallback, audit status=llm_failed, NOT cached."""
    from sqlalchemy import select

    from app.models.audit import AuditLog
    from app.models.fmea import FMEADocument
    from app.models.recommendation_cache import RecommendationCache
    from app.services.agent import provider_adapter

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no="PFMEA-2026-902", fmea_type="PFMEA",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        status="draft", graph_data={"nodes": [], "edges": []}, version=1,
    )
    db.add(fmea)
    await db.flush()

    async def _ok_client(db_arg):
        class _PC:
            pass
        return _PC()
    async def _boom(pc, prompt, schema):
        raise RuntimeError("upstream 500")
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)
    monkeypatch.setattr(provider_adapter, "complete_json", _boom)

    from app.core.deps import FactoryScope, ProductLineScope, RequestScope
    scope = RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=None, default_factory_id=default_factory.id),
        effective_factory_id=default_factory.id,
        pl_scope=ProductLineScope(mode="ALL", codes=None),
        user=admin_user,
    )
    from app.services.recommendation_service import RecommendationService, _NullGraphRepo
    svc = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Power conversion", "failure_mode": "Cold solder joint"},
        scope="current_product_line", include_graph=False,
    )
    res = await svc.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()

    assert res.source == "rule_fallback"
    rows = (await db.execute(
        select(AuditLog).where(AuditLog.action == "llm_recommend")
        .where(AuditLog.record_id == fmea.fmea_id)
    )).scalars().all()
    assert any(r.new_values.get("status") == "llm_failed" for r in rows)
    # rule_fallback NOT cached
    cached = (await db.execute(
        select(RecommendationCache).where(RecommendationCache.fmea_id == fmea.fmea_id)
    )).scalars().all()
    assert len(cached) == 0


@pytest.mark.asyncio
async def test_recommend_no_audit_when_llm_unconfigured(
    db, default_factory, admin_user, monkeypatch
):
    """pc is None (ProviderNotConfiguredError) → rule fallback, NO audit, rule-mode cached."""
    from sqlalchemy import select

    from app.models.audit import AuditLog
    from app.models.fmea import FMEADocument
    from app.models.recommendation_cache import RecommendationCache
    from app.services.agent import provider_adapter

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no="PFMEA-2026-903", fmea_type="PFMEA",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        status="draft", graph_data={"nodes": [], "edges": []}, version=1,
    )
    db.add(fmea)
    await db.flush()

    async def _raise(db_arg):
        raise provider_adapter.ProviderNotConfiguredError("no cfg")
    monkeypatch.setattr(provider_adapter, "build_client", _raise)

    from app.core.deps import FactoryScope, ProductLineScope, RequestScope
    scope = RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=None, default_factory_id=default_factory.id),
        effective_factory_id=default_factory.id,
        pl_scope=ProductLineScope(mode="ALL", codes=None),
        user=admin_user,
    )
    from app.services.recommendation_service import RecommendationService, _NullGraphRepo
    svc = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Power conversion", "failure_mode": "Cold solder joint"},
        scope="current_product_line", include_graph=False,
    )
    res = await svc.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()

    assert res.source in ("rule", "graph")  # NOT rule_fallback
    assert res.llm_available is False
    rows = (await db.execute(
        select(AuditLog).where(AuditLog.action == "llm_recommend")
        .where(AuditLog.record_id == fmea.fmea_id)
    )).scalars().all()
    assert len(rows) == 0  # unconfigured is NOT audited
    # rule-mode IS cached
    cached = (await db.execute(
        select(RecommendationCache).where(RecommendationCache.fmea_id == fmea.fmea_id)
    )).scalars().all()
    assert len(cached) == 1


@pytest.mark.asyncio
async def test_recommend_cache_gate_falls_through_when_llm_becomes_available(
    db, default_factory, admin_user, monkeypatch
):
    """Regression: rule-mode cache (no LLM) must fall through + re-evaluate once LLM is configured."""
    from app.models.fmea import FMEADocument
    from app.services.agent import provider_adapter

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no="PFMEA-2026-904", fmea_type="PFMEA",
        title="t", product_line_code="DC-DC-100", factory_id=default_factory.id,
        status="draft", graph_data={"nodes": [], "edges": []}, version=1,
    )
    db.add(fmea)
    await db.flush()

    from app.core.deps import FactoryScope, ProductLineScope, RequestScope
    scope = RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=None, default_factory_id=default_factory.id),
        effective_factory_id=default_factory.id,
        pl_scope=ProductLineScope(mode="ALL", codes=None),
        user=admin_user,
    )
    from app.services.recommendation_service import RecommendationService, _NullGraphRepo

    # 1st call: unconfigured → rule-mode cache written
    async def _raise(db_arg):
        raise provider_adapter.ProviderNotConfiguredError("no cfg")
    monkeypatch.setattr(provider_adapter, "build_client", _raise)
    svc = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Power conversion", "failure_mode": "Cold solder joint"},
        scope="current_product_line", include_graph=False,
    )
    res1 = await svc.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()
    assert res1.llm_available is False
    assert res1.cached is False

    # 2nd call: LLM now available → must fall through (not return stale rule cache)
    async def _ok_client(db_arg):
        class _PC:
            pass
        return _PC()
    async def _ok_complete(pc, prompt, schema):
        return {"suggestions": [{"name": "Cold weld joint", "confidence": 0.9, "explanation": "x"}]}
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)
    monkeypatch.setattr(provider_adapter, "complete_json", _ok_complete)
    svc2 = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    res2 = await svc2.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()
    assert res2.llm_available is True
    assert res2.source in ("hybrid", "graph_enriched")  # LLM-enhanced, not stale rule
