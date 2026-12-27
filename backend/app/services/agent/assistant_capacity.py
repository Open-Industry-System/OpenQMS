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
async def inference_slot(engine: AsyncEngine, tenant: str, user_id: UUID):
    # Independent transaction. A business commit or rollback in a tool must
    # never free the inference slot before Pi has stopped. Connection close
    # rolls back all slots together, including partial admission and cancellation.
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(1):
                conn = await stack.enter_async_context(engine.connect())
                for owner, limit in (
                    (f"user:{tenant}:{user_id}", PER_USER),
                    (f"tenant:{tenant}", PER_TENANT),
                    ("global", GLOBAL),
                ):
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
