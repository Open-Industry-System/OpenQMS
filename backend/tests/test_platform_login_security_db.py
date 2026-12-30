"""Real shared-session/concurrency guarantees for platform rate limiting."""
import asyncio
import uuid

import pytest
from sqlalchemy import delete, select, text

from app.models.platform_login_attempt import PlatformLoginAttempt
from app.services import platform_login_limiter as limiter


@pytest.fixture
async def platform_keys(sessionmaker, monkeypatch):
    login_key = limiter.login_key
    prefix = uuid.uuid4().hex
    keys = set()

    def isolated(value):
        key = login_key(prefix + value)
        keys.add(key)
        return key

    monkeypatch.setattr(limiter, "login_key", isolated)
    try:
        yield keys
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(PlatformLoginAttempt).where(PlatformLoginAttempt.key_hash.in_(keys)))
            await session.commit()


@pytest.mark.asyncio
async def test_platform_login_atomic_shared_limit_and_expiry(sessionmaker, platform_keys):
    email = "security@example.com"
    client_ip = "192.0.2.1"
    unknown_email = "rotating@example.com"

    async def attempt():
        async with sessionmaker() as session:
            return await limiter.consume_login_attempt(session, email, client_ip)

    results = await asyncio.gather(*(attempt() for _ in range(12)))
    assert results.count(True) == 10
    assert results.count(False) == 2
    # A different session must still reject, even after request rollback.
    async with sessionmaker() as session:
        assert not await limiter.consume_login_attempt(session, email.upper(), client_ip)
        await session.rollback()
    async with sessionmaker() as session:
        assert not await limiter.consume_login_attempt(session, unknown_email, client_ip)
        assert await session.get(PlatformLoginAttempt, ("account", limiter.login_key(unknown_email))) is None
    async with sessionmaker() as session:
        rows = (await session.scalars(select(PlatformLoginAttempt).where(
            PlatformLoginAttempt.key_hash.in_(platform_keys)
        ))).all()
        assert len(rows) == 3
        assert {row.key_kind: row.attempts for row in rows} == {"platform": 10, "ip": 10, "account": 10}
        await session.execute(text("""
            UPDATE public.platform_login_attempts SET expires_at = statement_timestamp() - interval '1 second'
            WHERE key_hash = ANY(:hashes)
        """), {"hashes": list(platform_keys)})
        await session.commit()
    assert await attempt()


@pytest.mark.asyncio
async def test_platform_global_admission_bounds_new_keys_across_sessions(sessionmaker, monkeypatch, platform_keys):
    monkeypatch.setattr(limiter, "GLOBAL_MAX", 5)

    async def attempt(i):
        async with sessionmaker() as session:
            return await limiter.consume_login_attempt(session, f"ops{i}@example.com", f"192.0.2.{i}")

    results = await asyncio.gather(*(attempt(i) for i in range(16)))
    assert results.count(True) == 5
    before = set(platform_keys)
    assert not await attempt(99)
    assert platform_keys == before
    async with sessionmaker() as session:
        stats = await session.execute(text("""
            SELECT key_kind, count(*), sum(attempts) FROM public.platform_login_attempts
            WHERE key_hash = ANY(:keys) GROUP BY key_kind
        """), {"keys": list(platform_keys)})
        assert {k: (count, n) for k, count, n in stats} == {
            "platform": (1, 5), "ip": (5, 5), "account": (5, 5),
        }
        await session.execute(text("""
            UPDATE public.platform_login_attempts SET expires_at = now() - interval '1 second'
            WHERE key_hash = ANY(:keys)
        """), {"keys": list(platform_keys)})
        await session.commit()
    assert await attempt(100)


@pytest.mark.asyncio
async def test_account_denial_cannot_allocate_rotating_ips_or_drain_global(sessionmaker, monkeypatch, platform_keys):
    monkeypatch.setattr(limiter, "GLOBAL_MAX", 11)
    async with sessionmaker() as session:
        for i in range(10):
            assert await limiter.consume_login_attempt(session, "ops@example.com", f"192.0.2.{i}")
        for i in range(10, 15):
            source = f"192.0.2.{i}"
            assert not await limiter.consume_login_attempt(session, "OPS@example.com", source)
            assert await session.get(PlatformLoginAttempt, ("ip", limiter.login_key(source))) is None
        assert await limiter.consume_login_attempt(session, "other@example.com", "192.0.2.16")
        assert not await limiter.consume_login_attempt(session, "more@example.com", "192.0.2.17")


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("root_path", ["", "/openqms"])
async def test_platform_http_login_and_shared_budget(sessionmaker, monkeypatch, platform_keys, root_path):
    from httpx import ASGITransport, AsyncClient

    from app.core.security import PLATFORM_AUDIENCE, PLATFORM_ISSUER, hash_password, verify_token
    from app.main import app
    from app.models.platform_admin import PlatformAdminUser

    monkeypatch.setattr(limiter, "GLOBAL_MAX", 1)
    credentials = dict(email=f"ops-{uuid.uuid4().hex}@example.com", password="test-login")
    admin_id = uuid.uuid4()
    path = root_path + "/api/platform/auth/login"
    try:
        async with sessionmaker() as session:
            session.add(PlatformAdminUser(id=admin_id, email=credentials["email"],
                                          password_hash=hash_password(credentials["password"])))
            await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app, root_path=root_path), base_url="http://test") as client:
            invalid = await client.post(path, json={**credentials, "password": "private-input" * 8})
            assert invalid.status_code == 422 and "private-input" not in invalid.text
            oversized = await client.post(path, json={**credentials, "email": "x" * 4096})
            assert oversized.status_code == 413
            assert not platform_keys
            success = await client.post(path, json=credentials)
            assert success.status_code == 200
            claims = verify_token(success.json()["access_token"], PLATFORM_ISSUER, PLATFORM_AUDIENCE)
            assert claims["sub"] == str(admin_id) and claims["is_platform_admin"]
        transport = ASGITransport(app=app, root_path=root_path, client=("192.0.2.17", 50000))
        async with AsyncClient(transport=transport, base_url="http://test") as other:
            limited = await other.post(path, json={**credentials, "email": "other@example.com"})
            assert limited.status_code == 429 and limited.headers["Retry-After"] == "300"
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(PlatformAdminUser).where(PlatformAdminUser.id == admin_id))
            await session.commit()


@pytest.mark.asyncio
async def test_expiry_batch_skips_locked_rows_and_leaves_live_shared_budgets(sessionmaker, platform_keys):
    # Search, ingestion and attachment counters share this table.
    kinds = ("rag-min", "push-req", "task-file")
    stale = [limiter.login_key(f"old-{i}") for i in range(102)]
    live = [limiter.login_key(kind) for kind in kinds]
    async with sessionmaker() as session:
        await session.execute(text("""
            INSERT INTO public.platform_login_attempts (key_kind, key_hash, attempts, expires_at)
            VALUES (:kind, :key, 7, now() + make_interval(days => :days))
        """), [dict(kind=kinds[i % 3], key=key, days=-365 if i < len(stale) else 1)
               for i, key in enumerate(stale + live)])
        await session.commit()
    async with sessionmaker() as other, sessionmaker() as session:
        await other.get(PlatformLoginAttempt, (kinds[0], stale[0]), with_for_update=True)
        assert await asyncio.wait_for(limiter.consume_login_attempt(session, "ops@example.com", "192.0.2.1"), 5)
        rows = (await session.execute(select(
            PlatformLoginAttempt.key_hash, PlatformLoginAttempt.attempts
        ).where(PlatformLoginAttempt.key_hash.in_(stale + live)))).all()
        kept = dict(rows)
        assert len(kept) == 5 and stale[0] in kept
        assert all(kept[key] == 7 for key in live)
