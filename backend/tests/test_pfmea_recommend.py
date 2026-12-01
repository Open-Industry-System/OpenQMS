from app.services.recommendation_service import RecommendationService
from app.schemas.recommendation import SuggestionList, RecommendRequest


def test_pfmea_tool_trigger_accepted_by_schema():
    """pfmea_tool / pfmea_trend must be valid trigger_type values."""
    req = RecommendRequest(trigger_type="pfmea_tool", context={"fmea_title": "SMTsoldering line", "task": "PFMEA"})
    assert req.trigger_type == "pfmea_tool"
    req2 = RecommendRequest(trigger_type="pfmea_trend", context={"task": "PFMEA"})
    assert req2.trigger_type == "pfmea_trend"


def test_pfmea_tool_anchor_returns_task():
    """_recommend_anchor must resolve pfmea_tool via task fallback like dfmea_tool."""
    from app.api.fmea import _recommend_anchor
    assert _recommend_anchor("pfmea_tool", {"task": "Process FMEA", "fmea_title": "SMT line"}) == "Process FMEA"
    assert _recommend_anchor("pfmea_trend", {"fmea_title": "SMT line"}) == "SMT line"
    assert _recommend_anchor("pfmea_tool", {}) == ""


def test_pfmea_prompt_builds_via_real_build_prompt_path():
    """Exercises the real _build_prompt merge (request.context as current_context,
    then _assemble_context top-level keys) to catch prompt/context field mismatches.

    This is the regression guard for review fix #1: the prompt must use {product_line}
    (what _assemble_context returns), not {product_line_code}."""
    svc = RecommendationService.__new__(RecommendationService)  # bypass __init__ deps; _build_prompt only needs PROMPT_TEMPLATES (class-level)
    # Shape mirrors what _assemble_context(fmea, request) returns:
    #   {fmea_type, product_line, current_context: request.context, historical_patterns}
    # and request.context (ScopeTagField) provides fmea_title/task/team.
    request_context = {"fmea_title": "SMTsoldering line", "task": "PFMEA analysis", "team": "J. Smith"}
    ctx = {
        "fmea_type": "PFMEA",
        "product_line": "DC-DC-100",          # _assemble_context returns THIS key (not product_line_code)
        "current_context": request_context,
        "historical_patterns": "none",
    }
    for trig in ("pfmea_tool", "pfmea_trend"):
        rendered = svc._build_prompt(trig, ctx)
        # the product-line line must be filled (not empty), proving {product_line} resolved
        assert "Product line: DC-DC-100" in rendered, f"{trig} did not resolve {{product_line}} — check prompt placeholder"
        assert "SMTsoldering line" in rendered          # {fmea_title} resolved from request.context
        assert "PFMEA analysis" in rendered              # {task}
        assert "suggestions" in rendered
        assert "confidence" in rendered             # schema key, not "reason"
        # no leftover unresolved placeholders for the keys we expect to provide
        assert "{product_line}" not in rendered
        assert "{fmea_title}" not in rendered
        assert "{historical_patterns}" not in rendered


def test_pfmea_tool_llm_output_passes_suggestionlist_validation():
    """LLM output shaped per the prompt must pass SuggestionList validation
    (this is the gate that would otherwise drop to empty rule/graph fallback)."""
    raw = {
        "suggestions": [
            {"name": "Process flow diagram", "confidence": 0.9, "explanation": "Standard PFMEA starting point"},
            {"name": "Fishbone diagram (4M analysis)", "confidence": 0.8, "explanation": "Identifies 4M failure causes"},
        ]
    }
    validated = SuggestionList.model_validate(raw)
    assert len(validated.suggestions) == 2
    assert validated.suggestions[0].name == "Process flow diagram"


def test_rule_engine_returns_empty_for_pfmea_scope_triggers():
    from app.services.recommendation_service import RuleEngine
    engine = RuleEngine()
    for trig in ("pfmea_tool", "pfmea_trend"):
        result = engine.evaluate(trig, {"task": "PFMEA"})
        assert list(result.suggestions) == []


def test_rule_engine_uses_pfmea_verb_patterns_for_failure_mode():
    from app.services.recommendation_service import RuleEngine
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "Solder resistor toPCB", "fmea_type": "PFMEA"})
    assert any("Cold solder joint" == s.name for s in result.suggestions)


def test_rule_engine_uses_dfmea_verb_patterns_by_default():
    from app.services.recommendation_service import RuleEngine
    engine = RuleEngine()
    result = engine.evaluate("failure_mode", {"function_description": "Acquire temperature signal", "fmea_type": "DFMEA"})
    assert any("Cannot acquire" == s.name for s in result.suggestions)
