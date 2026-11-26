from abc import ABC, abstractmethod

from app.services.lessons_learned.context import LessonsLearnedContext
from app.services.recommendation_types import RecommendationCandidate


class LessonsSource(ABC):
    """Base class of lessons learned recall sources."""

    name: str

    @abstractmethod
    async def retrieve(self, context: LessonsLearnedContext) -> list[RecommendationCandidate]:
        """Retrieve lesson candidates for the given context."""
        ...
