"""Read SCAR Excel evidence independently of the product exporter.

The fixture documents one tabular presentation of the agreed evidence. The
reader accepts added columns and a different column order.
"""

import argparse
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

KEY = "SCAR编号"
SUMMARY = "整改摘要"
REVISIONS = "发单与回复"
DEADLINES = "阶段期限"
CONTAINMENT = "遏制措施"
ACTION = "根因与措施"
PLAN = "验证计划"
RESULTS = "验证实绩"
LINKS = "来源与关联"

HEADERS = {
    SUMMARY: (KEY, "供应商编号", "制造地点", "接收工厂", "产品线", "料号", "物料版本", "制造批", "原始问题",
              "当前状态", "已发版本", "采纳回复版本", "复发", "关闭人", "关闭时间", "关闭结论", "相似范围评估",
              "后续监视", "待补证据"),
    REVISIONS: (KEY, "类别", "版本", "时间", "实际人员", "录入人员", "原件凭证", "处理结果"),
    DEADLINES: (KEY, "阶段", "责任人", "截止时间", "实际提交时间"),
    CONTAINMENT: (KEY, "位置", "实际数量", "合规数", "报废数", "其他处置数", "待处理数", "执行人", "时间", "证据"),
    ACTION: (KEY, "原因类型", "根因", "根因证据", "措施", "负责人", "完成时间", "实施证据", "文件决定"),
    PLAN: (KEY, "计划版本", "批准人", "批准时间", "验证开始", "验证结束", "最少独立批数", "每批样本数",
           "每批最大超差数", "需首件记录"),
    RESULTS: (KEY, "计划版本", "制造地点", "物料版本", "制造批", "验证日期", "实抽数", "超差数", "首件记录", "检验证据"),
    LINKS: (KEY, "关联类型", "单据号"),
}
STAGES = {"遏制结果", "根因及整改方案", "效果验证"}


def _read_rows(book, sheet):
    assert sheet in book.sheetnames, f"缺少工作表 {sheet}"
    rows = book[sheet].values
    columns = next(rows, ())
    labels = [column for column in columns if column is not None]
    assert len(labels) == len(set(labels)), f"{sheet} 列名重复"
    assert set(HEADERS[sheet]).issubset(labels), f"{sheet} 缺少字段 {set(HEADERS[sheet]) - set(labels)}"
    return [dict(zip(columns, row, strict=True)) for row in rows if any(value is not None for value in row)]


def _require(row, *fields):
    assert all(row[field] is not None and str(row[field]).strip() for field in fields), f"缺少证据字段 {fields}: {row}"


def _number(value):
    assert type(value) is int and value >= 0, f"数量须为非负整数: {value}"
    return value


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _one(rows, message):
    assert len(rows) == 1, message
    return rows[0]


def _check_revisions(summary, rows):
    issues = [row for row in rows if row["类别"] == "发单"]
    replies = [row for row in rows if row["类别"] == "供应商回复"]
    assert len(issues) + len(replies) == len(rows), "未知发单或回复类型"
    assert len({(row["类别"], row["版本"]) for row in rows}) == len(rows), "发单或回复版本重复"
    for row in rows:
        assert _number(row["版本"]) >= 1, "无效版本号"
        _require(row, "时间", "实际人员", "录入人员", "原件凭证", "处理结果")
    assert issues and summary["已发版本"] == max(row["版本"] for row in issues), "缺少正式发单版本或引用了旧版本"
    if summary["当前状态"] == "已关闭" or summary["采纳回复版本"] is not None:
        assert replies and summary["采纳回复版本"] == max(row["版本"] for row in replies), "结论引用了旧版供应商回复"
        latest = next(row for row in replies if row["版本"] == summary["采纳回复版本"])
        assert latest["处理结果"] == "采纳", "结论所用回复尚未采纳"


def _check_stages(rows, *, closed):
    assert len(rows) == len(STAGES) and {row["阶段"] for row in rows} == STAGES, "缺少阶段期限或重复阶段"
    for row in rows:
        _require(row, "责任人", "截止时间")
        if closed:
            _require(row, "实际提交时间")


def _check_containment(rows):
    assert rows, "缺少遏制范围证据"
    for row in rows:
        _require(row, "位置", "执行人", "时间", "证据")
        actual = _number(row["实际数量"])
        assert sum(_number(row[field]) for field in ("合规数", "报废数", "其他处置数", "待处理数")) == actual, "遏制数量无法对账"
        assert row["待处理数"] == 0, "关闭单仍有未处理数量"


def _check_actions(rows):
    assert {row["原因类型"] for row in rows} == {"发生", "流出"}, "缺少发生原因或流出原因"
    for row in rows:
        _require(row, "根因", "根因证据", "措施", "负责人", "完成时间", "实施证据", "文件决定")


def _check_verification(summary, plan, rows):
    _require(plan, "计划版本", "批准人", "批准时间", "验证开始", "验证结束", "需首件记录")
    assert plan["需首件记录"] in {"是", "否"}, "首件记录要求无效"
    start, end = _day(plan["验证开始"]), _day(plan["验证结束"])
    assert _day(plan["批准时间"]) <= start <= end, "验证计划批准和验证窗口日期不一致"
    required_lots, required_samples, max_defects = (
        _number(plan[field]) for field in ("最少独立批数", "每批样本数", "每批最大超差数")
    )
    assert required_lots > 0 and max_defects < required_samples, "无效验证准则"
    lots = {row["制造批"] for row in rows}
    assert len(lots) == len(rows) and len(rows) >= required_lots, "验证缺少独立后续批次"
    assert summary["制造批"] not in lots, "原不合格批混入后续验证"
    for row in rows:
        _require(row, "制造批", "检验证据")
        assert row["计划版本"] == plan["计划版本"], "采用了另一验证计划"
        assert (row["制造地点"], row["物料版本"]) == (summary["制造地点"], summary["物料版本"]), "验证范围不一致"
        assert start <= _day(row["验证日期"]) <= end, "验证样本来源超出批准窗口"
        assert _day(row["验证日期"]) <= _day(summary["关闭时间"]), "验证证据的时间晚于关闭"
        tested, defects = _number(row["实抽数"]), _number(row["超差数"])
        assert tested >= required_samples and defects <= max_defects, "实际样本或超差数未达到关闭条件"
        if plan["需首件记录"] == "是":
            _require(row, "首件记录")


def check_workbook(file, *, scar_no):
    book = load_workbook(file, read_only=True, data_only=True)
    try:
        tables = {sheet: _read_rows(book, sheet) for sheet in HEADERS}
    finally:
        book.close()
    numbers = {row[KEY] for row in tables[SUMMARY]}
    assert all(numbers) and len(numbers) == len(tables[SUMMARY]), "整改报告编号缺失或重复"
    assert all(row[KEY] in numbers for rows in tables.values() for row in rows), "证据与整改编号未关联"
    records = {sheet: [row for row in rows if row[KEY] == scar_no] for sheet, rows in tables.items()}
    summary = _one(records[SUMMARY], f"缺少整改报告 {scar_no}")
    _require(summary, "供应商编号", "制造地点", "接收工厂", "产品线", "料号", "物料版本", "制造批", "原始问题")
    assert summary["复发"] in {"是", "否"}, "缺少复发标识"
    assert summary["当前状态"] in {"待处理", "处理中", "已回复", "待验证", "已验证", "已关闭", "已重开"}, "未知整改状态"
    links = records[LINKS]
    assert any(row["关联类型"] != "复发原单" for row in links), "缺少可核查来源单据"
    assert all(row["关联类型"] and row["单据号"] for row in links), "存在空关联单据"
    if summary["复发"] == "是":
        parent = _one([row for row in links if row["关联类型"] == "复发原单"], "复发报告缺少原整改链接")
        assert parent["单据号"] != scar_no, "复发报告关联到自己"
    _check_revisions(summary, records[REVISIONS])
    closed = summary["当前状态"] == "已关闭"
    _check_stages(records[DEADLINES], closed=closed)
    if not closed:
        assert not any(summary[field] for field in ("关闭人", "关闭时间", "关闭结论")), "未关闭单据含本轮关闭结论"
        _require(summary, "待补证据")
        return records

    _require(summary, "关闭人", "关闭时间", "关闭结论", "相似范围评估", "后续监视")
    assert not summary["待补证据"], "关闭单仍标记必需证据待补"
    _check_containment(records[CONTAINMENT])
    _check_actions(records[ACTION])
    plan = _one(records[PLAN], "缺少关闭所依据的验证计划")
    _check_verification(summary, plan, records[RESULTS])
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--scar", required=True)
    arguments = parser.parse_args()
    check_workbook(arguments.workbook, scar_no=arguments.scar)
