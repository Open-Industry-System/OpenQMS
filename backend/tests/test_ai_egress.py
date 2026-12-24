"""Only synthetic DNS and in-process model responses, never a provider network."""
import asyncio
import socket
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models.audit import AuditLog
from app.models.system_setting import SystemSetting
from app.services.bounded_http import bounded_client
from app.services.llm_provider import LocalProvider

pytestmark = pytest.mark.asyncio
URL = "https://models.example:8443/v1"
ADMIN = "/api/admin/ai-config"


def answer(*addresses):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 8443))
            for ip in addresses]


@pytest.fixture
def model_wire(monkeypatch):
    monkeypatch.setattr(settings, "AI_RELAY_ONLY", False)
    monkeypatch.setattr(settings, "AI_ALLOWED_ORIGINS", ["https://models.example:8443"])
    lookup = AsyncMock(return_value=answer("8.8.8.8"))
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    calls = []

    async def send(_, request):
        calls.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"response":"{}"}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return lookup, calls


@pytest.mark.parametrize("url", [
    "http://models.example:8443", "https://models.example", "https://models.example:8443.evil",
    "https://models.example.invalid:8443", "https://user@models.example:8443",
    URL + "?key=private", URL + "#fragment", URL + "/../test", URL + "/%2e%2e/x",
    "https://127.0.0.1", "http://[::1]", "https://169.254.169.254",
])
async def test_denied_before_dns_and_save(admin_client, db, model_wire, url):
    lookup, calls = model_wire
    data = dict(llm_provider="local", llm_base_url=url, llm_model="test",
                embedding_provider="ollama", embedding_base_url=url)
    probe = await admin_client.post(ADMIN + "/test", json=data)
    assert probe.status_code == 200 and not probe.json()["llm"]["ok"] and not probe.json()["embedding"]["ok"]
    assert url not in probe.text
    saved = await admin_client.put(ADMIN, json=data)
    assert saved.status_code == 400 and url not in saved.text
    assert not await db.scalar(select(SystemSetting).where(SystemSetting.key.in_(["llm_base_url", "embedding_base_url"])))
    assert not await db.scalar(select(AuditLog).where(AuditLog.table_name == "system_settings"))
    lookup.assert_not_awaited()
    assert not calls


@pytest.mark.parametrize("bad", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "fe80::1", "::ffff:192.168.1.1",
    "0.0.0.0", "224.1.1.1", "100.64.0.1", "192.0.2.3", "fc00::10", "2002:7f00:1::",
])
async def test_one_bad_dns_answer_blocks_all_transports(model_wire, bad):
    lookup, calls = model_wire
    lookup.return_value = answer("8.8.8.8", bad)
    async with bounded_client(base_url=URL) as client:
        with pytest.raises(ValueError, match="deployment policy"):
            await client.post("/model")
    assert not calls


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111"])
async def test_provider_rechecks_each_request_and_pins_host_and_tls(model_wire, address):
    lookup, calls = model_wire
    lookup.side_effect = [answer(address), answer("10.1.1.1")]
    provider = LocalProvider(URL, "test")
    async with provider.client:
        assert await provider.complete("example", {}) == {}
        with pytest.raises(ValueError, match="deployment policy"):
            await provider.complete("example", {})
    assert lookup.await_count == 2 and len(calls) == 1
    request = calls[0]
    assert request.url.host == address and request.url.port == 8443
    assert request.headers["Host"] == "models.example:8443"
    assert request.extensions["sni_hostname"] == "models.example"


async def test_stored_address_and_environment_fallback_also_checked(admin_client, db, model_wire, monkeypatch):
    lookup, calls = model_wire
    db.add(SystemSetting(key="llm_base_url", value="https://legacy.invalid"))
    await db.flush()
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "https://other.invalid")
    response = await admin_client.post(ADMIN + "/test", json={
        "llm_provider": "local", "llm_model": "synthetic", "embedding_provider": "ollama",
    })
    assert response.status_code == 200
    assert all(not response.json()[name]["ok"] for name in ("llm", "embedding"))
    assert ".invalid" not in response.text
    lookup.assert_not_awaited()
    assert not calls


async def test_probe_does_not_reflect_upstream_errors(model_wire, monkeypatch, admin_client):
    async def fail(*args):
        raise RuntimeError("sensitive connection detail")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    result = await admin_client.post(ADMIN + "/test", json={
        "llm_provider": "local", "llm_model": "synthetic", "llm_base_url": URL,
        "embedding_provider": "ollama", "embedding_base_url": URL,
    })
    assert result.status_code == 200 and model_wire[0].await_count == 2
    for name in ("llm", "embedding"):
        assert not result.json()[name]["ok"]
        assert result.json()[name]["detail"] == "模型服务不可用或响应无效"


async def test_no_redirect_or_proxy_and_fixed_private_relay(model_wire, monkeypatch):
    lookup, calls = model_wire
    relay = "http://model-relay:18564/v1"
    monkeypatch.setattr(settings, "AI_RELAY_ONLY", True)
    monkeypatch.setattr(settings, "LLM_BASE_URL", relay)
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", relay)
    lookup.return_value = answer("172.18.0.7")

    async def redirect(_, request):
        calls.append(request)
        return httpx.Response(307, headers={"Location": "https://other.invalid"}, stream=httpx.ByteStream(b""))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    async with bounded_client(base_url=relay) as client:
        response = await client.post("/embeddings")
        assert response.status_code == 307 and "location" not in response.headers
        with pytest.raises(ValueError, match="deployment policy"):
            await client.post(URL)
    assert len(calls) == 1 and calls[0].url.host == "172.18.0.7"
    assert calls[0].headers["Host"] == "model-relay:18564"
