"""Shared model admission for knowledge queries and Agent sessions across workers and tenants."""
import asyncio
import logging
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.agent.assistant_capacity import AssistantBusy, inference_slot
from app.services.platform_login_limiter import login_key

logger = logging.getLogger(__name__)
MAX_PROMPT_BYTES = 32 * 1024
MAX_OUTPUT_TOKENS = 1024
# 500 Unicode characters for embedding, plus framing. Reserve two completions
# including the optional JSON-format fallback, even on early return or failure.
EMBED_UNITS = 2048
TURN_UNITS = MAX_PROMPT_BYTES + MAX_OUTPUT_TOKENS + 256
ASK_UNITS = EMBED_UNITS + 2 * TURN_UNITS
# Physical calls/min and conservative token-equivalent units/24h.
LIMITS = {"user": (30, 15_000_000), "tenant": (120, 75_000_000), "global": (480, 375_000_000)}

_RESERVE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES (:kind, :key, :amount, statement_timestamp() + make_interval(secs => :seconds))
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.attempts
                        ELSE a.attempts + excluded.attempts END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.expires_at
                          ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts + excluded.attempts <= :cap
    RETURNING attempts
""")


class KnowledgeBusy(AssistantBusy):
    def __init__(self, retry_after):
        self.retry_after = retry_after


def _engine(db):
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    if engine is None:
        raise AssistantBusy
    return engine


async def reserve_knowledge(db, tenant, user_id, *, answer):
    calls, units = (3, ASK_UNITS) if answer else (1, EMBED_UNITS)
    await _reserve(db, tenant, user_id, calls, units)


SESSIONS_PER_HOUR = 60


async def reserve_session_creation(db, tenant, user_id):
    # Account for empty conversations independently from model calls, in the
    # same transaction as the session so that failed inserts do not count.
    key = login_key(f"user/{tenant}/{user_id}")
    if await db.scalar(_RESERVE, dict(kind="agent-new", key=key, amount=1, cap=SESSIONS_PER_HOUR,
                                      seconds=3600)) is None:
        raise KnowledgeBusy(3600)


async def reserve_agent_turn(db, tenant, user_id):
    await _reserve(db, tenant, user_id, 1, TURN_UNITS)


async def _reserve(db, tenant, user_id, calls, units):
    owners = {"global": "global", "tenant": f"tenant/{tenant}", "user": f"user/{tenant}/{user_id}"}
    try:
        # All six counters commit together, independently of the request's
        # business transaction. Always acquire the rows in the same order.
        async with asyncio.timeout(2), _engine(db).begin() as conn:
            for scope, owner in owners.items():
                minute, daily = LIMITS[scope]
                key = login_key(owner)
                for kind, amount, cap, seconds in (
                    ("rag-min", calls, minute, 60), ("rag-day", units, daily, 86400),
                ):
                    if amount > cap:
                        raise KnowledgeBusy(seconds)
                    if await conn.scalar(_RESERVE, dict(kind=kind, key=key, amount=amount,
                                                       cap=cap, seconds=seconds)) is None:
                        retry = await conn.scalar(text("""
                            SELECT ceil(extract(epoch FROM expires_at - statement_timestamp()))
                            FROM public.platform_login_attempts WHERE key_kind=:kind AND key_hash=:key
                        """), dict(kind=kind, key=key))
                        raise KnowledgeBusy(max(1, int(retry or seconds)))
    except (TimeoutError, SQLAlchemyError):
        raise AssistantBusy from None
    logger.info("Model reservation principal=%s calls=%d units=%d", key, calls, units)


@asynccontextmanager
async def agent_turn_slot(db, tenant, user_id):
    async with inference_slot(_engine(db), tenant, user_id):
        await reserve_agent_turn(db, tenant, user_id)
        yield


@asynccontextmanager
async def knowledge_slot(db, tenant, user_id, *, answer):
    async with inference_slot(_engine(db), tenant, user_id):
        await reserve_knowledge(db, tenant, user_id, answer=answer)
        yield
