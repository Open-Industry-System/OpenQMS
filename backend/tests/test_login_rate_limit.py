import pytest
from fastapi import HTTPException

from app.api import auth


def setup_function():
    auth._login_attempts.clear()


def test_different_clients_have_independent_login_budgets():
    for _ in range(auth._LOGIN_RATE_LIMIT):
        auth._check_login_rate_limit("198.51.100.10")

    with pytest.raises(HTTPException) as exc:
        auth._check_login_rate_limit("198.51.100.10")
    assert exc.value.status_code == 429

    auth._check_login_rate_limit("198.51.100.11")
    assert len(auth._login_attempts["198.51.100.11"]) == 1


def test_login_attempts_expire_after_rate_limit_window(monkeypatch):
    monkeypatch.setattr(auth.time, "time", lambda: 1_000.0)
    for _ in range(auth._LOGIN_RATE_LIMIT):
        auth._check_login_rate_limit("198.51.100.10")

    monkeypatch.setattr(
        auth.time, "time", lambda: 1_000.0 + auth._LOGIN_RATE_WINDOW
    )
    auth._check_login_rate_limit("198.51.100.10")

    assert len(auth._login_attempts["198.51.100.10"]) == 1


def test_preview_only_accepts_private_web_source(monkeypatch):
    from fastapi import Request

    from app.config import settings
    from app.services.preview_login_limiter import client_source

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


async def test_preview_login_atomic_and_independent(sessionmaker, monkeypatch):
    import asyncio
    from uuid import uuid4

    from sqlalchemy import text

    from app.services import preview_login_limiter as limiter
    from app.services.platform_login_limiter import login_key

    monkeypatch.setattr(limiter, 'SOURCE_MAX', 3)
    monkeypatch.setattr(limiter, 'ACCOUNT_MAX', 4)
    monkeypatch.setattr(limiter, 'GLOBAL_MAX', 6)
    name = uuid4().hex
    users = [name, name + "1", name + "2"]
    ips = [f"{name}-{i}" for i in range(4)]
    keys = [login_key(s) for s in ips + ["test:" + u for u in users] + ["all"]]

    async def attempt(user, source, success=False):
        async with sessionmaker() as session:
            try:
                slot = await limiter.reserve(session, user, source, "test")
            except HTTPException as exc:
                assert exc.status_code == 429
                return False
            if success:
                await limiter.refund(session, slot)
                await session.commit()
            return True

    try:
        results = await asyncio.gather(*[attempt(name, ips[0]) for _ in range(7)])
        assert results.count(True) == 3
        assert not await attempt(users[1], ips[0])
        for _ in range(6):
            assert await attempt(name, ips[1], success=True)
        assert await attempt(name, ips[1])
        assert not await attempt(name.upper(), ips[2])
        assert await attempt(users[1], ips[2])
        assert await attempt(users[2], ips[3])
        assert not await attempt(users[2], ips[2])
        async with sessionmaker() as session:
            await session.execute(text("UPDATE public.platform_login_attempts SET expires_at = now() - interval '1 second' "
                                       "WHERE key_hash=ANY(:keys) AND key_kind LIKE 'preview%'"), {"keys": keys})
            await session.commit()
        assert await attempt(name, ips[0])
    finally:
        async with sessionmaker() as session:
            await session.execute(text("DELETE FROM public.platform_login_attempts "
                                       "WHERE key_hash=ANY(:keys) AND key_kind LIKE 'preview%'"), {"keys": keys})
            await session.commit()
