"""Check SR-15 evidence without importing the production Excel exporter."""

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from tests.supplier_risk.risk_workbook_gate import check_workbook


@pytest.fixture
def sample():
    path = Path(__file__).parent / "fixtures/pv42-risk-records.json"
    return json.loads(path.read_text(encoding="utf-8"))


def read_sample(tmp_path, sample):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, records in sample.items():
        sheet = workbook.create_sheet(name)
        headings = list(records[0])
        sheet.append(headings)
        for record in records:
            sheet.append([record.get(field) for field in headings])
    path = tmp_path / "pv42-risk-records.xlsx"
    workbook.save(path)
    check_workbook(path, supplier="SUP-RISK-PV42", pv42=True)


def test_sr15_reference_workbook_preserves_evidence_and_history(tmp_path, sample):
    read_sample(tmp_path, sample)


@pytest.mark.parametrize(
    ("sheet", "index", "field", "value", "error"),
    [
        ("风险记录", 0, "制造地点", "无锡制造点", "制造地点"),
        ("风险记录", 0, "规则版本", "SR-PV42-V2", "规则版本"),
        ("风险记录", 0, "统计结束", "2026-11-30", "统计结束"),
        ("风险记录", 0, "处置状态", "已关闭", "关闭依据"),
        ("风险记录", 1, "综合评分", 0, "空综合评分"),
        ("指标证据", 0, "来源单据", None, "来源单据"),
        ("指标证据", 1, "分母", 3, "交付准时率"),
        ("指标证据", 3, "数值", 0, "缺数时须留空"),
        ("指标证据", 3, "缺项原因", None, "缺少原因"),
        ("规则明细", 0, "阈值", 4000, "R01"),
        ("规则明细", 3, "结果", "未命中", "缺失指标"),
        ("处置记录", 0, "SCAR 编号", None, "SCAR 编号"),
        ("处置记录", 1, "8D 编号", None, "8D 编号"),
        ("处置记录", 1, "关闭依据", None, "关闭依据"),
    ],
    ids=["site", "rule-version", "window", "premature-closure", "unknown-score-as-zero", "source-reference",
         "delivery-denominator", "unknown-delivery-as-zero", "missing-reason", "wrong-threshold", "unknown-rule-result",
         "scar-number", "8d-number", "closure-evidence"],
)
def test_sr15_reference_reader_rejects_corrupted_evidence(tmp_path, sample, sheet, index, field, value, error):
    sample[sheet][index][field] = value
    with pytest.raises(AssertionError, match=error):
        read_sample(tmp_path, sample)


def test_sr15_reader_rejects_missing_delivery_line(tmp_path, sample):
    del sample["指标证据"][1]
    with pytest.raises(AssertionError, match="交付准时率"):
        read_sample(tmp_path, sample)


def test_sr15_reader_rejects_unlinked_action(tmp_path, sample):
    sample["处置记录"][0]["风险记录编号"] = "RISK-OTHER"
    with pytest.raises(AssertionError, match="未关联"):
        read_sample(tmp_path, sample)
