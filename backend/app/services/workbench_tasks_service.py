from datetime import UTC, date, datetime
from uuid import UUID, uuid5

from sqlalchemy import and_, or_, select

from app.core.deps import RequestScope
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit import AuditLog
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.quality_goal import QualityGoal
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.services import scar_effectiveness_service, scar_issuance_service
from app.services.workbench_metrics_service import FACTORY_ZONE

REVIEW_ACTIONS = {"pending", "in_progress", "completed"}
DUE_ORDER = {"overdue": 0, "due_today": 1, "upcoming": 2, "unscheduled": 3}


def _workbench(output: ReviewOutput) -> dict:
    return dict((output.workflow_data or {}).get("workbench") or {})


def _store(output: ReviewOutput, workbench: dict) -> None:
    output.workflow_data = dict(output.workflow_data or {}) | {"workbench": workbench}


def _due_state(due_date: str | None, today: date) -> str:
    if due_date is None:
        return "unscheduled"
    deadline = date.fromisoformat(due_date[:10])
    if deadline < today:
        return "overdue"
    return "due_today" if deadline == today else "upcoming"


def sort_tasks(tasks: list[dict], as_of: datetime | None) -> list[dict]:
    today = (as_of or datetime.now(UTC)).astimezone(FACTORY_ZONE).date()
    for task in tasks:
        task["due_state"] = _due_state(task.get("due_date"), today)
    return sorted(tasks, key=lambda task: (
        task.get("relationship") == "shared", DUE_ORDER[task["due_state"]],
        task.get("due_date") or "",
        -datetime.fromisoformat(task["updated_at"]).timestamp() if task.get("task_kind") == "agent_investigation" else 0,
        str(task.get("task_id") or task.get("id") or task.get("scar_id")),
    ))


def _signed_review_rows() -> object:
    signed = (
        select(ReviewReport.review_id, ReviewReport.version_no)
        .where(ReviewReport.finalized_at.is_not(None), ReviewReport.finalized_by.is_not(None))
        .distinct(ReviewReport.review_id)
        .order_by(ReviewReport.review_id, ReviewReport.version_no.desc())
        .subquery()
    )
    return (
        select(ReviewOutput, ManagementReview, signed.c.version_no)
        .join(ManagementReview, ReviewOutput.review_id == ManagementReview.review_id)
        .outerjoin(signed, signed.c.review_id == ManagementReview.review_id)
        .where(ManagementReview.report_status == "final", ReviewOutput.factory_id == ManagementReview.factory_id)
    )


def _scope_conditions(scopes: dict[UUID, list[str]]) -> tuple:
    return (or_(*(and_(
        ManagementReview.factory_id == factory_id, ManagementReview.product_line_code.in_(lines),
    ) for factory_id, lines in scopes.items())),)


def _review_task(output, review, version, relationship, workbench):
    task_id = str(output.output_id)
    verify = output.status == "completed"
    who = review.chair_person_id if verify else output.responsible_id
    path = f"/management-reviews/{review.review_id}?output={task_id}"
    origin = {"source_module": "management_review", "source_id": str(review.review_id)}
    return {
        "id": task_id, "task_id": task_id, "source_id": task_id, "title": output.description,
        "task_kind": "management_review", "source_module": "management_review", "review_id": str(review.review_id),
        "source_record_no": review.doc_no, "source_version": version,
        "assignee_id": str(who) if who else None, "owner_id": str(who) if who else None,
        "product_line_code": review.product_line_code,
        "factory_id": str(review.factory_id), "relationship": relationship, "status": output.status,
        "due_date": output.due_date.isoformat() if output.due_date else None, "record_url": path, "detail_url": path,
        "action_kind": "verify" if verify else "implement",
        "next_action": "核对执行证据并验证" if verify else "完成安排并提交实际执行证据",
        "origins": [origin, *workbench.get("origins", [])],
    }


def _shared_task(output, review, claim):
    task_id = str(output.output_id)
    return {
        "id": task_id, "task_id": task_id, "source_id": task_id, "title": claim["summary"], "summary": claim["summary"],
        "source_module": "management_review", "source_record_no": review.doc_no, "product_line_code": review.product_line_code,
        "relationship": "shared", "task_kind": "management_review_shared", "status": "shared",
    }


async def review_tasks(db, scope: RequestScope, scopes, view: str) -> list[dict]:
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.VIEW or not scopes:
        return []
    can_view_goals = await get_user_permission(scope.user, Module.QUALITY_GOAL, db) >= PermissionLevel.VIEW
    selected = _signed_review_rows().where(*_scope_conditions(scopes))
    rows = []
    for output, review, version in (await db.execute(selected)).all():
        workbench = _workbench(output)
        if not can_view_goals:
            workbench.pop("origins", None)
        shared = (workbench.get("shares") or {}).get(str(scope.user.user_id))
        if shared is not None and view == "shared":
            rows.append(_shared_task(output, review, shared))
            continue
        if view == "shared":
            continue
        assigned = output.responsible_id == scope.user.user_id
        verification = review.chair_person_id == scope.user.user_id and level >= PermissionLevel.APPROVE
        historical = output.status in {"verified", "cancelled"}
        if view == "history":
            if historical and (assigned or verification):
                rows.append(_review_task(output, review, version, "history", workbench))
            continue
        if output.status not in REVIEW_ACTIONS:
            continue
        if view == "team" and level >= PermissionLevel.APPROVE:
            relationship = "team"
        elif output.status == "completed" and verification:
            relationship = "approval"
        elif output.status != "completed" and assigned:
            relationship = "assigned"
        else:
            continue
        rows.append(_review_task(output, review, version, relationship, workbench))
    return rows


async def review_task(db, scope, scopes, task_id: UUID, *, edit: bool = False):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < (PermissionLevel.APPROVE if edit else PermissionLevel.VIEW) or not scopes:
        return None
    query = _signed_review_rows().where(ReviewOutput.output_id == task_id, *_scope_conditions(scopes))
    if edit:
        query = query.with_for_update(of=ReviewOutput)
    entry = (await db.execute(query)).one_or_none()
    if not entry:
        return None
    output, review, version = entry
    workbench = _workbench(output)
    if await get_user_permission(scope.user, Module.QUALITY_GOAL, db) < PermissionLevel.VIEW:
        workbench.pop("origins", None)
    if edit or output.responsible_id == scope.user.user_id:
        return output, review, _review_task(output, review, version, "assigned", workbench)
    if review.chair_person_id == scope.user.user_id and level >= PermissionLevel.APPROVE:
        return output, review, _review_task(output, review, version, "approval", workbench)
    claim = (workbench.get("shares") or {}).get(str(scope.user.user_id))
    if claim:
        return output, review, _shared_task(output, review, claim)
    return None


async def normalize_personal_tasks(db, tasks: list[dict]) -> list[dict]:
    goal_ids = {UUID(task["source_id"]) for task in tasks if task.get("source_module") == "quality_goal"}
    goals = {}
    if goal_ids:
        goals = dict((await db.execute(select(QualityGoal.goal_id, QualityGoal.doc_no).where(QualityGoal.goal_id.in_(goal_ids)))).all())
    result = []
    for task in tasks:
        if task.get("task_kind") == "internal_audit":
            task = task | {"source_module": "audit", "next_action": task.get("action"), "relationship": "assigned"}
        elif task.get("source_module") == "quality_goal":
            task = task | {
                "source_record_no": goals.get(UUID(task["source_id"])), "relationship": "assigned",
                "next_action": task.get("next_action") or "提交结果和改进证据",
                "record_url": task.get("detail_url"),
            }
        result.append(task)
    return result


async def scar_actions(db, user_id: UUID, level: PermissionLevel, factory_ids, filter_codes) -> list[dict]:
    draft = SupplierSCAR.issuance_history["drafted_by"].astext == str(user_id)
    approver = SupplierSCAR.issuance_history["draft_submissions"][-1]["approver_id"].astext == str(user_id)
    closed_next = SupplierSCAR.verification_history["runs"][-1]["verified_by"].astext == str(user_id)
    choices = [and_(SupplierSCAR.status == "draft", draft)]
    if level >= PermissionLevel.APPROVE:
        choices.extend([
            and_(SupplierSCAR.status == "pending_approval", approver),
            and_(SupplierSCAR.status == "verified", closed_next),
        ])
    else:
        choices = choices[:1]
    query = select(SupplierSCAR).where(or_(*choices))
    if factory_ids is not None:
        query = query.where(SupplierSCAR.factory_id.in_(factory_ids))
    if filter_codes is not None:
        query = query.where(SupplierSCAR.product_line_code.in_(filter_codes))
    result = []
    for scar in await db.scalars(query):
        if scar.status == "verified":
            history = scar_effectiveness_service.verification_history(scar)
            if not history.runs or history.runs[-1].result != "passed":
                continue
        if scar.status == "pending_approval":
            submissions = scar_issuance_service.history_for(scar).draft_submissions
            if not submissions or submissions[-1].returned_at is not None:
                continue
        verb, description = {"draft": ("submit", "提交草稿审批"), "pending_approval": ("approve", "核对草稿并审批发单"),
                             "verified": ("close", "核对有效性结果并结案")}[scar.status]
        identifier = str(uuid5(scar.scar_id, f"workbench-scar:{verb}"))
        path = f"/scars/{scar.scar_id}"
        result.append({
            "id": identifier, "task_id": identifier, "source_id": str(scar.scar_id),
            "task_kind": "scar_review", "source_module": "scar", "source_record_no": scar.scar_no,
            "title": scar.scar_no, "assignee_id": str(user_id), "factory_id": str(scar.factory_id),
            "product_line_code": scar.product_line_code, "relationship": "assigned" if verb == "submit" else "approval",
            "action_kind": verb, "status": "pending", "due_date": scar.due_date.isoformat() if scar.due_date else None,
            "reason": description, "next_action": description, "detail_url": path, "record_url": path,
        })
    return result


async def _record_workbench(db, output, action, actor, workbench, changes):
    _store(output, workbench)
    db.add(AuditLog(
        table_name=ReviewOutput.__tablename__, record_id=output.output_id, factory_id=output.factory_id,
        action=action, operated_by=actor.user_id, changed_fields=changes,
    ))
    await db.commit()


async def add_origin(db, output, review, actor, goal_id: UUID, period: str):
    if await get_user_permission(actor, Module.QUALITY_GOAL, db) < PermissionLevel.VIEW:
        raise ValueError("关联质量目标需要目标查看权限")
    goal = await db.get(QualityGoal, goal_id)
    if (goal is None or (goal.factory_id, goal.product_line_code) != (review.factory_id, review.product_line_code)
            or goal.status not in {"active", "completed"}):
        raise ValueError("关联来源须为同工厂同产线的正式质量目标")
    origin = {"source_module": "quality_goal", "source_id": str(goal.goal_id), "period": period}
    workbench = _workbench(output)
    origins = workbench.get("origins") or []
    if origin not in origins:
        workbench["origins"] = [*origins, origin]
        await _record_workbench(db, output, "ADD_WORKBENCH_ORIGIN", actor, workbench, origin)
    return origin


async def share(db, output, actor, user_ids: list[UUID], summary: str):
    allowed = set(await db.scalars(select(User.user_id).where(User.user_id.in_(user_ids), User.is_active.is_(True))))
    if allowed != set(user_ids):
        raise ValueError("共享对象必须是有效账号")
    workbench = _workbench(output)
    old_shares = workbench.get("shares") or {}
    shares = old_shares | {str(user_id): {"summary": summary} for user_id in user_ids}
    if shares != old_shares:
        workbench["shares"] = shares
        await _record_workbench(db, output, "SHARE_WORKBENCH_TASK", actor, workbench, {
            "user_ids": sorted(str(user_id) for user_id in allowed), "summary": summary,
        })
    return {"summary": summary}


async def revoke_share(db, output, actor, user_id: UUID):
    workbench = _workbench(output)
    shares = dict(workbench.get("shares") or {})
    if shares.pop(str(user_id), None) is not None:
        workbench["shares"] = shares
        await _record_workbench(db, output, "REVOKE_WORKBENCH_TASK", actor, workbench, {"user_id": str(user_id)})


async def history(db, output) -> list[dict]:
    rows = await db.scalars(select(AuditLog).where(
        AuditLog.table_name == ReviewOutput.__tablename__, AuditLog.record_id == output.output_id,
        or_(AuditLog.factory_id == output.factory_id, AuditLog.factory_id.is_(None)),
    ).order_by(AuditLog.operated_at, AuditLog.log_id))
    changes = []
    for row in rows:
        fields = row.changed_fields or {}
        transfer = {target: fields[source] for source, target in (
            ("responsible_id", "assignee_id"), ("due_date", "due_date"),
        ) if isinstance(fields.get(source), dict)}
        if not transfer:
            continue
        changes.append({
            "action": "reassign", "operated_by": row.operated_by, "operated_at": row.operated_at,
            "before": {key: val.get("before") for key, val in transfer.items()},
            "after": {key: val.get("after") for key, val in transfer.items()}, "reason": fields.get("reason"),
        })
    return changes
