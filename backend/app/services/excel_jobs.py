"""Bounded XLSX jobs for the single API event loop. No waiting queue."""
import asyncio
import json
import sys
from contextlib import contextmanager
from decimal import Decimal
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from fastapi import HTTPException

from app.core.tenant_utils import current_tenant_binding, current_tenant_schema
from app.utils.excel import ExcelParseError, MAX_EXPORT_ROWS

_WORKER = Path(__file__).with_name("excel_worker.py")
_MAX_JOBS = 3
_PER_TENANT = 2
_TIMEOUT = 30
_MAX_TRANSFER = 32 * 1024 * 1024
_active: set[tuple[str, UUID]] = set()


@contextmanager
def excel_slot(user_id: UUID):
    """Admission after authorization, before fetching export records or parsing a file."""
    binding = current_tenant_binding.get()
    tenant = str(binding.tenant_id) if binding else current_tenant_schema.get() or "single"
    key = tenant, user_id
    if key in _active or sum(t == tenant for t, _ in _active) >= _PER_TENANT or len(_active) >= _MAX_JOBS:
        raise HTTPException(429, "EXCEL_BUSY", headers={"Retry-After": "5"})
    _active.add(key)
    try:
        yield
    finally:
        _active.remove(key)


def _unavailable():
    return HTTPException(503, "EXCEL_UNAVAILABLE", headers={"Retry-After": "5"})


async def _run(operation: str, data: bytes) -> bytes:
    # Discard even openpyxl temporary XML files if a worker times out or is cancelled.
    try:
        with TemporaryDirectory(prefix="qms-xlsx-") as tmp:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(_WORKER), operation,
                cwd=tmp, env={"TMPDIR": tmp, "OPENBLAS_NUM_THREADS": "1"},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            transfer = asyncio.create_task(proc.communicate(data))
            try:
                output, _ = await asyncio.wait_for(asyncio.shield(transfer), _TIMEOUT)
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                # Drain both pipes and reap before returning the slot, even on disconnect.
                await asyncio.gather(transfer, return_exceptions=True)
                await proc.wait()
    except (TimeoutError, OSError):
        raise _unavailable() from None
    if proc.returncode == 2 and operation == "parse":
        raise ExcelParseError(output[:1024].decode("utf-8", errors="replace"))
    if proc.returncode != 0 or not output or len(output) > _MAX_TRANSFER:
        raise _unavailable()
    return output


async def parse_upload(user_id: UUID, raw: bytes, mapping: dict, required_headers: list[str]):
    with excel_slot(user_id):
        header = json.dumps([mapping, required_headers]).encode()
        result = await _run("parse", header + b"\n" + raw)
        return await asyncio.to_thread(json.loads, result)


def _json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def _encode_sheets(sheets, date_columns=None):
    # Count bytes incrementally so repeated user-controlled fields cannot amplify indefinitely.
    payload = bytearray()
    remaining = MAX_EXPORT_ROWS
    for title, rows in sheets.items():
        remaining -= max(0, len(rows) - 1)  # one header per sheet
        if remaining < 0:
            raise HTTPException(422, "EXCEL_EXPORT_LIMIT")
        metadata = [title, (date_columns or {}).get(title, [])]
        for record in chain([metadata], rows):
            # OpenPyXL would silently discard evidence beyond Excel's cell limit.
            if any(isinstance(cell, str) and len(cell) > 32767 for cell in record):
                raise HTTPException(422, "EXCEL_EXPORT_LIMIT")
            payload.extend(json.dumps(record, ensure_ascii=False, default=_json_value).encode())
            payload.append(10)
            if len(payload) > _MAX_TRANSFER:
                raise HTTPException(422, "EXCEL_EXPORT_LIMIT")
        payload.append(10)
    return bytes(payload)


async def write_workbook(sheets: dict[str, list[list]], *, date_columns: dict[str, list[int]] | None = None) -> bytes:
    """Optional zero-based date columns are declared by the report, never inferred from text."""
    return await _run("write", await asyncio.to_thread(_encode_sheets, sheets, date_columns))
