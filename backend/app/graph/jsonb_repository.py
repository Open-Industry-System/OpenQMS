"""JSONB 实现：从 PostgreSQL graph_data JSONB 字段执行图查询。

通过 GRAPH_REPOSITORY=jsonb 选择，直接读取业务库。
"""
import uuid
from collections import Counter, deque

from sqlalchemy import String, cast, column, func, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.graph.change_impact import analyze_impact, empty_impact
from app.graph.repository import FMEAGraphRepository, risk_statistics, scoped_documents
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.schemas.change_impact import ChangeImpactResult
from app.utils.fmea_graph import GraphRisk
from app.graph.similarity import MAX_CANDIDATES, MAX_NAME, rank_candidates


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
        return self._trace_chain(fmea.graph_data, node_id, direction="downstream")

    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        fmea = await self._get_fmea(fmea_id)
        if not fmea or not fmea.graph_data:
            return {"nodes": [], "edges": []}
        return self._trace_chain(fmea.graph_data, node_id, direction="upstream")

    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        query = _node_query(node_type, [product_line_code])
        keyword = name_keyword.lower()
        # 有大小写的字符沿用 Python 匹配。İ 小写会额外产生组合上点，也不能提前截断。
        if keyword == name_keyword.upper() and "\u0307" not in keyword and "\0" not in keyword:
            query = query.where(func.strpos(query.selected_columns.name, keyword) > 0).limit(limit)
            return [dict(row) for row in (await self._db.execute(query)).mappings()]

        rows = (await self._db.execute(query)).mappings()
        matches = []
        for row in rows:
            if keyword in row["name"].lower():
                matches.append(dict(row))
                if len(matches) >= limit:
                    break
        return matches

    def _aggregate_stats(self, fmeas) -> dict:
        type_counts = Counter()
        modes = []
        for fmea in fmeas:
            data = fmea.graph_data or {}
            nodes = data.get("nodes", [])
            type_counts.update(n.get("type", "Unknown") for n in nodes)
            graph = GraphRisk(nodes, data.get("edges", []), getattr(fmea, "fmea_type", "PFMEA"))
            for node in nodes:
                if node.get("type") != "FailureMode":
                    continue
                risk = graph.metrics(node["id"])
                modes.append({
                    "node_id": node["id"], "name": node.get("name", ""),
                    "fmea_id": str(fmea.fmea_id), "document_no": fmea.document_no,
                    "rpn": risk["rpn"], "ap": risk["ap"],
                })
        return risk_statistics(len(fmeas), dict(type_counts), modes)

    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        query = scoped_documents([product_line_code])
        result = await self._db.execute(query)
        fmeas = result.scalars().all()
        return self._aggregate_stats(fmeas)

    async def get_global_stats(self, product_line_codes: list[str] | None = None) -> dict:
        query = scoped_documents(product_line_codes)
        result = await self._db.execute(query)
        fmeas = result.scalars().all()
        return self._aggregate_stats(fmeas)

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

    def _trace_chain(self, graph_data: dict, start_node_id: str, direction: str) -> dict:
        """BFS 遍历图，收集影响链或原因链。"""
        nodes = graph_data.get("nodes", [])
        edges = graph_data.get("edges", [])
        node_map = {n["id"]: n for n in nodes}

        visited_nodes = set()
        result_nodes = []
        result_edges = []
        seen_edge_keys = set()
        queue = deque([start_node_id])

        while queue:
            current = queue.popleft()
            if current in visited_nodes:
                continue
            visited_nodes.add(current)
            if current in node_map:
                result_nodes.append(node_map[current])

            for idx, edge in enumerate(edges):
                src = edge.get("source", "")
                tgt = edge.get("target", "")
                edge_type = edge.get("type", "")
                # 用 (source, target, type, index) 做唯一标识，因为 edge 没有 id 字段
                edge_key = (src, tgt, edge_type, idx)

                if direction == "downstream" and src == current and edge_key not in seen_edge_keys:
                    seen_edge_keys.add(edge_key)
                    result_edges.append({"source": src, "target": tgt, "type": edge_type, "_key": edge_key})
                    queue.append(tgt)
                elif direction == "upstream" and tgt == current and edge_key not in seen_edge_keys:
                    seen_edge_keys.add(edge_key)
                    result_edges.append({"source": src, "target": tgt, "type": edge_type, "_key": edge_key})
                    queue.append(src)

        # 去掉内部 _key
        for e in result_edges:
            e.pop("_key", None)

        return {"nodes": result_nodes, "edges": result_edges}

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
