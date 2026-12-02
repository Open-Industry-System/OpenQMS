"""Verify the APQP-18 report reader with intact and damaged sample files."""

from pathlib import Path

import pytest

from tests.apqp.apqp_report_gate import check_report

REPORT = (Path(__file__).parent / "fixtures/apqp-pv42-phase-report.md").read_text(encoding="utf-8")
SCOPE = ("APQP-PV42", "苏州工厂", "泵阀线")


def test_apqp18_reads_the_five_phases_and_frozen_decisions():
    check_report(REPORT, *SCOPE)


def test_apqp18_reads_the_scope_of_an_initial_project_export():
    initial = REPORT.split("\n## 阶段交付物")[0].replace("当前阶段　5", "当前阶段　1")
    check_report(initial, *SCOPE, initial=True)


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        ("工厂　苏州工厂", "工厂　无锡工厂", "工厂"),
        ("客户要求版本　CSR-A-V1", "客户要求版本　CSR-B-V1", "客户要求版本"),
        ("| 5 | 待复核 | Safe Launch 批次记录、量产移交清单 |\n", "", "五个阶段"),
        ("FLOW-PV42 V1、PFMEA-PV42 V1、CP-PV42 V1", "FLOW-PV42 V1、PFMEA-PV42 V2、CP-PV42 V1", "来源版本"),
        ("| 4 | V1 | 退回", "| 4 | V2 | 退回", "评审历史"),
        ("PPAP-PV42 V1 临时批准", "PPAP-PV42 V1 正式批准", "旧临时批准"),
        ("PPAP 提交版本　PPAP-PV42 V2", "PPAP 提交版本　PPAP-PV42 V1", "PPAP 提交版本"),
        ("实测产能（合格件／小时）　90", "实测产能（合格件／小时）　80", "产能复算"),
        ("| 林艳 | 2026-11-28 | 逾期 |", "| 林艳 | 2026-11-28 | 已完成 |", "逾期条件"),
        ("| 归档培训签到表 | 林艳 | 2026-11-28 | 逾期 | 仅准备培训 |\n", "", "条件与任务"),
        ("退出决定　继续加强控制", "退出决定　已退出", "退出决定"),
        ("量产移交　待接收", "量产移交　已接收", "量产移交"),
    ],
    ids=[
        "factory", "customer-rules", "missing-phase", "pfmea-version", "review-version",
        "interim-promoted", "ppap-version", "capacity", "overdue-status", "missing-condition", "safe-launch", "handoff",
    ],
)
def test_apqp18_rejects_incorrect_report_contents(before, after, error):
    assert before in REPORT
    with pytest.raises(AssertionError, match=error):
        check_report(REPORT.replace(before, after, 1), *SCOPE)
