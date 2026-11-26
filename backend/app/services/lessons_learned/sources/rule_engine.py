from app.services.lessons_learned.context import LessonsLearnedContext
from app.services.lessons_learned.sources.base import LessonsSource
from app.services.recommendation_service import RuleEngine
from app.services.recommendation_types import RecommendationCandidate


class LessonsRuleSource(LessonsSource):
    """Lessons-specific rule engine fallback -- reuses RuleEngine, adapted to LessonsLearnedContext."""

    name = "rule_engine"

    def __init__(self):
        self.engine = RuleEngine()

    async def retrieve(self, context: LessonsLearnedContext) -> list[RecommendationCandidate]:
        result = self.engine.evaluate("failure_mode", {"input_text": context.query_text})
        candidates: list[RecommendationCandidate] = []
        for s in result.suggestions:
            candidates.append(
                RecommendationCandidate(
                    source=self.name,
                    content=s.name,
                    category=None,
                    confidence=s.confidence,
                    match_reason=s.explanation or "Rule engine match",
                    metadata={
                        "source_type": "fmea",
                    },
                )
            )
        return candidates
