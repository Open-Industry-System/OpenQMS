"""Database-backed employee login limits for production and shared previews."""
from contextlib import asynccontextmanager

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.platform_login_limiter import WINDOW_SECONDS, login_key

SOURCE_MAX = 10
ACCOUNT_MAX = 20
GLOBAL_MAX = 1000

# One verification admits at most one login audit and one new session. These
# windows cover every performed check, including successful authentications.
VERIFY_ACCOUNT_MAX = 20
VERIFY_SOURCE_MAX = 120
VERIFY_WINDOW = 60
VERIFY_ACCOUNT_SLOTS = 2


@asynccontextmanager
async def _counting(db: AsyncSession):
    try:
        yield
    except (SQLAlchemyError, OSError, TimeoutError):
        # Never fall back to in-process counters. The request session rolls back
        # any uncommitted counter updates and token issuance together.
        await db.rollback()
        raise HTTPException(503, "登录服务暂不可用，请稍后重试", headers={"Retry-After": "5"}) from None


async def reserve(db: AsyncSession, username: str, source: str, tenant: str) -> list[dict]:
    # Preserve existing preview windows on upgrade. Platform admin counters
    # use distinct kinds even if the source or the username is identical.
    prefix = "preview" if settings.PREVIEW_LOGIN_PROXY_TOKEN or settings.DEMO_ACCOUNT_MODE == "preview" else "login"
    async with _counting(db):
        # Bounded indexed cleanup in a separate short transaction. Release
        # expiry locks before acquiring any current-window lock.
        await db.execute(text("""
            DELETE FROM public.platform_login_attempts
            WHERE (key_kind, key_hash) IN (
                SELECT key_kind, key_hash FROM public.platform_login_attempts
                WHERE expires_at <= statement_timestamp()
                ORDER BY expires_at, key_kind, key_hash LIMIT 100 FOR UPDATE SKIP LOCKED
            )
        """))
        await db.commit()
        # Global first: no rotating IP or account can allocate new state when
        # the shared budget is exhausted. Admission and refund lock in this order.
        reservations = []
        account = tenant + ":" + username.strip().casefold()
        for kind, value, cap, window in (
            (prefix, "all", GLOBAL_MAX, WINDOW_SECONDS),
            (prefix + "_ip", source, SOURCE_MAX, WINDOW_SECONDS),
            (prefix + "_id", account, ACCOUNT_MAX, WINDOW_SECONDS),
            ("verify_ip", source, VERIFY_SOURCE_MAX, VERIFY_WINDOW),
            ("verify_id", account, VERIFY_ACCOUNT_MAX, VERIFY_WINDOW),
        ):
            key = {"kind": kind, "digest": login_key(value)}
            expires = await db.scalar(text("""
                INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
                VALUES (:kind, :digest, 1, statement_timestamp() + :window * interval '1 second')
                ON CONFLICT (key_kind, key_hash) DO UPDATE SET
                    attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
                    expires_at = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.expires_at ELSE a.expires_at END
                WHERE a.expires_at <= statement_timestamp() OR a.attempts < :cap
                RETURNING expires_at
            """), {**key, "window": window, "cap": cap})
            if expires is None:
                await db.rollback()
                raise HTTPException(429, "登录尝试过于频繁，请稍后重试", headers={"Retry-After": str(window)})
            reservations.append({**key, "expires": expires})
        # Release all locks before password verification, and retain failures
        # even when the login handler raises or is cancelled.
        await db.commit()
        return reservations


async def verification_slot(db: AsyncSession, reservations: list[dict]) -> bool:
    # Take non-queueing slots only after committing the counters. A single
    # principal cannot occupy all four bcrypt workers, even across sources.
    digest = next(entry["digest"] for entry in reservations if entry["kind"] == "verify_id")
    async with _counting(db):
        for slot in range(VERIFY_ACCOUNT_SLOTS):
            if await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                               {"key": f"login-verify/{digest}/{slot}"}):
                return True
    return False


async def refund(db: AsyncSession, reservations: list[dict], *, busy: bool = False) -> None:
    # The caller commits this refund together with the successful session.
    # A late success cannot refund a newer window, or retain an empty key.
    async with _counting(db):
        for key in reservations:
            # Only jobs refused before bcrypt are eligible for a work refund.
            if key["kind"] in {"verify_ip", "verify_id"} and not busy:
                continue
            await db.execute(text("""
                UPDATE public.platform_login_attempts SET attempts = attempts - 1
                WHERE key_kind=:kind AND key_hash=:digest AND expires_at=:expires AND attempts > 0
            """), key)
            await db.execute(text("""
                DELETE FROM public.platform_login_attempts
                WHERE key_kind=:kind AND key_hash=:digest AND expires_at=:expires AND attempts = 0
            """), key)
