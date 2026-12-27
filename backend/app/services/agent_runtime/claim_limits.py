"""Cluster-wide failure budgets independent of the claim transaction."""
import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.core.password_checks import VerificationBusy
from app.services.platform_login_limiter import login_key

TENANT_LIMIT = 30
INSTALLATION_LIMIT = 5

# Reserve before doing work, refund only a successful credential check.
# Fixed lock order and expiry matching keep concurrent retries and rollover safe.
_RESERVE = text("""
    INSERT INTO public.platform_login_attempts AS a (key_kind, key_hash, attempts, expires_at)
    VALUES (:kind, :key, 1, statement_timestamp() + interval '1 minute')
    ON CONFLICT (key_kind, key_hash) DO UPDATE SET
        attempts = CASE WHEN a.expires_at <= statement_timestamp() THEN 1 ELSE a.attempts + 1 END,
        expires_at = CASE WHEN a.expires_at <= statement_timestamp()
            THEN statement_timestamp() + interval '1 minute' ELSE a.expires_at END
    WHERE a.expires_at <= statement_timestamp() OR a.attempts < :limit
    RETURNING expires_at
""")
_REFUND = text("""
    UPDATE public.platform_login_attempts SET attempts = greatest(0, attempts - 1)
    WHERE key_kind = :kind AND key_hash = :key AND expires_at = :expiry
""")


@asynccontextmanager
async def credential_attempt(engine, binding, installation_id):
    tenant = str(binding.tenant_id) if binding else "single"
    # Unknown installation IDs share a bucket. Untrusted IDs cannot create
    # unbounded rows. Existing platform cleanup expires both new key kinds.
    keys = [
        dict(kind="claim-org", key=login_key(tenant), limit=TENANT_LIMIT),
        dict(kind="claim-id", key=login_key(f"{tenant}/{installation_id}"), limit=INSTALLATION_LIMIT),
    ]
    try:
        # Never commit or roll back the caller's tenant session. Bound the
        # additional pool checkout and never hold these locks during bcrypt.
        async with asyncio.timeout(2), engine.begin() as connection:
            for params in keys:
                expiry = await connection.scalar(_RESERVE, params)
                if expiry is None:
                    raise VerificationBusy
                params["expiry"] = expiry
    except (TimeoutError, PoolTimeout):
        raise VerificationBusy from None
    busy = False
    try:
        yield
    except VerificationBusy:
        # No bcrypt work was accepted. Do not charge this installation for
        # contention caused by other tenants.
        busy = True
    try:
        async with asyncio.timeout(2), engine.begin() as connection:
            for params in keys:
                await connection.execute(_REFUND, params)
    except (TimeoutError, PoolTimeout):
        raise VerificationBusy from None
    if busy:
        raise VerificationBusy
