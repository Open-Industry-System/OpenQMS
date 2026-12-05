import uuid
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.schemas.scar import SCARContainmentRecord, SCARContainmentSubmission, SCARIqcDispositionProof, SCARStockPosition
from app.services import iqc_inventory_service, scar_issuance_service


IQC_DISPOSITIONS = {
    "conforming": "sort", "sorted": "sort", "returned": "return", "scrapped": "scrap", "reworked": "rework",
}


def _quantity_gaps(submission: SCARContainmentSubmission, lot_quantity: int | None) -> list[str]:
    positions = submission.affected_positions.model_dump()
    checks = []
    if positions["in_transit"] is None:
        checks.append("unknown_transit")
    if any(value is None for position, value in positions.items() if position != "in_transit"):
        checks.append("unknown_positions")
    accounted: Counter[SCARStockPosition] = Counter()
    for item in submission.dispositions:
        accounted[item.position] += item.quantity
    receiving = positions["receiving_stock"]
    used = positions["already_used"]
    if lot_quantity is None:
        checks.append("missing_receiving_quantity")
    elif receiving is not None and used is not None and receiving + used != lot_quantity:
        checks.append("source_quantity_mismatch")
    if submission.dispositions and any(
        quantity is not None and accounted[position] != quantity for position, quantity in positions.items()
    ):
        checks.append("quantity_does_not_balance")
    return checks


async def _original_inspection(
    db: AsyncSession, scar: SupplierSCAR, submission: SCARContainmentSubmission,
) -> IqcInspection:
    history = scar_issuance_service.history_for(scar)
    issued = history.versions[-1] if history.versions else None
    allowed = {scar.source_id} if scar.source_type == "iqc" else set()
    if issued:
        allowed = scar_issuance_service.draft_source_ids(scar, issued.scope)
    if submission.source_inspection_id not in allowed:
        raise ValueError("遏制记录须引用本单原始来料拒收单")
    source = await db.get(IqcInspection, submission.source_inspection_id)
    if source is None or not source.part_no or not scar.product_line_code or (
        source.supplier_id, source.factory_id, source.product_line_code, source.lot_no,
    ) != (
        scar.supplier_id, scar.factory_id, scar.product_line_code, submission.lot_no,
    ) or source.inspection_result != "rejected" or source.status not in {"judged", "closed"} or (
        issued and (issued.scope.part_no != source.part_no or submission.lot_no not in issued.scope.lot_numbers)
    ):
        raise ValueError("遏制记录须对应本单原来料拒收批次及相同供应商、工厂、产品线和料号")
    return source


async def _confirmed_dispositions(
    db: AsyncSession, source: IqcInspection, submission: SCARContainmentSubmission,
) -> tuple[list[SCARIqcDispositionProof], list[str]]:
    ledger = iqc_inventory_service.LotLedger(source, await iqc_inventory_service.inventory_events(db, source))
    by_reference = {
        event.payload["reference"]: event for event in ledger.dispositions if event.event_id in ledger.successes
    }
    matches = []
    matched_ids = set()
    checks = []
    for item in submission.dispositions:
        kind = IQC_DISPOSITIONS.get(item.result)
        if item.position != "receiving_stock" or kind is None:
            if "external_execution_unverified" not in checks:
                checks.append("external_execution_unverified")
            continue
        event = by_reference.get(item.reference)
        if event is None or event.event_id in matched_ids or event.payload["type"] != kind or (
            event.payload["lot_no"], event.payload["quantity"],
        ) != (submission.lot_no, item.quantity):
            if "missing_iqc_confirmation" not in checks:
                checks.append("missing_iqc_confirmation")
            continue
        receipt = ledger.successes[event.event_id]
        matches.append(SCARIqcDispositionProof(
            disposition_id=event.event_id, receipt_id=receipt.event_id, receipt_reference=receipt.payload["event_id"],
            type=kind, reference=event.payload["reference"], quantity=event.payload["quantity"],
            confirmed_at=receipt.created_at, confirmed_by=receipt.operated_by,
        ))
        matched_ids.add(event.event_id)
    return matches, checks


async def record_containment(
    db: AsyncSession,
    scar: SupplierSCAR,
    submission: SCARContainmentSubmission,
    actor: uuid.UUID,
    *,
    expected_version: int | None = None,
) -> bool:
    history = scar_issuance_service.history_for(scar)
    receipt = next((row for row in history.stage_receipts if row.stage == "containment"), None)
    if receipt is None:
        raise ValueError("请先登记遏制阶段的原始回复")
    previous = history.containment_records[-1] if history.containment_records else None
    if expected_version != (previous.version if previous else None):
        if (
            previous and previous.version == (expected_version or 0) + 1 and previous.recorded_by == actor
            and previous.model_dump(include=set(SCARContainmentSubmission.model_fields)) == submission.model_dump()
        ):
            return False
        raise ValueError("遏制记录已更新，请刷新后补登")

    source = await _original_inspection(db, scar, submission)
    now = datetime.now(UTC)
    if submission.executed_at and submission.executed_at > now:
        raise ValueError("实际执行时间不能晚于当前时间")

    checks = _quantity_gaps(submission, source.lot_qty)
    if not submission.dispositions or not submission.executed_at or not submission.responsible_person:
        checks.append("promise")
    if not submission.evidence_refs or any(item.reference not in submission.evidence_refs for item in submission.dispositions):
        checks.append("missing_execution_reference")
    if not source.judged_at or not source.judged_by:
        checks.append("missing_iqc_decision")
    matches, execution_pending = await _confirmed_dispositions(db, source, submission)
    checks.extend(execution_pending)
    recorder = await db.get(User, actor)
    record = SCARContainmentRecord(
        **submission.model_dump(), version=len(history.containment_records) + 1, reply_version=receipt.reply_version,
        source_inspection_no=source.inspection_no, source_received_quantity=source.lot_qty,
        recorded_by=actor, recorded_by_name=(recorder.display_name or recorder.username) if recorder else None,
        recorded_at=now, confirmed_iqc_dispositions=matches, pending_checks=checks, complete=not checks,
    )
    history.containment_records.append(record)
    receipt.has_evidence = scar_issuance_service.containment_complete(history, now)
    scar.issuance_history = history.model_dump(mode="json")
    db.add(AuditLog(
        table_name=SupplierSCAR.__tablename__, record_id=scar.scar_id, factory_id=scar.factory_id,
        action="RECORD_CONTAINMENT", operated_by=actor, changed_fields=record.model_dump(mode="json"),
    ))
    return True
