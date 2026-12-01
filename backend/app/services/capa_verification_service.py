import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaAIAdoption, CapaRootCauseVerification
from app.models.fmea import FMEADocument
from app.schemas.capa_verification import AdoptRequest, VerificationCreate, VerificationUpdate
from app.services import capa_service
from app.services.capa_current_access import current_capa_actor_target
from app.services.embedding_outbox import enqueue_embedding
from app.services.capa_review_guard import (
    lock_capa_parent,
    lock_current_material_write,
)

FIELD_MAP = {"d4": "d4_root_cause", "d5": "d5_correction"}

_LINKAGE_SOURCE_D4 = "d4_cause"


def _linkage_audit(capa, fmea_id, node_id, source, user_id) -> AuditLog:
    return AuditLog(
        table_name="capa_eightd", record_id=capa.report_id,
        action="FMEA_LINKAGE_CREATED",
        changed_fields={
            "capa_id": str(capa.report_id),
            "fmea_id": str(fmea_id),
            "node_id": node_id,
            "direction": "8d_to_fmea",
            "source": source,
        },
        operated_by=user_id, factory_id=capa.factory_id,
    )


async def _normalize_and_validate_source_ref(db: AsyncSession, capa, source_ref):
    """Normalize+validate D4 source_ref. Returns normalized dict or None.

    Rules (spec §4.1): only {fmea_id, cause_node_id}; fmea_id must equal capa's linked FMEA;
    same factory + product line; cause_node must be type=FailureCause in the FMEA graph.
    Raises ValueError (400) on shape/type violations, PermissionError (403) on cross-factory/PL.
    """
    if source_ref is None:
        return None
    if not isinstance(source_ref, dict):
        raise ValueError("source_ref must be an object")
    if set(source_ref.keys()) != {"fmea_id", "cause_node_id"}:
        raise ValueError("source_ref only allows fmea_id and cause_node_id")
    if capa.fmea_ref_id is None:
        raise ValueError("Link an FMEA first")
    try:
        req_fmea = uuid.UUID(str(source_ref["fmea_id"]))
    except (ValueError, TypeError):
        raise ValueError("source_ref.fmea_id is not a valid UUID")
    if req_fmea != capa.fmea_ref_id:
        raise ValueError("source_ref.fmea_id must match the linked FMEA")
    cause_node_id = str(source_ref["cause_node_id"]).strip()
    if not cause_node_id:
        raise ValueError("cause_node_id must not be empty")
    # source_ref is JSON-only, so serialize creation with source deletion in
    # the same CAPA -> ProductLine -> FMEA order before inspecting its graph.
    from app.services.product_line_service import lock_candidate_scopes
    await lock_candidate_scopes(db, [(capa.factory_id, capa.product_line_code)])
    fmea = await db.scalar(
        select(FMEADocument).where(FMEADocument.fmea_id == capa.fmea_ref_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if fmea is None:
        raise LookupError("Target FMEA does not exist")
    if fmea.factory_id != capa.factory_id:
        raise PermissionError("Target FMEA belongs to another plant")
    if fmea.product_line_code != capa.product_line_code:
        raise PermissionError("Target FMEA belongs to another product line")
    nodes = (fmea.graph_data or {}).get("nodes", [])
    if not any(n.get("id") == cause_node_id and n.get("type") == "FailureCause" for n in nodes):
        raise ValueError("cause_node_id not found in FMEA graph or not a FailureCause")
    return {"fmea_id": str(capa.fmea_ref_id), "cause_node_id": cause_node_id}


def _assert_verified_has_details(method, result, evidence) -> None:
    # verified records must keep on-site verification details (at least one of method/result/evidence non-blank), so empty/whitespace-only records cannot bypass the D4 gate
    if not ((method or "").strip() or (result or "").strip() or (evidence or [])):
        raise ValueError("Verified records require method, result or evidence")


async def _find_existing_adoption(db: AsyncSession, capa_id, req: AdoptRequest):
    # idempotent dedupe key: same (capa, d_step, source, item_ref, adopted_text). item_ref is JSONB,
    # SQLAlchemy == None generates IS NULL, == {} generates = '{}'::jsonb, consistent with the COALESCE folding of ix_capa_ai_adoption_dedupe
    # takes the scalar capa_id (not the capa object): rollback expires capa and accessing capa.report_id in async raises MissingGreenlet
    return await db.scalar(select(CapaAIAdoption).where(
        CapaAIAdoption.capa_id == capa_id,
        CapaAIAdoption.d_step == req.d_step,
        CapaAIAdoption.source == req.source,
        CapaAIAdoption.adopted_text == req.adopted_text,
        CapaAIAdoption.item_ref == req.item_ref,
    ))


async def adopt_recommendation(db: AsyncSession, capa, req: AdoptRequest, user):
    actor_id = user.user_id  # rollback expires even the persisted User PK
    # This must happen before the idempotency fast-path: returning an existing
    # adoption is still a reviewed-material write admission decision.
    capa = await lock_current_material_write(
        db, capa, actor_id, PermissionLevel.EDIT
    )
    field = FIELD_MAP[req.d_step]
    # normalize item_ref: None (omitted) -> {} (empty dict). JSONB stores Python None as JSON null, not SQL NULL;
    # without normalization the pre-query's IS NULL misses the freshly inserted JSON null row and the retry hits the unique index and re-raises a 500.
    # with {} insert and pre-query use the same representation, so idempotency holds.
    if req.item_ref is None:
        req = req.model_copy(update={"item_ref": {}})
    # idempotent: repeated adoption (double click/retry/proxy resend) returns the existing adoption without appending the d-step text again or duplicating the audit
    capa_id = capa.report_id  # capture the scalar for the IntegrityError handler after rollback (which expires capa)
    existing = await _find_existing_adoption(db, capa_id, req)
    if existing is not None:
        await db.refresh(capa)
        return existing, getattr(capa, field) or ""

    # The parent guard already holds the row lock and returned fresh data.
    previous = getattr(capa, field)
    current = previous or ""
    new_value = f"{current}\n{req.adopted_text}" if current else req.adopted_text
    setattr(capa, field, new_value)
    adoption = CapaAIAdoption(
        capa_id=capa.report_id, factory_id=capa.factory_id,
        d_step=req.d_step, adopted_text=req.adopted_text,
        source=req.source, stage_index=req.stage_index, item_ref=req.item_ref,
        adopted_by=actor_id,
    )
    db.add(adoption)
    db.add(AuditLog(
        table_name="capa_eightd", record_id=capa.report_id,
        action="ADOPT_RECOMMENDATION",
        changed_fields={
            "d_step": req.d_step, "source": req.source, "stage_index": req.stage_index,
            "adopted_text": req.adopted_text, "item_ref": req.item_ref,
        },
        operated_by=actor_id, factory_id=capa.factory_id,
    ))
    if field in capa_service.EMBEDDING_FIELDS:
        await enqueue_embedding(db, "capa", capa.report_id, capa.product_line_code, capa.factory_id)
    try:
        if field == "d4_root_cause" and new_value != previous:
            from app.services.capa_d4_provenance import record_root_revision
            await record_root_revision(db, report_id=capa.report_id, actor_id=actor_id, write_path="capa.adopt")
        await db.commit()
    except IntegrityError:
        # concurrently another transaction inserted the same dedupe key first (ix_capa_ai_adoption_dedupe catches it) -> after rollback return the existing row, idempotent (no duplicate append, no 500)
        # rollback expires capa; accessing capa.report_id in async raises MissingGreenlet -> use the scalar captured above capa_id
        await db.rollback()
        existing = await _find_existing_adoption(db, capa_id, req)
        if existing is None:
            raise   # not a dedupe index conflict -- do not hide real DB errors
        capa = await lock_capa_parent(db, capa_id)
        capa = await lock_current_material_write(
            db, capa, actor_id, PermissionLevel.EDIT
        )
        return existing, getattr(capa, field) or ""
    await db.refresh(adoption)
    return adoption, new_value


async def create_verification(db: AsyncSession, capa, req: VerificationCreate, user, *, request=None):
    from app.services import capa_d4_provenance as provenance
    if req.source_declaration is not None:
        provenance.require_declaration_context(request)
    actor_id = user.user_id
    capa = await lock_current_material_write(
        db, capa, actor_id, PermissionLevel.EDIT
    )
    conclusion = req.conclusion
    is_verified = (conclusion == "passed")
    if is_verified:
        _assert_verified_has_details(req.method, req.result, req.evidence_attachments)
    if req.source_declaration is None:
        normalized_ref = await _normalize_and_validate_source_ref(db, capa, req.source_ref)
    else:
        normalized_ref, _ = await provenance.validate_declared_source(db, report=capa, actor_id=actor_id,
            source_ref=req.source_ref, conclusion=conclusion)
        try:
            await provenance.checked_current_revision(db, capa)
        except provenance.SourceRevisionConflict:
            await provenance.require_declared_source_visibility(db, capa, actor_id, normalized_ref)
            raise
    if normalized_ref is not None:
        # Source locks may have waited after parent-lock admission.
        capa = await current_capa_actor_target(db, actor_id, capa.report_id, PermissionLevel.EDIT)
    # Pre-generate PK so pending UPDATED audit can reference verification_id
    # before commit (model default would only fire on flush otherwise).
    vid = uuid.uuid4()
    rec = CapaRootCauseVerification(
        verification_id=vid,
        capa_id=capa.report_id, factory_id=capa.factory_id,
        root_cause_text=req.root_cause_text, method=req.method, result=req.result,
        is_verified=is_verified, conclusion=conclusion,
        evidence_attachments=req.evidence_attachments, source_ref=normalized_ref,
        verified_by=actor_id if is_verified else None,
        verified_at=func.now() if is_verified else None,
        # clock_timestamp() (per-statement wall-clock) not now() (constant within txn):
        # test fixture wraps inserts in one txn, so now() would give identical created_at
        # and break created_at DESC ordering. No-op in prod (each call is its own txn).
        created_at=func.clock_timestamp(),
    )
    db.add(rec)
    source_changed = normalized_ref is not None
    if conclusion == "passed":
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D4_VERIFICATION_PASSED",
            changed_fields={"verification_id": str(vid),
                            "root_cause_text": req.root_cause_text, "method": req.method,
                            "source_ref": normalized_ref},
            operated_by=actor_id, factory_id=capa.factory_id,
        ))
    elif conclusion == "failed":
        # created as failed (rare but supported) -> increment
        capa.d4_retry_count = (capa.d4_retry_count or 0) + 1
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D4_VERIFICATION_FAILED",
            changed_fields={"verification_id": str(vid),
                            "root_cause_text": req.root_cause_text, "method": req.method,
                            "retry_count": capa.d4_retry_count, "source_ref": normalized_ref},
            operated_by=actor_id, factory_id=capa.factory_id,
        ))
    else:
        # pending: source_ref change (establish) must be audited
        if source_changed:
            db.add(AuditLog(
                table_name="capa_eightd", record_id=capa.report_id,
                action="D4_VERIFICATION_UPDATED",
                changed_fields={"verification_id": str(vid), "source_ref": normalized_ref,
                                "old_source_ref": None},
                operated_by=actor_id, factory_id=capa.factory_id,
            ))
    if source_changed:
        db.add(_linkage_audit(capa, capa.fmea_ref_id, normalized_ref["cause_node_id"],
                              _LINKAGE_SOURCE_D4, actor_id))
    issued = False
    if req.source_declaration is not None:
        try:
            await db.flush()
            await db.refresh(rec)
            issued = await provenance.issue_source_proof(db, report=capa, verification=rec,
                actor_id=actor_id, declaration=req.source_declaration) is not None
        except Exception:
            await db.rollback()
            raise
    await db.commit()
    await db.refresh(rec)
    rec.source_proof_issued = issued
    return rec


async def list_verifications(db: AsyncSession, capa):
    result = await db.execute(
        select(CapaRootCauseVerification)
        .where(CapaRootCauseVerification.capa_id == capa.report_id,
               CapaRootCauseVerification.factory_id == capa.factory_id)
        .order_by(CapaRootCauseVerification.created_at.desc()))
    return list(result.scalars().all())


async def update_verification(db: AsyncSession, capa, vid, req: VerificationUpdate, user):
    # Parent-before-child lock ordering prevents a reviewed CAPA from being
    # changed by a stale verification row.
    actor_id = user.user_id
    capa = await lock_current_material_write(
        db, capa, actor_id, PermissionLevel.EDIT
    )
    # lock the verification row to serialize concurrent transitions of the same record (dedupe)
    rec = await db.scalar(select(CapaRootCauseVerification).where(
        CapaRootCauseVerification.verification_id == vid,
        CapaRootCauseVerification.capa_id == capa.report_id,
        CapaRootCauseVerification.factory_id == capa.factory_id,
    ).with_for_update())
    if rec is None:
        raise LookupError("verification not found")
    # use exclude_unset to distinguish "omitted" from "explicit null": PATCH {method: null} must clear, not be skipped as omitted
    updates = req.model_dump(exclude_unset=True)
    old_conclusion = rec.conclusion
    old_source_ref = rec.source_ref
    if "source_ref" in updates:
        new_ref = await _normalize_and_validate_source_ref(db, capa, updates["source_ref"])
        if new_ref is not None:
            # Do not dirty the child before source waits and current authority.
            capa = await current_capa_actor_target(db, actor_id, capa.report_id, PermissionLevel.EDIT)
    if "method" in updates:
        rec.method = updates["method"]
    if "result" in updates:
        rec.result = updates["result"]
    if "evidence_attachments" in updates:
        # column is NOT NULL (default []): explicit null clears to [] to avoid IntegrityError/500
        rec.evidence_attachments = updates["evidence_attachments"] or []
    source_ref_changed = False
    if "source_ref" in updates:
        if new_ref != old_source_ref:
            rec.source_ref = new_ref
            source_ref_changed = True
    if "conclusion" in updates and updates["conclusion"] is not None:
        rec.conclusion = updates["conclusion"]
    # is_verified derived
    rec.is_verified = (rec.conclusion == "passed")
    if rec.is_verified:
        rec.verified_by = actor_id
        rec.verified_at = func.now()
    else:
        rec.verified_by = None
        rec.verified_at = None
    if rec.is_verified:
        _assert_verified_has_details(rec.method, rec.result, rec.evidence_attachments)
    # conclusion→failed transition increments retry_count (transitions only, no double counting; locking the capa row prevents lost counts across records)
    conclusion_transitioned = False
    if old_conclusion != "failed" and rec.conclusion == "failed":
        capa.d4_retry_count = (capa.d4_retry_count or 0) + 1
        passed_fields = {
            "verification_id": str(vid),
            "method": rec.method,
            "root_cause_text": rec.root_cause_text,
            "retry_count": capa.d4_retry_count,
            "source_ref": rec.source_ref,
        }
        # Spec §5.2: conclusion transition event carries final source_ref and
        # old_source_ref when Cause also changed in the same PATCH.
        if source_ref_changed:
            passed_fields["old_source_ref"] = old_source_ref
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D4_VERIFICATION_FAILED",
            changed_fields=passed_fields,
            operated_by=actor_id, factory_id=capa.factory_id,
        ))
        conclusion_transitioned = True
    elif old_conclusion != "passed" and rec.conclusion == "passed":
        passed_fields = {
            "verification_id": str(vid),
            "method": rec.method,
            "root_cause_text": rec.root_cause_text,
            "source_ref": rec.source_ref,
        }
        if source_ref_changed:
            passed_fields["old_source_ref"] = old_source_ref
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D4_VERIFICATION_PASSED",
            changed_fields=passed_fields,
            operated_by=actor_id, factory_id=capa.factory_id,
        ))
        conclusion_transitioned = True
    if source_ref_changed:
        # UPDATED only when there is no conclusion transition (design §5.2):
        # simultaneous conclusion+Cause is carried on PASSED/FAILED alone.
        if not conclusion_transitioned:
            db.add(AuditLog(
                table_name="capa_eightd", record_id=capa.report_id,
                action="D4_VERIFICATION_UPDATED",
                changed_fields={"verification_id": str(vid), "source_ref": rec.source_ref,
                                "old_source_ref": old_source_ref},
                operated_by=actor_id, factory_id=capa.factory_id,
            ))
        # LINKAGE only on establish/change (not clear). cleared → rec.source_ref is None.
        if rec.source_ref is not None:
            db.add(_linkage_audit(capa, capa.fmea_ref_id, rec.source_ref["cause_node_id"],
                                  _LINKAGE_SOURCE_D4, actor_id))
    from app.services.capa_d4_provenance import invalidate_verification_proofs
    await invalidate_verification_proofs(db, vid)
    await db.commit()
    await db.refresh(rec)
    return rec
