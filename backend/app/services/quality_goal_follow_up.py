"""Manage approval, execution and independent verification of goal actions."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.customer_quality import Customer, CustomerComplaint, ShipmentRecord
from app.models.quality_goal import QualityGoal
from app.schemas.quality_goal import QualityGoalFollowUpExecution, QualityGoalFollowUpPlan, QualityGoalFollowUpVerification
from app.services.apqp_participants import active_participant
from app.services.quality_goal_results import follow_up_for, monthly_window, result_for, save_follow_up, stored_results
from app.services.quality_goal_service import CUSTOMER_PPM, _record_event, lock_goal


def _action(goal: QualityGoal, period: str) -> dict:
    action = follow_up_for(goal, period)
    if not action:
        raise LookupError("本期间没有已确认未达标产生的行动")
    return action


async def _persist(
    db: AsyncSession, goal: QualityGoal, period: str, action: dict, actor_id: uuid.UUID, operation: str,
) -> dict:
    save_follow_up(goal, period, action)
    _record_event(goal, operation, actor_id, period=period, result_id=action["result_id"], task_id=action["task_id"])
    db.add(AuditLog(table_name="quality_goals", record_id=goal.goal_id, action="UPDATE",
                    changed_fields={"follow_up": action["task_id"], "status": action["status"]},
                    operated_by=actor_id, factory_id=goal.factory_id))
    await db.commit()
    return action


async def propose_plan(
    db: AsyncSession, goal: QualityGoal, period: str, request: QualityGoalFollowUpPlan, actor_id: uuid.UUID,
) -> dict:
    goal = await lock_goal(db, goal)
    action = _action(goal, period)
    if actor_id != goal.owner_id:
        raise PermissionError("仅目标负责人可以提交整改方案")
    if action["status"] not in {"open", "plan_pending", "returned"} or action["result_id"] != str(request.result_id):
        raise ValueError("整改方案须对应已确认的本期未达标结果")
    if any(not text.strip() for text in (request.measures, request.resources, request.evaluation_method)):
        raise ValueError("整改措施、资源和验证方式不能为空")
    if not goal.product_line_code or not await active_participant(db, request.responsible_id, goal.factory_id, goal.product_line_code):
        raise ValueError("整改责任人不在目标厂线")
    if goal.data_source_formula == CUSTOMER_PPM:
        customer = await db.get(Customer, request.customer_id) if request.customer_id else None
        confirmed = next((row for row in stored_results(goal, period) if row["result_id"] == action["result_id"]), None)
        shipment_ids = [uuid.UUID(source["record_id"]) for source in (confirmed or {}).get("sources", [])
                        if source["module"] == "customer_quality" and source["included_in_denominator"]]
        matching = await db.scalar(select(ShipmentRecord.shipment_id).where(
            ShipmentRecord.shipment_id.in_(shipment_ids), ShipmentRecord.customer_id == request.customer_id,
        ).limit(1))
        if not customer or customer.factory_id != goal.factory_id or not matching or not (request.customer_requirement_ref or "").strip():
            raise ValueError("客户绩效方案须对应本期客户及客户要求文件")
    record = action | request.model_dump(mode="json") | {
        "status": "plan_pending", "assignee_id": str(request.responsible_id), "proposed_by": str(actor_id),
    }
    return await _persist(db, goal, period, record, actor_id, "follow_up_plan_submitted")


async def approve_plan(db: AsyncSession, goal: QualityGoal, period: str, actor_id: uuid.UUID) -> dict:
    goal = await lock_goal(db, goal)
    action = _action(goal, period)
    if action["status"] != "plan_pending":
        raise ValueError("没有待审批的整改方案")
    if action["proposed_by"] == str(actor_id):
        raise PermissionError("整改方案须由独立审批人批准")
    return await _persist(db, goal, period, action | {
        "status": "executing", "approved_by": str(actor_id), "approved_at": datetime.now(UTC).isoformat(),
    }, actor_id, "follow_up_plan_approved")


async def register_execution(
    db: AsyncSession, goal: QualityGoal, period: str, request: QualityGoalFollowUpExecution, actor_id: uuid.UUID,
) -> dict:
    goal = await lock_goal(db, goal)
    action = _action(goal, period)
    if action["assignee_id"] != str(actor_id):
        raise PermissionError("仅整改责任人可登记执行记录")
    if action["status"] != "executing" or any(not ref.strip() for ref in request.evidence_refs):
        raise ValueError("须先批准整改方案，并提供完成凭证")
    execution = request.model_dump(mode="json") | {"recorded_by": str(actor_id)}
    return await _persist(db, goal, period, action | {
        "status": "awaiting_verification", "execution": execution,
    }, actor_id, "follow_up_executed")


async def verify_effectiveness(
    db: AsyncSession, goal: QualityGoal, period: str, request: QualityGoalFollowUpVerification, actor_id: uuid.UUID,
) -> dict:
    goal = await lock_goal(db, goal)
    action = _action(goal, period)
    if action["assignee_id"] == str(actor_id):
        raise PermissionError("整改责任人不能验证自己的执行结果")
    if action["status"] != "awaiting_verification":
        raise ValueError("整改尚未提交有效的执行凭证")
    evidence = next((row for later, results in ((goal.goal_data or {}).get("results") or {}).items()
                     for row in results if later > period and row["result_id"] == str(request.result_id)), None)
    source_ids = {row["record_id"] for row in (evidence or {}).get("sources", [])
                  if row["included_in_denominator"] or row["included_in_numerator"]}
    if (not evidence or evidence["status"] != "achieved" or not evidence.get("period_ended")
            or not set(request.evidence_refs) <= source_ids):
        raise ValueError("须提供同一目标后续已达标周期的原始证据")
    return await _persist(db, goal, period, action | {
        "status": "verified", "verified_by": str(actor_id), "verified_at": datetime.now(UTC).isoformat(),
        "verification": request.model_dump(mode="json"),
    }, actor_id, "follow_up_verified")


def _scoped_goals(factory_ids, product_line_codes):
    query = select(QualityGoal).where(QualityGoal.status.in_(("active", "archived")), QualityGoal.goal_data.is_not(None))
    if factory_ids is not None:
        query = query.where(QualityGoal.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        query = query.where(QualityGoal.product_line_code.in_(product_line_codes))
    return query


async def workbench_goals(db, period, factory_ids, product_line_codes) -> list[dict]:
    monthly_window(period)
    rows = []
    for goal in await db.scalars(_scoped_goals(factory_ids, product_line_codes)):
        outcomes = stored_results(goal, period)
        if not outcomes:
            continue
        result = outcomes[-1]
        rows.append({key: result.get(key) for key in ("period", "result_id", "target_value", "actual_value", "gap", "status", "confirmed")}
                    | {"goal_id": str(goal.goal_id), "name": goal.name, "unit": goal.unit,
                       "formal_status": result["status"] if result["confirmed"] else None})
    return rows


async def current_tasks(db, user_id, factory_ids, product_line_codes) -> list[dict]:
    tasks = []
    for goal in await db.scalars(_scoped_goals(factory_ids, product_line_codes)):
        metadata = goal.goal_data
        for period, results in (metadata.get("results") or {}).items():
            action = follow_up_for(goal, period)
            if action and action["assignee_id"] == str(user_id) and action["status"] != "verified":
                tasks.append(action | {
                    "source_id": str(goal.goal_id), "title": goal.name, "source_module": "quality_goal",
                    "task_kind": "quality_goal_follow_up",
                })
            elif goal.owner_id == user_id and results[-1]["status"] == "data_pending":
                _, end = monthly_window(period)
                tasks.append({
                    "task_id": f"{goal.goal_id}:{period}:complete-data", "source_id": str(goal.goal_id), "title": goal.name,
                    "source_module": "quality_goal", "task_kind": "quality_goal_follow_up",
                    "assignee_id": str(user_id), "kind": "complete_data", "period": period,
                    "result_id": results[-1]["result_id"], "due_date": (end.date() + timedelta(days=3)).isoformat(),
                    "detail_url": f"/quality-goals?goal={goal.goal_id}&period={period}", "status": "open",
                })
    return tasks
