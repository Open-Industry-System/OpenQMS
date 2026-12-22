"""Bound every HTTP request before parsing, including streamed uploads."""
import re

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utils.excel import MAX_UPLOAD_BYTES

MAX_API_BYTES = 2 * 1024 * 1024
MAX_FMEA_REQUEST_BYTES = 3 * 1024 * 1024
MAX_CONNECTOR_BYTES = 1024 * 1024
MAX_ATTACHMENT_BODY_BYTES = 20 * 1024 * 1024 + 64 * 1024
MAX_IMPORT_BODY_BYTES = MAX_UPLOAD_BYTES + 64 * 1024
_IMPORT_PATH = re.compile(
    r"(?:/api/suppliers/import|/api/iqc/materials/import|"
    r"/api/spc/inspection-characteristics/[^/]+/samples/import)/?\Z"
)


def request_limit(method: str, path: str) -> int:
    if method == "PUT" and re.fullmatch(r"/api/ppap/[^/]+/elements/[^/]+/evidence/?", path):
        return MAX_IMPORT_BODY_BYTES
    if method == "POST" and re.fullmatch(r"/api/agent/tasks/[^/]+/attachments/?", path):
        return MAX_ATTACHMENT_BODY_BYTES
    if method == "PUT" and re.fullmatch(r"/api/fmea/[^/]+/?", path):
        return MAX_FMEA_REQUEST_BYTES
    if path.startswith(("/api/erp/", "/api/mes/")):
        return MAX_CONNECTOR_BYTES
    return MAX_API_BYTES


async def bounded_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Never echo an entire rejected graph or connector payload in a validation response.
    if not request.url.path.startswith(("/api/fmea/", "/api/erp/", "/api/mes/")):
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

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method, path = scope["method"], scope["path"]
        importing = method == "POST" and _IMPORT_PATH.fullmatch(path)
        limit = self.max_body_bytes if importing else request_limit(method, path)
        code = "IMPORT_BODY_LIMIT" if importing else "REQUEST_BODY_LIMIT"
        rejection = JSONResponse({"detail": code}, status_code=413)
        lengths = [value for key, value in scope["headers"] if key.lower() == b"content-length"]
        if lengths and (len(lengths) != 1 or not lengths[0].isdigit()
                or len(lengths[0]) > 20 or int(lengths[0]) > limit):
            await rejection(scope, receive, send)
            return

        received = 0
        exceeded = False
        started = False
        rejection_sent = False

        async def bounded_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    # Starlette's multipart parser closes all partial spooled
                    # files for this exception; raising HTTPException would leak
                    # those files on the dependency-body parsing error path.
                    raise MultiPartException("request body limit exceeded")
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started, rejection_sent
            if rejection_sent:
                return
            if exceeded and not started:
                started = rejection_sent = True
                # Request.form maps MultiPartException to 400. Preserve its
                # spool cleanup while returning the correct fixed 413 response.
                await rejection(scope, receive, send)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, guarded_send)
        except Exception as exc:
            # Starlette's ServerErrorMiddleware can re-raise a stream error
            # after its response has already been replaced with our 413.
            if rejection_sent and isinstance(exc, MultiPartException):
                return
            if not exceeded or started:
                raise
            await rejection(scope, receive, send)
