"""Platform throttling must execute before any password verification."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.platform import auth
from app.schemas.platform import PlatformLoginRequest


@pytest.mark.asyncio
async def test_platform_limit_precedes_password_hashing():
    db = AsyncMock()
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
    with patch("app.services.platform_login_limiter.consume_login_attempt", AsyncMock(return_value=False)):
        with patch.object(auth, "verify_password") as verify:
            with pytest.raises(HTTPException) as error:
                await auth.platform_login(PlatformLoginRequest(email="ops@example.com", password="bad"), request, db)
    assert error.value.status_code == 429
    verify.assert_not_called()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_ip_rejection_rolls_back_global_and_skips_account():
    from app.services.platform_login_limiter import consume_login_attempt, login_key
    db = AsyncMock()
    db.scalar.side_effect = [object(), None]
    assert not await consume_login_attempt(db, "  Ops@Example.COM  ", "192.0.2.1")
    params = [call.args[1] for call in db.scalar.call_args_list]
    assert [p["kind"] for p in params] == ["platform", "ip"]
    assert params[1]["digest"] == login_key("192.0.2.1")
    assert all("ops" not in p["digest"] for p in params)
    db.commit.assert_awaited_once()  # expiry cleanup only
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_platform_normalizes_account_after_allowed_ip():
    from app.services.platform_login_limiter import consume_login_attempt, login_key
    db = AsyncMock()
    db.scalar.return_value = object()
    assert await consume_login_attempt(db, "  Ops@Example.COM  ", "192.0.2.1")
    params = [call.args[1] for call in db.scalar.call_args_list]
    assert [p["kind"] for p in params] == ["platform", "ip", "account"]
    assert params[2]["digest"] == login_key("ops@example.com")
    assert db.commit.await_count == 2


def test_platform_migration_skips_tenant_schema():
    import importlib.util
    from pathlib import Path
    from unittest.mock import MagicMock
    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261116_platform_login_limits.py"
    spec = importlib.util.spec_from_file_location("platform_throttle_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with patch.object(module.context, "get_x_argument", return_value={"schema": "tenant_security"}):
        with patch.object(module, "op", MagicMock()) as op:
            module.upgrade()
            module.downgrade()
            assert not op.mock_calls
    with patch.object(module.context, "get_x_argument", return_value={}):
        with patch.object(module, "op", MagicMock()) as op:
            module.upgrade()
            assert op.create_table.call_args.kwargs["schema"] == "public"


def test_platform_throttle_is_excluded_from_business_parity():
    from app.services.tenant_schema_diff import EXCLUDED
    assert "platform_login_attempts" in EXCLUDED


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [False, True])
async def test_missing_identity_has_same_cost_and_failure_as_wrong_password(monkeypatch, platform):
    import threading
    from unittest.mock import MagicMock

    from app.api import auth as tenant_auth
    from app.core.security import hash_password, verify_password
    from app.schemas.auth import LoginRequest

    db = MagicMock()
    db.commit = AsyncMock()
    db.execute = AsyncMock()
    db.scalar = AsyncMock(return_value=object())
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.9"), headers={}, state=SimpleNamespace())
    checker_threads = []
    costs = []
    subject = SimpleNamespace(password_hash=hash_password("synthetic-private-login"))

    def check(password, digest):
        checker_threads.append(threading.get_ident())
        costs.append(digest.split("$")[2])
        return verify_password(password, digest)

    monkeypatch.setattr("app.services.platform_login_limiter.consume_login_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(auth if platform else tenant_auth, "verify_password", check)
    failures = []
    for row in (None, subject):
        db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda row=row: row)
        with pytest.raises(HTTPException) as error:
            if platform:
                await auth.platform_login(PlatformLoginRequest(email="ops@example.com", password="bad"), request, db)
            else:
                await tenant_auth.login(LoginRequest(username="test-login", password="bad"), request, db)
        failures.append((error.value.status_code, error.value.detail))
    assert failures == [(401, "Invalid credentials")] * 2
    assert costs == [subject.password_hash.split("$")[2]] * 2
    assert threading.get_ident() not in checker_threads


@pytest.mark.asyncio
async def test_cancelled_verification_does_not_release_a_running_thread():
    import asyncio
    import threading

    from app.core.password_checks import VerificationBusy, check_password

    slots = threading.BoundedSemaphore(1)
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    def check(*args):
        loop.call_soon_threadsafe(started.set)
        return finish.wait(10)

    task = asyncio.create_task(check_password("input", "fixture", check, slots=slots))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(VerificationBusy):
            await check_password("input", "fixture", check, slots=slots)
    finally:
        finish.set()
    assert await asyncio.to_thread(slots.acquire, timeout=3)
    slots.release()
    assert not await check_password("input", None, lambda *_: True, slots=slots)


@pytest.mark.parametrize(("email", "password"), [
    ("no-domain", "example"), ("ops@x@y", "example"), ("ops @internal", "example"),
    ("a" * 99 + "@x", "example"), ("a\x00@x", "example"),
    ("ops@example.com", ""), ("ops@example.com", "a" * 73),
    ("ops@example.com", "密" * 25),
])
def test_platform_login_rejects_invalid_identity_or_bcrypt_length(email, password):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        PlatformLoginRequest(email=email, password=password)


def test_platform_login_preserves_stored_case_and_bcrypt_boundary():
    email = "A" * 98 + "@x"
    login = PlatformLoginRequest(email=email, password="密" * 24)
    assert login.email == email and login.password == "密" * 24


@pytest.mark.asyncio
async def test_platform_busy_never_allocates_counters_and_rejection_releases_slot(monkeypatch):
    from threading import BoundedSemaphore

    from app.core.password_checks import check_password

    slot = BoundedSemaphore(1)
    monkeypatch.setattr(auth, "check_password", lambda *args: check_password(*args, slots=slot))
    login = PlatformLoginRequest(email="ops@example.com", password="example")
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
    consume = AsyncMock(return_value=False)
    monkeypatch.setattr("app.services.platform_login_limiter.consume_login_attempt", consume)
    db = AsyncMock()
    with slot:
        with pytest.raises(HTTPException) as busy:
            await auth.platform_login(login, request, db)
    assert busy.value.status_code == 429 and busy.value.headers["Retry-After"] == "1"
    consume.assert_not_awaited()
    db.execute.assert_not_awaited()
    for _ in range(2):
        with pytest.raises(HTTPException) as limited:
            await auth.platform_login(login, request, db)
        assert limited.value.status_code == 429 and limited.value.headers["Retry-After"] == "300"
    assert consume.await_count == 2


@pytest.mark.asyncio
async def test_platform_limiter_database_timeout_fails_closed():
    login = PlatformLoginRequest(email="ops@example.com", password="example")
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
    db = AsyncMock()
    db.execute.side_effect = TimeoutError
    with patch.object(auth, "verify_password") as verify:
        with pytest.raises(HTTPException) as error:
            await auth.platform_login(login, request, db)
    assert error.value.status_code == 503
    db.rollback.assert_awaited_once()
    verify.assert_not_called()
