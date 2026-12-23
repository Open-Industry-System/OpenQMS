"""Admission for the shared preview. IP headers are private to the web/backend hop."""
import hmac
from ipaddress import ip_address

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.platform_login_limiter import WINDOW_SECONDS, login_key

SOURCE_MAX = 10
ACCOUNT_MAX = 20
GLOBAL_MAX = 1000


def client_source(request: Request) -> str:
    # The outer edge replaces XFF. Only Web Caddy knows that peer, and overwrites
    # both private headers. Uvicorn deliberately ignores public proxy headers.
    peer = request.client.host if request.client else "unknown"
    token = settings.PREVIEW_LOGIN_PROXY_TOKEN
    supplied = request.headers.getlist("x-openqms-proxy")
    if not token or not supplied:
        return peer
    addresses = request.headers.getlist("x-openqms-client")
    if (len(supplied) != 1 or not hmac.compare_digest(token.encode(), supplied[0].encode())
            or len(addresses) != 1 or "%" in addresses[0]):
        raise HTTPException(400, "Invalid preview proxy")
    try:
        address = ip_address(addresses[0])
        return str(getattr(address, "ipv4_mapped", None) or address)
    except ValueError as exc:
        raise HTTPException(400, "Invalid preview proxy") from exc


async def reserve(db: AsyncSession, username: str, source: str, tenant: str) -> list[dict]:
    # Namespaced keys share the platform expiry index and its bounded cleanup.
    # All three reservations commit together before bcrypt; never lock a bucket
    # during password verification. A blocked source cannot allocate more keys.
    await db.execute(text("""
        DELETE FROM public.platform_login_attempts
        WHERE (key_kind, key_hash) IN (
            SELECT key_kind, key_hash FROM public.platform_login_attempts
            WHERE expires_at <= statement_timestamp()
            ORDER BY expires_at, key_kind, key_hash LIMIT 100 FOR UPDATE SKIP LOCKED
        )
    """))
    await db.commit()
    reservations = []
    for kind, value, cap in (
        ("preview_ip", source, SOURCE_MAX),
        ("preview_id", tenant + ":" + username.strip().casefold(), ACCOUNT_MAX),
        ("preview", "all", GLOBAL_MAX),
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
        """), {**key, "window": WINDOW_SECONDS, "cap": cap})
        if expires is None:
            await db.rollback()
            raise HTTPException(429, "登录尝试过于频繁，请稍后重试", headers={"Retry-After": str(WINDOW_SECONDS)})
        reservations.append({**key, "expires": expires})
    await db.commit()
    return reservations


async def refund(db: AsyncSession, reservations: list[dict]) -> None:
    # A late successful response must never refund a later window. Delete empty
    # counters in the same transaction so successful traffic leaves no keys.
    for key in reservations:
        await db.execute(text("""
            UPDATE public.platform_login_attempts SET attempts = attempts - 1
            WHERE key_kind=:kind AND key_hash=:digest AND expires_at=:expires AND attempts > 0
        """), key)
        await db.execute(text("""
            DELETE FROM public.platform_login_attempts
            WHERE key_kind=:kind AND key_hash=:digest AND expires_at=:expires AND attempts = 0
        """), key)
