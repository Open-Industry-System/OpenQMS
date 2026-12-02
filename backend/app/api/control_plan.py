import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.fmea import get_scoped_fmea
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.schemas.control_plan import (
    ControlPlanCreate,
    ControlPlanListResponse,
    ControlPlanResponse,
    ControlPlanTransitionReason,
    ControlPlanUpdate,
    ImportFromFMEARequest,
)
from app.services import control_plan_report_service, control_plan_service

router = APIRouter(prefix="/api/control-plans", tags=["control-plans"])


def check_control_plan_access(plan, scope: RequestScope) -> None:
    if not is_factory_visible(plan.factory_id, scope):
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_product_line_access(plan.product_line_code, scope)


async def _load_plan_for_transition(db: AsyncSession, cp_id: uuid.UUID, scope: RequestScope, minimum: PermissionLevel):
    if await get_user_permission(scope.user, Module.PLANNING, db) < minimum:
        raise HTTPException(status_code=403, detail=f"需要计划模块的 {minimum.name} 权限")
    cp = await control_plan_service.get_control_plan(db, cp_id, for_update=True)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    return cp

@router.get("", response_model=ControlPlanListResponse)
async def list_control_plans(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    product_line: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要计划模块的 VIEW 权限")
    # Product line scope filtering
    if scope.pl_scope.mode == "NONE":
        return ControlPlanListResponse(items=[], total=0, page=page, page_size=page_size)
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None
    result = await control_plan_service.list_control_plans(
        db, page, page_size, product_line,
        factory_id=scope.effective_factory_id, allowed_product_lines=allowed_pls,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )
    return ControlPlanListResponse(
        items=[ControlPlanResponse.model_validate(cp) for cp in result["items"]],
        total=result["total"],
        page=result["page"],
        page_size=result["page_size"],
    )


@router.post("", response_model=ControlPlanResponse, status_code=201)
async def create_control_plan(
    req: ControlPlanCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要计划模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_product_line_access(req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建控制计划")
        cp = await control_plan_service.create_control_plan(db, req, scope.user.user_id, factory_id=factory_id)
        await validate_factory_invariant(cp, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(cp)


@router.get("/{cp_id}", response_model=ControlPlanResponse)
async def get_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    return ControlPlanResponse.model_validate(cp)


@router.get("/{cp_id}/export", response_class=Response)
async def export_control_plan(
    cp_id: uuid.UUID,
    published: bool = False,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(403, "需要计划模块的 VIEW 权限")
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(404, "控制计划不存在")
    check_control_plan_access(cp, scope)
    if not published and cp.status != "approved" and level < PermissionLevel.EDIT:
        raise HTTPException(403, "需要计划模块的 EDIT 权限才能导出未发布控制计划")
    try:
        report = await control_plan_report_service.load_control_plan_report(db, cp, published=published)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    check_product_line_access(report.product_line_code, scope)
    return Response(report.content, media_type="text/markdown", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(report.filename, safe='')}",
        "Cache-Control": "private, no-store",
    })


@router.put("/{cp_id}", response_model=ControlPlanResponse)
async def update_control_plan(
    cp_id: uuid.UUID,
    req: ControlPlanUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要计划模块的 CREATE 权限")
    cp = await control_plan_service.get_control_plan(db, cp_id, for_update=True)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    try:
        if req.product_line_code is not None and req.product_line_code != cp.product_line_code:
            check_product_line_access(req.product_line_code, scope)
            destination = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
            if destination != cp.factory_id:
                raise ValueError("控制计划的产品线必须属于原工厂")
        cp = await control_plan_service.update_control_plan(db, cp, req, scope.user.user_id)
    except ValueError as e:
        error_msg = str(e)
        if error_msg == "lock_version_mismatch":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "detail": "Document has been modified by another user.",
                    "conflict": {
                        "saved_by": None,
                        "saved_at": None,
                        "latest_lock_version": cp.lock_version,
                    },
                },
            )
        if error_msg == "lock_version_changed_again":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "detail": "Document was modified again while you were reviewing. Please refresh.",
                    "conflict": {
                        "saved_by": None,
                        "saved_at": None,
                        "latest_lock_version": cp.lock_version,
                    },
                },
            )
        raise HTTPException(status_code=400, detail=error_msg)
    return ControlPlanResponse.model_validate(cp)


@router.delete("/{cp_id}")
async def delete_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要计划模块的 CREATE 权限")
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    try:
        await control_plan_service.delete_control_plan(db, cp, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"message": "已删除"}


@router.post("/{cp_id}/import-from-fmea")
async def import_from_fmea(
    cp_id: uuid.UUID,
    req: ImportFromFMEARequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要计划模块的 CREATE 权限")
    cp = await control_plan_service.get_control_plan(db, cp_id, for_update=True)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    check_product_line_access(cp.product_line_code, scope)
    source = await get_scoped_fmea(db, req.fmea_id, scope)
    if source.factory_id != cp.factory_id or source.product_line_code != cp.product_line_code:
        raise HTTPException(status_code=404, detail="未找到适用的 PFMEA")
    try:
        items = await control_plan_service.import_from_fmea(db, cp_id, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"imported_count": len(items)}


@router.get("/{cp_id}/stale-check")
async def stale_check(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(cp, scope)
    try:
        stale = await control_plan_service.check_stale_items(db, cp_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"stale_items": stale}


@router.post("/{cp_id}/approve", response_model=ControlPlanResponse)
async def approve_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _load_plan_for_transition(db, cp_id, scope, PermissionLevel.APPROVE)
    try:
        cp = await control_plan_service.approve_control_plan(db, cp, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(cp)


@router.post("/{cp_id}/submit", response_model=ControlPlanResponse)
async def submit_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _load_plan_for_transition(db, cp_id, scope, PermissionLevel.EDIT)
    try:
        cp = await control_plan_service.submit_control_plan(db, cp, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(cp)


@router.post("/{cp_id}/revise", response_model=ControlPlanResponse)
async def revise_control_plan(
    cp_id: uuid.UUID, req: ControlPlanTransitionReason,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    cp = await _load_plan_for_transition(db, cp_id, scope, PermissionLevel.EDIT)
    try:
        cp = await control_plan_service.revise_control_plan(db, cp, req.reason, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ControlPlanResponse.model_validate(cp)


@router.post("/{cp_id}/return", response_model=ControlPlanResponse)
async def return_control_plan(
    cp_id: uuid.UUID, req: ControlPlanTransitionReason,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    cp = await _load_plan_for_transition(db, cp_id, scope, PermissionLevel.APPROVE)
    try:
        cp = await control_plan_service.return_control_plan(db, cp, req.reason, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ControlPlanResponse.model_validate(cp)


# ─── CSR Sync ───

from app.schemas.control_plan import CSRSyncRequest


@router.post("/{plan_id}/sync-csr")
async def sync_csr_endpoint(
    plan_id: uuid.UUID,
    req: CSRSyncRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要计划模块的 CREATE 权限")
    try:
        plan = await control_plan_service.sync_csr_to_control_plan(
            db, plan_id, req.customer_ids, scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(plan)
