"""Neo4j 实现：使用 Cypher 查询图投影。

需要 worker 同步完成后数据才可用。
"""
import uuid

from neo4j import AsyncDriver
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.graph.change_impact import analyze_impact, empty_impact
from app.graph.repository import FMEAGraphRepository, risk_statistics, scoped_documents
from app.models.fmea import FMEADocument
from app.schemas.change_impact import ChangeImpactResult
from app.utils.fmea_graph import best_risk, mode_severity, rating_or_zero, read_effect_severity
from app.utils.similarity import compute_similarity


class Neo4jRepository(FMEAGraphRepository):
    def __init__(self, driver: AsyncDriver, db: AsyncSession | None = None):
        self._driver = driver
        self._db = db

    async def _visible_documents(self, codes: list[str] | None, *, approved=False):
        # A projection may lag a reassignment or deletion. Match the live ID/line pair
        # before counting or ranking results. Direct SPC calls only use single-line search.
        if codes is None or self._db is None:
            return None
        if not codes:
            return {}
        query = scoped_documents(codes).with_only_columns(FMEADocument.fmea_id, FMEADocument.product_line_code)
        if approved:
            query = query.where(FMEADocument.status == "approved")
        return {str(doc_id): code for doc_id, code in await self._db.execute(query)}

    async def get_impact_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(
                "MATCH path = (start:GraphNode {fmea_id: $fmea_id, node_id: $node_id})"
                "-[*1..3]->(end:GraphNode) "
                "RETURN nodes(path) AS ns, relationships(path) AS rs",
                fmea_id=str(fmea_id), node_id=node_id,
            )
            return await self._path_result_to_dict(result)

    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(
                "MATCH path = (start:GraphNode {fmea_id: $fmea_id, node_id: $node_id})"
                "<-[*1..3]-(end:GraphNode) "
                "RETURN nodes(path) AS ns, relationships(path) AS rs",
                fmea_id=str(fmea_id), node_id=node_id,
            )
            return await self._path_result_to_dict(result)

    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(
                "MATCH (n:GraphNode) "
                "WHERE n.type = $node_type AND n.product_line_code = $product_line_code "
                "AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code) "
                "AND toLower(n.name) CONTAINS toLower($keyword) "
                "MATCH (d:FMEDocument) WHERE d.fmea_id = n.fmea_id "
                "RETURN n.node_id AS node_id, n.name AS name, n.type AS type, "
                "n.fmea_id AS fmea_id, d.document_no AS document_no "
                "LIMIT $limit",
                node_type=node_type, product_line_code=product_line_code,
                keyword=name_keyword, limit=limit, visible=await self._visible_documents([product_line_code]),
            )
            records = await result.data()
            return records

    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        if not product_line_code or not product_line_code.strip():
            raise ValueError("product_line_code cannot be empty")
        return await self.get_global_stats([product_line_code])

    async def get_global_stats(self, product_line_codes: list[str] | None = None) -> dict:
        params = {"codes": product_line_codes, "visible": await self._visible_documents(product_line_codes)}
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            types = await session.run(
                "MATCH (n:GraphNode) WHERE ($codes IS NULL OR n.product_line_code IN $codes) "
                "AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code) "
                "RETURN n.type AS type, count(*) AS cnt ORDER BY cnt DESC",
                **params,
            )
            type_counts = {r["type"]: r["cnt"] for r in await types.data()}
            # Keep the cause bound until its first control has been selected.
            result = await session.run(
                """
                MATCH (doc:FMEDocument)-[:HAS_NODE]->(fm:GraphNode {type: 'FailureMode'})
                WHERE ($codes IS NULL OR fm.product_line_code IN $codes)
                  AND ($visible IS NULL OR $visible[fm.fmea_id] = fm.product_line_code)
                  AND doc.fmea_id = fm.fmea_id AND doc.product_line_code = fm.product_line_code
                OPTIONAL MATCH (fm)-[:EFFECT_OF]->(e:GraphNode {type: 'FailureEffect'})
                WHERE e.fmea_id = fm.fmea_id
                WITH doc, fm, collect(e{.risk_severity, .severity, .severity_plant,
                                        .severity_customer, .severity_user}) AS effects
                OPTIONAL MATCH (fm)-[md:DETECTED_BY]->(fallback:GraphNode)
                WHERE fallback.fmea_id = fm.fmea_id
                WITH doc, fm, effects, fallback ORDER BY md.edge_index
                WITH doc, fm, effects, head(collect(fallback)) AS first_mode_control
                OPTIONAL MATCH (cause:GraphNode {type: 'FailureCause'})-[rc:CAUSE_OF]->(fm)
                WHERE cause.fmea_id = fm.fmea_id
                OPTIONAL MATCH (cause)-[cd:DETECTED_BY]->(control:GraphNode)
                WHERE control.fmea_id = fm.fmea_id
                WITH doc, fm, effects, first_mode_control, rc, cause, control ORDER BY cd.edge_index
                WITH doc, fm, effects, rc, cause, first_mode_control,
                     coalesce(head(collect(control)), first_mode_control) AS first_control
                ORDER BY rc.edge_index
                RETURN fm.node_id AS node_id, fm.name AS name, fm.fmea_id AS fmea_id,
                       doc.document_no AS document_no, doc.fmea_type AS fmea_type, effects,
                       collect([cause.occurrence, first_control.detection]) AS pairs
                """,
                **params,
            )
            modes = []
            for record in await result.data():
                fmea_type = record.pop("fmea_type")
                severity = mode_severity(
                    e["risk_severity"] if e.get("risk_severity") is not None
                    else read_effect_severity(e, fmea_type)
                    for e in record.pop("effects")
                )
                pairs = ((rating_or_zero(o), rating_or_zero(d)) for o, d in record.pop("pairs"))
                risk = best_risk(severity, pairs)
                modes.append({**record, "rpn": risk["rpn"], "ap": risk["ap"]})

            docs = await session.run(
                "MATCH (d:FMEDocument) WHERE ($codes IS NULL OR d.product_line_code IN $codes) "
                "AND ($visible IS NULL OR $visible[d.fmea_id] = d.product_line_code) "
                "RETURN count(*) AS cnt",
                **params,
            )
            counts = await docs.data()
            return risk_statistics(counts[0]["cnt"] if counts else 0, type_counts, modes)

    async def find_similar_nodes_advanced(
        self,
        node_type: str,
        query_text: str,
        product_line_codes: list[str] | None,
        limit: int = 10,
        min_similarity: float = 0.3,
    ) -> list[dict]:
        if product_line_codes == []:
            return []
        visible = await self._visible_documents(product_line_codes, approved=True)
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            cypher = """
            MATCH (d:FMEDocument)-[:HAS_NODE]->(n:GraphNode {type: $node_type})
            WHERE d.status = 'approved' AND d.product_line_code = n.product_line_code
              AND d.fmea_id = n.fmea_id
              AND ($codes IS NULL OR n.product_line_code IN $codes)
              AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code)
            RETURN n.node_id AS node_id, n.name AS name, n.type AS type,
                   n.fmea_id AS fmea_id, n.product_line_code AS product_line_code,
                   d.document_no AS document_no,
                   d.product_line_name AS product_line_name
            """
            result = await session.run(cypher, codes=product_line_codes, visible=visible, node_type=node_type)
            records = await result.data()

            matches = []
            for r in records:
                score, reason = compute_similarity(query_text, r.get("name", ""))
                if score >= min_similarity:
                    matches.append({
                        "node_id": r.get("node_id", ""),
                        "name": r.get("name", ""),
                        "type": node_type,
                        "fmea_id": r.get("fmea_id", ""),
                        "document_no": r.get("document_no"),
                        "product_line_code": r.get("product_line_code"),
                        "product_line_name": r.get("product_line_name", r.get("product_line_code")),
                        "similarity_score": round(score, 3),
                        "match_reason": reason,
                    })
            matches.sort(key=lambda x: x["similarity_score"], reverse=True)
            return matches[:limit]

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
        # Limit the projection to the five-hop neighbourhood. Direction and
        # scoring are resolved by the same traversal used for JSONB.
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(
                """
                MATCH (doc:FMEDocument {fmea_id: $fid})-[:HAS_NODE]->(start:GraphNode {fmea_id: $fid, node_id: $nid})
                MATCH p = (start)-[*0..5]-(n:GraphNode)
                WHERE all(x IN nodes(p) WHERE x:GraphNode AND x.fmea_id = $fid)
                WITH DISTINCT doc, n
                OPTIONAL MATCH (n)-[r]->(b:GraphNode {fmea_id: $fid})
                WITH doc, n, r, b ORDER BY r.edge_index
                RETURN doc.fmea_type AS kind,
                       collect(DISTINCT n{id: n.node_id, .name, .type, .occurrence, .detection,
                                          .risk_severity, .severity, .severity_plant,
                                          .severity_customer, .severity_user}) AS nodes,
                       collect(r{source: n.node_id, target: b.node_id, type: type(r)}) AS edges
                """,
                fid=str(fmea_id), nid=node_id,
            )
            data = await result.single()
        if not data:
            return empty_impact()
        for node in data["nodes"]:
            if node["risk_severity"] is not None:
                node["severity"] = node["risk_severity"]
                for key in ("severity_plant", "severity_customer", "severity_user"):
                    node.pop(key, None)
        return analyze_impact(data["nodes"], data["edges"], data["kind"], node_id, change_type, field_name, new_value)

    async def _path_result_to_dict(self, result) -> dict:
        """将 Neo4j path 查询结果转为 {nodes, edges} dict。"""
        nodes = []
        edges = []
        seen_node_ids = set()
        seen_edge_ids = set()

        records = await result.data()
        for record in records:
            ns = record.get("ns", [])
            rs = record.get("rs", [])
            for node in ns:
                props = dict(node)
                nid = props.get("node_id")
                if nid and nid not in seen_node_ids:
                    seen_node_ids.add(nid)
                    props.pop("risk_severity", None)
                    nodes.append(props)
            for rel in rs:
                edge_key = (rel.start_node.id, rel.end_node.id, rel.type)
                if edge_key not in seen_edge_ids:
                    seen_edge_ids.add(edge_key)
                    edges.append({
                        "source": dict(rel.start_node).get("node_id", ""),
                        "target": dict(rel.end_node).get("node_id", ""),
                        "type": rel.type,
                    })

        return {"nodes": nodes, "edges": edges}
