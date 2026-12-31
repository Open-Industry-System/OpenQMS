"""Inventory evidence for an IQC lot, independent of its quality decision."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.erp import ERPConnection, ERPInventoryBalance, ERPPurchaseOrder, ERPPushOutbox, ERPShipment
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.mes import MESProductionOrder
from app.models.supplier import Supplier
from app.schemas.iqc import (
    IqcConcessionState,
    IqcContainmentState,
    IqcCustomerNotice,
    IqcDispositionCreate,
    IqcDispositionReceipt,
    IqcDispositionState,
    IqcInspectionConcession,
    IqcInventoryHold,
    IqcInventoryRelease,
    IqcReleaseReceipt,
    IqcReleaseState,
)


HOLD_STATUSES = {"quarantine", "held", "hold", "blocked"}
REMOVAL_TYPES = {"return", "scrap"}
LEGACY_INVENTORY_EVENTS = {
    "iqc.hold.confirmed": "hold", "iqc.release.confirmed": "inventory_release",
    "iqc.concession_release.confirmed": "inventory_release",
}


async def inventory_events(db: AsyncSession, inspection: IqcInspection, *, budget=None) -> list[IqcInventoryEvent]:
    query = select(IqcInventoryEvent).where(
        IqcInventoryEvent.inspection_id == inspection.inspection_id,
    ).order_by(IqcInventoryEvent.sequence)
    if budget:
        return sorted((row[0] for row in await budget.fetch(db, query)), key=lambda event: event.sequence)
    return list(await db.scalars(query))


async def confirmed_legacy_receipts(db: AsyncSession, inspection: IqcInspection, *, budget=None) -> list[ERPPushOutbox]:
    if not inspection.lot_no or not inspection.product_line_code:
        return []
    query = select(ERPPushOutbox).join(ERPConnection).where(
        ERPPushOutbox.factory_id == inspection.factory_id, ERPConnection.factory_id == inspection.factory_id,
        or_(ERPConnection.product_line_code.is_(None), ERPConnection.product_line_code == inspection.product_line_code),
        ERPPushOutbox.event_type.in_(LEGACY_INVENTORY_EVENTS), ERPPushOutbox.status == "sent",
        ERPPushOutbox.sent_at.is_not(None), ERPPushOutbox.payload["status"].astext == "succeeded",
        ERPPushOutbox.payload["inspection_id"].astext == str(inspection.inspection_id),
        ERPPushOutbox.payload["lot_no"].astext == inspection.lot_no,
        ERPPushOutbox.payload["product_line_code"].astext == inspection.product_line_code,
    ).order_by(ERPPushOutbox.sent_at, ERPPushOutbox.outbox_id)
    if budget:
        receipts = sorted((row[0] for row in await budget.fetch(db, query)), key=lambda r: (r.sent_at, r.outbox_id))
    else:
        receipts = await db.scalars(query)
    return [receipt for receipt in receipts if (
        isinstance(receipt.payload.get("event_id"), str) and receipt.payload["event_id"].strip()
        and type(receipt.payload.get("quantity")) is int and receipt.payload["quantity"] >= 0
    )]


async def has_inventory_history(db: AsyncSession, inspection_id: UUID) -> bool:
    event_id = await db.scalar(select(IqcInventoryEvent.event_id).where(
        IqcInventoryEvent.inspection_id == inspection_id,
    ).limit(1))
    return event_id is not None


async def has_amended_inspection(db: AsyncSession, inspection_ids: list[UUID] | set[UUID]) -> bool:
    amendment = await db.scalar(select(IqcInventoryEvent.event_id).where(
        IqcInventoryEvent.inspection_id.in_(inspection_ids), IqcInventoryEvent.kind == "amendment",
    ).limit(1))
    return amendment is not None


class LotLedger:
    def __init__(self, inspection: IqcInspection, events: list[IqcInventoryEvent]):
        self.inspection = inspection
        self.events = events
        self.successes = {event.related_event_id: event for event in events if event.kind == "receipt"
                          and event.payload["status"] == "succeeded"}
        self.hold = next((event for event in reversed(events) if event.kind == "hold"), None)
        self.releases = [event for event in events if event.kind == "release"]
        self.dispositions = [event for event in events if event.kind == "disposition"]
        self.concession = next((event for event in events if event.kind == "concession"), None)
        self.amendments = [event for event in events if event.kind == "amendment"]

    @property
    def disposed(self) -> int:
        removals = sum(event.payload["quantity"] for event in self.dispositions
                       if event.payload["type"] in REMOVAL_TYPES and event.event_id in self.successes)
        transfers = sum(event.payload["quantity"] for event in self.events if event.kind == "reinspection_transfer")
        return removals + transfers

    @property
    def available(self) -> int:
        return sum(event.payload["release_quantity"] for event in self.releases if (
            (self.hold is None or event.sequence > self.hold.sequence) and self.release_execution(event) is not None
        ))

    @property
    def held(self) -> int | None:
        if self.inspection.lot_qty is None:
            return None
        return max(0, self.inspection.lot_qty - self.disposed - self.available)

    def replay(self, key: str, payload: dict) -> IqcInventoryEvent | None:
        for event in self.events:
            if event.event_key == key:
                if payload != event.payload:
                    raise ValueError("重复请求编号对应的内容不一致")
                return event
        return None

    def release_execution(self, event: IqcInventoryEvent) -> IqcInventoryEvent | None:
        return event if event.payload["execution_mode"] == "local" else self.successes.get(event.event_id)

    @property
    def reserved_dispositions(self) -> int:
        return sum(event.payload["quantity"] for event in self.dispositions if event.event_id not in self.successes)

    @property
    def pending_releases(self) -> int:
        return sum(event.payload["release_quantity"] for event in self.releases if (
            (self.hold is None or event.sequence > self.hold.sequence) and self.release_execution(event) is None
        ))

    def concession_state(self) -> IqcConcessionState | None:
        if self.concession is None:
            return None
        releases = [event for event in self.releases if event.payload.get("authorization_id") == str(self.concession.event_id)]
        reserved = sum(event.payload["release_quantity"] for event in releases)
        released = sum(event.payload["release_quantity"] for event in releases if self.release_execution(event) is not None)
        return IqcConcessionState(
            **self.concession.payload, authorization_id=self.concession.event_id,
            approved_by=self.concession.operated_by, approved_at=self.concession.created_at,
            released_quantity=released, remaining_quantity=self.concession.payload["approved_quantity"] - reserved,
        )

    def release_state(self, event: IqcInventoryEvent) -> IqcReleaseState:
        execution = self.release_execution(event)
        superseded = self.hold is not None and self.hold.sequence > event.sequence
        return IqcReleaseState(
            release_id=event.event_id, state="superseded" if superseded else "released" if execution else "pending_confirmation",
            lot_no=event.payload["lot_no"], execution_mode=event.payload["execution_mode"],
            connection_id=event.payload.get("connection_id"), requested_quantity=event.payload["release_quantity"],
            released_quantity=event.payload["release_quantity"] if execution else 0, available_quantity=self.available,
            requested_by=event.operated_by, requested_at=event.created_at,
            executed_by=execution.operated_by if execution else None,
            executed_at=execution.created_at if execution else None,
            receipt_reference=execution.payload.get("event_id") if execution else None,
        )

    def disposition_state(self, event: IqcInventoryEvent) -> IqcDispositionState:
        execution = self.successes.get(event.event_id)
        return IqcDispositionState(
            disposition_id=event.event_id, state="executed" if execution else "pending_confirmation",
            type=event.payload["type"], lot_no=event.payload["lot_no"], reference=event.payload["reference"],
            quantity=event.payload["quantity"], executed_quantity=event.payload["quantity"] if execution else 0,
            held_quantity=self.held or 0, available_quantity=self.available,
            executed_by=execution.operated_by if execution else None,
            executed_at=execution.created_at if execution else None,
        )


def stage_lot_event(db, inspection, sequence, kind, key, payload, user_id, related_id=None) -> IqcInventoryEvent:
    event = IqcInventoryEvent(
        event_id=uuid4(), inspection_id=inspection.inspection_id, sequence=sequence,
        kind=kind, event_key=key, payload=payload, operated_by=user_id,
        related_event_id=related_id, created_at=datetime.now(UTC),
    )
    db.add(event)
    db.add(AuditLog(
        table_name="iqc_inspections", record_id=inspection.inspection_id,
        action=f"IQC_{kind.upper()}" if kind in {"amendment", "impact_review"} else f"INVENTORY_{kind.upper()}",
        operated_by=user_id, factory_id=inspection.factory_id,
        changed_fields={"inventory_event_id": str(event.event_id), **payload},
    ))
    return event


async def _record(db, ledger, kind, key, payload, user_id, related_id=None) -> IqcInventoryEvent:
    event = stage_lot_event(db, ledger.inspection, len(ledger.events) + 1, kind, key, payload, user_id, related_id)
    await db.commit()
    return event


def _check_lot(inspection: IqcInspection, lot_no: str) -> None:
    if not inspection.lot_no or inspection.lot_no != lot_no or not inspection.part_no or not inspection.product_line_code:
        raise ValueError("库存操作必须对应本检验单的物料、厂线和批次")


async def _confirm_reinspection_transfer(db, inspection: IqcInspection, user_id: UUID) -> None:
    reinspection = (inspection.workflow_data or {}).get("reinspection", {}).get("request")
    original = await db.get(IqcInspection, inspection.parent_inspection_id, with_for_update=True)
    if (
        not reinspection or not original or original.inspection_result != "rejected"
        or (original.factory_id, original.product_line_code, original.supplier_id, original.material_id)
        != (inspection.factory_id, inspection.product_line_code, inspection.supplier_id, inspection.material_id)
        or original.lot_no != reinspection["source_lot_no"]
        or inspection.lot_no != reinspection["lot_no"] or inspection.lot_qty != reinspection["quantity"]
    ):
        raise ValueError("复检批次缺少同厂线和物料的原批处置依据")
    ledger = LotLedger(original, await inventory_events(db, original))
    transfer_key = f"reinspection-transfer:{inspection.inspection_id}"
    if ledger.amendments:
        raise ValueError("原拒收检验记录已更正，须先复核复检物料")
    if any(event.event_key == transfer_key for event in ledger.events):
        return
    sorting = next((event for event in ledger.dispositions if (
        event.payload["type"] in {"sort", "rework"}
        and event.payload["quantity"] == inspection.lot_qty
        and event.payload["reference"] == reinspection["evidence_reference"]
        and event.event_id in ledger.successes
    )), None)
    scrap = sum(event.payload["quantity"] for event in ledger.dispositions if (
        event.payload["type"] == "scrap" and event.event_id in ledger.successes
    ))
    if not sorting or scrap < reinspection["scrapped_quantity"]:
        raise ValueError("须确认原批分选或返工处置以及适用的报废回执")
    if ledger.hold is not None and ledger.hold.sequence > ledger.successes[sorting.event_id].sequence:
        raise ValueError("原批在分选或返工之后已重新隔离")
    if inspection.lot_qty > (ledger.held or 0) - ledger.pending_releases - ledger.reserved_dispositions:
        raise ValueError("复检批次超过原拒收批次的剩余库存")
    if any(event.kind == "reinspection_transfer" and event.related_event_id == sorting.event_id for event in ledger.events):
        raise ValueError("此分选凭证已经用于其他复检批次")
    stage_lot_event(db, original, len(ledger.events) + 1, "reinspection_transfer", transfer_key, {
        "lot_no": original.lot_no, "quantity": inspection.lot_qty,
        "child_inspection_id": str(inspection.inspection_id), "child_lot_no": inspection.lot_no,
        "reference": reinspection["evidence_reference"],
    }, user_id, sorting.event_id)


async def _balances(db: AsyncSession, inspection: IqcInspection) -> list[ERPInventoryBalance]:
    if not inspection.part_no or not inspection.product_line_code:
        return []
    lot_match = (ERPInventoryBalance.lot_no == inspection.lot_no if inspection.lot_no else
                 ERPInventoryBalance.erp_raw_data["inspection_id"].astext == str(inspection.inspection_id))
    rows = list(await db.scalars(select(ERPInventoryBalance).join(ERPConnection).where(
        ERPConnection.factory_id == inspection.factory_id,
        or_(ERPConnection.product_line_code.is_(None), ERPConnection.product_line_code == inspection.product_line_code),
        ERPInventoryBalance.factory_id == inspection.factory_id,
        ERPInventoryBalance.product_line_code == inspection.product_line_code,
        ERPInventoryBalance.material_code == inspection.part_no, lot_match,
    )))
    if len({row.connection_id for row in rows}) != 1:
        return []
    return rows


async def _release_connection(db: AsyncSession, balances: list[ERPInventoryBalance]) -> UUID | None:
    if not balances:
        return None
    return await db.scalar(select(ERPConnection.connection_id).where(
        ERPConnection.connection_id == balances[0].connection_id, ERPConnection.is_active.is_(True),
    ))


async def _has_warehouse_integration(db, inspection):
    return await db.scalar(select(ERPConnection.connection_id).where(
        ERPConnection.factory_id == inspection.factory_id, ERPConnection.is_active.is_(True),
        or_(ERPConnection.product_line_code.is_(None), ERPConnection.product_line_code == inspection.product_line_code),
    ).limit(1)) is not None


async def received_part_revision(db: AsyncSession, inspection: IqcInspection, *, budget=None) -> str | None:
    if not (inspection.lot_no and inspection.part_no and inspection.product_line_code):
        return None
    erp_revision = ERPPurchaseOrder.erp_raw_data["part_revision"].astext
    query = select(erp_revision.label("revision")).select_from(ERPPurchaseOrder).join(ERPConnection).join(
        Supplier, ERPPurchaseOrder.supplier_code == Supplier.supplier_no,
    ).where(
        Supplier.supplier_id == inspection.supplier_id, Supplier.factory_id == inspection.factory_id,
        ERPConnection.factory_id == inspection.factory_id,
        or_(ERPConnection.product_line_code.is_(None), ERPConnection.product_line_code == inspection.product_line_code),
        ERPPurchaseOrder.factory_id == inspection.factory_id,
        ERPPurchaseOrder.product_line_code == inspection.product_line_code,
        ERPPurchaseOrder.material_code == inspection.part_no, ERPPurchaseOrder.lot_no == inspection.lot_no,
        ERPPurchaseOrder.received_quantity > 0, func.jsonb_typeof(ERPPurchaseOrder.erp_raw_data["part_revision"]) == "string",
    ).distinct()
    recorded = [row[0] for row in await budget.fetch(db, query)] if budget else await db.scalars(query)
    revisions = {value.strip() for value in recorded if value.strip()}
    if inspection.part_revision:
        revisions.add(inspection.part_revision)
    return next(iter(revisions)) if len(revisions) == 1 else None


async def approve_concession(db, inspection, request: IqcInspectionConcession, user_id) -> IqcConcessionState:
    _check_lot(inspection, request.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    payload = request.model_dump(mode="json")
    if ledger.replay("concession", payload) is not None:
        return ledger.concession_state()
    if ledger.amendments:
        raise ValueError("检验记录已更正，须先复核其对让步授权的影响")
    if (inspection.status != "judged" or inspection.inspection_result != "rejected"
            or inspection.judged_by is None or inspection.judged_at is None):
        raise ValueError("仅已签核的拒收批次可批准让步")
    if request.part_revision != await received_part_revision(db, inspection):
        raise ValueError("让步物料版本须与已核实的来料版本一致")
    if request.approved_quantity > (ledger.held or 0) - ledger.reserved_dispositions - ledger.pending_releases:
        raise ValueError("批准数量超过本批尚未处置的隔离数量")
    if request.valid_until < datetime.now(UTC).date():
        raise ValueError("让步授权已过有效期")
    if request.customer_approval_required:
        if (request.customer_approval_status != "approved" or not request.customer_approval_reference
                or not request.customer_reference):
            raise ValueError("让步授权需要适用客户及其已批准的凭证")
    elif request.customer_approval_status != "not_required" or request.customer_approval_reference:
        raise ValueError("请核对客户授权适用性和批准凭证")
    event = await _record(db, ledger, "concession", "concession", payload, user_id)
    return LotLedger(inspection, [*ledger.events, event]).concession_state()


def _check_concession_release(ledger: LotLedger, authorization_id: UUID) -> IqcConcessionState:
    concession = ledger.concession_state()
    if concession is None or concession.authorization_id != authorization_id or concession.valid_until < datetime.now(UTC).date():
        raise ValueError("库存放行须引用本批仍在有效期内的让步授权")
    return concession


async def release_inventory(db, inspection, request: IqcInventoryRelease, user_id, key):
    _check_lot(inspection, request.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    payload = request.model_dump(mode="json")
    event_key = f"release:{key}"
    previous = next((event for event in ledger.releases if event.event_key == event_key), None)
    if previous is not None:
        ledger.replay(event_key, payload | {"connection_id": previous.payload.get("connection_id")})
        return ledger.release_state(previous)
    if ledger.amendments:
        raise ValueError("检验记录已更正，须复核影响后再放行")
    receipt = (inspection.workflow_data or {}).get("receipt_source")
    if receipt and receipt["verification_status"] != "verified":
        raise ValueError("须先核实收货身份及供货范围")
    if (inspection.status not in {"judged", "closed", "completed"}
            or inspection.judged_at is None or inspection.judged_by is None):
        raise ValueError("库存放行需要已签核的接收判定")
    if inspection.inspection_result == "rejected" and request.authorization_id is not None:
        concession = _check_concession_release(ledger, request.authorization_id)
        if request.release_quantity > concession.remaining_quantity:
            raise ValueError("放行数量超过让步授权剩余额度")
    elif inspection.inspection_result != "accepted" or request.authorization_id is not None:
        raise ValueError("库存放行需要已签核的接收判定或有效让步授权")
    if ledger.hold is not None:
        raise ValueError("本批已重新隔离，须先处理隔离原因")
    # Legacy inspections lack a receipt-line ID. Refuse to allocate the same
    # physical stock through multiple inspections whose receipts are ambiguous.
    same_lot = select(IqcInspection.inspection_id).where(
        IqcInspection.inspection_id != inspection.inspection_id,
        IqcInspection.factory_id == inspection.factory_id,
        IqcInspection.product_line_code == inspection.product_line_code,
        IqcInspection.part_no == inspection.part_no, IqcInspection.lot_no == inspection.lot_no,
    )
    if receipt:
        other_source = IqcInspection.workflow_data["receipt_source"]
        distinct_receipt = and_(
            other_source["erp_purchase_order_id"].astext == receipt["erp_purchase_order_id"],
            other_source["verification_status"].astext == "verified",
            or_(other_source["receipt_no"].astext != receipt["receipt_no"],
                other_source["receipt_line"].astext != receipt["receipt_line"]),
        )
        same_lot = same_lot.where(~func.coalesce(distinct_receipt, False))
    duplicate_lot = await db.scalar(same_lot.limit(1))
    if duplicate_lot is not None:
        raise ValueError("同批存在其他检验单，须先核对收货来源")
    if ledger.pending_releases:
        raise ValueError("请先核对当前批次尚未确认的放行请求")
    if request.release_quantity > (ledger.held or 0) - ledger.reserved_dispositions:
        raise ValueError("放行数量超过本批剩余的可授权数量")
    balances = await _balances(db, inspection) if request.execution_mode == "erp" else []
    connection_id = await _release_connection(db, balances)
    if request.execution_mode == "erp" and connection_id is None:
        raise ValueError("未找到与当前厂线和批次匹配的 ERP 库存")
    if request.execution_mode == "erp" and request.release_quantity > sum(
        row.quantity or 0 for row in balances if row.inventory_status in HOLD_STATUSES
    ):
        raise ValueError("放行数量超过 ERP 已记录的本批隔离库存")
    if request.execution_mode == "local" and await _has_warehouse_integration(db, inspection):
        raise ValueError("当前厂线启用了 ERP，须按 ERP 回执确认")
    if inspection.parent_inspection_id:
        await _confirm_reinspection_transfer(db, inspection, user_id)
    payload["connection_id"] = str(connection_id) if connection_id else None
    event = await _record(db, ledger, "release", event_key, payload, user_id)
    return LotLedger(inspection, [*ledger.events, event]).release_state(event)


async def receive_release(db, inspection, release_id, receipt: IqcReleaseReceipt, user_id):
    _check_lot(inspection, receipt.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    release = next((event for event in ledger.releases if event.event_id == release_id), None)
    if (release is None or release.payload["execution_mode"] != "erp"
            or release.payload["connection_id"] != str(receipt.connection_id)
            or release.payload["release_quantity"] != receipt.release_quantity):
        raise ValueError("ERP 回执与原放行请求不一致")
    payload = receipt.model_dump(mode="json")
    key = f"erp-receipt:{receipt.connection_id}:{receipt.event_id}"
    existing = ledger.replay(key, payload)
    if existing is not None:
        if existing.related_event_id != release_id:
            raise ValueError("ERP 回执已用于其他放行请求")
        return ledger.release_state(release)
    if ledger.hold is not None and ledger.hold.sequence > release.sequence:
        raise ValueError("原放行请求已被新的隔离决定暂停")
    if release_id in ledger.successes:
        raise ValueError("该放行请求已确认")
    if ledger.amendments and receipt.status == "succeeded":
        raise ValueError("原放行请求依据的检验记录已更正，须复核该放行回执")
    if receipt.status == "succeeded" and release.payload.get("authorization_id"):
        _check_concession_release(ledger, UUID(release.payload["authorization_id"]))
    if await _release_connection(db, await _balances(db, inspection)) != receipt.connection_id:
        raise ValueError("当前批次的 ERP 连接已变更")
    event = await _record(db, ledger, "receipt", key, payload, user_id, release_id)
    return LotLedger(inspection, [*ledger.events, event]).release_state(release)


async def hold_inventory(db, inspection, request: IqcInventoryHold, user_id, key):
    _check_lot(inspection, request.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    payload = request.model_dump(mode="json")
    event_key = f"hold:{key}"
    if ledger.replay(event_key, payload) is None:
        if request.quantity != (inspection.lot_qty or 0) - ledger.disposed:
            raise ValueError("重新隔离须覆盖该收货批尚未退货或报废的全部数量")
        await _record(db, ledger, "hold", event_key, payload, user_id)
    return await containment_state(db, inspection, include_erp=True, include_mes=False)


async def request_disposition(db, inspection, request: IqcDispositionCreate, user_id, key):
    _check_lot(inspection, request.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    payload = request.model_dump(mode="json")
    event_key = f"disposition:{key}"
    previous = ledger.replay(event_key, payload)
    if previous is not None:
        return ledger.disposition_state(previous)
    if ledger.amendments:
        raise ValueError("检验记录已更正，须复核影响后再安排处置")
    if inspection.status != "judged" or inspection.inspection_result != "rejected" or not inspection.judged_at:
        raise ValueError("只有已签核的拒收批次可以申请处置")
    if any(event.payload["reference"] == request.reference for event in ledger.dispositions):
        raise ValueError("该凭证编号已用于本批其他处置申请")
    if request.quantity > (ledger.held or 0) - ledger.reserved_dispositions - ledger.pending_releases:
        raise ValueError("处置数量超过本批尚未申请处置的数量")
    event = await _record(db, ledger, "disposition", event_key, payload, user_id)
    return LotLedger(inspection, [*ledger.events, event]).disposition_state(event)


async def receive_disposition(db, inspection, disposition_id, receipt: IqcDispositionReceipt, user_id):
    _check_lot(inspection, receipt.lot_no)
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    disposition = next((event for event in ledger.dispositions if event.event_id == disposition_id), None)
    if (disposition is None or disposition.payload["quantity"] != receipt.quantity
            or (receipt.status == "succeeded" and receipt.reference != disposition.payload["reference"])):
        raise ValueError("执行回执的数量或凭证与原处置申请不一致")
    payload = receipt.model_dump(mode="json")
    key = f"disposition-receipt:{receipt.event_id}"
    existing = ledger.replay(key, payload)
    if existing is not None:
        if existing.related_event_id != disposition_id:
            raise ValueError("该回执已用于其他处置申请")
        return ledger.disposition_state(disposition)
    if disposition_id in ledger.successes or inspection.status != "judged":
        raise ValueError("当前处置申请已确认或检验单已关闭")
    if ledger.amendments and receipt.status == "succeeded":
        raise ValueError("原处置申请依据的检验记录已更正，须复核该执行回执")
    event = await _record(db, ledger, "receipt", key, payload, user_id, disposition_id)
    return LotLedger(inspection, [*ledger.events, event]).disposition_state(disposition)


async def affected_shipments(db, inspection) -> list[ERPShipment]:
    if not (inspection.lot_no and inspection.part_no and inspection.product_line_code):
        return []
    return list(await db.scalars(select(ERPShipment).where(
        ERPShipment.factory_id == inspection.factory_id, ERPShipment.product_line_code == inspection.product_line_code,
        ERPShipment.material_code == inspection.part_no, ERPShipment.lot_no == inspection.lot_no,
    )))


async def affected_work_orders(db, inspection) -> list[str]:
    if not (inspection.lot_no and inspection.part_no and inspection.product_line_code):
        return []
    return sorted(set(await db.scalars(select(MESProductionOrder.order_no).where(
        MESProductionOrder.factory_id == inspection.factory_id,
        MESProductionOrder.product_line_code == inspection.product_line_code,
        MESProductionOrder.mes_raw_data.contains({"input_lots": [{"lot_no": inspection.lot_no, "material_code": inspection.part_no}]}),
    ))))


async def record_customer_notice(db, inspection, request: IqcCustomerNotice, user_id):
    if request.sent_at > datetime.now(UTC):
        raise ValueError("实际客户通知时间不能晚于当前时间")
    if inspection.inspection_result != "rejected":
        raise ValueError("客户通知须对应来料拒收批次")
    if not any(ship.shipment_number == request.shipment_number
               and (ship.customer_code is None or ship.customer_code == request.customer_reference)
               for ship in await affected_shipments(db, inspection)):
        raise ValueError("客户通知所引用的出货单与本批或客户不一致")
    ledger = LotLedger(inspection, await inventory_events(db, inspection))
    payload = request.model_dump(mode="json")
    key = f"notice:{request.delivery_reference}"
    if ledger.replay(key, payload) is None:
        await _record(db, ledger, "notice", key, payload, user_id)
    return request


async def containment_state(db, inspection, *, include_erp: bool, include_mes: bool, ledger=None):
    ledger = ledger or LotLedger(inspection, await inventory_events(db, inspection))
    balances = await _balances(db, inspection) if include_erp else []
    held = [row for row in balances if row.inventory_status in HOLD_STATUSES and row.quantity is not None]
    locations = {row.location_code for row in held}
    container_ids = set()
    for row in held:
        raw = row.erp_raw_data
        containers = raw.get("container_ids") if isinstance(raw, dict) else None
        if isinstance(containers, list):
            container_ids.update(item for item in containers if isinstance(item, str))
    if ledger.held == 0 and ledger.available:
        state = "released"
    elif ledger.held == 0 and ledger.disposed:
        state = "disposed"
    elif any(ledger.release_state(event).state == "pending_confirmation" for event in ledger.releases):
        state = "pending_confirmation"
    elif held:
        state = "held"
    elif ledger.hold is not None:
        state = "pending_confirmation"
    else:
        state = "unverified"
    notice = next((event.payload for event in reversed(ledger.events) if event.kind == "notice"), None)
    return IqcContainmentState(
        state=state, quantity=ledger.held if ledger.events or not held else sum(float(row.quantity) for row in held),
        available_quantity=ledger.available, location_code=next(iter(locations)) if len(locations) == 1 else None,
        container_ids=sorted(container_ids), work_order_numbers=await affected_work_orders(db, inspection) if include_mes else [],
        shipment_numbers=sorted({item.shipment_number for item in await affected_shipments(db, inspection)}) if include_erp else [],
        **({"customer_notice": notice} if notice is not None else {}),
    )
