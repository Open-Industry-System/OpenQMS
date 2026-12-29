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
                "name": "焊接虚焊",
                "type": "FailureMode",
                "fmea_id": str(uuid.uuid4()),
                "document_no": "PFMEA-2026-001",
                "product_line_code": "DC-DC-100",
                "product_line_name": "DC-DC 电源模块",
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
    "AI 建议暂不可用" despite a configured provider.
    """
    monkeypatch.setattr("app.services.recommendation_service.settings.LLM_TIMEOUT", 5)

    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())

    assert svc.llm_timeout >= 15


def test_merge_and_deduplicate_prefers_higher_confidence():
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    a = [SuggestionItem(name="焊接不良", confidence=0.7, source="rule")]
    b = [SuggestionItem(name="焊接不良", confidence=0.85, source="graph")]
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
            "name": "焊接不良",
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
    assert items[0].name == "焊接不良"
    assert items[0].source == "graph"
    assert items[0].confidence == 0.88  # round(0.5 + 0.75 * 0.5, 2)
    assert items[0].source_document_no == "PFMEA-001"


def test_rule_engine_pfmea_cause_fallback_uses_4m_buckets():
    """PFMEA 失效原因无图谱匹配时，回退到 4M 组织的原因提示而非通用默认。"""
    engine = RuleEngine()
    result = engine.evaluate("failure_cause", {"failure_mode": "未知失效模式", "fmea_type": "PFMEA"})
    names = [s.name for s in result.suggestions]
    explanations = " ".join(s.explanation for s in result.suggestions)
    # 至少包含每个 4M 类别中的一项
    assert any("操作未按SOP" in n or "培训不足" in n for n in names)
    assert any("设备校准漂移" in n or "设备磨损" in n for n in names)
    assert any("来料尺寸超差" in n or "来料材质不符" in n for n in names)
    assert any("温湿度超范围" in n or "粉尘/洁净度不足" in n for n in names)
    # explanation 标注 4M 类别
    assert "Man" in explanations or "Machine" in explanations or "Material" in explanations or "Environment" in explanations


def test_rule_engine_dfmea_cause_fallback_keeps_generic_defaults():
    """DFMEA 失效原因无图谱匹配时，仍使用通用默认原因。"""
    engine = RuleEngine()
    result = engine.evaluate("failure_cause", {"failure_mode": "未知失效模式", "fmea_type": "DFMEA"})
    names = [s.name for s in result.suggestions]
    assert "零部件老化" in names
    assert "环境因素" in names
    assert "制造缺陷" in names


def test_rule_engine_failure_mode():
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "采集数据"})
    assert len(result.suggestions) > 0
    assert result.quality == "specific"


def test_rule_engine_generic_fallback():
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "未知操作"})
    assert len(result.suggestions) == 4
    assert result.quality == "generic"


def test_graph_matches_to_suggestions_with_parent_node():
    """neighbor_match 结果 explanation 应包含父节点名称。"""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    matches = [{
        "node_id": "n1", "name": "密封件老化", "type": "FailureCause",
        "fmea_id": "f1", "document_no": "PFMEA-001",
        "product_line_code": "DC-DC-100", "product_line_name": "DC-DC",
        "similarity_score": 0.75, "match_reason": "substring_match_neighbor",
        "parent_node_name": "密封失效",
    }]
    items = svc._graph_matches_to_suggestions(matches, "DC-DC-100")
    assert "密封失效" in items[0].explanation
    assert items[0].source_node_type == "FailureCause"


def test_need_llm_generic_quality_with_four_suggestions():
    """generic rule 返回 4 条建议时，LLM 仍应被调用（防止条件回退到 len < 3 单一路径）。"""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=False,
        suggestion_count=4,
        rule_quality="generic",
    ) is True


def test_need_llm_len_threshold_without_generic():
    """非 generic + 4 条建议时，不调用 LLM。"""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=False,
        suggestion_count=4,
        rule_quality="specific",
    ) is False


def test_need_llm_no_llm_available():
    """LLM 不可用时，不调用。"""
    assert RecommendationService._need_llm(
        llm_available=False,
        has_specific=False,
        suggestion_count=1,
        rule_quality="generic",
    ) is False


def test_need_llm_has_specific_suggestions():
    """已有针对性(specific)高置信建议时，不调用 LLM。"""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=True,
        suggestion_count=1,
        rule_quality="specific",
    ) is False


def test_need_llm_generic_quality_calls_llm_despite_high_confidence():
    """规则质量为 generic（未针对具体失效模式，如 measure/optimization 的 AP 分级
    通用模板）时，即便 confidence≥0.6(has_specific) 也应调用 LLM 给出针对性建议。"""
    assert RecommendationService._need_llm(
        llm_available=True,
        has_specific=True,
        suggestion_count=7,
        rule_quality="generic",
    ) is True


def test_recommend_request_accepts_new_triggers():
    """RecommendRequest schema 接受新 trigger_type；service 不抛未路由错误。"""
    req = RecommendRequest(trigger_type="prevention_control", context={"failure_mode": "采集数据失效", "ap": "H"})
    assert req.trigger_type == "prevention_control"
    engine = RuleEngine()
    result = engine.evaluate(req.trigger_type, req.context)
    assert len(result.suggestions) > 0


def test_rule_engine_prevention_control_returns_only_prevention():
    """prevention_control trigger 必须只返回预防项，不混入探测项。"""
    engine = RuleEngine()
    result = engine.evaluate("prevention_control", {"failure_mode": "采集数据失效", "ap": "H"})
    assert len(result.suggestions) > 0
    # 预防项 explanation 标注「预防措施」；不得出现检测专属词
    for s in result.suggestions:
        assert "预防" in s.explanation
    detection_only_keywords = ["在线实时监测", "自诊断功能", "出厂100%功能测试", "传感器信号校验", "气密性测试", "接触电阻测试"]
    names = [s.name for s in result.suggestions]
    for kw in detection_only_keywords:
        assert kw not in names, f"探测项 {kw} 不应出现在 prevention_control 结果中"


def test_rule_engine_detection_control_returns_only_detection():
    """detection_control trigger 必须只返回探测项。"""
    engine = RuleEngine()
    result = engine.evaluate("detection_control", {"failure_mode": "采集数据失效", "ap": "H"})
    assert len(result.suggestions) > 0
    for s in result.suggestions:
        assert "检测" in s.explanation or "探测" in s.explanation
    prevention_only_keywords = ["冗余设计", "降额设计", "失效安全设计", "传感器冗余布置", "信号滤波设计", "双重密封结构", "防松结构设计"]
    names = [s.name for s in result.suggestions]
    for kw in prevention_only_keywords:
        assert kw not in names, f"预防项 {kw} 不应出现在 detection_control 结果中"


def test_rule_engine_measure_still_returns_mixed():
    """旧 measure trigger 行为不变：仍返回预防+探测混合。"""
    engine = RuleEngine()
    result = engine.evaluate("measure", {"failure_mode": "采集数据失效", "ap": "H"})
    assert len(result.suggestions) > 0
    explanations = " ".join(s.explanation for s in result.suggestions)
    assert "预防" in explanations
    assert "检测" in explanations


async def test_extract_neighbors_prevention_control_only_prevented_by():
    """prevention_control 图谱增强只取 PREVENTED_BY 邻居，不含 DETECTED_BY。"""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    match = {
        "node_id": "fm1", "fmea_id": str(uuid.uuid4()),
    }
    # StubGraphRepo 不提供 graph_data；直接测 _extract_neighbors_from_match 的边逻辑
    # 需要注入 graph_data。改用最小桩：覆写 _get_graph_data_by_fmea_id。
    async def fake_graph_data(_fmea_id):
        return {
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "m"},
                {"id": "fc1", "type": "FailureCause", "name": "c"},
                {"id": "pc1", "type": "PreventionControl", "name": "预防A"},
                {"id": "dc1", "type": "DetectionControl", "name": "探测B"},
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
    assert "预防A" in names
    assert "探测B" not in names


async def test_extract_neighbors_detection_control_only_detected_by():
    """detection_control 图谱增强只取 DETECTED_BY 邻居。"""
    svc = RecommendationService(db=None, graph_repo=StubGraphRepo())
    match = {"node_id": "fm1", "fmea_id": str(uuid.uuid4())}
    async def fake_graph_data(_fmea_id):
        return {
            "nodes": [
                {"id": "fm1", "type": "FailureMode", "name": "m"},
                {"id": "fc1", "type": "FailureCause", "name": "c"},
                {"id": "pc1", "type": "PreventionControl", "name": "预防A"},
                {"id": "dc1", "type": "DetectionControl", "name": "探测B"},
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
    assert "探测B" in names
    assert "预防A" not in names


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
        return {"suggestions": [{"name": "焊接虚焊", "confidence": 0.9, "explanation": "x"}]}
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
        context={"function_description": "电源转换", "failure_mode": "虚焊"},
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
        context={"function_description": "电源转换", "failure_mode": "虚焊"},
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
        context={"function_description": "电源转换", "failure_mode": "虚焊"},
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
        context={"function_description": "电源转换", "failure_mode": "虚焊"},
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
        return {"suggestions": [{"name": "焊接虚焊", "confidence": 0.9, "explanation": "x"}]}
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)
    monkeypatch.setattr(provider_adapter, "complete_json", _ok_complete)
    svc2 = RecommendationService(db=db, graph_repo=_NullGraphRepo())
    res2 = await svc2.recommend(fmea.fmea_id, req, admin_user, scope, tenant_schema="public")
    await db.commit()
    assert res2.llm_available is True
    assert res2.source in ("hybrid", "graph_enriched")  # LLM-enhanced, not stale rule


@pytest.mark.asyncio
async def test_graph_suggestion_skips_oversized_context_before_fetch():
    from unittest.mock import AsyncMock

    repo = AsyncMock()
    service = RecommendationService(db=None, graph_repo=repo)
    result = await service._query_graph_similarity(
        None, "failure_mode", {"function_description": "甲" * 257}, None,
    )
    assert result == []
    repo.find_similar_nodes_advanced.assert_not_awaited()
