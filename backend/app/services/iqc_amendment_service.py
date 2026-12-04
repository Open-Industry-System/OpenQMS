from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.supplier import SupplierSCAR
from app.schemas.iqc import IqcAmendmentRequest, IqcAmendmentResponse, IqcImpactReview
from app.services.iqc_inventory_service import (
    LEGACY_INVENTORY_EVENTS,
    LotLedger,
    affected_shipments,
    affected_work_orders,
    confirmed_legacy_receipts,
    inventory_events,
    stage_lot_event,
)


def is_amendable(inspection: IqcInspection) -> bool:
    return bool(
        inspection.status in {"judged", "closed", "completed"}
        and inspection.inspection_result in {"accepted", "rejected", "concession"}
        and inspection.judged_at and inspection.judged_by and inspection.lot_no
        and inspection.part_no and inspection.product_line_code
        and inspection.sample_qty is not None and inspection.sample_qty > 0
    )


def latest_defect_quantity(inspection: IqcInspection, amendments: list[IqcInventoryEvent]) -> int:
    if not amendments:
        return inspection.defect_qty
    return amendments[-1].payload["request"]["change"]["sample_defect_qty"]["after"]


def impact_review(event: IqcInventoryEvent | None) -> IqcImpactReview | None:
    if event is None:
        return None
    return IqcImpactReview(task_id=event.event_id, owner_id=event.operated_by, **event.payload)


async def _affected_sources(db: AsyncSession, inspection: IqcInspection, ledger: LotLedger) -> dict:
    release_references = {
        execution.payload.get("event_id") or str(execution.event_id)
        for release in ledger.releases if (execution := ledger.release_execution(release)) is not None
    }
    release_references.update(
        receipt.payload["event_id"] for receipt in await confirmed_legacy_receipts(db, inspection)
        if LEGACY_INVENTORY_EVENTS[receipt.event_type] == "inventory_release"
    )
    disposition_references = {event.payload["reference"] for event in ledger.dispositions if event.event_id in ledger.successes}
    scar_ids = await db.scalars(select(SupplierSCAR.scar_id).where(
        SupplierSCAR.factory_id == inspection.factory_id, SupplierSCAR.product_line_code == inspection.product_line_code,
        SupplierSCAR.supplier_id == inspection.supplier_id,
        or_(
            (SupplierSCAR.source_type == "iqc") & (SupplierSCAR.source_id == inspection.inspection_id),
            SupplierSCAR.verification_history.contains({"runs": [{"batches": [{"inspection_id": str(inspection.inspection_id)}]}]}),
        ),
    ))
    return {
        "release_references": sorted(release_references),
        "pending_release_ids": sorted(str(release.event_id) for release in ledger.releases
                                      if ledger.release_state(release).state == "pending_confirmation"),
        "disposition_references": sorted(disposition_references),
        "shipment_numbers": sorted({shipment.shipment_number for shipment in await affected_shipments(db, inspection)}),
        "work_order_numbers": await affected_work_orders(db, inspection),
        "scar_ids": sorted(str(scar_id) for scar_id in scar_ids),
    }


async def amend_inspection(
    db: AsyncSession, inspection: IqcInspection, request: IqcAmendmentRequest, actor_id: UUID, idempotency_key: str | None,
) -> IqcAmendmentResponse:
    if not is_amendable(inspection) or request.affected_lot != inspection.lot_no:
        raise ValueError("更正须对应本厂线已签核且样本数量明确的同一批次")
    events = await inventory_events(db, inspection)
    ledger = LotLedger(inspection, events)
    key = f"amendment:{idempotency_key or request.evidence_ref}"
    values = request.model_dump(mode="json")
    previous = next((event for event in ledger.amendments if event.event_key == key), None)
    if previous is not None:
        if previous.payload["request"] != values or previous.operated_by != actor_id:
            raise ValueError("更正请求编号已用于其他内容或操作者")
        task = next((event for event in events if event.kind == "impact_review" and event.related_event_id == previous.event_id), None)
        return IqcAmendmentResponse(amendment_id=previous.event_id, revision=previous.payload["revision"], impact_review=impact_review(task))
    if request.expected_revision != len(ledger.amendments):
        raise ValueError("检验更正版本已变化，请重新查看历史")
    if any(event.payload["request"]["evidence_ref"] == request.evidence_ref for event in ledger.amendments):
        raise ValueError("该凭证已用于本批检验更正")
    quantity = request.change.sample_defect_qty
    if quantity.before != latest_defect_quantity(inspection, ledger.amendments):
        raise ValueError("原样本不合格件数与当前更正版本不一致")
    if quantity.after == quantity.before or quantity.after > inspection.sample_qty:
        raise ValueError("更正后的样本不合格件数需发生变化且不能超过实检样本数")

    sources = await _affected_sources(db, inspection, ledger)
    revision = len(ledger.amendments) + 1
    sequence = len(events) + 1
    amendment = stage_lot_event(db, inspection, sequence, "amendment", key, {"request": values, "revision": revision}, actor_id)
    await db.flush()
    task = stage_lot_event(
        db, inspection, sequence + 1, "impact_review", f"impact-review:{amendment.event_id}",
        {"status": "open", **sources}, actor_id, related_id=amendment.event_id,
    )
    await db.commit()
    return IqcAmendmentResponse(amendment_id=amendment.event_id, revision=revision, impact_review=impact_review(task))


async def current_impact_reviews(
    db: AsyncSession, actor_id: UUID, as_of: datetime | None, factory_ids: list[UUID] | None, line_codes: list[str] | None,
) -> list[dict]:
    query = select(IqcInventoryEvent, IqcInspection.inspection_no).join(IqcInspection).where(
        IqcInventoryEvent.kind == "impact_review", IqcInventoryEvent.operated_by == actor_id,
        IqcInventoryEvent.payload["status"].astext == "open",
    ).order_by(IqcInventoryEvent.created_at, IqcInventoryEvent.event_id)
    if factory_ids is not None:
        query = query.where(IqcInspection.factory_id.in_(factory_ids))
    if line_codes is not None:
        query = query.where(IqcInspection.product_line_code.in_(line_codes))
    if as_of is not None:
        query = query.where(IqcInventoryEvent.created_at <= as_of)
    return [{
        "task_id": str(task.event_id), "task_kind": "iqc_impact_review", "inspection_no": inspection_no,
        "owner_id": str(actor_id), "stage": "impact_review", "record_url": f"/iqc/inspections/{task.inspection_id}?history=1",
    } for task, inspection_no in await db.execute(query)]
