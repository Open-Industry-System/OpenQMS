"""Regression coverage for date validation before SPC workbook writes."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import spc_service
from app.utils.excel import coerce_datetime, create_workbook, parse_upload, workbook_to_bytes


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0.5, None),
        (0.0, None),
        (46018.5, datetime(2025, 12, 27, 12)),
        ("2026/12/27", datetime(2026, 12, 27)),
        (datetime(2026, 12, 27, 12), datetime(2026, 12, 27, 12)),
    ],
)
def test_excel_sampling_date_requires_a_calendar_date(raw, expected):
    assert coerce_datetime(raw) == expected


@pytest.mark.asyncio
async def test_workbook_with_time_only_serial_reports_row_and_writes_nothing(monkeypatch):
    workbook, sheet = create_workbook("SPC", ["批次号*", "采样时间*", "样本值1"])
    sheet.append(["VALID", "2026-12-27 10:30", 1.25])
    sheet.append(["MISSING-DATE", 0.5, 1.5])
    rows = parse_upload(
        workbook_to_bytes(workbook),
        {"批次号*": "batch_no", "采样时间*": "sampled_at", "样本值1": "value_1"},
        required_headers=["批次号*", "采样时间*"],
    )
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(all=lambda: [])
    chart = SimpleNamespace(ic_id=uuid4(), chart_type="imr", subgroup_size=1, unit=None)
    create_batch = AsyncMock(side_effect=AssertionError("Invalid workbook reached the write path"))
    monkeypatch.setattr(spc_service, "_create_sample_batch_inner", create_batch)

    result = await spc_service.bulk_import_samples(db, chart, rows, uuid4())

    assert result.imported_count == 0
    assert [(err.row, err.field, err.message) for err in result.errors] == [
        (3, "sampled_at", "日期格式无效"),
    ]
    create_batch.assert_not_awaited()
    db.commit.assert_not_awaited()
