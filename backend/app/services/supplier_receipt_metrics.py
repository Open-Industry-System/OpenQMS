from collections import Counter, defaultdict
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent


async def receipt_records(db: AsyncSession, *filters, budget=None) -> list[dict]:
    scope = [*filters, IqcInspection.parent_inspection_id.is_(None), IqcInspection.re_inspection.is_not(True)]
    query = select(
        IqcInspection.inspection_id, IqcInspection.inspection_no, IqcInspection.supplier_id,
        IqcInspection.part_no, IqcInspection.lot_no, IqcInspection.inspection_date,
        IqcInspection.lot_qty, IqcInspection.sample_qty, IqcInspection.defect_qty,
        IqcInspection.status, IqcInspection.inspection_result,
    ).where(*scope).order_by(IqcInspection.inspection_date, IqcInspection.inspection_id)
    records = await budget.fetch(db, query) if budget else (await db.execute(query)).all()
    amendments = set(await db.scalars(select(IqcInventoryEvent.inspection_id).where(
        IqcInventoryEvent.inspection_id.in_(
            [row.inspection_id for row in records] if budget else select(IqcInspection.inspection_id).where(*scope)
        ),
        IqcInventoryEvent.kind == "amendment",
    ).distinct())) if records else set()
    results = []
    for record in records:
        decision = "rejected" if record.inspection_result == "reject" else record.inspection_result
        outcome = decision if (
            record.status in {"judged", "closed", "completed"} and decision in {"accepted", "rejected", "concession"}
        ) else "pending"
        received = record.lot_qty if record.lot_qty and record.lot_qty > 0 else None
        sample, defects = record.sample_qty, record.defect_qty
        known_sample = (
            record.inspection_id not in amendments and outcome != "pending"
            and sample is not None and sample > 0 and (received is None or sample <= received)
            and defects is not None and 0 <= defects <= sample
        )
        confirmed = known_sample and sample == received
        results.append({
            "source_inspection_id": record.inspection_id, "inspection_no": record.inspection_no,
            "supplier_id": record.supplier_id, "part_no": record.part_no, "lot_no": record.lot_no,
            "inspection_date": record.inspection_date, "received_quantity": received,
            "sample_qty": sample if known_sample else None, "sample_defect_quantity": defects if known_sample else None,
            "confirmed_defect_quantity": defects if confirmed else None,
            "sample_defect_rate": defects / sample if known_sample else None, "outcome": outcome,
            "amended": record.inspection_id in amendments,
        })
    return results


def summarize_receipts(records: list[dict]) -> dict:
    outcomes = Counter(record["outcome"] for record in records)
    received = sum(record["received_quantity"] or 0 for record in records)
    sample_qty = sum(record["sample_qty"] or 0 for record in records)
    sampled_defects = sum(record["sample_defect_quantity"] or 0 for record in records)
    all_confirmed = bool(received) and all(record["confirmed_defect_quantity"] is not None for record in records)
    confirmed = sum(record["confirmed_defect_quantity"] for record in records) if all_confirmed else None
    judged_count = len(records) - outcomes["pending"]
    return {
        "ppm": confirmed / received * 1_000_000 if confirmed is not None else None,
        "received_qty": received or None,
        "confirmed_nonconforming_qty": confirmed,
        "sample_qty": sample_qty or None,
        "sample_nonconformance_rate": sampled_defects / sample_qty if sample_qty else None,
        "batch_outcomes": {outcome: outcomes[outcome] for outcome in ("accepted", "rejected", "concession", "pending")},
        "batch_acceptance_rate": outcomes["accepted"] / judged_count if judged_count else None,
        "total_inspections": judged_count,
        "accepted_count": outcomes["accepted"],
    }


def by_month(records: list[dict]) -> dict[str, dict]:
    groups = defaultdict(list)
    for row in records:
        day: date = row["inspection_date"]
        groups[day.strftime("%Y-%m")].append(row)
    return {month: summarize_receipts(rows) for month, rows in sorted(groups.items())}


def by_supplier(records: list[dict]) -> dict[UUID, list[dict]]:
    groups = defaultdict(list)
    for row in records:
        groups[row["supplier_id"]].append(row)
    return groups
