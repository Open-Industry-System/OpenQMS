"""Group management API routes — dashboard, comparison, factory CRUD, shared suppliers, cross-factory audits."""
import uuid
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import AwareDatetime
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.permissions import Module, PermissionLevel, get_current_user, get_user_permission
from app.database import get_db
from app.models.user import User
from app.schemas.factory import FactoryCreate, FactoryListResponse, FactoryResponse, FactoryUpdate
from app.schemas.group import (
    AuditFactoryAssignment,
    AuditProgramFactoriesResponse,
    CrossFactoryAuditResponse,
    FactoryComparisonItem,
    FactoryComparisonResponse,
    GroupDashboardResponse,
    MergedSupplierResponse,
    SharedSupplierResponse,
    SupplierMergeRequest,
)
from app.services import group_service, workbench_metrics_service
from app.services.factory_service import (
    create_factory,
    deactivate_factory,
    list_factories,
    update_factory,
)

router = APIRouter(prefix="/api/group", tags=["group"])


async def _require_group_view(user: User, db: AsyncSession):
    """Require GROUP VIEW permission."""
    level = await get_user_permission(user, Module.GROUP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 group 模块的 VIEW 权限")


async def _require_group_admin(user: User, db: AsyncSession):
    """Require GROUP ADMIN permission."""
    level = await get_user_permission(user, Module.GROUP, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 group 模块的 ADMIN 权限")


# --- Dashboard & Comparison ---

GROUP_METRICS = {"open_capa_count": "open_capa", "abnormal_iqc_count": "abnormal_iqc", "open_scars": "active_scar"}
LEGACY_METRICS = (
    "open_fmea_count", "open_capa_count", "overdue_capa_count", "active_spc_alarms",
    "pending_iqc_inspections", "open_scars", "open_supplier_risk_alerts", "recent_audit_findings",
)


async def _group_quality_scope(db, scope, product_line):
    await _require_group_view(scope.user, db)
    group_level = await get_user_permission(scope.user, Module.GROUP, db)
    dashboard_level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if max(group_level, dashboard_level) < PermissionLevel.APPROVE:
        raise HTTPException(403, "集团质量仅由获授权的管理者查看")
    scopes = await workbench_metrics_service.active_factory_lines(db, scope, product_line)
    if product_line is not None and not scopes:
        raise HTTPException(403, "该工厂与产品线不在集团质量授权范围")
    return scopes


def _quality_window(period_start, period_end, as_of):
    try:
        return workbench_metrics_service.window(period_start, period_end, as_of)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


async def _quality_dashboard(db, scope, scopes, report):
    base = await group_service.get_group_dashboard(
        db, accessible_factory_ids=list(scopes), allowed_product_lines=[line for lines in scopes.values() for line in lines],
    )
    readable = await workbench_metrics_service.readable_sources(db, scope)
    for row in base.factories:
        lines = scopes[row.factory_id]
        row.product_line_codes = lines
        row.quality_data = await workbench_metrics_service.quality_data(db, {row.factory_id: lines}, readable, report)
        for key, metric in GROUP_METRICS.items():
            info = row.quality_data.get(metric)
            setattr(row, key, info["count"] if info else None)
    for key in GROUP_METRICS:
        values = [getattr(row, key) for row in base.factories]
        setattr(base.totals, key, None if any(value is None for value in values) else sum(values))
    base.snapshot_date = report.as_of.astimezone(workbench_metrics_service.FACTORY_ZONE).date()
    return base


@router.get("/dashboard", response_model=GroupDashboardResponse)
async def dashboard(
    product_line: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    as_of: AwareDatetime | None = None,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Group-level dashboard with KPIs aggregated across accessible factories."""
    scopes = await _group_quality_scope(db, scope, product_line)
    return await _quality_dashboard(db, scope, scopes, _quality_window(period_start, period_end, as_of))


@router.get("/comparison", response_model=FactoryComparisonResponse)
async def comparison(
    metric_names: Optional[str] = Query(None, description="逗号分隔的指标名称"),
    product_line: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    as_of: AwareDatetime | None = None,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Compare factories side by side on standardized metrics."""
    scopes = await _group_quality_scope(db, scope, product_line)
    report = _quality_window(period_start, period_end, as_of)
    base = await _quality_dashboard(db, scope, scopes, report)
    names = [m.strip() for m in metric_names.split(",") if m.strip()] if metric_names else list(LEGACY_METRICS)
    can_read_iqc = await get_user_permission(scope.user, Module.IQC, db) >= PermissionLevel.VIEW
    factories = []
    for row in base.factories:
        values = {}
        for name in names:
            if name == "iqc_first_pass_rate":
                values[name] = (
                    await workbench_metrics_service.first_pass_rate(db, row.factory_id, scopes[row.factory_id], report)
                    if can_read_iqc else {"status": "unavailable", "value": None, "reason": "没有来料判定查看权限"}
                )
            else:
                values[name] = getattr(row, name, None) if name in {*LEGACY_METRICS, *GROUP_METRICS} else None
        factories.append(FactoryComparisonItem(
            factory_id=row.factory_id, factory_code=row.factory_code, factory_name=row.factory_name, metrics=values,
        ))
    return FactoryComparisonResponse(factories=factories, metric_names=names)


@router.get("/dashboard/factories/{selected_factory}/records")
async def group_quality_records(
    selected_factory: uuid.UUID,
    metric: Literal["open_capa", "abnormal_iqc", "active_scar"],
    product_line: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    as_of: AwareDatetime | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    scopes = await _group_quality_scope(db, scope, product_line)
    lines = scopes.get(selected_factory)
    if not lines or metric not in await workbench_metrics_service.readable_sources(db, scope):
        raise HTTPException(403, "没有对应工厂及来源记录的查看权限")
    report = _quality_window(period_start, period_end, as_of)
    try:
        items = await workbench_metrics_service.metric_rows(db, metric, selected_factory, lines, report)
    except (DBAPIError, TimeoutError) as error:
        raise HTTPException(503, "质量数据来源暂时无法查询") from error
    first = (page - 1) * page_size
    return {"items": items[first:first + page_size], "total": len(items), "page": page, "page_size": page_size,
            "as_of": report.as_of, "period_start": report.period_start, "period_end": report.period_end}


# --- Shared Suppliers & Cross-Factory Audits ---


@router.get("/suppliers", response_model=list[SharedSupplierResponse])
async def shared_suppliers(
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Get suppliers with shared profiles across accessible factories."""
    await _require_group_view(scope.user, db)
    return await group_service.get_shared_suppliers(db, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)


@router.get("/audits", response_model=list[CrossFactoryAuditResponse])
async def cross_factory_audits(
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Get audit programs that span multiple factories."""
    await _require_group_view(scope.user, db)
    return await group_service.get_cross_factory_audits(db, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)


@router.post("/suppliers/merge", response_model=MergedSupplierResponse)
async def merge_suppliers(
    data: SupplierMergeRequest,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Merge supplier records from different factories into a shared profile."""
    await _require_group_admin(scope.user, db)
    try:
        return await group_service.merge_suppliers(db, data.supplier_ids, data.shared_profile_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/audits/{program_id}/factories", response_model=AuditProgramFactoriesResponse)
async def get_audit_factories(
    program_id: uuid.UUID = Path(...),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Get target factories for an audit program."""
    await _require_group_view(scope.user, db)
    try:
        return await group_service.get_audit_program_factories(db, program_id, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/audits/{program_id}/factories", response_model=AuditProgramFactoriesResponse)
async def add_audit_factory(
    program_id: uuid.UUID = Path(...),
    data: AuditFactoryAssignment = ...,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Add a factory to an audit program."""
    await _require_group_admin(scope.user, db)
    try:
        return await group_service.add_factory_to_audit_program(db, program_id, data.factory_id, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/audits/{program_id}/factories/{fid}", response_model=AuditProgramFactoriesResponse)
async def remove_audit_factory(
    program_id: uuid.UUID = Path(...),
    fid: uuid.UUID = Path(...),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Remove a factory from an audit program."""
    level = await get_user_permission(scope.user, Module.GROUP, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 group 模块的 ADMIN 权限")
    try:
        return await group_service.remove_factory_from_audit_program(db, program_id, fid, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# --- Factory CRUD (group-level) ---


@router.get("/factories", response_model=FactoryListResponse)
async def list_all_factories(
    is_active: Optional[bool] = Query(None),
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """List factories accessible to the current user (group-level view)."""
    await _require_group_view(scope.user, db)
    factories = await list_factories(db, is_active=is_active, accessible_factory_ids=scope.factory_scope.accessible_factory_ids)
    items = [FactoryResponse.model_validate(f) for f in factories]
    return FactoryListResponse(items=items, total=len(items))


@router.post("/factories", response_model=FactoryResponse, status_code=201)
async def create_new_factory(
    data: FactoryCreate,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
):
    """Create a new factory (group admin only)."""
    await _require_group_admin(scope.user, db)
    try:
        factory = await create_factory(db, data, user_id=scope.user.user_id)
        return FactoryResponse.model_validate(factory)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/factories/{fid}", response_model=FactoryResponse)
async def update_existing_factory(
    fid: uuid.UUID = Path(...),
    data: FactoryUpdate = ...,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update a factory (group admin only)."""
    await _require_group_admin(user, db)
    try:
        factory = await update_factory(db, fid, data, user_id=user.user_id)
        return FactoryResponse.model_validate(factory)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/factories/{fid}", response_model=FactoryResponse)
async def deactivate_existing_factory(
    fid: uuid.UUID = Path(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate a factory (group admin only)."""
    await _require_group_admin(user, db)
    try:
        factory = await deactivate_factory(db, fid, user_id=user.user_id)
        return FactoryResponse.model_validate(factory)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
