import copy
import hashlib
import uuid
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa import CapaD7NodeAction
from app.models.fmea import FMEADocument
from app.schemas.capa_verification import D7AutoFillRequest, D7NodeActionCreate
from app.services.fmea_service import _apply_fmea_update
from app.services.capa_current_access import current_capa_access, current_capa_target
from app.services.capa_review_guard import lock_capa_parent, assert_reviewed_material_mutable
from app.core.permissions import Module, PermissionLevel
from app.state_machines.eightd_state import EightDState


def recommendation_fingerprint(
    *,
    fmea_id,
    failure_mode_node_id,
    failure_cause_node_id,
    failure_mode_name,
    failure_cause_name,
    match_reason,
    prevention_control_node_id,
    prevention_control_name,
) -> str:
    # Canonical content hash (R11): record + gate call the same function; byte-identical input -> identical output.
    # node_id stable + content fingerprint of name/reason/prevention: FMEA node renamed / recommendation changed / prevention changed -> hash changes -> stale.
    raw = (
        f"{fmea_id}|{failure_mode_node_id}|{failure_cause_node_id or ''}|"
        f"{failure_mode_name}|{failure_cause_name or ''}|{match_reason}|"
        f"{prevention_control_node_id or ''}|{prevention_control_name or ''}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


async def _compute_current_d7_recs(db: AsyncSession, capa) -> list[dict]:
    # Reuse the fmea_docs preloading of the D7 recommend endpoint (canonical scope: the CAPA's own factory + product line)
    # to recompute the current D7 recommendation set. record + gate both call this function so key/hash stay consistent.
    from app.services.capa_service import get_d7_recommendations

    result = await db.execute(
        select(FMEADocument).where(
            FMEADocument.factory_id == capa.factory_id,
            FMEADocument.product_line_code == capa.product_line_code,
        )
    )
    fmea_docs = [
        {"fmea_id": f.fmea_id, "document_no": f.document_no, "graph_data": f.graph_data}
        for f in result.scalars().all()
    ]
    capa_data = {
        "fmea_ref_id": capa.fmea_ref_id,
        "fmea_node_id": capa.fmea_node_id,
        "d4_root_cause": capa.d4_root_cause or "",
        "d5_correction": capa.d5_correction,
        "product_line_code": capa.product_line_code,
    }
    return get_d7_recommendations(
        capa_data, fmea_docs, allowed_product_lines=[capa.product_line_code]
    )


def _find_rec(recs, *, fmea_id, failure_mode_node_id, failure_cause_node_id):
    target_cause = failure_cause_node_id or ""
    for r in recs:
        if (
            r["fmea_id"] == fmea_id
            and r["failure_mode_node_id"] == failure_mode_node_id
            and (r["failure_cause_node_id"] or "") == target_cause
        ):
            return r
    return None


def _hash_for_rec(rec) -> str:
    return recommendation_fingerprint(
        fmea_id=rec["fmea_id"],
        failure_mode_node_id=rec["failure_mode_node_id"],
        failure_cause_node_id=rec["failure_cause_node_id"],
        failure_mode_name=rec["failure_mode_name"],
        failure_cause_name=rec["failure_cause_name"],
        match_reason=rec["match_reason"],
        prevention_control_node_id=rec.get("prevention_control_node_id"),
        prevention_control_name=rec.get("prevention_control_name"),
    )


def _prevention_fields_from_rec(rec):
    """Copy canonical Prevention fields for an action row (confirmed/skipped)."""
    return {
        "prevention_control_node_id": rec.get("prevention_control_node_id"),
        "prevention_control_name_before": rec.get("prevention_control_name"),
        "prevention_control_name_after": rec.get("prevention_control_name"),  # confirmed/skipped: before==after
    }


def _linkage_node_for_rec(rec):
    """Fallback node_id/source for LINKAGE: prevention → cause → mode (first non-null)."""
    if rec.get("prevention_control_node_id"):
        return rec["prevention_control_node_id"], "d7_prevention"
    if rec.get("failure_cause_node_id"):
        return rec["failure_cause_node_id"], "d7_failure_cause"
    return rec["failure_mode_node_id"], "d7_failure_mode"


def _d7_linkage_audit(capa, rec, user_id) -> AuditLog:
    node_id, source = _linkage_node_for_rec(rec)
    return AuditLog(
        table_name="capa_eightd", record_id=capa.report_id,
        action="FMEA_LINKAGE_CREATED",
        changed_fields={
            "capa_id": str(capa.report_id),
            "fmea_id": str(rec["fmea_id"]),
            "node_id": node_id,
            "direction": "8d_to_fmea",
            "source": source,
        },
        operated_by=user_id, factory_id=capa.factory_id,
    )


class ConflictError(Exception):
    """D7 action idempotency conflict (e.g. auto-fill after auto_filled) -- the handler maps it to 409."""


async def _assert_d7_stage(capa) -> None:
    # D7 write operations (confirm/skip/auto-fill) are only allowed in D7_PREVENTION, preventing cross-stage writes
    if capa.status != EightDState.D7_PREVENTION:
        raise ValueError("D7 actions are only allowed in the D7 prevention phase")


async def _fetch_fmea_for_d7(db: AsyncSession, capa, fmea_id, *, lock: bool = False) -> FMEADocument:
    # lock=True -> SELECT ... FOR UPDATE serializes concurrent auto-fill (must lock before reading graph_data,
    # otherwise another transaction could change the FMEA graph between reading the graph and _apply_fmea_update)
    if lock:
        fmea = (await db.execute(
            select(FMEADocument).where(FMEADocument.fmea_id == fmea_id).with_for_update()
        )).scalar_one_or_none()
    else:
        fmea = await db.get(FMEADocument, fmea_id)
    if fmea is None:
        raise LookupError("Target FMEA does not exist")
    if fmea.factory_id != capa.factory_id:
        raise PermissionError("Target FMEA belongs to another plant")
    # product line isolation: the target FMEA must share the CAPA's product line, preventing same-factory cross-product-line writes (bypassing pl_scope)
    if fmea.product_line_code != capa.product_line_code:
        raise PermissionError("Target FMEA belongs to another product line")
    return fmea


async def _current_d7_actor_target(db, capa, actor_id, fmea_level):
    """Resolve both existing module minima from the current server-side actor."""
    levels, factories, lines = await current_capa_access(
        db, SimpleNamespace(user=SimpleNamespace(user_id=actor_id))
    )
    if levels.get(Module.CAPA, PermissionLevel.NONE) < PermissionLevel.EDIT:
        raise PermissionError("Current CAPA permission required")
    capa = await current_capa_target(db, capa.report_id, factories, lines)
    if levels.get(Module.FMEA, PermissionLevel.NONE) < fmea_level:
        raise PermissionError(f"{fmea_level.name} permission required for the fmea module")
    return capa


async def _lock_d7_material_write(db, capa, actor_id, fmea_level):
    # Source authority must precede terminal disclosure, including after a
    # parent wait; the ordinary CAPA-only guard cannot enforce this minimum.
    capa = await _current_d7_actor_target(db, capa, actor_id, fmea_level)
    capa = await lock_capa_parent(db, capa.report_id)
    capa = await _current_d7_actor_target(db, capa, actor_id, fmea_level)
    assert_reviewed_material_mutable(capa)
    return capa


async def record_d7_action(db: AsyncSession, capa, req: D7NodeActionCreate, user) -> CapaD7NodeAction:
    capa = await _lock_d7_material_write(
        db, capa, user.user_id, PermissionLevel.VIEW
    )
    await _assert_d7_stage(capa)
    # rule-engine fallback recommendations have no linked FMEA (fmea_id=None) -- skip FMEA validation, only record confirm/skip
    if req.fmea_id is not None:
        await _fetch_fmea_for_d7(db, capa, req.fmea_id)
    # R13: recompute the current D7 recommendation set and require req's key in it -- prevents stale UI / malicious keys writing dangling actions.
    # key hit -> compute recommendation_hash with the canonical helper; miss -> 400, no action stored.
    current_recs = await _compute_current_d7_recs(db, capa)
    rec = _find_rec(
        current_recs,
        fmea_id=req.fmea_id,
        failure_mode_node_id=req.failure_mode_node_id,
        failure_cause_node_id=req.failure_cause_node_id,
    )
    if rec is None:
        raise ValueError("D7 recommendation key not in current recommendation set")
    rec_hash = _hash_for_rec(rec)
    existing_query = select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa.report_id,
        CapaD7NodeAction.failure_mode_node_id == req.failure_mode_node_id,
        CapaD7NodeAction.failure_cause_node_id == req.failure_cause_node_id,
    )
    if req.fmea_id is None:
        existing_query = existing_query.where(CapaD7NodeAction.fmea_id.is_(None))
    else:
        existing_query = existing_query.where(CapaD7NodeAction.fmea_id == req.fmea_id)
    existing = await db.scalar(existing_query)
    if existing is not None:
        if existing.action == "auto_filled":
            raise ValueError("Already auto-filled; cannot change decision")
        if existing.action == req.action and (existing.reason or None) == (req.reason or None):
            # idempotent: same action + reason unchanged, but still refresh recommendation_hash——
            # if the FMEA node was renamed / the recommendation changed, re-confirming must align the hash with the current rec to avoid a stale lock.
            existing.recommendation_hash = rec_hash
            pv = _prevention_fields_from_rec(rec)
            existing.prevention_control_node_id = pv["prevention_control_node_id"]
            existing.prevention_control_name_before = pv["prevention_control_name_before"]
            existing.prevention_control_name_after = pv["prevention_control_name_after"]
            await db.commit()
            await db.refresh(existing)
            return existing
        old_action = existing.action
        old_reason = existing.reason
        existing.action = req.action
        existing.reason = req.reason
        existing.recommendation_hash = rec_hash
        existing.acted_by = user.user_id
        existing.acted_at = func.now()
        pv = _prevention_fields_from_rec(rec)
        existing.prevention_control_node_id = pv["prevention_control_node_id"]
        existing.prevention_control_name_before = pv["prevention_control_name_before"]
        existing.prevention_control_name_after = pv["prevention_control_name_after"]
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D7_ACTION_CHANGED",
            changed_fields={
                "fmea_id": str(req.fmea_id),
                "failure_mode_node_id": req.failure_mode_node_id,
                "failure_cause_node_id": req.failure_cause_node_id,
                "old_action": old_action, "new_action": req.action,
                "old_reason": old_reason, "new_reason": req.reason,
            },
            operated_by=user.user_id, factory_id=capa.factory_id,
        ))
        if old_action == "skipped" and req.action == "confirmed" and req.fmea_id is not None:
            db.add(_d7_linkage_audit(capa, rec, user.user_id))
        await db.commit()
        await db.refresh(existing)
        return existing
    pv = _prevention_fields_from_rec(rec)
    rec_row = CapaD7NodeAction(
        capa_id=capa.report_id, factory_id=capa.factory_id,
        action=req.action, fmea_id=req.fmea_id,
        failure_mode_node_id=req.failure_mode_node_id,
        failure_cause_node_id=req.failure_cause_node_id,
        match_source=req.match_source, reason=req.reason, acted_by=user.user_id,
        recommendation_hash=rec_hash,
        prevention_control_node_id=pv["prevention_control_node_id"],
        prevention_control_name_before=pv["prevention_control_name_before"],
        prevention_control_name_after=pv["prevention_control_name_after"],
    )
    db.add(rec_row)
    db.add(AuditLog(
        table_name="capa_eightd", record_id=capa.report_id,
        action=f"D7_NODE_{req.action.upper()}",
        changed_fields={
            "fmea_id": str(req.fmea_id),
            "failure_mode_node_id": req.failure_mode_node_id,
            "failure_cause_node_id": req.failure_cause_node_id,
            "match_source": req.match_source, "reason": req.reason,
        },
        operated_by=user.user_id, factory_id=capa.factory_id,
    ))
    if req.fmea_id is not None and req.action == "confirmed":
        db.add(_d7_linkage_audit(capa, rec, user.user_id))
    capa_id = capa.report_id  # capture the scalar for the retry query after rollback (which expires capa)
    try:
        await db.commit()
    except IntegrityError:
        # concurrent confirm/skip on the same node: another transaction inserted first -> ix_capa_d7_node_unique catches it.
        # after rollback return the existing row (idempotent) instead of leaking a 500; re-raise if no existing row (not a dedupe conflict)
        # rollback expires capa; accessing capa.report_id in async raises MissingGreenlet -> use the captured scalar capa_id
        await db.rollback()
        retry_query = select(CapaD7NodeAction).where(
            CapaD7NodeAction.capa_id == capa_id,
            CapaD7NodeAction.failure_mode_node_id == req.failure_mode_node_id,
            CapaD7NodeAction.failure_cause_node_id == req.failure_cause_node_id,
        )
        if req.fmea_id is None:
            retry_query = retry_query.where(CapaD7NodeAction.fmea_id.is_(None))
        else:
            retry_query = retry_query.where(CapaD7NodeAction.fmea_id == req.fmea_id)
        existing = await db.scalar(retry_query)
        if existing is None:
            raise
        return existing
    await db.refresh(rec_row)
    return rec_row


async def list_d7_actions(db: AsyncSession, capa) -> list[CapaD7NodeAction]:
    result = await db.execute(
        select(CapaD7NodeAction)
        .where(CapaD7NodeAction.capa_id == capa.report_id,
               CapaD7NodeAction.factory_id == capa.factory_id)
        .order_by(CapaD7NodeAction.acted_at.desc()))
    return list(result.scalars().all())


async def auto_fill_d7(db: AsyncSession, capa, req: D7AutoFillRequest, user):
    capa = await _lock_d7_material_write(
        db, capa, user.user_id, PermissionLevel.EDIT
    )
    from app.services.capa_d5_measures import require_legacy_d5_only
    await require_legacy_d5_only(db, capa.report_id)
    if not capa.d5_correction:
        raise ValueError("D5 permanent action is empty; cannot auto-fill")
    if req.fmea_id is None or not req.failure_cause_node_id:
        # rule-engine fallback recommendations have no FMEA node and do not support auto-fill (disabled in the UI, rejected here)
        raise ValueError("Rule-engine fallback recommendations cannot be auto-filled into the FMEA")
    await _assert_d7_stage(capa)
    # lock the FMEA row (FOR UPDATE) to serialize concurrent auto-fill; the lock must happen before reading graph_data,
    # otherwise two concurrent requests both read the old graph, both pass the existing-row check, and one commit hits the unique index → 500
    fmea = await _fetch_fmea_for_d7(db, capa, req.fmea_id, lock=True)
    # The source lock can also wait while role grants change. Keep the parent
    # already held, but recheck live CAPA/FMEA authority before source mutation.
    capa = await _current_d7_actor_target(db, capa, user.user_id, PermissionLevel.EDIT)
    # check existing rows first: already auto_filled -> 409 right away; must happen before changing the FMEA graph to avoid polluting the session
    existing = await db.scalar(select(CapaD7NodeAction).where(
        CapaD7NodeAction.capa_id == capa.report_id,
        CapaD7NodeAction.fmea_id == req.fmea_id,
        CapaD7NodeAction.failure_mode_node_id == req.failure_mode_node_id,
        CapaD7NodeAction.failure_cause_node_id == req.failure_cause_node_id,
    ))
    if existing is not None and existing.action == "auto_filled":
        raise ConflictError("Auto-filled")
    # verify the target nodes exist in the graph and the cause->mode CAUSE_OF relation matches, preventing stale/malicious requests from writing dangling edges
    pre_graph = fmea.graph_data or {"nodes": [], "edges": []}
    node_ids = {n.get("id") for n in pre_graph.get("nodes", [])}
    if req.failure_mode_node_id not in node_ids:
        raise ValueError("Target failure mode node not in FMEA graph")
    if req.failure_cause_node_id not in node_ids:
        raise ValueError("Target failure cause node not in FMEA graph")
    if not any(
        e.get("source") == req.failure_cause_node_id
        and e.get("target") == req.failure_mode_node_id
        and e.get("type") == "CAUSE_OF"
        for e in pre_graph.get("edges", [])
    ):
        raise ValueError("No CAUSE_OF relation between failure cause and failure mode")
    # R13: graph after the graph structure check and before mutation, recompute the current D7 recommendation set and require the req key in it.
    # prevents stale UI / malicious keys writing dangling actions; hit -> compute recommendation_hash with the canonical helper.
    current_recs = await _compute_current_d7_recs(db, capa)
    rec_match = _find_rec(
        current_recs,
        fmea_id=req.fmea_id,
        failure_mode_node_id=req.failure_mode_node_id,
        failure_cause_node_id=req.failure_cause_node_id,
    )
    if rec_match is None:
        raise ValueError("D7 recommendation key not in current recommendation set")
    graph = copy.deepcopy(fmea.graph_data or {"nodes": [], "edges": []})
    ctrl_node = None
    name_before = None
    for e in graph["edges"]:
        if e["source"] == req.failure_cause_node_id and e["type"] == "PREVENTED_BY":
            for n in graph["nodes"]:
                if n["id"] == e["target"] and n["type"] == "PreventionControl":
                    ctrl_node = n
                    name_before = n.get("name")
                    break
    is_new = ctrl_node is None
    if is_new:
        ctrl_id = str(uuid.uuid4())
        graph["nodes"].append({
            "id": ctrl_id, "type": "PreventionControl", "name": capa.d5_correction,
            "severity": 1, "occurrence": 1, "detection": 1,
        })
        graph["edges"].append({
            "source": req.failure_cause_node_id, "target": ctrl_id, "type": "PREVENTED_BY",
        })
        ctrl_node = graph["nodes"][-1]
    else:
        ctrl_node["name"] = capa.d5_correction
    # reuse all FMEA side effects (lock_version++/outbox/cache/embedding), do not commit
    await _apply_fmea_update(db, fmea, title=None, graph_data=graph, user_id=user.user_id)
    # Post-mutation hash: prevention now exists/renamed in ctrl_node. Gate recomputes from
    # the mutated FMEA, so the stored hash must reflect the post-mutation prevention value
    # (otherwise the just-auto-filled action is immediately stale and D7 can't advance).
    post_rec = {
        **rec_match,
        "prevention_control_node_id": ctrl_node["id"],
        "prevention_control_name": ctrl_node["name"],
    }
    rec_hash = _hash_for_rec(post_rec)

    if existing is not None:
        # existing.action in {confirmed, skipped} → upgraded to auto_filled (auto_filled already returned 409 above)
        old_action = existing.action
        existing.action = "auto_filled"
        existing.prevention_control_node_id = ctrl_node["id"]
        existing.prevention_control_name_before = name_before
        existing.prevention_control_name_after = capa.d5_correction
        existing.recommendation_hash = rec_hash
        existing.acted_by = user.user_id
        existing.acted_at = func.now()
        rec = existing
        db.add(AuditLog(
            table_name="capa_eightd", record_id=capa.report_id,
            action="D7_ACTION_CHANGED",
            changed_fields={"old_action": old_action, "new_action": "auto_filled",
                            "prevention_control_node_id": ctrl_node["id"]},
            operated_by=user.user_id, factory_id=capa.factory_id,
        ))
    else:
        rec = CapaD7NodeAction(
            capa_id=capa.report_id, factory_id=capa.factory_id,
            action="auto_filled", fmea_id=req.fmea_id,
            failure_mode_node_id=req.failure_mode_node_id,
            failure_cause_node_id=req.failure_cause_node_id,
            match_source=req.match_source,
            prevention_control_node_id=ctrl_node["id"],
            prevention_control_name_before=name_before,
            prevention_control_name_after=capa.d5_correction,
            acted_by=user.user_id,
            recommendation_hash=rec_hash,
        )
        db.add(rec)
    db.add(AuditLog(
        table_name="capa_eightd", record_id=capa.report_id,
        action="D7_AUTO_FILLED_FMEA",
        changed_fields={
            "fmea_id": str(req.fmea_id), "failure_cause_node_id": req.failure_cause_node_id,
            "prevention_control_node_id": ctrl_node["id"],
            "name_before": name_before, "name_after": capa.d5_correction,
        },
        operated_by=user.user_id, factory_id=capa.factory_id,
    ))
    if req.fmea_id is not None:
        db.add(_d7_linkage_audit(capa, {
            "fmea_id": req.fmea_id,
            "prevention_control_node_id": ctrl_node["id"],
            "failure_cause_node_id": req.failure_cause_node_id,
            "failure_mode_node_id": req.failure_mode_node_id,
        }, user.user_id))
    try:
        await db.commit()
    except IntegrityError:
        # concurrent auto-fill: another transaction committed the same (capa, fmea, fm, cause) first -> ix_capa_d7_node_unique catches it
        # hit -> map to 409 after rollback (not 500), consistent with "already auto-filled"
        await db.rollback()
        raise ConflictError("Auto-filled")
    await db.refresh(rec)
    return rec, {
        "prevention_control_node_id": ctrl_node["id"],
        "prevention_control_name_after": capa.d5_correction,
        "is_new_control": is_new,
    }
