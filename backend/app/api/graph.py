import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.config import settings
from app.core.factory_scope import check_factory_access
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.graph.deps import get_graph_repository
from app.graph.repository import FMEAGraphRepository
from app.schemas.recommendation import SimilarNodeMatch, SimilarNodesRequest, SimilarNodesResponse
from app.services import fmea_service


class SimilarNodeOut(BaseModel):
    node_id: str
    name: str
    type: str
    fmea_id: str
    document_no: str


class HighAPNodeOut(BaseModel):
    node_id: str
    name: str
    ap: str
    rpn: int
    fmea_id: str
    document_no: str


class TopFailureModeOut(BaseModel):
    name: str
    rpn: int
    fmea_id: str
    document_no: str


class CrossFmeaStatsOut(BaseModel):
    total_fmeas: int
    total_nodes: int
    node_type_distribution: dict[str, int]
    ap_distribution: dict[str, int]
    high_ap_nodes: list[HighAPNodeOut]
    avg_rpn: float
    top_failure_modes: list[TopFailureModeOut]


class MaskedNodeOut(BaseModel):
    name: str
    ap: str | None = None
    rpn: int


class GlobalStatsOut(BaseModel):
    total_fmeas: int
    total_nodes: int
    node_type_distribution: dict[str, int]
    ap_distribution: dict[str, int]
    avg_rpn: float
    high_ap_nodes: list[MaskedNodeOut]
    top_failure_modes: list[MaskedNodeOut]


def mask_name(name: Any) -> str:
    """Safe masking: keep the first 2 characters (after trimming) and replace the rest with ***;
    short names (<=2 characters) keep only the first character + *** so the value is never fully exposed.
    Non-string values return *** directly so unexpected types are never shown.
    """
    if name is None:
        return "***"
    if not isinstance(name, str):
        return "***"
    name_str = name.strip()
    if not name_str:
        return "***"
    if len(name_str) <= 2:
        return name_str[:1] + "***"
    return name_str[:2] + "***"


def _sanitize_global_stats(raw: dict) -> dict:
    """Allowlist rebuild: keep only statistic fields, mask name, drop all traceable identifiers."""

    def _mask_node(node: dict) -> dict:
        return {
            "name": mask_name(node.get("name", "")),
            "ap": node.get("ap"),
            "rpn": node.get("rpn", 0),
        }

    return {
        "total_fmeas": raw.get("total_fmeas", 0),
        "total_nodes": raw.get("total_nodes", 0),
        "node_type_distribution": raw.get("node_type_distribution", {}),
        "ap_distribution": raw.get("ap_distribution", {}),
        "avg_rpn": raw.get("avg_rpn", 0.0),
        "high_ap_nodes": [_mask_node(n) for n in raw.get("high_ap_nodes", [])],
        "top_failure_modes": [_mask_node(n) for n in raw.get("top_failure_modes", [])],
    }

router = APIRouter(prefix="/api/graph", tags=["graph"])


@router.get("/fmea/{fmea_id}/impact/{node_id}")
async def impact_chain(
    fmea_id: uuid.UUID,
    node_id: str,
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Downstream effect chain: trace failure effects and controls from the given node."""
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the knowledge_graph module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    check_factory_access(fmea.factory_id, scope)
    return await repo.get_impact_chain(fmea_id, node_id)


@router.get("/fmea/{fmea_id}/cause/{node_id}")
async def cause_chain(
    fmea_id: uuid.UUID,
    node_id: str,
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Upstream cause chain: trace failure causes from the given node."""
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the knowledge_graph module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    check_factory_access(fmea.factory_id, scope)
    return await repo.get_cause_chain(fmea_id, node_id)


@router.get("/similar", response_model=list[SimilarNodeOut])
async def similar_nodes(
    node_type: str = Query(..., description="Node type, e.g. FailureMode"),
    name_keyword: str = Query(..., min_length=1, description="Name keyword"),
    product_line_code: str = Query(..., min_length=1, description="Product line code (required, tenant isolation)"),
    limit: int = Query(20, ge=1, le=100),
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Search similar nodes across FMEAs. product_line_code is required and must not be empty. Returns allowlisted fields."""
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the knowledge_graph module")
    product_line_code = product_line_code.strip()
    name_keyword = name_keyword.strip()
    if not product_line_code:
        raise HTTPException(status_code=422, detail="product_line_code cannot be empty")
    if not name_keyword:
        raise HTTPException(status_code=422, detail="name_keyword cannot be empty")
    # product line access check
    if scope.pl_scope.mode == "EXPLICIT" and product_line_code not in (scope.pl_scope.codes or []):
        raise HTTPException(status_code=403, detail="No access to this product line")
    if scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=403, detail="No product line access")
    return await repo.find_similar_nodes(node_type, name_keyword, product_line_code, limit)


@router.get("/stats", response_model=CrossFmeaStatsOut)
async def cross_fmea_stats(
    product_line_code: str = Query(..., min_length=1, description="Product line code (required, tenant isolation)"),
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate statistics across FMEAs. product_line_code is required and must not be empty. Returns allowlisted fields."""
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the knowledge_graph module")
    product_line_code = product_line_code.strip()
    if not product_line_code:
        raise HTTPException(status_code=422, detail="product_line_code cannot be empty")
    # product line access check
    if scope.pl_scope.mode == "EXPLICIT" and product_line_code not in (scope.pl_scope.codes or []):
        raise HTTPException(status_code=403, detail="No access to this product line")
    if scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=403, detail="No product line access")
    return await repo.get_cross_fmea_stats(product_line_code)


@router.get("/global-stats", response_model=GlobalStatsOut, response_model_exclude_none=True)
async def global_stats(
    request: Request,
    db: AsyncSession = Depends(get_db),
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
):
    """Global knowledge base statistics across product lines (admin only). Returned data is masked.
    Does not accept product_line_code; passing it returns 400.
    """
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required")
    if "product_line_code" in request.query_params:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="product_line_code is not accepted for global stats",
        )
    raw = await repo.get_global_stats()
    return _sanitize_global_stats(raw)


@router.post("/similar-nodes", response_model=SimilarNodesResponse)
async def similar_nodes_advanced(
    req: SimilarNodesRequest,
    db: AsyncSession = Depends(get_db),
    repo: FMEAGraphRepository = Depends(get_graph_repository),
    scope: RequestScope = Depends(get_request_scope),
):
    """Cross-FMEA similar node search (extended, for debugging and preview).
    Without KNOWLEDGE_GRAPH permission the global scope is downgraded to current_product_line.
    """

    # product line access check (only when the caller explicitly passed product_line_code;
    # product_line_code with None the resolver narrows by pl_scope)
    if req.product_line_code is not None and scope.pl_scope.mode == "EXPLICIT":
        if req.product_line_code not in (scope.pl_scope.codes or []):
            raise HTTPException(status_code=403, detail="No access to this product line")

    # scope forced downgrade: without KNOWLEDGE_GRAPH permission, global/current_product_type is downgraded to current_product_line
    has_kg = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db) >= PermissionLevel.VIEW
    effective_scope = "current_product_line" if (not has_kg and req.scope in ("global", "current_product_type")) else req.scope

    from app.services.recommendation_scope import resolve_product_line_codes
    codes = await resolve_product_line_codes(effective_scope, req.product_line_code, db, scope)

    matches = await repo.find_similar_nodes_advanced(
        node_type=req.node_type,
        query_text=req.query_text,
        product_line_codes=codes,
        limit=req.limit,
        min_similarity=req.min_similarity,
    )

    # defensive masking: cross-product-line nodes for users without global permission
    current_pl = req.product_line_code
    result_matches = []
    for m in matches:
        name = m["name"]
        if not has_kg and m.get("product_line_code") != current_pl:
            name = mask_name(name)
        result_matches.append(SimilarNodeMatch(
            node_id=m["node_id"],
            name=name,
            node_type=m["type"],
            fmea_id=m["fmea_id"],
            document_no=m["document_no"],
            product_line_code=m.get("product_line_code"),
            product_line_name=m.get("product_line_name"),
            similarity_score=m["similarity_score"],
            match_reason=m["match_reason"],
        ))

    return SimilarNodesResponse(
        matches=result_matches,
        total=len(result_matches),
        effective_scope=effective_scope,
    )


@router.post("/rebuild")
async def trigger_rebuild(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Trigger a full rebuild (admin only). Runs asynchronously and returns immediately to avoid timeouts."""
    if settings.TENANT_MODE != "single":
        raise HTTPException(status_code=503, detail="Global graph rebuild unavailable in multi-tenant mode")
    level = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required")

    async def _do_rebuild():
        from app.database import async_session
        from app.graph.neo4j_driver import get_neo4j_driver
        from app.services.graph_projection_service import GraphProjectionService

        driver = await get_neo4j_driver()
        projection = GraphProjectionService(driver, async_session)
        await projection.full_rebuild()

    background_tasks.add_task(_do_rebuild)
    return {"message": "Graph rebuild started in background"}
