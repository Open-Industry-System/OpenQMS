"""MSA-13. Check the report reader with positive and damaged reference files."""

from pathlib import Path

import pytest

from tests.msa.msa_report_gate import check_report

REPORT = (Path(__file__).parent / "fixtures/msa-pv42-bias-report.md").read_text(encoding="utf-8")
SCOPE = ("MSA-PV42", "苏州工厂", "G-PV42-017")


def test_msa13_recovers_readings_and_context_from_the_file():
    check_report(REPORT, *SCOPE)


def test_msa13_draft_shows_pending_review_and_calibration_evidence():
    draft = REPORT.replace("状态　已确认", "状态　待复核").replace("CAL-PV42-017", "未关联")
    draft = draft[: draft.index("判定依据 BIAS-R1")] + "待复核。"
    check_report(draft, *SCOPE, draft=True)


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        ("单位　mm", "单位　cm", "单位"),
        ("CAL-PV42-017", "CAL-PV42-099", "校准依据"),
        ("| 4 | 0.054 |", "| 4 | 0.074 |", "原始读数"),
        ("仅限工装验证", "直接采用", "适用限制"),
        ("BIAS-R1", "BIAS-R2", "判定规则版本"),
        ("0.0032, 0.0068", "0.0035, 0.0068", "置信区间下限"),
        ("周敏", "林艳", "确认人"),
    ],
    ids=["unit", "certificate", "raw-value", "restriction", "rule-version", "interval", "approver"],
)
def test_msa13_rejects_wrong_report_context(before, after, error):
    assert before in REPORT
    with pytest.raises(AssertionError, match=error):
        check_report(REPORT.replace(before, after, 1), *SCOPE)
