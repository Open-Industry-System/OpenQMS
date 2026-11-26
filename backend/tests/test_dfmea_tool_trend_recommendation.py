import os

os.environ.setdefault("SECRET_KEY", "test-secret-key")


from app.api.fmea import _recommend_anchor


class TestRecommendAnchor:
    def test_failure_mode_uses_function_description(self):
        assert _recommend_anchor("failure_mode", {"function_description": "Voltage acquisition"}) == "Voltage acquisition"

    def test_failure_mode_falls_back_to_input_text(self):
        assert _recommend_anchor("failure_mode", {"input_text": "Acquisition"}) == "Acquisition"

    def test_empty_stored_key_does_not_gate_other_filled_field(self):
        # an empty function_description must not hide a filled input_text (`or` fallback chain)
        assert _recommend_anchor("failure_mode", {"function_description": "", "input_text": "Acquisition"}) == "Acquisition"

    def test_dfmea_tool_uses_task(self):
        assert _recommend_anchor("dfmea_tool", {"task": "Analyze the DC-DC converter"}) == "Analyze the DC-DC converter"

    def test_dfmea_trend_falls_back_to_title(self):
        assert _recommend_anchor("dfmea_trend", {"fmea_title": "DC-DC converter designFMEA"}) == "DC-DC converter designFMEA"

    def test_dfmea_tool_falls_back_to_team(self):
        assert _recommend_anchor("dfmea_tool", {"team": "Quality team"}) == "Quality team"

    def test_dfmea_trigger_input_text_last_resort(self):
        assert _recommend_anchor("dfmea_trend", {"input_text": "Customer complaints"}) == "Customer complaints"

    def test_dfmea_tool_empty_when_no_context(self):
        assert _recommend_anchor("dfmea_tool", {}) == ""

    def test_other_trigger_uses_failure_mode(self):
        assert _recommend_anchor("failure_effect", {"failure_mode": "Weld porosity"}) == "Weld porosity"

    def test_other_trigger_empty_when_no_failure_mode(self):
        assert _recommend_anchor("optimization", {}) == ""
from app.services.recommendation_service import RecommendationService


class StubGraphRepo:
    async def find_similar_nodes_advanced(self, **kwargs):
        return []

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


class TestBuildPromptForToolTrend:
    def _svc(self):
        return RecommendationService(db=None, graph_repo=StubGraphRepo())

    def test_tool_template_fills_placeholders(self):
        prompt = self._svc()._build_prompt("dfmea_tool", {
            "fmea_title": "DC-DC converter designFMEA",
            "product_line_code": "DC-DC-100",
            "task": "Analyze the voltage acquisition function",
            "team": "Quality team",
        })
        assert "DC-DC converter designFMEA" in prompt
        assert "DC-DC-100" in prompt
        assert "Analyze the voltage acquisition function" in prompt
        assert "Quality team" in prompt
        # no leftover placeholders
        assert "{fmea_title}" not in prompt
        assert "{task}" not in prompt
        assert "{product_line_code}" not in prompt
        assert "{team}" not in prompt

    def test_trend_template_fills_placeholders(self):
        prompt = self._svc()._build_prompt("dfmea_trend", {
            "fmea_title": "DC-DC converter designFMEA",
            "product_line_code": "DC-DC-100",
            "task": "Analyze the voltage acquisition function",
        })
        assert "DC-DC converter designFMEA" in prompt
        assert "DC-DC-100" in prompt
        assert "Analyze the voltage acquisition function" in prompt
        assert "{fmea_title}" not in prompt
        assert "{task}" not in prompt
        assert "{product_line_code}" not in prompt

    def test_missing_context_does_not_raise_and_keeps_body(self):
        # _SafeDict returns "" for missing keys and must not raise KeyError
        prompt = self._svc()._build_prompt("dfmea_tool", {})
        assert "analysis tools" in prompt  # template body still present
        assert "{task}" not in prompt


class TestBuildPromptLanguageDirective:
    """Bug fix #7: hard-coded language in PROMPT_TEMPLATES -> the LLM returned names in that language regardless of the UI language
    (report 02.8 i18n gap). One canonical template + output-language instruction (output-language
    directive), selected by context["language"], avoids drift between duplicated templates."""

    def _svc(self):
        return RecommendationService(db=None, graph_repo=StubGraphRepo())

    def test_english_language_appends_output_directive(self):
        prompt = self._svc()._build_prompt("dfmea_tool", {
            "fmea_title": "DC-DC Converter DFMEA",
            "task": "analyze voltage sensing",
            "language": "en-US",
        })
        assert "English" in prompt  # English output directive appended
        assert "analysis tools" in prompt  # template body is still the canonical canonical zh

    def test_chinese_language_has_no_english_directive(self):
        prompt = self._svc()._build_prompt("dfmea_tool", {
            "fmea_title": "DFMEA", "task": "t", "language": "zh-CN",
        })
        assert "English" not in prompt  # other language -> no English directive

    def test_absent_language_has_no_english_directive(self):
        prompt = self._svc()._build_prompt("dfmea_tool", {"fmea_title": "DFMEA", "task": "t"})
        assert "English" not in prompt  # not specified -> no English directive


# --- recommend() integration: the new triggers run the full chain + source branch (spec §9) ---
# bypass the db via monkeypatch (_get_fmea_or_404 / _get_cached / _assemble_context /
# _cache_result) and permissions (get_user_permission) and drive recommend() directly.
# RuleEngine.evaluate returns empty, quality="generic" for unknown triggers (verified in
# recommendation_service.py:138-140) and does not raise, so the rules need no patching.
import uuid as _uuid
from unittest.mock import AsyncMock

from app.core.deps import RequestScope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.core.permissions import PermissionLevel
from app.schemas.recommendation import RecommendRequest


class _StubFmea:
    def __init__(self):
        self.id = _uuid.uuid4()
        # Real FMEADocument PK is `fmea_id`; recommend() passes it to run_retrievers.
        self.fmea_id = self.id
        self.product_line_code = "DC-DC-100"
        self.fmea_type = "DFMEA"
        self.title = "DC-DC converter designFMEA"
        self.factory_id = _uuid.uuid4()


def _stub_request_scope(user):
    """Minimal RequestScope with full access — resolver is patched, so values are not exercised."""
    return RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=None, default_factory_id=None),
        effective_factory_id=None,
        pl_scope=ProductLineScope(mode="ALL", codes=None),
        user=user,
    )


class TestRecommendIntegrationForToolTrend:
    """dfmea_tool/trend really runs recommend(): rules -> (optional) LLM -> source branch."""

    def _svc(self):
        return RecommendationService(db=None, graph_repo=StubGraphRepo())

    def _patch(self, svc, monkeypatch, *, build_client, complete_json=None):
        fmea = _StubFmea()
        monkeypatch.setattr(svc, "_get_fmea_or_404", AsyncMock(return_value=fmea))
        monkeypatch.setattr(svc, "_get_cached", AsyncMock(return_value=None))
        monkeypatch.setattr(svc, "_assemble_context", AsyncMock(return_value={}))
        monkeypatch.setattr(svc, "_cache_result", AsyncMock())
        # DB-free: short-circuit audit so user.user_id / db.flush aren't exercised here.
        # raising=False because _write_recommend_audit isn't added until Task 3
        # (the merged build_client+complete_json+audit task). Without raising=False
        # this AttributeError's at patch time and the no-llm test can't even run.
        monkeypatch.setattr(svc, "_write_recommend_audit", AsyncMock(), raising=False)
        monkeypatch.setattr(
            "app.core.permissions.get_user_permission",
            AsyncMock(return_value=PermissionLevel.VIEW),
        )
        monkeypatch.setattr(
            "app.services.recommendation_scope.resolve_product_line_codes",
            AsyncMock(return_value=["DC-DC-100"]),
        )
        from app.services.agent import provider_adapter
        monkeypatch.setattr(provider_adapter, "build_client", build_client)
        if complete_json is not None:
            monkeypatch.setattr(provider_adapter, "complete_json", complete_json)
        return fmea

    async def test_dfmea_tool_with_llm_returns_suggestions(self, monkeypatch):
        async def _ok_client(db_arg):
            class _PC:
                pass
            return _PC()

        async def _ok_complete(pc, prompt, schema):
            return {"suggestions": [{"name": "Boundary diagram", "confidence": 0.85, "explanation": "Suits structure analysis"}]}

        svc = self._svc()
        fmea = self._patch(svc, monkeypatch, build_client=_ok_client, complete_json=_ok_complete)
        req = RecommendRequest(
            trigger_type="dfmea_tool",
            context={"task": "Analyze the DC-DC converter", "fmea_title": fmea.title},
            scope="current_product_line",
            include_graph=False,
        )
        user = object()
        res = await svc.recommend(fmea.id, req, user, _stub_request_scope(user), tenant_schema="public")
        assert any(s.name == "Boundary diagram" for s in res.suggestions)
        assert res.source in ("hybrid", "graph_enriched")

    async def test_dfmea_tool_no_llm_returns_empty_with_source_rule(self, monkeypatch):
        async def _raise(db_arg):
            from app.services.agent.provider_adapter import ProviderNotConfiguredError
            raise ProviderNotConfiguredError("no cfg")

        svc = self._svc()
        fmea = self._patch(svc, monkeypatch, build_client=_raise)
        req = RecommendRequest(
            trigger_type="dfmea_tool",
            context={"task": "Analyze the DC-DC converter"},
            scope="current_product_line",
            include_graph=False,
        )
        user = object()
        res = await svc.recommend(fmea.id, req, user, _stub_request_scope(user), tenant_schema="public")
        assert res.suggestions == []
        assert res.source == "rule"

    async def test_dfmea_trend_llm_failure_returns_rule_fallback(self, monkeypatch):
        async def _ok_client(db_arg):
            class _PC:
                pass
            return _PC()

        async def _boom(pc, prompt, schema):
            raise RuntimeError("llm boom")

        svc = self._svc()
        fmea = self._patch(svc, monkeypatch, build_client=_ok_client, complete_json=_boom)
        req = RecommendRequest(
            trigger_type="dfmea_trend",
            context={"task": "Analyze the DC-DC converter"},
            scope="current_product_line",
            include_graph=False,
        )
        user = object()
        res = await svc.recommend(fmea.id, req, user, _stub_request_scope(user), tenant_schema="public")
        assert res.source == "rule_fallback"
