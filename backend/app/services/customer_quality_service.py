import uuid
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from unicodedata import normalize

from fastapi import HTTPException
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.factory_scope import apply_scope_filter, check_product_line_access, is_factory_visible
from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord, ShipmentRecord, WarrantyRecord
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.schemas.complaint_evidence import (
    ApprovedFMEAReference, ComplaintCancellationRequest, ComplaintCloseRequest, ComplaintReopenRequest, ComplaintWorkflow,
)
from app.schemas.customer_quality import (
    ComplaintCreate, RMACancellationRequest, RMAClosureRequest, RMARecordCreate, ShipmentRecordCreate, ShipmentRecordUpdate,
)
from app.schemas.rma_evidence import RMAFormalClosureRequest, RMAWorkflow
from app.schemas.scar import SCARDraftFacts, SCARIssuanceHistory
from app.services import complaint_evidence_service, rma_evidence_service, scar_service
from app.services.embedding_outbox import enqueue_embedding
from app.services.product_line_service import validate_product_line


class ComplaintStatus(StrEnum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    RESPONDED = "responded"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class RMAStatus(StrEnum):
    OPEN = "open"
    ANALYSIS = "analysis"
    ACTION_PENDING = "action_pending"
    CLOSED = "closed"
    CANCELLED = "cancelled"


COMPLAINT_TRANSITIONS = {
    (ComplaintStatus.OPEN, "start_investigation"): ComplaintStatus.INVESTIGATING,
    (ComplaintStatus.INVESTIGATING, "mark_responded"): ComplaintStatus.RESPONDED,
    (ComplaintStatus.RESPONDED, "close"): ComplaintStatus.CLOSED,
    (ComplaintStatus.OPEN, "cancel"): ComplaintStatus.CANCELLED,
    (ComplaintStatus.INVESTIGATING, "cancel"): ComplaintStatus.CANCELLED,
    (ComplaintStatus.RESPONDED, "start_investigation"): ComplaintStatus.INVESTIGATING,
    (ComplaintStatus.CLOSED, "reopen"): ComplaintStatus.INVESTIGATING,
}

RMA_TRANSITIONS = {
    (RMAStatus.OPEN, "start_analysis"): RMAStatus.ANALYSIS,
    (RMAStatus.ANALYSIS, "mark_action_pending"): RMAStatus.ACTION_PENDING,
    (RMAStatus.ACTION_PENDING, "close"): RMAStatus.CLOSED,
    (RMAStatus.OPEN, "cancel"): RMAStatus.CANCELLED,
    (RMAStatus.ANALYSIS, "cancel"): RMAStatus.CANCELLED,
}

VALID_CATEGORIES = {"safety", "function", "appearance", "delivery"}
VALID_SEVERITIES = {"致命", "严重", "一般", "轻微"}
VALID_RESPONSIBILITIES = {"supplier", "internal", "transport", "customer_misuse", "unknown"}


def transition_complaint_status(status: str, action: str) -> str:
    try:
        next_status = COMPLAINT_TRANSITIONS[(ComplaintStatus(status), action)]
    except (KeyError, ValueError) as exc:
        raise ValueError(f"invalid complaint transition: {status} + {action}") from exc
    return next_status.value


def transition_rma_status(status: str, action: str) -> str:
    try:
        next_status = RMA_TRANSITIONS[(RMAStatus(status), action)]
    except (KeyError, ValueError) as exc:
        raise ValueError(f"invalid RMA transition: {status} + {action}") from exc
    return next_status.value


def complaint_is_overdue(status: str, due_date: date | None, today: date | None = None) -> bool:
    if due_date is None or status in {ComplaintStatus.CLOSED.value, ComplaintStatus.CANCELLED.value}:
        return False
    return due_date < (today or date.today())


def calculate_customer_ppm(
    *,
    impact_qty: int,
    independent_rma_qty: int,
    shipment_qty: int | None,
    annual_shipment_qty: int | None,
    date_from: date | None,
    date_to: date | None,
) -> float | None:
    if shipment_qty is not None:
        denominator = shipment_qty
    elif annual_shipment_qty is not None:
        window_end = date_to or date.today()
        window_start = date_from or (window_end - timedelta(days=89))
        window_days = (window_end - window_start).days + 1
        if window_days <= 0:
            return None
        denominator = annual_shipment_qty * window_days / 365
    else:
        return None

    if denominator <= 0:
        return None

    return round(((impact_qty + independent_rma_qty) / denominator) * 1_000_000, 2)


def _normalize_window(
    date_from: date | None,
    date_to: date | None,
    *,
    today: date | None = None,
) -> tuple[date, date]:
    window_end = date_to or today or date.today()
    window_start = date_from or (window_end - timedelta(days=89))
    if window_start > window_end:
        raise ValueError("date_from cannot be after date_to")
    return window_start, window_end


def calculate_risk_light(
    *,
    open_fatal_count: int,
    overdue_count: int,
    open_count: int,
    ppm: float | None,
    ppm_target: float | None,
) -> str:
    if open_fatal_count > 0 or overdue_count > 0:
        return "red"
    if ppm is not None and ppm_target is not None and ppm_target > 0:
        if ppm > ppm_target * 2:
            return "red"
        if ppm > ppm_target:
            return "yellow"
    if open_count > 0:
        return "yellow"
    return "green"


def _as_dict(data, *, exclude_unset: bool = False) -> dict:
    if isinstance(data, dict):
        return dict(data)
    if hasattr(data, "model_dump"):
        return data.model_dump(exclude_unset=exclude_unset)
    return dict(data)


def _jsonable(value):
    if isinstance(value, (uuid.UUID, date, datetime)):
        return str(value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return value


async def _audit(
    db: AsyncSession,
    table_name: str,
    record_id: uuid.UUID,
    action: str,
    user_id: uuid.UUID,
    changed_fields: dict,
) -> None:
    db.add(
        AuditLog(
            table_name=table_name,
            record_id=record_id,
            action=action,
            changed_fields=_jsonable(changed_fields),
            operated_by=user_id,
        )
    )


def _apply_updates(instance, update_data: dict, allowed_fields: set[str]) -> dict:
    changed_fields = {}
    for key, value in update_data.items():
        if key not in allowed_fields or not hasattr(instance, key):
            continue
        old_value = getattr(instance, key)
        if old_value != value:
            changed_fields[key] = {
                "before": _jsonable(old_value),
                "after": _jsonable(value),
            }
            setattr(instance, key, value)
    return changed_fields


async def _ensure_customer(db: AsyncSession, customer_id: uuid.UUID) -> Customer:
    customer = await db.get(Customer, customer_id)
    if customer is None:
        raise ValueError("customer not found")
    return customer


async def _ensure_complaint(db: AsyncSession, complaint_id: uuid.UUID) -> CustomerComplaint:
    complaint = await db.get(CustomerComplaint, complaint_id)
    if complaint is None:
        raise ValueError("complaint not found")
    return complaint


async def _ensure_capa(
    db: AsyncSession, capa_ref_id: uuid.UUID, factory_id: uuid.UUID | None = None, product_line_code: str | None = None,
) -> CAPAEightD:
    capa = await db.get(CAPAEightD, capa_ref_id)
    if capa is None or (factory_id, product_line_code) != (None, None) and (
        capa.factory_id, capa.product_line_code,
    ) != (factory_id, product_line_code):
        raise ValueError("CAPA not found")
    return capa


async def _ensure_fmea(
    db: AsyncSession, fmea_ref_id: uuid.UUID, factory_id: uuid.UUID | None = None, product_line_code: str | None = None,
) -> FMEADocument:
    fmea = await db.get(FMEADocument, fmea_ref_id)
    if fmea is None or (factory_id, product_line_code) != (None, None) and (
        fmea.factory_id, fmea.product_line_code,
    ) != (factory_id, product_line_code):
        raise ValueError("FMEA not found")
    return fmea


SOURCE_NOT_FOUND = "Corrective action source not found"


def _in_link_scope(scope, factories, lines, factory_id, line):
    return (
        is_factory_visible(factory_id, scope)
        and (factories.accessible_factory_ids is None or factory_id in factories.accessible_factory_ids)
        and all(grant.mode == "ALL" or grant.mode == "EXPLICIT" and line in (grant.codes or [])
                for grant in (scope.pl_scope, lines))
    )


async def project_corrective_links(db, scope, records, responses):
    """Redact stale or inaccessible evidence from DTOs, never from the stored record."""
    from app.services.capa_current_access import current_module_access

    if not any(r.capa_ref_id or r.fmea_ref_id or getattr(r, "fmea_reference", None) for r in responses):
        return responses
    try:
        levels, factories, lines = await current_module_access(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.VIEW)
    except PermissionError:
        raise HTTPException(404, SOURCE_NOT_FOUND) from None

    # Read only identifiers for this page. Do not hydrate source documents.
    for module, model, key, field in (
        (Module.CAPA, CAPAEightD, CAPAEightD.report_id, "capa_ref_id"),
        (Module.FMEA, FMEADocument, FMEADocument.fmea_id, "fmea_ref_id"),
    ):
        ids = {getattr(row, field) for row in records if getattr(row, field)}
        visible = set()
        if ids and levels.get(module, PermissionLevel.NONE) >= PermissionLevel.VIEW:
            query = apply_scope_filter(
                select(key, model.factory_id, model.product_line_code).where(key.in_(ids)),
                model, module, factories, scope.effective_factory_id, lines, scope.user, db,
            )
            visible = set((await db.execute(query)).tuples())
        for row, response in zip(records, responses, strict=True):
            identity = (getattr(row, field), row.factory_id, row.product_line_code)
            if identity not in visible or not _in_link_scope(scope, factories, lines, *identity[1:]):
                setattr(response, field, None)
            if module == Module.FMEA and (ref := getattr(response, "fmea_reference", None)):
                if ref.fmea_id != response.fmea_ref_id:
                    response.fmea_reference = None
    return responses


async def require_link_access(db, scope, factory_id, line, modules, *, level=PermissionLevel.CREATE):
    from app.services.capa_current_access import current_module_access

    if not modules:
        return
    try:
        levels, factories, lines = await current_module_access(
            db, scope, Module.CUSTOMER_QUALITY, level,
        )
    except PermissionError:
        raise HTTPException(404, SOURCE_NOT_FOUND) from None
    if (not _in_link_scope(scope, factories, lines, factory_id, line)
            or any(levels.get(module, PermissionLevel.NONE) < PermissionLevel.VIEW for module in modules)):
        raise HTTPException(404, SOURCE_NOT_FOUND)


async def _lock_link_sources(db, scope, factory_id, line, *, capa_id=None, fmea_id=None, clearing=()):
    """Acquire source locks in a fixed order and recheck live grants after any wait."""
    refs = [(Module.CAPA, CAPAEightD, CAPAEightD.report_id, capa_id),
            (Module.FMEA, FMEADocument, FMEADocument.fmea_id, fmea_id)]
    modules = [module for module, _, _, key in refs if key is not None] + list(clearing)
    await require_link_access(db, scope, factory_id, line, modules)
    fmea = None
    for module, model, pk, key in refs:
        if key is None:
            continue
        source = await db.scalar(
            select(model).where(pk == key, model.factory_id == factory_id, model.product_line_code == line)
            .with_for_update(read=True).execution_options(populate_existing=True)
        )
        if source is None:
            raise HTTPException(404, SOURCE_NOT_FOUND)
        if module == Module.FMEA:
            fmea = source
    await require_link_access(db, scope, factory_id, line, modules)
    return modules, fmea


async def _lock_updated_links(db, scope, record, values):
    line = values.get("product_line_code") or record.product_line_code
    # Unrelated edits do not require access to existing evidence. Clearing
    # a reference still needs the source grant, even with no new identifier.
    moving = line != record.product_line_code
    clearing = []
    links = {}
    for module, field in ((Module.CAPA, "capa_ref_id"), (Module.FMEA, "fmea_ref_id")):
        if moving or field in values:
            original = getattr(record, field)
            new = values.get(field, original)
            if new is None and original is not None:
                clearing.append(module)
            links[module + "_id"] = new
    return await _lock_link_sources(db, scope, record.factory_id, line, clearing=clearing, **links)


async def _commit_with_links(db, scope, record, modules, *, level=PermissionLevel.CREATE):
    if modules:
        await db.flush()
        try:
            await require_link_access(db, scope, record.factory_id, record.product_line_code, modules, level=level)
        except HTTPException:
            await db.rollback()
            raise
    await db.commit()


def _approved_fmea_reference(fmea: FMEADocument) -> ApprovedFMEAReference:
    if fmea.status.lower() != "approved":
        raise ValueError("正式整改关联须引用已批准的 FMEA 版本")
    return ApprovedFMEAReference(fmea_id=fmea.fmea_id, document_no=fmea.document_no, approved_version=fmea.version)


def _validate_choice(value: str | None, valid_values: set[str], field_name: str) -> None:
    if value is not None and value not in valid_values:
        raise ValueError(f"invalid {field_name}")


def _valid_direct_complaint_status_change(current: str, target: str) -> bool:
    return current == target or any(
        old_status.value == current and new_status.value == target
        for (old_status, _action), new_status in COMPLAINT_TRANSITIONS.items()
    )


def _valid_direct_rma_status_change(current: str, target: str) -> bool:
    return current == target or any(
        old_status.value == current and new_status.value == target
        for (old_status, _action), new_status in RMA_TRANSITIONS.items()
    )


def _validate_direct_status_update(
    current: str,
    target: str,
    valid_statuses: set[str],
    terminal_statuses: set[str],
    entity_name: str,
) -> None:
    _validate_choice(target, valid_statuses, "status")
    if target != current and target in terminal_statuses:
        raise ValueError(f"{entity_name} terminal status changes must use transition endpoint")


def _validate_initial_status(
    status: str,
    valid_statuses: set[str],
    terminal_statuses: set[str],
    entity_name: str,
) -> None:
    _validate_choice(status, valid_statuses, "status")
    if status in terminal_statuses:
        raise ValueError(f"{entity_name} initial status cannot be terminal")


def _validate_rma_complaint_link(
    rma_customer_id: uuid.UUID,
    rma_product_line_code: str,
    complaint: CustomerComplaint,
    *,
    factory_id: uuid.UUID,
    product_id: str | None,
    batch_no: str | None,
    serial_number: str | None,
) -> None:
    if str(complaint.customer_id) != str(rma_customer_id):
        raise ValueError("RMA and complaint must belong to the same customer")
    if complaint.product_line_code != rma_product_line_code:
        raise ValueError("RMA and complaint must belong to the same product line")
    if complaint.factory_id != factory_id:
        raise ValueError("客诉和退货须属于同一接收工厂")
    if any(actual and expected and actual != expected for actual, expected in (
        (product_id, complaint.product_id), (batch_no, complaint.batch_no), (serial_number, complaint.serial_number),
    )):
        raise ValueError("客诉和退货的产品、批次或序列号不一致")


def _effective_rma_link_tuple(rma: RMARecord, update_data: dict) -> tuple | None:
    complaint_id = update_data.get("complaint_id", rma.complaint_id)
    if complaint_id is None:
        return None
    customer_id = update_data.get("customer_id") or rma.customer_id
    product_line_code = update_data.get("product_line_code") or rma.product_line_code
    return complaint_id, customer_id, product_line_code


def _complaint_link_identity_changed(complaint: CustomerComplaint, update_data: dict) -> bool:
    customer_changed = (
        "customer_id" in update_data
        and update_data["customer_id"] is not None
        and update_data["customer_id"] != complaint.customer_id
    )
    product_line_changed = (
        "product_line_code" in update_data
        and update_data["product_line_code"] is not None
        and update_data["product_line_code"] != complaint.product_line_code
    )
    return customer_changed or product_line_changed


async def _complaint_has_rmas(db: AsyncSession, complaint_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(func.count()).select_from(RMARecord).where(RMARecord.complaint_id == complaint_id)
    )
    return (result.scalar() or 0) > 0


async def _complaint_has_other_rmas(
    db: AsyncSession,
    complaint_id: uuid.UUID,
    exclude_rma_id: uuid.UUID,
) -> bool:
    result = await db.execute(
        select(func.count())
        .select_from(RMARecord)
        .where(RMARecord.complaint_id == complaint_id, RMARecord.rma_id != exclude_rma_id)
    )
    return (result.scalar() or 0) > 0


async def _list_page(
    db: AsyncSession,
    model: type[Customer] | type[CustomerComplaint] | type[RMARecord],
    conditions: list,
    page: int,
    page_size: int,
    *,
    factory_id: uuid.UUID | None,
    allowed_factory_ids: list[uuid.UUID] | None,
    product_line: str | None = None,
    allowed_product_line_codes: list[str] | None = None,
):
    """Apply the same access limits before counting and paging customer quality rows."""
    if allowed_factory_ids is not None:
        if not allowed_factory_ids or (factory_id is not None and factory_id not in allowed_factory_ids):
            return [], 0
        if factory_id is None:
            conditions.append(model.factory_id.in_(allowed_factory_ids))
    if factory_id is not None:
        conditions.append(model.factory_id == factory_id)

    if allowed_product_line_codes is not None:
        if not allowed_product_line_codes or (product_line and product_line not in allowed_product_line_codes):
            return [], 0
        if not product_line:
            conditions.append(model.product_line_code.in_(allowed_product_line_codes))
    if product_line:
        conditions.append(model.product_line_code == product_line)

    query = select(model).where(*conditions).order_by(model.created_at.desc())
    rows = await db.scalars(query.offset((page - 1) * page_size).limit(page_size))
    total = await db.scalar(select(func.count()).select_from(model).where(*conditions))
    return list(rows), total or 0


async def list_customers(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    q: str | None = None,
    segment: str | None = None,
    *, scope: RequestScope,
) -> tuple[list[Customer], int]:
    conditions = []
    if q:
        pattern = f"%{q}%"
        conditions.append(or_(Customer.customer_code.ilike(pattern), Customer.name.ilike(pattern)))
    if segment:
        conditions.append(Customer.segment == segment)
    return await _list_page(
        db, Customer, conditions, page, page_size,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )


async def get_customer(db: AsyncSession, customer_id: uuid.UUID) -> Customer | None:
    return await db.get(Customer, customer_id)


async def create_customer(db: AsyncSession, data, user_id: uuid.UUID) -> Customer:
    values = _as_dict(data)
    customer_code = values.get("customer_code")
    existing = await db.execute(select(Customer).where(Customer.customer_code == customer_code))
    if existing.scalar_one_or_none():
        raise ValueError(f"customer code '{customer_code}' already exists")

    allowed = {
        "customer_code",
        "name",
        "segment",
        "contact_name",
        "contact_email",
        "contact_phone",
        "csr_list",
        "ppm_target",
        "annual_shipment_qty",
        "notes",
    }
    customer = Customer(
        customer_id=uuid.uuid4(),
        **{key: value for key, value in values.items() if key in allowed},
    )
    customer.created_by = user_id
    db.add(customer)
    await _audit(
        db,
        "customers",
        customer.customer_id,
        "CREATE",
        user_id,
        {key: _jsonable(getattr(customer, key)) for key in allowed if hasattr(customer, key)},
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError(f"customer code '{customer_code}' already exists")
    await db.refresh(customer)
    return customer


async def update_customer(
    db: AsyncSession,
    customer: Customer,
    update_data,
    user_id: uuid.UUID,
) -> Customer:
    values = _as_dict(update_data, exclude_unset=True)
    if "customer_code" in values and values["customer_code"] != customer.customer_code:
        existing = await db.execute(
            select(Customer).where(Customer.customer_code == values["customer_code"])
        )
        if existing.scalar_one_or_none():
            raise ValueError(f"customer code '{values['customer_code']}' already exists")

    allowed = {
        "customer_code",
        "name",
        "segment",
        "contact_name",
        "contact_email",
        "contact_phone",
        "csr_list",
        "ppm_target",
        "annual_shipment_qty",
        "notes",
    }
    changed_fields = _apply_updates(customer, values, allowed)
    if not changed_fields:
        return customer

    await _audit(db, "customers", customer.customer_id, "UPDATE", user_id, changed_fields)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("customer update violates a database constraint")
    await db.refresh(customer)
    return customer


async def customer_summary(
    db: AsyncSession,
    customer_id: uuid.UUID,
    product_line: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    shipment_qty: int | None = None,
    *,
    allowed_product_lines: list[str] | None = None,
) -> dict:
    customer = await _ensure_customer(db, customer_id)
    window_start, window_end = _normalize_window(date_from, date_to)

    complaint_conditions = [
        CustomerComplaint.customer_id == customer_id,
        CustomerComplaint.factory_id == customer.factory_id,
        CustomerComplaint.received_date >= window_start,
        CustomerComplaint.received_date <= window_end,
    ]
    rma_conditions = [
        RMARecord.customer_id == customer_id,
        RMARecord.factory_id == customer.factory_id,
        RMARecord.received_date >= window_start,
        RMARecord.received_date <= window_end,
    ]
    if product_line:
        complaint_conditions.append(CustomerComplaint.product_line_code == product_line)
        rma_conditions.append(RMARecord.product_line_code == product_line)
    if allowed_product_lines is not None:
        complaint_conditions.append(CustomerComplaint.product_line_code.in_(allowed_product_lines))
        rma_conditions.append(RMARecord.product_line_code.in_(allowed_product_lines))

    complaints_result = await db.execute(select(CustomerComplaint).where(*complaint_conditions))
    rma_result = await db.execute(select(RMARecord).where(*rma_conditions))
    complaints = list(complaints_result.scalars().all())
    rma_records = list(rma_result.scalars().all())

    open_statuses = {
        ComplaintStatus.OPEN.value,
        ComplaintStatus.INVESTIGATING.value,
        ComplaintStatus.RESPONDED.value,
    }
    open_complaints = [complaint for complaint in complaints if complaint.status in open_statuses]
    overdue_count = sum(
        1 for complaint in complaints if complaint_is_overdue(complaint.status, complaint.due_date)
    )
    open_fatal_count = sum(
        1 for complaint in open_complaints if complaint.severity == "致命"
    )
    impact_qty = sum(complaint.impact_qty or 0 for complaint in complaints)
    confirmed_count, independent_rma_qty = _incoming_defects(complaints, rma_records)
    effective_shipment_qty = await _get_shipment_qty_for_window(
        db, customer_id, product_line, window_start, window_end, factory_id=customer.factory_id,
        allowed_product_lines=allowed_product_lines,
    )
    ppm = calculate_customer_ppm(
        impact_qty=confirmed_count,
        independent_rma_qty=independent_rma_qty,
        shipment_qty=effective_shipment_qty,
        annual_shipment_qty=None,
        date_from=window_start,
        date_to=window_end,
    )

    return {
        "customer_id": customer.customer_id,
        "customer_code": customer.customer_code,
        "name": customer.name,
        "segment": customer.segment,
        "complaint_count": len(complaints),
        "open_complaint_count": len(open_complaints),
        "overdue_count": overdue_count,
        "open_fatal_count": open_fatal_count,
        "rma_count": len(rma_records),
        "independent_rma_qty": independent_rma_qty,
        "impact_qty": impact_qty,
        "ppm": ppm,
        "ppm_unavailable_reason": "统计期内缺少本客户和产品范围的实际发运" if effective_shipment_qty is None else None,
        "ppm_target": customer.ppm_target,
        "risk_light": calculate_risk_light(
            open_fatal_count=open_fatal_count,
            overdue_count=overdue_count,
            open_count=len(open_complaints),
            ppm=ppm,
            ppm_target=customer.ppm_target,
        ),
    }


def _stat_serial(row, serial: str) -> tuple[str, str | None, str]:
    return row.product_line_code, row.product_id, normalize("NFKC", serial).strip().casefold()


def _incoming_defects(complaints, rmas) -> tuple[int, int]:
    def field_return(row) -> bool:
        return any(isinstance(evidence, dict) and evidence.get("origin") == "field" for evidence in row.attachments or [])

    complaint_serials = set()
    historical_unserialized_count = 0
    for complaint in complaints:
        if complaint.status == ComplaintStatus.CANCELLED.value or field_return(complaint):
            continue
        history = complaint_evidence_service.workflow(complaint)
        if history.impact_confirmation:
            if history.impact_confirmation.origin == "incoming":
                complaint_serials.update(_stat_serial(complaint, serial) for serial in history.impact_confirmation.serial_numbers)
        elif not complaint.workflow_evidence and complaint.status == ComplaintStatus.CLOSED.value:
            # Preserve historic closed totals whose row predates per-unit confirmation.
            if complaint.serial_number and complaint.impact_qty == 1:
                complaint_serials.add(_stat_serial(complaint, complaint.serial_number))
            else:
                historical_unserialized_count += complaint.impact_qty or 0

    independent = set()
    for rma in rmas:
        if rma.complaint_id is not None or rma.status != RMAStatus.CLOSED.value or field_return(rma):
            continue
        history = rma_evidence_service.workflow(rma)
        if history.closure:
            latest = {serial: report for report in history.analysis_records if report.analysis_id in history.closure.analysis_ids
                      for serial in report.serial_numbers}
            independent.update(_stat_serial(rma, serial) for serial, report in latest.items() if report.origin == "incoming")
        elif not rma.workflow_evidence and rma.received_date and rma.serial_number and rma.analysis_result and (
            rma.responsibility in VALID_RESPONSIBILITIES - {"unknown"}
        ):
            independent.add(_stat_serial(rma, rma.serial_number))
    return len(complaint_serials) + historical_unserialized_count, len(independent - complaint_serials)


async def list_complaints(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    product_line: str | None = None,
    customer_id: uuid.UUID | None = None,
    status: str | None = None,
    severity: str | None = None,
    overdue: bool | None = None,
    assignee_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> tuple[list[CustomerComplaint], int]:
    conditions = []
    if customer_id:
        conditions.append(CustomerComplaint.customer_id == customer_id)
    if status:
        conditions.append(CustomerComplaint.status == status)
    if severity:
        conditions.append(CustomerComplaint.severity == severity)
    if assignee_id:
        conditions.append(CustomerComplaint.assignee_id == assignee_id)
    if overdue is True:
        conditions.append(CustomerComplaint.due_date < date.today())
        conditions.append(
            CustomerComplaint.status.notin_(
                [ComplaintStatus.CLOSED.value, ComplaintStatus.CANCELLED.value]
            )
        )
    elif overdue is False:
        conditions.append(
            or_(
                CustomerComplaint.due_date.is_(None),
                CustomerComplaint.due_date >= date.today(),
                CustomerComplaint.status.in_(
                    [ComplaintStatus.CLOSED.value, ComplaintStatus.CANCELLED.value]
                ),
            )
        )
    return await _list_page(
        db, CustomerComplaint, conditions, page, page_size,
        factory_id=factory_id, allowed_factory_ids=allowed_factory_ids,
        product_line=product_line, allowed_product_line_codes=allowed_product_line_codes,
    )


async def get_complaint(
    db: AsyncSession,
    complaint_id: uuid.UUID,
) -> CustomerComplaint | None:
    return await db.get(CustomerComplaint, complaint_id)


async def create_complaint(db: AsyncSession, data, scope: RequestScope, *, factory_id: uuid.UUID | None = None) -> CustomerComplaint:
    user_id = scope.user.user_id
    values = _as_dict(data)
    await validate_product_line(db, values["product_line_code"])
    customer = await _ensure_customer(db, values["customer_id"])
    factory_id = factory_id or customer.factory_id
    if customer.factory_id != factory_id:
        raise ValueError("客诉客户不属于当前工厂")
    await db.refresh(customer, with_for_update=True)
    modules, fmea = await _lock_link_sources(
        db, scope, factory_id, values["product_line_code"],
        capa_id=values.get("capa_ref_id"), fmea_id=values.get("fmea_ref_id"),
    )
    fmea_reference = _approved_fmea_reference(fmea) if fmea is not None else None
    values.setdefault("impact_qty", 0)
    values.setdefault("status", ComplaintStatus.OPEN.value)
    values.setdefault("has_rma", False)
    values.setdefault("supplier_responsibility", False)
    _validate_choice(values.get("category"), VALID_CATEGORIES, "category")
    _validate_choice(values.get("severity"), VALID_SEVERITIES, "severity")
    _validate_initial_status(
        values.get("status", ComplaintStatus.OPEN.value),
        {status.value for status in ComplaintStatus},
        {ComplaintStatus.RESPONDED.value, ComplaintStatus.CLOSED.value, ComplaintStatus.CANCELLED.value},
        "complaint",
    )
    intake, duplicate = await complaint_evidence_service.prepare_intake(
        db, ComplaintCreate.model_validate(values), factory_id, user_id,
    )
    if duplicate is not None:
        return duplicate

    existing = await db.execute(
        select(CustomerComplaint).where(CustomerComplaint.complaint_no == values["complaint_no"])
    )
    if existing.scalar_one_or_none():
        raise ValueError(f"complaint number '{values['complaint_no']}' already exists")

    allowed = {
        "complaint_no",
        "product_line_code",
        "customer_id",
        "product_id",
        "batch_no",
        "serial_number",
        "category",
        "severity",
        "defect_desc",
        "impact_qty",
        "occurred_date",
        "received_date",
        "due_date",
        "status",
        "fmea_ref_id",
        "capa_ref_id",
        "has_rma",
        "preliminary_response",
        "root_cause",
        "corrective_action",
        "attachments",
        "assignee_id",
        "supplier_responsibility",
        "scar_ref_id",
        "supplier_id",
    }
    complaint = CustomerComplaint(
        complaint_id=uuid.uuid4(),
        factory_id=factory_id,
        workflow_evidence=ComplaintWorkflow(
            intake=intake, original_defect=values["defect_desc"], reported_quantity=values["impact_qty"],
            fmea_reference=fmea_reference,
        ).model_dump(mode="json"),
        **{key: value for key, value in values.items() if key in allowed},
    )
    complaint.created_by = user_id
    db.add(complaint)
    await _audit(
        db,
        "customer_complaints",
        complaint.complaint_id,
        "CREATE",
        user_id,
        {"intake": intake.model_dump(mode="json", exclude={"site_key", "case_key"}),
         **{key: _jsonable(getattr(complaint, key)) for key in allowed if hasattr(complaint, key)}},
    )
    await enqueue_embedding(db, "complaint", complaint.complaint_id, complaint.product_line_code, complaint.factory_id)
    try:
        await _commit_with_links(db, scope, complaint, modules)
    except IntegrityError:
        await db.rollback()
        raise ValueError(f"complaint number '{values['complaint_no']}' already exists")
    await db.refresh(complaint)
    return complaint


async def update_complaint(
    db: AsyncSession,
    complaint: CustomerComplaint,
    update_data,
    scope: RequestScope,
) -> CustomerComplaint:
    user_id = scope.user.user_id
    await db.refresh(complaint, with_for_update=True)
    values = _as_dict(update_data, exclude_unset=True)
    await db.refresh(complaint, with_for_update=True)
    history = complaint_evidence_service.workflow(complaint)
    impact_fields = {"confirmed_serial_numbers", "confirmation_evidence_ref", "confirmed_shipment_ids", "confirmation_origin"}
    if complaint.status == ComplaintStatus.CLOSED.value and (
        impact_fields.intersection(values) or any(
            field in values and values[field] != getattr(complaint, field) for field in (
                "defect_desc", "impact_qty", "product_id", "batch_no", "customer_id", "product_line_code",
            )
        )
    ):
        raise ValueError("已结案的客户及产品事实须通过受控更正")
    confirmed = None
    if impact_fields.intersection(values):
        confirmed = await complaint_evidence_service.stage_confirmed_impact(db, complaint, history, values, user_id)
        values["impact_qty"] = len(confirmed.serial_numbers)
    if "product_line_code" in values and values["product_line_code"] is not None:
        await validate_product_line(db, values["product_line_code"])
    if "customer_id" in values and values["customer_id"] is not None:
        customer = await _ensure_customer(db, values["customer_id"])
        if customer.factory_id != complaint.factory_id:
            raise ValueError("客诉客户不属于当前工厂")
    if _complaint_link_identity_changed(complaint, values) and (
        complaint_evidence_service.workflow(complaint).intake.customer_case_no
        or complaint_evidence_service.workflow(complaint).reply_history
    ):
        raise ValueError("已有客户原单或回复凭证，须通过受控更正核对客户和厂线")
    if _complaint_link_identity_changed(complaint, values) and await _complaint_has_rmas(
        db, complaint.complaint_id
    ):
        raise ValueError("cannot change customer or product line while complaint has linked RMAs")
    fmea_id = values.get("fmea_ref_id", complaint.fmea_ref_id)
    modules, fmea = await _lock_updated_links(db, scope, complaint, values)
    next_reference = history.fmea_reference
    if fmea_id != complaint.fmea_ref_id:
        next_reference = _approved_fmea_reference(fmea) if fmea_id is not None else None
    if "complaint_no" in values and values["complaint_no"] != complaint.complaint_no:
        existing = await db.execute(
            select(CustomerComplaint).where(
                CustomerComplaint.complaint_no == values["complaint_no"]
            )
        )
        if existing.scalar_one_or_none():
            raise ValueError(f"complaint number '{values['complaint_no']}' already exists")
    if "status" in values and values["status"] is not None:
        if values["status"] == ComplaintStatus.RESPONDED.value and complaint.status != values["status"]:
            raise ValueError("仅可依据实际送达凭证标记已回复")
        _validate_direct_status_update(
            complaint.status,
            values["status"],
            {status.value for status in ComplaintStatus},
            {ComplaintStatus.CLOSED.value, ComplaintStatus.CANCELLED.value},
            "complaint",
        )
        if not _valid_direct_complaint_status_change(complaint.status, values["status"]):
            raise ValueError(
                f"invalid complaint status change: {complaint.status} -> {values['status']}"
            )
    if "category" in values:
        _validate_choice(values["category"], VALID_CATEGORIES, "category")
    if "severity" in values:
        _validate_choice(values["severity"], VALID_SEVERITIES, "severity")

    allowed = {
        "complaint_no",
        "product_line_code",
        "customer_id",
        "product_id",
        "batch_no",
        "serial_number",
        "category",
        "severity",
        "defect_desc",
        "impact_qty",
        "occurred_date",
        "received_date",
        "due_date",
        "status",
        "fmea_ref_id",
        "capa_ref_id",
        "has_rma",
        "preliminary_response",
        "root_cause",
        "corrective_action",
        "attachments",
        "assignee_id",
        "supplier_responsibility",
        "scar_ref_id",
        "supplier_id",
    }
    changed_fields = _apply_updates(complaint, values, allowed)
    if confirmed is not None and confirmed != history.impact_confirmation:
        if history.reported_quantity is None:
            history.reported_quantity = changed_fields.get("impact_qty", {}).get("before", complaint.impact_qty)
        if history.original_defect is None:
            history.original_defect = changed_fields.get("defect_desc", {}).get("before", complaint.defect_desc)
        history.impact_confirmation = confirmed
        changed_fields["confirmed_impact"] = confirmed.model_dump(mode="json")
    if next_reference != history.fmea_reference:
        history.fmea_reference = next_reference
        changed_fields["fmea_reference"] = next_reference.model_dump(mode="json") if next_reference else None
    if "confirmed_impact" in changed_fields or "fmea_reference" in changed_fields:
        complaint.workflow_evidence = history.model_dump(mode="json")
    if not changed_fields:
        return complaint
    if values.get("change_reason"):
        changed_fields["change_reason"] = values["change_reason"]

    await _audit(
        db, "customer_complaints", complaint.complaint_id, "UPDATE", user_id, changed_fields
    )
    await enqueue_embedding(db, "complaint", complaint.complaint_id, complaint.product_line_code, complaint.factory_id)
    try:
        await _commit_with_links(db, scope, complaint, modules)
    except IntegrityError:
        await db.rollback()
        raise ValueError("complaint update violates a database constraint")
    await db.refresh(complaint)
    return complaint


async def transition_complaint(
    db: AsyncSession,
    complaint: CustomerComplaint,
    action: str,
    user_id: uuid.UUID,
    *,
    closure: ComplaintCloseRequest | None = None,
    cancellation: ComplaintCancellationRequest | None = None,
    reopening: ComplaintReopenRequest | None = None,
) -> CustomerComplaint:
    await db.refresh(complaint, with_for_update=True)
    old_status = complaint.status
    reopened = None
    if action == "reopen":
        if reopening is None:
            raise ValueError("重开客诉须保留客户补充的实际序列号和凭证")
        previous = complaint_evidence_service.workflow(complaint)
        reopened = complaint_evidence_service.stage_reopening(complaint, reopening, user_id)
        if reopened in previous.reopenings:
            return complaint
    new_status = transition_complaint_status(complaint.status, action)
    changed_fields = {"action": action, "status": {"before": old_status, "after": new_status}}
    if reopened is not None:
        complaint.closed_at = None
        changed_fields["reopening"] = reopened.model_dump(mode="json")
    if action == "cancel":
        if cancellation is None:
            raise ValueError("取消客诉须记录原因及客户撤回凭证")
        outstanding = await db.scalar(select(RMARecord.rma_id).where(
            RMARecord.complaint_id == complaint.complaint_id, RMARecord.received_date.is_not(None),
            RMARecord.status.not_in([RMAStatus.CLOSED.value, RMAStatus.CANCELLED.value]),
        ).limit(1).with_for_update())
        if outstanding:
            raise ValueError("关联退货有尚待处置的实物，先完成核对与处置")
        changed_fields.update(cancellation.model_dump(mode="json"))
    if action == "mark_responded":
        reply = complaint_evidence_service.delivered_final(complaint_evidence_service.workflow(complaint))
        changed_fields["final_reply_version"] = reply.version
    if new_status == ComplaintStatus.CLOSED.value:
        if closure is None:
            raise ValueError("客诉结案须核对正式回复、处置、纠正及客户确认凭证")
        now = datetime.now(UTC)
        approved = await complaint_evidence_service.verify_closure(db, complaint, closure, user_id, now)
        changed_fields["closure_basis"] = approved.closure_basis
        changed_fields["final_reply_version"] = approved.final_reply.version
        changed_fields["customer_confirmation"] = closure.model_dump(mode="json", exclude_none=True).get("customer_confirmation")
        changed_fields["closure"] = approved.model_dump(mode="json")
        complaint.closed_at = now
        changed_fields["closed_at"] = _jsonable(complaint.closed_at)

    complaint.status = new_status
    await _audit(
        db,
        "customer_complaints",
        complaint.complaint_id,
        "TRANSITION",
        user_id,
        changed_fields,
    )
    await enqueue_embedding(db, "complaint", complaint.complaint_id, complaint.product_line_code, complaint.factory_id)
    await db.commit()
    await db.refresh(complaint)
    return complaint


async def link_complaint_capa(
    db: AsyncSession,
    complaint: CustomerComplaint,
    capa_ref_id: uuid.UUID,
    scope: RequestScope,
) -> CustomerComplaint:
    user_id = scope.user.user_id
    await db.refresh(complaint, with_for_update=True)
    modules, _ = await _lock_link_sources(
        db, scope, complaint.factory_id, complaint.product_line_code, capa_id=capa_ref_id,
    )
    old_value = complaint.capa_ref_id
    if old_value == capa_ref_id:
        return complaint
    if complaint.status == "closed":
        raise ValueError("已结案的整改证据须通过受控更正")
    complaint.capa_ref_id = capa_ref_id
    await _audit(
        db,
        "customer_complaints",
        complaint.complaint_id,
        "LINK_CAPA",
        user_id,
        {"capa_ref_id": {"before": _jsonable(old_value), "after": _jsonable(capa_ref_id)}},
    )
    await _commit_with_links(db, scope, complaint, modules)
    await db.refresh(complaint)
    return complaint


async def link_complaint_fmea(
    db: AsyncSession,
    complaint: CustomerComplaint,
    fmea_ref_id: uuid.UUID,
    scope: RequestScope,
) -> CustomerComplaint:
    user_id = scope.user.user_id
    await db.refresh(complaint, with_for_update=True)
    modules, fmea = await _lock_link_sources(
        db, scope, complaint.factory_id, complaint.product_line_code, fmea_id=fmea_ref_id,
    )
    history = complaint_evidence_service.workflow(complaint)
    old_value = complaint.fmea_ref_id
    if old_value == fmea_ref_id and history.fmea_reference is not None:
        return complaint
    if complaint.status == "closed":
        raise ValueError("已结案的整改证据须通过受控更正")
    reference = _approved_fmea_reference(fmea)
    history.fmea_reference = reference
    complaint.workflow_evidence = history.model_dump(mode="json")
    complaint.fmea_ref_id = fmea_ref_id
    await _audit(
        db,
        "customer_complaints",
        complaint.complaint_id,
        "LINK_FMEA",
        user_id,
        {"fmea_ref_id": {"before": _jsonable(old_value), "after": _jsonable(fmea_ref_id)},
         "fmea_reference": reference.model_dump(mode="json")},
    )
    await _commit_with_links(db, scope, complaint, modules)
    await db.refresh(complaint)
    return complaint


async def _require_complaint_capa_access(db, scope: RequestScope, complaint: CustomerComplaint):
    from app.services.capa_current_access import current_module_access

    levels, factories, lines = await current_module_access(
        db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.CREATE,
    )
    if (levels.get(Module.CAPA, PermissionLevel.NONE) < PermissionLevel.CREATE
            or not is_factory_visible(complaint.factory_id, scope)
            or (factories.accessible_factory_ids is not None and complaint.factory_id not in factories.accessible_factory_ids)
            or (lines.mode != "ALL" and complaint.product_line_code not in (lines.codes or []))):
        raise PermissionError("Complaint or CAPA creation unavailable")
    check_product_line_access(complaint.product_line_code, scope)


async def create_capa_from_complaint(
    db: AsyncSession,
    complaint: CustomerComplaint,
    document_no: str,
    scope: RequestScope,
):
    from app.services.capa_service import _create_capa_without_commit

    user_id = scope.user.user_id
    await db.refresh(complaint, with_for_update=True)
    # The request may have waited behind another writer. Re-read both grants
    # before creating or returning an existing investigation.
    await _require_complaint_capa_access(db, scope, complaint)
    if complaint.capa_ref_id is not None:
        linked = await _ensure_capa(db, complaint.capa_ref_id, complaint.factory_id, complaint.product_line_code)
        if linked.document_no == document_no:
            return linked
        raise ValueError("本客诉已有整改报告，请核对已关联单据")
    if complaint.status not in {"open", "investigating", "responded"}:
        raise ValueError("已结束的客诉不能新建 8D")
    summary = " ".join(complaint.defect_desc.split())[:80]
    capa = await _create_capa_without_commit(
        db, title=f"{complaint.complaint_no} {summary}".strip(), document_no=document_no,
        severity=complaint.severity, due_date=complaint.due_date, user_id=user_id,
        product_line_code=complaint.product_line_code, factory_id=complaint.factory_id,
        source_complaint_id=complaint.complaint_id,
    )
    old_capa_ref_id = complaint.capa_ref_id
    old_status = complaint.status
    complaint.capa_ref_id = capa.report_id
    complaint.status = ComplaintStatus.INVESTIGATING.value
    await _audit(
        db,
        "customer_complaints",
        complaint.complaint_id,
        "CREATE_CAPA",
        user_id,
        {
            "capa_ref_id": {
                "before": _jsonable(old_capa_ref_id),
                "after": _jsonable(capa.report_id),
            },
            "status": {"before": old_status, "after": complaint.status},
        },
    )
    await enqueue_embedding(db, "capa", capa.report_id, capa.product_line_code, capa.factory_id)
    await _require_complaint_capa_access(db, scope, complaint)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError(f"CAPA report number '{document_no}' already exists.")
    await db.refresh(capa)
    await db.refresh(complaint)
    return capa


async def list_rma_records(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    product_line: str | None = None,
    customer_id: uuid.UUID | None = None,
    complaint_id: uuid.UUID | None = None,
    status: str | None = None,
    responsibility: str | None = None,
    assignee_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> tuple[list[RMARecord], int]:
    conditions = []
    if customer_id:
        conditions.append(RMARecord.customer_id == customer_id)
    if complaint_id:
        conditions.append(RMARecord.complaint_id == complaint_id)
    if status:
        conditions.append(RMARecord.status == status)
    if responsibility:
        conditions.append(RMARecord.responsibility == responsibility)
    if assignee_id:
        conditions.append(RMARecord.assignee_id == assignee_id)
    return await _list_page(
        db, RMARecord, conditions, page, page_size,
        factory_id=factory_id, allowed_factory_ids=allowed_factory_ids,
        product_line=product_line, allowed_product_line_codes=allowed_product_line_codes,
    )


async def get_rma_record(db: AsyncSession, rma_id: uuid.UUID) -> RMARecord | None:
    return await db.get(RMARecord, rma_id)


async def create_rma_record(db: AsyncSession, data, scope: RequestScope, *, factory_id: uuid.UUID | None = None) -> RMARecord:
    user_id = scope.user.user_id
    values = _as_dict(data)
    request = RMARecordCreate.model_validate(values)
    if request.requested_qty is not None and request.requested_qty != request.return_qty:
        raise ValueError("申请数量与退货数量字段不一致")
    if request.received_date is not None:
        raise ValueError("实际收货须通过仓库实收登记")
    if request.responsibility not in {None, "unknown"}:
        raise ValueError("责任结论须通过正式责任审批")
    await validate_product_line(db, values["product_line_code"])
    customer = await _ensure_customer(db, values["customer_id"])
    factory_id = factory_id or customer.factory_id
    if customer.factory_id != factory_id:
        raise ValueError("退货客户不属于当前工厂")
    modules, fmea = await _lock_link_sources(
        db, scope, factory_id, values["product_line_code"],
        capa_id=values.get("capa_ref_id"), fmea_id=values.get("fmea_ref_id"),
    )
    fmea_reference = _approved_fmea_reference(fmea) if fmea is not None else None
    linked_complaint = None
    if values.get("complaint_id"):
        linked_complaint = await _ensure_complaint(db, values["complaint_id"])
        _validate_rma_complaint_link(
            values["customer_id"],
            values["product_line_code"],
            linked_complaint,
            factory_id=factory_id,
            product_id=values.get("product_id"),
            batch_no=values.get("batch_no"),
            serial_number=values.get("serial_number"),
        )
    values.setdefault("status", RMAStatus.OPEN.value)
    _validate_initial_status(
        values.get("status", RMAStatus.OPEN.value),
        {status.value for status in RMAStatus},
        {RMAStatus.CLOSED.value, RMAStatus.CANCELLED.value},
        "RMA",
    )
    _validate_choice(
        values.get("responsibility"),
        VALID_RESPONSIBILITIES,
        "responsibility",
    )

    existing = await db.execute(select(RMARecord).where(RMARecord.rma_no == values["rma_no"]))
    if existing.scalar_one_or_none():
        raise ValueError(f"RMA number '{values['rma_no']}' already exists")

    allowed = {
        "rma_no",
        "product_line_code",
        "customer_id",
        "complaint_id",
        "product_id",
        "batch_no",
        "serial_number",
        "return_qty",
        "defect_type",
        "responsibility",
        "analysis_result",
        "corrective_action",
        "status",
        "fmea_ref_id",
        "capa_ref_id",
        "scar_ref_id",
        "attachments",
        "assignee_id",
        "tracking_number",
        "received_date",
    }
    rma = RMARecord(
        rma_id=uuid.uuid4(),
        factory_id=factory_id,
        workflow_evidence=RMAWorkflow(
            product_revision=request.product_revision, customer_site=request.customer_site, fmea_reference=fmea_reference,
        ).model_dump(mode="json"),
        **{key: value for key, value in values.items() if key in allowed},
    )
    rma.created_by = user_id
    if request.authorization is not None:
        rma_evidence_service.stage_authorization(db, rma, request.authorization, user_id)
    old_has_rma = linked_complaint.has_rma if linked_complaint is not None else None
    if linked_complaint is not None:
        linked_complaint.has_rma = True
    db.add(rma)
    await _audit(
        db,
        "rma_records",
        rma.rma_id,
        "CREATE",
        user_id,
        {key: _jsonable(getattr(rma, key)) for key in allowed if hasattr(rma, key)},
    )
    if linked_complaint is not None:
        await _audit(
            db,
            "customer_complaints",
            linked_complaint.complaint_id,
            "LINK_RMA",
            user_id,
            {"has_rma": {"before": old_has_rma, "after": True}, "rma_id": _jsonable(rma.rma_id)},
        )
    await enqueue_embedding(db, "rma", rma.rma_id, rma.product_line_code, rma.factory_id)
    try:
        await _commit_with_links(db, scope, rma, modules)
    except IntegrityError:
        await db.rollback()
        raise ValueError(f"RMA number '{values['rma_no']}' already exists")
    await db.refresh(rma)
    return rma


async def _lock_rma_complaints(db, scope, rma, complaint_id, *, target_line=None):
    """Both link routes already hold the RMA lock. Lock old/new flags in a stable order."""
    target_line = target_line or rma.product_line_code
    for line in {rma.product_line_code, target_line}:
        await require_link_access(
            db, scope, rma.factory_id, line, [Module.CUSTOMER_QUALITY], level=PermissionLevel.EDIT,
        )
    if rma.status in {RMAStatus.CLOSED, RMAStatus.CANCELLED}:
        raise ValueError("已关闭或已取消的退货不可更改客诉关联")
    links = set()
    if rma.complaint_id:
        links.add((rma.complaint_id, rma.product_line_code))
    if complaint_id:
        links.add((complaint_id, target_line))
    if not links:
        return {}
    rows = await db.scalars(
        select(CustomerComplaint).where(
            CustomerComplaint.factory_id == rma.factory_id,
            tuple_(CustomerComplaint.complaint_id, CustomerComplaint.product_line_code).in_(links),
        ).order_by(CustomerComplaint.complaint_id).with_for_update().execution_options(populate_existing=True)
    )
    locked = {row.complaint_id: row for row in rows}
    if len(locked) != len(links):
        raise ValueError("complaint not found")
    return locked


async def update_rma_record(
    db: AsyncSession,
    rma: RMARecord,
    update_data,
    scope: RequestScope,
) -> RMARecord:
    user_id = scope.user.user_id
    await db.refresh(rma, with_for_update=True)
    values = _as_dict(update_data, exclude_unset=True)
    evidence = rma_evidence_service.workflow(rma)
    if "received_date" in values and values["received_date"] != rma.received_date:
        raise ValueError("实际收货须通过仓库实收登记")
    if (evidence.authorization or evidence.receipts or evidence.legacy_unit) and any(
        field in values and values[field] != getattr(rma, field) for field in (
            "customer_id", "product_line_code", "product_id", "batch_no", "serial_number", "return_qty", "received_date",
        )
    ):
        raise ValueError("已有授权或实收后，须按证据更正流程核对退货范围")
    if "product_line_code" in values and values["product_line_code"] is not None:
        await validate_product_line(db, values["product_line_code"])
    if "customer_id" in values and values["customer_id"] is not None:
        customer = await _ensure_customer(db, values["customer_id"])
        if customer.factory_id != rma.factory_id:
            raise ValueError("退货客户不属于当前工厂")
    locked = None
    if "complaint_id" in values:
        locked = await _lock_rma_complaints(
            db, scope, rma, values["complaint_id"], target_line=values.get("product_line_code"),
        )
    linked_complaint = None
    effective_link = _effective_rma_link_tuple(rma, values)
    if (
        effective_link is not None
        and {"complaint_id", "customer_id", "product_line_code", "product_id", "batch_no", "serial_number"} & values.keys()
    ):
        complaint_id, customer_id, product_line_code = effective_link
        linked_complaint = locked[complaint_id] if locked is not None else await _ensure_complaint(db, complaint_id)
        _validate_rma_complaint_link(
            customer_id, product_line_code, linked_complaint, factory_id=rma.factory_id,
            product_id=values.get("product_id", rma.product_id), batch_no=values.get("batch_no", rma.batch_no),
            serial_number=values.get("serial_number", rma.serial_number),
        )
    fmea_id = values.get("fmea_ref_id", rma.fmea_ref_id)
    modules, fmea = await _lock_updated_links(db, scope, rma, values)
    if locked is not None:
        modules.append(Module.CUSTOMER_QUALITY)
    next_reference = evidence.fmea_reference
    if fmea_id != rma.fmea_ref_id:
        next_reference = _approved_fmea_reference(fmea) if fmea_id is not None else None
    if "rma_no" in values and values["rma_no"] != rma.rma_no:
        existing = await db.execute(select(RMARecord).where(RMARecord.rma_no == values["rma_no"]))
        if existing.scalar_one_or_none():
            raise ValueError(f"RMA number '{values['rma_no']}' already exists")
    if "status" in values and values["status"] is not None:
        _validate_direct_status_update(
            rma.status,
            values["status"],
            {status.value for status in RMAStatus},
            {RMAStatus.CLOSED.value, RMAStatus.CANCELLED.value},
            "RMA",
        )
        if not _valid_direct_rma_status_change(rma.status, values["status"]):
            raise ValueError(f"invalid RMA status change: {rma.status} -> {values['status']}")
    if "responsibility" in values:
        _validate_choice(
            values["responsibility"],
            VALID_RESPONSIBILITIES,
            "responsibility",
        )
        if values["responsibility"] != rma.responsibility:
            raise ValueError("责任结论须通过正式责任审批或更正")

    allowed = {
        "rma_no",
        "product_line_code",
        "customer_id",
        "complaint_id",
        "product_id",
        "batch_no",
        "serial_number",
        "return_qty",
        "defect_type",
        "responsibility",
        "analysis_result",
        "corrective_action",
        "status",
        "fmea_ref_id",
        "capa_ref_id",
        "scar_ref_id",
        "attachments",
        "assignee_id",
        "tracking_number",
        "received_date",
        "closed_at",
    }
    old_complaint = None
    if locked is not None and values["complaint_id"] != rma.complaint_id and rma.complaint_id:
        old_complaint = locked[rma.complaint_id]

    changed_fields = _apply_updates(rma, values, allowed)
    if next_reference != evidence.fmea_reference:
        evidence.fmea_reference = next_reference
        rma.workflow_evidence = evidence.model_dump(mode="json")
        changed_fields["fmea_reference"] = next_reference.model_dump(mode="json") if next_reference else None
    if linked_complaint is not None and not linked_complaint.has_rma:
        old_has_rma = linked_complaint.has_rma
        linked_complaint.has_rma = True
        changed_fields["linked_complaint_has_rma"] = {
            "before": old_has_rma,
            "after": True,
        }
    if old_complaint is not None:
        old_has_rma = old_complaint.has_rma
        old_complaint.has_rma = await _complaint_has_other_rmas(
            db, old_complaint.complaint_id, rma.rma_id
        )
        if old_has_rma != old_complaint.has_rma:
            changed_fields["old_complaint_has_rma"] = {
                "before": old_has_rma,
                "after": old_complaint.has_rma,
            }
    if not changed_fields:
        return rma

    await _audit(db, "rma_records", rma.rma_id, "UPDATE", user_id, changed_fields)
    await enqueue_embedding(db, "rma", rma.rma_id, rma.product_line_code, rma.factory_id)
    try:
        await _commit_with_links(db, scope, rma, modules, level=PermissionLevel.EDIT)
    except IntegrityError:
        await db.rollback()
        raise ValueError("RMA update violates a database constraint")
    await db.refresh(rma)
    return rma


async def transition_rma(
    db: AsyncSession,
    rma: RMARecord,
    action: str,
    user_id: uuid.UUID,
    *,
    closure: RMAClosureRequest | RMAFormalClosureRequest | None = None,
    cancellation: RMACancellationRequest | None = None,
) -> RMARecord:
    await db.refresh(rma, with_for_update=True)
    old_status = rma.status
    new_status = transition_rma_status(old_status, action)
    changed_fields = {"action": action, "status": {"before": old_status, "after": new_status}}
    if new_status == RMAStatus.CANCELLED.value:
        if rma.received_date is not None:
            raise ValueError("已有实收的退货须先完成核对和处置")
        if cancellation is None:
            raise ValueError("取消退货须保留客户撤回和未收货的物流凭证")
        changed_fields["cancellation"] = cancellation.model_dump()
    if new_status == RMAStatus.CLOSED.value:
        if rma.received_date is None or rma.received_date > date.today():
            raise ValueError("关闭 RMA 前须记录实际收货日期")
        evidence = rma_evidence_service.workflow(rma)
        if isinstance(closure, RMAFormalClosureRequest):
            approved = rma_evidence_service.stage_formal_closure(rma, closure, user_id)
            changed_fields["closure"] = approved.model_dump(mode="json")
        else:
            if evidence.receipts or evidence.authorization or evidence.analysis_records or evidence.responsibility_decisions or evidence.dispositions:
                raise ValueError("现有逐件记录须以正式分析、责任审批和实际执行凭证结案")
            if not (rma.analysis_result or "").strip() or rma.responsibility not in VALID_RESPONSIBILITIES - {"unknown"}:
                raise ValueError("关闭 RMA 前须记录分析结果并确认责任")
            if closure is None:
                raise ValueError("关闭 RMA 前须提供实收与处置凭证和结论")
            if closure.received_qty != closure.disposed_qty:
                raise ValueError("已处置数量必须与实收数量一致")
            if evidence.legacy_unit is not None and closure.received_qty != 1:
                raise ValueError("结案实收数量必须与已登记的实际序列号一致")
            changed_fields["closure"] = {
                **closure.model_dump(),
                "received_date": rma.received_date,
                "analysis_result": rma.analysis_result,
                "responsibility": rma.responsibility,
            }
        rma.closed_at = datetime.now(UTC)
        changed_fields["closed_at"] = _jsonable(rma.closed_at)

    rma.status = new_status
    await _audit(db, "rma_records", rma.rma_id, "TRANSITION", user_id, changed_fields)
    await enqueue_embedding(db, "rma", rma.rma_id, rma.product_line_code, rma.factory_id)
    await db.commit()
    await db.refresh(rma)
    return rma


async def link_rma_complaint(
    db: AsyncSession,
    rma: RMARecord,
    complaint_id: uuid.UUID,
    scope: RequestScope,
) -> RMARecord:
    user_id = scope.user.user_id
    await db.refresh(rma, with_for_update=True)
    locked = await _lock_rma_complaints(db, scope, rma, complaint_id)
    complaint = locked[complaint_id]
    _validate_rma_complaint_link(
        rma.customer_id, rma.product_line_code, complaint, factory_id=rma.factory_id,
        product_id=rma.product_id, batch_no=rma.batch_no, serial_number=rma.serial_number,
    )
    old_complaint_id = rma.complaint_id
    old_has_rma = complaint.has_rma
    old_complaint = None
    if old_complaint_id and old_complaint_id != complaint_id:
        old_complaint = locked[old_complaint_id]
    rma.complaint_id = complaint_id
    complaint.has_rma = True
    changed_fields = {
        "complaint_id": {
            "before": _jsonable(old_complaint_id),
            "after": _jsonable(complaint_id),
        },
        "complaint_has_rma": {"before": old_has_rma, "after": True},
    }
    if old_complaint is not None:
        old_complaint_has_rma = old_complaint.has_rma
        old_complaint.has_rma = await _complaint_has_other_rmas(
            db, old_complaint.complaint_id, rma.rma_id
        )
        changed_fields["old_complaint_has_rma"] = {
            "before": old_complaint_has_rma,
            "after": old_complaint.has_rma,
        }
    await _audit(
        db,
        "rma_records",
        rma.rma_id,
        "LINK_COMPLAINT",
        user_id,
        changed_fields,
    )
    await _commit_with_links(db, scope, rma, [Module.CUSTOMER_QUALITY], level=PermissionLevel.EDIT)
    await db.refresh(rma)
    return rma


async def link_rma_capa(
    db: AsyncSession,
    rma: RMARecord,
    capa_ref_id: uuid.UUID,
    scope: RequestScope,
) -> RMARecord:
    user_id = scope.user.user_id
    await db.refresh(rma, with_for_update=True)
    modules, _ = await _lock_link_sources(
        db, scope, rma.factory_id, rma.product_line_code, capa_id=capa_ref_id,
    )
    old_value = rma.capa_ref_id
    if old_value == capa_ref_id:
        return rma
    if rma.status == "closed":
        raise ValueError("已结案的整改证据须通过受控更正")
    rma.capa_ref_id = capa_ref_id
    await _audit(
        db,
        "rma_records",
        rma.rma_id,
        "LINK_CAPA",
        user_id,
        {"capa_ref_id": {"before": _jsonable(old_value), "after": _jsonable(capa_ref_id)}},
    )
    await _commit_with_links(db, scope, rma, modules)
    await db.refresh(rma)
    return rma


async def link_rma_fmea(
    db: AsyncSession,
    rma: RMARecord,
    fmea_ref_id: uuid.UUID,
    scope: RequestScope,
) -> RMARecord:
    user_id = scope.user.user_id
    await db.refresh(rma, with_for_update=True)
    modules, fmea = await _lock_link_sources(
        db, scope, rma.factory_id, rma.product_line_code, fmea_id=fmea_ref_id,
    )
    history = rma_evidence_service.workflow(rma)
    old_value = rma.fmea_ref_id
    if old_value == fmea_ref_id and history.fmea_reference is not None:
        return rma
    if rma.status == "closed":
        raise ValueError("已结案的整改证据须通过受控更正")
    reference = _approved_fmea_reference(fmea)
    history.fmea_reference = reference
    rma.workflow_evidence = history.model_dump(mode="json")
    rma.fmea_ref_id = fmea_ref_id
    await _audit(
        db,
        "rma_records",
        rma.rma_id,
        "LINK_FMEA",
        user_id,
        {"fmea_ref_id": {"before": _jsonable(old_value), "after": _jsonable(fmea_ref_id)},
         "fmea_reference": reference.model_dump(mode="json")},
    )
    await _commit_with_links(db, scope, rma, modules)
    await db.refresh(rma)
    return rma


# ─── Dashboard Enhancement Helpers ───

async def _get_spc_cpks_for_customer(
    db: AsyncSession,
    customer_id: uuid.UUID | None,
    product_line: str | None,
    *, factory_ids: list[uuid.UUID] | None = None, allowed_product_lines: list[str] | None = None,
) -> list[dict]:
    """Return list of {product_line_code, cpk, ppk, last_updated} for the given customer/product line."""
    from app.models.spc import InspectionCharacteristic
    from app.services import spc_service as spc_svc

    product_lines = set()
    if product_line:
        product_lines.add(product_line)
    elif customer_id:
        # Find product lines from this customer's complaints/RMAs
        complaint_result = await db.execute(
            select(CustomerComplaint.product_line_code)
            .where(CustomerComplaint.customer_id == customer_id)
            .distinct()
        )
        for pl in complaint_result.scalars().all():
            if pl:
                product_lines.add(pl)
        rma_result = await db.execute(
            select(RMARecord.product_line_code)
            .where(RMARecord.customer_id == customer_id)
            .distinct()
        )
        for pl in rma_result.scalars().all():
            if pl:
                product_lines.add(pl)

    if not product_lines:
        return []
    if allowed_product_lines is not None:
        product_lines.intersection_update(allowed_product_lines)
    query = select(InspectionCharacteristic).where(InspectionCharacteristic.product_line.in_(product_lines))
    if factory_ids is not None:
        query = query.where(InspectionCharacteristic.factory_id.in_(factory_ids))
    result = await db.execute(query)
    characteristics = result.scalars().all()

    cpks = []
    seen = set()
    for ic in characteristics:
        if ic.product_line in seen:
            continue
        seen.add(ic.product_line)
        try:
            stats = await spc_svc.calculate_capability(db, ic.ic_id)
            cpks.append({
                "product_line_code": ic.product_line,
                "cpk": stats.get("cpk"),
                "ppk": stats.get("ppk"),
                "last_updated": str(ic.updated_at) if ic.updated_at else None,
            })
        except ValueError:
            cpks.append({
                "product_line_code": ic.product_line,
                "cpk": None,
                "ppk": None,
                "last_updated": str(ic.updated_at) if ic.updated_at else None,
            })
    return cpks


async def _get_warranty_total(
    db: AsyncSession,
    customer_id: uuid.UUID | None,
    product_line: str | None,
    date_from: date,
    date_to: date,
    *, factory_ids: list[uuid.UUID] | None = None, allowed_product_lines: list[str] | None = None,
) -> float:
    query = select(func.coalesce(func.sum(WarrantyRecord.amount), 0.0)).where(
        WarrantyRecord.claim_date >= date_from,
        WarrantyRecord.claim_date <= date_to,
    )
    if customer_id:
        query = query.where(WarrantyRecord.customer_id == customer_id)
    if product_line:
        query = query.where(WarrantyRecord.product_line_code == product_line)
    if factory_ids is not None:
        query = query.where(WarrantyRecord.factory_id.in_(factory_ids))
    if allowed_product_lines is not None:
        query = query.where(WarrantyRecord.product_line_code.in_(allowed_product_lines))
    result = await db.execute(query)
    return result.scalar_one()


async def _get_customer_audit_summary(
    db: AsyncSession,
    customer_id: uuid.UUID | None,
    product_line: str | None,
    date_from: date,
    date_to: date,
    *, factory_ids: list[uuid.UUID] | None = None, allowed_product_lines: list[str] | None = None,
) -> dict:
    from app.models.audit_finding import AuditFinding
    from app.models.audit_plan import AuditPlan

    query = (
        select(AuditPlan)
        .where(AuditPlan.audit_category == "customer")
        .where(AuditPlan.planned_date >= date_from)
        .where(AuditPlan.planned_date <= date_to)
    )
    if customer_id:
        target = await db.get(Customer, customer_id)
        if target:
            query = query.where(AuditPlan.customer_name == target.name)
    if product_line:
        query = query.where(AuditPlan.product_line_code == product_line)
    if factory_ids is not None:
        query = query.where(AuditPlan.factory_id.in_(factory_ids))
    if allowed_product_lines is not None:
        query = query.where(AuditPlan.product_line_code.in_(allowed_product_lines))

    result = await db.execute(query)
    plans = result.scalars().all()
    completed = [p for p in plans if p.status == "completed"]

    finding_count = 0
    if completed:
        plan_ids = [p.audit_id for p in completed]
        finding_result = await db.execute(
            select(func.count()).select_from(AuditFinding).where(AuditFinding.audit_id.in_(plan_ids))
        )
        finding_count = finding_result.scalar_one()

    return {
        "completed_count": len(completed),
        "finding_count": finding_count,
        "last_audit_date": str(max(p.planned_date for p in completed)) if completed else None,
    }


async def dashboard(
    db: AsyncSession,
    product_line: str | None = None,
    customer_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    shipment_qty: int | None = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_product_lines: list[str] | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> dict:
    window_start, window_end = _normalize_window(date_from, date_to)
    factory_ids = [factory_id] if factory_id is not None else allowed_factory_ids
    complaint_conditions = []
    rma_conditions = []
    if product_line:
        complaint_conditions.append(CustomerComplaint.product_line_code == product_line)
        rma_conditions.append(RMARecord.product_line_code == product_line)
    if customer_id:
        complaint_conditions.append(CustomerComplaint.customer_id == customer_id)
        rma_conditions.append(RMARecord.customer_id == customer_id)
    if factory_id is not None:
        complaint_conditions.append(CustomerComplaint.factory_id == factory_id)
        rma_conditions.append(RMARecord.factory_id == factory_id)
    elif allowed_factory_ids is not None:
        complaint_conditions.append(CustomerComplaint.factory_id.in_(allowed_factory_ids))
        rma_conditions.append(RMARecord.factory_id.in_(allowed_factory_ids))
    if allowed_product_lines is not None:
        complaint_conditions.append(CustomerComplaint.product_line_code.in_(allowed_product_lines))
        rma_conditions.append(RMARecord.product_line_code.in_(allowed_product_lines))
    complaint_conditions.append(CustomerComplaint.received_date >= window_start)
    complaint_conditions.append(CustomerComplaint.received_date <= window_end)
    rma_conditions.append(RMARecord.received_date >= window_start)
    rma_conditions.append(RMARecord.received_date <= window_end)

    complaints_result = await db.execute(select(CustomerComplaint).where(*complaint_conditions))
    rma_result = await db.execute(select(RMARecord).where(*rma_conditions))
    complaints = list(complaints_result.scalars().all())
    rma_records = list(rma_result.scalars().all())

    complaints_by_status = {status.value: 0 for status in ComplaintStatus}
    complaints_by_severity = {"致命": 0, "严重": 0, "一般": 0, "轻微": 0}
    rma_by_status = {status.value: 0 for status in RMAStatus}
    rma_by_responsibility = {
        "supplier": 0,
        "internal": 0,
        "transport": 0,
        "customer_misuse": 0,
        "unknown": 0,
    }
    trend_map: dict[str, dict] = {}

    for complaint in complaints:
        complaints_by_status[complaint.status] = complaints_by_status.get(complaint.status, 0) + 1
        complaints_by_severity[complaint.severity] = (
            complaints_by_severity.get(complaint.severity, 0) + 1
        )
        key = complaint.received_date.strftime("%Y-%m")
        trend_map.setdefault(key, {"period": key, "complaints": 0, "rma": 0, "rma_qty": 0})
        trend_map[key]["complaints"] += 1

    for rma in rma_records:
        rma_by_status[rma.status] = rma_by_status.get(rma.status, 0) + 1
        responsibility = rma.responsibility or "unknown"
        rma_by_responsibility[responsibility] = rma_by_responsibility.get(responsibility, 0) + 1
        if rma.received_date:
            key = rma.received_date.strftime("%Y-%m")
            trend_map.setdefault(key, {"period": key, "complaints": 0, "rma": 0, "rma_qty": 0})
            trend_map[key]["rma"] += 1
            trend_map[key]["rma_qty"] += rma.return_qty or 0

    open_complaint_count = sum(
        1
        for complaint in complaints
        if complaint.status
        in {
            ComplaintStatus.OPEN.value,
            ComplaintStatus.INVESTIGATING.value,
            ComplaintStatus.RESPONDED.value,
        }
    )
    overdue_count = sum(
        1 for complaint in complaints if complaint_is_overdue(complaint.status, complaint.due_date)
    )
    impact_qty = sum(complaint.impact_qty or 0 for complaint in complaints)

    customer_conditions = []
    if customer_id:
        customer_conditions.append(Customer.customer_id == customer_id)
    if factory_id is not None:
        customer_conditions.append(Customer.factory_id == factory_id)
    elif allowed_factory_ids is not None:
        customer_conditions.append(Customer.factory_id.in_(allowed_factory_ids))
    customers_result = await db.execute(
        select(Customer).where(*customer_conditions).order_by(Customer.name)
    )
    customers = list(customers_result.scalars().all())
    customer_summaries = [
        await customer_summary(
            db,
            customer.customer_id,
            product_line=product_line,
            date_from=window_start,
            date_to=window_end,
            shipment_qty=shipment_qty if customer_id else None,
            allowed_product_lines=allowed_product_lines,
        )
        for customer in customers
    ]

    # Calculate avg satisfaction properly via aggregation
    if customer_id:
        target = next(iter(customers), None)
        avg_satisfaction = target.satisfaction_score if target and target.satisfaction_score is not None else None
    else:
        sat_result = await db.execute(
            select(func.avg(Customer.satisfaction_score)).where(Customer.satisfaction_score.isnot(None), *customer_conditions)
        )
        avg_satisfaction = sat_result.scalar()

    return {
        "kpi": {
            "complaint_count": len(complaints),
            "open_complaint_count": open_complaint_count,
            "overdue_count": overdue_count,
            "rma_count": len(rma_records),
            "return_qty": sum(rma.return_qty or 0 for rma in rma_records),
            "independent_rma_qty": sum(summary["independent_rma_qty"] for summary in customer_summaries),
            "impact_qty": impact_qty,
        },
        "customers": customer_summaries,
        "trend": [trend_map[key] for key in sorted(trend_map)],
        "complaints_by_status": complaints_by_status,
        "complaints_by_severity": complaints_by_severity,
        "rma_by_status": rma_by_status,
        "rma_by_responsibility": rma_by_responsibility,
        # Enhanced fields
        "spc_cpks": await _get_spc_cpks_for_customer(
            db, customer_id, product_line, factory_ids=factory_ids, allowed_product_lines=allowed_product_lines,
        ),
        "warranty_total": await _get_warranty_total(
            db, customer_id, product_line, window_start, window_end, factory_ids=factory_ids, allowed_product_lines=allowed_product_lines,
        ),
        "avg_satisfaction": avg_satisfaction,
        "audit_summary": await _get_customer_audit_summary(
            db, customer_id, product_line, window_start, window_end, factory_ids=factory_ids, allowed_product_lines=allowed_product_lines,
        ),
    }


async def get_complaints_by_supplier(
    db: AsyncSession, supplier_id: uuid.UUID, *, scope: RequestScope, page: int, page_size: int,
) -> list[dict]:
    # Supplier master data is factory-scoped. Do not disclose whether an
    # out-of-scope supplier exists, even when it has no complaints.
    supplier = select(Supplier.factory_id).where(Supplier.supplier_id == supplier_id)
    accessible = scope.factory_scope.accessible_factory_ids
    if accessible is not None:
        supplier = supplier.where(Supplier.factory_id.in_(accessible))
    if scope.effective_factory_id is not None:
        supplier = supplier.where(Supplier.factory_id == scope.effective_factory_id)
    factory_id = await db.scalar(supplier)
    if factory_id is None:
        raise HTTPException(404, "供应商不存在")

    # Historical links can point to a supplier in another factory. Match
    # both keys and apply the live line grants before ordering and paging.
    query = apply_scope_filter(
        select(CustomerComplaint).where(
            CustomerComplaint.supplier_id == supplier_id, CustomerComplaint.factory_id == factory_id,
        ),
        CustomerComplaint, Module.CUSTOMER_QUALITY, scope.factory_scope, scope.effective_factory_id,
        scope.pl_scope, scope.user, db,
    )
    result = await db.execute(query.order_by(
        CustomerComplaint.created_at.desc(), CustomerComplaint.complaint_id.desc(),
    ).offset((page - 1) * page_size).limit(page_size))
    return [
        {
            "complaint_id": str(c.complaint_id),
            "complaint_no": c.complaint_no,
            "severity": c.severity,
            "status": c.status,
            "defect_desc": c.defect_desc,
        }
        for c in result.scalars().all()
    ]


# ─── Shipment Records CRUD ───

def _shipment_query(db: AsyncSession, customer: Customer, scope: RequestScope):
    # A historical row inconsistent with its parent or line is never a valid target.
    valid_line = select(ProductLine.code).where(
        ProductLine.code == ShipmentRecord.product_line_code, ProductLine.factory_id == customer.factory_id,
    ).exists()
    return apply_scope_filter(
        select(ShipmentRecord).where(
            ShipmentRecord.customer_id == customer.customer_id, ShipmentRecord.factory_id == customer.factory_id,
            or_(ShipmentRecord.product_line_code.is_(None), valid_line),
        ),
        ShipmentRecord, Module.CUSTOMER_QUALITY, scope.factory_scope, scope.effective_factory_id,
        scope.pl_scope, scope.user, db,
    )


async def list_shipments(db, customer, page, page_size, *, scope):
    query = _shipment_query(db, customer, scope)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    items = await db.scalars(query.order_by(ShipmentRecord.shipment_date.desc(), ShipmentRecord.shipment_id)
                             .offset((page - 1) * page_size).limit(page_size))
    return items.all(), total


async def _locked_shipment(db, customer, shipment_id, scope):
    query = _shipment_query(db, customer, scope).where(ShipmentRecord.shipment_id == shipment_id)
    shipment = await db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if shipment is None:
        raise HTTPException(404, "发运记录不存在")
    return shipment


async def _require_shipment_line(db, scope, customer, code):
    check_product_line_access(code, scope)
    if not code or not await db.scalar(select(ProductLine.code).where(
        ProductLine.code == code, ProductLine.factory_id == customer.factory_id, ProductLine.is_active.is_(True),
    ).with_for_update(read=True)):
        raise HTTPException(400, "请选择客户所属工厂的有效产品线")


async def _commit_shipment(db, shipment, scope, action, changes=None):
    db.add(AuditLog(
        table_name="shipment_records", record_id=shipment.shipment_id, action=action, changed_fields=changes,
        operated_by=scope.user.user_id, factory_id=shipment.factory_id,
    ))
    if action != "DELETE":
        await db.flush()
        await db.refresh(shipment)
    await db.commit()


async def create_shipment(db, customer, req: ShipmentRecordCreate, *, scope):
    await _require_shipment_line(db, scope, customer, req.product_line_code)
    shipment = ShipmentRecord(
        shipment_id=uuid.uuid4(), customer_id=customer.customer_id, factory_id=customer.factory_id,
        created_by=scope.user.user_id, **req.model_dump(),
    )
    db.add(shipment)
    await _commit_shipment(db, shipment, scope, "CREATE", req.model_dump(mode="json"))
    return shipment


async def update_shipment(db, customer, shipment_id, req: ShipmentRecordUpdate, *, scope):
    shipment = await _locked_shipment(db, customer, shipment_id, scope)
    updates = req.model_dump(exclude_unset=True)
    if "product_line_code" in updates:
        await _require_shipment_line(db, scope, customer, req.product_line_code)
    if any(updates[key] is None for key in ("quantity", "shipment_date") if key in updates):
        raise HTTPException(400, "发运日期和数量不能为空")
    for key, value in updates.items():
        setattr(shipment, key, value)
    await _commit_shipment(db, shipment, scope, "UPDATE", req.model_dump(mode="json", exclude_unset=True))
    return shipment


async def delete_shipment(db, customer, shipment_id, *, scope):
    shipment = await _locked_shipment(db, customer, shipment_id, scope)
    await db.delete(shipment)
    await _commit_shipment(db, shipment, scope, "DELETE")


# ─── PPM 发运量查询 ───

async def _get_shipment_qty_for_window(
    db: AsyncSession, customer_id: uuid.UUID | None, product_line_code: str | None, date_from: date, date_to: date,
    *, factory_id: uuid.UUID | None = None, allowed_product_lines: list[str] | None = None,
) -> int | None:
    query = select(func.coalesce(func.sum(ShipmentRecord.quantity), 0)).where(
        ShipmentRecord.shipment_date >= date_from,
        ShipmentRecord.shipment_date <= date_to,
    )
    if customer_id:
        query = query.where(ShipmentRecord.customer_id == customer_id)
    if product_line_code:
        query = query.where(ShipmentRecord.product_line_code == product_line_code)
    if factory_id is not None:
        query = query.where(ShipmentRecord.factory_id == factory_id)
    if allowed_product_lines is not None:
        query = query.where(ShipmentRecord.product_line_code.in_(allowed_product_lines))
    result = await db.execute(query)
    total = result.scalar_one()
    return total if total > 0 else None

# ─── SCAR creation from complaint / RMA ───

async def create_scar_from_complaint(
    db: AsyncSession,
    complaint_id: uuid.UUID,
    req_data: dict,
    scope: RequestScope,
):
    complaint = await _ensure_complaint(db, complaint_id)
    await db.refresh(complaint, with_for_update=True)
    if not complaint.supplier_responsibility:
        raise ValueError("该客诉未判定为供应商责任，无法创建 SCAR")
    supplier_id = _resolve_responsible_supplier(complaint, req_data.get("supplier_id"))
    scar = await _reuse_or_stage_scar(db, complaint, supplier_id, req_data, scope)
    await db.commit()
    return scar


async def create_scar_from_rma(
    db: AsyncSession,
    rma_id: uuid.UUID,
    req_data: dict,
    scope: RequestScope,
):
    user_id = scope.user.user_id
    rma = await db.get(RMARecord, rma_id)
    if not rma:
        raise ValueError("RMA 不存在")
    linked_id = rma.complaint_id
    complaint = await _ensure_complaint(db, linked_id) if linked_id else None
    if complaint is not None:
        await db.refresh(complaint, with_for_update=True)
    await db.refresh(rma, with_for_update=True)
    if linked_id != rma.complaint_id:
        raise ValueError("退货已变更客诉关联，请刷新后重新核对范围")
    if rma.responsibility != "supplier":
        raise ValueError('该 RMA 责任判定不是"供应商"，无法创建 SCAR')
    if complaint is not None:
        _validate_rma_complaint_link(
            rma.customer_id, rma.product_line_code, complaint, factory_id=rma.factory_id,
            product_id=rma.product_id, batch_no=rma.batch_no, serial_number=rma.serial_number,
        )
    supplier_id = _resolve_responsible_supplier(complaint, req_data.get("supplier_id"))
    source = complaint if complaint is not None and complaint.supplier_responsibility else rma
    if rma.scar_ref_id is not None and source.scar_ref_id not in {None, rma.scar_ref_id}:
        raise ValueError("客诉与退货已有关联不同的整改单，须复核已有证据")
    if rma.scar_ref_id is not None and source.scar_ref_id is None:
        raise ValueError("已有退货整改单，须先复核与客诉的现有关系")
    scar = await _reuse_or_stage_scar(db, source, supplier_id, req_data, scope)
    if source is not rma and rma.scar_ref_id is None:
        _record_scar_link(db, rma, scar, user_id, "LINK_SCAR")
    await db.commit()
    return scar


def _resolve_responsible_supplier(complaint: CustomerComplaint | None, requested: uuid.UUID | None) -> uuid.UUID:
    complaint_supplier = complaint.supplier_id if complaint else None
    if complaint_supplier and requested and requested != complaint_supplier:
        raise ValueError("已有责任供应商与提交对象不一致")
    supplier_id = complaint_supplier or requested
    if not supplier_id:
        raise ValueError("缺少责任供应商信息")
    return supplier_id


def _record_scar_link(db, source, scar, user_id, action):
    is_complaint = isinstance(source, CustomerComplaint)
    source.scar_ref_id = scar.scar_id
    db.add(AuditLog(
        table_name=source.__tablename__, record_id=source.complaint_id if is_complaint else source.rma_id,
        action=action, changed_fields={"scar_id": str(scar.scar_id), "scar_no": scar.scar_no},
        operated_by=user_id, factory_id=source.factory_id,
    ))


async def _reuse_or_stage_scar(db, source, supplier_id, req_data, scope: RequestScope):
    user_id = scope.user.user_id
    await require_link_access(db, scope, source.factory_id, source.product_line_code, [Module.SCAR])
    is_complaint = isinstance(source, CustomerComplaint)
    source_type = "complaint" if is_complaint else "rma"
    source_id = source.complaint_id if is_complaint else source.rma_id
    if source.scar_ref_id is not None:
        existing = await db.get(SupplierSCAR, source.scar_ref_id, with_for_update=True, populate_existing=True)
        await scar_service.require_scar_target(
            db, scope, user_id, supplier_id, source.factory_id, source.product_line_code,
        )
        if existing is None or (existing.factory_id, existing.product_line_code, existing.supplier_id) != (
            source.factory_id, source.product_line_code, supplier_id,
        ):
            raise ValueError("已有整改单与本次确认的供应商和工厂范围不符")
        return existing
    history = complaint_evidence_service.workflow(source) if is_complaint else rma_evidence_service.workflow(source)
    revision = history.intake.product_revision if is_complaint else history.product_revision
    description = source.defect_desc if is_complaint else source.defect_type
    scar = await scar_service._create_scar_without_commit(
        db, scope=scope, supplier_id=supplier_id, source_type=source_type, source_id=source_id,
        description=req_data.get("description") or description, requested_action=req_data.get("requested_action"),
        due_date=req_data.get("due_date"), issued_by=user_id, product_line_code=source.product_line_code,
        factory_id=source.factory_id,
    )
    scar.status = "draft"
    scar.issued_by = None
    scar.issued_date = None
    scar.issuance_history = SCARIssuanceHistory(
        drafted_by=user_id, draft=SCARDraftFacts(
            part_no=source.product_id, part_revision=revision, lot_numbers=[source.batch_no] if source.batch_no else [],
        ),
    ).model_dump(mode="json")
    _record_scar_link(db, source, scar, user_id, "CREATE_SCAR")
    await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
    await enqueue_embedding(
        db, source_type, source_id, source.product_line_code, source.factory_id,
    )
    return scar
