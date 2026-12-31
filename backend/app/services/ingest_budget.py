"""Cross-worker admission for authenticated ERP/MES push requests."""
import asyncio

from fastapi import HTTPException
from pydantic import Field
from pydantic_settings import BaseSettings
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.services.platform_login_limiter import login_key


class IngestSettings(BaseSettings):
    """Dedicated process environment setting for the per-schema storage ceiling."""

    INGEST_MAX_STORAGE_BYTES: int = Field(default=20 * 1024**3, gt=0)


settings = IngestSettings()

# Requests, records (including individual measurements), raw request bytes.
CONNECTION_LIMITS = (120, 10_000, 16 * 1024**2)
TENANT_LIMITS = (600, 50_000, 64 * 1024**2)
GLOBAL_LIMITS = (2400, 200_000, 256 * 1024**2)
KINDS = ("push-req", "push-row", "push-byte")
WINDOW = 60
_STORAGE = text("""
    SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0)
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relkind = 'r'
      AND (left(c.relname, 4) IN ('erp_', 'mes_') OR c.relname IN
           ('shipment_records', 'sample_values', 'sample_batches', 'spc_alarms',
            'capa_d3_import_run', 'capa_d3_containment_snapshot'))
""")
_USAGE = text("""
    SELECT key_kind, sum(attempts) FROM public.platform_login_attempts
    WHERE key_kind IN ('push-req', 'push-row', 'push-byte') AND key_hash = ANY(:keys)
    GROUP BY key_kind
""")
_CHARGE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES (:kind, :key, :amount, to_timestamp(:expiry))
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET attempts = a.attempts + excluded.attempts
""")


def _busy():
    return HTTPException(429, "INGEST_BUSY", headers={"Retry-After": "60"})


async def _slot(db, owner, capacity):
    for i in range(capacity):
        if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
                           {"name": f"push-slot/{owner}/{i}"}):
            return
    raise _busy()


async def require_storage(db: AsyncSession, incoming: int = 0):
    # Recheck actual heap/index/TOAST allocation after flush, before committing.
    # Never delete regulated records automatically to free space.
    if await db.scalar(_STORAGE) + incoming >= settings.INGEST_MAX_STORAGE_BYTES:
        raise HTTPException(429, "INGEST_STORAGE_LIMIT", headers={"Retry-After": "60"})


async def _charge(counters, owners, amounts):
    # Only serialize this short counter transaction, not the business writes.
    await counters.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('push-budget', 0))"))
    now = await counters.scalar(text("SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"))
    charges = []
    for owner, limits in owners:
        # Include the oldest partially covered second. No fixed-window boundary burst.
        keys = [login_key(f"push/{owner}/{t}") for t in range(now - WINDOW, now + 1)]
        used = dict((await counters.execute(_USAGE, {"keys": keys})).all())
        for kind, amount, cap in zip(KINDS, amounts, limits, strict=True):
            if used.get(kind, 0) + amount > cap:
                raise _busy()
            charges.append(dict(key=keys[-1], kind=kind, amount=amount, expiry=now + WINDOW + 1))
    await counters.execute(_CHARGE, charges)
    await counters.execute(text("""
        DELETE FROM public.platform_login_attempts WHERE (key_kind, key_hash) IN (
            SELECT key_kind, key_hash FROM public.platform_login_attempts
            WHERE expires_at <= statement_timestamp()
            ORDER BY expires_at LIMIT 32 FOR UPDATE SKIP LOCKED
        )
    """))


async def reserve_ingest(db: AsyncSession, connection, records: int, raw_bytes: int):
    binding = db.info.get("tenant_binding")
    tenant = f"tenant/{binding.tenant_id if binding else 'single'}"
    channel = f"{tenant}/{connection.__tablename__}/{connection.connection_id}"
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    if engine is None:
        raise _busy()
    try:
        async with asyncio.timeout(3):
            # These slots live until the business transaction commits or rolls back.
            await _slot(db, channel, 1)
            await _slot(db, tenant, 3)
            await _slot(db, "global", 8)
            # Independent transaction: failed writes and retries also consume capacity.
            async with engine.begin() as counters:
                await _charge(counters, ((channel, CONNECTION_LIMITS), (tenant, TENANT_LIMITS),
                                         ("global", GLOBAL_LIMITS)), (1, records, raw_bytes))
            await require_storage(db, raw_bytes + records * 4096)
    except TimeoutError:
        raise _busy() from None
    except SQLAlchemyError:
        raise HTTPException(503, "INGEST_ADMISSION_UNAVAILABLE", headers={"Retry-After": "5"}) from None
