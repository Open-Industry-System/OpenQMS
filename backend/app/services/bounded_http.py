"""Bound external replies before HTTPX or a provider SDK can decode them."""
import asyncio
import re
from threading import BoundedSemaphore

import httpx

from app.services.ai_egress import pin_model_request

MODEL_BYTES = 512 * 1024
EMBEDDING_BYTES = 2 * 1024 * 1024
WEBHOOK_BYTES = 64 * 1024
_MODEL_SLOTS = BoundedSemaphore(4)
_WEBHOOK_SLOTS = BoundedSemaphore(4)


class ResponseLimitError(ValueError):
    """Terminal failure. Retrying an oversized reply only increases load."""


async def _read_raw(response: httpx.Response, limit: int) -> bytes:
    headers = response.headers
    lengths = headers.get_list("content-length")
    transfer = headers.get("transfer-encoding", "").strip().lower()
    if (headers.get("content-encoding", "identity").strip().lower() != "identity"
            or transfer not in {"", "chunked"} or (lengths and transfer)):
        raise ResponseLimitError("Unsupported response encoding")
    if lengths:
        if len(lengths) != 1 or not re.fullmatch("[0-9]{1,20}", lengths[0]):
            raise ResponseLimitError("Invalid response length")
        declared = int(lengths[0])
        if declared > limit:
            raise ResponseLimitError("Response too large")
        limit = declared

    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(chunk) > limit - len(body):
            raise ResponseLimitError("Response too large")
        body.extend(chunk)
    if lengths and len(body) != limit:
        raise ResponseLimitError("Invalid response length")
    return bytes(body)


class _BoundedReply:
    response_type = httpx.Response
    limits_type = httpx.Limits

    def __init__(self, limit: int, seconds: float, *, webhook: bool):
        # A pinned IP may serve several hostnames. Never reuse a TLS
        # connection with a different logical origin on the same IP.
        super().__init__(trust_env=False, retries=0, limits=self.limits_type(max_keepalive_connections=0))
        self.limit = limit
        self.seconds = seconds
        self.webhook = webhook

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        slots = _WEBHOOK_SLOTS if self.webhook else _MODEL_SLOTS
        if not slots.acquire(blocking=False):
            raise ResponseLimitError("Outbound request capacity reached")
        try:
            request.headers["Accept-Encoding"] = "identity"
            async with asyncio.timeout(self.seconds):
                outbound = request if self.webhook else await pin_model_request(request)
                response = await super().handle_async_request(outbound)
                try:
                    body = await _read_raw(response, self.limit)
                finally:
                    await response.aclose()
            # Do not forward peer-supplied cookies, redirects, retry hints,
            # content encodings or framing to the client and SDK.
            if self.webhook:
                # HTTPX logs request.url after the transport returns. Webhook
                # paths and query strings can contain channel credentials.
                request.url = httpx.URL("https://webhook.invalid/")
                return httpx.Response(response.status_code)
            return self.response_type(response.status_code, content=body,
                                      headers={"Content-Type": "application/json"})
        finally:
            slots.release()


class _BoundedTransport(_BoundedReply, httpx.AsyncHTTPTransport):
    pass


def anthropic_client():
    # Anthropic SDKs may require their own HTTPX2 client type. Do not fall
    # back to the SDK's default network transport on either SDK generation.
    from anthropic import DefaultAsyncHttpxClient

    if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
        return bounded_client()

    import httpx2

    class _AnthropicTransport(_BoundedReply, httpx2.AsyncHTTPTransport):
        response_type = httpx2.Response
        limits_type = httpx2.Limits

    return httpx2.AsyncClient(timeout=30, follow_redirects=False, trust_env=False,
                              transport=_AnthropicTransport(MODEL_BYTES, 30, webhook=False))


def bounded_client(*, base_url: str = "", limit: int = MODEL_BYTES,
                   seconds: float = 30, webhook: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, timeout=seconds, follow_redirects=False,
                             trust_env=False, transport=_BoundedTransport(limit, seconds, webhook=webhook))
