"""Server-owned time and request budgets shared by ERP and MES REST adapters."""
import asyncio
import json
import math
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.connector_input import MAX_BACKOFF, ConnectorInput, RESTRetryConfig
from app.services.platform_login_limiter import login_key

SYNC_SECONDS = 30
PROBE_SECONDS = 10
T = TypeVar("T")
MAX_PAGE_BYTES = 1024 * 1024
MAX_SYNC_BYTES = 4 * MAX_PAGE_BYTES
MAX_PAGE_ITEMS = 1000
MAX_SYNC_ITEMS = 4096
MAX_SYNC_VALUES = 65_536
_IO_SLOTS = asyncio.BoundedSemaphore(4)


@dataclass
class ResponseBudget:
    """One budget per fetch, including any partially read responses on retries."""

    bytes_read: int = 0
    items_read: int = 0
    values_read: int = 0

    def check_items(self, items: Any) -> None:
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ValueError("Invalid connector response items")
        if len(items) > MAX_PAGE_ITEMS or self.items_read + len(items) > MAX_SYNC_ITEMS:
            raise ValueError("Connector response exceeds item limit")
        self.items_read += len(items)


def _finite_number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite number")
    return value


async def _read_page(response: httpx.Response, budget: ResponseBudget) -> Any:
    # Never pass compressed bytes to HTTPX's unbounded content decoders.
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding != "identity":
        raise ValueError("Compressed connector responses are not supported")

    limit = min(MAX_PAGE_BYTES, MAX_SYNC_BYTES - budget.bytes_read)
    length = response.headers.get("Content-Length")
    declared = None
    if length is not None:
        if len(length) > 20 or not length.isascii() or not length.isdigit():
            raise ValueError("Invalid connector response length")
        declared = int(length)
        if declared > limit:
            raise ValueError("Connector response exceeds byte limit")
        limit = declared

    body = bytearray()
    # Custom transports can supply an already buffered response. Normal network
    # responses always use raw streaming, so wire and JSON byte counts coincide.
    chunks = response.aiter_bytes() if response.is_stream_consumed else response.aiter_raw()
    async for chunk in chunks:
        if len(chunk) > limit - len(body):
            raise ValueError("Connector response exceeds byte limit")
        budget.bytes_read += len(chunk)
        body.extend(chunk)
    if declared is not None and len(body) != declared:
        raise ValueError("Invalid connector response length")

    try:
        result = json.loads(body.decode("utf-8"), parse_constant=_finite_number, parse_float=_finite_number)
        if not isinstance(result, (dict, list)):
            raise ValueError
        budget.values_read += ConnectorInput.validate_and_count(result)
        if budget.values_read > MAX_SYNC_VALUES:
            raise ValueError
        return result
    except (ValueError, RecursionError):
        # Never copy a remote fragment into persisted job errors.
        raise ValueError("Invalid or excessively complex connector JSON") from None


async def run_connector_io(operation: Coroutine[Any, Any, T], *, probe: bool = False) -> T:
    """One deadline across DNS, requests, backoff and all pages, outside job updates."""
    seconds = PROBE_SECONDS if probe else SYNC_SECONDS
    started = False
    try:
        async with asyncio.timeout(seconds), _IO_SLOTS:
            started = True
            return await asyncio.create_task(operation)
    except TimeoutError:
        raise TimeoutError(f"Connector timed out after {seconds}s") from None
    finally:
        if not started:  # Cancelled or timed out while waiting for a slot.
            operation.close()


async def request_json(
    client: httpx.AsyncClient, retry: RESTRetryConfig | None, *args, budget: ResponseBudget | None = None, **kwargs,
) -> Any:
    budget = budget or ResponseBudget()
    headers = httpx.Headers(kwargs.pop("headers", None))
    headers["Accept-Encoding"] = "identity"
    policy = retry or RESTRetryConfig()
    delays = policy.backoff_seconds
    # Also bound standalone calls. A probe or paginated sync always has
    # an enclosing, non-renewable deadline that takes precedence.
    async with asyncio.timeout(SYNC_SECONDS):
        for attempt in range(policy.max_retries + 1):
            delay = delays[min(attempt, len(delays) - 1)]
            try:
                async with client.stream(*args, headers=headers, **kwargs) as response:
                    response.raise_for_status()
                    return await _read_page(response, budget)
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
