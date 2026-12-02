from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.user import User
from app.schemas.iqc import IqcHistoryEvent, IqcInspectionHistory
from app.services.iqc_amendment_service import impact_review, is_amendable, latest_defect_quantity
from app.services.iqc_inventory_service import LEGACY_INVENTORY_EVENTS, confirmed_legacy_receipts, inventory_events


FORMAL_RESULTS = {"accepted", "rejected"}


async def _original_judgment(db: AsyncSession, inspection: IqcInspection) -> IqcHistoryEvent | None:
    fields = AuditLog.changed_fields
    judgment = await db.scalar(select(AuditLog).where(
        AuditLog.table_name == IqcInspection.__tablename__, AuditLog.record_id == inspection.inspection_id,
        or_(AuditLog.factory_id.is_(None), AuditLog.factory_id == inspection.factory_id),
        AuditLog.action == "UPDATE", fields["status"]["after"].astext == "judged",
        fields["inspection_result"].astext.in_(FORMAL_RESULTS),
    ).order_by(AuditLog.operated_at, AuditLog.log_id).limit(1))
    if judgment:
        return IqcHistoryEvent(
            type="judgment", inspection_id=inspection.inspection_id, inspection_no=inspection.inspection_no,
            actor_id=judgment.operated_by, occurred_at=judgment.operated_at, evidence=str(judgment.log_id),
            result=judgment.changed_fields["inspection_result"],
        )
    if inspection.inspection_result in FORMAL_RESULTS and inspection.status in {"judged", "closed", "completed"}:
        return IqcHistoryEvent(
            type="judgment", inspection_id=inspection.inspection_id, inspection_no=inspection.inspection_no,
            actor_id=inspection.judged_by, occurred_at=inspection.judged_at, evidence=inspection.inspection_no,
            result=inspection.inspection_result,
        )
    return None


def _actor_id(value) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def _inventory_history(
    db: AsyncSession, inspection: IqcInspection, events: list[IqcInventoryEvent],
) -> list[IqcHistoryEvent]:
    by_id = {event.event_id: event for event in events}
    impact_tasks = {event.related_event_id: event for event in events if event.kind == "impact_review"}
    types = {"hold": "hold", "concession": "concession", "disposition": "disposition", "notice": "customer_notice"}
    history = []
    seen_refs = set()
    for event in events:
        payload = event.payload
        if event.kind == "amendment":
            amendment = payload["request"]
            review = impact_review(impact_tasks.get(event.event_id))
            history.append(IqcHistoryEvent(
                type="amendment", inspection_id=inspection.inspection_id, inspection_no=inspection.inspection_no,
                actor_id=event.operated_by, occurred_at=event.created_at, evidence=amendment["evidence_ref"],
                change=amendment["change"], reason=amendment["reason"],
                impact_review_task_id=review.task_id if review else None, impact_review=review,
            ))
            continue
        if event.kind in types:
            event_type = types[event.kind]
        elif event.kind == "release":
            event_type = "inventory_release" if payload["execution_mode"] == "local" else "release_request"
        elif event.kind == "receipt" and (parent := by_id.get(event.related_event_id)):
            if parent.kind == "release":
                event_type = "inventory_release" if payload["status"] == "succeeded" else "inventory_receipt"
            else:
                event_type = "disposition_receipt"
        else:
            continue
        if payload.get("event_id"):
            seen_refs.add(payload["event_id"])
        history.append(IqcHistoryEvent(
            type=event_type, inspection_id=inspection.inspection_id, inspection_no=inspection.inspection_no,
            actor_id=event.operated_by, occurred_at=event.created_at,
            evidence=(payload.get("event_id") or payload.get("reference") or payload.get("delivery_reference")
                      or payload.get("customer_approval_reference") or str(event.event_id)),
            quantity=payload.get("quantity") or payload.get("release_quantity") or payload.get("approved_quantity"),
            receipt_status=payload.get("status"),
        ))
    for receipt in await confirmed_legacy_receipts(db, inspection):
        payload = receipt.payload
        if payload["event_id"] in seen_refs:
            continue
        seen_refs.add(payload["event_id"])
        history.append(IqcHistoryEvent(
            type=LEGACY_INVENTORY_EVENTS[receipt.event_type], inspection_id=inspection.inspection_id,
            inspection_no=inspection.inspection_no, actor_id=_actor_id(payload.get("actor_id")),
            occurred_at=receipt.sent_at, evidence=payload["event_id"], quantity=payload["quantity"],
            receipt_status="succeeded",
        ))
    return history


async def inspection_history(db: AsyncSession, inspection: IqcInspection) -> IqcInspectionHistory:
    original = await _original_judgment(db, inspection)
    lot_events = await inventory_events(db, inspection)
    amendments = [event for event in lot_events if event.kind == "amendment"]
    events = await _inventory_history(db, inspection, lot_events)
    if original is not None:
        events.append(original)
    if inspection.lot_no and inspection.part_no and inspection.product_line_code:
        children = await db.scalars(select(IqcInspection).where(
            IqcInspection.parent_inspection_id == inspection.inspection_id, IqcInspection.re_inspection.is_(True),
            IqcInspection.factory_id == inspection.factory_id, IqcInspection.product_line_code == inspection.product_line_code,
            IqcInspection.supplier_id == inspection.supplier_id, IqcInspection.part_no == inspection.part_no,
            IqcInspection.lot_no == inspection.lot_no,
        ))
        for child in children:
            judgment = await _original_judgment(db, child)
            if judgment:
                events.append(judgment.model_copy(update={"type": "reinspection"}))
            else:
                events.append(IqcHistoryEvent(
                    type="reinspection", inspection_id=child.inspection_id, inspection_no=child.inspection_no,
                    actor_id=None, occurred_at=child.created_at, evidence=child.inspection_no,
                ))
            events.extend(await _inventory_history(db, child, await inventory_events(db, child)))
    actor_ids = {event.actor_id for event in events if event.actor_id is not None}
    if actor_ids:
        users = await db.scalars(select(User).where(User.user_id.in_(actor_ids)))
        display_names = {user.user_id: user.display_name or user.username for user in users}
        for event in events:
            event.actor_name = display_names.get(event.actor_id)
    events.sort(key=lambda event: (event.occurred_at or datetime.min.replace(tzinfo=UTC), event.type != "judgment"))
    return IqcInspectionHistory(
        original_decision=original, events=events, amendment_revision=len(amendments),
        sample_defect_qty=latest_defect_quantity(inspection, amendments), sample_qty=inspection.sample_qty,
        can_amend=is_amendable(inspection),
    )
