"""Employee-selected, exact-object evidence for the pinned local metadata worker."""
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginGrant
from app.models.agent_runtime_event import AgentResult
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.supplier import Supplier
from app.schemas.agent_iqc_evidence import EvidenceOption, EvidenceOptions, InspectionOption
from app.services.agent.permissions.catalog import EVIDENCE_MODULES
from app.services.agent_runtime import evidence_readers, readonly_delivery, runtime_access, task_service
from app.services.agent_runtime.deployment_profiles import METADATA_PROFILE
from app.services.capa_agent_projection import projection_digest
from app.services.iqc_inventory_service import has_amended_inspection

IQC = "iqc.read_inspection"
SUPPLIER = "supplier.read_quality"
PFMEA = "fmea.read_failure_chain"
CP = "cp.read_characteristics"
KINDS = {IQC: "IQC", SUPPLIER: "供应商", PFMEA: "PFMEA", CP: "控制计划"}
INSTRUCTION = "按已核对的来料异常清单只读取证。等待固定执行器领取，结果以任务活动中的来源回执为准。"
MARKER = "iqc_review_v1"


@dataclass(frozen=True)
class Source:
    capability: str
    object_id: UUID
    option: EvidenceOption


def granted_objects(grants):
    objects = {cap: set() for cap in KINDS}
    for grant in grants:
        if grant.capability_id in objects:
            objects[grant.capability_id].update(UUID(v) for v in grant.object_ids)
    return objects


async def _choices(db, target, trial, allowed, inspection_id=None, *, lock=False):
    if trial is None or trial.profile != METADATA_PROFILE or not allowed.get(IQC):
        return {}
    binding = db.info["tenant_binding"]
    factory, line = target.factory_id, target.product_line_code

    async def rows(query):
        if lock:
            query = query.with_for_update(read=True)
        return (await db.execute(query)).all()

    def source(cap, row, label):
        version = projection_digest({
            "admission": trial.binding_sha256, "generation": binding.generation,
            "tenant": str(binding.tenant_id), "report": str(target.report_id),
            "capability": cap, "fields": [str(value) for value in row],
        })
        return Source(cap, row[0], EvidenceOption(kind=KINDS[cap], label=label, version=version))

    reports = await rows(select(CAPAEightD.fmea_ref_id, CAPAEightD.supplier_id).where(
        CAPAEightD.report_id == target.report_id, CAPAEightD.factory_id == factory,
        CAPAEightD.product_line_code == line, CAPAEightD.status.in_(("D4_ROOT_CAUSE", "D4_ANALYSIS"))))
    if not reports:
        return {}
    report = reports[0]
    iqc = IqcInspection
    query = select(iqc.inspection_id, iqc.inspection_no, iqc.lot_no, iqc.part_no, iqc.supplier_id,
                   iqc.sample_qty, iqc.defect_qty, iqc.judged_at, iqc.updated_at).where(
        iqc.inspection_id.in_(allowed[IQC]), iqc.linked_capa_id == target.report_id,
        iqc.factory_id == factory, iqc.product_line_code == line,
        iqc.status.in_(("judged", "closed")), iqc.inspection_result == "rejected",
        iqc.judged_by.is_not(None), iqc.judged_at.is_not(None),
        ~select(IqcInventoryEvent.event_id).where(IqcInventoryEvent.inspection_id == iqc.inspection_id,
            IqcInventoryEvent.kind == "amendment").exists())
    if inspection_id is not None:
        query = query.where(iqc.inspection_id == inspection_id)
    if report.supplier_id is not None:
        query = query.where(iqc.supplier_id == report.supplier_id)
    inspections = await rows(query.order_by(iqc.inspection_no))
    # A correction can commit while the row lock is being acquired.
    if not inspections or (lock and await has_amended_inspection(db, [i.inspection_id for i in inspections])):
        return {}
    suppliers = {row.supplier_id: source(SUPPLIER, row, f"{row.supplier_no} · 检验单供方")
        for row in await rows(select(Supplier.supplier_id, Supplier.supplier_no, Supplier.updated_at).where(
            Supplier.supplier_id.in_({item.supplier_id for item in inspections} & allowed.get(SUPPLIER, set())),
            Supplier.factory_id == factory, Supplier.product_scope == line))}
    related = []
    if report.fmea_ref_id in allowed.get(PFMEA, ()):
        fmea = FMEADocument
        for row in await rows(select(fmea.fmea_id, fmea.document_no, fmea.version, fmea.lock_version,
                fmea.updated_at).where(fmea.fmea_id == report.fmea_ref_id, fmea.factory_id == factory,
                fmea.product_line_code == line, fmea.status == "approved", fmea.fmea_type == "PFMEA")):
            related.append(source(PFMEA, row, f"{row.document_no} v{row.version} · 8D 关联，已批准"))
    if related and allowed.get(CP):
        cp = ControlPlan
        for row in await rows(select(cp.cp_id, cp.document_no, cp.version, cp.lock_version, cp.updated_at,
                cp.fmea_ref_id, cp.source_fmea_version_id).where(cp.cp_id.in_(allowed[CP]), cp.fmea_ref_id == report.fmea_ref_id,
                cp.factory_id == factory, cp.product_line_code == line, cp.status == "approved")
                .order_by(cp.document_no)):
            related.append(source(CP, row, f"{row.document_no} v{row.version} · 引用该 PFMEA，已批准"))

    result = {}
    for row in inspections:
        if not row.lot_no or not row.part_no:
            continue
        label = f"{row.inspection_no} · {row.part_no} · 批次 {row.lot_no} · 拒收"
        if row.sample_qty is not None:
            label += f" · 抽检 {row.sample_qty} 件，不合格 {row.defect_qty} 件"
        sources = [source(IQC, row, label)]
        if row.supplier_id in suppliers:
            sources.append(suppliers[row.supplier_id])
        result[row.inspection_id] = [*sources, *related]
    return result


async def _preview_access(db, scope, query):
    levels, factories, lines = await task_service._task_start_access(db, scope)
    target = await task_service._target(db, query.report_id, factories, lines)
    plugin, manifest = await task_service._installation(db, query.installation_id)
    trial = task_service.trial_for_target(db, plugin, scope.user.user_id, target)
    if trial is None or trial.profile != METADATA_PROFILE:
        return target, trial, {}
    grants = (await db.scalars(select(AgentPluginGrant).where(
        AgentPluginGrant.installation_id == plugin.installation_id,
        AgentPluginGrant.enabled.is_(True)).execution_options(populate_existing=True))).all()
    derived, ready = task_service._read_grants(None, target, manifest, levels, factories, lines, grants,
        trial=trial, evidence_scopes=await evidence_readers.grant_scopes(db, grants))
    return target, trial, granted_objects(derived) if ready else {}


async def options(db, scope, query):
    target, trial, allowed = await _preview_access(db, scope, query)
    choices = await _choices(db, target, trial, allowed, query.inspection_id)
    if choices:
        # An authorized preview can wait on business reads. Never deliver a
        # stale projection after losing a role, object grant or trial admission.
        fresh, admission, current = await _preview_access(db, scope, query)
        if (fresh != target or admission != trial or any(
                s.object_id not in current.get(s.capability, ()) for rows in choices.values() for s in rows)):
            return EvidenceOptions(items=[])
    return EvidenceOptions(items=[InspectionOption(inspection_id=key, sources=[s.option for s in sources])
                                   for key, sources in choices.items()])


def fingerprint(inspection_id, reviewed):
    return projection_digest({"inspection_id": str(inspection_id), MARKER: sorted(reviewed)})


async def recorded_review(db, task):
    # Server-written creation receipt only. Neither instructions nor later messages opt in.
    return await db.scalar(select(AuditLog.changed_fields[MARKER].astext).where(
        AuditLog.table_name == "agent_tasks", AuditLog.record_id == task.task_id,
        AuditLog.operated_by == task.initiator_id, AuditLog.action == "CREATE_AGENT_TASK"))


async def check_reviewed_history(db, task, receipts):
    ids = [r.source_object_id for r in receipts if r.projection_id == IQC]
    if not ids or not await recorded_review(db, task):
        return
    binding = db.info.get("tenant_binding")
    if (binding is None or any(r.tenant_generation != binding.generation for r in receipts)
            or len(ids) != 1 or await has_amended_inspection(db, ids)
            or await db.scalar(select(IqcInspection.linked_capa_id).where(
                IqcInspection.inspection_id == ids[0])) != task.target_capa_id):
        raise PermissionError("Source unavailable")


async def pin_review(db, target, trial, grants, request):
    choices = await _choices(db, target, trial, granted_objects(grants), request.inspection_id, lock=True)
    selected = [s for s in choices.get(request.inspection_id, []) if s.option.version in request.reviewed]
    capabilities = {s.capability for s in selected}
    if (len(selected) != len(request.reviewed) or IQC not in capabilities
            or (CP in capabilities and PFMEA not in capabilities)):
        raise ValueError("Review unavailable")
    narrowed = []
    for grant in grants:
        if grant.capability_id in EVIDENCE_MODULES:
            grant.object_ids = [str(s.object_id) for s in selected
                                if s.capability == grant.capability_id and str(s.object_id) in grant.object_ids]
            if not grant.object_ids:
                continue
        narrowed.append(grant)
    return narrowed


async def _current_selection(db, current, expected):
    # Exact task grants are the upper bound. Losing any checked object invalidates
    # the review, even when other objects in that module remain visible.
    levels, factories, lines = await task_service._current_access(db, current.scope)
    if levels.get(Module.AGENT_TASK, PermissionLevel.NONE) < PermissionLevel.CREATE:
        return []
    target = await task_service._target(db, current.task.target_capa_id, factories, lines)
    choices = await _choices(db, target, current.trial, current.evidence_objects, lock=True)
    if len(choices) != 1:
        return []
    inspection_id, sources = next(iter(choices.items()))
    if fingerprint(inspection_id, [s.option.version for s in sources]) != expected:
        return []
    return sources


async def save_worker_result(db, identity, body):
    """Keep the worker response intact. Only an explicit review adds a later activity result."""
    if identity.trial is None or identity.trial.profile != METADATA_PROFILE:
        return await readonly_delivery.save_result(db, identity, body)
    expected = await recorded_review(db, identity.task)
    if expected is None:
        return await readonly_delivery.save_result(db, identity, body)

    epoch = identity.run.lease_epoch
    worker_key = "readonly-8d-result-v1" + (f"-epoch-{epoch}" if epoch != 1 else "")
    if (body.idempotency_key != worker_key or identity.run.accepted_message_seq < 1
            or len(set(body.receipt_ids)) != 2):
        raise PermissionError("Metadata result required")
    # Serialize retries under the normal run lock. Commit the worker result,
    # reviewed receipts and final activity pointer as one unit.
    primary = await readonly_delivery.save_result(db, identity, body, commit=False)
    if any(row["projection_id"] != task_service.TARGET_SUMMARY for row in primary["sources"]):
        raise PermissionError("Metadata result required")

    current = await runtime_access.refresh_runtime_identity(db, identity)
    key = f"iqc-evidence-v1-epoch-{epoch}"
    existing = await db.scalar(select(AgentResult.result_id).where(
        AgentResult.run_id == current.run.run_id, AgentResult.idempotency_key == key))
    if existing is not None:
        await db.commit()
        return primary
    selected = await _current_selection(db, current, expected)
    if not selected:
        # Do not disclose which object or permission changed.
        await readonly_delivery.save_result(db, current, {
            "idempotency_key": key, "receipt_ids": body.receipt_ids,
            "payload": {"explanations": ["未完成来料取证。请重新核对当前可用的依据并发起新任务。"]},
        })
        return primary

    receipts = []
    support = []
    for source in selected:
        projection = await readonly_delivery.get_evidence_context(
            db, current, source.capability, source.object_id, commit=False)
        receipts.append(projection["receipt_id"])
        record = projection["records"][0]
        if source.capability == IQC:
            label = f'{record["inspection_no"]} · 批次 {record["lot_no"]} · 拒收'
            if record["sample_qty"] is not None:
                label += f' · 抽检 {record["sample_qty"]} 件，不合格 {record["defect_qty"]} 件'
        elif source.capability == SUPPLIER:
            label = f'{record["supplier_no"]} · 读取到 {len(record["evaluations"])} 条评价记录'
        elif source.capability == PFMEA:
            label = f'{record["document_no"]} v{record["version"]} · 已批准'
        else:
            label = f'{record["document_no"]} v{record["version"]} · {record["characteristic_count"]} 项特性'
        support.append(f"{source.option.kind} · {label}")
    await readonly_delivery.record_event(db, current, {
        "idempotency_key": key, "event_type": "query_completed", "receipt_ids": receipts,
        "payload": {"stage": "来料异常取证", "completed": len(receipts), "total": len(receipts)},
    }, commit=False)
    # Keep the second query event scoped to its own reads. The combined
    # result also needs the two verified D4 sources from this exact run.
    await readonly_delivery.save_result(db, current, {
        "idempotency_key": key, "receipt_ids": [*body.receipt_ids, *receipts],
        "payload": {
            "explanations": ["已按核对清单读取来料异常依据。根因仍需验证，草稿须单独确认。"],
            "support": support,
        },
    })
    return primary
