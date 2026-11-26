from app.services.recommendation_types import RecommendationContext, RecommendationCandidate


def test_recommendation_context_creation():
    ctx = RecommendationContext(
        capa_data={"d2_description": "Cold weld joint"},
        user_product_lines=["DC-DC-100"],
        stage="d4",
    )
    assert ctx.stage == "d4"
    assert ctx.fmea_docs is None


def test_recommendation_candidate_creation():
    c = RecommendationCandidate(
        source="fmea_graph",
        content="Welding parameter drift",
        category=None,
        confidence=0.6,
        match_reason="Linked FMEA failure cause",
        metadata={"fmea_id": "abc"},
    )
    assert c.source == "fmea_graph"
    assert c.metadata["fmea_id"] == "abc"
