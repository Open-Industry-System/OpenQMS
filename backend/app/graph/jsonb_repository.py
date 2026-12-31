"""JSONB 实现：从 PostgreSQL graph_data JSONB 字段执行图查询。

通过 GRAPH_REPOSITORY=jsonb 选择，直接读取业务库。
"""
import uuid
from collections import Counter

import anyio
from sqlalchemy import String, Text, and_, cast, column, func, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.graph.chain import trace_chain
from app.graph.change_impact import analyze_impact, empty_impact
from app.graph.repository import (
    MAX_STATS_BYTES, MAX_STATS_DOCUMENTS, MAX_STATS_EDGES, MAX_STATS_MODES, MAX_STATS_NODES,
    FMEAGraphRepository, risk_statistics, scoped_documents, stats_too_broad,
)
from app.graph.similarity import MAX_CANDIDATES, MAX_NAME, limit_statement, rank_candidates, too_broad
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.schemas.change_impact import ChangeImpactResult
from app.utils.fmea_graph import GraphRisk


def _node_query(node_type: str, product_line_codes: list[str] | None):
    """只展开指定类型的节点，避免把整张图传回应用。"""
    nodes = func.jsonb_array_elements(FMEADocument.graph_data["nodes"]).table_valued(
        column("value", JSONB)
    )
    node = nodes.c.value
    return (
        scoped_documents(product_line_codes)
        .with_only_columns(
            func.coalesce(node["id"].astext, "").label("node_id"),
            func.coalesce(node["name"].astext, "").label("name"),
            node["type"].astext.label("type"),
            cast(FMEADocument.fmea_id, String).label("fmea_id"),
            FMEADocument.document_no,
        )
        .select_from(FMEADocument)
        .join(nodes, true())
        .where(node["type"].astext == node_type)
    )


class JSONBRepository(FMEAGraphRepository):
    def __init__(self, db: AsyncSession):
        self._db = db

    async def get_impact_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        fmea = await self._get_fmea(fmea_id)
        if not fmea or not fmea.graph_data:
            return {"nodes": [], "edges": []}
        return trace_chain(fmea.graph_data.get("nodes", []), fmea.graph_data.get("edges", []),
                           node_id, upstream=False)

    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        fmea = await self._get_fmea(fmea_id)
        if not fmea or not fmea.graph_data:
            return {"nodes": [], "edges": []}
        return trace_chain(fmea.graph_data.get("nodes", []), fmea.graph_data.get("edges", []),
                           node_id, upstream=True)

    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        await limit_statement(self._db)
        # Count before filtering. A miss must have the same ceiling as a hit.
        nodes = _node_query(node_type, [product_line_code]).limit(MAX_CANDIDATES + 1).subquery()
        candidates = select(
            func.left(nodes.c.node_id, 257).label("node_id"),
            func.left(nodes.c.name, MAX_NAME + 1).label("name"),
            nodes.c.type, nodes.c.fmea_id, nodes.c.document_no,
            func.count().over().label("total"),
        ).subquery()
        name = candidates.c.name
        keyword = name_keyword.lower()
        # The C collation agrees with str.lower() for ASCII. Keep bounded
        # Unicode candidates for Python (final sigma, combining dot, etc.).
        query = select(candidates).where(or_(
            candidates.c.total > MAX_CANDIDATES,
            func.length(candidates.c.node_id) > 256,
            func.length(name) > MAX_NAME,
            func.octet_length(name) != func.length(name),
            func.strpos(func.lower(name.collate("C")), keyword) > 0,
        ))
        rows = (await self._db.execute(query)).mappings()
        matches = []
        for row in rows:
            if row["total"] > MAX_CANDIDATES or len(row["node_id"]) > 256 or len(row["name"]) > MAX_NAME:
                raise too_broad()
            if len(matches) < limit and keyword in row["name"].lower():
                match = dict(row)
                del match["total"]
                matches.append(match)
        return matches

    def _aggregate_stats(self, fmeas) -> dict:
        type_counts = Counter()
        modes = []
        for fmea in fmeas:
            data = fmea.graph_data or {}
            nodes = data.get("nodes", [])
            type_counts.update(n.get("type", "Unknown") for n in nodes)
            graph = GraphRisk(nodes, data.get("edges", []), getattr(fmea, "fmea_type", "PFMEA"))
            if len(graph.nodes) != len(nodes):
                # Legacy duplicate IDs could replay the same adjacency list for every mode.
                raise stats_too_broad()
            for node in nodes:
                if node.get("type") != "FailureMode":
                    continue
                if len(node["id"]) > 256 or len(node.get("name") or "") > MAX_NAME:
                    raise stats_too_broad()
                risk = graph.metrics(node["id"])
                modes.append({
                    "node_id": node["id"], "name": node.get("name", ""),
                    "fmea_id": str(fmea.fmea_id), "document_no": fmea.document_no,
                    "rpn": risk["rpn"], "ap": risk["ap"],
                })
        return risk_statistics(len(fmeas), dict(type_counts), modes)

    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        if not product_line_code or not product_line_code.strip():
            raise ValueError("product_line_code cannot be empty")
        return await self.get_global_stats([product_line_code])

    async def get_global_stats(self, product_line_codes: list[str] | None = None) -> dict:
        await limit_statement(self._db)
        # One statement / snapshot. Never preflight one version and then fetch
        # another. Count only a bounded set of IDs before returning any JSONB.
        doc = FMEADocument
        ids = scoped_documents(product_line_codes).with_only_columns(doc.fmea_id).limit(
            MAX_STATS_DOCUMENTS + 1
        ).cte("scope_ids")
        graph = doc.graph_data
        modes = func.jsonb_path_query_array(graph, cast('$.nodes[*].type ? (@ == "FailureMode")', JSONPATH))
        fits = and_(
            func.count() <= MAX_STATS_DOCUMENTS,
            func.sum(func.octet_length(cast(graph, Text))) <= MAX_STATS_BYTES,
            func.sum(func.coalesce(func.jsonb_array_length(graph["nodes"]), 0)) <= MAX_STATS_NODES,
            func.sum(func.coalesce(func.jsonb_array_length(graph["edges"]), 0)) <= MAX_STATS_EDGES,
            func.sum(func.jsonb_array_length(modes)) <= MAX_STATS_MODES,
        )
        budget = select(fits.label("fits")).select_from(ids).join(doc, doc.fmea_id == ids.c.fmea_id).cte("budget")
        # Left join leaves a null sentinel for an oversized scope, distinct
        # from an empty scope. Load only fields used by the risk calculator.
        query = (
            select(doc).select_from(ids).join(budget, true())
            .outerjoin(doc, and_(budget.c.fits, doc.fmea_id == ids.c.fmea_id))
            .options(load_only(doc.fmea_id, doc.document_no, doc.fmea_type, doc.graph_data))
        )
        fmeas = (await self._db.execute(query)).scalars().all()
        if fmeas and fmeas[0] is None:
            raise stats_too_broad()
        return await anyio.to_thread.run_sync(self._aggregate_stats, fmeas)

    async def _load_product_line_names(self, codes: set[str]) -> dict[str, str]:
        """批量加载产品线名称，避免 N+1。"""
        if not codes:
            return {}
        result = await self._db.execute(
            select(ProductLine.code, ProductLine.name).where(ProductLine.code.in_(codes))
        )
        return {row.code: row.name for row in result.all()}

    async def find_similar_nodes_advanced(
        self,
        node_type: str,
        query_text: str,
        product_line_codes: list[str] | None,
        limit: int = 10,
        min_similarity: float = 0.3,
    ) -> list[dict]:
        query = (
            _node_query(node_type, product_line_codes)
            .add_columns(FMEADocument.product_line_code)
            .where(FMEADocument.status == "approved")
        )

        # Read one sentinel row/character beyond each limit. Refuse overflow
        # rather than claiming the first subset contains the global top matches.
        candidates = query.limit(MAX_CANDIDATES + 1).subquery()
        query = select(
            func.left(candidates.c.node_id, 257).label("node_id"),
            func.left(candidates.c.name, MAX_NAME + 1).label("name"),
            candidates.c.type, candidates.c.fmea_id, candidates.c.document_no, candidates.c.product_line_code,
        )
        rows = (await self._db.execute(query)).mappings().all()
        top = await rank_candidates(rows, query_text, limit, min_similarity)
        names = await self._load_product_line_names({row["product_line_code"] for row in top})
        for row in top:
            code = row["product_line_code"]
            row["product_line_name"] = names.get(code, code)
        return top

    async def _get_fmea(self, fmea_id: uuid.UUID) -> FMEADocument | None:
        result = await self._db.execute(
            select(FMEADocument).where(FMEADocument.fmea_id == fmea_id)
        )
        return result.scalar_one_or_none()

    async def analyze_change_impact(
        self,
        fmea_id: uuid.UUID,
        node_id: str,
        change_type: str,
        field_name: str | None,
        new_value: str | None,
    ) -> ChangeImpactResult:
        if change_type == "attribute" and field_name in ("name", "description"):
            return empty_impact()
        fmea = await self._get_fmea(fmea_id)
        if not fmea or not fmea.graph_data:
            return empty_impact()
        data = fmea.graph_data
        return analyze_impact(
            data.get("nodes", []), data.get("edges", []), fmea.fmea_type,
            node_id, change_type, field_name, new_value,
        )
