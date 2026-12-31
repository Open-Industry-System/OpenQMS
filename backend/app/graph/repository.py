"""FMEAGraphRepository: 图查询抽象接口。

当前提供两个实现：
- JSONBRepository: 从 PG JSONB 读取（无需 Neo4j）
- Neo4jRepository: 从 Neo4j 读取（需要 worker 同步完成）
"""
import uuid
from abc import ABC, abstractmethod

from fastapi import HTTPException
from sqlalchemy import select

from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.schemas.change_impact import ChangeImpactResult


MAX_STATS_DOCUMENTS = 256
MAX_STATS_NODES = 20_000
MAX_STATS_MODES = 2_000
MAX_STATS_EDGES = 50_000
MAX_STATS_BYTES = 8 * 1024**2


def stats_too_broad():
    return HTTPException(422, "图统计范围过大，请缩小统计范围或精简图数据")


def scoped_documents(codes: list[str] | None):
    query = select(FMEADocument)
    if codes is None:
        return query
    return query.join(
        ProductLine, (FMEADocument.product_line_code == ProductLine.code)
        & (FMEADocument.factory_id == ProductLine.factory_id),
    ).where(ProductLine.code.in_(codes))


class FMEAGraphRepository(ABC):
    @abstractmethod
    async def get_impact_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        """下游影响链：指定节点 → FailureEffect → Controls"""

    @abstractmethod
    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        """上游原因链：指定节点 ← FailureCause"""

    @abstractmethod
    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        """跨 FMEA 搜索相似节点。product_line_code 必填。"""

    @abstractmethod
    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        """跨 FMEA 聚合统计。product_line_code 必填。"""

    @abstractmethod
    async def get_global_stats(self, product_line_codes: list[str] | None = None) -> dict:
        """仅 None 允许全量统计，空列表无可见数据。"""

    @abstractmethod
    async def find_similar_nodes_advanced(
        self,
        node_type: str,
        query_text: str,
        product_line_codes: list[str] | None,
        limit: int = 10,
        min_similarity: float = 0.3,
    ) -> list[dict]:
        """跨 FMEA 相似节点搜索（增强版）。

        product_line_codes: None = unrestricted only; [] = no access.
        返回项包含 node_id, name, type, fmea_id, document_no, product_line_code,
        product_line_name, similarity_score, match_reason。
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
        """分析变更影响范围与风险变化。"""


def risk_statistics(total_fmeas: int, type_counts: dict[str, int], modes: list[dict]) -> dict:
    """Aggregate one real, highest-RPN row per rated mode."""
    ranked = sorted((m for m in modes if m["ap"]), key=lambda m: m["rpn"], reverse=True)
    counts = {"H": 0, "M": 0, "L": 0}
    high = []
    for mode in ranked:
        counts[mode["ap"]] += 1
        if mode["ap"] == "H" and len(high) < 20:
            high.append(mode)
    return {
        "total_fmeas": total_fmeas,
        "total_nodes": sum(type_counts.values()),
        "node_type_distribution": type_counts,
        "ap_distribution": counts,
        "high_ap_nodes": high,
        "avg_rpn": round(sum(m["rpn"] for m in ranked) / len(ranked), 1) if ranked else 0,
        "top_failure_modes": [
            {key: m[key] for key in ("name", "rpn", "fmea_id", "document_no")}
            for m in ranked[:10]
        ],
    }
