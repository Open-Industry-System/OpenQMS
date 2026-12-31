"""Exercise the real workbook child and the shared per-request admission limits."""
import asyncio
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from openpyxl import Workbook, load_workbook

from app.core.tenant_utils import current_tenant_binding
from app.services import excel_jobs as jobs
from app.utils.excel import ExcelParseError, coerce_datetime


def test_quota_is_per_tenant_user_and_api_process():
    def rejected():
        with pytest.raises(HTTPException) as exc, jobs.excel_slot(uuid4()):
            pytest.fail("Over capacity")
        assert exc.value.status_code == 429

    user = uuid4()
    token = current_tenant_binding.set(SimpleNamespace(tenant_id=uuid4()))
    try:
        with jobs.excel_slot(user):
            with pytest.raises(HTTPException) as exc, jobs.excel_slot(user):
                pytest.fail("Concurrent access by same employee")
            assert exc.value.status_code == 429 and exc.value.detail == "EXCEL_BUSY"
            with jobs.excel_slot(uuid4()):
                rejected()
                current_tenant_binding.set(SimpleNamespace(tenant_id=uuid4()))
                with jobs.excel_slot(user):
                    current_tenant_binding.set(SimpleNamespace(tenant_id=uuid4()))
                    rejected()
    finally:
        current_tenant_binding.reset(token)
    assert not jobs._active


@pytest.mark.asyncio
async def test_real_worker_keeps_dates_numeric_and_literal_cells():
    user = uuid4()
    with jobs.excel_slot(user):
        out = await jobs.write_workbook({
            "供应商": [["名称", "件数"], ["=1\x00+1", 3]],
            "明细": [["编号"], ["001"]],
        })
    book = load_workbook(BytesIO(out))
    assert book.sheetnames == ["供应商", "明细"]
    assert book.active["A2"].value == "=1+1" and book.active["A2"].data_type == "s"
    assert book.active["B2"].value == 3
    assert book["明细"]["A2"].value == "001"
    book.close()

    source = Workbook()
    source.active.append(["采样时间*", "样本值1"])
    instant = datetime(2026, 12, 28, 10, 0)
    source.active.append([instant, 1.25])
    raw = BytesIO()
    source.save(raw)
    rows = await jobs.parse_upload(user, raw.getvalue(), {"采样时间*": "time", "样本值1": "v"}, ["采样时间*"])
    assert coerce_datetime(rows[0]["time"]) == instant
    assert rows[0]["v"] == 1.25 and rows[0]["_row"] == 2


@pytest.mark.asyncio
async def test_invalid_archive_returns_parse_error_and_releases_capacity():
    with pytest.raises(ExcelParseError, match="格式无效"):
        await jobs.parse_upload(uuid4(), b"not an xlsx", {}, [])
    assert not jobs._active


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_child_never_holds_event_loop_or_slot(tmp_path, monkeypatch, cancel):
    child = tmp_path / "slow.py"
    child.write_text("import time; time.sleep(60)")
    monkeypatch.setattr(jobs, "_WORKER", child)
    monkeypatch.setattr(jobs, "_TIMEOUT", 5 if cancel else 0.2)
    spawned = asyncio.Event()
    start = asyncio.create_subprocess_exec
    processes = []

    async def record(*args, **kwargs):
        proc = await start(*args, **kwargs)
        processes.append(proc)
        spawned.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    user = uuid4()
    task = asyncio.create_task(jobs.parse_upload(user, b"test", {}, []))
    await asyncio.wait_for(spawned.wait(), 5)
    assert not task.done()
    with pytest.raises(HTTPException) as busy:
        await jobs.parse_upload(user, b"test", {}, [])
    assert busy.value.status_code == 429 and len(processes) == 1
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(HTTPException) as unavailable:
            await task
        assert unavailable.value.status_code == 503 and unavailable.value.detail == "EXCEL_UNAVAILABLE"
    assert processes[0].returncode is not None and not jobs._active


@pytest.mark.asyncio
async def test_excessive_exports_do_not_start_a_process(monkeypatch):
    monkeypatch.setattr(jobs, "MAX_EXPORT_ROWS", 1)
    with pytest.raises(HTTPException) as exc:
        await jobs.write_workbook({"data": [["col"], [1], [2]]})
    assert exc.value.status_code == 422
    monkeypatch.setattr(jobs, "_MAX_TRANSFER", 20)
    with pytest.raises(HTTPException) as exc:
        await jobs.write_workbook({"data": [["col"], ["x" * 30]]})
    assert exc.value.status_code == 422


@pytest.mark.requires_db
@pytest.mark.asyncio
async def test_supplier_exports_and_import_share_admission(admin_client, admin_user):
    with jobs.excel_slot(admin_user.user_id):
        for path in ("/api/suppliers/export", "/api/suppliers/quality/export"):
            busy = await admin_client.get(path)
            assert busy.status_code == 429 and busy.json()["detail"] == "EXCEL_BUSY"
        blocked = await admin_client.post("/api/suppliers/import", files={"file": ("sheet.xlsx", b"invalid")})
        assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "5"
    invalid = await admin_client.post("/api/suppliers/import", files={"file": ("sheet.xlsx", b"invalid")})
    assert invalid.status_code == 422 and invalid.json()["imported_count"] == 0
    assert not jobs._active


@pytest.mark.asyncio
async def test_streaming_reader_preserves_empty_trailing_columns():
    # SUP-15 pairs every cell with a header, including unevaluated suppliers.
    data = await jobs.write_workbook({
        "供应商质量排名": [["编号", "总分", "评级", "评价记录"], ["S1", None, None, None], ["S2", 80, "A", "R2"]],
        "扣分明细": [["编号", "来源标识"], ["S1", None]],
    })
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        header, first, second = book.active.values
        assert first == ("S1", None, None, None)
        assert len(first) == len(second) == len(header)
        assert list(book["扣分明细"].values)[1] == ("S1", None)
    finally:
        book.close()


@pytest.mark.asyncio
async def test_report_deadline_includes_database_wait_and_releases_slot(monkeypatch):
    from app.services import report_budget

    employee = uuid4()
    with jobs.excel_slot(employee):
        with pytest.raises(HTTPException) as busy:
            async with report_budget.report_slot(employee):
                pytest.fail("must not queue a second report")
        assert busy.value.status_code == 429

    monkeypatch.setattr(report_budget, "REPORT_TIMEOUT", 0.01)
    with pytest.raises(HTTPException) as timeout:
        async with report_budget.report_slot(employee):
            await asyncio.sleep(10)
    assert timeout.value.status_code == 503
    with jobs.excel_slot(employee):
        pass


def test_workbook_limit_is_shared_across_sheets(monkeypatch):
    monkeypatch.setattr(jobs, "MAX_EXPORT_ROWS", 2)
    sheets = {"a": [["id"], [1]], "b": [["id"], [2]]}
    assert jobs._encode_sheets(sheets)
    sheets["b"].append([3])
    with pytest.raises(HTTPException) as exc:
        jobs._encode_sheets(sheets)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["fetch", "reserve"])
async def test_nested_report_units_are_charged_before_transfer(db, admin_user, method):
    from sqlalchemy import literal, select
    from sqlalchemy.dialects.postgresql import JSONB

    from app.services.report_budget import ReportBudget

    user = type(admin_user)
    query = select(user.user_id, literal([{"lots": [1, 2]}, {"lots": []}], type_=JSONB).label("evidence")).where(
        user.user_id == admin_user.user_id
    )
    paths = {"evidence": ["$[*]", "$[*].lots[*]"]}
    with pytest.raises(HTTPException) as exc:
        await getattr(ReportBudget(rows=4), method)(db, query, json_paths=paths)
    assert exc.value.status_code == 422
    budget = ReportBudget(rows=5)
    await getattr(budget, method)(db, query, json_paths=paths)
    assert budget.rows == 0
