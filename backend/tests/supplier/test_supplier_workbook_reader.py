"""Run SUP-15's independent reader on complete and deliberately altered Excel files."""

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from tests.supplier.supplier_workbook_gate import check_workbook

FIXTURE = Path(__file__).parent / "fixtures/supplier-pv42-workbooks.json"


@pytest.fixture
def sample():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def read_sample(tmp_path, kind, sheets):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, records in sheets.items():
        sheet = workbook.create_sheet(name)
        headers = list(records[0])
        sheet.append(headers)
        for record in records:
            sheet.append([record.get(header) for header in headers])
    file = tmp_path / f"{kind}.xlsx"
    workbook.save(file)
    check_workbook(file, kind=kind, supplier="SUP-PV42")


@pytest.mark.parametrize("kind", ["approved", "performance"])
def test_sup15_workbook_can_be_read_and_recalculated(tmp_path, sample, kind):
    read_sample(tmp_path, kind, sample[kind])


@pytest.mark.parametrize(
    ("kind", "sheet", "field", "changed", "message"),
    [
        ("approved", "供应商", "制造地点", "无锡制造点", "制造地点"),
        ("approved", "供应商", "有效期至", "2026-10-30", "失效"),
        ("performance", "供应商质量排名", "评价周期", "2026-11", "评价周期"),
        ("performance", "供应商质量排名", "确认不合格件数", 50, "确认不合格件数"),
        ("performance", "供应商质量排名", "PPM", 2500, "PPM"),
        ("performance", "供应商质量排名", "交付准时率", "80.00%", "交付准时率"),
        ("performance", "供应商质量排名", "规则版本", "SUP-PV42-R2", "规则版本"),
        ("performance", "供应商质量排名", "总分", 61.5, "总分"),
    ],
    ids=["site", "expiry", "wrong-period", "defect-count", "ppm", "delivery", "rules", "score"],
)
def test_sup15_rejects_changed_scope_or_indicators(tmp_path, sample, kind, sheet, field, changed, message):
    sample[kind][sheet][0][field] = changed
    with pytest.raises(AssertionError, match=message):
        read_sample(tmp_path, kind, sample[kind])


def test_sup15_rejects_a_missing_overdue_delivery_line(tmp_path, sample):
    sheets = sample["performance"]
    sheets["交付明细"].pop(2)
    with pytest.raises(AssertionError, match="计划行不完整"):
        read_sample(tmp_path, "performance", sheets)


def test_sup15_rejects_duplicate_penalty_for_a_single_event(tmp_path, sample):
    sheets = sample["performance"]
    sheets["扣分明细"].append(sheets["扣分明细"][0])
    with pytest.raises(AssertionError, match="重复扣分"):
        read_sample(tmp_path, "performance", sheets)


@pytest.mark.parametrize("grade_and_score", [(None, None), ("D", 0)], ids=["pending", "misleading-zero"])
def test_sup15_pending_evaluation_has_no_formal_score(tmp_path, sample, grade_and_score):
    report = sample["performance"]["供应商质量排名"][0]
    report["数据状态"] = "待评价"
    report["评级"], report["总分"] = grade_and_score
    if report["评级"] is None:
        read_sample(tmp_path, "performance", sample["performance"])
    else:
        with pytest.raises(AssertionError, match="待评价"):
            read_sample(tmp_path, "performance", sample["performance"])
