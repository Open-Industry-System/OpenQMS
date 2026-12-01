"""GraphProjectionService: maps FMEA JSONB graph_data to Neo4j Cypher statements.

The core is build_cypher_sync(): given the full data of one FMEA document it produces a list of
(Cypher, params) tuples; the worker executes them one by one for an idempotent projection.
"""
import json
import logging
import uuid
from typing import Any

from app.config import settings
from app.core.tenant_transaction import require_single_tenant_global_feature

logger = logging.getLogger(__name__)

# ── allowlist: keeps user input out of Cypher ──

ALLOWED_NODE_TYPES: set[str] = {
    "ProcessItem", "System", "ProcessStep", "Subsystem",
    "ProcessWorkElement", "Component",
    "ProcessItemFunction", "ProcessStepFunction", "ProcessWorkElementFunction",
    "Function",
    "FailureMode", "FailureEffect", "FailureCause",
    "PreventionControl", "DetectionControl",
    "RecommendedAction",
}

NODE_TYPE_LABEL_MAP: dict[str, str] = {
    "PreventionControl": "Control",
    "DetectionControl": "Control",
    # other types keep their name
}

ALLOWED_EDGE_TYPES: set[str] = {
    "HAS_PROCESS_STEP", "HAS_WORK_ELEMENT", "HAS_FUNCTION",
    "FUNCTION_MAPPED_TO", "HAS_FAILURE_MODE",
    "EFFECT_OF", "CAUSE_OF",
    "PREVENTED_BY", "DETECTED_BY", "OPTIMIZED_BY",
    "HAS_NODE",
    "HAS_CHILD",
}


def _node_properties(node: dict) -> dict[str, Any]:
    """Extract Neo4j node properties from a GraphNode JSONB."""
    props: dict[str, Any] = {
        "node_id": node["id"],
        "name": node.get("name", ""),
        "type": node["type"],
    }
    for key in ("process_number", "classification", "requirement", "specification",
                "severity", "occurrence", "detection", "ap",
                "revised_severity", "revised_occurrence", "revised_detection", "revised_ap",
                "severity_plant", "severity_customer", "severity_user",
                "responsible", "due_date", "status", "action_taken", "completion_date"):
        val = node.get(key)
        if val is not None and val != 0 and val != "":
            props[key] = val

    if isinstance(node.get("characteristics"), list):
        props["characteristics_json"] = json.dumps(
            node["characteristics"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    if node["type"] in ("PreventionControl", "DetectionControl"):
        props["control_type"] = "prevention" if node["type"] == "PreventionControl" else "detection"

    return props


def build_cypher_sync(
    fmea_id: str,
    document_no: str,
    title: str,
    fmea_type: str,
    product_line_code: str,
    product_line_name: str,
    status: str,
    version: int,
    graph_data: dict,
) -> list[tuple[str, dict]]:
    """Generate the complete sequence of Neo4j projection Cypher statements for one FMEA document.

    Strategy: generate simple, parameterized Cypher statements one by one (no dynamic string building of labels/relationship types).
    Each (cypher, params) is an independent statement executed in order in the same Neo4j transaction.

    Returns: [(cypher, params), ...] — executing them in order in one Neo4j write transaction is an idempotent sync.
    """
    statements: list[tuple[str, dict]] = []

    # Step 1: DELETE existing projection for this fmea_id
    statements.append((
        "MATCH (n) WHERE n.fmea_id = $fmea_id DETACH DELETE n",
        {"fmea_id": fmea_id},
    ))

    nodes = graph_data.get("nodes", [])
    edges = graph_data.get("edges", [])

    if not nodes:
        return statements

    # Step 2: CREATE FMEDocument node
    statements.append((
        "CREATE (d:FMEDocument {fmea_id: $fmea_id, document_no: $document_no, "
        "title: $title, fmea_type: $fmea_type, product_line_code: $product_line_code, "
        "product_line_name: $product_line_name, "
        "status: $status, version: $version})",
        {
            "fmea_id": fmea_id,
            "document_no": document_no,
            "title": title,
            "fmea_type": fmea_type,
            "product_line_code": product_line_code,
            "product_line_name": product_line_name,
            "status": status,
            "version": version,
        },
    ))

    # Step 3: CREATE each GraphNode (one by one; labels from the allowlist are concatenated directly)
    for node in nodes:
        raw_type = node.get("type", "")
        if raw_type not in ALLOWED_NODE_TYPES:
            logger.warning(f"Skipping unknown node type: {raw_type}")
            continue

        label = NODE_TYPE_LABEL_MAP.get(raw_type, raw_type)
        props = _node_properties(node)
        props["fmea_id"] = fmea_id
        props["product_line_code"] = product_line_code

        statements.append((
            f"CREATE (n:GraphNode:{label}) SET n += $props",
            {"props": props},
        ))

        # Step 3b: CREATE (:FMEDocument)-[:HAS_NODE]->(:GraphNode)
        statements.append((
            "MATCH (d:FMEDocument {fmea_id: $fmea_id}), "
            "(n:GraphNode {fmea_id: $fmea_id, node_id: $node_id}) "
            "CREATE (d)-[:HAS_NODE]->(n)",
            {"fmea_id": fmea_id, "node_id": node["id"]},
        ))

    # Step 4: CREATE edges — MATCH by (fmea_id, node_id) for exact binding
    # edge_index keeps the original order so Neo4j queries with ORDER BY rel.edge_index reliably get the first one
    node_ids = {n["id"] for n in nodes if n.get("type") in ALLOWED_NODE_TYPES}
    for edge_idx, edge in enumerate(edges):
        edge_type = edge.get("type", "")
        source = edge.get("source", "")
        target = edge.get("target", "")

        if edge_type not in ALLOWED_EDGE_TYPES:
            logger.warning(f"Skipping unknown edge type: {edge_type}")
            continue
        if source not in node_ids or target not in node_ids:
            continue

        statements.append((
            f"MATCH (s:GraphNode {{fmea_id: $fmea_id, node_id: $source}}), "
            f"(t:GraphNode {{fmea_id: $fmea_id, node_id: $target}}) "
            f"CREATE (s)-[:{edge_type} {{edge_index: $edge_index}}]->(t)",
            {"fmea_id": fmea_id, "source": source, "target": target, "edge_index": edge_idx},
        ))

    return statements


class GraphProjectionService:
    """JSONB → Neo4j projection service."""

    def __init__(self, neo4j_driver, db_session_factory):
        self._driver = neo4j_driver
        self._session_factory = db_session_factory

    async def sync_fmea_to_neo4j(self, fmea_id: uuid.UUID) -> None:
        """Read the FMEA from PG -> generate Cypher -> execute in Neo4j."""
        from sqlalchemy import select

        from app.models.fmea import FMEADocument
        from app.models.product_line import ProductLine

        async with self._session_factory() as db:
            result = await db.execute(
                select(FMEADocument).where(FMEADocument.fmea_id == fmea_id)
            )
            fmea = result.scalar_one_or_none()
            if fmea is None:
                return

            # load the product line name
            pl_result = await db.execute(
                select(ProductLine.name).where(ProductLine.code == fmea.product_line_code)
            )
            product_line_name = pl_result.scalar_one_or_none() or fmea.product_line_code

        statements = build_cypher_sync(
            fmea_id=str(fmea.fmea_id),
            document_no=fmea.document_no,
            title=fmea.title,
            fmea_type=fmea.fmea_type,
            product_line_code=fmea.product_line_code,
            product_line_name=product_line_name,
            status=fmea.status,
            version=fmea.version,
            graph_data=fmea.graph_data or {"nodes": [], "edges": []},
        )

        async def _tx(tx):
            for cypher, params in statements:
                result = await tx.run(cypher, params)
                await result.consume()  # make sure every statement completes and check for errors

        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            await session.execute_write(_tx)

    async def delete_fmea_projection(self, fmea_id: uuid.UUID) -> None:
        """Delete all projected nodes of this FMEA from Neo4j (the FMEA row was deleted from PG)."""

        async def _tx(tx):
            result = await tx.run(
                "MATCH (n) WHERE n.fmea_id = $fmea_id DETACH DELETE n",
                {"fmea_id": str(fmea_id)},
            )
            await result.consume()

        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            await session.execute_write(_tx)

    async def full_rebuild(self) -> dict:
        """Full rebuild: clear Neo4j + sync every FMEA one by one."""
        require_single_tenant_global_feature("global graph rebuild")
        from sqlalchemy import func, select

        from app.models.fmea import FMEADocument

        total = 0
        synced = 0
        failed = 0

        # clear Neo4j
        async with self._driver.session(database=settings.NEO4J_DATABASE) as session:
            await session.run("MATCH (n) DETACH DELETE n")

        # recreate constraints
        from app.graph.neo4j_driver import ensure_constraints
        await ensure_constraints()

        # iterate all FMEA
        async with self._session_factory() as db:
            count_result = await db.execute(select(func.count(FMEADocument.fmea_id)))
            total = count_result.scalar() or 0

            result = await db.execute(select(FMEADocument))
            fmeas = result.scalars().all()

        for fmea in fmeas:
            try:
                await self.sync_fmea_to_neo4j(fmea.fmea_id)
                synced += 1
            except Exception:
                failed += 1

        return {"total": total, "synced": synced, "failed": failed}
