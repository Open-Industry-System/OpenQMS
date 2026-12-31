"""Employee-only PFMEA title revision drafts tied to a sourced investigation."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginGrant, AgentPluginInstallation
from app.models.agent_task import AgentPFMEARevisionDraft
from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.schemas.agent_plugin import PluginManifest
from app.services.agent.permissions.access import authorize
from app.services.agent.permissions.review import can_employee_approve
from app.services.agent.permissions.types import AccessAttempt, Grant
from app.services.agent_runtime import evidence_readers, readonly_delivery, runtime_access, task_service
from app.services.capa_agent_projection import projection_digest
from app.services.fmea_agent_capabilities import PFMEA_REVISION_DRAFT

READ_CAPABILITY = "fmea.read_failure_chain"


async def _scope(db, scope, task):
    levels, factories, lines = await task_service._current_access(db, scope)
    report = await task_service._target(db, task.target_capa_id, factories, lines)
    if report.factory_id != task.factory_id:
        raise PermissionError("Task target unavailable")
    return levels, factories, lines, report.product_line_code


async def _command_authority(db, scope, task, fmea_id, *, check_stage=True):
    levels, factories, lines, target_line = await _scope(db, scope, task)
    if levels.get(Module.FMEA, PermissionLevel.NONE) < PermissionLevel.EDIT:
        raise PermissionError("Current PFMEA edit permission required")
    with db.no_autoflush:
        fmea = await db.scalar(select(FMEADocument).where(FMEADocument.fmea_id == fmea_id,
            FMEADocument.factory_id == task.factory_id, FMEADocument.product_line_code == target_line,
            FMEADocument.fmea_type == "PFMEA").with_for_update().execution_options(populate_existing=True))
    if fmea is None:
        raise LookupError("PFMEA unavailable")
    if check_stage and fmea.status not in {"draft", "approved"}:
        raise ValueError("PFMEA cannot be drafted at its current stage")
    levels, factories, lines, target_line = await _scope(db, scope, task)
    if target_line != fmea.product_line_code:
        raise PermissionError("Source scope changed")
    plugin = await db.scalar(select(AgentPluginInstallation).where(
        AgentPluginInstallation.installation_id == task.preferred_installation_id,
        AgentPluginInstallation.enabled.is_(True)).execution_options(populate_existing=True))
    spec = PFMEA_REVISION_DRAFT
    if plugin is None or spec.id not in PluginManifest.model_validate(plugin.manifest).optional_capabilities:
        raise PermissionError("PFMEA draft capability unavailable")
    grants = (await db.scalars(select(AgentPluginGrant).where(
        AgentPluginGrant.installation_id == plugin.installation_id, AgentPluginGrant.capability_id == spec.id,
        AgentPluginGrant.enabled.is_(True)).with_for_update(read=True).execution_options(populate_existing=True))).all()
    now = datetime.now(UTC)
    pinned = Grant(spec.id, frozenset({task.factory_id}), frozenset({fmea_id}), frozenset({target_line}))
    for row in grants:
        grant = runtime_access._grant(row)
        if grant is None or not grant.object_ids or not grant.product_line_codes:
            continue
        attempt = AccessAttempt(spec, levels,
            None if factories.accessible_factory_ids is None else frozenset(factories.accessible_factory_ids),
            None if lines.mode == "ALL" else frozenset(lines.codes or []),
            grant, pinned, task.factory_id, fmea_id, target_line, now, identity_bypass_row_level_security=lines.mode == "ALL")
        if authorize(attempt).allowed:
            return fmea, levels
    raise PermissionError("PFMEA draft capability unavailable")


async def _validated_source(db, scope, task, result_id, fmea):
    result = await readonly_delivery.get_result_for_view(db, scope, task.task_id, result_id)
    bound_sources = [item["projection_digest"] for item in result["sources"]
        if item["projection_id"] == READ_CAPABILITY and item.get("source_object_id") == str(fmea.fmea_id)]
    if not bound_sources:
        raise PermissionError("A receipt for the specific PFMEA is required")
    payload = await evidence_readers.read_evidence(db.info.get("tenant_binding"), READ_CAPABILITY,
        fmea.fmea_id, fmea.factory_id, fmea.product_line_code, None)
    current_digest = projection_digest(evidence_readers.evidence_projection(payload, READ_CAPABILITY,
        task.target_capa_id, fmea.fmea_id, fmea.factory_id, fmea.product_line_code, None))
    if set(bound_sources) != {current_digest}:
        raise ValueError("PFMEA source has changed")
    return current_digest


def _audit(db, scope, task, draft, action):
    db.add(AuditLog(table_name=draft.__tablename__, record_id=draft.draft_id, action=action,
        factory_id=task.factory_id, operated_by=scope.user.user_id, changed_fields={
            "task_id": str(task.task_id), "fmea_id": str(draft.fmea_id), "result_id": str(draft.result_id),
            "source_version": draft.source_version, "source_lock_version": draft.source_lock_version,
            "source_digest": draft.source_digest, "status": draft.status, "approval_mode": draft.approval_mode,
        }))


async def list_drafts(db, scope, task_id):
    task = await task_service.get_task_for_view(db, scope, task_id)
    levels, _, _, line = await _scope(db, scope, task)
    if levels.get(Module.FMEA, PermissionLevel.NONE) < PermissionLevel.VIEW:
        raise PermissionError("Current PFMEA view permission required")
    query = select(AgentPFMEARevisionDraft).join(FMEADocument,
        FMEADocument.fmea_id == AgentPFMEARevisionDraft.fmea_id).where(
        AgentPFMEARevisionDraft.task_id == task_id, FMEADocument.factory_id == task.factory_id,
        FMEADocument.product_line_code == line, FMEADocument.fmea_type == "PFMEA",
    ).order_by(AgentPFMEARevisionDraft.created_at.desc(), AgentPFMEARevisionDraft.draft_id).limit(50)
    items = (await db.scalars(query)).all()
    current_levels, _, _, current_line = await _scope(db, scope, task)
    if current_levels.get(Module.FMEA, PermissionLevel.NONE) < PermissionLevel.VIEW or current_line != line:
        raise PermissionError("Current PFMEA view permission required")
    visible = []
    for item in items:
        try:
            await readonly_delivery.get_result_for_view(db, scope, task_id, item.result_id)
        except (PermissionError, LookupError):
            continue
        visible.append(item)
    return {"items": visible}


async def request_draft(db, scope, task_id, request):
    task = await task_service.lock_owned_task_for_draft(db, scope, task_id)
    if task.status not in {"ready", "paused", "completed"}:
        raise ValueError("Task cannot request a draft")
    fmea, _ = await _command_authority(db, scope, task, request.fmea_id)
    previous = await db.scalar(select(AgentPFMEARevisionDraft).where(
        AgentPFMEARevisionDraft.task_id == task_id, AgentPFMEARevisionDraft.idempotency_key == request.idempotency_key))
    if previous is not None:
        await readonly_delivery.get_result_for_view(db, scope, task_id, previous.result_id)
        if (previous.result_id, previous.fmea_id, previous.proposed_title) != (request.result_id, request.fmea_id, request.proposed_title):
            raise ValueError("Request key reused with different arguments")
        return previous
    if request.proposed_title == fmea.title:
        raise ValueError("Proposed title must differ")
    source = await _validated_source(db, scope, task, request.result_id, fmea)
    fmea, _ = await _command_authority(db, scope, task, request.fmea_id)
    draft = AgentPFMEARevisionDraft(draft_id=uuid4(), task_id=task_id, result_id=request.result_id, fmea_id=fmea.fmea_id,
        idempotency_key=request.idempotency_key, status="pending", approval_mode=task.approval_mode,
        source_version=fmea.version, source_lock_version=fmea.lock_version, source_digest=source,
        old_title=fmea.title, proposed_title=request.proposed_title)
    db.add(draft)
    _audit(db, scope, task, draft, "REQUEST_AGENT_PFMEA_DRAFT")
    await db.commit()
    return draft


async def decide_draft(db, scope, task_id, draft_id, request):
    task = await task_service.lock_owned_task_for_draft(db, scope, task_id)
    draft = await db.scalar(select(AgentPFMEARevisionDraft).where(
        AgentPFMEARevisionDraft.task_id == task_id, AgentPFMEARevisionDraft.draft_id == draft_id))
    if draft is None:
        raise LookupError("Draft unavailable")
    fmea, _ = await _command_authority(db, scope, task, draft.fmea_id)
    decided = "draft" if request.decision == "save" else "cancelled"
    if draft.status == decided or request.decision == "cancel":
        await readonly_delivery.get_result_for_view(db, scope, task_id, draft.result_id)
    if draft.status == decided:
        return draft
    if draft.status != "pending":
        raise ValueError("Draft has already been decided")
    if request.decision == "save":
        if task.status not in {"ready", "paused", "completed"}:
            raise ValueError("Task cannot save a draft")
        if (fmea.title, fmea.version, fmea.lock_version) != (draft.old_title, draft.source_version, draft.source_lock_version):
            raise ValueError("PFMEA source has changed")
        digest = await _validated_source(db, scope, task, draft.result_id, fmea)
        if digest != draft.source_digest:
            raise ValueError("PFMEA source has changed")
        _, levels = await _command_authority(db, scope, task, draft.fmea_id)
        if not can_employee_approve(PFMEA_REVISION_DRAFT, task.executor_user_id, scope.user.user_id,
                levels, True, True, True, True, requester_id=task.initiator_id):
            raise PermissionError("Current employee confirmation required")
    draft.status = decided
    _audit(db, scope, task, draft, "SAVE_AGENT_PFMEA_DRAFT" if decided == "draft" else "CANCEL_AGENT_PFMEA_DRAFT")
    await db.commit()
    return draft
