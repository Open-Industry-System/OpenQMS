"""Employee review of receipt-bound PFMEA controls, with no plugin write path."""

from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
import hmac
from uuid import UUID

from sqlalchemy import select

from app.config import settings
from app.core.factory_scope import is_factory_visible
from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_runtime_event import AgentProjectionReceipt
from app.models.audit import AuditLog
from app.models.capa import CapaRootCauseVerification
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea_version import FMEAVersion
from app.models.supplier import SupplierEvaluation
from app.schemas.pfmea_control_draft import Confirmation, Proposal, Saved
from app.services import capa_agent_projection, fmea_service, iqc_inventory_service, pfmea_controls, version_service
from app.services.agent.permissions.review import can_employee_approve
from app.services.agent_runtime import control_authority_fence as fence
from app.services.agent_runtime import evidence_readers, pfmea_drafts, readonly_delivery, runtime_access, task_service
from app.services.fmea_agent_capabilities import PFMEA_REVISION_DRAFT

SAVE_ACTION = "SAVE_AGENT_PFMEA_CONTROL"
CP_READ = "cp.read_characteristics"
IQC_READ = "iqc.read_inspection"
PREVIEW_SECONDS = 900


def _version_name(version):
    return f"v{version.major_no}.{version.minor_no}"


async def _authority(db, scope, task, plugin, sources, fmea_id):
    authority = await runtime_access.authorize_task(db, task, plugin)
    for item in sources:
        if "source_object_id" in item and UUID(item["source_object_id"]) not in authority.evidence_objects.get(
                item["projection_id"], ()):
            raise PermissionError("Source unavailable")
    fmea, levels = await pfmea_drafts._command_authority(db, scope, task, fmea_id, check_stage=False)
    if (levels.get(Module.AGENT_TASK, 0) < PermissionLevel.CREATE
            or not can_employee_approve(PFMEA_REVISION_DRAFT, task.executor_user_id, scope.user.user_id,
                                        levels, True, True, True, True, requester_id=task.initiator_id)):
        raise PermissionError("Employee approval unavailable")
    return fmea


async def _lock_sources(db, task, sources):
    """Fail on contention instead of waiting in reverse CP → FMEA lock order."""
    await fence.lock_control_target(db, task)
    for source in sources:
        capability = source["projection_id"]
        if capability == capa_agent_projection.PROJECTION_ID:
            await fence.lock_nowait(db, select(CapaRootCauseVerification.verification_id).where(
                CapaRootCauseVerification.capa_id == task.target_capa_id))
        elif capability in evidence_readers.QUALITY:
            key = evidence_readers.QUALITY[capability].key
            oid = UUID(source["source_object_id"])
            await fence.lock_nowait(db, select(key).where(key == oid))
            if capability == CP_READ:
                await fence.lock_nowait(db, select(ControlPlanItem.item_id).where(ControlPlanItem.cp_id == oid))
            elif capability == "supplier.read_quality":
                await fence.lock_nowait(db, select(SupplierEvaluation.eval_id).where(SupplierEvaluation.supplier_id == oid))


async def _evidence(db, task, fmea, sources):
    """Only reproducible local projections can be cited. No guessed external lookups."""
    # IQC amendments leave the original inspection and its receipt digest intact.
    inspection_ids = {UUID(s["source_object_id"]) for s in sources if s["projection_id"] == IQC_READ}
    if inspection_ids and await iqc_inventory_service.has_amended_inspection(db, inspection_ids):
        raise ValueError("Source changed")
    evidence, receipts = [], []
    binding = db.info.get("tenant_binding")
    for source in sources:
        capability = source["projection_id"]
        if capability == capa_agent_projection.PROJECTION_ID:
            projection = await capa_agent_projection.build_masked_d4_projection(task.target_capa_id, binding=binding)
            digest = projection["projection_digest"]
            label = projection["document_no"]
        elif capability in evidence_readers.QUALITY:
            oid = UUID(source["source_object_id"])
            if capability == pfmea_drafts.READ_CAPABILITY and oid != fmea.fmea_id:
                continue
            body = await evidence_readers.read_evidence(binding, capability, oid, task.factory_id,
                                                         fmea.product_line_code, None)
            digest = capa_agent_projection.projection_digest(evidence_readers.evidence_projection(
                body, capability, task.target_capa_id, oid, task.factory_id, fmea.product_line_code, None))
            record = body["records"][0]
            if capability == IQC_READ:
                sample = record["sample_qty"] if record["sample_qty"] is not None else "未记录"
                label = (f'{record["inspection_no"]} · 批次 {record["lot_no"] or "未记录"} · '
                         f'抽样 {sample} · 不良 {record["defect_qty"]}')
            elif capability == "supplier.read_quality":
                label = record["supplier_no"]
            else:
                label = record["document_no"]
        else:
            continue
        if digest != source["projection_digest"]:
            raise ValueError("Source changed")
        evidence.append(f"{label} · {digest[:12]}")
        receipts.append(source["receipt_id"])
    return evidence, receipts


async def _impact(db, fmea, sources, selected):
    plans = {UUID(s["source_object_id"]) for s in sources if s["projection_id"] == CP_READ}
    query = (select(ControlPlan, ControlPlanItem).join(ControlPlanItem, ControlPlan.cp_id == ControlPlanItem.cp_id)
             .where(ControlPlan.cp_id.in_(plans), ControlPlan.fmea_ref_id == fmea.fmea_id,
                    ControlPlan.factory_id == fmea.factory_id, ControlPlan.product_line_code == fmea.product_line_code,
                    ControlPlanItem.factory_id == fmea.factory_id,
                    ControlPlanItem.source_fmea_node_id.in_(selected.affected_steps))
             .order_by(ControlPlan.cp_id, ControlPlanItem.sort_order, ControlPlanItem.item_id).limit(501))
    impacts, locks = [], []
    for cp, row in await db.execute(query):
        if len(impacts) >= 500:
            raise ValueError("Review scope too large")
        impacts.append(dict(cp_id=str(cp.cp_id), document_no=cp.document_no, version=cp.version,
                            item_id=str(row.item_id), step_id=row.source_fmea_node_id, step_no=row.step_no,
                            characteristic_no=row.characteristic_no, product_characteristic=row.product_characteristic,
                            process_characteristic=row.process_characteristic, special_class=row.special_class,
                            control_method=row.control_method, sample_frequency=row.sample_frequency,
                            reaction_plan=row.reaction_plan))
        locks.append((cp.lock_version, row.source_characteristic_ref))
    return impacts, locks


async def _approved(db, fmea):
    version = await version_service.get_latest_fmea_version(db, fmea.fmea_id)
    if (fmea.status != "approved" or version is None or version.factory_id != fmea.factory_id
            or version.change_type != "approve" or version.minor_no != 0 or version.major_no < 1
            or version.snapshot != fmea.graph_data or not await version_service.verify_fmea_version(db, version.version_id)):
        raise ValueError("Current approved snapshot required")
    return version


async def _saved(db, task, request):
    # The immutable working snapshot and its audit are committed together.
    row = (await db.execute(select(FMEAVersion, AuditLog.changed_fields).join(
        AuditLog, AuditLog.record_id == FMEAVersion.version_id).where(
        AuditLog.table_name == "fmea_versions", AuditLog.action == SAVE_ACTION,
        AuditLog.operated_by == task.initiator_id, AuditLog.correlation_id == task.task_id,
        AuditLog.changed_fields["result_id"].astext == str(request.result_id),
        FMEAVersion.fmea_id == request.fmea_id, FMEAVersion.factory_id == task.factory_id))).one_or_none()
    if row is None:
        return None
    version, fields = row
    if (not await version_service.verify_fmea_version(db, version.version_id)
            or isinstance(request, Confirmation) and fields["confirmation"] != _fingerprint(request)):
        raise ValueError("Already revised")
    return Saved(task_id=task.task_id, result_id=request.result_id, fmea_id=request.fmea_id,
                 version_id=version.version_id, version=_version_name(version), document_no=fields["document_no"])


def _fingerprint(request):
    return version_service.compute_snapshot_hash(request.model_dump(mode="json"))


async def review(db, scope, task_id, request):
    task = await task_service.lock_owned_task_for_draft(db, scope, task_id)
    if task.status not in {"ready", "paused", "completed"} or not is_factory_visible(task.factory_id, scope):
        raise PermissionError("Task unavailable")
    result = await readonly_delivery.get_result_for_view(db, scope, task_id, request.result_id)
    sources = result["sources"]
    if not any(s["projection_id"] == pfmea_drafts.READ_CAPABILITY
               and s.get("source_object_id") == str(request.fmea_id) for s in sources):
        raise PermissionError("Source unavailable")
    binding = db.info.get("tenant_binding")
    generations = (await db.scalars(select(AgentProjectionReceipt.tenant_generation).where(
        AgentProjectionReceipt.receipt_id.in_([UUID(s["receipt_id"]) for s in sources])))).all()
    if set(generations) != {binding.generation if binding else 0}:
        raise PermissionError("Source unavailable")
    plugin = await db.get(AgentPluginInstallation, task.preferred_installation_id)
    await fence.lock_restart_grants(db, task, plugin)
    await _lock_sources(db, task, sources)
    await fence.lock_employee_acl(db, [task.initiator_id])
    fmea = await _authority(db, scope, task, plugin, sources, request.fmea_id)
    context = dict(task_id=task_id, fmea_id=fmea.fmea_id, result_id=request.result_id, document_no=fmea.document_no)
    saved = await _saved(db, task, request)
    if saved:
        if isinstance(request, Confirmation):
            return saved
        if isinstance(request, Proposal):
            raise ValueError("Already revised")
        return dict(**context, title=fmea.title, version_id=saved.version_id, version=saved.version,
                    controls=[], saved=saved)
    version = await _approved(db, fmea)
    evidence, receipts = await _evidence(db, task, fmea, sources)
    choices = pfmea_controls.controls(version.snapshot)
    if not isinstance(request, Proposal):
        await _authority(db, scope, task, plugin, sources, request.fmea_id)
        return dict(**context, title=fmea.title, version_id=version.version_id, version=_version_name(version),
                    controls=[asdict(c) for c in choices])
    targets = [c for c in choices if (c.step_id, c.cause_id, c.control_id) ==
               (request.step_id, request.cause_id, request.control_id)]
    if (version.version_id != request.version_id or len(targets) != 1
            or any(c.kind == targets[0].kind and c.cause_id == request.cause_id
                   and c.name.strip() == request.proposed for c in choices)):
        raise ValueError("Invalid control")
    selected = targets[0]
    graph = pfmea_controls.change_control(version.snapshot, selected, request.proposed)
    impacts, locks = await _impact(db, fmea, sources, selected)
    saving = isinstance(request, Confirmation)
    now = int(datetime.now(UTC).timestamp())
    expires = request.expires_at if saving else now + PREVIEW_SECONDS
    preview = dict(**request.model_dump(mode="json", include=set(Proposal.model_fields)),
                   task_id=str(task_id), document_no=fmea.document_no, version=_version_name(version),
                   control=asdict(selected), evidence=evidence, impacts=impacts, expires_at=expires)
    digest = version_service.compute_snapshot_hash({
        "preview": preview, "locks": locks, "sources": sources, "sha256": version.sha256_hash,
        "actor": str(task.initiator_id), "generation": generations[0], "lock": fmea.lock_version,
        "mode": task.approval_mode, "tenant": str(binding.tenant_id) if binding else None,
    })
    token = hmac.new(settings.SECRET_KEY.encode(), b"pfmea-control-v1:" + digest.encode(), sha256).hexdigest()
    await _authority(db, scope, task, plugin, sources, request.fmea_id)
    if not saving:
        return {**preview, "preview_token": token}
    if expires <= datetime.now(UTC).timestamp() or not hmac.compare_digest(token, request.preview_token):
        raise ValueError("Preview expired")
    revision = await fmea_service.stage_control_revision(
        db, fmea, graph, scope.user.user_id, request.reason, scope=scope)
    db.add(AuditLog(table_name="fmea_versions", record_id=revision.version_id, action=SAVE_ACTION,
                    factory_id=task.factory_id, operated_by=task.initiator_id, correlation_id=task_id,
                    changed_fields={"result_id": str(request.result_id), "document_no": fmea.document_no,
                                    "version_id": str(version.version_id), "receipt_ids": receipts,
                                    "approval_mode": task.approval_mode, "confirmation": _fingerprint(request),
                                    "cause_id": selected.cause_id, "control_id": selected.control_id,
                                    "step_id": selected.step_id, "impact_count": len(impacts)}))
    # Staging may wait on related records. Expiring grants still apply at commit.
    await _authority(db, scope, task, plugin, sources, request.fmea_id)
    if expires <= datetime.now(UTC).timestamp():
        raise ValueError("Preview expired")
    receipt = Saved(**context, version_id=revision.version_id, version=_version_name(revision))
    await db.commit()
    return receipt
