"""Server-owned time and request budgets shared by ERP and MES REST adapters."""
import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.connector_input import MAX_BACKOFF, RESTRetryConfig
from app.services.platform_login_limiter import login_key

SYNC_SECONDS = 30
PROBE_SECONDS = 10
T = TypeVar("T")


async def run_connector_io(operation: Coroutine[Any, Any, T], *, probe: bool = False) -> T:
    """One deadline across DNS, requests, backoff and all pages, outside job updates."""
    seconds = PROBE_SECONDS if probe else SYNC_SECONDS
    try:
        async with asyncio.timeout(seconds):
            return await asyncio.create_task(operation)
    except TimeoutError:
        raise TimeoutError(f"Connector timed out after {seconds}s") from None


async def request_json(
    client: httpx.AsyncClient, retry: RESTRetryConfig | None, *args, **kwargs,
) -> Any:
    policy = retry or RESTRetryConfig()
    delays = policy.backoff_seconds
    # Also bound standalone calls. A probe or paginated sync always has
    # an enclosing, non-renewable deadline that takes precedence.
    async with asyncio.timeout(SYNC_SECONDS):
        for attempt in range(policy.max_retries + 1):
            delay = delays[min(attempt, len(delays) - 1)]
            try:
                response = await client.request(*args, **kwargs)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if attempt == policy.max_retries or (status not in (408, 429) and status < 500):
                    raise
                header = exc.response.headers.get("Retry-After", "").strip()
                if header.isascii() and header.isdigit():
                    # No unbounded integer conversions, and a zero hint must
                    # not disable the configured minimum retry delay.
                    hint = int(header) if len(header) <= 4 else MAX_BACKOFF
                    delay = min(MAX_BACKOFF, max(delay, hint))
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt == policy.max_retries:
                    raise
            await asyncio.sleep(delay)


# Same PostgreSQL limiter table as platform login, with distinct scopes.
# Expired keys are reclaimed by the shared cleanup and reusable in place.
_RESERVE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES (:kind, :key, 1, statement_timestamp() + interval '1 minute')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp()
            THEN statement_timestamp() + interval '1 minute' ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts < :limit
    RETURNING attempts
""")


async def allow_probe(db: AsyncSession, user_id) -> bool:
    """Called only after the read-only connection access checks, before any HTTP."""
    binding = db.info.get("tenant_binding")
    tenant = str(binding.tenant_id) if binding else "single"
    for kind, key, limit in (("probe-org", tenant, 20), ("probe-user", f"{tenant}/{user_id}", 5)):
        if await db.scalar(_RESERVE, dict(kind=kind, key=login_key(key), limit=limit)) is None:
            await db.rollback()
            return False
    # Release locks and charge the request even on cancellation or failed probes.
    await db.commit()
    return True
