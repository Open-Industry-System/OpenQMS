"""Synthetic streams exercise the real HTTPX and SDK clients without a network."""
import asyncio
import json
from threading import BoundedSemaphore
from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.services import bounded_http as wire
from app.services.embedding_provider import OllamaEmbeddingProvider, OpenAIEmbeddingProvider
from app.services.llm_provider import LocalProvider, OpenAIProvider
from app.services.supplier_risk import notifier

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def allowed_test_model(monkeypatch):
    monkeypatch.setattr(settings, "AI_ALLOWED_ORIGINS", [
        "https://model.invalid", "https://api.openai.com", "https://api.anthropic.com",
    ])
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def upstream(monkeypatch):
    calls, replies = [], []

    async def send(_transport, request):
        assert request.headers["Accept-Encoding"] == "identity"
        calls.append((request.url, request.headers, request.content))
        return replies.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return calls, replies


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setattr(notifier, "_resolve_public_ip", lambda _: "8.8.8.8")
    monkeypatch.setattr(notifier, "_alert_to_dict", lambda _: {"alert_id": "a"})
    from uuid import uuid4
    from cryptography.fernet import Fernet
    monkeypatch.setenv("RISK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    channel = SimpleNamespace(channel_id=uuid4())
    channel.config = notifier.seal_webhook(
        {"url": "https://notify.invalid/canary?q=canary", "secret": "test", "bearer_token": "synthetic"}, channel.channel_id,
    )
    return lambda: notifier._send_webhook(channel, SimpleNamespace(alert_id="a"))


@pytest.mark.parametrize(("headers", "reads"), [
    ({"Content-Length": str(wire.WEBHOOK_BYTES + 1)}, 0),
    ({"Content-Length": "-1"}, 0),
    ({"Content-Length": "2", "Transfer-Encoding": "chunked"}, 0),
    ({"Content-Encoding": "gzip"}, 0),
    ({"Transfer-Encoding": "chunked"}, 2),
    ({}, 2),
])
async def test_webhook_aborts_closes_and_releases(upstream, webhook, headers, reads, caplog):
    caplog.set_level("INFO")
    calls, replies = upstream
    for _ in range(6):
        stream = Stream(b"a" * wire.WEBHOOK_BYTES, b"b", b"never")
        replies.append(httpx.Response(200, headers=headers, stream=stream))
        with pytest.raises(RuntimeError, match="Webhook"):
            await webhook()
        assert stream.closed and stream.reads == reads
    replies.append(httpx.Response(204, stream=Stream()))
    await webhook()
    assert len(calls) == 7
    url, sent, payload = calls[-1]
    assert url.host == "8.8.8.8" and sent["Host"] == "notify.invalid"
    assert sent["Authorization"] == "Bearer synthetic"
    assert sent["X-Signature"] == notifier._sign_payload("test", payload)
    assert "canary" not in caplog.text


async def test_deadline_frees_slot_and_closes_partial_body(upstream, monkeypatch):
    started = asyncio.Event()

    class Slow(Stream):
        async def __aiter__(self):
            started.set()
            while True:
                await asyncio.sleep(.005)
                yield b"x"

    monkeypatch.setattr(wire, "_MODEL_SLOTS", BoundedSemaphore(1))
    calls, replies = upstream
    stream = Slow()
    replies.extend([httpx.Response(200, stream=stream), httpx.Response(200, stream=Stream(b"{}"))])
    async with wire.bounded_client(base_url="https://model.invalid", seconds=.1) as client:
        task = asyncio.create_task(client.post("/model"))
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(wire.ResponseLimitError, match="capacity"):
            await client.post("/other")
        assert len(calls) == 1
        with pytest.raises(TimeoutError):
            await task
        assert stream.closed
        assert (await client.post("/model")).json() == {}


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_model_envelope_size_checked_before_parsing(upstream, provider, status):
    calls, replies = upstream
    stream = Stream(b"x" * (wire.MODEL_BYTES + 1), b"never")
    replies.append(httpx.Response(status, stream=stream))
    if provider == "openai":
        from openai import APIConnectionError
        model = OpenAIProvider("unit", "synthetic")
        async with model.client:
            with pytest.raises((APIConnectionError, wire.ResponseLimitError)):
                await model.complete("input", {})
    else:
        model = LocalProvider("https://model.invalid", "synthetic")
        async with model.client:
            with pytest.raises(wire.ResponseLimitError):
                await model.complete("input", {})
    assert stream.closed and stream.reads == 1 and len(calls) == 1


@pytest.mark.parametrize("data", [
    [], [{"embedding": [1], "index": 0}], [{"embedding": [1, 2], "index": 1}],
    [{"embedding": [1, 2], "index": 0}, {"embedding": [1, 2], "index": 1}],
    [{"embedding": [1, float("inf")], "index": 0}],
])
async def test_openai_embedding_rejects_invalid_batch(upstream, data):
    _, replies = upstream
    replies.append(httpx.Response(200, stream=Stream(json.dumps({"data": data}).encode())))
    provider = OpenAIEmbeddingProvider("unit", dimensions=2)
    async with provider._client:
        with pytest.raises(ValueError, match="Invalid embedding"):
            await provider.embed(["a"])


async def test_openai_embedding_batch_boundaries(upstream):
    calls, replies = upstream
    for count in [32, 1]:
        data = [{"index": i, "embedding": [1., 2.]} for i in range(count)]
        replies.append(httpx.Response(200, stream=Stream(json.dumps({"data": data}).encode())))
    provider = OpenAIEmbeddingProvider("unit", dimensions=2)
    async with provider._client:
        assert await provider.embed(["x"] * 33) == [[1., 2.]] * 33
    assert [len(json.loads(call[2])["input"]) for call in calls] == [32, 1]


async def test_ollama_embedding_requires_exact_dimensions(upstream):
    _, replies = upstream
    provider = OllamaEmbeddingProvider(base_url="https://model.invalid")
    async with provider._client:
        replies.append(httpx.Response(200, stream=Stream(b'{"embedding":[0.5]}')))
        with pytest.raises(ValueError, match="Invalid embedding"):
            await provider.embed(["a"])
        vector = [1.] * provider.dimensions
        replies.append(httpx.Response(200, stream=Stream(json.dumps({"embedding": vector}).encode())))
        assert await provider.embed(["b"]) == [vector]


async def test_anthropic_boundary_rejects_compression(monkeypatch):
    from anthropic import APIConnectionError, DefaultAsyncHttpxClient

    from app.services.llm_provider import ClaudeProvider

    if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
        sdk_http = httpx
    else:
        import httpx2 as sdk_http

    class NeverRead(sdk_http.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            pytest.fail("compressed bytes must not be read")
            yield b""

        async def aclose(self):
            self.closed = True

    stream = NeverRead()

    async def send(_transport, request):
        assert request.headers["Accept-Encoding"] == "identity"
        return sdk_http.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

    monkeypatch.setattr(sdk_http.AsyncHTTPTransport, "handle_async_request", send)
    model = ClaudeProvider("unit", "synthetic")
    async with model.client:
        with pytest.raises((APIConnectionError, wire.ResponseLimitError)):
            await model.complete("input", {})
    assert stream.closed


async def test_basic_auth_only_added_at_delivery_and_not_forwarded_on_redirect(monkeypatch, upstream):
    from uuid import uuid4
    from cryptography.fernet import Fernet
    monkeypatch.setenv("RISK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(notifier, "_resolve_public_ip", lambda _: "8.8.8.8")
    monkeypatch.setattr(notifier, "_alert_to_dict", lambda _: {})
    channel = SimpleNamespace(channel_id=uuid4())
    channel.config = notifier.seal_webhook({
        "url": "https://notify.invalid/private", "basic_username": "user", "basic_password": "test",
    }, channel.channel_id)
    calls, replies = upstream
    replies.extend(httpx.Response(302, headers={"Location": "https://other.invalid/"}, stream=Stream())
                   for _ in range(2))
    with pytest.raises(RuntimeError):
        await notifier._send_webhook(channel, SimpleNamespace(alert_id="a"))
    assert len(calls) == 2
    for url, headers, _ in calls:
        assert url.host == "8.8.8.8" and headers["Authorization"] == "Basic dXNlcjp0ZXN0"
    channel.channel_id = uuid4()
    with pytest.raises(RuntimeError):
        await notifier._send_webhook(channel, SimpleNamespace(alert_id="a"))
    assert len(calls) == 2


async def test_webhook_dns_retains_capacity_until_worker_finishes(upstream, webhook, monkeypatch):
    from threading import Event, current_thread

    from app.core.tenant_utils import current_tenant_schema

    calls, replies = upstream
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    unblock = Event()
    workers = []

    def slow_lookup(_):
        workers.append(current_thread().name)
        loop.call_soon_threadsafe(started.set)
        assert unblock.wait(5)
        return "8.8.8.8"

    monkeypatch.setattr(notifier, "_resolve_public_ip", slow_lookup)
    monkeypatch.setattr(notifier, "_DNS_WORKERS", 2)
    monkeypatch.setattr(notifier, "_DNS_PER_TENANT", 1)
    monkeypatch.setattr(notifier, "_DNS_SECONDS", 0.25)
    token = current_tenant_schema.set("tenant_a")
    try:
        with pytest.raises(RuntimeError, match="超时"):
            await webhook()
        assert started.is_set()
        with pytest.raises(RuntimeError, match="繁忙"):
            await webhook()

        current_tenant_schema.set("tenant_b")
        started.clear()
        pending = asyncio.create_task(webhook())
        await asyncio.wait_for(started.wait(), timeout=2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

        current_tenant_schema.set("tenant_c")
        with pytest.raises(RuntimeError, match="繁忙"):
            await webhook()
        assert len(workers) == 2 and all(name.startswith("risk-webhook") for name in workers)
        assert not calls
    finally:
        current_tenant_schema.reset(token)
        unblock.set()
        async with asyncio.timeout(2):
            while notifier._dns_inflight:
                await asyncio.sleep(0.005)

    replies.append(httpx.Response(204, stream=Stream()))
    await webhook()
    assert len(calls) == 1
