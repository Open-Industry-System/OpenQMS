import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import authorize_object, check_product_line_access
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.graph.deps import get_graph_repository
from app.graph.repository import FMEAGraphRepository
from app.models.fmea import FMEADocument
from app.schemas.change_impact import ChangeImpactAnalysisResponse, ChangeImpactAnalyzeRequest
from app.services.change_impact_service import ChangeImpactService

router = APIRouter(prefix="/api/change-impact", tags=["change-impact"])


@router.post("/analyze", response_model=ChangeImpactAnalysisResponse)
async def analyze_change_impact(
    req: ChangeImpactAnalyzeRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    repo: FMEAGraphRepository = Depends(get_graph_repository),
):
    fmea = await authorize_object(
        db, scope, FMEADocument, req.fmea_id, Module.FMEA, PermissionLevel.EDIT, lock=True,
    )

    # 从 FMEA 图中提取旧值（如果变更的是属性且有字段名）
    old_value = None
    if req.field_name and fmea.graph_data:
        for node in fmea.graph_data.get("nodes", []):
            if node.get("id") == req.node_id:
                old_value = node.get(req.field_name)
                if old_value is not None:
                    old_value = str(old_value)
                break

    service = ChangeImpactService(db, repo)
    try:
        result = await service.analyze(
            fmea_id=req.fmea_id,
            node_id=req.node_id,
            node_type=req.node_type,
            node_name=req.node_name,
            change_type=req.change_type,
            field_name=req.field_name,
            new_value=req.new_value,
            old_value=old_value,
            user_id=scope.user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return result


@router.get("", response_model=dict)
async def list_change_impact_analyses(
    product_line_code: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 FMEA 模块的 VIEW 权限")

    if product_line_code:
        check_product_line_access(product_line_code, scope)
    items, total = await ChangeImpactService(db).list_all(
        scope, product_line_code=product_line_code, page=page, page_size=page_size,
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/fmea/{fmea_id}", response_model=dict)
async def list_change_impact_by_fmea(
    fmea_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    items, total = await ChangeImpactService(db).list_all(
        scope, fmea_id=fmea_id, page=page, page_size=page_size,
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{analysis_id}", response_model=ChangeImpactAnalysisResponse)
async def get_change_impact_analysis(
    analysis_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 FMEA 模块的 VIEW 权限")

    analysis = await ChangeImpactService(db).get_by_id(analysis_id, scope)
    if analysis is None:
        raise HTTPException(status_code=404, detail="Analysis not found")
    return analysis
