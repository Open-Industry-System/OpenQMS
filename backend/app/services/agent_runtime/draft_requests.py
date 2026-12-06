"""Employee-only handoff from a sourced Agent result to a D4 verification draft."""

from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.permissions import PermissionLevel
from app.models.agent_task import AgentDraftRequest, AgentTask
from app.models.audit import AuditLog
from app.schemas.agent_task import DraftRequestCreate, DraftRequestDecision, SetApprovalMode
from app.schemas.capa_verification import VerificationCreate
from app.services import capa_agent_projection, capa_verification_service
from app.services.agent_runtime import readonly_delivery, task_service
from app.services.capa_current_access import current_capa_actor_target
from app.services.capa_d4_material import bump_material
from app.services.capa_review_guard import lock_current_material_write


def _require_usable_task(task: AgentTask) -> None:
    # A completed investigation has results the employee may still use.
    if task.status not in {"ready", "paused", "completed"}:
        raise ValueError("Task cannot hand off a result")


async def set_approval_mode(db: AsyncSession, scope: RequestScope, task_id: UUID, request: SetApprovalMode):
    task = await task_service.lock_owned_task(db, scope, task_id)
    if task.approval_mode != request.approval_mode:
        previous = task.approval_mode
        task.approval_mode = request.approval_mode
        db.add(AuditLog(
            table_name="agent_tasks", record_id=task_id, action="SET_AGENT_DRAFT_APPROVAL_MODE",
            operated_by=scope.user.user_id, factory_id=task.factory_id,
            changed_fields={"previous": previous, "approval_mode": task.approval_mode},
        ))
        await db.flush()
        await db.refresh(task, ["updated_at"])
        await db.commit()
    return task


async def _editable_target(db: AsyncSession, scope: RequestScope, task: AgentTask):
    actor = scope.user.user_id
    capa = await current_capa_actor_target(db, actor, task.target_capa_id, PermissionLevel.EDIT)
    capa = await lock_current_material_write(db, capa, actor, PermissionLevel.EDIT)
    if capa.factory_id != task.factory_id or capa.status != "D4_ROOT_CAUSE":
        raise ValueError("D4 is unavailable for saving a draft")
    return capa


async def _current_proposal(db: AsyncSession, scope: RequestScope, task: AgentTask,
                            result_id: UUID, recommendation_index: int) -> tuple[str, str]:
    result = await readonly_delivery.get_result_for_view(db, scope, task.task_id, result_id)
    candidates = result["payload"]["conditional_recommendations"]
    if recommendation_index >= len(candidates) or not candidates[recommendation_index].strip():
        raise ValueError("Candidate unavailable")
    projection = await capa_agent_projection.build_masked_d4_projection(
        task.target_capa_id, binding=db.info.get("tenant_binding"),
    )
    source_digest = projection["projection_digest"]
    if {source["projection_digest"] for source in result["sources"]} != {source_digest}:
        raise ValueError("Draft source has changed")
    return candidates[recommendation_index].strip(), source_digest


def _audit(db: AsyncSession, scope: RequestScope, task: AgentTask, draft: AgentDraftRequest, action: str):
    db.add(AuditLog(
        table_name="agent_draft_requests", record_id=draft.request_id, action=action,
        operated_by=scope.user.user_id, factory_id=task.factory_id,
        changed_fields={"task_id": str(task.task_id), "report_id": str(task.target_capa_id),
                        "result_id": str(draft.result_id), "approval_mode": draft.approval_mode,
                        "source_digest": draft.source_digest, "status": draft.status,
                        "verification_id": str(draft.verification_id) if draft.verification_id else None},
    ))


async def list_drafts(db: AsyncSession, scope: RequestScope, task_id: UUID, page: int, page_size: int):
    task = await task_service.get_task_for_view(db, scope, task_id)
    query = select(AgentDraftRequest).where(AgentDraftRequest.task_id == task_id)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    items = (await db.scalars(query.order_by(
        AgentDraftRequest.created_at.desc(), AgentDraftRequest.request_id,
    ).offset((page - 1) * page_size).limit(page_size))).all()
    task = await task_service.get_task_for_view(db, scope, task.task_id)
    return {"approval_mode": task.approval_mode, "items": items, "total": total, "page": page, "page_size": page_size}


async def request_draft(db: AsyncSession, scope: RequestScope, task_id: UUID, request: DraftRequestCreate):
    task = await task_service.lock_owned_task(db, scope, task_id)
    with db.no_autoflush:
        existing = await db.scalar(select(AgentDraftRequest).where(
            AgentDraftRequest.task_id == task_id, AgentDraftRequest.idempotency_key == request.idempotency_key,
        ))
    if existing is not None:
        if (existing.result_id, existing.recommendation_index) != (request.result_id, request.recommendation_index):
            raise ValueError("Request key reused with different arguments")
        return existing
    _require_usable_task(task)
    capa = await _editable_target(db, scope, task)
    previous = await db.scalar(select(AgentDraftRequest).where(
        AgentDraftRequest.task_id == task_id, AgentDraftRequest.result_id == request.result_id,
        AgentDraftRequest.recommendation_index == request.recommendation_index,
        AgentDraftRequest.status.in_(("pending", "saved")),
    ))
    if previous is not None:
        raise ValueError("A draft exists for this candidate")
    proposed_text, source_digest = await _current_proposal(db, scope, task, request.result_id, request.recommendation_index)
    await current_capa_actor_target(db, scope.user.user_id, capa.report_id, PermissionLevel.EDIT)
    # The employee's mode is captured under the same task lock as mode changes.
    # Saving D4 candidates has a human floor in all three modes.
    draft = AgentDraftRequest(
        request_id=uuid4(), task_id=task_id, result_id=request.result_id,
        recommendation_index=request.recommendation_index, idempotency_key=request.idempotency_key,
        approval_mode=task.approval_mode, status="pending", proposed_text=proposed_text, source_digest=source_digest,
    )
    db.add(draft)
    _audit(db, scope, task, draft, "REQUEST_AGENT_D4_DRAFT")
    await db.commit()
    return draft


async def decide_draft(db: AsyncSession, scope: RequestScope, task_id: UUID,
                       request_id: UUID, request: DraftRequestDecision):
    task = await task_service.lock_owned_task(db, scope, task_id)
    with db.no_autoflush:
        draft = await db.scalar(select(AgentDraftRequest).where(
            AgentDraftRequest.task_id == task_id, AgentDraftRequest.request_id == request_id,
        ).execution_options(populate_existing=True))
    if draft is None:
        raise LookupError("Request not found")
    decided = "saved" if request.decision == "save" else "cancelled"
    if draft.status == decided:
        return draft
    if draft.status != "pending":
        raise ValueError("Draft has already been decided")
    if request.decision == "save":
        _require_usable_task(task)
        capa = await _editable_target(db, scope, task)
        proposal = await _current_proposal(db, scope, task, draft.result_id, draft.recommendation_index)
        if proposal != (draft.proposed_text, draft.source_digest):
            raise ValueError("Draft source has changed")
        # This is the owner's explicit employee confirmation of an ordinary
        # CAPA EDIT, as on the D4 page. The result stays unverified.
        verification = await capa_verification_service.stage_verification(
            db, capa, VerificationCreate(root_cause_text=draft.proposed_text), scope.user.user_id,
        )
        await bump_material(db, capa.report_id)
        draft.verification_id = verification.verification_id
    draft.status = decided
    _audit(db, scope, task, draft, "SAVE_AGENT_D4_DRAFT" if request.decision == "save" else "CANCEL_AGENT_D4_DRAFT")
    await db.commit()
    return draft
