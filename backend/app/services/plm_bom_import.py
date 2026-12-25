"""Import BOM relationships and FMEA trace links in the same edit transaction."""
import uuid
from collections import defaultdict, deque
from copy import deepcopy

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.factory_scope import authorize_object
from app.core.fmea_limits import check_graph_limits
from app.core.permissions import Module, PermissionLevel
from app.models.fmea import FMEADocument
from app.models.plm import PLMBOM, PLMConnection, PLMPart, PLMPartFMEALink
from app.schemas.plm import BOMImportRequest
from app.services.fmea_service import _apply_fmea_update


async def import_bom_graph(
    db: AsyncSession, scope: RequestScope, connection_id: uuid.UUID, part_number: str,
    req: BOMImportRequest, revision: str, bom_revision: str,
) -> dict:
    conn = await authorize_object(
        db, scope, PLMConnection, connection_id, Module.PLM, PermissionLevel.EDIT, lock=True,
    )
    fmea = await authorize_object(
        db, scope, FMEADocument, req.fmea_id, Module.FMEA, PermissionLevel.EDIT, lock=True,
    )
    if conn.factory_id != fmea.factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if not conn.product_line_code or conn.product_line_code != fmea.product_line_code:
        raise HTTPException(status_code=400, detail="PLM and FMEA product lines must match")
    if fmea.status not in ("draft", "rework") or fmea.lock_version != req.lock_version:
        raise HTTPException(status_code=409, detail="FMEA state or version changed")

    # Fetch all BOM rows for this connection
    bom_result = await db.execute(
        select(PLMBOM).where(
            PLMBOM.connection_id == connection_id,
            PLMBOM.bom_revision == bom_revision,
            PLMBOM.factory_id == conn.factory_id,
            or_(PLMBOM.product_line_code.is_(None), PLMBOM.product_line_code == conn.product_line_code),
        )
    )
    all_boms = [
        bom for bom in bom_result.scalars().all()
        if bom.bom_revision == bom_revision
    ]

    # Build adjacency: parent -> list of child BOM rows
    children_map: dict[tuple[str, str], list[PLMBOM]] = defaultdict(list)
    all_part_keys: set[tuple[str, str]] = set()
    for bom in all_boms:
        parent_key = (bom.parent_part_number, bom.parent_revision)
        child_key = (bom.child_part_number, bom.child_revision)
        children_map[parent_key].append(bom)
        all_part_keys.add(parent_key)
        all_part_keys.add(child_key)

    # Validate root part exists in BOM tree
    root_key = (part_number, revision)
    if root_key not in all_part_keys:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Part '{part_number}' revision '{revision}' not found in "
                f"BOM revision '{bom_revision}' for this connection"
            ),
        )

    # Multi-level BFS to collect BOM edges
    visited: set[tuple[str, str]] = set()
    queue: deque[tuple[str, str]] = deque([root_key])
    bom_edges: list[PLMBOM] = []

    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)

        for bom in children_map.get(current, []):
            child_key = (bom.child_part_number, bom.child_revision)
            bom_edges.append(bom)
            if child_key not in visited:
                queue.append(child_key)

    if not bom_edges:
        raise HTTPException(status_code=422, detail="BOM root has no child relationships")
    existing_graph = fmea.graph_data or {"nodes": [], "edges": []}
    existing_nodes = existing_graph.get("nodes", [])
    existing_edges = existing_graph.get("edges", [])
    has_existing_graph = len(existing_nodes) > 1 or len(existing_edges) > 0
    if has_existing_graph and not req.overwrite:
        raise HTTPException(
            status_code=400,
            detail="FMEA already has graph data; use overwrite=true to replace",
        )

    # Build FMEA graph nodes and edges from BOM tree
    graph = {} if req.overwrite else deepcopy(existing_graph)
    if existing_graph.get("wizardScope") is not None:
        graph["wizardScope"] = deepcopy(existing_graph["wizardScope"])
    existing_node_ids: set[str] = {n["id"] for n in graph.get("nodes", [])}
    existing_edge_ids: set[str] = {e["id"] for e in graph.get("edges", []) if e.get("id")}
    new_nodes: list[dict] = []
    new_edges: list[dict] = []

    # Collect all unique parts from the BOM tree for node creation and links.
    tree_parts: dict[tuple[str, str], int] = {}
    for bom in bom_edges:
        parent_key = (bom.parent_part_number, bom.parent_revision)
        child_key = (bom.child_part_number, bom.child_revision)
        tree_parts[parent_key] = min(tree_parts.get(parent_key, bom.level - 1), bom.level - 1)
        tree_parts[child_key] = min(tree_parts.get(child_key, bom.level), bom.level)

    # Create nodes for parts not yet in the graph
    node_meta: list[tuple[str, str, str]] = []
    for (pn, rev), level in sorted(tree_parts.items(), key=lambda item: (item[1], item[0][0], item[0][1])):
        node_id = f"plm:{pn}:{rev}"
        if len(node_id) > 128:
            raise HTTPException(status_code=422, detail="PLM node identifier is too long")
        node_meta.append((node_id, pn, rev))
        if node_id not in existing_node_ids:
            node_type = "System" if level <= 0 else "Subsystem" if level == 1 else "Component"
            new_nodes.append({
                "id": node_id,
                "type": node_type,
                "name": pn,
                "revision": rev,
                "source": "plm_import",
            })

    # Create HAS_CHILD edges for each BOM relationship
    for bom in bom_edges:
        edge_id = (
            f"has_child:{bom.parent_part_number}:{bom.parent_revision}:"
            f"{bom.child_part_number}:{bom.child_revision}:{bom.bom_revision}"
        )
        if edge_id not in existing_edge_ids:
            new_edges.append({
                "id": edge_id,
                "source": f"plm:{bom.parent_part_number}:{bom.parent_revision}",
                "target": f"plm:{bom.child_part_number}:{bom.child_revision}",
                "type": "HAS_CHILD",
                "quantity": float(bom.quantity),
            })

    # Merge into graph
    graph["nodes"] = [*graph.get("nodes", []), *new_nodes]
    graph["edges"] = [*graph.get("edges", []), *new_edges]
    try:
        check_graph_limits(graph)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    parts = (await db.execute(select(PLMPart).where(
        PLMPart.connection_id == connection_id, PLMPart.factory_id == conn.factory_id,
        or_(PLMPart.product_line_code.is_(None), PLMPart.product_line_code == conn.product_line_code),
        tuple_(PLMPart.part_number, PLMPart.revision).in_(list(tree_parts)),
    ))).scalars().all()
    part_ids = {(part.part_number, part.revision): part.part_id for part in parts}
    try:
        await _apply_fmea_update(
            db, fmea, None, graph, scope.user.user_id, lock_version=req.lock_version,
            scope=scope, plm_import=True,
        )
        await db.execute(delete(PLMPartFMEALink).where(
            PLMPartFMEALink.fmea_id == fmea.fmea_id,
            PLMPartFMEALink.factory_id == fmea.factory_id,
            PLMPartFMEALink.link_type == "auto_import",
        ))
        links = [
            dict(link_id=uuid.uuid4(), part_id=part_ids[pn, rev], fmea_id=fmea.fmea_id,
                 node_id=node_id, factory_id=fmea.factory_id, link_type="auto_import")
            for node_id, pn, rev in node_meta if (pn, rev) in part_ids
        ]
        if links:
            await db.execute(pg_insert(PLMPartFMEALink).values(links).on_conflict_do_nothing(
                index_elements=["part_id", "fmea_id", "node_id"],
            ))
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        conflict = str(exc) in {"fmea_edit_state_changed", "lock_version_mismatch", "product_line_changed_again"}
        raise HTTPException(status_code=409 if conflict else 422, detail=str(exc)) from exc
    except Exception:
        await db.rollback()
        raise
    return {
        "imported_nodes": len(new_nodes),
        "imported_edges": len(new_edges),
        "root": part_number,
        "revision": revision,
        "bom_revision": bom_revision,
        "fmea_id": str(req.fmea_id),
        "lock_version": req.lock_version + 1,
    }
