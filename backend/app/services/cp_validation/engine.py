"""Control Plan Validation Engine — orchestrates rule execution with two-table persistence.

findings  = stable identity (hash uses business keys) + inherited user state
occurrences = per-run snapshot of what was detected (only present=true records)
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.cp_validation import (
    CPValidationFinding,
    CPValidationOccurrence,
    CPValidationRun,
    compute_finding_hash,
)
from app.models.fmea import FMEADocument
from app.services.control_plan_measurement_service import measure_plan_evidence
from app.services.cp_validation.rule_engine import run_all_rules
from app.services.cp_validation.source import SourceUnavailable, require_source, source_binding

logger = logging.getLogger(__name__)

STALE_RUN_TIMEOUT = timedelta(minutes=5)




class ValidationAlreadyRunning(Exception):
    """Raised when a validation run is already in progress for this CP."""
    pass


class CPValidationEngine:

    async def validate(
        self,
        db: AsyncSession,
        cp_id: uuid.UUID,
        user_id: uuid.UUID,
        trigger: str = "manual",
    ) -> CPValidationRun:
        # Automatic validations have no request scope. Recheck the actor before
        # starting a run and pin the parent/source pair through persistence.
        cp = await db.scalar(select(ControlPlan).where(ControlPlan.cp_id == cp_id)
                             .with_for_update().execution_options(populate_existing=True))
        if cp is None:
            raise ValueError("控制计划不存在")
        await require_source(db, user_id, cp.fmea_ref_id, cp.factory_id, cp.product_line_code)
        await self._fail_stale_runs(db, cp_id)

        # 2. Create run (may raise IntegrityError if concurrent)
        run = CPValidationRun(
            cp_id=cp_id,
            trigger=trigger,
            status="running",
            factory_id=cp.factory_id,
            created_by=user_id,
        )
        db.add(run)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise ValidationAlreadyRunning(f"Validation already running for CP {cp_id}") from None

        await db.refresh(run)

        try:
            await self._execute_validation(db, run, cp)
        except SourceUnavailable:
            await db.rollback()
            raise
        except Exception:
            logger.exception("Validation run %s failed", run.run_id)
            run.status = "failed"
            run.completed_at = datetime.now(UTC)
            await db.commit()
            raise

        return run

    async def _fail_stale_runs(self, db: AsyncSession, cp_id: uuid.UUID) -> None:
        """Mark runs that have been 'running' for >5 min as failed."""
        cutoff = datetime.now(UTC) - STALE_RUN_TIMEOUT
        result = await db.execute(
            select(CPValidationRun).where(
                CPValidationRun.cp_id == cp_id,
                CPValidationRun.status == "running",
                CPValidationRun.started_at < cutoff,
            )
        )
        stale = result.scalars().all()
        for run in stale:
            run.status = "failed"
            run.completed_at = datetime.now(UTC)
            run.failed_rules = (run.failed_rules or []) + ["timeout"]
            logger.warning("Marked stale run %s as failed", run.run_id)

    async def _execute_validation(self, db: AsyncSession, run: CPValidationRun, cp: ControlPlan) -> None:
        cp_id = run.cp_id
        items_result = await db.execute(
            select(ControlPlanItem).where(ControlPlanItem.cp_id == cp_id)
        )
        items = list(items_result.scalars().all())

        fmea_graph: dict | None = None
        if cp.fmea_ref_id:
            fmea_graph = await db.scalar(select(FMEADocument.graph_data).where(
                FMEADocument.fmea_id == cp.fmea_ref_id,
                FMEADocument.fmea_type == "PFMEA",
                FMEADocument.factory_id == cp.factory_id,
                FMEADocument.product_line_code == cp.product_line_code,
            ))

        findings, failed_rules = run_all_rules(cp, items, fmea_graph)
        _, measurement_findings, _ = await measure_plan_evidence(db, cp, items)
        findings.extend(measurement_findings)

        # Load existing findings for this CP
        existing_result = await db.execute(
            select(CPValidationFinding).where(CPValidationFinding.cp_id == cp_id)
        )
        existing_by_hash = {row.finding_hash: row for row in existing_result.scalars().all()}

        error_count = 0
        warning_count = 0
        info_count = 0

        for finding in findings:
            # A disposition and source-derived text belong only to this PFMEA.
            origin = source_binding(cp) if finding.rule_id == "R003" else None
            stable_key = f"{cp.fmea_ref_id}:{finding.stable_key}" if origin else finding.stable_key
            h = compute_finding_hash(finding.rule_id, stable_key, finding.key_content)

            existing = existing_by_hash.get(h)
            if existing is None:
                existing = CPValidationFinding(
                    cp_id=cp_id,
                    factory_id=cp.factory_id,
                    finding_hash=h,
                    rule_id=finding.rule_id,
                    severity=finding.severity,
                    category=finding.category,
                    status="open",
                )
                db.add(existing)
                await db.flush()
                await db.refresh(existing)
                existing_by_hash[h] = existing

            # Create occurrence (always present=true — we only record what IS found)
            db.add(CPValidationOccurrence(
                run_id=run.run_id,
                finding_id=existing.finding_id,
                cp_id=cp_id,
                factory_id=cp.factory_id,
                validation_type="rule",
                title=finding.title,
                description=finding.description,
                affected_items=[finding.item_id] if finding.item_id else [],
                suggestion_data=origin,
                present=True,
            ))

            if finding.severity == "error":
                error_count += 1
            elif finding.severity == "warning":
                warning_count += 1
            else:
                info_count += 1

        await require_source(db, run.created_by, cp.fmea_ref_id, cp.factory_id, cp.product_line_code)
        run.status = "completed"
        run.rule_count = len(findings)
        run.error_count = error_count
        run.warning_count = warning_count
        run.info_count = info_count
        run.failed_rules = failed_rules
        run.completed_at = datetime.now(UTC)
        await db.commit()
