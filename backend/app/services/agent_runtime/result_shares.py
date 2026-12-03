"""Explicit tenant-local result grants; recipients receive only the sourced result."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select

from app.models.agent_runtime_event import AgentResult, AgentResultShare
from app.models.agent_task import AgentTask
from app.models.audit import AuditLog
from app.models.user import User
from app.services.agent_runtime import readonly_delivery, task_service


async def task_visibility(db, task_id: UUID) -> str:
    active = select(AgentResultShare.share_id).join(AgentResult,
        AgentResult.result_id == AgentResultShare.result_id).where(
        AgentResult.task_id == task_id, AgentResultShare.revoked_at.is_(None),
    ).limit(1)
    return "shared" if await db.scalar(active) is not None else "private"


async def _manager_filter(db, scope, task_id, result_id):
    task = await task_service.get_task_for_view(db, scope, task_id)
    await readonly_delivery.get_result_for_view(db, scope, task_id, result_id)
    return task


def _audit(db, scope, task, grant, action):
    db.add(AuditLog(table_name=grant.__tablename__, record_id=grant.share_id,
        action=action, operated_by=scope.user.user_id, factory_id=task.factory_id,
        changed_fields={"task_id": str(task.task_id), "result_id": str(grant.result_id),
                        "recipient_id": str(grant.recipient_id)}))


async def list_shares(db, scope, task_id, result_id):
    await _manager_filter(db, scope, task_id, result_id)
    query = select(AgentResultShare).where(AgentResultShare.result_id == result_id,
        AgentResultShare.revoked_at.is_(None)).order_by(AgentResultShare.created_at, AgentResultShare.share_id).limit(50)
    return {"items": (await db.scalars(query)).all()}


async def share_result(db, scope, task_id, result_id, request):
    await task_service.lock_owned_task(db, scope, task_id)
    task = await _manager_filter(db, scope, task_id, result_id)
    recipient_filter = (User.username == request.recipient_username if request.recipient_username is not None
                        else User.user_id == request.recipient_id)
    recipient_id = await db.scalar(select(User.user_id).where(recipient_filter, User.is_active.is_(True)))
    if recipient_id is None:
        raise LookupError("Recipient unavailable")
    if recipient_id == scope.user.user_id:
        raise ValueError("Choose a different recipient")
    matches = select(AgentResultShare).where(AgentResultShare.result_id == result_id, AgentResultShare.revoked_at.is_(None))
    previous = await db.scalar(matches.where(AgentResultShare.recipient_id == recipient_id))
    if previous is not None:
        return previous
    if len((await db.scalars(matches.limit(50))).all()) >= 50:
        raise ValueError("Result share limit reached")
    grant = AgentResultShare(share_id=uuid4(), result_id=result_id, recipient_id=recipient_id)
    db.add(grant)
    _audit(db, scope, task, grant, "SHARE_AGENT_RESULT")
    await db.commit()
    return grant


async def revoke_share(db, scope, task_id, result_id, share_id):
    task = await task_service.lock_owned_task(db, scope, task_id)
    with db.no_autoflush:
        grant = await db.scalar(select(AgentResultShare).join(AgentResult,
            AgentResult.result_id == AgentResultShare.result_id).where(
            AgentResultShare.share_id == share_id, AgentResult.result_id == result_id, AgentResult.task_id == task_id,
        ).execution_options(populate_existing=True))
    if grant is None:
        raise LookupError("Share unavailable")
    if grant.revoked_at is None:
        grant.revoked_at = datetime.now(UTC)
        _audit(db, scope, task, grant, "REVOKE_AGENT_RESULT_SHARE")
        await db.commit()


async def _shared_target(db, scope, share_id):
    _, factories, lines = await task_service._current_access(db, scope)
    with db.no_autoflush:
        row = (await db.execute(select(AgentTask, AgentResult.result_id)
            .join(AgentResult, AgentResult.task_id == AgentTask.task_id)
            .join(AgentResultShare, AgentResultShare.result_id == AgentResult.result_id)
            .where(AgentResultShare.share_id == share_id, AgentResultShare.recipient_id == scope.user.user_id,
                AgentResultShare.revoked_at.is_(None))
            .execution_options(populate_existing=True))).one_or_none()
    if row is None:
        raise LookupError("Share unavailable")
    task, result_id = row
    target = await task_service._target(db, task.target_capa_id, factories, lines)
    if target.factory_id != task.factory_id:
        raise LookupError("Share unavailable")
    return task, result_id


async def get_shared_result(db, scope, share_id):
    task, result_id = await _shared_target(db, scope, share_id)

    async def confirmed_task(session, current_scope, expected_task_id):
        current, current_result_id = await _shared_target(session, current_scope, share_id)
        if current.task_id != expected_task_id or current_result_id != result_id:
            raise LookupError("Share unavailable")
        return current

    return await readonly_delivery._historical_output(db, scope, task.task_id, result_id,
        event=False, load_task=confirmed_task)
