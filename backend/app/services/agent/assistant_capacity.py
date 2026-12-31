"""Non-queueing PostgreSQL slots shared by all page assistant workers."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine

PER_USER = 1
PER_TENANT = 2
GLOBAL = 4


class AssistantBusy(Exception):
    """No inference slot available."""


@asynccontextmanager
async def _reserve(engine: AsyncEngine, limits: tuple[tuple[str, int], ...]):
    # Independent transaction. A business commit or rollback in a tool must
    # never free the inference slot before Pi has stopped. Connection close
    # rolls back all slots together, including partial admission and cancellation.
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(1):
                conn = await stack.enter_async_context(engine.connect())
                for owner, limit in limits:
                    for slot in range(limit):
                        if await conn.scalar(
                            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
                            {"name": f"openqms:assistant:{owner}:{slot}"},
                        ):
                            break
                    else:
                        raise AssistantBusy
        except (TimeoutError, PoolTimeout):
            raise AssistantBusy from None
        yield


def _shared_limits(tenant: str):
    return ((f"tenant:{tenant}", PER_TENANT), ("global", GLOBAL))


def inference_slot(engine: AsyncEngine, tenant: str, user_id: UUID):
    return _reserve(engine, ((f"user:{tenant}:{user_id}", PER_USER), *_shared_limits(tenant)))


@asynccontextmanager
async def impact_batch_slots(engine: AsyncEngine, tenant: str, user_id: UUID, *, paired: bool):
    """Hold the report's actor slot. Return an early release for the optional second slot."""
    async with inference_slot(engine, tenant, user_id), AsyncExitStack() as extra:
        if paired:
            # Separate transaction: advisory locks re-enter on the same connection.
            try:
                await extra.enter_async_context(_reserve(engine, _shared_limits(tenant)))
            except AssistantBusy:
                paired = False
        yield extra.aclose if paired else None
