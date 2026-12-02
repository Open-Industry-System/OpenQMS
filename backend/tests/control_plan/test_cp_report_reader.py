"""CP-11. Check both readable output and failures in the standalone report reader."""

from pathlib import Path

import pytest

from tests.control_plan.cp_report_gate import check_plan

REPORT = (Path(__file__).parent / "fixtures/cp-pv42-report.md").read_text(encoding="utf-8")
CONTEXT = ("CP-PV42", "苏州工厂", "PFMEA-PV42 V1")


@pytest.mark.parametrize("status", ["草稿", "已批准"])
def test_cp11_correct_output_can_be_opened_independently(status):
    check_plan(REPORT.replace("状态　已批准", f"状态　{status}"), *CONTEXT, status)


@pytest.mark.parametrize(
    "original, replacement, error",
    [
        ("0.10 mm", "0.10 cm", "PC-20 的 规格"),
        (
            "暂停装配，通知班组长并隔离自上次合格确认以来的受影响产品",
            "停用工装，设备人员调整，质量复核合格后恢复",
            "SC-20 的 反应计划",
        ),
        ("| SC |", "| |", "SC-20 的 分类"),
        ("PFMEA-PV42 V1", "PFMEA-PV42 V2", "表头缺少"),
        ("状态　已批准", "状态　草稿", "表头缺少"),
    ],
    ids=["wrong-unit", "mixed-reaction", "missing-special-class", "wrong-source-version", "draft-label"],
)
def test_cp11_rejects_mismatched_content(original, replacement, error):
    assert original in REPORT
    with pytest.raises(AssertionError, match=error):
        check_plan(REPORT.replace(original, replacement, 1), *CONTEXT, "已批准")
