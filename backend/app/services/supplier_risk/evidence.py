"""Collect dated and scoped risk evidence from the supplier's source records."""

from datetime import date, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.customer_quality import CustomerComplaint
from app.models.erp import ERPConnection, ERPSupplier, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier
from app.services.supplier_delivery_metrics import delivery_records, summarize_delivery
from app.services.supplier_receipt_metrics import receipt_records


async def collect(
    db: AsyncSession, supplier: Supplier, line: str | None, *, part: str | None, end: date, start: date | None,
) -> dict:
    start = start or end - timedelta(days=179)
    source_scope = [
        IqcInspection.supplier_id == supplier.supplier_id, IqcInspection.factory_id == supplier.factory_id,
        IqcInspection.inspection_date.between(start, end),
    ]
    if part:
        source_scope.append(IqcInspection.part_no == part)
    unassigned = await db.scalar(select(func.count()).select_from(IqcInspection).where(
        *source_scope, IqcInspection.product_line_code.is_(None),
        IqcInspection.parent_inspection_id.is_(None), IqcInspection.re_inspection.is_not(True),
    )) if line else 0
    receipts = await receipt_records(db, *source_scope, *(
        (IqcInspection.product_line_code == line,) if line else ()
    ), or_(IqcInspection.lot_qty != 0, IqcInspection.lot_qty.is_(None)))
    delivery = await _delivery(db, supplier, line, part, start, end)
    disruptions = await _disruptions(db, supplier, line, start, end)
    return {
        "start": start, "end": end, "receipts": receipts, "delivery": delivery, "disruptions": disruptions,
        "unassigned_receipt_count": unassigned or 0,
    }


async def _delivery(db: AsyncSession, supplier: Supplier, line: str | None, part: str | None, start: date, end: date) -> dict:
    sid, factory = supplier.supplier_id, supplier.factory_id
    adapters = select(ERPConnection.connection_id).join(ERPSupplier, ERPConnection.connection_id == ERPSupplier.connection_id).where(
        ERPConnection.factory_id == factory, ERPConnection.is_active.is_(True), ERPSupplier.factory_id == factory,
        ERPSupplier.openqms_supplier_id == sid,
        ERPConnection.product_line_code.is_not_distinct_from(supplier.product_scope),
        or_(ERPSupplier.product_line_code.is_(None), ERPSupplier.product_line_code == ERPConnection.product_line_code),
    )
    if line:
        adapters = adapters.where(
            or_(ERPConnection.product_line_code == line, ERPConnection.product_line_code.is_(None)),
            or_(ERPSupplier.product_line_code == line, ERPSupplier.product_line_code.is_(None)),
        )
    connections = set(await db.scalars(adapters))
    if not connections:
        return {"status": "unavailable", "source": "erp", "on_time_rate": None}
    sync_rows = await db.scalars(select(ERPSyncJob).where(
        ERPSyncJob.connection_id.in_(connections), ERPSyncJob.factory_id == factory,
        ERPSyncJob.data_type == "purchase_orders",
    ).distinct(ERPSyncJob.connection_id).order_by(
        ERPSyncJob.connection_id, ERPSyncJob.created_at.desc(), ERPSyncJob.job_id,
    ))
    covered = {job.connection_id for job in sync_rows if (
        job.status == "completed" and job.checkpoint and job.checkpoint.date() >= end
    )}
    if covered != connections:
        return {"status": "partial", "source": "erp", "on_time_rate": None}
    records = (await delivery_records(db, select(Supplier.supplier_id).where(
        Supplier.supplier_id == sid,
    ), start, end, lines=[line] if line else None, part_no=part)).get(sid, [])
    numbers = summarize_delivery(records)
    status = "no_activity" if not numbers["due_lines"] else ("available" if numbers["delivery_rate"] is not None else "partial")
    return {
        "status": status, "source": "erp", "on_time_rate": numbers["delivery_rate"],
        "on_time_lines": numbers["on_time_lines"], "due_lines": numbers["due_lines"],
        "source_ids": [str(item["source_po_id"]) for item in records],
        "source_numbers": [f'{item["po_number"]}/{item["line_number"]}' for item in records],
    }


async def _disruptions(db: AsyncSession, supplier: Supplier, line: str | None, start: date, end: date) -> list[dict]:
    query = select(CustomerComplaint).where(
        CustomerComplaint.supplier_id == supplier.supplier_id, CustomerComplaint.factory_id == supplier.factory_id,
        CustomerComplaint.occurred_date.between(start, end), CustomerComplaint.batch_no.is_not(None),
    )
    if line:
        query = query.where(CustomerComplaint.product_line_code == line)
    complaints = list(await db.scalars(query))
    if not complaints:
        return []
    # A reported production disruption carries the complaint and every explicitly linked incoming lot.
    grouped = {}
    for complaint in complaints:
        description = (complaint.defect_desc or "").casefold()
        if not any(word in description for word in ("停线", "停运", "待检停工", "line stop", "disruption")):
            continue
        linked = await db.scalars(select(IqcInspection.inspection_id).where(
            IqcInspection.linked_customer_complaint_id == complaint.complaint_id,
            IqcInspection.supplier_id == supplier.supplier_id, IqcInspection.factory_id == supplier.factory_id,
            IqcInspection.product_line_code == complaint.product_line_code,
            IqcInspection.lot_no == complaint.batch_no, IqcInspection.inspection_date.between(start, end),
        ))
        item = grouped.setdefault((complaint.product_line_code, complaint.batch_no), {
            "lot_no": complaint.batch_no, "source_ids": [], "counts_toward_risk": False,
        })
        item["source_ids"].extend([str(complaint.complaint_id), *[str(insp_id) for insp_id in linked]])
        item["counts_toward_risk"] |= complaint.supplier_responsibility is True
    return list(grouped.values())
