import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission, require_edit
from app.database import get_db
from app.models.quality_goal import QualityGoal
from app.services import quality_goal_follow_up, quality_goal_report, quality_goal_results, quality_goal_service
from app.services.report_budget import ReportBudget, report_slot

router = APIRouter(prefix="/api/quality-goals", tags=["quality-goals"])


_SHARED_GOAL_STATUSES = ("active", "archived")


def _check_goal_access(goal: QualityGoal, scope: RequestScope) -> None:
    if not is_factory_visible(goal.factory_id, scope):
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_line(goal.level, goal.product_line_code, scope)


def _check_goal_line(level: int, product_line_code: str | None, scope: RequestScope) -> None:
    if level == 1 and product_line_code is None and scope.pl_scope.mode in {"ALL", "EXPLICIT"}:
        return
    check_product_line_access(product_line_code, scope)


async def _authorized_goal(db: AsyncSession, scope: RequestScope, goal_id: uuid.UUID, required: PermissionLevel, *,
                           bounded: bool = False) -> QualityGoal:
    permission = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if permission < required:
        raise HTTPException(403, "当前权限无法执行质量目标操作")
    if bounded:
        # A goal holds the entire version history as JSONB. Reject oversized
        # legacy objects in PostgreSQL before loading them into the API process.
        columns = select(QualityGoal.level, QualityGoal.factory_id, QualityGoal.product_line_code, QualityGoal.status)
        identity = (await db.execute(columns.where(QualityGoal.goal_id == goal_id))).one_or_none()
        if identity is None or (permission == PermissionLevel.VIEW and identity.status not in _SHARED_GOAL_STATUSES):
            raise HTTPException(404, "quality goal not found")
        _check_goal_access(identity, scope)
        query = select(QualityGoal).where(QualityGoal.goal_id == goal_id)
        if required >= PermissionLevel.CREATE:
            query = query.with_for_update()
        records = await ReportBudget().fetch(db, query)
        goal = records[0][0] if records else None
    else:
        goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None or (permission == PermissionLevel.VIEW and goal.status not in _SHARED_GOAL_STATUSES):
        raise HTTPException(404, "quality goal not found")
    _check_goal_access(goal, scope)
    return goal

@router.get("", response_model=schemas.quality_goal.QualityGoalListResponse)
async def list_quality_goals(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    level: int | None = Query(None),
    product_line_code: str | None = Query(None, alias="product_line"),
    status: str | None = Query(None),
    period: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 VIEW 权限")
    # Product line scope filtering
    if scope.pl_scope.mode == "NONE":
        return schemas.quality_goal.QualityGoalListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None
    items, total = await quality_goal_service.list_quality_goals(
        db, page, page_size, level, product_line_code, status, period,
        factory_id=scope.effective_factory_id,
        allowed_product_lines=allowed_pls,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        visible_statuses=_SHARED_GOAL_STATUSES if level_perm == PermissionLevel.VIEW else None,
    )
    return schemas.quality_goal.QualityGoalListResponse(
        items=[schemas.quality_goal.QualityGoalResponse.model_validate(g) for g in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=schemas.quality_goal.QualityGoalResponse)
async def create_quality_goal(
    req: schemas.quality_goal.QualityGoalCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        _check_goal_line(req.level, req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建质量目标")
        goal = await quality_goal_service.create_quality_goal(
            db,
            parent_id=req.parent_id,
            level=req.level,
            product_line=req.product_line_code,
            name=req.name,
            target_value=req.target_value,
            unit=req.unit,
            period=req.period,
            owner_id=req.owner_id,
            description=req.description,
            user_id=scope.user.user_id,
            factory_id=factory_id,
            definition=req.definition,
            process_code=req.process_code,
        )
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/stats")
async def get_stats(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 VIEW 权限")
    return await quality_goal_service.get_quality_goal_stats(
        db, factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_lines=None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
        visible_statuses=_SHARED_GOAL_STATUSES if level == PermissionLevel.VIEW else None,
    )


@router.get("/annual-review")
async def annual_review(
    year: int = Query(ge=1900, le=9999),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.QUALITY_GOAL, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要质量目标模块的 VIEW 权限")
    goals, _ = await quality_goal_service.list_quality_goals(
        db, page_size=1000, level=1, period="年度", status="active", factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_lines=None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
    )
    items = [
        {"goal_id": goal.goal_id, "owner_id": goal.owner_id, "definition": goal.definition,
         "version": goal.version, "status": "review_due"}
        for goal in goals if ((goal.definition or {}).get("year") or goal.created_at.year) < year
    ]
    return {"items": items, "total": len(items), "year": year}


@router.get("/{goal_id}", response_model=schemas.quality_goal.QualityGoalResponse)
async def get_quality_goal(
    goal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 VIEW 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None or (level == PermissionLevel.VIEW and goal.status not in _SHARED_GOAL_STATUSES):
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    return schemas.quality_goal.QualityGoalResponse.model_validate(goal)


@router.put("/{goal_id}", response_model=schemas.quality_goal.QualityGoalResponse)
async def update_quality_goal(
    goal_id: uuid.UUID,
    req: schemas.quality_goal.QualityGoalUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    require_edit(level_perm)
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    if req.actual_value is not None and goal.owner_id != scope.user.user_id and level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="仅目标责任人或审批人可更新实绩")
    try:
        goal = await quality_goal_service.update_quality_goal(
            db,
            goal=goal,
            name=req.name,
            target_value=req.target_value,
            actual_value=req.actual_value,
            unit=req.unit,
            period=req.period,
            owner_id=req.owner_id,
            description=req.description,
            user_id=scope.user.user_id,
            settings=req.model_dump(include={"parent_id", "definition", "process_code"}, exclude_unset=True),
        )
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{goal_id}")
async def delete_quality_goal(
    goal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    require_edit(level_perm)
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        await quality_goal_service.delete_quality_goal(db, goal, scope.user.user_id)
        return {"message": "quality goal deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/submit", response_model=schemas.quality_goal.QualityGoalResponse)
async def submit_for_approval(
    goal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 CREATE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        goal = await quality_goal_service.submit_for_approval(db, goal, scope.user.user_id)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/withdraw", response_model=schemas.quality_goal.QualityGoalResponse)
async def withdraw_submission(
    goal_id: uuid.UUID,
    req: schemas.quality_goal.QualityGoalDecisionRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 CREATE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        goal = await quality_goal_service.withdraw_submission(db, goal, scope.user.user_id, req.version if req else None)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/approve", response_model=schemas.quality_goal.QualityGoalResponse)
async def approve_goal(
    goal_id: uuid.UUID,
    req: schemas.quality_goal.QualityGoalDecisionRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 APPROVE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        goal = await quality_goal_service.approve_goal(db, goal, scope.user.user_id, req.version if req else None)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/reject", response_model=schemas.quality_goal.QualityGoalResponse)
async def reject_goal(
    goal_id: uuid.UUID,
    req: schemas.quality_goal.QualityGoalRejectRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 APPROVE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        goal = await quality_goal_service.reject_goal(db, goal, req.reject_reason, scope.user.user_id, req.version)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/archive", response_model=schemas.quality_goal.QualityGoalResponse)
async def archive_goal(
    goal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 APPROVE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    try:
        goal = await quality_goal_service.archive_goal(db, goal, scope.user.user_id)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{goal_id}/actual-value", response_model=schemas.quality_goal.QualityGoalResponse)
async def update_actual_value(
    goal_id: uuid.UUID,
    req: schemas.quality_goal.QualityGoalUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level_perm = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    if level_perm < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要质量目标模块的 CREATE 权限")
    goal = await quality_goal_service.get_quality_goal(db, goal_id)
    if goal is None:
        raise HTTPException(status_code=404, detail="quality goal not found")
    _check_goal_access(goal, scope)
    if req.actual_value is not None and goal.owner_id != scope.user.user_id and level_perm < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="仅目标责任人或审批人可更新实绩")
    if req.actual_value is None:
        raise HTTPException(status_code=400, detail="actual_value is required")
    try:
        goal = await quality_goal_service.update_actual_value(db, goal, req.actual_value, scope.user.user_id)
        return schemas.quality_goal.QualityGoalResponse.model_validate(goal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{goal_id}/history")
async def goal_history(
    goal_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW)
    history = (goal.goal_data or {}).get("history", [])
    permission = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    return {"items": [entry for entry in history if entry["event"] != "goal_approved"
                      and (permission > PermissionLevel.VIEW or entry["event"] in {"approved", "revision_approved", "archived"})]}


@router.get("/{goal_id}/notifications")
async def goal_notifications(
    goal_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW)
    return {"items": [entry for entry in (goal.goal_data or {}).get("history", [])
                      if entry.get("recipient_id") == str(scope.user.user_id)]}


@router.get("/{goal_id}/versions")
async def list_goal_versions(
    goal_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW)
    permission = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    return {"items": [version for version in quality_goal_service.goal_versions(goal)
                      if permission > PermissionLevel.VIEW or version["status"] in _SHARED_GOAL_STATUSES]}


@router.post("/{goal_id}/versions")
async def propose_goal_revision(
    goal_id: uuid.UUID, req: schemas.quality_goal.QualityGoalRevisionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.CREATE)
    try:
        return await quality_goal_service.propose_revision(db, goal, req, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/versions/{version}/{action}")
async def decide_goal_revision(
    goal_id: uuid.UUID, version: int, action: Literal["submit", "approve"],
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    required = PermissionLevel.APPROVE if action == "approve" else PermissionLevel.CREATE
    goal = await _authorized_goal(db, scope, goal_id, required)
    try:
        return await quality_goal_service.decide_revision(db, goal, version, action, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


async def _public_result(db: AsyncSession, scope: RequestScope, result: dict) -> dict:
    permitted_modules = {
        module.value for module in (Module.IQC, Module.CUSTOMER_QUALITY)
        if await get_user_permission(scope.user, module, db) >= PermissionLevel.VIEW
    }
    lines = None if scope.pl_scope.mode == "ALL" else set(scope.pl_scope.codes or [])
    sources = [
        row if row["module"] in permitted_modules else {key: row[key] for key in ("module", "numerator", "denominator")}
        for row in result.get("sources", []) if lines is None or row["product_line_code"] in lines
    ]
    return result | {"sources": sources}


@router.get("/{goal_id}/results/{period}")
async def read_period_result(
    goal_id: uuid.UUID, period: str, version: int | None = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW)
    try:
        result = quality_goal_results.result_for(goal, period, version)
        return await _public_result(db, scope, result)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/calculate")
async def calculate_period_result(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.CalculateQualityGoalResult,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    try:
        async with report_slot(scope.user.user_id):
            goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.CREATE, bounded=True)
            allowed = None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or [])
            result = await quality_goal_results.calculate(db, goal, period, req.as_of, scope.user.user_id, allowed)
            return await _public_result(db, scope, result)
    except FileExistsError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/confirm")
async def confirm_period_result(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.ConfirmQualityGoalResult,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.APPROVE)
    try:
        result = await quality_goal_results.confirm(db, goal, period, req.result_id, scope.user.user_id)
        return await _public_result(db, scope, result)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{goal_id}/results/{period}/manual-adjustments")
async def list_period_adjustments(
    goal_id: uuid.UUID, period: str, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.CREATE)
    if await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "须拥有原始来料证据的读取权限")
    return {"items": quality_goal_results.manual_adjustments(goal, period)}


@router.post("/{goal_id}/results/{period}/manual-adjustments")
async def propose_period_adjustment(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.QualityGoalAdjustment,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.CREATE)
    if await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "须拥有原始来料证据的读取权限")
    permission = await get_user_permission(scope.user, Module.QUALITY_GOAL, db)
    try:
        return await quality_goal_results.propose_adjustment(
            db, goal, period, req, scope.user.user_id, is_approver=permission >= PermissionLevel.APPROVE,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/manual-adjustments/{adjustment_id}/approve")
async def approve_period_adjustment(
    goal_id: uuid.UUID, period: str, adjustment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.APPROVE)
    if await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "须拥有原始来料证据的读取权限")
    try:
        return await quality_goal_results.approve_adjustment(db, goal, period, adjustment_id, scope.user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{goal_id}/results/{period}/follow-up")
async def get_follow_up(
    goal_id: uuid.UUID, period: str, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW)
    record = quality_goal_results.follow_up_for(goal, period)
    if not record:
        raise HTTPException(404, "此期间没有跟进行动")
    return record


@router.put("/{goal_id}/results/{period}/follow-up/plan")
async def propose_follow_up_plan(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.QualityGoalFollowUpPlan,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.EDIT)
    try:
        return await quality_goal_follow_up.propose_plan(db, goal, period, req, scope.user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/follow-up/plan/approve")
async def approve_follow_up_plan(
    goal_id: uuid.UUID, period: str, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.APPROVE)
    try:
        return await quality_goal_follow_up.approve_plan(db, goal, period, scope.user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/follow-up/execution")
async def register_follow_up_execution(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.QualityGoalFollowUpExecution,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.CREATE)
    try:
        return await quality_goal_follow_up.register_execution(db, goal, period, req, scope.user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{goal_id}/results/{period}/follow-up/verify")
async def verify_follow_up(
    goal_id: uuid.UUID, period: str, req: schemas.quality_goal.QualityGoalFollowUpVerification,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.APPROVE)
    try:
        return await quality_goal_follow_up.verify_effectiveness(db, goal, period, req, scope.user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{goal_id}/results/{period}/export")
async def download_period_evidence(
    goal_id: uuid.UUID, period: str, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    try:
        async with report_slot(scope.user.user_id):
            goal = await _authorized_goal(db, scope, goal_id, PermissionLevel.VIEW, bounded=True)
            modules = {module.value for module in (Module.IQC, Module.CUSTOMER_QUALITY)
                       if await get_user_permission(scope.user, module, db) >= PermissionLevel.VIEW}
            allowed = None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or [])
            quality_goal_results.monthly_window(period)
            content = await quality_goal_report.render_confirmed_result(db, goal, period, allowed, modules)
            return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition": f'attachment; filename="quality-goal-{goal_id}-{period}.xlsx"'})
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
