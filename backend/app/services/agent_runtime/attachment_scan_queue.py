"""A bounded, cross-worker queue for the single Agent INSTREAM lane."""
import asyncio
import math
from contextlib import asynccontextmanager
from time import monotonic

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.config import settings
from app.services.agent_runtime.clamav_scan import ScannerBusy
from app.services.platform_login_limiter import cleanup_expired, login_key

# Include the active scan. One tenant cannot hold a turn and enqueue another.
MAX_TENANTS = 3
WAIT_SECONDS = 62
WINDOW_SECONDS = 300
TENANT_SECONDS = 120
_BUCKET_SECONDS = 10
_TRY = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))")
_WAIT = text("SELECT pg_advisory_xact_lock(hashtextextended('agent-scan/turn', 0))")


async def _reserve_seconds(engine: AsyncEngine, owner: str, seconds: int) -> str:
    """Charge the full deadline before scanner I/O. A lost worker cannot refund it."""
    async with AsyncSession(engine) as counters:
        await cleanup_expired(counters)
        bucket = await counters.scalar(text(
            "SELECT floor(extract(epoch FROM statement_timestamp()) / :step)::bigint"
        ), {"step": _BUCKET_SECONDS})
        # Include the oldest partial bucket, preventing a double burst at rollover.
        keys = [login_key(f"{owner}/{i}") for i in range(bucket - WINDOW_SECONDS // _BUCKET_SECONDS, bucket + 1)]
        used = await counters.scalar(text("""
            SELECT coalesce(sum(attempts), 0) FROM public.platform_login_attempts
            WHERE key_kind='file-scan' AND key_hash=ANY(:keys)
        """), {"keys": keys})
        if used + seconds > TENANT_SECONDS:
            raise ScannerBusy
        await counters.execute(text("""
            INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
            VALUES ('file-scan', :key, :seconds, to_timestamp(:expiry))
            ON CONFLICT (key_kind, key_hash) DO UPDATE SET attempts = a.attempts + excluded.attempts
        """), {"key": keys[-1], "seconds": seconds, "expiry": (bucket + 1) * _BUCKET_SECONDS + WINDOW_SECONDS})
        await counters.commit()
        return keys[-1]


@asynccontextmanager
async def scan_turn(db: AsyncSession):
    """Queue at most one transaction per tenant, independent of users or generations.

    PostgreSQL queues incompatible requests for the same exclusive advisory
    lock in arrival order. No task, upload, or tenant business row is locked
    while waiting. Transaction end releases all three locks even on cancellation.
    """
    engine = db.bind
    if not isinstance(engine, AsyncEngine):
        raise RuntimeError("scanner requires an engine-bound session")
    binding = db.info.get("tenant_binding")
    owner = f"agent-scan/tenant/{binding.tenant_id if binding else 'public'}"
    async with engine.begin() as gate:
        if not await gate.scalar(_TRY, {"name": owner}):
            raise ScannerBusy
        for index in range(MAX_TENANTS):
            if await gate.scalar(_TRY, {"name": f"agent-scan/position/{index}"}):
                break
        else:
            raise ScannerBusy
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                await gate.execute(_WAIT)
        except TimeoutError:
            raise ScannerBusy from None

        seconds = settings.AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS
        key = await _reserve_seconds(engine, owner, seconds)
        started = monotonic()
        yield
        # Always charge at least one second. A failed transaction retains
        # the precharge. Never refund cancellation, even after disconnect.
        used = max(1, math.ceil(monotonic() - started))
        if used < seconds:
            await gate.execute(text("""
                UPDATE public.platform_login_attempts SET attempts = attempts - :refund
                WHERE key_kind='file-scan' AND key_hash=:key
            """), {"refund": seconds - used, "key": key})
