"""Read the SR-15 Excel evidence independently of the exporter.

The reference workbook defines one accepted presentation of the required fields.
Update the reader's field mapping if the product uses another readable layout.
"""

import argparse
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

REPORT = "风险记录"
METRICS = "指标证据"
RULES = "规则明细"
ACTIONS = "处置记录"
RECORD_ID = "风险记录编号"
RATIO_MULTIPLIERS = {"PPM": 1_000_000, "交付准时率": 100}
HEADERS = {
    REPORT: (RECORD_ID, "供应商编号", "制造地点", "收货工厂", "产品线", "物料版本", "统计开始", "统计结束",
             "规则版本", "综合评分", "风险等级", "数据状态", "处置状态"),
    METRICS: (RECORD_ID, "指标", "状态", "数值", "分子", "分母", "来源", "来源单据", "缺项原因"),
    RULES: (RECORD_ID, "规则", "指标", "规则版本", "比较", "阈值", "结果", "触发原因"),
    ACTIONS: (RECORD_ID, "任务编号", "负责人", "期限", "复核人", "关闭时间", "关闭依据", "SCAR 编号", "8D 编号"),
}


def _read_sheet(book, sheet_name):
    assert sheet_name in book.sheetnames, f"缺少工作表 {sheet_name}"
    header, *rows = book[sheet_name].values
    names = [value for value in header if value is not None]
    assert len(set(names)) == len(names), f"{sheet_name} 包含重复字段"
    missing = set(HEADERS[sheet_name]) - set(names)
    assert not missing, f"{sheet_name} 缺少字段 {', '.join(sorted(missing))}"
    return [dict(zip(header, row, strict=True)) for row in rows if any(value is not None for value in row)]


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _number(value):
    if isinstance(value, str) and value.endswith("%"):
        return float(value[:-1])
    assert isinstance(value, (int, float)) and not isinstance(value, bool), "指标或阈值需要数值"
    return value


def _equal(actual, expected, message):
    assert actual == expected, f"{message}应为 {expected}，实际为 {actual}"


def _check_metrics(rows):
    metrics = {entry["指标"]: entry for entry in rows}
    assert len(metrics) == len(rows), "指标重复"
    assert RATIO_MULTIPLIERS.keys() <= metrics.keys(), "缺少 PPM 或交付准时率明细"
    for name, multiplier in RATIO_MULTIPLIERS.items():
        row = metrics[name]
        assert row["来源"], f"{name} 缺少来源"
        if row["状态"] in {"待核对", "无业务"}:
            assert row["缺项原因"], f"{name} 缺少原因"
            assert row["数值"] is None, f"{name} 缺数时须留空"
        else:
            _equal(row["状态"], "完整", f"{name} 状态")
            numerator, denominator = (_number(row[key]) for key in ("分子", "分母"))
            assert 0 <= numerator <= denominator and denominator > 0, f"{name} 分子或分母错误"
            assert row["来源单据"], f"{name} 缺少来源单据"
            _equal(round(_number(row["数值"]), 2), round(multiplier * numerator / denominator, 2), name)
    return metrics


def _check_record(record, metrics, rules, action):
    for field in ("供应商编号", "制造地点", "收货工厂", "产品线", "物料版本", "规则版本", "数据状态", "处置状态"):
        assert record[field], f"风险记录缺少 {field}"
    assert _date(record["统计开始"]) <= _date(record["统计结束"]), "统计窗口前后倒置"
    assert rules, "缺少规则依据"
    assert len({row["规则"] for row in rules}) == len(rules), "规则重复"
    for row in rules:
        _equal(row["规则版本"], record["规则版本"], "规则版本")
        assert row["触发原因"], "规则缺少判定依据"
        assert row["结果"] in {"命中", "未命中", "待核对", "不适用"}, "规则结果未说明"
        if row["指标"] not in RATIO_MULTIPLIERS or row["比较"] not in {">", "<"}:
            continue
        metric = metrics[row["指标"]]
        if metric["数值"] is None:
            assert row["结果"] in {"待核对", "不适用"}, "缺失指标不能判为已知结果"
        else:
            actual = Decimal(str(metric["分子"])) * RATIO_MULTIPLIERS[row["指标"]] / Decimal(str(metric["分母"]))
            threshold = Decimal(str(_number(row["阈值"])))
            hit = actual > threshold if row["比较"] == ">" else actual < threshold
            _equal(row["结果"], "命中" if hit else "未命中", row["规则"])

    if record["数据状态"] == "待核对":
        assert record["综合评分"] is None, "待核对时须保留空综合评分"
    else:
        assert 0 <= _number(record["综合评分"]) <= 100, "综合评分超出范围"
        assert record["风险等级"] in {"低", "中", "高", "极高"}, "缺少可识别的风险等级"
    if record["处置状态"] == "无需处置":
        assert action is None or not action["关闭时间"], "无需处置的记录出现关闭时间"
        return
    assert action and all(action[field] for field in ("任务编号", "负责人", "期限")), "缺少任务、责任人或期限"
    closed = record["处置状态"] == "已关闭"
    if closed:
        assert all(action[field] for field in ("关闭依据", "复核人", "关闭时间")), "已关闭记录缺少复核和关闭依据"
        _date(action["关闭时间"])
    else:
        assert not action["关闭时间"], "进行中记录出现关闭时间"


def _check_pv42(record, metrics, rules, action):
    period_start = _date(record["统计开始"])
    sample = {
        date(2026, 10, 1): (date(2026, 10, 31), "SR-PV42-V1", 1000, "处理中"),
        date(2026, 11, 1): (date(2026, 11, 30), "SR-PV42-V2", 4000, "已关闭"),
    }
    assert period_start in sample, "PV-42 样例统计窗口错误"
    end, version, ppm_threshold, action_status = sample[period_start]
    for field, expected in {"制造地点": "苏州制造点", "收货工厂": "苏州工厂", "产品线": "泵阀线",
                            "物料版本": "OR-PV42 B", "规则版本": version, "处置状态": action_status}.items():
        _equal(record[field], expected, field)
    _equal(_date(record["统计结束"]), end, "统计结束")
    ppm = metrics["PPM"]
    _equal((ppm["分子"], ppm["分母"], ppm["数值"]), (5, 1500, 3333.33), "PPM 明细")
    ppm_rule, = [row for row in rules if row["规则"] == "R01"]
    _equal(ppm_rule["阈值"], ppm_threshold, "PPM 阈值")
    if period_start.month == 10:
        delivery = metrics["交付准时率"]
        _equal((delivery["分子"], delivery["分母"], _number(delivery["数值"])), (2, 4, 50), "交付准时率明细")
        _equal((record["综合评分"], record["风险等级"]), (80, "高"), "分数和风险等级")
        _equal(action["SCAR 编号"], "SCAR-OR-01", "SCAR 编号")
    else:
        _equal(metrics["交付准时率"]["状态"], "待核对", "交付准时率数据状态")
        _equal(action["8D 编号"], "8D-OR-01", "8D 编号")


def check_workbook(path: Path, *, supplier: str, pv42: bool = False):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = {name: _read_sheet(book, name) for name in HEADERS}
    finally:
        book.close()

    records = {row[RECORD_ID]: row for row in sheets[REPORT]}
    assert None not in records and len(records) == len(sheets[REPORT]), "缺少或重复风险记录编号"
    selected = [row for row in records.values() if row["供应商编号"] == supplier]
    assert selected, f"缺少 {supplier} 的风险记录"
    for name in (METRICS, RULES, ACTIONS):
        assert all(row[RECORD_ID] in records for row in sheets[name]), f"{name} 有未关联的明细"
    for record in selected:
        record_id = record[RECORD_ID]
        metrics = _check_metrics([row for row in sheets[METRICS] if row[RECORD_ID] == record_id])
        rules = [row for row in sheets[RULES] if row[RECORD_ID] == record_id]
        actions = [row for row in sheets[ACTIONS] if row[RECORD_ID] == record_id]
        assert len(actions) <= 1, "同一风险记录关联了多个处理任务"
        action = actions[0] if actions else None
        _check_record(record, metrics, rules, action)
        if pv42:
            _check_pv42(record, metrics, rules, action)
    if pv42:
        assert sorted(_date(row["统计开始"]) for row in selected) == [date(2026, 10, 1), date(2026, 11, 1)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--supplier", required=True)
    parser.add_argument("--pv42", action="store_true", help="Check the hand-authored PV-42 acceptance data")
    args = parser.parse_args()
    check_workbook(args.workbook, supplier=args.supplier, pv42=args.pv42)
