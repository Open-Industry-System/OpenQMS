"""An employee can save an investigated rejection as a native SCAR draft."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginGrant, AgentPluginInstallation
from app.models.agent_task import AgentSCARDraft
from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier
from app.schemas.agent_plugin import PluginManifest
from app.schemas.scar import SCARDraftFacts
from app.services import scar_service
from app.services.agent.permissions.access import authorize
from app.services.agent.permissions.review import can_employee_approve
from app.services.agent.permissions.types import AccessAttempt, Grant
from app.services.agent_runtime import evidence_readers, readonly_delivery, runtime_access, task_service
from app.services.capa_agent_projection import projection_digest
from app.services.iqc_inventory_service import has_amended_inspection
from app.services.scar_agent_capabilities import SCAR_DRAFT

READ_CAPABILITY = "iqc.read_inspection"
DRAFTABLE_TASKS = {"ready", "paused", "completed"}


async def _scope(db, scope, task):
    levels, factories, lines = await task_service._current_access(db, scope)
    report = await task_service._target(db, task.target_capa_id, factories, lines)
    if report.factory_id != task.factory_id:
        raise PermissionError("Task target unavailable")
    return levels, factories, lines, report.product_line_code


async def _command_authority(db, scope, task, supplier_id):
    levels, factories, lines, line = await _scope(db, scope, task)
    if levels.get(Module.SCAR, PermissionLevel.NONE) < PermissionLevel.EDIT:
        raise PermissionError("Current SCAR edit permission required")
    supplier_id_in_scope = await db.scalar(select(Supplier.supplier_id).where(
        Supplier.supplier_id == supplier_id, Supplier.factory_id == task.factory_id,
        Supplier.product_scope == line, Supplier.status == "approved",
    ).with_for_update(read=True))
    if supplier_id_in_scope is None:
        raise LookupError("Supplier unavailable")

    plugin = await db.scalar(select(AgentPluginInstallation).where(
        AgentPluginInstallation.installation_id == task.preferred_installation_id,
        AgentPluginInstallation.enabled.is_(True),
    ).execution_options(populate_existing=True))
    if plugin is None or SCAR_DRAFT.id not in PluginManifest.model_validate(plugin.manifest).optional_capabilities:
        raise PermissionError("SCAR draft capability unavailable")

    grants = (await db.scalars(select(AgentPluginGrant).where(
        AgentPluginGrant.installation_id == plugin.installation_id, AgentPluginGrant.capability_id == SCAR_DRAFT.id,
        AgentPluginGrant.enabled.is_(True),
    ).with_for_update(read=True).execution_options(populate_existing=True))).all()
    now = datetime.now(UTC)
    pinned = Grant(SCAR_DRAFT.id, frozenset({task.factory_id}), frozenset({supplier_id}), frozenset({line}))
    for row in grants:
        grant = runtime_access._grant(row)
        if grant is None or not grant.object_ids or not grant.product_line_codes:
            continue
        attempt = AccessAttempt(SCAR_DRAFT, levels,
            None if factories.accessible_factory_ids is None else frozenset(factories.accessible_factory_ids),
            None if lines.mode == "ALL" else frozenset(lines.codes or []),
            grant, pinned, task.factory_id, supplier_id, line, now,
            identity_bypass_row_level_security=lines.mode == "ALL")
        if authorize(attempt).allowed:
            return levels, line
    raise PermissionError("SCAR draft capability unavailable")


async def _current_evidence(db, scope, task, result_id):
    """A historical result alone doesn't authorize a fresh lookup of its business records."""
    result = await readonly_delivery.get_result_for_view(db, scope, task.task_id, result_id)
    plugin = await db.scalar(select(AgentPluginInstallation).where(
        AgentPluginInstallation.installation_id == task.preferred_installation_id,
        AgentPluginInstallation.enabled.is_(True),
    ).execution_options(populate_existing=True))
    if plugin is None:
        raise PermissionError("Installation unavailable")
    authority = await runtime_access.authorize_task(db, task, plugin)
    for item in result["sources"]:
        if item["projection_id"] in {READ_CAPABILITY, "supplier.read_quality"} and (
            UUID(item["source_object_id"]) not in authority.evidence_objects.get(item["projection_id"], ())
        ):
            raise PermissionError("Evidence unavailable")
    return result


async def _validated_source(db, scope, task, result_id, supplier_id, inspection_id, line, *, require_supplier=False):
    result = await _current_evidence(db, scope, task, result_id)
    if require_supplier and not any(
        source["projection_id"] == "supplier.read_quality" and source.get("source_object_id") == str(supplier_id)
        for source in result["sources"]
    ):
        raise PermissionError("A receipt for the selected supplier is required")
    bound_digests = {source["projection_digest"] for source in result["sources"]
                     if source["projection_id"] == READ_CAPABILITY and source.get("source_object_id") == str(inspection_id)}
    if not bound_digests:
        raise PermissionError("A receipt for the specific IQC inspection is required")
    inspection = await db.scalar(select(IqcInspection).where(
        IqcInspection.inspection_id == inspection_id, IqcInspection.supplier_id == supplier_id,
        IqcInspection.factory_id == task.factory_id, IqcInspection.product_line_code == line,
        IqcInspection.status == "judged", IqcInspection.inspection_result == "rejected",
        IqcInspection.judged_by.is_not(None), IqcInspection.judged_at.is_not(None),
    ).with_for_update(read=True).execution_options(populate_existing=True))
    if inspection is None or not inspection.part_no or not inspection.lot_no:
        raise ValueError("The inspected batch is unavailable or has changed")
    # Amendments are separate ledger events, absent from the original IQC receipt digest.
    if await has_amended_inspection(db, [inspection_id]):
        raise ValueError("The original IQC receipt does not cover amended quantities")
    payload = await evidence_readers.read_evidence(db.info.get("tenant_binding"), READ_CAPABILITY,
        inspection_id, task.factory_id, line, None)
    digest = projection_digest(evidence_readers.evidence_projection(payload, READ_CAPABILITY,
        task.target_capa_id, inspection_id, task.factory_id, line, None))
    if bound_digests != {digest}:
        raise ValueError("The IQC evidence has changed")
    return inspection, digest


def _audit(db, scope, task, draft, action):
    db.add(AuditLog(table_name=draft.__tablename__, record_id=draft.draft_id, action=action,
        factory_id=task.factory_id, operated_by=scope.user.user_id, changed_fields={
            "task_id": str(task.task_id), "supplier_id": str(draft.supplier_id),
            "inspection_id": str(draft.inspection_id), "result_id": str(draft.result_id),
            "scar_id": str(draft.scar_id) if draft.scar_id else None,
            "source_digest": draft.source_digest, "status": draft.status, "approval_mode": draft.approval_mode,
        }))


async def list_drafts(db, scope, task_id):
    task = await task_service.get_task_for_view(db, scope, task_id)
    levels, _, _, line = await _scope(db, scope, task)
    if levels.get(Module.SCAR, PermissionLevel.NONE) < PermissionLevel.VIEW:
        raise PermissionError("Current SCAR view permission required")
    rows = (await db.scalars(select(AgentSCARDraft).join(Supplier,
        Supplier.supplier_id == AgentSCARDraft.supplier_id,
    ).where(AgentSCARDraft.task_id == task_id, Supplier.factory_id == task.factory_id,
        Supplier.product_scope == line,
    ).order_by(AgentSCARDraft.created_at.desc(), AgentSCARDraft.draft_id).limit(50))).all()
    current_levels, _, _, current_line = await _scope(db, scope, task)
    if current_levels.get(Module.SCAR, PermissionLevel.NONE) < PermissionLevel.VIEW or current_line != line:
        raise PermissionError("Current SCAR view permission required")
    visible = []
    for draft in rows:
        try:
            await readonly_delivery.get_result_for_view(db, scope, task_id, draft.result_id)
        except (PermissionError, LookupError):
            continue
        visible.append(draft)
    return {"items": visible}


async def list_batches(db, scope, task_id, result_id):
    """Pair only the inspection and supplier objects visible on the same result."""
    task = await task_service.get_task_for_view(db, scope, task_id)
    levels, _, _, line = await _scope(db, scope, task)
    if levels.get(Module.SCAR, PermissionLevel.NONE) < PermissionLevel.EDIT:
        raise PermissionError("Current SCAR edit permission required")
    result = await _current_evidence(db, scope, task, result_id)

    def objects(capability):
        return {UUID(item["source_object_id"]) for item in result["sources"] if item["projection_id"] == capability}

    iqc = IqcInspection
    rows = (await db.execute(select(
        iqc.inspection_id, iqc.inspection_no, iqc.lot_no, Supplier.supplier_id, Supplier.supplier_no,
    ).join(Supplier, Supplier.supplier_id == iqc.supplier_id).where(
        iqc.inspection_id.in_(objects(READ_CAPABILITY)), Supplier.supplier_id.in_(objects("supplier.read_quality")),
        iqc.factory_id == task.factory_id, iqc.product_line_code == line, iqc.status == "judged",
        iqc.inspection_result == "rejected", iqc.judged_at.is_not(None), iqc.judged_by.is_not(None),
        Supplier.factory_id == task.factory_id, Supplier.product_scope == line, Supplier.status == "approved",
    ).order_by(iqc.inspection_no))).mappings()
    return [dict(row, result_id=result_id) for row in rows if row["lot_no"]]


async def _request_source(db, scope, task_id, request, *, require_supplier=False):
    task = await task_service.lock_owned_task_for_draft(db, scope, task_id)
    if task.status not in DRAFTABLE_TASKS:
        raise ValueError("Task cannot request a draft")
    _, line = await _command_authority(db, scope, task, request.supplier_id)
    inspection, digest = await _validated_source(
        db, scope, task, request.result_id, request.supplier_id, request.inspection_id, line,
        require_supplier=require_supplier,
    )
    return task, inspection, digest


async def preview_draft(db, scope, task_id, request):
    """Prepare editable copy from the signed rejection, without transferring investigation text."""
    _, inspection, _ = await _request_source(db, scope, task_id, request, require_supplier=True)
    sample, defects = inspection.sample_qty, inspection.defect_qty
    batch = f"料号 {inspection.part_no}、批次 {inspection.lot_no}"
    quantity = ""
    if sample is not None and sample > 0 and defects is not None and 0 <= defects <= sample:
        quantity = f"抽检 {sample} 件，其中 {defects} 件不合格。"
    return {
        **request.model_dump(),
        "description": f"来料检验单 {inspection.inspection_no} 记录，{batch}判定为拒收。{quantity}",
        "requested_action": (
            f"请核查{batch}的生产和出货记录，确认受影响范围，反馈库存及在途品的隔离情况。"
            "请提供复检结果、原因分析、纠正措施、责任人和完成日期，并附后续批次的验证记录。"
        ),
    }


async def request_draft(db, scope, task_id, request):
    task, inspection, digest = await _request_source(db, scope, task_id, request)
    previous = await db.scalar(select(AgentSCARDraft).where(
        AgentSCARDraft.task_id == task_id, AgentSCARDraft.idempotency_key == request.idempotency_key,
    ))
    if previous is not None:
        if request.model_dump() != {key: getattr(previous, key) for key in type(request).model_fields}:
            raise ValueError("Request key reused with different arguments")
        return previous

    draft = AgentSCARDraft(draft_id=uuid4(), task_id=task_id, status="pending",
        approval_mode=task.approval_mode, source_digest=digest, part_no=inspection.part_no, lot_no=inspection.lot_no,
        **request.model_dump())
    db.add(draft)
    _audit(db, scope, task, draft, "REQUEST_AGENT_SCAR_DRAFT")
    await db.commit()
    return draft


async def decide_draft(db, scope, task_id, draft_id, request):
    task = await task_service.lock_owned_task_for_draft(db, scope, task_id)
    draft = await db.scalar(select(AgentSCARDraft).where(
        AgentSCARDraft.task_id == task_id, AgentSCARDraft.draft_id == draft_id,
    ))
    if draft is None:
        raise LookupError("Draft unavailable")
    _, line = await _command_authority(db, scope, task, draft.supplier_id)
    decided = "saved" if request.decision == "save" else "cancelled"
    if draft.status == decided:
        await readonly_delivery.get_result_for_view(db, scope, task_id, draft.result_id)
        return draft
    if draft.status != "pending":
        raise ValueError("Draft has already been decided")
    if decided == "saved":
        if task.status not in DRAFTABLE_TASKS:
            raise ValueError("Task cannot save a draft")
        inspection, digest = await _validated_source(
            db, scope, task, draft.result_id, draft.supplier_id, draft.inspection_id, line,
        )
        if (digest, inspection.part_no, inspection.lot_no) != (draft.source_digest, draft.part_no, draft.lot_no):
            raise ValueError("The IQC evidence has changed")
        levels, _, _, current_line = await _scope(db, scope, task)
        if current_line != line or not can_employee_approve(
            SCAR_DRAFT, task.executor_user_id, scope.user.user_id, levels, True, True, True, True,
            requester_id=task.initiator_id,
        ):
            raise PermissionError("Current employee confirmation required")
        scar = await scar_service.stage_scar_draft(
            db, supplier_id=draft.supplier_id, source_type="iqc", source_id=draft.inspection_id,
            description=draft.description, requested_action=draft.requested_action, user_id=scope.user.user_id,
            factory_id=task.factory_id, product_line_code=line, draft_facts=SCARDraftFacts(
                part_no=draft.part_no, lot_numbers=[draft.lot_no], evidence_refs=[str(draft.inspection_id)],
            ),
        )
        draft.scar_id = scar.scar_id
    else:
        await readonly_delivery.get_result_for_view(db, scope, task_id, draft.result_id)
    draft.status = decided
    _audit(db, scope, task, draft, "SAVE_AGENT_SCAR_DRAFT" if decided == "saved" else "CANCEL_AGENT_SCAR_DRAFT")
    await db.commit()
    return draft
