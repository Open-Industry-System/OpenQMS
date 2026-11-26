"""Main service: evaluate supplier risk, handle alerts, create SCAR/CAPA from alerts."""
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.supplier_risk_capa_input import SupplierRiskCapaInput
from app.services.supplier_risk.config import get_effective_configs, get_effective_configs_batch
from app.services.supplier_risk.exceptions import SupplierRiskConfigurationError
from app.services.supplier_risk.rule_engine import (
    SupplierRiskInput,
    capa_incident_sort_key,
    run_all_rules,
)
from app.services.supplier_risk.scorer import calculate_risk_score

CAPA_INPUT_WINDOW_DAYS = 90


def _as_utc(dt: datetime) -> datetime:
    """Normalize datetimes for window comparisons (treat naive as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def evaluate_supplier_risk_in_tx(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    product_line_code: Optional[str] = None,
    *,
    force_update: bool = False,
    trigger_input: Optional[SupplierRiskCapaInput] = None,
    preloaded: Optional[dict] = None,
):
    """In-transaction core: no commit. Shared by the consumer and confirm.

    Serializes all writers for the same supplier via a **supplier-level**
    transaction-scoped advisory lock (key ignores product_line_code) so that:
    - PL-scoped worker/confirm (supplier:PL-A)
    - daily rollup evaluate_all_suppliers(product_line_code=None) (supplier:)
    cannot race and overwrite each other's daily alert.

    ``preloaded`` optional dict may include inspections/scars/evaluations/
    certifications/configs/supplier to avoid N+1 in batch paths.

    CAPA inputs are **always** re-queried under the lock (``preloaded`` cannot
    supply them). Batch load happens before the lock; reusing that snapshot
    would let a waiting rollup overwrite a fresher worker/confirm result.
    """
    from sqlalchemy import text as sa_text

    # Coarse supplier-level lock first (shared by all PL and rollup writers).
    await db.execute(
        sa_text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"supplier-risk:{supplier_id}"},
    )

    pre = preloaded or {}
    supplier = pre.get("supplier") or await db.get(Supplier, supplier_id)
    if not supplier:
        raise ValueError("Supplier does not exist")

    configs = pre.get("configs")
    if configs is None:
        configs = await get_effective_configs(db, product_line_code, supplier_id)
    if not configs:
        raise ValueError("No valid risk rule configuration")

    inspections = pre.get("inspections")
    if inspections is None:
        inspections = await _gather_inspections(db, supplier_id, product_line_code)
    scars = pre.get("scars")
    if scars is None:
        scars = await _gather_scars(db, supplier_id, product_line_code)
    evaluations = pre.get("evaluations")
    if evaluations is None:
        evaluations = await _gather_evaluations(db, supplier_id)
    certifications = pre.get("certifications")
    if certifications is None:
        certifications = await _gather_certifications(db, supplier_id)
    # Always under lock — never trust a pre-lock CAPA snapshot.
    incidents = await _gather_capa_inputs(db, supplier_id, product_line_code)

    # inject trigger_input explicitly (bypasses the status restriction but must still be inside the 90-day window)
    if trigger_input is not None:
        incidents = [i for i in incidents if i.input_id != trigger_input.input_id]
        cutoff = datetime.now(timezone.utc) - timedelta(days=CAPA_INPUT_WINDOW_DAYS)
        if trigger_input.created_at is not None and _as_utc(trigger_input.created_at) >= cutoff:
            incidents.append(trigger_input)
        # inject breaks gather's created_at DESC order; re-sort so the R11 tie-break is deterministic
        incidents = sorted(incidents, key=capa_incident_sort_key, reverse=True)

    input_data = SupplierRiskInput(
        supplier=supplier,
        inspections=inspections,
        scars=scars,
        evaluations=evaluations,
        certifications=certifications,
        capa_incidents=incidents,
    )
    results, failed_ids = run_all_rules(input_data, configs)

    # enforced contract: evaluating trigger_input must actually produce R11
    if trigger_input is not None:
        r11 = next((r for r in results if r.rule_id == "R11"), None)
        if r11 is None:
            raise SupplierRiskConfigurationError(
                f"R11 not executed (missing/disabled/failed: r11_in_failed={'R11' in failed_ids})"
            )

    risk_score = calculate_risk_score(results, configs)
    alert, event_type = await _upsert_alert(
        db, supplier_id, product_line_code, risk_score, results, failed_ids,
        factory_id=supplier.factory_id, force_update=force_update,
    )

    # backfill the trigger_input snapshot
    if trigger_input is not None and alert is not None:
        trigger_input.evaluated_risk_level = alert.risk_level
        trigger_input.evaluated_risk_score = alert.risk_score
        trigger_input.evaluated_at = datetime.now(timezone.utc)
        trigger_input.linked_alert_id = alert.alert_id
    elif trigger_input is not None:
        trigger_input.evaluated_risk_level = risk_score.risk_level
        trigger_input.evaluated_risk_score = risk_score.risk_score
        trigger_input.evaluated_at = datetime.now(timezone.utc)

    return alert, risk_score, results, event_type


async def evaluate_supplier_risk(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    product_line_code: Optional[str] = None,
) -> dict:
    """Evaluate a single supplier's risk and upsert alert."""
    alert, risk_score, results, event_type = await evaluate_supplier_risk_in_tx(
        db, supplier_id, product_line_code,
    )

    # Commit so the alert is persisted before returning / notifying
    await db.commit()
    if alert:
        await db.refresh(alert)

    # Send notifications ONLY for new or escalated high-risk alerts (non-blocking)
    if alert and event_type in ("new", "escalated") and alert.risk_level in ("high", "critical"):
        from app.services.supplier_risk.notifier import send_notifications
        try:
            await send_notifications(db, alert, product_line_code)
        except Exception:
            # Notification must never leave a failed/open txn on the eval session.
            if db.in_transaction():
                try:
                    await db.rollback()
                except Exception:
                    pass
            logger = __import__("logging").getLogger(__name__)
            logger.exception("Notification failed for alert %s", alert.alert_id)

    return {
        "supplier_id": supplier_id,
        "risk_level": risk_score.risk_level,
        "risk_score": risk_score.risk_score,
        "quality_score": risk_score.quality_score,
        "delivery_score": risk_score.delivery_score,
        "compliance_score": risk_score.compliance_score,
        "rule_results": [
            {"rule_id": r.rule_id, "triggered": r.triggered, "score": r.score,
             "detail": r.detail, "category": r.category, "critical": r.critical}
            for r in results
        ],
        "alert_id": alert.alert_id if alert else None,
    }


# Upper bound for tenant-wide batch loads (IQC/SCAR/eval/cert/configs per chunk).
# CAPA inputs stay under-lock per supplier (freshness); only stable inputs chunk.
EVALUATE_ALL_CHUNK_SIZE = 200


async def evaluate_all_suppliers(
    db: AsyncSession,
    product_line_code: Optional[str] = None,
) -> list[dict]:
    """Evaluate all active suppliers.

    Materializes plain supplier UUIDs up front, then processes fixed-size chunks
    (``EVALUATE_ALL_CHUNK_SIZE``). Each chunk re-loads Supplier rows and batch-
    loads IQC/SCAR/eval/cert/configs, then per supplier calls
    ``evaluate_supplier_risk_in_tx`` with ``preloaded=`` so:
    - shared supplier-level advisory lock still serializes against worker/confirm
    - N+1 config/data queries are avoided for stable inputs
    - CAPA inputs are intentionally NOT preloaded (re-queried under lock for
      freshness against concurrent worker/confirm — see design-spec note)

    Each supplier runs in a SAVEPOINT so one evaluation failure does not expire
    the rest of the batch session. A real ``commit()`` failure still forces a
    full-session ``rollback()`` which expires the identity map; remaining
    suppliers in the chunk drop preloaded data and re-query. Subsequent chunks
    re-load Supplier rows from plain IDs, so they never touch expired ORM.

    Notifications are deferred until all commits finish, so webhook/SMTP I/O
    never holds an evaluation transaction open.
    """
    result = await db.execute(
        select(Supplier.supplier_id)
        .where(Supplier.status == "approved")
        .order_by(Supplier.supplier_no.asc(), Supplier.supplier_id.asc())
    )
    # Plain UUIDs only — a later commit-failure rollback expires every
    # identity-map state; holding ORM rows across chunks would MissingGreenlet
    # on ``s.supplier_id`` when entering the next chunk.
    all_supplier_ids = list(result.scalars().all())
    if not all_supplier_ids:
        return []

    results: list[dict] = []
    pending_notifications: list[tuple[uuid.UUID, Optional[str]]] = []
    for chunk_start in range(0, len(all_supplier_ids), EVALUATE_ALL_CHUNK_SIZE):
        supplier_ids = all_supplier_ids[chunk_start:chunk_start + EVALUATE_ALL_CHUNK_SIZE]

        # Re-load this chunk's Supplier rows (fresh after any prior rollback).
        chunk_rows = (await db.execute(
            select(Supplier).where(Supplier.supplier_id.in_(supplier_ids))
        )).scalars().all()
        suppliers_by_id = {s.supplier_id: s for s in chunk_rows}

        inspections_by_supplier = await _batch_gather_inspections(db, supplier_ids, product_line_code)
        scars_by_supplier = await _batch_gather_scars(db, supplier_ids, product_line_code)
        evaluations_by_supplier = await _batch_gather_evaluations(db, supplier_ids)
        certifications_by_supplier = await _batch_gather_certifications(db, supplier_ids)
        configs_by_supplier = await get_effective_configs_batch(db, supplier_ids, product_line_code)
        use_preloaded = True

        for supplier_id in supplier_ids:
            preloaded = None
            if use_preloaded:
                configs = configs_by_supplier.get(supplier_id)
                if not configs:
                    continue
                supplier = suppliers_by_id.get(supplier_id)
                if supplier is None:
                    continue
                preloaded = {
                    "supplier": supplier,
                    "configs": configs,
                    "inspections": inspections_by_supplier.get(supplier_id, []),
                    "scars": scars_by_supplier.get(supplier_id, []),
                    "evaluations": evaluations_by_supplier.get(supplier_id, []),
                    "certifications": certifications_by_supplier.get(supplier_id, []),
                }

            try:
                async with db.begin_nested():
                    alert, risk_score, rule_results, event_type = await evaluate_supplier_risk_in_tx(
                        db, supplier_id, product_line_code,
                        preloaded=preloaded,
                    )
                    # Materialize plain values before savepoint ends / outer commit.
                    # Keep alert_id (not the ORM) so notifications can run after
                    # the eval session is free of open work.
                    row = {
                        "supplier_id": supplier_id,
                        "risk_level": risk_score.risk_level,
                        "risk_score": risk_score.risk_score,
                        "quality_score": risk_score.quality_score,
                        "delivery_score": risk_score.delivery_score,
                        "compliance_score": risk_score.compliance_score,
                        "rule_results": [
                            {"rule_id": r.rule_id, "triggered": r.triggered, "score": r.score,
                             "detail": r.detail, "category": r.category, "critical": r.critical}
                            for r in rule_results
                        ],
                        "alert_id": alert.alert_id if alert else None,
                        "_event_type": event_type,
                        "_notify": bool(
                            alert and event_type in ("new", "escalated")
                            and alert.risk_level in ("high", "critical")
                        ),
                    }
            except Exception:
                # Nested savepoint auto-rolls back; do NOT full-session rollback
                # (that would expire preloaded ORM for remaining suppliers).
                continue

            try:
                await db.commit()
            except Exception:
                # Root rollback expires the whole identity map. Drop preloaded
                # ORM and re-query for remaining suppliers in this chunk.
                await db.rollback()
                use_preloaded = False
                continue

            if row.pop("_notify") and row["alert_id"] is not None:
                pending_notifications.append((row["alert_id"], product_line_code))

            results.append(row)

    # Notifications run after all commits so webhook/SMTP I/O never holds an
    # evaluation transaction open (and the final return is not mid-txn).
    if pending_notifications:
        from app.services.supplier_risk.notifier import send_notifications_by_alert_id
        for alert_id, pl in pending_notifications:
            try:
                await send_notifications_by_alert_id(db, alert_id, pl)
            except Exception:
                # Isolate one failed notification so remaining alerts still dispatch.
                if db.in_transaction():
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                logger = __import__("logging").getLogger(__name__)
                logger.exception("Notification failed for alert %s", alert_id)

    return results


async def calculate_all_supplier_scores(
    db: AsyncSession,
    product_line_code: Optional[str] = None,
) -> list[dict]:
    """Pure scoring — returns risk scores for all approved suppliers without side effects.

    Unlike evaluate_all_suppliers, this function:
    - Does NOT write alerts
    - Does NOT commit
    - Does NOT send notifications
    - Returns scores for every approved supplier (evaluate_all_suppliers scores
      the same set but only upserts alerts for those above threshold)

    Loads supplier IDs up front, then reloads Supplier + inputs per chunk
    (``EVALUATE_ALL_CHUNK_SIZE``) so tenant-wide IQC/SCAR/eval/cert/CAPA/config
    data is never held unbounded in memory. CAPA inputs use the batch gatherer
    here (read-only scoring path; no advisory lock / freshness race).
    """
    result = await db.execute(
        select(Supplier.supplier_id)
        .where(Supplier.status == "approved")
        .order_by(Supplier.supplier_no.asc(), Supplier.supplier_id.asc())
    )
    all_supplier_ids = list(result.scalars().all())
    if not all_supplier_ids:
        return []

    results = []
    for chunk_start in range(0, len(all_supplier_ids), EVALUATE_ALL_CHUNK_SIZE):
        supplier_ids = all_supplier_ids[chunk_start:chunk_start + EVALUATE_ALL_CHUNK_SIZE]
        chunk_rows = (await db.execute(
            select(Supplier).where(Supplier.supplier_id.in_(supplier_ids))
        )).scalars().all()
        suppliers_by_id = {s.supplier_id: s for s in chunk_rows}

        inspections_by_supplier = await _batch_gather_inspections(db, supplier_ids, product_line_code)
        scars_by_supplier = await _batch_gather_scars(db, supplier_ids, product_line_code)
        evaluations_by_supplier = await _batch_gather_evaluations(db, supplier_ids)
        certifications_by_supplier = await _batch_gather_certifications(db, supplier_ids)
        capa_inputs_by_supplier = await _batch_gather_capa_inputs(db, supplier_ids, product_line_code)
        configs_by_supplier = await get_effective_configs_batch(db, supplier_ids, product_line_code)

        for supplier_id in supplier_ids:
            supplier = suppliers_by_id.get(supplier_id)
            configs = configs_by_supplier.get(supplier_id)
            if not supplier or not configs:
                continue
            input_data = SupplierRiskInput(
                supplier=supplier,
                inspections=inspections_by_supplier.get(supplier_id, []),
                scars=scars_by_supplier.get(supplier_id, []),
                evaluations=evaluations_by_supplier.get(supplier_id, []),
                certifications=certifications_by_supplier.get(supplier_id, []),
                capa_incidents=capa_inputs_by_supplier.get(supplier_id, []),
            )
            rule_results, _ = run_all_rules(input_data, configs)
            risk_score = calculate_risk_score(rule_results, configs)

            results.append({
                "supplier_id": supplier.supplier_id,
                "supplier_name": supplier.name,
                "risk_level": risk_score.risk_level,
                "risk_score": risk_score.risk_score,
                "quality_score": risk_score.quality_score,
                "delivery_score": risk_score.delivery_score,
                "compliance_score": risk_score.compliance_score,
                "rule_results": [
                    {"rule_id": r.rule_id, "triggered": r.triggered, "score": r.score,
                     "detail": r.detail, "category": r.category, "critical": r.critical}
                    for r in rule_results
                ],
            })
    return results


# ── Per-supplier gatherers (used by single-supplier evaluation) ────────────────

async def _gather_inspections(db, supplier_id, product_line_code):
    """Gather IQC inspections for supplier, optionally filtered by product line."""
    query = select(IqcInspection).where(IqcInspection.supplier_id == supplier_id)
    if product_line_code:
        query = query.where(IqcInspection.product_line_code == product_line_code)
    query = query.order_by(IqcInspection.inspection_date.desc())
    result = await db.execute(query)
    return list(result.scalars().all())


async def _gather_scars(db, supplier_id, product_line_code):
    """Gather SCARs for supplier, optionally filtered by product line."""
    query = select(SupplierSCAR).where(SupplierSCAR.supplier_id == supplier_id)
    if product_line_code:
        query = query.where(SupplierSCAR.product_line_code == product_line_code)
    query = query.order_by(SupplierSCAR.issued_date.desc())
    result = await db.execute(query)
    return list(result.scalars().all())


async def _gather_evaluations(db, supplier_id):
    """Gather evaluations for supplier (global, no product_line_code filter)."""
    result = await db.execute(
        select(SupplierEvaluation)
        .where(SupplierEvaluation.supplier_id == supplier_id)
        .order_by(SupplierEvaluation.created_at.desc())
    )
    return list(result.scalars().all())


async def _gather_certifications(db, supplier_id):
    """Gather certifications for supplier (global, no product_line_code filter)."""
    result = await db.execute(
        select(SupplierCertification)
        .where(SupplierCertification.supplier_id == supplier_id)
    )
    return list(result.scalars().all())


async def _gather_capa_inputs(db: AsyncSession, supplier_id: uuid.UUID, product_line_code: Optional[str]):
    """Read the supplier's processed/error capa inputs in a 90-day window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=CAPA_INPUT_WINDOW_DAYS)
    query = select(SupplierRiskCapaInput).where(
        SupplierRiskCapaInput.supplier_id == supplier_id,
        SupplierRiskCapaInput.status.in_(("processed", "error")),
        SupplierRiskCapaInput.created_at >= cutoff,
    )
    if product_line_code:
        query = query.where(SupplierRiskCapaInput.product_line_code == product_line_code)
    query = query.order_by(SupplierRiskCapaInput.created_at.desc(), SupplierRiskCapaInput.input_id.asc())
    result = await db.execute(query)
    return list(result.scalars().all())


# ── Batch gatherers (used by evaluate_all_suppliers) ───────────────────────────

async def _batch_gather_inspections(db, supplier_ids, product_line_code):
    query = select(IqcInspection).where(IqcInspection.supplier_id.in_(supplier_ids))
    if product_line_code:
        query = query.where(IqcInspection.product_line_code == product_line_code)
    result = await db.execute(query)
    rows = list(result.scalars().all())
    by_supplier = {}
    for r in rows:
        by_supplier.setdefault(r.supplier_id, []).append(r)
    return by_supplier


async def _batch_gather_scars(db, supplier_ids, product_line_code):
    query = select(SupplierSCAR).where(SupplierSCAR.supplier_id.in_(supplier_ids))
    if product_line_code:
        query = query.where(SupplierSCAR.product_line_code == product_line_code)
    result = await db.execute(query)
    rows = list(result.scalars().all())
    by_supplier = {}
    for r in rows:
        by_supplier.setdefault(r.supplier_id, []).append(r)
    return by_supplier


async def _batch_gather_evaluations(db, supplier_ids):
    result = await db.execute(
        select(SupplierEvaluation)
        .where(SupplierEvaluation.supplier_id.in_(supplier_ids))
        .order_by(SupplierEvaluation.created_at.desc())
    )
    rows = list(result.scalars().all())
    by_supplier = {}
    for r in rows:
        by_supplier.setdefault(r.supplier_id, []).append(r)
    return by_supplier


async def _batch_gather_certifications(db, supplier_ids):
    result = await db.execute(
        select(SupplierCertification)
        .where(SupplierCertification.supplier_id.in_(supplier_ids))
    )
    rows = list(result.scalars().all())
    by_supplier = {}
    for r in rows:
        by_supplier.setdefault(r.supplier_id, []).append(r)
    return by_supplier


async def _batch_gather_capa_inputs(db: AsyncSession, supplier_ids: list[uuid.UUID], product_line_code: Optional[str]):
    """Batch version: one query grouped by supplier."""
    if not supplier_ids:
        return {}
    cutoff = datetime.now(timezone.utc) - timedelta(days=CAPA_INPUT_WINDOW_DAYS)
    query = select(SupplierRiskCapaInput).where(
        SupplierRiskCapaInput.supplier_id.in_(supplier_ids),
        SupplierRiskCapaInput.status.in_(("processed", "error")),
        SupplierRiskCapaInput.created_at >= cutoff,
    )
    if product_line_code:
        query = query.where(SupplierRiskCapaInput.product_line_code == product_line_code)
    query = query.order_by(SupplierRiskCapaInput.created_at.desc(), SupplierRiskCapaInput.input_id.asc())
    result = await db.execute(query)
    by_supplier: dict[uuid.UUID, list] = {}
    for inp in result.scalars().all():
        by_supplier.setdefault(inp.supplier_id, []).append(inp)
    return by_supplier


# ── Alert upsert with event type ───────────────────────────────────────────────

async def _upsert_alert(
    db,
    supplier_id,
    product_line_code,
    risk_score,
    results,
    failed_ids,
    *,
    factory_id=None,
    force_update: bool = False,
):
    """Upsert alert: dedup by (supplier_id, product_line_code, snapshot_date).

    Returns (alert, event_type) where event_type is:
    - "new": newly created alert
    - "escalated": existing alert risk level increased (force_update=False)
    - "updated": existing alert overwritten (force_update=True)
    - "unchanged": existing alert, same or lower level (or newly low)
    - None: no alert created (low risk, no existing, force_update=False)
    """
    today = date.today()

    # Find existing alert for today
    query = select(SupplierRiskAlert).where(
        SupplierRiskAlert.supplier_id == supplier_id,
        SupplierRiskAlert.snapshot_date == today,
    )
    if product_line_code:
        query = query.where(SupplierRiskAlert.product_line_code == product_line_code)
    else:
        query = query.where(SupplierRiskAlert.product_line_code.is_(None))

    result = await db.execute(query)
    existing = result.scalar_one_or_none()

    # Build rule_results JSON
    rule_results_data = [
        {"rule_id": r.rule_id, "triggered": r.triggered, "score": r.score,
         "detail": r.detail, "category": r.category, "critical": r.critical}
        for r in results
    ]

    # Don't create alerts for low-risk suppliers unless force_update
    if risk_score.risk_level == "low" and not existing:
        if not force_update:
            return None, None

    if existing:
        level_order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
        if force_update or level_order.get(risk_score.risk_level, 0) > level_order.get(existing.risk_level, 0):
            existing.risk_level = risk_score.risk_level
            existing.risk_score = risk_score.risk_score
            existing.quality_score = risk_score.quality_score
            existing.delivery_score = risk_score.delivery_score
            existing.compliance_score = risk_score.compliance_score
            existing.rule_results = rule_results_data
            if not force_update:
                existing.alert_type = "escalated"
            await db.flush()
            return existing, "updated" if force_update else "escalated"
        # If same or lower level, skip update
        return existing, "unchanged"

    # Create new alert (force_update may create low-risk routine alerts)
    alert = SupplierRiskAlert(
        supplier_id=supplier_id,
        factory_id=factory_id,
        risk_level=risk_score.risk_level,
        risk_score=risk_score.risk_score,
        quality_score=risk_score.quality_score,
        delivery_score=risk_score.delivery_score,
        compliance_score=risk_score.compliance_score,
        rule_results=rule_results_data,
        alert_type="routine" if force_update else "initial",
        status="open",
        snapshot_date=today,
        product_line_code=product_line_code,
    )
    db.add(alert)
    await db.flush()
    await db.refresh(alert)
    return alert, "new"


# ── Alert state machine ────────────────────────────────────────────────────────

async def handle_alert(
    db: AsyncSession,
    alert_id: uuid.UUID,
    action: str,
    note: Optional[str],
    user_id: uuid.UUID,
) -> SupplierRiskAlert:
    """Handle an alert with state machine transitions.

    Actions:
    - "acknowledge": open -> acknowledged
    - "ignore": open -> ignored (requires note)
    - "close": acknowledged/action_taken -> closed
    """
    alert = await db.get(SupplierRiskAlert, alert_id)
    if not alert:
        raise ValueError("Alert does not exist")

    if action == "acknowledge":
        if alert.status != "open":
            raise ValueError("Only open alerts can be acknowledged")
        alert.status = "acknowledged"
    elif action == "ignore":
        if alert.status != "open":
            raise ValueError("Only open alerts can be ignored")
        if not note or not note.strip():
            raise ValueError("A reason is required to ignore an alert")
        alert.status = "ignored"
        alert.handle_note = note.strip()
    elif action == "close":
        if alert.status not in ("acknowledged", "action_taken"):
            raise ValueError("Only acknowledged or handled alerts can be closed")
        alert.status = "closed"
    else:
        raise ValueError(f"Invalid action: {action}")

    alert.handled_by = user_id
    alert.handled_at = func.now()

    await db.commit()
    await db.refresh(alert)
    return alert


async def create_scar_from_alert(
    db: AsyncSession,
    alert_id: uuid.UUID,
    user_id: uuid.UUID,
) -> SupplierSCAR:
    """Create a SCAR from an alert atomically."""
    alert = await db.get(SupplierRiskAlert, alert_id)
    if not alert:
        raise ValueError("Alert does not exist")

    from app.services.embedding_outbox import enqueue_embedding
    from app.services.scar_service import _create_scar_without_commit

    # Create SCAR without commit
    scar = await _create_scar_without_commit(
        db,
        supplier_id=alert.supplier_id,
        source_type="risk_alert",
        source_id=alert.alert_id,
        description=f"Created automatically from risk alert {alert.alert_id}",
        issued_by=user_id,
        product_line_code=alert.product_line_code,
        factory_id=alert.factory_id,
    )

    # Link alert to SCAR and update status
    alert.linked_scar_id = scar.scar_id
    alert.status = "action_taken"

    # Enqueue embedding before commit so outbox row is committed atomically
    await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)

    # Commit everything atomically
    await db.commit()
    await db.refresh(scar)
    await db.refresh(alert)

    return scar


async def create_capa_from_alert(
    db: AsyncSession,
    alert_id: uuid.UUID,
    user_id: uuid.UUID,
) -> CAPAEightD:
    """Create a CAPA from an alert atomically."""
    alert = await db.get(SupplierRiskAlert, alert_id)
    if not alert:
        raise ValueError("Alert does not exist")


    from app.services.capa_service import _create_capa_without_commit
    from app.services.embedding_outbox import enqueue_embedding

    # Generate document number
    doc_no = f"8D-{date.today().year}-{str(alert.alert_id)[:8].upper()}"

    # Create CAPA without commit
    capa = await _create_capa_without_commit(
        db,
        title=f"Supplier risk alert handling – {alert.alert_id}",
        document_no=doc_no,
        severity="serious" if alert.risk_level in ("high", "critical") else "general",
        due_date=date.today(),
        user_id=user_id,
        product_line_code=alert.product_line_code or "DC-DC-100",
        factory_id=alert.factory_id,
        supplier_id=alert.supplier_id,
    )

    # Link alert to CAPA and update status
    alert.linked_capa_id = capa.report_id
    alert.status = "action_taken"

    # Enqueue embedding before commit so outbox row is committed atomically
    await enqueue_embedding(db, "capa", capa.report_id, capa.product_line_code, capa.factory_id)

    # Commit everything atomically
    await db.commit()
    await db.refresh(capa)
    await db.refresh(alert)

    return capa
