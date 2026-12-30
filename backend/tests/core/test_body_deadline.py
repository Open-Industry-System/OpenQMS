"""ASGI body admission tests with synthetic messages and no external traffic."""
import asyncio

import pytest
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.core import import_body_limit as limits


def guarded():
    app = FastAPI()

    @app.post("/api/auth/login")
    async def login(payload: dict):
        return payload

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.put("/api/fmea/doc")
    async def update(request: Request):
        return await request.json()

    async def passthrough(request, call_next):
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)
    app.add_middleware(limits.ImportBodyLimitMiddleware)
    return app


async def invoke(app, receive, path="/api/auth/login", method="POST", peer="client"):
    messages = []

    async def send(message):
        messages.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "method": method, "scheme": "http",
             "path": path, "root_path": "", "query_string": b"", "client": (peer, 1),
             "headers": [(b"content-type", b"application/json"), (b"transfer-encoding", b"chunked")]}
    finished = False

    async def stream():
        nonlocal finished
        if finished:
            await asyncio.Future()
        message = await receive()
        finished = not message.get("more_body", False)
        return message

    await asyncio.wait_for(app(scope, stream, send), 1)
    start, = [m for m in messages if m["type"] == "http.response.start"]
    return start["status"]


async def complete():
    return {"type": "http.request", "body": b"{}", "more_body": False}


@pytest.mark.parametrize(("path", "method"), [("/api/auth/login", "POST"), ("/api/fmea/doc", "PUT")])
async def test_trickle_cannot_extend_whole_body_deadline(monkeypatch, path, method):
    monkeypatch.setattr(limits, "BODY_SECONDS", 0.035)
    app = guarded()

    async def partial():
        await asyncio.sleep(0.01)
        return {"type": "http.request", "body": b" ", "more_body": True}

    assert await invoke(app, partial, path, method) == 408
    assert await invoke(app, complete, path, method) == 200


async def test_per_peer_and_global_rejection_preserve_health_and_release_on_cancel(monkeypatch):
    monkeypatch.setattr(limits, "MAX_BODY_READERS", 2)
    monkeypatch.setattr(limits, "MAX_PEER_READERS", 1)
    app = guarded()
    reading = asyncio.Event()

    async def stalled():
        reading.set()
        await asyncio.Future()

    async def unused():
        pytest.fail("overloaded request must not read a body")

    tasks = []
    try:
        for peer in ("a", "b"):
            reading.clear()
            tasks.append(asyncio.create_task(invoke(app, stalled, peer=peer)))
            await asyncio.wait_for(reading.wait(), 1)
            assert await invoke(app, unused, peer=peer) == 429
        assert await invoke(app, unused, peer="c") == 429
        assert await invoke(app, complete, "/api/health", "GET") == 200
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert await invoke(app, complete, peer="a") == 200
    assert await invoke(app, complete, peer="b") == 200


async def test_longer_deadline_only_for_upload_routes(monkeypatch):
    monkeypatch.setattr(limits, "BODY_SECONDS", 0)
    app = FastAPI()

    @app.api_route("/api/suppliers/import", methods=["POST", "PUT"])
    async def read(payload: dict):
        return payload

    guarded_app = limits.ImportBodyLimitMiddleware(app)
    path = "/api/suppliers/import"
    assert await invoke(guarded_app, complete, path) == 200
    assert await invoke(guarded_app, complete, path, "PUT") == 408
    assert guarded_app.readers == 0 and not guarded_app.by_peer


async def test_disconnect_returns_slot_before_next_request(monkeypatch):
    monkeypatch.setattr(limits, "MAX_BODY_READERS", 1)

    async def read(scope, receive, send):
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def disconnect():
        return {"type": "http.disconnect"}

    app = limits.ImportBodyLimitMiddleware(read)
    await app({"type": "http", "method": "POST", "path": "/api/auth/login", "headers": []},
              disconnect, None)
    assert await invoke(app, complete) == 204
    assert not app.by_peer
