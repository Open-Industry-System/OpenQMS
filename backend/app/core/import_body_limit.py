"""Bound every HTTP request before parsing, including streamed uploads."""
import asyncio
import re

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utils.excel import MAX_UPLOAD_BYTES

# Per worker. Keep most of Uvicorn's 128 slots available for completed
# requests, health checks and handlers that don't read a body.
MAX_BODY_READERS = 32
MAX_PEER_READERS = 6
BODY_SECONDS = 5
UPLOAD_SECONDS = 120
MAX_API_BYTES = 2 * 1024 * 1024
MAX_FMEA_REQUEST_BYTES = 3 * 1024 * 1024
MAX_CONNECTOR_BYTES = 1024 * 1024
MAX_ATTACHMENT_BODY_BYTES = 20 * 1024 * 1024 + 64 * 1024
MAX_IMPORT_BODY_BYTES = MAX_UPLOAD_BYTES + 64 * 1024
_IMPORT_PATH = re.compile(
    r"(?:/api/suppliers/import|/api/iqc/materials/import|"
    r"/api/spc/inspection-characteristics/[^/]+/samples/import)/?\Z"
)


def _upload_limit(method: str, path: str) -> int | None:
    if method == "PUT" and re.fullmatch(r"/api/ppap/[^/]+/elements/[^/]+/evidence/?", path):
        return MAX_IMPORT_BODY_BYTES
    if method == "POST" and re.fullmatch(r"/api/agent/tasks/[^/]+/attachments/?", path):
        return MAX_ATTACHMENT_BODY_BYTES
    return None


def request_limit(method: str, path: str) -> int:
    upload_limit = _upload_limit(method, path)
    if upload_limit is not None:
        return upload_limit
    if method == "PUT" and re.fullmatch(r"/api/fmea/[^/]+/?", path):
        return MAX_FMEA_REQUEST_BYTES
    if method == "POST" and path.rstrip("/") == "/api/platform/auth/login":
        return 4096
    if path.startswith(("/api/erp/", "/api/mes/")):
        return MAX_CONNECTOR_BYTES
    return MAX_API_BYTES


async def bounded_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    path = get_route_path(request.scope)
    if path.rstrip("/") == "/api/platform/auth/login":
        # FastAPI's default validation response includes rejected credentials.
        return JSONResponse({"detail": "Invalid login request"}, status_code=422)
    # Never echo an entire rejected graph or connector payload in a validation response.
    if not path.startswith(("/api/fmea/", "/api/erp/", "/api/mes/")):
        return await request_validation_exception_handler(request, exc)
    detail = [
        {"type": error["type"], "loc": error["loc"], "msg": error["msg"][:512]}
        for error in exc.errors()[:16]
    ]
    return JSONResponse({"detail": detail}, status_code=422)


class ImportBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_IMPORT_BODY_BYTES):
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.readers = 0
        self.by_peer: dict[str, int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method, path = scope["method"], get_route_path(scope)
        importing = method == "POST" and _IMPORT_PATH.fullmatch(path)
        limit = self.max_body_bytes if importing else request_limit(method, path)
        code = "IMPORT_BODY_LIMIT" if importing else "REQUEST_BODY_LIMIT"
        rejection = JSONResponse({"detail": code}, status_code=413)
        lengths = [value for key, value in scope["headers"] if key.lower() == b"content-length"]
        if lengths and (len(lengths) != 1 or not lengths[0].isdigit()
                or len(lengths[0]) > 20 or int(lengths[0]) > limit):
            await rejection(scope, receive, send)
            return

        # Only the already permission-gated streaming endpoints get upload time.
        upload = importing or _upload_limit(method, path) is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (UPLOAD_SECONDS if upload else BODY_SECONDS)
        # Uvicorn resolves forwarded addresses only from the trusted ingress.
        peer = (scope.get("client") or ("unknown",))[0]
        reading = complete = started = rejection_sent = False
        received = 0
        failure = None

        def release() -> None:
            nonlocal reading
            if reading:
                reading = False
                self.readers -= 1
                self.by_peer[peer] -= 1
                if not self.by_peer[peer]:
                    del self.by_peer[peer]

        async def bounded_receive() -> Message:
            nonlocal received, reading, complete, failure
            # Streaming responses may listen for disconnects long after parsing.
            if complete or started:
                return await receive()
            if failure is not None:
                raise MultiPartException("request body rejected")
            if not reading:
                # No await between check and reservation on this worker's loop.
                count = self.by_peer.get(peer, 0)
                if self.readers >= MAX_BODY_READERS or count >= MAX_PEER_READERS:
                    failure = JSONResponse({"detail": "REQUEST_BODY_BUSY"}, 429,
                                           headers={"Retry-After": "5", "Connection": "close"})
                    raise MultiPartException("request body busy")
                self.readers += 1
                self.by_peer[peer] = count + 1
                reading = True
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
                # Immediately available chunks need not yield to the timer.
                if loop.time() >= deadline:
                    raise TimeoutError
            except TimeoutError:
                failure = JSONResponse({"detail": "REQUEST_BODY_TIMEOUT"}, 408,
                                       headers={"Connection": "close"})
                raise MultiPartException("request body timeout") from None
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    failure = rejection
                    # This exception also closes partial multipart spool files.
                    raise MultiPartException("request body limit exceeded")
            if not message.get("more_body", False):
                complete = True
                release()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started, rejection_sent
            if rejection_sent:
                return
            if failure is not None and not started:
                started = rejection_sent = True
                # Override parser-specific errors only before response headers.
                await failure(scope, receive, send)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, guarded_send)
        except Exception as exc:
            # Starlette's ServerErrorMiddleware can re-raise a stream error
            # after its response has already been replaced.
            if rejection_sent and isinstance(exc, MultiPartException):
                return
            if failure is None or started:
                raise
            await failure(scope, receive, send)
        finally:
            release()
