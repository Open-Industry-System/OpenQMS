"""Verify SPC-15's report reader with positive and modified reference files."""

from pathlib import Path

import pytest

from tests.spc.spc_report_gate import check_report

REPORT = (Path(__file__).parent / "fixtures/spc-pv42-monitoring-report.md").read_text(encoding="utf-8")
CONTEXT = ("PV42-SPC-01", "苏州工厂", "泵阀线", "RULE-PV42-V1")


def test_spc15_report_recalculates_from_the_original_samples():
    check_report(REPORT, *CONTEXT)


@pytest.mark.parametrize(
    ("before", "after", "problem"),
    [
        ("实测样本数　15", "实测样本数　5", "实测样本数"),
        ("实测超规格率（%）　6.6667", "实测超规格率（%）　20", "实测超规格率"),
        ("产品规格上限 USL　0.100", "产品规格上限 USL　0.062276", "规格上限"),
        ("均值上控制限 UCL　0.062276", "均值上控制限 UCL　0.100", "控制限"),
        ("控制限版本　V1", "控制限版本　V2", "控制限版本"),
        ("| V1 / RULE-PV42-V1 | 排查", "| V2 / RULE-PV42-V1 | 排查", "异常记录"),
        ("| SPC-G05 | 单件超规格 | USL | SPEC-PV42-V1 | 隔离超规格批次并复测 |\n", "", "异常记录"),
        ("检查工装偏移并确认过程稳定后恢复", "已读", "反应计划"),
        ("0.021 | 0.025 | 0.104", "0.021 | 0.025 | 0.094", "原始读数"),
        ("Cpk　0.7695", "Cpk　0.5721", "Cpk"),
        ("正式结论　待评估", "正式结论　达标", "正式结论"),
    ],
    ids=[
        "denominator", "observed-rate", "spec-upper", "control-upper", "limit-version",
        "event-version", "missing-event", "reaction", "raw-reading", "within-estimate", "decision",
    ],
)
def test_spc15_reader_rejects_incorrect_results(before, after, problem):
    assert before in REPORT
    with pytest.raises(AssertionError, match=problem):
        check_report(REPORT.replace(before, after, 1), *CONTEXT)
