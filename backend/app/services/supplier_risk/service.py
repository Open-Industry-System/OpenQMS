"""Main service: evaluate supplier risk, handle alerts, create SCAR/CAPA from alerts."""
import asyncio
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.models.capa import CAPAEightD
from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.supplier_risk_capa_input import SupplierRiskCapaInput
from app.schemas.supplier_risk import AlertClosureEvidence
from app.services.supplier_risk.config import get_effective_configs, get_effective_configs_batch
from app.services.supplier_risk import evidence, rule_engine
from app.services.supplier_risk.exceptions import SupplierRiskConfigurationError
from app.services.supplier_risk.rule_engine import (
    SupplierRiskInput,
    capa_incident_sort_key,
    run_all_rules,
)
from app.services.supplier_risk.scorer import calculate_risk_score
from app.services.supplier_service import supplier_scope_filters

CAPA_INPUT_WINDOW_DAYS = 90


def _as_utc(dt: datetime) -> datetime:
    """Normalize datetimes for window comparisons (treat naive as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def active_rule_version(results) -> str:
    fingerprint = "|".join(sorted(
        f'{row.rule_id}:{row.evidence.get("config_id")}:{row.evidence.get("rule_version")}' for row in results
    ))
    return "SR-" + sha256(fingerprint.encode()).hexdigest()[:12].upper()


async def evaluate_supplier_risk_in_tx(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    product_line_code: Optional[str] = None,
    *,
    force_update: bool = False,
    trigger_input: Optional[SupplierRiskCapaInput] = None,
    preloaded: Optional[dict] = None,
    as_of: date | None = None,
    start_date: date | None = None,
    part_no: str | None = None,
    manufacturing_site: str | None = None,
    assigned_by: uuid.UUID | None = None,
    refresh_existing_only: bool = False,
    save_alerts: bool = True,
):
    """事务内核心：不 commit。消费者与 confirm 共用。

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
        raise ValueError("供应商不存在")
    as_of = as_of or rule_engine.date.today()
    if start_date and start_date > as_of:
        raise ValueError("统计开始日期不能迟于截止日期")
    selected_line = product_line_code or supplier.product_scope
    approved_scope = supplier.approval_scope or {}
    site = approved_scope.get("manufacturing_site") or supplier.manufacturing_site
    part_no = part_no or approved_scope.get("part_no")
    if manufacturing_site and site != manufacturing_site:
        raise ValueError("制造地点与供应商档案不一致")
    if approved_scope and part_no and approved_scope.get("part_no") != part_no:
        raise ValueError("物料与正式供货范围不一致")

    configs = pre.get("configs") if selected_line == product_line_code and as_of == rule_engine.date.today() else None
    if configs is None:
        configs = await get_effective_configs(db, selected_line, supplier_id, as_of=as_of)
    if not configs:
        raise ValueError("无有效的风险规则配置")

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
    incidents = await _gather_capa_inputs(db, supplier_id, selected_line)

    # 显式注入 trigger_input（绕过 status 限制，但须仍在 90 天窗口内）
    if trigger_input is not None:
        incidents = [i for i in incidents if i.input_id != trigger_input.input_id]
        cutoff = datetime.now(timezone.utc) - timedelta(days=CAPA_INPUT_WINDOW_DAYS)
        if trigger_input.created_at is not None and _as_utc(trigger_input.created_at) >= cutoff:
            incidents.append(trigger_input)
        # inject 会破坏 gather 的 created_at DESC 序；重排使 R11 同级选择确定性
        incidents = sorted(incidents, key=capa_incident_sort_key, reverse=True)

    current = await evidence.collect(db, supplier, selected_line, part=part_no, start=start_date, end=as_of)
    period = as_of.strftime("%Y-%m")
    formal = []
    current["pending_evaluation_ids"] = []
    for row in evaluations:
        if row.factory_id != supplier.factory_id:
            continue
        review = row.review_data or {}
        if review.get("status") == "pending_review" and row.eval_period == period:
            current["pending_evaluation_ids"].append(str(row.eval_id))
        if review.get("status", "legacy") in {"approved", "legacy"} and row.created_at.date() <= as_of:
            formal.append(row)
    input_data = SupplierRiskInput(
        supplier=supplier,
        inspections=[row for row in inspections if (
            row.factory_id == supplier.factory_id and (not selected_line or row.product_line_code == selected_line)
            and (not part_no or row.part_no == part_no) and row.inspection_date
            and current["start"] <= row.inspection_date <= as_of
        )],
        scars=[row for row in scars if (
            row.factory_id == supplier.factory_id and (not selected_line or row.product_line_code == selected_line)
            and row.status != "draft" and row.issued_date and row.issued_date <= as_of
        )],
        evaluations=formal,
        certifications=[row for row in certifications if (
            row.factory_id == supplier.factory_id and (not row.issue_date or row.issue_date <= as_of)
            and (not (row.verification_data or {}).get("manufacturing_site")
                 or row.verification_data["manufacturing_site"] == site)
        )],
        capa_incidents=incidents,
        assessment=current,
    )
    results, failed_ids = run_all_rules(input_data, configs)

    # 强制契约：trigger_input 评估时必须实际产出 R11
    if trigger_input is not None:
        r11 = next((r for r in results if r.rule_id == "R11"), None)
        if r11 is None:
            raise SupplierRiskConfigurationError(
                f"R11 not executed (missing/disabled/failed: r11_in_failed={'R11' in failed_ids})"
            )

    risk_score = calculate_risk_score(results, configs)
    delivery_missing = any(r.rule_id == "R06" and r.evidence.get("status") in {"unavailable", "partial"} for r in results)
    risk_score.context = {
        "supply_scope": {"manufacturing_site": site, "factory_id": str(supplier.factory_id),
                         "product_line_code": selected_line, "part_no": part_no,
                         "part_revision": approved_scope.get("part_revision"), "customer_name": approved_scope.get("customer_name")},
        "evaluation_status": "pending_verification" if delivery_missing or failed_ids else "available",
        "assessment_status": "incomplete" if failed_ids else "complete",
        "unassigned_receipt_count": current["unassigned_receipt_count"],
        "disruption_events": current["disruptions"],
        "sources": [{"capa_id": str(row.capa_id), "input_id": str(row.input_id)} for row in incidents if getattr(row, "capa_id", None)],
        "rule_version": active_rule_version(results),
        "start_date": current["start"].isoformat(),
        "end_date": as_of.isoformat(),
        "delivery": current["delivery"],
    }
    if not save_alerts:
        return None, risk_score, results, None
    alert, event_type = await _upsert_alert(
        db, supplier_id, selected_line, risk_score, results, failed_ids,
        factory_id=supplier.factory_id, force_update=force_update, as_of=as_of,
        owner_id=assigned_by or supplier.created_by, refresh_existing_only=refresh_existing_only,
    )

    # 回填 trigger_input 快照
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
    **window,
) -> dict:
    """Evaluate a single supplier's risk and upsert alert."""
    alert, risk_score, results, event_type = await evaluate_supplier_risk_in_tx(
        db, supplier_id, product_line_code, **window,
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
        "rule_results": [asdict(r) for r in results],
        "alert_id": alert.alert_id if alert else None,
        **risk_score.context,
    }


async def refresh_open_alert_evidence(db, supplier_id, factory_id, product_line_code, *, scar_id=None):
    active = await db.scalar(select(SupplierRiskAlert.alert_id).where(
        SupplierRiskAlert.supplier_id == supplier_id, SupplierRiskAlert.factory_id == factory_id,
        SupplierRiskAlert.product_line_code == product_line_code,
        SupplierRiskAlert.status.not_in(("closed", "ignored")),
    ).limit(1))
    if active:
        configs = await get_effective_configs(db, product_line_code, supplier_id, as_of=rule_engine.date.today())
        if configs:
            await evaluate_supplier_risk_in_tx(db, supplier_id, product_line_code, refresh_existing_only=True)
        if scar_id:
            alerts = await db.scalars(select(SupplierRiskAlert).where(
                SupplierRiskAlert.linked_scar_id == scar_id, SupplierRiskAlert.supplier_id == supplier_id,
                SupplierRiskAlert.factory_id == factory_id, SupplierRiskAlert.product_line_code == product_line_code,
                SupplierRiskAlert.status.not_in(("closed", "ignored")),
            ).with_for_update().execution_options(populate_existing=True))
            for alert in alerts:
                alert.workflow_data = (alert.workflow_data or {}) | {"review_required": True}


async def current_risk_tasks(db, owner_id, as_of, factory_ids, product_line_codes):
    tasks_query = select(SupplierRiskAlert).where(
        SupplierRiskAlert.workflow_data["assignee_id"].astext == str(owner_id),
        SupplierRiskAlert.status.not_in(("closed", "ignored")),
    )
    if as_of:
        tasks_query = tasks_query.where(SupplierRiskAlert.created_at <= as_of)
    if factory_ids is not None:
        tasks_query = tasks_query.where(SupplierRiskAlert.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        tasks_query = tasks_query.where(SupplierRiskAlert.product_line_code.in_(product_line_codes))
    tasks = []
    for alert in await db.scalars(tasks_query):
        link = f"/supplier-risk?alert_id={alert.alert_id}"
        due_at = (alert.workflow_data or {}).get("due_at")
        overdue = due_at and datetime.fromisoformat(due_at) < (as_of or datetime.now(timezone.utc))
        tasks.append({
            "task_kind": "supplier_risk", "task_id": str(alert.alert_id), "alert_id": str(alert.alert_id),
            "title": "供应商风险处置", "assignee_id": str(owner_id), "due_at": due_at,
            "due_date": due_at[:10] if due_at else None, "risk_level": alert.risk_level,
            "product_line_code": alert.product_line_code, "status": "overdue" if overdue else "pending",
            "evidence_url": link, "record_url": link,
        })
    return tasks


# Upper bound for tenant-wide batch loads (IQC/SCAR/eval/cert/configs per chunk).
# CAPA inputs stay under-lock per supplier (freshness); only stable inputs chunk.
EVALUATE_ALL_CHUNK_SIZE = 200


async def evaluate_all_suppliers(
    db: AsyncSession,
    product_line_code: Optional[str] = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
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
        .where(Supplier.status == "approved", *supplier_scope_filters(
            allowed_factory_ids=allowed_factory_ids, allowed_product_line_codes=allowed_product_line_codes,
        ))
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
        configs_by_supplier = await get_effective_configs_batch(db, supplier_ids, product_line_code, as_of=rule_engine.date.today())
        use_preloaded = True

        for supplier_id in supplier_ids:
            preloaded = None
            if use_preloaded:
                configs = configs_by_supplier.get(supplier_id)
                supplier = suppliers_by_id.get(supplier_id)
                if supplier is None:
                    continue
                if not configs and not supplier.product_scope:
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
                        "rule_results": [asdict(r) for r in rule_results],
                        "alert_id": alert.alert_id if alert else None,
                        **risk_score.context,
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
        # All alert fan-outs share one outbound time budget for this evaluation.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        for alert_id, pl in pending_notifications:
            if loop.time() >= deadline:
                __import__("logging").getLogger(__name__).warning("Batch notification deadline reached")
                break
            try:
                await send_notifications_by_alert_id(db, alert_id, pl, deadline=deadline)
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
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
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
        .where(Supplier.status == "approved", *supplier_scope_filters(
            allowed_factory_ids=allowed_factory_ids, allowed_product_line_codes=allowed_product_line_codes,
        ))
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
    """读该 supplier 的 processed/error capa inputs，90 天窗口。"""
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
    """批量版：一次查询按 supplier 分组。"""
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

def _problem_lots(results: list[dict]) -> set[str]:
    return {str(ref['lot_no']).strip().casefold() for row in results if row['triggered']
            for ref in row.get('source_refs', []) if ref.get('lot_no')}


def alert_lot_references(alert: SupplierRiskAlert) -> list[str]:
    return list(dict.fromkeys(ref["lot_no"] for row in (alert.rule_results or []) if row.get("triggered")
                              for ref in row.get("source_refs", []) if ref.get("lot_no")))


async def _upsert_alert(
    db, supplier_id, product_line_code, risk_score, results, failed_ids, *,
    factory_id, as_of, owner_id, force_update=False, refresh_existing_only=False,
):
    query = select(SupplierRiskAlert).where(
        SupplierRiskAlert.supplier_id == supplier_id, SupplierRiskAlert.factory_id == factory_id,
        SupplierRiskAlert.product_line_code == product_line_code,
        SupplierRiskAlert.snapshot_date <= as_of,
    ).order_by(SupplierRiskAlert.snapshot_date.desc(), SupplierRiskAlert.created_at.desc()).with_for_update()
    candidates = list(await db.scalars(query.execution_options(populate_existing=True)))
    all_rules = [asdict(rule) for rule in results]
    trigger = next((row for row in all_rules if row['rule_id'] == 'R08' and row['triggered']), None)
    active_rules = [row for row in all_rules if row['rule_id'] != 'R08' or not row['triggered']]
    groups = [('supplier_quality', active_rules)]
    if trigger:
        groups.append((f"certificate:{trigger['evidence'].get('cert_id') or 'scope'}", [trigger]))
    first = (None, None)
    now = datetime.now(timezone.utc)
    for group, rules in groups:
        group_rows = [row for row in candidates if (row.workflow_data or {}).get('problem', 'supplier_quality') == group]
        lots = _problem_lots(rules)
        linked_ids = {source['capa_id'] for source in risk_score.context.get('sources', [])}
        if group == 'supplier_quality' and not any(rule['triggered'] for rule in rules) and not force_update and not refresh_existing_only:
            continue
        existing = next((row for row in group_rows if row.status not in {'closed', 'ignored'} and (
            row.snapshot_date == as_of or (lots & _problem_lots(row.rule_results or []))
            or (row.linked_capa_id and str(row.linked_capa_id) in linked_ids)
            or group.startswith('certificate:')
        )), None)
        prior = next((row for row in group_rows if row.status == 'closed'), None)
        if not existing and (refresh_existing_only or (group == 'supplier_quality' and risk_score.risk_level == 'low' and not force_update)):
            continue
        if not existing and prior and lots and lots <= _problem_lots(prior.rule_results or []):
            continue
        context = {key: value for key, value in risk_score.context.items() if key in {'supply_scope', 'sources', 'rule_version'}}
        previous_sources = (existing.workflow_data or {}).get('sources', []) if existing else []
        sources = previous_sources + [row for row in context.get('sources', []) if row not in previous_sources]
        if existing:
            level_order = {'low': 0, 'medium': 1, 'high': 2, 'critical': 3}
            elevated = level_order[risk_score.risk_level] > level_order[existing.risk_level]
            current = existing.workflow_data or {}
            history = list(current.get('previous_assessments', []))
            updated_rules = rules
            if force_update and existing.linked_capa_id:
                prior_rules = {row['rule_id']: row for row in (existing.rule_results or []) if row['triggered']}
                updated_rules = [prior_rules.get(row['rule_id'], row) if not row['triggered'] else row for row in rules]
                updated_rules += [row for key, row in prior_rules.items() if all(item['rule_id'] != key for item in rules)]
            if (elevated or force_update or refresh_existing_only) and not failed_ids:
                if updated_rules != existing.rule_results:
                    history.append({'assessed_on': existing.snapshot_date.isoformat(), 'rule_results': existing.rule_results})
                existing.risk_level = risk_score.risk_level
                existing.risk_score = risk_score.risk_score
                existing.quality_score = risk_score.quality_score
                existing.delivery_score = risk_score.delivery_score
                existing.compliance_score = risk_score.compliance_score
                existing.rule_results = updated_rules
                if elevated:
                    existing.alert_type = 'escalated'
            else:
                assessment = {'assessed_on': as_of.isoformat(), 'rule_results': rules}
                if rules != existing.rule_results and assessment not in history:
                    history.append(assessment)
                if current.get("rule_version"):
                    context["rule_version"] = current["rule_version"]
            existing.workflow_data = current | context | {'sources': sources, 'previous_assessments': history}
            event = 'escalated' if elevated and not failed_ids else 'unchanged'
            selected = existing
        else:
            issue_parts = [group, *sorted(lots), str(prior.alert_id) if prior else ""]
            identity = sha256("|".join(issue_parts).encode()).hexdigest()
            selected = SupplierRiskAlert(
                supplier_id=supplier_id, factory_id=factory_id, product_line_code=product_line_code,
                snapshot_date=as_of, risk_level=risk_score.risk_level, risk_score=risk_score.risk_score,
                quality_score=risk_score.quality_score, delivery_score=risk_score.delivery_score,
                compliance_score=risk_score.compliance_score, rule_results=rules, status='open',
                alert_type='routine' if force_update else 'initial', workflow_data=context | {
                    'problem': group, 'problem_identity': identity, 'sources': sources, 'assignee_id': str(owner_id),
                    'due_at': (now + timedelta(days=3)).isoformat(),
                    'prior_alert_id': str(prior.alert_id) if prior else None,
                },
            )
            db.add(selected)
            event = 'new'
        await db.flush()
        if first[0] is None:
            first = selected, event
    return first


# ── Alert state machine ────────────────────────────────────────────────────────

async def handle_alert(
    db: AsyncSession,
    alert_id: uuid.UUID,
    action: str,
    note: Optional[str],
    user_id: uuid.UUID,
    *,
    evidence: AlertClosureEvidence | None = None,
    exclusion_sources: list[str] | None = None,
) -> SupplierRiskAlert:
    """Handle an alert with state machine transitions.

    Actions:
    - "acknowledge": open -> acknowledged
    - "ignore": open -> ignored (requires note)
    - "close": acknowledged/action_taken -> closed
    """
    alert = await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.alert_id == alert_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not alert:
        raise ValueError("预警不存在")

    old_status = alert.status
    workflow = dict(alert.workflow_data or {})
    now = datetime.now(timezone.utc)
    if action == "acknowledge":
        if alert.status != "open":
            raise ValueError("只能确认开放状态的预警")
        alert.status = "acknowledged"
        workflow["assignee_id"] = str(user_id)
    elif action == "ignore":
        if alert.status != "open":
            raise ValueError("只能忽略开放状态的预警")
        if not note or not note.strip() or not exclusion_sources:
            raise ValueError("排除预警需填写理由及已核对的来源")
        alert.status = "ignored"
        alert.handle_note = note.strip()
        workflow["exclusion"] = {"reason": note.strip(), "sources": exclusion_sources, "decided_by": str(user_id),
                                 "decided_at": now.isoformat()}
    elif action == "submit_review":
        if alert.status not in {"acknowledged", "action_taken", "review_pending"} or not evidence:
            raise ValueError("提交复核须先接手并完整填写处置及验证依据")
        workflow["closure_evidence"] = evidence.model_dump(mode="json") | {
            "submitted_by": str(user_id), "submitted_at": now.isoformat(),
        }
        alert.status = "review_pending"
    elif action == "close":
        if alert.status not in {"acknowledged", "action_taken", "review_pending"}:
            raise ValueError("只能关闭已接手或待复核的预警")
        reviewed = workflow.get("closure_evidence")
        if reviewed is None and evidence:
            reviewed = evidence.model_dump(mode="json")
        if not reviewed or not note or not note.strip():
            raise ValueError("关闭预警须复核处置、影响批次、效果验证和后续监视并填写结论")
        workflow["closure_evidence"] = reviewed | {
            "reviewed_by": str(user_id), "reviewed_at": now.isoformat(), "decision_note": note.strip(),
            "evidence_source": "reviewer_confirmed",
        }
        workflow["review_required"] = False
        alert.handle_note = note.strip()
        alert.status = "closed"
    else:
        raise ValueError(f"无效的操作: {action}")

    alert.handled_by = user_id
    alert.handled_at = now
    alert.workflow_data = workflow
    db.add(AuditLog(
        table_name=SupplierRiskAlert.__tablename__, record_id=alert.alert_id, factory_id=alert.factory_id,
        action=action.upper(), operated_by=user_id, changed_fields={
            "status": {"before": old_status, "after": alert.status}, "note": note,
            "evidence": workflow.get("closure_evidence") if action in {"submit_review", "close"} else workflow.get("exclusion"),
        },
    ))

    await db.commit()
    await db.refresh(alert)
    return alert


async def create_scar_from_alert(
    db: AsyncSession,
    alert_id: uuid.UUID,
    user_id: uuid.UUID,
    *, scope: RequestScope,
) -> SupplierSCAR:
    """Create a SCAR from an alert atomically."""
    alert = await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.alert_id == alert_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not alert:
        raise ValueError("预警不存在")

    from app.schemas.scar import SCARDraftFacts
    from app.services import scar_issuance_service, scar_service
    from app.services.embedding_outbox import enqueue_embedding

    if alert.linked_scar_id:
        linked = await db.get(SupplierSCAR, alert.linked_scar_id)
        if linked and (linked.supplier_id, linked.factory_id, linked.product_line_code) == (
            alert.supplier_id, alert.factory_id, alert.product_line_code,
        ):
            return linked
        raise ValueError("预警已有其他整改关联，请先核对来源")

    existing = list(await db.scalars(select(SupplierSCAR).where(
        SupplierSCAR.source_type == "risk_alert", SupplierSCAR.source_id == alert.alert_id,
        SupplierSCAR.supplier_id == alert.supplier_id, SupplierSCAR.factory_id == alert.factory_id,
        SupplierSCAR.product_line_code == alert.product_line_code,
    ).limit(2)))
    if len(existing) > 1:
        raise ValueError("已有多张同源整改单，请人工核对")
    if existing:
        alert.linked_scar_id = existing[0].scar_id
        await db.commit()
        return existing[0]

    triggered = [row for row in (alert.rule_results or []) if row.get("triggered")]
    if triggered and all(row.get("attribution") == "pending" for row in triggered):
        raise ValueError("请先确认风险归属和真实业务来源")
    inspection_ids = set()
    for row in triggered:
        references = row.get("evidence", {}).get("inspection_ids", [])
        for value in [*references, *(ref.get("inspection_id") for ref in row.get("source_refs", []))]:
            if value:
                try:
                    inspection_ids.add(uuid.UUID(value))
                except ValueError:
                    continue
    originals = list(await db.scalars(select(IqcInspection).where(
        IqcInspection.inspection_id.in_(inspection_ids), IqcInspection.supplier_id == alert.supplier_id,
        IqcInspection.factory_id == alert.factory_id, IqcInspection.product_line_code == alert.product_line_code,
        IqcInspection.status.in_(("judged", "closed")), IqcInspection.inspection_result == "rejected",
    ).order_by(IqcInspection.inspection_id).with_for_update(read=True)))
    linked_ids = {row.linked_scar_id for row in originals if row.linked_scar_id}
    if len(linked_ids) == 1 and all(row.linked_scar_id in linked_ids for row in originals):
        scar = await scar_service.get_scar(db, linked_ids.pop(), for_update=True)
        if scar and (scar.supplier_id, scar.factory_id, scar.product_line_code) == (
            alert.supplier_id, alert.factory_id, alert.product_line_code,
        ) and scar.status != "closed":
            scar_issuance_service.link_source(db, scar, "risk_alert", alert.alert_id, user_id)
            alert.linked_scar_id = scar.scar_id
            alert.status = "action_taken"
            await db.commit()
            return scar
    scoped_facts = (alert.workflow_data or {}).get("supply_scope") or {}
    supplier = await db.get(Supplier, alert.supplier_id)
    if len(originals) == 1:
        draft = scar_issuance_service.draft_from_inspection(supplier, originals[0])
    else:
        draft = SCARDraftFacts(
            manufacturing_site=scoped_facts.get("manufacturing_site"), part_no=scoped_facts.get("part_no"),
            part_revision=scoped_facts.get("part_revision"), lot_numbers=alert_lot_references(alert),
            evidence_refs=[str(row.inspection_id) for row in originals],
        )
    draft.evidence_refs.append(f"供应商风险预警 {alert.alert_id}")
    # Create SCAR without commit
    scar = await scar_service._create_scar_without_commit(
        db, scope=scope,
        supplier_id=alert.supplier_id,
        source_type="risk_alert",
        source_id=alert.alert_id,
        description=f"由风险预警 {alert.alert_id} 自动创建",
        issued_by=user_id,
        product_line_code=alert.product_line_code,
        factory_id=alert.factory_id,
        draft_facts=draft,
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
    alert = await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.alert_id == alert_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not alert:
        raise ValueError("预警不存在")
    if alert.linked_capa_id:
        linked = await db.get(CAPAEightD, alert.linked_capa_id)
        if linked and (linked.supplier_id, linked.factory_id, linked.product_line_code) == (
            alert.supplier_id, alert.factory_id, alert.product_line_code,
        ):
            return linked
        raise ValueError("预警已有其他 8D 关联，请核对来源")

    from app.services.capa_service import _create_capa_without_commit
    from app.services.embedding_outbox import enqueue_embedding

    # Generate document number
    doc_no = f"8D-{date.today().year}-{str(alert.alert_id)[:8].upper()}"

    # Create CAPA without commit
    capa = await _create_capa_without_commit(
        db,
        title=f"供应商风险预警处置 — {alert.alert_id}",
        document_no=doc_no,
        severity="严重" if alert.risk_level in ("high", "critical") else "一般",
        due_date=date.today(),
        user_id=user_id,
        product_line_code=alert.product_line_code or "DC-DC-100",
        factory_id=alert.factory_id,
        supplier_id=alert.supplier_id,
    )

    # Link alert to CAPA and update status
    alert.linked_capa_id = capa.report_id
    alert.status = "action_taken"
    alert.workflow_data = (alert.workflow_data or {}) | {"capa_intake_lots": alert_lot_references(alert)}

    # Enqueue embedding before commit so outbox row is committed atomically
    await enqueue_embedding(db, "capa", capa.report_id, capa.product_line_code, capa.factory_id)

    # Commit everything atomically
    await db.commit()
    await db.refresh(capa)
    await db.refresh(alert)

    return capa
