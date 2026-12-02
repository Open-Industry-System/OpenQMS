"""Version management API routes for FMEA and Control Plan documents."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.control_plan import check_control_plan_access
from app.api.fmea import get_scoped_fmea
from app.core.deps import RequestScope, get_request_scope
from app.core.permissions import Module, PermissionLevel, get_user_permission, require_permission
from app.database import get_db
from app.models.user import User
from app.schemas.version import (
    ControlPlanVersionDetail,
    ControlPlanVersionListItem,
    CPCompareResponse,
    CPDiffResult,
    CPItemDiff,
    DiffSummary,
    FMEACompareResponse,
    FMEADiffResult,
    FMEAVersionDetail,
    FMEAVersionListItem,
    ManualVersionCreate,
    ModifiedNode,
    RollbackRequest,
    RollbackResponse,
    SyncFromFMEARequest,
    SyncPreviewItem,
    SyncPreviewResponse,
    SyncSummary,
    VerifyResponse,
    VersionListResponse,
)
from app.services import control_plan_service
from app.services.diff_engine import diff_cp_headers, diff_cp_items, diff_fmea_graphs
from app.services.version_service import (
    apply_sync_preview,
    build_sync_preview,
    create_cp_version,
    create_fmea_version,
    get_cp_version,
    get_fmea_version,
    list_cp_versions,
    list_fmea_versions,
    rollback_control_plan,
    rollback_fmea,
    verify_cp_version,
    verify_fmea_version,
)

router = APIRouter(prefix="/api", tags=["versions"])


# ---------------------------------------------------------------------------
# FMEA version endpoints
# ---------------------------------------------------------------------------

@router.get("/fmea/{fmea_id}/versions", response_model=VersionListResponse)
async def list_fmea_version_list(
    fmea_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    major_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_permission(Module.FMEA, PermissionLevel.VIEW)),
    scope: RequestScope = Depends(get_request_scope),
):
    await get_scoped_fmea(db, fmea_id, scope)
    items, total = await list_fmea_versions(db, fmea_id, page, page_size, major_only)
    return VersionListResponse(
        items=[FMEAVersionListItem.model_validate(v) for v in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/fmea/{fmea_id}/versions/{major}/{minor}", response_model=FMEAVersionDetail)
async def get_fmea_version_detail(
    fmea_id: uuid.UUID,
    major: int,
    minor: int,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_permission(Module.FMEA, PermissionLevel.VIEW)),
    scope: RequestScope = Depends(get_request_scope),
):
    await get_scoped_fmea(db, fmea_id, scope)
    version = await get_fmea_version(db, fmea_id, major, minor)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return FMEAVersionDetail.model_validate(version)


@router.post("/fmea/{fmea_id}/versions", response_model=FMEAVersionDetail, status_code=201)
async def manual_create_fmea_version(
    fmea_id: uuid.UUID,
    req: ManualVersionCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(Module.FMEA, PermissionLevel.CREATE)),
    scope: RequestScope = Depends(get_request_scope),
):
    fmea = await get_scoped_fmea(db, fmea_id, scope)
    try:
        version = await create_fmea_version(db, fmea, "manual", req.change_summary, user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return FMEAVersionDetail.model_validate(version)


@router.post("/fmea/{fmea_id}/versions/{target_major}/{target_minor}/rollback", response_model=RollbackResponse)
async def rollback_fmea_version(
    fmea_id: uuid.UUID,
    target_major: int,
    target_minor: int,
    req: RollbackRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(Module.FMEA, PermissionLevel.APPROVE)),
    scope: RequestScope = Depends(get_request_scope),
):
    fmea = await get_scoped_fmea(db, fmea_id, scope)
    try:
        version = await rollback_fmea(
            db, fmea, target_major, target_minor, req.reason, user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RollbackResponse.model_validate(version)


@router.get("/fmea/{fmea_id}/versions/compare", response_model=FMEACompareResponse)
async def compare_fmea_versions(
    fmea_id: uuid.UUID,
    major1: int = Query(..., description="Source version major"),
    minor1: int = Query(..., description="Source version minor"),
    major2: int = Query(..., description="Target version major"),
    minor2: int = Query(..., description="Target version minor"),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_permission(Module.FMEA, PermissionLevel.VIEW)),
    scope: RequestScope = Depends(get_request_scope),
):
    await get_scoped_fmea(db, fmea_id, scope)
    v1 = await get_fmea_version(db, fmea_id, major1, minor1)
    v2 = await get_fmea_version(db, fmea_id, major2, minor2)
    if v1 is None or v2 is None:
        raise HTTPException(status_code=404, detail="One or both versions not found")
    raw_diff = diff_fmea_graphs(v1.snapshot, v2.snapshot)
    diff = FMEADiffResult(
        added_nodes=raw_diff["added_nodes"],
        deleted_nodes=raw_diff["deleted_nodes"],
        modified_nodes=[ModifiedNode(**n) for n in raw_diff["modified_nodes"]],
    )
    return FMEACompareResponse(
        diff=diff,
        summary=DiffSummary(
            added_count=len(diff.added_nodes),
            deleted_count=len(diff.deleted_nodes),
            modified_count=len(diff.modified_nodes),
        ),
    )


@router.post("/fmea/{fmea_id}/versions/{major}/{minor}/verify", response_model=VerifyResponse)
async def verify_fmea_version_integrity(
    fmea_id: uuid.UUID,
    major: int,
    minor: int,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_permission(Module.FMEA, PermissionLevel.VIEW)),
    scope: RequestScope = Depends(get_request_scope),
):
    await get_scoped_fmea(db, fmea_id, scope)
    version = await get_fmea_version(db, fmea_id, major, minor)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")
    try:
        valid = await verify_fmea_version(db, version.version_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return VerifyResponse(is_valid=valid, warnings=[])


# ---------------------------------------------------------------------------
# Control Plan version endpoints
# ---------------------------------------------------------------------------

async def _get_scoped_control_plan(db, cp_id, scope, *, for_update=False):
    for module in (Module.PLANNING, Module.FMEA):
        if await get_user_permission(scope.user, module, db) >= PermissionLevel.VIEW:
            break
    else:
        raise HTTPException(status_code=403, detail="需要控制计划查看权限")
    plan = await control_plan_service.get_control_plan(db, cp_id, for_update=for_update)
    if plan is None:
        raise HTTPException(status_code=404, detail="控制计划不存在")
    check_control_plan_access(plan, scope)
    return plan


@router.get("/control-plans/{cp_id}/versions", response_model=VersionListResponse)
async def list_cp_version_list(
    cp_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    major_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _get_scoped_control_plan(db, cp_id, scope)
    items, total = await list_cp_versions(db, cp_id, page, page_size, major_only)
    return VersionListResponse(
        items=[ControlPlanVersionListItem.model_validate(v) for v in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/control-plans/{cp_id}/versions/{major}/{minor}", response_model=ControlPlanVersionDetail)
async def get_cp_version_detail(
    cp_id: uuid.UUID,
    major: int,
    minor: int,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _get_scoped_control_plan(db, cp_id, scope)
    version = await get_cp_version(db, cp_id, major, minor)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return ControlPlanVersionDetail.model_validate(version)


@router.post("/control-plans/{cp_id}/versions", response_model=ControlPlanVersionDetail, status_code=201)
async def manual_create_cp_version(
    cp_id: uuid.UUID,
    req: ManualVersionCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(Module.FMEA, PermissionLevel.CREATE)),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _get_scoped_control_plan(db, cp_id, scope, for_update=True)
    version = await create_cp_version(
        db, cp, "manual", req.change_summary, user.user_id,
    )
    return ControlPlanVersionDetail.model_validate(version)


@router.post("/control-plans/{cp_id}/versions/{target_major}/{target_minor}/rollback", response_model=RollbackResponse)
async def rollback_cp_version(
    cp_id: uuid.UUID,
    target_major: int,
    target_minor: int,
    req: RollbackRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(Module.FMEA, PermissionLevel.APPROVE)),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _get_scoped_control_plan(db, cp_id, scope, for_update=True)
    try:
        version = await rollback_control_plan(
            db, cp, target_major, target_minor, req.reason, user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return RollbackResponse.model_validate(version)


@router.get("/control-plans/{cp_id}/versions/compare", response_model=CPCompareResponse)
async def compare_cp_versions(
    cp_id: uuid.UUID,
    major1: int = Query(..., description="Source version major"),
    minor1: int = Query(..., description="Source version minor"),
    major2: int = Query(..., description="Target version major"),
    minor2: int = Query(..., description="Target version minor"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _get_scoped_control_plan(db, cp_id, scope)
    v1 = await get_cp_version(db, cp_id, major1, minor1)
    v2 = await get_cp_version(db, cp_id, major2, minor2)
    if v1 is None or v2 is None:
        raise HTTPException(status_code=404, detail="One or both versions not found")

    header_diffs = diff_cp_headers(v1.header_snapshot, v2.header_snapshot)
    items_diff = diff_cp_items(v1.items_snapshot, v2.items_snapshot)

    diff = CPDiffResult(
        header_changes=header_diffs,
        added_items=items_diff["added_items"],
        deleted_items=items_diff["deleted_items"],
        modified_items=[CPItemDiff(**i) for i in items_diff["modified_items"]],
    )
    return CPCompareResponse(
        diff=diff,
        summary=DiffSummary(
            added_count=len(diff.added_items),
            deleted_count=len(diff.deleted_items),
            modified_count=len(diff.modified_items) + len(diff.header_changes),
        ),
    )


@router.post("/control-plans/{cp_id}/versions/{major}/{minor}/verify", response_model=VerifyResponse)
async def verify_cp_version_integrity(
    cp_id: uuid.UUID,
    major: int,
    minor: int,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _get_scoped_control_plan(db, cp_id, scope)
    version = await get_cp_version(db, cp_id, major, minor)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")
    try:
        valid = await verify_cp_version(db, version.version_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return VerifyResponse(is_valid=valid, warnings=[])


# ---------------------------------------------------------------------------
# Sync endpoints
# ---------------------------------------------------------------------------

@router.get("/control-plans/{cp_id}/sync-preview", response_model=SyncPreviewResponse)
async def get_sync_preview(
    cp_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _get_scoped_control_plan(db, cp_id, scope)
    if not cp.fmea_ref_id:
        raise HTTPException(status_code=400, detail="该控制计划未关联FMEA")

    fmea_version = await control_plan_service.get_approved_pfmea_version(db, cp, cp.fmea_ref_id)
    if fmea_version is None:
        raise HTTPException(status_code=404, detail="未找到适用的已批准 PFMEA 版本")

    preview = await build_sync_preview(db, cp, fmea_version)
    items = [SyncPreviewItem(**p) for p in preview]
    add_count = sum(1 for i in items if i.action == "add")
    update_count = sum(1 for i in items if i.action == "sync")
    delete_count = sum(1 for i in items if i.action == "delete")
    return SyncPreviewResponse(
        fmea_version_id=fmea_version.version_id,
        fmea_version=f"v{fmea_version.major_no}.{fmea_version.minor_no}",
        lock_version=cp.lock_version,
        items=items,
        summary=SyncSummary(add_count=add_count, update_count=update_count, delete_count=delete_count),
    )


@router.post("/control-plans/{cp_id}/sync-from-fmea")
async def sync_from_fmea(
    cp_id: uuid.UUID,
    req: SyncFromFMEARequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(Module.FMEA, PermissionLevel.CREATE)),
    scope: RequestScope = Depends(get_request_scope),
):
    cp = await _get_scoped_control_plan(db, cp_id, scope, for_update=True)
    if cp.status != "draft":
        raise HTTPException(status_code=400, detail="仅草稿控制计划可以同步")
    if not cp.fmea_ref_id:
        raise HTTPException(status_code=400, detail="该控制计划未关联FMEA")

    fmea_version = await control_plan_service.get_approved_pfmea_version(db, cp, cp.fmea_ref_id)
    if fmea_version is None:
        raise HTTPException(status_code=404, detail="未找到适用的已批准 PFMEA 版本")
    if req.source_fmea_version_id is not None and req.source_fmea_version_id != fmea_version.version_id:
        raise HTTPException(status_code=409, detail="PFMEA 已批准版本已变化，请重新获取预览")
    if req.expected_lock_version is not None and req.expected_lock_version != cp.lock_version:
        raise HTTPException(status_code=409, detail="控制计划已变化，请重新获取预览")
    if not req.selected_item_ids:
        raise HTTPException(status_code=400, detail="请选择至少一项同步内容")
    try:
        version = await apply_sync_preview(
            db, cp, fmea_version, req.selected_item_ids, user.user_id,
            keep_partial=req.source_fmea_version_id is not None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return ControlPlanVersionListItem.model_validate(version)
