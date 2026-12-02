"""Validate an independently readable SPC-15 report for the reference lot."""

import argparse
from math import isclose
from pathlib import Path
from statistics import mean, stdev

READINGS = (
    (0.044, 0.050, 0.056),
    (0.041, 0.050, 0.059),
    (0.047, 0.050, 0.053),
    (0.064, 0.065, 0.066),
    (0.021, 0.025, 0.104),
)
SAMPLE_TIMES = tuple(f"2026-06-08T{hour:02}:00:00Z" for hour in range(8, 13))


def _fields(section: str) -> dict[str, str]:
    return dict(line.removeprefix("- ").split("　", 1) for line in section.splitlines() if line.startswith("- "))


def _rows(section: str) -> list[list[str]]:
    lines = [line for line in section.splitlines() if line.startswith("|")]
    assert len(lines) >= 2, "报告缺少表格"
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def _assert_values(fields: dict[str, str], expected: dict[str, str]) -> None:
    for label, value in expected.items():
        assert fields.get(label) == value, f"{label}应为 {value}"


def _assert_number(fields: dict[str, str], label: str, value: float, tolerance: float) -> None:
    assert label in fields, f"缺少{label}"
    assert isclose(float(fields[label]), value, rel_tol=0, abs_tol=tolerance), f"{label}应为 {value:.6f}"


def check_report(
    report: str, chart: str, factory: str, product_line: str, rules_version: str,
    characteristic: str = "PC-20 导向套定位间隙",
) -> None:
    document = report.strip().split("\n## ")
    sections = dict(section.split("\n", 1) for section in document[1:])
    assert {"原始样本", "异常与反应计划", "过程能力"} <= sections.keys(), "缺少报告章节"
    fields = _fields(document[0])
    _assert_values(fields, {
        "图编号": chart,
        "工厂": factory,
        "产品线": product_line,
        "工序": "OP20 密封圈装配",
        "特性": characteristic,
        "单位": "mm",
        "图型": "X̄-R",
        "采样窗口": f"{SAMPLE_TIMES[0]} / {SAMPLE_TIMES[-1]}",
        "规格版本": "SPEC-PV42-V1",
        "控制限版本": "V1",
        "判异规则版本": rules_version,
    })
    lsl = 0.020
    usl = 0.100
    _assert_number(fields, "产品规格下限 LSL", lsl, 1e-7)
    _assert_number(fields, "产品规格上限 USL", usl, 1e-7)

    expected_samples = [
        (f"SPC-G{index:02}", timestamp, "基线" if index <= 3 else "监控", values)
        for index, (timestamp, values) in enumerate(zip(SAMPLE_TIMES, READINGS, strict=True), 1)
    ]
    samples = [
        (batch, timestamp, stage, tuple(map(float, values)))
        for batch, timestamp, stage, *values in _rows(sections["原始样本"])
    ]
    assert samples == expected_samples, "批次、采样时间、基线用途或原始读数不一致"

    baseline = [values for _, _, stage, values in samples if stage == "基线"]
    center = mean(mean(group) for group in baseline)
    average_range = mean(max(group) - min(group) for group in baseline)
    x_lcl = center - 1.023 * average_range
    x_ucl = center + 1.023 * average_range
    r_ucl = 2.574 * average_range
    for label, value in {
        "均值下控制限 LCL": x_lcl,
        "均值中心线 CL": center,
        "均值上控制限 UCL": x_ucl,
        "极差下控制限 LCL": 0,
        "极差中心线 CL": average_range,
        "极差上控制限 UCL": r_ucl,
    }.items():
        _assert_number(fields, label, value, 1e-7)

    expected_events = []
    for batch, _, stage, group in samples:
        if stage != "监控":
            continue
        if not x_lcl <= mean(group) <= x_ucl:
            expected_events.append([batch, "均值图判异", "规则 1", f"V1 / {rules_version}"])
        if max(group) - min(group) > r_ucl:
            expected_events.append([batch, "极差图判异", "规则 1", f"V1 / {rules_version}"])
        if max(group) > usl:
            expected_events.append([batch, "单件超规格", "USL", "SPEC-PV42-V1"])
    events = _rows(sections["异常与反应计划"])
    assert sorted(row[:4] for row in events) == sorted(expected_events), "异常记录或引用版本不一致"
    actions = {category: action for _, category, _, _, action in events}
    for category, terms in {
        "均值图判异": ("工装", "恢复"),
        "极差图判异": ("波动", "复测"),
        "单件超规格": ("隔离", "复测"),
    }.items():
        assert all(term in actions[category] for term in terms), f"{category}缺少对应反应计划"

    capability = _fields(sections["过程能力"])
    _assert_values(capability, {"统计范围": "报告窗口内全部读数", "正式结论": "待评估"})
    assert "失控" in capability.get("判定原因", ""), "待评估应说明失控原因"
    groups = [values for _, _, _, values in samples]
    values = [value for group in groups for value in group]
    failures = sum(not lsl <= value <= usl for value in values)
    _assert_number(capability, "实测超规格数", failures, 0)
    _assert_number(capability, "实测样本数", len(values), 0)
    _assert_number(capability, "实测超规格率（%）", 100 * failures / len(values), 5e-5)
    within = mean(max(group) - min(group) for group in groups) / 1.693
    overall = stdev(values)
    nearest_spec = min(usl - mean(values), mean(values) - lsl)
    for label, value in {
        "Cp": (usl - lsl) / (6 * within),
        "Cpk": nearest_spec / (3 * within),
        "Pp": (usl - lsl) / (6 * overall),
        "Ppk": nearest_spec / (3 * overall),
    }.items():
        _assert_number(capability, label, value, 5e-5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--chart", required=True)
    parser.add_argument("--factory", required=True)
    parser.add_argument("--product-line", required=True)
    parser.add_argument("--rules-version", required=True)
    parser.add_argument("--characteristic", required=True)
    args = parser.parse_args()
    check_report(
        args.report.read_text(encoding="utf-8"),
        args.chart, args.factory, args.product_line, args.rules_version, args.characteristic,
    )
