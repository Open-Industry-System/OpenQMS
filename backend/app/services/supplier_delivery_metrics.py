from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier
from app.models.supplier import Supplier


def _quantity(value) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result >= 0 else None


def _time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _within(received: datetime, deadline: datetime | None, due_date: date) -> bool | None:
    if deadline is None:
        return received.date() <= due_date
    if (deadline.utcoffset() is None) != (received.utcoffset() is None):
        return None
    return received <= deadline


def _judgment(line, detail: dict) -> tuple[bool | None, str | None]:
    required = _quantity(line.quantity)
    if not required:
        return None, None
    deadline = _time(detail.get("due_at"))
    if "due_at" in detail and deadline is None:
        return None, None
    if "receipts" in detail:
        receipts = detail["receipts"]
        if not isinstance(receipts, list):
            return None, None
        valid = []
        seen = set()
        for entry in receipts:
            if not isinstance(entry, dict):
                return None, None
            identifier = entry.get("receipt_id")
            if isinstance(identifier, str) and identifier:
                if identifier in seen:
                    continue
                seen.add(identifier)
            timestamp, quantity = _time(entry.get("received_at")), _quantity(entry.get("quantity"))
            included = _within(timestamp, deadline, line.delivery_date) if timestamp else None
            if quantity is None or included is None:
                return None, None
            valid.append((timestamp, quantity, included))
        if len({timestamp.utcoffset() is None for timestamp, _, _ in valid}) > 1:
            return None, None
        total = Decimal(0)
        for timestamp, quantity, included in sorted(valid, key=lambda receipt: receipt[0]):
            total += quantity
            if total >= required:
                return included, timestamp.isoformat()
        return False, None
    total = _quantity(line.received_quantity)
    if total is None:
        return None, None
    if total < required:
        return False, None
    if "received_at" in detail:
        timestamp = _time(detail["received_at"])
        return (_within(timestamp, deadline, line.delivery_date), timestamp.isoformat()) if timestamp else (None, None)
    if line.actual_delivery_date is None or deadline is not None and line.actual_delivery_date == deadline.date():
        return None, None
    return line.actual_delivery_date <= line.delivery_date, line.actual_delivery_date.isoformat()


async def delivery_records(
    db: AsyncSession, visible_suppliers, start: date, end: date, *,
    lines: list[str] | None = None, part_no: str | None = None, budget=None,
) -> dict[UUID, list[dict]]:
    query = select(
        ERPSupplier.openqms_supplier_id, ERPPurchaseOrder.po_id, ERPPurchaseOrder.po_number, ERPPurchaseOrder.line_number,
        ERPPurchaseOrder.delivery_date, ERPPurchaseOrder.actual_delivery_date, ERPPurchaseOrder.received_quantity,
        ERPPurchaseOrder.quantity, ERPPurchaseOrder.status, ERPPurchaseOrder.erp_raw_data,
    ).select_from(ERPPurchaseOrder).join(ERPConnection, and_(
        ERPConnection.connection_id == ERPPurchaseOrder.connection_id,
        ERPConnection.factory_id == ERPPurchaseOrder.factory_id,
        or_(ERPConnection.product_line_code.is_(None), ERPConnection.product_line_code == ERPPurchaseOrder.product_line_code),
    )).join(ERPSupplier, and_(
        ERPSupplier.connection_id == ERPConnection.connection_id,
        ERPSupplier.supplier_code == ERPPurchaseOrder.supplier_code,
        ERPSupplier.factory_id == ERPPurchaseOrder.factory_id,
        or_(ERPSupplier.product_line_code.is_(None), ERPSupplier.product_line_code == ERPPurchaseOrder.product_line_code),
    )).join(Supplier, and_(
        Supplier.supplier_id == ERPSupplier.openqms_supplier_id, Supplier.factory_id == ERPPurchaseOrder.factory_id,
        Supplier.product_scope.is_not_distinct_from(ERPConnection.product_line_code),
        or_(ERPSupplier.product_line_code.is_(None), ERPSupplier.product_line_code == ERPConnection.product_line_code),
    )).where(
        ERPSupplier.openqms_supplier_id.in_(visible_suppliers), ERPPurchaseOrder.status != "draft",
        ERPPurchaseOrder.delivery_date.between(start, min(end, date.today())),
    ).order_by(ERPPurchaseOrder.delivery_date, ERPPurchaseOrder.po_id)
    if lines is not None:
        query = query.where(ERPPurchaseOrder.product_line_code.in_(lines))
    if part_no:
        query = query.where(ERPPurchaseOrder.material_code == part_no)
    records = defaultdict(list)
    rows = await budget.fetch(db, query) if budget else await db.execute(query)
    for row in rows:
        detail = row.erp_raw_data if isinstance(row.erp_raw_data, dict) else {}
        cancelled = row.status == "cancelled" and detail.get("cancellation_approved") is True
        on_time, full_at = (None, None) if cancelled else _judgment(row, detail)
        records[row.openqms_supplier_id].append({
            "source_po_id": row.po_id, "po_number": row.po_number, "line_number": row.line_number,
            "due_date": row.delivery_date, "actual_delivery_date": row.actual_delivery_date,
            "due_at": detail.get("due_at") or row.delivery_date.isoformat(), "full_received_at": full_at,
            "required_quantity": row.quantity, "received_quantity": row.received_quantity,
            "status": "cancelled_approved" if cancelled else "pending_evidence" if on_time is None else "on_time" if on_time else "late",
        })
    return records


def summarize_delivery(records: list[dict]) -> dict:
    due = [row for row in records if row["status"] != "cancelled_approved"]
    on_time = sum(row["status"] == "on_time" for row in due)
    complete = bool(due) and all(row["status"] != "pending_evidence" for row in due)
    return {
        "due_lines": len(due),
        "on_time_lines": on_time if complete else None,
        "delivery_rate": on_time / len(due) if complete else None,
    }
