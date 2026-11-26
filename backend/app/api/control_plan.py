import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import authorize_object, check_factory_access, check_product_line_access, resolve_create_factory_id, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.schemas.control_plan import (
    ControlPlanCreate,
    ControlPlanListResponse,
    ControlPlanResponse,
    ControlPlanUpdate,
    ImportFromFMEARequest,
    CharacteristicImportPreview,
    ControlPlanItemResponse,
)
from app.services import control_plan_service

router = APIRouter(prefix="/api/control-plans", tags=["control-plans"])


def _check_factory_access(entity, scope: RequestScope):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="Control plan does not exist")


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
        raise HTTPException(status_code=403, detail="VIEW permission required for the planning module")
    # Product line scope filtering
    if scope.pl_scope.mode == "NONE":
        return ControlPlanListResponse(items=[], total=0, page=page, page_size=page_size)
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None
    result = await control_plan_service.list_control_plans(
        db, page, page_size, product_line,
        factory_id=scope.effective_factory_id, allowed_product_lines=allowed_pls,
        accessible_factory_ids=scope.factory_scope.accessible_factory_ids,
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
        raise HTTPException(status_code=403, detail="CREATE permission required for the planning module")
    try:
        check_product_line_access(req.product_line_code, scope)
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        cp = await control_plan_service.create_control_plan(db, req, scope.user.user_id, factory_id=factory_id)
        await validate_factory_invariant(cp, db)
        cp = await control_plan_service.get_control_plan(db, cp.cp_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(cp)


@router.get("/{cp_id}", response_model=ControlPlanResponse)
async def get_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    _check_factory_access(cp, scope)
    return ControlPlanResponse.model_validate(cp)


@router.put("/{cp_id}", response_model=ControlPlanResponse)
async def update_control_plan(
    cp_id: uuid.UUID,
    req: ControlPlanUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    if req.product_line_code is not None:
        destination_factory = await resolve_create_factory_id(db, scope, req.product_line_code)
        check_factory_access(destination_factory, scope)
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="CREATE permission required for the planning module")
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    _check_factory_access(cp, scope)
    try:
        cp = await control_plan_service.update_control_plan(db, cp, req, scope.user.user_id, scope=scope)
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
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="CREATE permission required for the planning module")
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    _check_factory_access(cp, scope)
    check_product_line_access(cp.product_line_code, scope)
    await control_plan_service.delete_control_plan(db, cp, scope.user.user_id, scope=scope)
    return {"message": "Deleted"}


@router.post("/{cp_id}/import-from-fmea/preview", response_model=CharacteristicImportPreview)
async def preview_import_from_fmea(
    cp_id: uuid.UUID,
    req: ImportFromFMEARequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Read-only approved-snapshot import preview; digest does not confer authority."""
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    try:
        return await control_plan_service.preview_import_from_fmea(db, cp_id, req, scope)
    except control_plan_service.CharacteristicImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/{cp_id}/import-from-fmea")
async def import_from_fmea(
    cp_id: uuid.UUID,
    req: ImportFromFMEARequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Apply an authorized fresh preview; old clients missing preview context get 409.

    Send the exact source_fmea_version_id, expected_lock_version, explicit step_ids
    (or uniquely resolving legacy step_nos), preview_digest and nonempty
    selected_candidate_keys. Refresh preview on 409; no latest-source fallback.
    Existing rows are returned unchanged; editing/synchronizing is a separate flow.
    """
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    try:
        items = await control_plan_service.import_from_fmea(
            db, cp_id, req, scope.user.user_id, scope=scope,
        )
    except control_plan_service.CharacteristicImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"imported_count": len(items), "items": [ControlPlanItemResponse.model_validate(i) for i in items]}


@router.get("/{cp_id}/stale-check")
async def stale_check(
    cp_id: uuid.UUID,
    source_fmea_version_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    _check_factory_access(cp, scope)
    try:
        stale = await control_plan_service.check_stale_items(db, cp_id, scope=scope, source_fmea_version_id=source_fmea_version_id)
    except control_plan_service.CharacteristicImportError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"stale_items": stale}


@router.post("/{cp_id}/approve", response_model=ControlPlanResponse)
async def approve_control_plan(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, cp_id, Module.PLANNING)
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="APPROVE permission required for the planning module")
    cp = await control_plan_service.get_control_plan(db, cp_id)
    if cp is None:
        raise HTTPException(status_code=404, detail="Control plan does not exist")
    _check_factory_access(cp, scope)
    try:
        cp = await control_plan_service.approve_control_plan(db, cp, scope.user.user_id, scope=scope)
    except control_plan_service.CharacteristicImportError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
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
    from app.models.control_plan import ControlPlan
    await authorize_object(db, scope, ControlPlan, plan_id, Module.PLANNING)
    level_perm = await get_user_permission(scope.user, Module.PLANNING, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="CREATE permission required for the planning module")
    try:
        plan = await control_plan_service.sync_csr_to_control_plan(
            db, plan_id, req.customer_ids, scope.user.user_id, scope=scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanResponse.model_validate(plan)