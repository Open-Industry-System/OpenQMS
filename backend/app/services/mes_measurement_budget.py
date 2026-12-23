"""Shared admission for MES measurement pushes and polling jobs."""
import asyncio

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.services.connector_retry import MAX_SYNC_ITEMS
from app.services.platform_login_limiter import login_key

DEPLOYMENT_SLOTS = 4
REQUESTS_PER_MINUTE = 120
POINTS_PER_MINUTE = MAX_SYNC_ITEMS


class MeasurementBusy(Exception):
    """The caller must retry the complete request without advancing a cursor."""


_RESERVE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES (:kind, :key, :amount, statement_timestamp() + interval '1 minute')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.attempts
                        ELSE a.attempts + excluded.attempts END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.expires_at
                          ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts + excluded.attempts <= :cap
    RETURNING attempts
""")


async def reserve_measurements(db: AsyncSession, connection_id, points: int) -> None:
    """Hold one transaction-scoped writer slot; charge even rolled-back work."""
    if not 1 <= points <= POINTS_PER_MINUTE:
        raise MeasurementBusy("MES measurement batch exceeds the work limit")
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding else "single"
    key = login_key(f"mes/{tenant}/{connection_id}")
    if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}):
        raise MeasurementBusy("MES measurement ingestion is busy")
    for slot in range(DEPLOYMENT_SLOTS):
        if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
                           {"name": f"mes-measurement/{slot}"}):
            break
    else:
        raise MeasurementBusy("MES measurement workers busy")
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    if engine is None:
        raise MeasurementBusy("MES measurement admission unavailable")
    try:
        # Commit only this fixed set of counters. Never commit the ingestion.
        async with asyncio.timeout(2), engine.begin() as counters:
            for kind, amount, cap in (("mes-req", 1, REQUESTS_PER_MINUTE), ("mes-point", points, POINTS_PER_MINUTE)):
                if await counters.scalar(_RESERVE, dict(kind=kind, key=key, amount=amount, cap=cap)) is None:
                    raise MeasurementBusy("MES measurement budget exhausted")
    except (TimeoutError, SQLAlchemyError):
        raise MeasurementBusy("MES measurement admission unavailable") from None
