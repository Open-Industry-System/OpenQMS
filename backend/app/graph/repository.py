"""FMEAGraphRepository: abstract graph query interface.

Two implementations exist:
- JSONBRepository: reads PG JSONB (no Neo4j needed)
- Neo4jRepository: reads Neo4j (requires the worker sync)
"""
import uuid
from abc import ABC, abstractmethod

from app.schemas.change_impact import ChangeImpactResult


class FMEAGraphRepository(ABC):
    @abstractmethod
    async def get_impact_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        """Downstream effect chain: given node → FailureEffect → Controls"""

    @abstractmethod
    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        """Upstream cause chain: given node ← FailureCause"""

    @abstractmethod
    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        """Search similar nodes across FMEAs. product_line_code is required."""

    @abstractmethod
    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        """Aggregate statistics across FMEAs. product_line_code is required."""

    @abstractmethod
    async def get_global_stats(self) -> dict:
        """Global statistics across product lines. Same structure as get_cross_fmea_stats."""

    @abstractmethod
    async def find_similar_nodes_advanced(
        self,
        node_type: str,
        query_text: str,
        product_line_codes: list[str] | None,
        limit: int = 10,
        min_similarity: float = 0.3,
    ) -> list[dict]:
        """Cross-FMEA similar node search (extended).

        product_line_codes: None = global (no filter); a list = restrict to those codes.
        Result items contain node_id, name, type, fmea_id, document_no, product_line_code,
        product_line_name, similarity_score, match_reason.
        """

    @abstractmethod
    async def analyze_change_impact(
        self,
        fmea_id: uuid.UUID,
        node_id: str,
        change_type: str,
        field_name: str | None,
        new_value: str | None,
    ) -> ChangeImpactResult:
        """Analyze the change impact scope and risk change."""
