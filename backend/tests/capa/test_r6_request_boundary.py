"""Exercise R6 ingress directly through ASGI, including suspended receive calls."""
import asyncio
from threading import BoundedSemaphore
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.api import capa_r6 as r6
from app.config import settings
from app.models.user import User

pytestmark = pytest.mark.asyncio
ROOT = f"/api/capa/{uuid4()}/d4-candidates"
WRITE = ROOT + f"/{uuid4()}/withdraw"
BODY = b'{"operation_key":"synthetic","reason":"private-segment"}'


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    app = FastAPI()
    app.include_router(r6.router)
    return app


class Input:
    def __init__(self, *chunks, stalled=False):
        self.chunks = list(chunks)
        self.stalled = stalled
        self.reads = 0
        self.waiting = asyncio.Event()

    async def __call__(self):
        self.reads += 1
        if not self.chunks and self.stalled:
            self.waiting.set()
            await asyncio.Event().wait()
        return {
            "type": "http.request", "body": self.chunks.pop(0),
            "more_body": bool(self.chunks) or self.stalled,
        }


async def exchange(app, method, receive, *, token=None, length=None, state=None):
    headers = [(b"content-type", b"application/json")]
    if token is not None:
        headers.append((b"authorization", token.encode()))
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": WRITE if method == "POST" else ROOT,
        "headers": headers, "query_string": b"", "state": state or {},
    }
    messages = []

    async def send(message):
        messages.append(message)

    async with asyncio.timeout(2):
        await app(scope, receive, send)
    assert messages[0]["type"] == "http.response.start"
    if method != "HEAD":  # FastAPI rejects the unregistered HEAD verb itself.
        assert dict(messages[0]["headers"])[b"cache-control"] == b"no-store"
    assert b"private-segment" not in b"".join(message.get("body", b"") for message in messages)
    return messages[0]["status"]


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST"])
@pytest.mark.parametrize("token", [None, "Bearer invalid"])
async def test_auth_and_read_only_methods_do_not_wait_for_input(api, method, token):
    receive = Input(b"private-segment", stalled=True)
    status = await exchange(api, method, receive, token=token)
    assert status == (405 if method == "HEAD" else 401)
    assert receive.reads == 0


@pytest.mark.requires_db
async def test_revoked_employee_session_rejected_before_receive(r6_case):
    api = FastAPI()
    api.include_router(r6.router)
    actor = r6_case.actor("revocable")
    async with r6_case.session() as db:
        await db.execute(update(User).where(User.user_id == actor.user_id).values(is_active=False))
        await db.commit()
    binding = r6_case.binding
    tenant = SimpleNamespace(id=binding.tenant_id, generation=binding.generation, schema_name=binding.schema_name)
    receive = Input(BODY, stalled=True)
    status = await exchange(api, "POST", receive, token=actor.client.headers["Authorization"],
                            state={"tenant": tenant, "tenant_binding": binding})
    assert status == 401
    assert receive.reads == 0


@pytest.fixture
def admitted(api, monkeypatch):
    # Isolate the transport; real tenant token and business paths run in the R6 suites.
    monkeypatch.setattr(r6, "get_current_user", AsyncMock(return_value=object()))
    monkeypatch.setattr(r6.service, "withdraw", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(r6.service, "list_candidates", AsyncMock(return_value={"items": []}))
    api.dependency_overrides[r6.get_request_scope] = lambda: object()
    return api


async def test_authenticated_read_and_bounded_commands(admitted):
    receive = Input(stalled=True)
    assert await exchange(admitted, "GET", receive) == 200
    assert not receive.reads
    assert await exchange(admitted, "POST", Input(BODY)) == 200
    full = BODY.ljust(65536)
    assert await exchange(admitted, "POST", Input(full[:32], full[32:])) == 200
    declared = Input(stalled=True)
    assert await exchange(admitted, "POST", declared, length=65537) == 413
    assert not declared.reads
    oversized = Input(full, b"x", stalled=True)
    assert await exchange(admitted, "POST", oversized) == 413
    assert oversized.reads == 2
    assert await exchange(admitted, "POST", Input(b'{"private-segment":')) == 422
    assert r6.service.withdraw.await_count == 2


async def test_deadline_limits_whole_transfer_and_recovers_slot(admitted, monkeypatch):
    monkeypatch.setattr(r6, "_INPUT_SLOTS", BoundedSemaphore(1))
    monkeypatch.setattr(r6, "_RECEIVE_SECONDS", 0.05)
    assert await exchange(admitted, "POST", Input(BODY, stalled=True)) == 408

    async def partial():
        await asyncio.sleep(0.01)
        return {"type": "http.request", "body": b" ", "more_body": True}

    assert await exchange(admitted, "POST", partial) == 408
    assert await exchange(admitted, "POST", Input(BODY)) == 200


async def test_capacity_rejects_without_waiting_and_releases_on_cancellation(admitted, monkeypatch):
    monkeypatch.setattr(r6, "_INPUT_SLOTS", BoundedSemaphore(1))
    occupied = Input(BODY, stalled=True)
    pending = asyncio.create_task(exchange(admitted, "POST", occupied))
    try:
        await asyncio.wait_for(occupied.waiting.wait(), timeout=1)
        rejected = Input(stalled=True)
        assert await exchange(admitted, "POST", rejected) == 429
        assert not rejected.reads
        assert await exchange(admitted, "GET", Input(stalled=True)) == 200
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert await exchange(admitted, "POST", Input(BODY)) == 200
