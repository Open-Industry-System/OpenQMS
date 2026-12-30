"""Admission for D3 imports. Never trim immutable generations to make room."""
import asyncio
import uuid

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models.capa_d3 import CapaD3ImportRun
from app.services import ingest_budget
from app.services.platform_login_limiter import cleanup_expired, login_key, reserve_window

MAX_RUNS_PER_CAPA = 50
MAX_STORAGE_BYTES = 512 * 1024**2
USER_LIMIT = 6
TENANT_LIMIT = 120
TENANT_SLOTS = 2
WINDOW_SECONDS = 60

# Both regclass names follow the business transaction's tenant search path.
# Physical heap, indexes and TOAST include this transaction's flushed writes.
_STORAGE = text("""
    SELECT pg_total_relation_size('capa_d3_import_run'::regclass)
         + pg_total_relation_size('capa_d3_containment_snapshot'::regclass)
""")


def _storage_full():
    return HTTPException(409, "D3_STORAGE_LIMIT：导入存储空间不足，请联系管理员处理存储配额")


async def require_storage(db: AsyncSession):
    """Check the D3 allowance and the overall import allowance before commit."""
    if await db.scalar(_STORAGE) >= MAX_STORAGE_BYTES:
        raise _storage_full()
    try:
        await ingest_budget.require_storage(db)
    except HTTPException as exc:
        if exc.detail != "INGEST_STORAGE_LIMIT":
            raise
        raise _storage_full() from None


async def _slot(db: AsyncSession, owner: str, capacity: int):
    for i in range(capacity):
        if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
                           {"name": f"d3-import/{owner}/{i}"}):
            return
    raise HTTPException(429, "D3_IMPORT_BUSY", headers={"Retry-After": "5"})


async def reserve_import(db: AsyncSession, capa_id: uuid.UUID, user_id: uuid.UUID):
    """Call with the CAPA row locked until commit, before reading any sources."""
    binding = db.info.get("tenant_binding")
    tenant = f"tenant/{binding.tenant_id if binding else 'single'}"
    user = f"{tenant}/user/{user_id}"
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    if engine is None:
        raise HTTPException(503, "D3_ADMISSION_UNAVAILABLE", headers={"Retry-After": "5"})

    try:
        async with asyncio.timeout(3):
            # Business transaction slots are shared by all API workers.
            await _slot(db, user, 1)
            await _slot(db, tenant, TENANT_SLOTS)
            # Failed imports must consume quota too. Only commit these two
            # counters if both fit, keeping rejections from taxing other users.
            async with AsyncSession(engine) as counters:
                await cleanup_expired(counters)
                for owner, limit in ((tenant, TENANT_LIMIT), (user, USER_LIMIT)):
                    key = login_key(f"d3-import/{owner}")
                    if await reserve_window(counters, "d3-import", key, limit, WINDOW_SECONDS) is None:
                        raise HTTPException(429, "D3_IMPORT_RATE_LIMIT",
                                            headers={"Retry-After": str(WINDOW_SECONDS)})
                await counters.commit()

            # The covering index bounds the check even for legacy histories.
            run = CapaD3ImportRun
            if await db.scalar(
                select(run.run_id).where(run.capa_id == capa_id)
                .order_by(run.created_at, run.run_id)
                .offset(MAX_RUNS_PER_CAPA - 1).limit(1)
            ) is not None:
                raise HTTPException(409, "D3_HISTORY_LIMIT：已达该 CAPA 导入历史上限，请联系管理员处理归档")
            await require_storage(db)
    except (TimeoutError, SQLAlchemyError):
        raise HTTPException(503, "D3_ADMISSION_UNAVAILABLE", headers={"Retry-After": "5"}) from None
