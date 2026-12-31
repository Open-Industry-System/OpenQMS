"""Admission for additional task messages, in the task writer's transaction."""
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_task import AgentTaskMessage
from app.services.platform_login_limiter import login_key

MAX_MESSAGES = 128
MAX_BYTES = 256 * 1024
# Write units per burst. Each bucket refills continuously over one minute.
# Any rolling minute admits at most twice the burst, including initial credit.
USER_BURST = 45
TENANT_BURST = 450
GLOBAL_BURST = 1800


class TaskMessageLimit(ValueError):
    """The task cannot accept more durable instructions."""


class MessageBusy(ValueError):
    """A shared writer slot or write budget is unavailable."""


# Represent outstanding work by its drain time. A single indexed row per
# principal suffices. Normal platform cleanup may reclaim fully drained rows.
_CHARGE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES ('task-msg', :key, :cost, statement_timestamp() + :delay * interval '1 second')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = excluded.attempts,
        expires_at = greatest(a.expires_at, statement_timestamp()) + :delay * interval '1 second'
    WHERE greatest(a.expires_at, statement_timestamp()) + :delay * interval '1 second'
        <= statement_timestamp() + interval '1 minute'
    RETURNING expires_at
""")


async def _reserve_writes(db: AsyncSession, user_id: UUID, size: int) -> None:
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding else "single"
    # One write each for audit and activity, plus the message in 4 KiB units.
    cost = 2 + (size + 4095) // 4096
    budgets = (
        (f"user/{tenant}/{user_id}", 1, USER_BURST),
        (f"tenant/{tenant}", 4, TENANT_BURST),
        ("global", 8, GLOBAL_BURST),
    )
    # Take nonblocking slots before queuing on shared counter rows.
    for owner, slots, _ in budgets:
        for slot in range(slots):
            if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                               {"key": f"agent-message/{owner}/{slot}"}):
                break
        else:
            raise MessageBusy
    for owner, _, burst in budgets:
        if cost > burst or await db.scalar(_CHARGE, {
            "key": login_key(owner), "cost": cost, "delay": 60.0 * cost / burst,
        }) is None:
            raise MessageBusy


async def reserve_message(db: AsyncSession, task_id: UUID, user_id: UUID,
                          content: str, key: str) -> int:
    """Caller holds Task FOR UPDATE, handles retries and rolls back on refusal."""
    size = len(content.encode("utf-8")) + len(key.encode("utf-8"))
    # Include the initial instruction, accepted messages and recovery starts.
    # Stop at the count limit even on legacy tasks with much longer histories.
    messages = select(
        AgentTaskMessage.sequence,
        (func.octet_length(AgentTaskMessage.content)
         + func.octet_length(AgentTaskMessage.idempotency_key)).label("size"),
    ).where(AgentTaskMessage.task_id == task_id).limit(MAX_MESSAGES).subquery()
    count, total, last = (await db.execute(select(
        func.count(), func.sum(messages.c.size), func.max(messages.c.sequence)
    ))).one()
    if count >= MAX_MESSAGES or (total or 0) + size > MAX_BYTES:
        raise TaskMessageLimit
    await _reserve_writes(db, user_id, size)
    return (last or 0) + 1
