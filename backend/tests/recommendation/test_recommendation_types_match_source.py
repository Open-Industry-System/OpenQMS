from app.services.recommendation_types import RecommendationCandidate


def _cand(source: str) -> RecommendationCandidate:
    return RecommendationCandidate(
        source=source, content="x", category="preventive",
        confidence=0.5, match_reason="r", metadata={},
    )


def test_d5_suggestion_rule_engine_measure_maps_to_rule():
    s = _cand("rule_engine_measure").to_d5_suggestion_schema()
    assert s["match_source"] == "rule"


def test_d5_suggestion_historical_capa_keeps_source():
    s = _cand("historical_capa").to_d5_suggestion_schema()
    assert s["match_source"] == "historical_capa"
    assert s["source_capa_id"] is None  # metadata has no historical_capa_id


def test_d5_suggestion_semantic_search_emits_source():
    s = _cand("semantic_search").to_d5_suggestion_schema()
    assert s["match_source"] == "semantic_search"


def test_d4_schema_exposes_risk_from_metadata():
    """FMEA hit candidates pass AP/S/O/D from metadata into the D4 response fields."""
    cand = RecommendationCandidate(
        source="fmea_graph", content="Bolt aging", category=None, confidence=0.6,
        match_reason="Linked FMEA failure cause",
        metadata={"ap": "M", "severity": 8, "occurrence": 5, "detection": 3,
                  "failure_mode_node_id": "fm-1"},
    )
    s = cand.to_d4_schema()
    assert s["ap"] == "M"
    assert s["severity"] == 8
    assert s["occurrence"] == 5
    assert s["detection"] == 3


def test_d4_schema_rule_engine_fallback_ap_only():
    """Rule-engine fallback candidates only have AP=M, S/O/D stay empty (nothing invented)."""
    cand = RecommendationCandidate(
        source="rule_engine", content="Component aging", category=None, confidence=0.25,
        match_reason="Rule engine inference", metadata={"ap": "M"},
    )
    s = cand.to_d4_schema()
    assert s["ap"] == "M"
    assert s["severity"] is None
    assert s["occurrence"] is None
    assert s["detection"] is None


def test_d5_suggestion_exposes_risk_from_metadata():
    cand = RecommendationCandidate(
        source="rule_engine_measure", content="Optimize design parameters", category="preventive",
        confidence=0.33, match_reason="AP=M rule suggestion",
        metadata={"basis": "AP=M", "ap": "M", "severity": 8, "occurrence": 5, "detection": 3},
    )
    s = cand.to_d5_suggestion_schema()
    assert s["ap"] == "M"
    assert s["severity"] == 8
    assert s["occurrence"] == 5
    assert s["detection"] == 3
