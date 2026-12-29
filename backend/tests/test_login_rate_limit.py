import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api import auth
from app.config import settings
from app.schemas.auth import LoginRequest
from app.services import employee_login_limiter as limiter
from app.services.platform_login_limiter import login_key
from app.services.preview_login_limiter import client_source


def test_preview_only_accepts_private_web_source(monkeypatch):
    def source(*headers):
        return client_source(Request({"type": "http", "client": ("172.22.0.7", 1234), "headers": list(headers)}))

    monkeypatch.setattr(settings, "PREVIEW_LOGIN_PROXY_TOKEN", "private-test-token")
    proxy = (b"x-openqms-proxy", b"private-test-token")
    ip = (b"x-openqms-client", b"::ffff:192.0.2.8")
    assert source((b"x-forwarded-for", b"192.0.2.9"), ip) == "172.22.0.7"
    assert source(proxy, ip) == "192.0.2.8"
    for headers in [(proxy, ip, ip), (proxy, proxy, ip), ((proxy[0], b"wrong"), ip),
                    (proxy, (ip[0], b"192.0.2.8, 192.0.2.9"))]:
        with pytest.raises(HTTPException) as error:
            source(*headers)
        assert error.value.status_code == 400
    monkeypatch.setattr(settings, "PREVIEW_LOGIN_PROXY_TOKEN", "")
    assert source(proxy, ip) == "172.22.0.7"


@pytest.fixture
async def isolated_limits(sessionmaker, monkeypatch):
    # Scope all keys, including the deployment bucket, to this test case.
    # Never reset unrelated limiter state in a shared test database.
    tag = uuid4().hex
    digests = set()

    def key(value):
        result = login_key(tag + value)
        digests.add(result)
        return result

    monkeypatch.setattr(limiter, "login_key", key)
    monkeypatch.setattr(settings, "PREVIEW_LOGIN_PROXY_TOKEN", "")
    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", "disabled")
    try:
        yield digests
    finally:
        async with sessionmaker() as session:
            await session.execute(text("DELETE FROM public.platform_login_attempts WHERE key_hash=ANY(:keys)"),
                                  {"keys": list(digests)})
            await session.commit()


@pytest.mark.parametrize("mode", ["disabled", "preview"])
async def test_login_atomic_and_independent(sessionmaker, monkeypatch, isolated_limits, mode):
    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", mode)
    monkeypatch.setattr(limiter, "SOURCE_MAX", 3)
    monkeypatch.setattr(limiter, "ACCOUNT_MAX", 4)
    monkeypatch.setattr(limiter, "GLOBAL_MAX", 6)

    async def attempt(user, source, tenant="left", success=False):
        async with sessionmaker() as session:
            try:
                slot = await limiter.reserve(session, user, source, tenant)
            except HTTPException as exc:
                assert exc.status_code == 429
                return False
            if success:
                await limiter.refund(session, slot)
                await session.commit()
            return True

    results = await asyncio.gather(*[attempt("alice", "source0") for _ in range(7)])
    assert results.count(True) == 3
    assert not await attempt("other", "source0")
    for _ in range(6):
        assert await attempt("alice", "source1", success=True)
    assert await attempt("alice", "source1")
    assert not await attempt(" ALICE ", "source2")
    assert await attempt("alice", "source2", tenant="right")
    assert await attempt("bob", "source3")
    # Once full, even brand-new sources and names cannot allocate a row.
    before = set(isolated_limits)
    for i in range(5):
        assert not await attempt(f"fresh{i}", f"rotated{i}")
    assert isolated_limits == before
    async with sessionmaker() as session:
        rows = await session.execute(text("""
            SELECT key_kind, sum(attempts), count(*)
            FROM public.platform_login_attempts WHERE key_hash=ANY(:keys)
            GROUP BY key_kind
        """), {"keys": list(isolated_limits)})
        prefix = "preview" if mode == "preview" else "login"
        assert {k: (n, c) for k, n, c in rows} == {
            prefix: (6, 1), prefix + "_ip": (6, 4), prefix + "_id": (6, 3),
            "verify_ip": (12, 4), "verify_id": (12, 3),
        }


async def test_expired_rows_are_deleted_and_late_success_cannot_refund_new_window(sessionmaker, isolated_limits):
    async with sessionmaker() as session:
        old = await limiter.reserve(session, "bob", "old-source", "team")
        await session.execute(text("UPDATE public.platform_login_attempts SET expires_at = now() - interval '1 second' "
                                   "WHERE key_hash=ANY(:keys)"), {"keys": list(isolated_limits)})
        await session.commit()
        new = await limiter.reserve(session, "bob", "new-source", "team")
        await limiter.refund(session, old)
        await session.commit()
        query = text("SELECT key_kind, key_hash, attempts FROM public.platform_login_attempts WHERE key_hash=ANY(:keys)")
        assert set((await session.execute(query, {"keys": list(isolated_limits)})).all()) == {
            (key["kind"], key["digest"], 1) for key in new
        }
        await limiter.refund(session, new)
        await session.commit()
        assert set((await session.execute(query, {"keys": list(isolated_limits)})).all()) == {
            (key["kind"], key["digest"], 1) for key in new if key["kind"].startswith("verify_")
        }


@pytest.mark.parametrize("error", [SQLAlchemyError("unavailable"), TimeoutError()])
async def test_limiter_failure_blocks_login_before_verification(monkeypatch, error):
    db = SimpleNamespace(execute=AsyncMock(side_effect=error), rollback=AsyncMock())
    check = AsyncMock()
    monkeypatch.setattr(auth, "check_password", check)
    request = Request({"type": "http", "headers": [], "client": ("192.0.2.10", 1234)})
    with pytest.raises(HTTPException) as exc:
        await auth.login(LoginRequest(username="test", password="example"), request, db)
    assert exc.value.status_code == 503
    check.assert_not_awaited()
    db.rollback.assert_awaited_once()


@pytest.mark.requires_db
async def test_production_login_refunds_busy_rejects_rotating_sources_before_bcrypt(admin_client, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.core.password_checks import VerificationBusy
    from app.main import app

    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", "disabled")
    monkeypatch.setattr(settings, "PREVIEW_LOGIN_PROXY_TOKEN", "")
    monkeypatch.setattr(limiter, "GLOBAL_MAX", 1)
    # Isolate the global key from committed failures made by other test cases.
    tag = uuid4().hex
    monkeypatch.setattr(limiter, "login_key", lambda value: login_key(tag + value))
    check = AsyncMock(side_effect=[VerificationBusy(), False])
    monkeypatch.setattr(auth, "check_password", check)
    path = "/api/auth/login"
    credentials = {"username": "missing-" + tag, "password": "test-login"}
    busy = await admin_client.post(path, json=credentials)
    assert busy.status_code == 429 and busy.headers["Retry-After"] == "1"
    assert (await admin_client.post(path, json=credentials)).status_code == 401
    transport = ASGITransport(app=app, client=("192.0.2.99", 1234))
    async with AsyncClient(transport=transport, base_url="http://test") as other:
        rejected = await other.post(path, json={**credentials, "username": "other-" + tag})
    assert rejected.status_code == 429 and rejected.headers["Retry-After"] == "300"
    assert check.await_count == 2


async def test_success_windows_atomic_by_account_and_source(sessionmaker, monkeypatch, isolated_limits):
    monkeypatch.setattr(limiter, "VERIFY_ACCOUNT_MAX", 2)
    monkeypatch.setattr(limiter, "VERIFY_SOURCE_MAX", 2)

    async def login(user, source, tenant="left"):
        async with sessionmaker() as session:
            try:
                reservations = await limiter.reserve(session, user, source, tenant)
            except HTTPException as exc:
                assert exc.status_code == 429 and exc.headers["Retry-After"] == "60"
                return False
            await limiter.refund(session, reservations)
            await session.commit()
            return True

    assert sum(await asyncio.gather(*(login("alice", f"ip{i}") for i in range(5)))) == 2
    assert not await login(" ALICE ", "office")
    assert await login("alice", "office", tenant="right")
    assert await login("bob", "office")
    assert not await login("carol", "office")
    assert await login("carol", "other")


async def test_one_user_cannot_take_all_bcrypt_slots(sessionmaker, isolated_limits):
    async with sessionmaker() as first, sessionmaker() as second, sessionmaker() as third:
        one = await limiter.reserve(first, "alice", "ip1", "tenant")
        two = await limiter.reserve(second, "alice", "ip2", "tenant")
        three = await limiter.reserve(third, "alice", "ip3", "tenant")
        assert await limiter.verification_slot(first, one)
        assert await limiter.verification_slot(second, two)
        assert not await limiter.verification_slot(third, three)
        await first.rollback()
        assert await limiter.verification_slot(third, three)
