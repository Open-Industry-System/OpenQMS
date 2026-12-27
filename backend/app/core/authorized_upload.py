"""Single-file Excel and PPAP requests. No framework form parsing before authorization."""
import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from starlette.requests import ClientDisconnect

from app.core.deps import RequestScope, get_request_scope
from app.core.import_body_limit import MAX_IMPORT_BODY_BYTES
from app.utils.excel import MAX_UPLOAD_BYTES

UPLOAD_SCHEMA = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
}}}}}
_MAX_UPLOADS = 4
_GRACE_SECONDS = 10
_MAX_SECONDS = 120
_MIN_BYTES_PER_SECOND = 96 * 1024
_MAX_HEADERS = 8192
_active: set[UUID] = set()
_BOUNDARY = re.compile(
    r'multipart/form-data\s*;\s*boundary=("?)([0-9A-Za-z\'()+_,./:=?-]{1,70})\1', re.I | re.ASCII,
)
_DISPOSITION = re.compile(br'form-data;\s*name="file";\s*filename="([^"\x00-\x1f\x7f]{1,1024})"', re.I)


@dataclass(frozen=True)
class AuthorizedUpload:
    filename: str
    content_type: str | None
    data: bytes


async def reserve_upload(scope: RequestScope = Depends(get_request_scope)) -> AsyncIterator[RequestScope]:
    # One event loop per deployed worker. No await between check and admission.
    # Hold capacity through parsing and persistence, including exceptions/cancellation.
    principal = scope.user.user_id
    if principal in _active or len(_active) >= _MAX_UPLOADS:
        raise HTTPException(429, "UPLOAD_BUSY", headers={"Retry-After": "5"})
    _active.add(principal)
    try:
        yield scope
    finally:
        _active.discard(principal)


def _single_file(body: bytearray, boundary: bytes) -> AuthorizedUpload:
    # These endpoints accept exactly one named file, without preamble or epilogue.
    marker = b"--" + boundary
    header_end = body.find(b"\r\n\r\n", 0, _MAX_HEADERS)
    if not body.startswith(marker + b"\r\n") or header_end < 0:
        raise HTTPException(422, "UPLOAD_INVALID")
    fields = {}
    for line in bytes(body[len(marker) + 2:header_end]).split(b"\r\n"):
        key, sep, value = line.partition(b":")
        key = key.lower()
        if not sep or key in fields or key not in (b"content-disposition", b"content-type"):
            raise HTTPException(422, "UPLOAD_INVALID")
        fields[key] = value.strip()
    disposition = _DISPOSITION.fullmatch(fields.get(b"content-disposition", b""))
    if not disposition:
        raise HTTPException(422, "UPLOAD_INVALID")
    try:
        filename = disposition[1].decode("utf-8")
        mime = fields.get(b"content-type", b"").decode("ascii")
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "UPLOAD_INVALID") from exc
    start = header_end + 4
    end = body.find(b"\r\n" + marker, start)
    trailer = b"\r\n" + marker + b"--"
    if end < 0 or len(body) - end > len(trailer) + 2 or body[end:] not in (trailer, trailer + b"\r\n"):
        raise HTTPException(422, "UPLOAD_INVALID")
    if end - start > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "UPLOAD_LIMIT")
    return AuthorizedUpload(filename, mime or None, bytes(memoryview(body)[start:end]))


async def read_authorized_upload(request: Request) -> AuthorizedUpload:
    types = request.headers.getlist("content-type")
    match = _BOUNDARY.fullmatch(types[0].strip()) if len(types) == 1 else None
    if not match:
        raise HTTPException(422, "UPLOAD_INVALID")
    body = bytearray()
    stream = request.stream()
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with asyncio.timeout_at(started + _GRACE_SECONDS) as timer:
            async for chunk in stream:
                if len(body) + len(chunk) > MAX_IMPORT_BODY_BYTES:
                    raise HTTPException(413, "UPLOAD_LIMIT")
                body.extend(chunk)
                # Recalculate from the original start. Trickle reads cannot reset the clock.
                budget = _GRACE_SECONDS + len(body) / _MIN_BYTES_PER_SECOND
                timer.reschedule(started + min(_MAX_SECONDS, budget))
    except TimeoutError as exc:
        raise HTTPException(408, "UPLOAD_TIMEOUT") from exc
    except ClientDisconnect as exc:
        raise HTTPException(400, "UPLOAD_DISCONNECTED") from exc
    return _single_file(body, match[2].encode("ascii"))
