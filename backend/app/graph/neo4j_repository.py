"""Neo4j 实现：使用 Cypher 查询图投影。

需要 worker 同步完成后数据才可用。
"""
import uuid

from neo4j import AsyncDriver, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.fmea_limits import MAX_DEGREE, MAX_EDGES, MAX_NODES
from app.graph.chain import trace_chain
from app.graph.change_impact import analyze_impact, empty_impact
from app.graph.repository import (
    MAX_STATS_DOCUMENTS, MAX_STATS_EDGES, MAX_STATS_MODES, MAX_STATS_NODES,
    FMEAGraphRepository, risk_statistics, scoped_documents, stats_too_broad,
)
from app.graph.similarity import MAX_CANDIDATES, MAX_NAME, QUERY_SECONDS, limit_statement, rank_candidates, too_broad
from app.models.fmea import FMEADocument
from app.schemas.change_impact import ChangeImpactResult
from app.utils.fmea_graph import best_risk, mode_severity, rating_or_zero, read_effect_severity


class Neo4jRepository(FMEAGraphRepository):
    def __init__(self, driver: AsyncDriver, db: AsyncSession | None = None):
        self._driver = driver
        self._db = db

    async def _visible_documents(self, codes: list[str] | None, *, approved=False, cap=MAX_CANDIDATES):
        # A projection may lag a reassignment or deletion. Match the live ID/line pair
        # before counting or ranking results. Direct SPC calls only use single-line search.
        if codes is None or self._db is None:
            return None
        if not codes:
            return {}
        await limit_statement(self._db)
        query = scoped_documents(codes).with_only_columns(FMEADocument.fmea_id, FMEADocument.product_line_code)
        if approved:
            query = query.where(FMEADocument.status == "approved")
        return {str(doc_id): code for doc_id, code in await self._db.execute(query.limit(cap + 1))}

    async def get_impact_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        return await self._read_chain(fmea_id, node_id, upstream=False)

    async def get_cause_chain(self, fmea_id: uuid.UUID, node_id: str) -> dict:
        return await self._read_chain(fmea_id, node_id, upstream=True)

    async def _read_chain(self, fmea_id: uuid.UUID, node_id: str, *, upstream: bool) -> dict:
        # Read one bounded document instead of enumerating all paths. Limit
        # before aggregation and keep a sentinel row to reject partial answers.
        query = Query("""
            CALL () {
                MATCH (n:GraphNode {fmea_id: $fid})
                WITH n LIMIT $node_limit
                RETURN collect(properties(n)) AS nodes
            }
            CALL () {
                MATCH (a:GraphNode {fmea_id: $fid})-[r]->(b:GraphNode {fmea_id: $fid})
                WITH a, r, b LIMIT $edge_limit
                RETURN collect({source: a.node_id, target: b.node_id, type: type(r)}) AS edges
            }
            RETURN nodes, edges
        """, timeout=QUERY_SECONDS)
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(query, fid=str(fmea_id), node_limit=MAX_NODES + 1,
                                       edge_limit=MAX_EDGES + 1)
            record = await result.single()
        return trace_chain(record["nodes"], record["edges"], node_id, upstream=upstream, projection=True)

    async def find_similar_nodes(
        self, node_type: str, name_keyword: str, product_line_code: str, limit: int = 20
    ) -> list[dict]:
        visible = await self._visible_documents([product_line_code], cap=MAX_CANDIDATES)
        if visible and len(visible) > MAX_CANDIDATES:
            raise too_broad()
        query = Query("""
            MATCH (d:FMEDocument)-[:HAS_NODE]->(n:GraphNode)
            WHERE n.type = $node_type AND n.product_line_code = $product_line_code
              AND d.fmea_id = n.fmea_id AND d.product_line_code = n.product_line_code
              AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code)
            WITH n, d LIMIT $candidate_limit
            RETURN left(n.node_id, 257) AS node_id, left(n.name, $max_name) AS name,
                   n.type AS type, n.fmea_id AS fmea_id, d.document_no AS document_no,
                   toLower(n.name) CONTAINS toLower($keyword) AS matched
        """, timeout=QUERY_SECONDS)
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            result = await session.run(
                query, node_type=node_type, product_line_code=product_line_code,
                keyword=name_keyword, visible=visible, candidate_limit=MAX_CANDIDATES + 1, max_name=MAX_NAME + 1,
            )
            records = await result.data()
        if len(records) > MAX_CANDIDATES or any(
            len(r["node_id"]) > 256 or len(r["name"] or "") > MAX_NAME for r in records
        ):
            raise too_broad()
        matches = []
        for row in records:
            if row.pop("matched"):
                matches.append(row)
                if len(matches) >= limit:
                    break
        return matches

    async def get_cross_fmea_stats(self, product_line_code: str) -> dict:
        if not product_line_code or not product_line_code.strip():
            raise ValueError("product_line_code cannot be empty")
        return await self.get_global_stats([product_line_code])

    async def get_global_stats(self, product_line_codes: list[str] | None = None) -> dict:
        visible = await self._visible_documents(product_line_codes, cap=MAX_STATS_DOCUMENTS)
        if visible and len(visible) > MAX_STATS_DOCUMENTS:
            raise stats_too_broad()
        params = {"codes": product_line_codes, "visible": visible}
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            docs = await session.run(Query("""
                MATCH (d:FMEDocument) WHERE ($codes IS NULL OR d.product_line_code IN $codes)
                  AND ($visible IS NULL OR $visible[d.fmea_id] = d.product_line_code)
                WITH d LIMIT $doc_limit
                RETURN count(*) AS cnt
            """, timeout=QUERY_SECONDS), **params, doc_limit=MAX_STATS_DOCUMENTS + 1)
            counts = await docs.data()
            total = counts[0]["cnt"] if counts else 0
            if total > MAX_STATS_DOCUMENTS:
                raise stats_too_broad()

            types = await session.run(Query("""
                MATCH (n:GraphNode) WHERE ($codes IS NULL OR n.product_line_code IN $codes)
                  AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code)
                WITH n LIMIT $node_limit
                RETURN n.type AS type, count(*) AS cnt, sum(COUNT { (n)-->() }) AS edges
            """, timeout=QUERY_SECONDS), **params, node_limit=MAX_STATS_NODES + 1)
            rows = await types.data()
            type_counts = {r["type"]: r["cnt"] for r in rows}
            if (sum(type_counts.values()) > MAX_STATS_NODES
                    or type_counts.get("FailureMode", 0) > MAX_STATS_MODES
                    or sum(r["edges"] for r in rows) > MAX_STATS_EDGES):
                raise stats_too_broad()

            # Limit again before relationship expansion: the projection can
            # change after counting. Never multiply effects by causes.
            result = await session.run(Query("""
                MATCH (doc:FMEDocument)-[:HAS_NODE]->(fm:GraphNode {type: 'FailureMode'})
                WHERE ($codes IS NULL OR fm.product_line_code IN $codes)
                  AND ($visible IS NULL OR $visible[fm.fmea_id] = fm.product_line_code)
                  AND doc.fmea_id = fm.fmea_id AND doc.product_line_code = fm.product_line_code
                WITH doc, fm LIMIT $mode_limit
                CALL (fm) {
                    MATCH (fm)-[:EFFECT_OF]->(e:GraphNode {type: 'FailureEffect'})
                    WHERE e.fmea_id = fm.fmea_id
                    WITH e LIMIT $degree_limit
                    RETURN collect(e{.risk_severity, .severity, .severity_plant,
                                     .severity_customer, .severity_user}) AS effects
                }
                CALL (fm) {
                    OPTIONAL MATCH (fm)-[md:DETECTED_BY]->(fallback:GraphNode)
                    WHERE fallback.fmea_id = fm.fmea_id
                    RETURN fallback ORDER BY md.edge_index LIMIT 1
                }
                CALL (fm, fallback) {
                    OPTIONAL MATCH (cause:GraphNode {type: 'FailureCause'})-[rc:CAUSE_OF]->(fm)
                    WHERE cause.fmea_id = fm.fmea_id
                    WITH cause, rc, fallback ORDER BY rc.edge_index LIMIT $degree_limit
                    CALL (cause) {
                        OPTIONAL MATCH (cause)-[cd:DETECTED_BY]->(control:GraphNode)
                        WHERE control.fmea_id = cause.fmea_id
                        RETURN control ORDER BY cd.edge_index LIMIT 1
                    }
                    WITH cause, coalesce(control, fallback) AS first_control, rc ORDER BY rc.edge_index
                    RETURN collect([cause.occurrence, first_control.detection]) AS pairs
                }
                RETURN left(fm.node_id, 257) AS node_id, left(fm.name, $max_name) AS name,
                       fm.fmea_id AS fmea_id, doc.document_no AS document_no,
                       doc.fmea_type AS fmea_type, effects, pairs
            """, timeout=QUERY_SECONDS), **params, mode_limit=MAX_STATS_MODES + 1,
                max_name=MAX_NAME + 1, degree_limit=MAX_DEGREE + 1)
            records = await result.data()
        if len(records) > MAX_STATS_MODES:
            raise stats_too_broad()
        modes = []
        for record in records:
            if (len(record["node_id"]) > 256 or len(record["name"]) > MAX_NAME
                    or len(record["effects"]) > MAX_DEGREE or len(record["pairs"]) > MAX_DEGREE):
                raise stats_too_broad()
            fmea_type = record.pop("fmea_type")
            severity = mode_severity(
                e["risk_severity"] if e.get("risk_severity") is not None
                else read_effect_severity(e, fmea_type)
                for e in record.pop("effects")
            )
            pairs = ((rating_or_zero(o), rating_or_zero(d)) for o, d in record.pop("pairs"))
            risk = best_risk(severity, pairs)
            modes.append({**record, "rpn": risk["rpn"], "ap": risk["ap"]})
        return risk_statistics(total, type_counts, modes)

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
        if visible and len(visible) > MAX_CANDIDATES:
            raise too_broad()
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            cypher = """
            MATCH (d:FMEDocument)-[:HAS_NODE]->(n:GraphNode {type: $node_type})
            WHERE d.status = 'approved' AND d.product_line_code = n.product_line_code
              AND d.fmea_id = n.fmea_id
              AND ($codes IS NULL OR n.product_line_code IN $codes)
              AND ($visible IS NULL OR $visible[n.fmea_id] = n.product_line_code)
            RETURN left(n.node_id, 257) AS node_id, left(n.name, $max_name) AS name, n.type AS type,
                   n.fmea_id AS fmea_id, n.product_line_code AS product_line_code,
                   d.document_no AS document_no,
                   coalesce(d.product_line_name, n.product_line_code) AS product_line_name
            LIMIT $candidate_limit
            """
            result = await session.run(cypher, codes=product_line_codes, visible=visible, node_type=node_type,
                                       max_name=MAX_NAME + 1, candidate_limit=MAX_CANDIDATES + 1)
            records = await result.data()
        return await rank_candidates(records, query_text, limit, min_similarity)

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
