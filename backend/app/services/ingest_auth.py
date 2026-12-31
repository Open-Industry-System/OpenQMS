"""Server-issued connector tokens and shared PostgreSQL failure budgets."""
import asyncio
import secrets
import uuid

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.audit import AuditLog
from app.services.platform_login_limiter import login_key


def reject_submitted_key(config):
    auth = (config or {}).get("auth_config") or {}
    if not isinstance(auth, dict) or {"inbound_api_key", "api_key_hash"}.intersection(auth):
        raise HTTPException(400, "请使用入站密钥轮换接口")


def issue_key(connection, db, user_id):
    token = secrets.token_urlsafe(32)
    config = dict(connection.config or {})
    auth = dict(config.get("auth_config") or {})
    auth.pop("inbound_api_key", None)
    auth["api_key_hash"] = "v2:" + login_key(token)
    connection.config = {**config, "auth_config": auth}
    db.add(AuditLog(table_name=connection.__tablename__, record_id=connection.connection_id,
                    action="rotate_inbound_key", factory_id=connection.factory_id, operated_by=user_id))
    return token


async def _charge(db, budgets):
    # Counters must survive rollback of the rejected business request.
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    try:
        async with asyncio.timeout(2), engine.begin() as counters:
            await counters.execute(text("""
                DELETE FROM public.platform_login_attempts WHERE (key_kind, key_hash) IN (
                    SELECT key_kind, key_hash FROM public.platform_login_attempts
                    WHERE expires_at <= statement_timestamp() ORDER BY expires_at
                    LIMIT 64 FOR UPDATE SKIP LOCKED)
            """))
            for key, cap in budgets:
                count = await counters.scalar(text("""
                    INSERT INTO public.platform_login_attempts AS a
                        (key_kind, key_hash, attempts, expires_at)
                    VALUES ('ingest', :key, 1, statement_timestamp() + interval '1 minute')
                    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
                        attempts = CASE WHEN a.expires_at <= statement_timestamp()
                                        THEN 1 ELSE least(a.attempts+1, :cap+1) END,
                        expires_at = CASE WHEN a.expires_at <= statement_timestamp()
                                          THEN excluded.expires_at ELSE a.expires_at END
                    RETURNING attempts
                """), {"key": key, "cap": cap})
                if count > cap:
                    return False
            return True
    except (TimeoutError, SQLAlchemyError):
        raise HTTPException(503, "认证服务暂不可用") from None


async def authenticate(request, db, model):
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding else "single"
    source = request.client.host if request.client else "unknown"
    try:
        identity = uuid.UUID(request.headers.get("X-Connection-Id", ""))
    except ValueError:
        identity = None
    conn = await db.get(model, identity) if identity else None
    # The counters below describe failures only. A known connection ID must
    # never let another caller deny a valid, active connector its next push.
    token = request.headers.get("X-API-Key", "")
    auth = ((conn.config or {}).get("auth_config") or {}) if conn else {}
    stored = auth.get("api_key_hash") if isinstance(auth, dict) else None
    if (conn and conn.is_active and len(token) == 43 and isinstance(stored, str)
            and secrets.compare_digest(stored.encode(), ("v2:" + login_key(token)).encode())):
        return conn

    # Unknown IDs share a bucket. Never allocate a counter per arbitrary UUID.
    target = f"{model.__tablename__}/{identity}" if conn else "unknown"
    budgets = [(login_key(f"ingest/{tenant}/{name}"), cap) for name, cap in
               (("tenant", 300), (f"ip/{source}", 30), (f"target/{target}", 10))]
    blocked = await db.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM public.platform_login_attempts
        WHERE key_kind='ingest' AND expires_at > statement_timestamp()
        AND ((key_hash=:tenant AND attempts>=300) OR (key_hash=:ip AND attempts>=30)
             OR (key_hash=:target AND attempts>=10)))
    """), dict(zip(("tenant", "ip", "target"), (k for k, _ in budgets), strict=True)))
    if not blocked and await _charge(db, budgets):
        raise HTTPException(401, "Invalid API Key")
    raise HTTPException(429, "认证失败次数过多", headers={"Retry-After": "60"})
