"""Worker-local PPAP admission, before accepting an upload or fetching a BLOB."""
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.agent_runtime import clamav_scan

# One event loop in each deployed backend. Keep at most one minute of accepted
# requests, including failures. Denials never allocate additional client state.
_WINDOW = 60
_PER_OPERATION = {"download": 10, "package": 4, "upload": 30, "review": 60, "transition": 12}
_GLOBAL = 480
_PER_TENANT = 240
_PER_USER = 100
_recent: deque[tuple[float, UUID | None, UUID, str]] = deque()
_active: set[tuple[UUID | None, UUID]] = set()


def _busy() -> HTTPException:
    return HTTPException(503, "PPAP_SCAN_BUSY", headers={"Retry-After": "2"})


@contextmanager
def scan_request(db: AsyncSession, user_id: UUID, operation: str | None) -> Iterator[None]:
    """Reserve request memory separately from the shared per-file scanner turn."""
    if operation is None:
        yield
        return
    binding = db.info.get("tenant_binding")
    tenant = binding.tenant_id if binding is not None else None
    principal = tenant, user_id
    # No suspension between check and reservation. An uploader never occupies
    # the scanner itself while a slow request body is still arriving.
    if principal in _active:
        raise HTTPException(429, "PPAP_SCAN_BUSY", headers={"Retry-After": "2"})
    if len(_active) >= 3 or sum(t == tenant for t, _ in _active) >= 2:
        raise _busy()

    if not clamav_scan.has_capacity("ppap"):
        raise _busy()

    now = monotonic()
    while _recent and _recent[0][0] <= now - _WINDOW:
        _recent.popleft()
    tenant_count = user_count = operation_count = 0
    for _, tenant_key, user, action in _recent:
        if tenant_key == tenant:
            tenant_count += 1
            if user == user_id:
                user_count += 1
                operation_count += action == operation
    if (len(_recent) >= _GLOBAL or tenant_count >= _PER_TENANT
            or user_count >= _PER_USER or operation_count >= _PER_OPERATION[operation]):
        raise HTTPException(429, "PPAP_SCAN_RATE_LIMIT", headers={"Retry-After": str(_WINDOW)})
    _recent.append((now, tenant, user_id, operation))
    _active.add(principal)
    try:
        yield
    except clamav_scan.ScannerBusy as exc:
        raise _busy() from exc
    finally:
        _active.remove(principal)
