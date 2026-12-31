"""Employee-authorized preparation inside one task. Never a module command."""
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_runtime_event import AgentProjectionReceipt, AgentResult, AgentResultReceipt
from app.models.agent_task import AgentInvestigationDraft as Draft, AgentRun
from app.models.audit import AuditLog
from app.models.capa import CapaRootCauseVerification
from app.models.control_plan import ControlPlanItem
from app.models.supplier import SupplierEvaluation
from app.services import capa_agent_projection as capa
from app.services.agent_runtime import (
    control_authority_fence as fence, evidence_readers, investigation_review,
    readonly_delivery, runtime_access, task_service,
)
from app.services.agent_runtime.draft_requests import _require_usable_task


class _StaleVersion(ValueError):
    """An authorized result has been superseded by new evidence."""


async def _authorized(db, scope, task_id, *, lock=True):
    loader = task_service.lock_owned_task_for_draft if lock else task_service.get_task_for_view
    task = await loader(db, scope, task_id)
    installation = await db.get(AgentPluginInstallation, task.preferred_installation_id, populate_existing=True)
    if not installation or not installation.enabled:
        raise PermissionError
    if lock:
        await fence.lock_control_target(db, task)
        await fence.lock_employee_acl(db, [task.executor_user_id])
        await fence.lock_restart_grants(db, task, installation)
        verification = CapaRootCauseVerification
        await fence.lock_nowait(db, select(verification.verification_id).where(
            verification.capa_id == task.target_capa_id).order_by(verification.verification_id))
    await task_service._task_start_access(db, scope)
    _require_usable_task(task)
    authority = await runtime_access.authorize_task(db, task, installation)
    return task, installation, authority


async def _evidence(db, context, source, *, lock):
    task, _, authority = context
    capability = source["projection_id"]
    record_id = UUID(source["source_object_id"])
    # Integration receipts don't retain the exact lookup needed to reproduce
    # their version. Never silently discard a source from a mixed result.
    spec = evidence_readers.QUALITY.get(capability)
    if not spec or record_id not in authority.evidence_objects.get(capability, ()):
        raise PermissionError
    if lock:
        await fence.lock_nowait(db, select(spec.key).where(spec.key == record_id))
        if capability == "supplier.read_quality":
            await fence.lock_nowait(db, select(SupplierEvaluation.eval_id).where(
                SupplierEvaluation.supplier_id == record_id).order_by(SupplierEvaluation.eval_id))
        if capability == "cp.read_characteristics":
            await fence.lock_nowait(db, select(ControlPlanItem.item_id).where(
                ControlPlanItem.cp_id == record_id).order_by(ControlPlanItem.item_id))
    line = authority.target_product_line_code
    body = await evidence_readers.read_evidence(
        db.info.get("tenant_binding"), capability, record_id, task.factory_id, line, None)
    digest = capa.projection_digest(evidence_readers.evidence_projection(
        body, capability, task.target_capa_id, record_id, task.factory_id, line, None))
    if digest != source["projection_digest"]:
        raise _StaleVersion
    record, = body["records"]
    if capability == "iqc.read_inspection":
        fields = (("批次", "lot_no"), ("抽检", "sample_qty"), ("不良", "defect_qty"), ("判定", "inspection_result"))
        return " · ".join([f'IQC {record["inspection_no"]}', *(
            f"{label} {record[key]}" for label, key in fields if record[key] is not None)])
    if capability == "supplier.read_quality":
        return f'供应商 {record["supplier_no"]}'
    label = "PFMEA" if capability == "fmea.read_failure_chain" else "控制计划"
    return f'{label} {record["document_no"]} v{record["version"]}'


async def _proposal(db, scope, context, result_id, *, lock=True):
    task, installation, authority = context
    if lock:
        # Prevent the receipt set, payload and versions changing between the
        # last source check and the write. Never lock another task's result.
        found = await fence.lock_nowait(db, select(AgentResult.result_id).where(
            AgentResult.task_id == task.task_id, AgentResult.result_id == result_id))
        if found.scalar_one_or_none() is None:
            raise LookupError
        await fence.lock_nowait(db, select(AgentProjectionReceipt.receipt_id)
            .join(AgentResultReceipt, AgentResultReceipt.receipt_id == AgentProjectionReceipt.receipt_id)
            .where(AgentResultReceipt.result_id == result_id, AgentProjectionReceipt.task_id == task.task_id)
            .order_by(AgentProjectionReceipt.receipt_id))
    result = await readonly_delivery.get_result_for_view(db, scope, task.task_id, result_id)
    run = await db.get(AgentRun, UUID(result["run_id"]), populate_existing=True)
    if (not run or run.task_id != task.task_id or run.installation_id != installation.installation_id
            or run.plugin_version != installation.plugin_version):
        raise PermissionError
    binding = db.info.get("tenant_binding")
    receipts = [s["receipt_id"] for s in result["sources"]]
    await readonly_delivery.admit_historical_sources(
        db, scope, task, run.run_id, [UUID(key) for key in receipts], binding.generation if binding else 0)
    projection = await capa.build_masked_d4_projection(task.target_capa_id, binding=binding)
    if projection["status"] != "D4_ROOT_CAUSE" or projection["product_line_code"] != authority.target_product_line_code:
        raise ValueError("Report changed")
    if not any(s["projection_id"] == capa.PROJECTION_ID for s in result["sources"]):
        raise PermissionError
    references = [f'{projection["document_no"]} · D4 · {projection["updated_at"]}']
    for source in result["sources"]:
        if source["projection_id"] == capa.PROJECTION_ID:
            if projection["projection_digest"] != source["projection_digest"]:
                raise _StaleVersion
        else:
            references.append(await _evidence(db, context, source, lock=lock))
    payload = result["payload"]
    material = dict(document_no=projection["document_no"], receipts=receipts, references=references,
                    evidence=payload["support"], opposition=payload["opposition"],
                    follow_up=payload["missing_information"])
    if not any(text.strip() for key in ("evidence", "opposition", "follow_up") for text in material[key]):
        raise ValueError("Empty material")
    digest = capa.projection_digest(dict(result=result, material=material, plugin_version=installation.plugin_version,
                                         installation=str(installation.installation_id),
                                         credential_epoch=installation.credential_epoch))
    # A time-limited grant can expire while reading a large set of sources.
    latest = await runtime_access.authorize_task(db, task, installation)
    if latest.evidence_objects != authority.evidence_objects or latest.trial != authority.trial:
        raise PermissionError
    return digest, material


def _audit(db, task, draft, action, model=None):
    db.add(AuditLog(table_name=Draft.__tablename__, record_id=draft.draft_id, action=action,
        operated_by=task.executor_user_id, factory_id=task.factory_id,
        changed_fields=dict(task_id=str(task.task_id), result_id=str(draft.result_id),
                            approval_mode=draft.approval_mode, status=draft.status, review=draft.review,
                            source_digest=draft.source_digest, policy=investigation_review.POLICY, model=model)))


def _output(draft, proposal):
    digest, material = proposal
    if digest != draft.source_digest or (draft.status == "saved" and draft.material != material):
        raise _StaleVersion
    return dict(draft_id=draft.draft_id, task_id=draft.task_id, result_id=draft.result_id,
                approval_mode=draft.approval_mode, status=draft.status, review=draft.review,
                created_at=draft.created_at, source_digest=digest, **material)


async def _finish(db, task, draft, proposal, status, *, model=None):
    if status == "saved":
        draft.material = proposal[1]
    draft.status = status
    _audit(db, task, draft, "AGENT_INVESTIGATION_" + status.upper(), model)
    response = _output(draft, proposal)
    await db.commit()
    return response


async def _live(db, scope, task_id, draft_id, *, lock=True):
    context = await _authorized(db, scope, task_id, lock=lock)
    draft = await db.scalar(select(Draft).where(Draft.task_id == task_id, Draft.draft_id == draft_id)
                            .execution_options(populate_existing=True))
    if draft is None:
        raise LookupError
    proposal = await _proposal(db, scope, context, draft.result_id, lock=lock)
    _output(draft, proposal)
    return context[0], draft, proposal


async def request_draft(db, scope, task_id, body):
    context = await _authorized(db, scope, task_id)
    task = context[0]
    existing = await db.scalar(select(Draft).where(
        Draft.task_id == task_id, Draft.idempotency_key == body.idempotency_key))
    if existing:
        if (existing.result_id, existing.approval_mode) != (body.result_id, body.expected_mode):
            raise ValueError("Key reused")
        return _output(existing, await _proposal(db, scope, context, body.result_id))
    if task.approval_mode != body.expected_mode:
        raise ValueError("Mode changed")
    proposal = await _proposal(db, scope, context, body.result_id)
    review = {"auto": "reviewing", "manual": "manual", "full": "direct"}[task.approval_mode]
    draft_id = uuid4()
    draft = Draft(draft_id=draft_id, task_id=task_id, result_id=body.result_id,
                  approval_mode=task.approval_mode, idempotency_key=body.idempotency_key,
                  status="reviewing" if review == "reviewing" else "pending",
                  review=review, source_digest=proposal[0])
    db.add(draft)
    _audit(db, task, draft, "REQUEST_AGENT_INVESTIGATION")
    await db.flush()
    if review != "reviewing":
        return await _finish(db, task, draft, proposal, "saved" if review == "direct" else "pending")

    # Freeze the request before releasing all business locks for Pi. A replay
    # can only observe that request, never initiate a second review.
    await db.commit()
    material = proposal[1]
    facts = dict(operation="append_private_investigation", owner_authorized=True, module_writes=0,
                 task_status=task.status, stage="D4", notifications=0, sharing=False,
                 receipts=len(material["receipts"]), support=len(material["evidence"]),
                 opposition=len(material["opposition"]), follow_up=len(material["follow_up"]))

    async def guard():
        current, row, _ = await _live(db, scope, task_id, draft_id, lock=False)
        if row.status != "reviewing" or current.status != facts["task_status"]:
            raise PermissionError
        await db.commit()

    review, model = await investigation_review.assess(db, task.executor_user_id, facts, guard)
    task, draft, proposal = await _live(db, scope, task_id, draft_id)
    if draft.status != "reviewing" or task.status != facts["task_status"]:
        raise ValueError("Review superseded")
    draft.review = review
    status = {"allow": "saved", "clear": "saved", "deny": "rejected"}.get(review, "pending")
    return await _finish(db, task, draft, proposal, status, model=model)


async def decide(db, scope, task_id, draft_id, body):
    task, draft, proposal = await _live(db, scope, task_id, draft_id)
    status = {"save": "saved", "reject": "rejected", "cancel": "cancelled"}[body.decision]
    if draft.status == status:
        return _output(draft, proposal)
    if draft.status != "pending" and not (draft.status == "reviewing" and status == "cancelled"):
        raise ValueError("Not pending")
    return await _finish(db, task, draft, proposal, status)


async def list_drafts(db, scope, task_id, page, page_size):
    context = await _authorized(db, scope, task_id)
    query = select(Draft).where(Draft.task_id == task_id)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await db.scalars(query.order_by(Draft.created_at.desc(), Draft.draft_id)
                            .offset((page - 1) * page_size).limit(page_size))).all()
    proposals = {}
    items = []
    for row in rows:
        try:
            if row.result_id not in proposals:
                proposals[row.result_id] = await _proposal(db, scope, context, row.result_id)
            items.append(_output(row, proposals[row.result_id]))
        except _StaleVersion:
            # A stale version must not prevent opening a newer valid request.
            continue
    return dict(items=items, page=page, page_size=page_size, total=total)
