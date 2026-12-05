"""Check an independently readable APQP-18 report for the PV-42 fixture."""

import argparse
from datetime import date, datetime
from pathlib import Path

REFERENCE_PHASES = {
    "1": ("已批准", ("CSR-A-V1", "FEAS-PV42 V1")),
    "2": ("已批准", ("图纸 B", "DFMEA-PV42 V1", "DV-PV42 V1")),
    "3": ("已批准", ("FLOW-PV42 V1", "PFMEA-PV42 V1", "CP-PV42 V1")),
    "4": ("已批准", ("PV42-TR01", "PFMEA-PV42 V2", "CP-PV42 V2", "MSA-PV42 V2", "SPC-PV42 V2", "PPAP-PV42 V2")),
    "5": ("待复核", ("Safe Launch 批次记录", "量产移交清单")),
}


def fields(section: str) -> dict[str, str]:
    entries = [line.removeprefix("- ").split("　", 1) for line in section.splitlines() if line.startswith("- ")]
    result = dict(entries)
    assert len(entries) == len(result), "报告字段重复"
    return result


def expect_fields(actual: dict[str, str], expected: dict[str, str]) -> None:
    for name, value in expected.items():
        assert actual.get(name) == value, f"{name}应为 {value}"


def table(section: str, section_name: str) -> list[list[str]]:
    lines = [line.strip() for line in section.splitlines() if line.lstrip().startswith("|")]
    assert len(lines) >= 3, f"{section_name}缺少表格或记录"
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    assert all(len(row) == len(rows[0]) for row in rows), f"{section_name}表格列不完整"
    return rows[2:]


def check_report(
    report: str, project: str, factory: str, product_line: str, *, initial: bool = False,
) -> None:
    document = report.strip().split("\n## ")
    project_fields = fields(document[0])
    expect_fields(project_fields, {
        "项目编号": project,
        "工厂": factory,
        "产品线": product_line,
        "零件号": "PV-42",
        "客户": "客户 A",
        "图纸版本": "B",
        "客户要求版本": "CSR-A-V1",
    })
    if initial:
        expect_fields(project_fields, {"当前阶段": "1", "项目状态": "进行中"})
        return

    sections = dict(section.split("\n", 1) for section in document[1:])
    expect_fields(project_fields, {"当前阶段": "5", "项目状态": "进行中"})
    assert {
        "阶段交付物", "评审历史", "变更复评", "试产和批准", "条件与任务", "Safe Launch 和移交",
    } <= sections.keys(), "报告缺少阶段证据、决定或条件"

    phases = table(sections["阶段交付物"], "阶段交付物")
    assert [row[0] for row in phases] == list(REFERENCE_PHASES), "资料缺少五个阶段或阶段重复"
    for stage, decision, evidence in phases:
        expected_decision, expected_evidence = REFERENCE_PHASES[stage]
        assert decision == expected_decision, f"阶段 {stage} 门禁决定错误"
        assert set(evidence.split("、")) == set(expected_evidence), f"阶段 {stage} 交付物或来源版本错误"

    history = table(sections["评审历史"], "评审历史")
    expected_history = [
        ("1", "V1", "批准"), ("2", "V1", "批准"), ("3", "V1", "批准"),
        ("4", "V1", "退回"), ("4", "V2", "批准"),
    ]
    assert [tuple(item[:3]) for item in history] == expected_history, "评审历史缺少旧决定或送审版本"
    times = [datetime.fromisoformat(item[4]) for item in history]
    assert all(stamp.tzinfo for stamp in times) and times == sorted(times), "评审时间或时区有误"
    assert all(item[3] == "周敏" for item in history), "评审决定人有误"
    assert set(history[2][5].split("、")) == set(REFERENCE_PHASES["3"][1]), "阶段 3 的旧证据版本有误"
    assert history[3][5] == "PPAP-PV42 V1 临时批准，仅限 PV42-TR01", "旧临时批准的范围或状态有误"
    assert history[4][5] == "PPAP-PV42 V2 正式批准、CP-PV42 V2", "正式决定的 PPAP 或控制计划版本有误"

    change, = table(sections["变更复评"], "变更复评")
    assert change[:4] == [
        "T-20 换成 T-21", "苏州泵阀线 PV-42 图纸 B",
        "PFMEA-PV42 V1、CP-PV42 V1", "PFMEA-PV42 V2、CP-PV42 V2",
    ], "变更前后证据或影响范围不一致"
    assert "OP20" in change[4] and "周敏" in change[4], "缺少变更复评记录"

    trial = fields(sections["试产和批准"])
    expect_fields(trial, {
        "试生产批次": "PV42-TR01", "合格数量（件）": "360", "统计窗口（小时）": "4",
        "产能门槛（合格件／小时）": "85", "PPAP 提交版本": "PPAP-PV42 V2", "客户决定": "正式批准",
        "客户回执": "PV42-CUST-02", "批准范围": "客户 A、苏州泵阀线、PV-42 图纸 B、工装 T-21",
    })
    rate = int(trial["合格数量（件）"]) / int(trial["统计窗口（小时）"])
    assert rate == float(trial["实测产能（合格件／小时）"]), "试产产能复算有误"
    assert (rate >= int(trial["产能门槛（合格件／小时）"])) == (trial["产能结论"] == "达标"), "产能结论有误"

    condition, = table(sections["条件与任务"], "条件与任务")
    assert condition == ["归档培训签到表", "林艳", "2026-11-28", "逾期", "仅准备培训"], "未保留逾期条件或活动范围"
    assert date.fromisoformat(condition[2]) < date.fromisoformat(project_fields["报告日期"]), "逾期条件日期有误"

    launch = fields(sections["Safe Launch 和移交"])
    expect_fields(launch, {"退出要求（连续合格批次）": "3", "量产移交": "待接收", "接收团队": "苏州泵阀线制造团队"})
    batches = launch["已完成批次"].split("、")
    assert batches == ["PV42-SL01", "PV42-SL02"], "Safe Launch 批次范围有误"
    assert len(batches) < int(launch["退出要求（连续合格批次）"])
    expect_fields(launch, {"退出决定": "继续加强控制"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--factory", required=True)
    parser.add_argument("--product-line", required=True)
    parser.add_argument("--initial", action="store_true")
    args = parser.parse_args()
    check_report(
        args.report.read_text(encoding="utf-8"),
        args.project, args.factory, args.product_line, initial=args.initial,
    )
