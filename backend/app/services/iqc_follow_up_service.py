"""Route formal incoming quality exceptions to an accountable reviewer."""

from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.iqc_inspection import IqcInspection
from app.models.role import UserProductLine
from app.models.user import User
from app.services.apqp_participants import active_participant


async def record_follow_up(
    db: AsyncSession, inspection: IqcInspection, judge_id: UUID, confirmed_repeat: bool,
) -> None:
    if inspection.inspection_result != "rejected" or not inspection.product_line_code or not inspection.lot_no:
        return

    prior_id = None
    if confirmed_repeat:
        prior_id = await db.scalar(select(IqcInspection.inspection_id).where(
            IqcInspection.inspection_id != inspection.inspection_id,
            IqcInspection.supplier_id == inspection.supplier_id,
            IqcInspection.factory_id == inspection.factory_id,
            IqcInspection.product_line_code == inspection.product_line_code,
            IqcInspection.material_id == inspection.material_id,
            IqcInspection.part_no == inspection.part_no,
            IqcInspection.lot_no != inspection.lot_no,
            IqcInspection.re_inspection.is_(False),
            IqcInspection.status.in_(("judged", "closed")), IqcInspection.inspection_result == "rejected",
            IqcInspection.judged_at.is_not(None),
        ).order_by(IqcInspection.judged_at.desc(), IqcInspection.inspection_id).limit(1))
    if not inspection.has_safety_defect and not prior_id:
        return

    candidates = await db.scalars(
        select(User.user_id).join(UserProductLine, UserProductLine.user_id == User.user_id)
        .where(UserProductLine.product_line_code == inspection.product_line_code, User.is_active.is_(True))
        .order_by(User.created_at, User.user_id),
    )
    assignee_id = judge_id
    for candidate in candidates:
        if candidate in {judge_id, inspection.inspected_by}:
            continue
        user = await active_participant(db, candidate, inspection.factory_id, inspection.product_line_code)
        if (
            user and await get_user_permission(user, Module.IQC, db) == PermissionLevel.EDIT
            and max(await get_user_permission(user, Module.SCAR, db), await get_user_permission(user, Module.CAPA, db))
            >= PermissionLevel.CREATE
        ):
            assignee_id = candidate
            break

    recorded_at = inspection.judged_at
    days = 1 if inspection.has_safety_defect else 3
    due = recorded_at.astimezone(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=days)
    inspection.workflow_data = (inspection.workflow_data or {}) | {"follow_up": {
        "kind": "safety" if inspection.has_safety_defect else "repeat",
        "assignee_id": str(assignee_id),
        "due_date": due.isoformat(),
        "recorded_at": recorded_at.isoformat(),
        "previous_inspection_id": str(prior_id) if prior_id else None,
    }}


async def current_tasks(
    db: AsyncSession, assignee_id: UUID, as_of: datetime | None,
    factory_ids: list[UUID] | None, line_codes: list[str] | None,
) -> list[dict]:
    query = select(IqcInspection).where(
        IqcInspection.workflow_data["follow_up"]["assignee_id"].astext == str(assignee_id),
    )
    if factory_ids is not None:
        query = query.where(IqcInspection.factory_id.in_(factory_ids))
    if line_codes is not None:
        query = query.where(IqcInspection.product_line_code.in_(line_codes))

    tasks = []
    for inspection in await db.scalars(query):
        data = inspection.workflow_data["follow_up"]
        if as_of and datetime.fromisoformat(data["recorded_at"]) > as_of:
            continue
        completed_at = data.get("completed_at")
        if completed_at and (as_of is None or datetime.fromisoformat(completed_at) <= as_of):
            continue
        record_url = f"/iqc/inspections/{inspection.inspection_id}"
        action = "跟进安全缺陷" if data["kind"] == "safety" else "跟进重复来料异常"
        tasks.append({
            "task_id": f"iqc-follow-up:{inspection.inspection_id}", "task_kind": "iqc_follow_up", "source_module": "iqc",
            "source_id": str(inspection.inspection_id), "source_record_no": inspection.inspection_no,
            "product_line_code": inspection.product_line_code, "factory_id": str(inspection.factory_id),
            "assignee_id": str(assignee_id), "due_date": data["due_date"], "lot_no": inspection.lot_no,
            "title": action, "next_action": action, "status": "pending", "relationship": "assigned",
            "evidence_url": record_url, "record_url": record_url,
        })
    return tasks


def complete_follow_up(inspection: IqcInspection) -> None:
    workflow = inspection.workflow_data or {}
    follow_up = workflow.get("follow_up")
    if follow_up and not follow_up.get("completed_at"):
        inspection.workflow_data = workflow | {"follow_up": follow_up | {
            "completed_at": datetime.now(UTC).isoformat(),
        }}
