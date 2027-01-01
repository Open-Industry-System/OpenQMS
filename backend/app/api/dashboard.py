from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.deps import RequestScope, get_request_scope
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.core.tenant import tenant_schema
from app.database import get_db
from app.models.user_dashboard_layout import UserDashboardLayout
from app.schemas import dashboard_layout as layout_schemas
from app.services import (
    complaint_evidence_service,
    customer_audit_evidence_service,
    dashboard_service,
    internal_audit_finding_service,
    iqc_amendment_service,
    iqc_follow_up_service,
    quality_goal_follow_up,
    scar_issuance_service,
    supplier_reassessment_service,
    workbench_agent_tasks,
    workbench_metrics_service,
    workbench_tasks_service,
)
from app.services.supplier_risk.service import current_risk_tasks

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def _resolve_filter_codes(scope: RequestScope, product_line: str | None = None) -> tuple[list[str] | None, bool]:
    """Resolve product line filter codes from scope + optional product_line query param.

    Returns (filter_codes, should_return_empty):
      - filter_codes: list of codes to filter on, or None for no filter
      - should_return_empty: True if the user has no access at all
    """
    if scope.pl_scope.mode == "NONE" or scope.factory_scope.accessible_factory_ids == []:
        return None, True
    elif scope.pl_scope.mode == "ALL":
        if product_line:
            return [product_line], False
        return None, False
    else:  # EXPLICIT
        if not scope.pl_scope.codes:
            return None, True
        if product_line:
            if product_line not in (scope.pl_scope.codes or []):
                raise HTTPException(403, f"无权访问产品线 '{product_line}'")
            return [product_line], False
        return scope.pl_scope.codes, False


async def _personal_tasks(
    db: AsyncSession, scope: RequestScope, filter_codes: list[str] | None, as_of: datetime | None = None,
    *, scopes: dict[UUID, list[str]] | None = None,
) -> list[dict]:
    factory_ids = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    tasks = []
    scar_level = await get_user_permission(scope.user, Module.SCAR, db)
    if scar_level >= PermissionLevel.CREATE:
        try:
            async with db.begin_nested():
                tasks.extend(await scar_issuance_service.current_tasks(db, scope.user.user_id, as_of, factory_ids, filter_codes))
                tasks.extend(await workbench_tasks_service.scar_actions(db, scope.user.user_id, scar_level, factory_ids, filter_codes))
        except (DBAPIError, TimeoutError):
            pass
    can_view_iqc = await get_user_permission(scope.user, Module.IQC, db) >= PermissionLevel.VIEW
    if can_view_iqc:
        tasks.extend(await iqc_amendment_service.current_impact_reviews(db, scope.user.user_id, as_of, factory_ids, filter_codes))
        tasks.extend(await iqc_follow_up_service.current_tasks(db, scope.user.user_id, as_of, factory_ids, filter_codes))
    if await get_user_permission(scope.user, Module.CUSTOMER_AUDIT, db) >= PermissionLevel.VIEW:
        tasks.extend(await customer_audit_evidence_service.current_tasks(
            db, scope.user.user_id, as_of, factory_ids, filter_codes,
        ))
    if await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db) >= PermissionLevel.VIEW:
        tasks.extend(await complaint_evidence_service.current_tasks(db, scope.user.user_id, as_of, factory_ids, filter_codes))
    if await get_user_permission(scope.user, Module.AUDIT, db) >= PermissionLevel.VIEW:
        tasks.extend(await internal_audit_finding_service.current_tasks(db, scope.user.user_id, as_of, factory_ids, filter_codes))
    if await get_user_permission(scope.user, Module.SUPPLIER, db) >= PermissionLevel.APPROVE:
        tasks.extend(await supplier_reassessment_service.current_tasks(
            db, scope.user.user_id, as_of, factory_ids, filter_codes, can_view_iqc=can_view_iqc,
        ))
    if await get_user_permission(scope.user, Module.SUPPLIER_RISK, db) >= PermissionLevel.EDIT:
        tasks.extend(await current_risk_tasks(db, scope.user.user_id, as_of, factory_ids, filter_codes))
    if await get_user_permission(scope.user, Module.QUALITY_GOAL, db) >= PermissionLevel.VIEW:
        tasks.extend(await quality_goal_follow_up.current_tasks(db, scope.user.user_id, factory_ids, filter_codes))
    if await get_user_permission(scope.user, Module.CAPA, db) >= PermissionLevel.VIEW:
        from app.services.capa_gate_evidence import current_tasks as current_capa_tasks
        tasks.extend(await current_capa_tasks(db, scope.user.user_id, factory_ids, filter_codes))
    review = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db) >= PermissionLevel.VIEW
    if review or settings.AGENT_TASK_RUNTIME_ENABLED:
        if scopes is None:
            scopes = await workbench_metrics_service.active_factory_lines(db, scope)
            if filter_codes is not None:
                allowed = set(filter_codes)
                scopes = {factory: [line for line in lines if line in allowed] for factory, lines in scopes.items()}
        if review:
            tasks.extend(await workbench_tasks_service.review_tasks(db, scope, scopes, "mine"))
        tasks.extend(await workbench_agent_tasks.investigations(db, scope, scopes, "mine"))
    normalized = await workbench_tasks_service.normalize_personal_tasks(db, tasks)
    return workbench_tasks_service.sort_tasks(normalized, as_of)


async def _quality_goal_rows(
    db: AsyncSession, scope: RequestScope, filter_codes: list[str] | None,
    period: str | None = None, as_of: datetime | None = None,
) -> list[dict]:
    if await get_user_permission(scope.user, Module.QUALITY_GOAL, db) < PermissionLevel.VIEW:
        return []
    factory_ids = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    local = (as_of or datetime.now(ZoneInfo("Asia/Shanghai"))).astimezone(ZoneInfo("Asia/Shanghai"))
    completed_period = (local.date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    return await quality_goal_follow_up.workbench_goals(db, period or completed_period, factory_ids, filter_codes)


@router.get("")
async def get_dashboard(
    product_line: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    filter_codes, empty = _resolve_filter_codes(scope, product_line)
    if empty:
        return {"kpi": {}, "trends": {}, "alerts": []}
    return await dashboard_service.get_dashboard(
        db, product_line_codes=filter_codes, access=await dashboard_service.dashboard_access(db, scope),
    )


@router.get("/kpi")
async def get_kpi(
    product_line: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    filter_codes, empty = _resolve_filter_codes(scope, product_line)
    if empty:
        return {}
    data = await dashboard_service.get_dashboard(
        db, product_line_codes=filter_codes, access=await dashboard_service.dashboard_access(db, scope),
    )
    return data["kpi"]


@router.get("/trends")
async def get_trends(
    product_line: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    filter_codes, empty = _resolve_filter_codes(scope, product_line)
    if empty:
        return {}
    data = await dashboard_service.get_dashboard(
        db, product_line_codes=filter_codes, access=await dashboard_service.dashboard_access(db, scope),
    )
    return data["trends"]


@router.get("/alerts")
async def get_alerts(
    product_line: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    filter_codes, empty = _resolve_filter_codes(scope, product_line)
    if empty:
        return {}
    return await dashboard_service.get_alerts(
        db, product_line_codes=filter_codes, access=await dashboard_service.dashboard_access(db, scope),
    )


@router.get("/summary")
async def get_summary(
    product_line: str | None = None,
    as_of: AwareDatetime | None = None,
    period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    period_start: date | None = None,
    period_end: date | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    scopes = await workbench_metrics_service.active_factory_lines(db, scope, product_line)
    if not scopes:
        if product_line:
            raise HTTPException(403, "该工厂及产品线不在当前有效授权范围")
        return {"scope_status": "no_access", "quality_data": {}, "my_tasks": [], "my_task_count": 0}
    filter_codes = [code for lines in scopes.values() for code in lines]
    try:
        report = workbench_metrics_service.window(period_start, period_end, as_of)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    summary = await dashboard_service.get_summary(
        db, product_line_codes=filter_codes, access=await dashboard_service.dashboard_access(db, scope),
    )
    readable = await workbench_metrics_service.readable_sources(db, scope)
    summary["scope_status"] = "available"
    summary["quality_data"] = await workbench_metrics_service.quality_data(db, scopes, readable, report)
    summary["my_tasks"] = await _personal_tasks(db, scope, filter_codes, as_of, scopes=scopes)
    summary["my_task_count"] = len(summary["my_tasks"])
    summary["quality_goals"] = await _quality_goal_rows(db, scope, filter_codes, period, as_of)
    summary["pending_actions"] += sum(task.get("task_kind") == "supplier_reassessment" for task in summary["my_tasks"])
    return summary


class WorkbenchTaskOrigin(BaseModel):
    source_module: Literal["quality_goal"]
    source_id: UUID
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class WorkbenchTaskShare(BaseModel):
    user_ids: list[UUID] = Field(min_length=1, max_length=100)
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


async def _workbench_scopes(db, scope, product_line=None, *, minimum=PermissionLevel.VIEW):
    if await get_user_permission(scope.user, Module.DASHBOARD, db) < minimum:
        raise HTTPException(403, "没有对应的工作台权限")
    scopes = await workbench_metrics_service.active_factory_lines(db, scope, product_line)
    if not scopes and product_line is not None:
        raise HTTPException(403, "该工厂及产线不在当前工作台范围")
    return scopes


@router.get("/tasks")
async def list_workbench_tasks(
    view: Literal["mine", "team", "shared", "history"] = "mine",
    product_line: str | None = None,
    as_of: AwareDatetime | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    scopes = await _workbench_scopes(db, scope, product_line,
                                     minimum=PermissionLevel.APPROVE if view == "team" else PermissionLevel.VIEW)
    if not scopes:
        rows = []
    elif view == "mine":
        rows = await _personal_tasks(db, scope, [line for codes in scopes.values() for line in codes], as_of, scopes=scopes)
    else:
        rows = await workbench_tasks_service.review_tasks(db, scope, scopes, view)
        rows.extend(await workbench_agent_tasks.investigations(db, scope, scopes, view))
        rows = workbench_tasks_service.sort_tasks(rows, as_of)
    first = (page - 1) * page_size
    return {"items": rows[first:first + page_size], "total": len(rows), "page": page, "page_size": page_size}


async def _review_workbench_task(db, scope, task_id, *, edit=False):
    scopes = await _workbench_scopes(db, scope, minimum=PermissionLevel.APPROVE if edit else PermissionLevel.VIEW)
    result = await workbench_tasks_service.review_task(db, scope, scopes, task_id, edit=edit)
    if result is None:
        raise HTTPException(404, "工作台任务不存在或不在当前范围")
    return result


@router.get("/tasks/{task_id}")
async def read_workbench_task(task_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    _, _, task = await _review_workbench_task(db, scope, task_id)
    return task


@router.get("/tasks/{task_id}/history")
async def read_workbench_task_history(
    task_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    output, _, task = await _review_workbench_task(db, scope, task_id)
    if task["relationship"] == "shared":
        raise HTTPException(403, "共享任务只包含获准共享的内容")
    return {"items": await workbench_tasks_service.history(db, output)}


@router.post("/tasks/{task_id}/origins")
async def add_workbench_task_origin(
    task_id: UUID, req: WorkbenchTaskOrigin, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    output, review, _ = await _review_workbench_task(db, scope, task_id, edit=True)
    try:
        return await workbench_tasks_service.add_origin(db, output, review, scope.user, req.source_id, req.period)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/tasks/{task_id}/share")
async def share_workbench_task(
    task_id: UUID, req: WorkbenchTaskShare, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    output, _, _ = await _review_workbench_task(db, scope, task_id, edit=True)
    try:
        return await workbench_tasks_service.share(db, output, scope.user, req.user_ids, req.summary)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.delete("/tasks/{task_id}/share/{user_id}")
async def revoke_workbench_task_share(
    task_id: UUID, user_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    output, _, _ = await _review_workbench_task(db, scope, task_id, edit=True)
    await workbench_tasks_service.revoke_share(db, output, scope.user, user_id)
    return {"task_id": task_id}


@router.get("/recent-actions")
async def get_recent_actions(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    codes, empty = _resolve_filter_codes(scope)
    if empty:
        return []
    return await dashboard_service.get_recent_actions(
        db, scope.user.user_id, access=await dashboard_service.dashboard_access(db, scope), product_line_codes=codes,
    )

@router.get("/layout")
async def get_layout(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    result = await db.execute(
        select(UserDashboardLayout).where(UserDashboardLayout.user_id == scope.user.user_id)
    )
    layout = result.scalar_one_or_none()

    if layout is None:
        from app.services.dashboard_service import get_default_layout

        default_config = await get_default_layout(db, scope.user)
        return layout_schemas.DashboardLayoutResponse(
            layout_id=None,
            user_id=scope.user.user_id,
            layout_config=layout_schemas.LayoutConfig.model_validate(default_config),
            created_at=None,
            updated_at=None,
        )

    from app.services.dashboard_service import filter_layout_by_permissions

    filtered_config = await filter_layout_by_permissions(layout.layout_config, scope.user, db)
    return layout_schemas.DashboardLayoutResponse(
        layout_id=layout.layout_id,
        user_id=layout.user_id,
        layout_config=layout_schemas.LayoutConfig.model_validate(filtered_config),
        created_at=layout.created_at.isoformat() if layout.created_at else None,
        updated_at=layout.updated_at.isoformat() if layout.updated_at else None,
    )


@router.put("/layout")
async def save_layout(
    req: layout_schemas.DashboardLayoutUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 EDIT 权限")
    from app.services.dashboard_service import (
        WIDGET_MIN_SIZES,
        WIDGET_MODULE_MAP,
    )

    access = await dashboard_service.dashboard_access(db, scope)
    seen_i = set()
    for widget in req.layout_config.lg:
        if widget.i in seen_i:
            raise HTTPException(status_code=400, detail=f"duplicate widget id: {widget.i}")
        seen_i.add(widget.i)

        if widget.x < 0 or widget.y < 0:
            raise HTTPException(status_code=400, detail="coordinates must be non-negative")
        if widget.w > 12 or widget.h > 50:
            raise HTTPException(status_code=400, detail="widget size exceeds grid bounds")
        if widget.x + widget.w > 12:
            raise HTTPException(status_code=400, detail="widget exceeds horizontal grid boundary")
        if widget.type not in WIDGET_MODULE_MAP:
            raise HTTPException(status_code=400, detail=f"invalid widget type: {widget.type}")

        if not access.allows_widget(widget.type):
            raise HTTPException(status_code=403, detail=f"no permission for widget type: {widget.type}")

        min_size = WIDGET_MIN_SIZES.get(widget.type, {"w": 1, "h": 1})
        if widget.w < min_size["w"] or widget.h < min_size["h"]:
            raise HTTPException(status_code=400, detail=f"widget {widget.type} size below minimum")

    result = await db.execute(
        select(UserDashboardLayout).where(UserDashboardLayout.user_id == scope.user.user_id)
    )
    layout = result.scalar_one_or_none()

    if layout is None:
        layout = UserDashboardLayout(
            user_id=scope.user.user_id,
            layout_config=req.layout_config.model_dump(),
        )
        db.add(layout)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(
                select(UserDashboardLayout).where(UserDashboardLayout.user_id == scope.user.user_id)
            )
            layout = result.scalar_one_or_none()
            if layout is None:
                raise
            layout.layout_config = req.layout_config.model_dump()
            await db.commit()
    else:
        layout.layout_config = req.layout_config.model_dump()
        await db.commit()

    await db.refresh(layout)

    return layout_schemas.DashboardLayoutResponse(
        layout_id=layout.layout_id,
        user_id=layout.user_id,
        layout_config=layout_schemas.LayoutConfig.model_validate(layout.layout_config),
        created_at=layout.created_at.isoformat() if layout.created_at else None,
        updated_at=layout.updated_at.isoformat() if layout.updated_at else None,
    )


@router.get("/widgets")
async def get_widgets(
    types: str = Query("", description="Comma-separated widget types"),
    product_line: str | None = None,
    period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")
    type_list = list(dict.fromkeys(t.strip() for t in (types or "").split(",") if t.strip()))
    filter_codes, empty = _resolve_filter_codes(scope, product_line)
    if empty:
        return layout_schemas.DashboardWidgetsResponse()
    if not type_list:
        return layout_schemas.DashboardWidgetsResponse(
            my_tasks=await _personal_tasks(db, scope, filter_codes),
            quality_goals=await _quality_goal_rows(db, scope, filter_codes, period),
        )

    from app.services.dashboard_service import WIDGET_MODULE_MAP

    invalid = [widget_type for widget_type in type_list if widget_type not in WIDGET_MODULE_MAP]
    if invalid:
        raise HTTPException(status_code=400, detail=f"unknown widget type: {', '.join(invalid)}")

    access = await dashboard_service.dashboard_access(db, scope)
    allowed_types = [kind for kind in type_list if access.allows_widget(kind)]
    quality_trend_allowed_modules = {"spc", "capa", "fmea"} & access.modules

    data = await dashboard_service.get_widgets_data(
        db, allowed_types, filter_codes, scope.user.user_id,
        quality_trend_allowed_modules=quality_trend_allowed_modules, access=access,
    )
    data["my_tasks"] = await _personal_tasks(db, scope, filter_codes)
    data["quality_goals"] = await _quality_goal_rows(db, scope, filter_codes, period)
    return layout_schemas.DashboardWidgetsResponse(**data)


from app.services.quality_trend_service import (
    InsufficientTrendDataError,
    LLMNotConfiguredError,
    LLMResponseParseError,
    RateLimitError,
    build_scope_description,
    build_scope_hash,
)
from app.services.quality_trend_service import (
    interpret_quality_trend as interpret_quality_trend_service,
)


class QualityTrendInterpretRequest(BaseModel):
    product_line: str | None = None


@router.post("/widgets/quality-trend/interpret")
async def interpret_quality_trend(
    req: QualityTrendInterpretRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.DASHBOARD, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 dashboard 模块的 VIEW 权限")

    filter_codes, empty = _resolve_filter_codes(scope, req.product_line)
    if empty:
        raise HTTPException(status_code=403, detail="无可访问产品线")

    quality_trend_allowed_modules = set()
    for module in ("spc", "capa", "fmea"):
        if await dashboard_service._user_can_view_module(scope.user, module, db):
            quality_trend_allowed_modules.add(module)

    scope_description = build_scope_description(filter_codes or None)
    scope_hash = await build_scope_hash(filter_codes or [])

    try:
        return await interpret_quality_trend_service(
            db=db,
            user_id=str(scope.user.user_id),
            factory_id=scope.effective_factory_id,
            accessible_factory_ids=scope.factory_scope.accessible_factory_ids,
            tenant_schema=tenant_schema(request),
            filter_codes=filter_codes or [],
            allowed_modules=quality_trend_allowed_modules,
            scope_description=scope_description,
            selected_product_line=filter_codes[0] if filter_codes and len(filter_codes) == 1 else None,
            scope_hash=scope_hash,
        )
    except RateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except LLMNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except InsufficientTrendDataError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LLMResponseParseError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="AI 解读生成失败") from exc
