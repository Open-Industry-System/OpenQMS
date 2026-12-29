"""The pinned model transport must enforce its budget before SDK parsing."""
import asyncio
import json
from contextlib import asynccontextmanager
from threading import BoundedSemaphore
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.services.agent import provider_adapter
from app.services.agent_runtime import model_egress as egress

pytestmark = pytest.mark.asyncio
BASE = "https://approved.example.test/v1"
JSON = ("content-type", "application/json; charset=utf-8")


class Witness(httpx.AsyncByteStream):
    def __init__(self, *chunks, block=False):
        self.chunks = chunks
        self.seen = []
        self.requests = []
        self.closed = False
        self.block = block
        self.entered = asyncio.Event()

    async def __aiter__(self):
        self.entered.set()
        for chunk in self.chunks:
            self.seen.append(chunk)
            yield chunk
        if self.block:
            await asyncio.Future()

    async def aclose(self):
        self.closed = True


@asynccontextmanager
async def transport(stream, *headers, status=200, protocol="chat_completions"):
    row = SimpleNamespace(base_url=BASE, provider="openai", api_protocol=protocol, allowed_addresses=["127.0.0.1"])
    pinned = egress.PinnedTransport(row)
    await pinned.transport.aclose()

    def send(request):
        stream.requests.append(request)
        return httpx.Response(status, headers=[JSON, *headers], stream=stream)

    pinned.transport = httpx.MockTransport(send)
    async with pinned:
        yield pinned


async def request(pinned):
    return await pinned.handle_async_request(httpx.Request("POST", BASE + "/chat/completions"))


@pytest.mark.parametrize(("status", "headers"), [
    (307, [("location", "https://other.example.test/")]),
    (429, [("retry-after", "1")]),
    (500, []),
    (200, [("content-encoding", "gzip")]),
    (200, [("content-encoding", "br"), ("content-encoding", "identity")]),
    (200, [("content-type", "text/event-stream")]),
    (200, [("content-length", "2"), ("content-length", "2")]),
    (200, [("content-length", "2"), ("transfer-encoding", "chunked")]),
    (200, [("transfer-encoding", "gzip, chunked")]),
    (200, [("content-length", "-1")]),
    (200, [("content-length", str(egress._MODEL_RESPONSE_BYTES + 1))]),
])
async def test_header_denial_closes_before_read_and_never_retries(status, headers):
    stream = Witness(b"unread")
    async with transport(stream, *headers, status=status) as pinned:
        for _ in range(2):
            with pytest.raises(PermissionError, match=egress.UNAVAILABLE):
                await request(pinned)
    assert stream.closed and not stream.seen and len(stream.requests) == 1


@pytest.mark.parametrize(("headers", "chunks"), [
    ([("content-length", "3")], [b"{}"]),
    ([], [b'{"message":"\xff"}']),
    ([], [b'{\x00}\x00']),
    ([], []),
])
async def test_invalid_framing_or_encoding_never_reaches_sdk(headers, chunks):
    stream = Witness(*chunks)
    async with transport(stream, *headers) as pinned:
        with pytest.raises(PermissionError):
            await request(pinned)
    assert stream.closed


async def test_declared_length_is_also_an_incremental_limit():
    stream = Witness(b"{", b"}", b"never read")
    async with transport(stream, ("content-length", "1")) as pinned:
        with pytest.raises(PermissionError):
            await request(pinned)
    assert stream.seen == [b"{", b"}"] and stream.closed


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("overflow", [False, True])
async def test_sdk_receives_only_complete_bounded_identity_json(monkeypatch, protocol, overflow):
    if protocol == "chat_completions":
        value = {"id": "c", "model": "synthetic", "object": "chat.completion", "created": 1,
                 "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]}
    else:
        value = {"id": "r", "object": "response", "created_at": 1, "status": "completed", "model": "synthetic",
                 "output": [{"type": "message", "id": "m", "role": "assistant", "status": "completed",
                             "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]}
    body = json.dumps(value).encode()
    monkeypatch.setattr(egress, "_MODEL_RESPONSE_BYTES", len(body))
    parts = [body[:32], body[32:]]
    stream = Witness(*(parts + ([b" ", b"never read"] if overflow else [])))
    async with transport(stream, ("transfer-encoding", "chunked"), protocol=protocol) as pinned:
        pc = provider_adapter.build_deployment_client("openai", "synthetic", BASE, "synthetic",
                                                      transport=pinned, api_protocol=protocol)
        try:
            messages = [{"role": "user", "content": "synthetic"}]
            if overflow:
                with pytest.raises((openai.APIConnectionError, PermissionError)):
                    await provider_adapter.chat_with_tools(pc, messages, [])
            else:
                turn = await provider_adapter.chat_with_tools(pc, messages, [])
                assert turn.content == "ok"
        finally:
            await pc.client.close()
    assert stream.closed and len(stream.requests) == 1
    assert stream.requests[0].headers["accept-encoding"] == "identity"
    assert stream.seen == (parts + [b" "] if overflow else parts)


async def test_deadline_closes_and_frees_capacity(monkeypatch):
    monkeypatch.setattr(egress, "_MODEL_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(egress, "_MODEL_SLOTS", BoundedSemaphore(1))
    stream = Witness(b"{", block=True)
    async with transport(stream) as pinned:
        with pytest.raises(PermissionError):
            await asyncio.wait_for(request(pinned), timeout=2)
    assert stream.closed
    async with transport(Witness(b"{}")) as other:
        assert (await request(other)).json() == {}


async def test_busy_denied_before_send_and_cancellation_releases_capacity(monkeypatch):
    monkeypatch.setattr(egress, "_MODEL_SLOTS", BoundedSemaphore(1))
    first = Witness(b"{", block=True)
    second = Witness(b"{}")
    async with transport(first) as active, transport(second) as other:
        task = asyncio.create_task(request(active))
        try:
            await asyncio.wait_for(first.entered.wait(), timeout=1)
            with pytest.raises(PermissionError):
                await asyncio.wait_for(request(other), timeout=1)
            assert not second.requests
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert first.closed and (await request(other)).json() == {}
