"""Database-atomic fixed-window limits shared by every platform worker."""
import hashlib
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ATTEMPT_LIMIT = 10
GLOBAL_MAX = 1000
WINDOW_SECONDS = 300


def login_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def cleanup_expired(db: AsyncSession) -> None:
    # Release expiry locks before acquiring any live window. Skip counters
    # already held by other users of this shared table.
    await db.execute(text("""
        DELETE FROM public.platform_login_attempts
        WHERE (key_kind, key_hash) IN (
            SELECT key_kind, key_hash FROM public.platform_login_attempts
            WHERE expires_at <= statement_timestamp()
            ORDER BY expires_at, key_kind, key_hash LIMIT 100 FOR UPDATE SKIP LOCKED
        )
    """))
    await db.commit()


async def reserve_window(db: AsyncSession, kind: str, digest: str, cap: int, window: int) -> datetime | None:
    return await db.scalar(text("""
        INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
        VALUES (:kind, :digest, 1, statement_timestamp() + :window * interval '1 second')
        ON CONFLICT (key_kind, key_hash) DO UPDATE SET
            attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
            expires_at = CASE WHEN a.expires_at <= statement_timestamp() THEN excluded.expires_at ELSE a.expires_at END
        WHERE a.expires_at <= statement_timestamp() OR a.attempts < :cap
        RETURNING expires_at
    """), {"kind": kind, "digest": digest, "window": window, "cap": cap})


async def consume_login_attempt(db: AsyncSession, email: str, client_ip: str) -> bool:
    await cleanup_expired(db)
    # Serialize admissions on a fixed deployment key, retaining existing IP
    # and account windows. A rejected dimension must not consume another
    # source's budget or leave a fresh IP behind for a blocked account.
    for kind, value, cap in (
        ("platform", "platform-login/global", GLOBAL_MAX),
        ("ip", client_ip, ATTEMPT_LIMIT),
        ("account", email.strip().casefold(), ATTEMPT_LIMIT),
    ):
        if await reserve_window(db, kind, login_key(value), cap, WINDOW_SECONDS) is None:
            await db.rollback()
            return False
    # Count every admitted attempt, including successes and wrong passwords.
    await db.commit()
    return True
