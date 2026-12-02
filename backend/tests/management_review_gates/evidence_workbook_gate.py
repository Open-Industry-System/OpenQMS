"""Validate a management-review evidence workbook using its local data only."""

import argparse
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from openpyxl import load_workbook

HEADERS = {
    "评审": ("评审编号", "报告版本", "数据版本", "工厂", "产品线", "起始日期", "结束日期", "截止时间", "定稿时间", "主持人", "会议纪要"),
    "输入": ("输入编号", "项目", "数据版本", "工厂", "产品线", "数据状态", "分子", "分母", "单位", "实际值", "口径", "来源及版本", "备注"),
    "结论": ("议题", "结论", "输入编号"),
    "决定": ("决定编号", "类别", "决定内容", "输入编号", "行动编号"),
    "行动": ("行动编号", "工厂", "产品线", "责任人", "期限", "验证方法", "状态", "验证依据"),
    "签核": ("报告版本", "数据版本", "签核人", "签核时间", "签核依据"),
}
CONCLUSION_TOPICS = {"适宜性", "充分性", "有效性"}
DECISION_CATEGORIES = {"改进机会", "体系变更", "资源需求"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def present(record, *fields):
    return all(record[field] is not None and str(record[field]).strip() for field in fields)


def worksheet_rows(sheet, columns):
    rows = sheet.values
    headers = next(rows, ())
    require(set(headers) == set(columns) and len(headers) == len(columns), f"{sheet.title}缺少或重复必要列")
    return [dict(zip(headers, row, strict=True)) for row in rows if any(value is not None for value in row)]


def indexed(rows, key):
    index = {row[key]: row for row in rows}
    require(all(present(row, key) for row in rows) and len(index) == len(rows), f"{key}缺失或重复")
    return index


def amount(value):
    try:
        exact = Decimal(str(value))
        require(exact.is_finite(), "实绩须为有限数值")
        return Fraction(exact)
    except InvalidOperation as error:
        raise ValueError("实绩须为有效数值") from error


def check_input(record):
    state = record["数据状态"]
    require(state in {"已有数据", "查不到", "部分数据", "不适用"}, "数据状态不明确")
    if state != "已有数据":
        require(present(record, "备注"), "缺数、部分数据或不适用须说明")
    if state in {"查不到", "不适用"}:
        require(all(record[key] is None for key in ("分子", "分母", "实际值")), "查不到或不适用被写成实际零值")
        return
    require(present(record, "来源及版本", "口径"), "已有数据缺来源或口径")
    if state == "部分数据" and record["实际值"] is None:
        return
    scale = {"%": 100, "PPM": 1_000_000}.get(record["单位"])
    if scale is None:
        require(present(record, "实际值"), "已有数据缺少实际值")
        return
    require(present(record, "分子", "分母", "实际值"), "比率缺少分子、分母或实际值")
    numerator, denominator, result = (amount(record[key]) for key in ("分子", "分母", "实际值"))
    require(0 <= numerator <= denominator and denominator > 0, "比率分子分母非法")
    require(abs(numerator * scale / denominator - result) <= Fraction(1, 1_000_000), "实绩按来源无法复算")


def check_workbook(source, *, review_number, version, expected_inputs=(), expected_actions=()):
    book = load_workbook(source, read_only=True, data_only=True)
    try:
        require(set(HEADERS) <= set(book.sheetnames), "缺少评审、输入、结论、决定、行动或签核表")
        data = {name: worksheet_rows(book[name], columns) for name, columns in HEADERS.items()}
    finally:
        book.close()
    require(len(data["评审"]) == 1, "一次导出须对应一个正式评审版本")
    review = data["评审"][0]
    require((review["评审编号"], review["报告版本"]) == (review_number, version), "报告编号或版本不匹配")
    require(present(review, *HEADERS["评审"]), "评审范围、期间、数据版本或纪要缺失")
    dates = [review[key] for key in ("起始日期", "结束日期", "截止时间", "定稿时间")]
    require(all(isinstance(value, (date, datetime)) for value in dates), "评审期间或截止时间格式错误")
    days = [value.date() if isinstance(value, datetime) else value for value in dates]
    require(days == sorted(days), "评审期间、截止和定稿顺序不一致")
    snapshot = review["数据版本"]
    scope = (review["工厂"], review["产品线"])
    signatures = data["签核"]
    require(len(signatures) == 1 and all(present(row, *HEADERS["签核"]) for row in signatures), "缺少正式签核证据")
    signature = signatures[0]
    require((signature["报告版本"], signature["数据版本"], signature["签核人"], signature["签核时间"])
            == (version, snapshot, review["主持人"], review["定稿时间"]), "签核与选定报告或数据版本不一致")

    inputs = indexed(data["输入"], "输入编号")
    require(set(expected_inputs) <= inputs.keys(), "遗漏要求核对的输入")
    for record in inputs.values():
        require(present(record, "项目", "单位"), "评审输入缺少项目或单位")
        require(record["数据版本"] == snapshot, "输入换成其他数据版本")
        require((record["工厂"], record["产品线"]) == scope, "输入混入范围外厂线")
        check_input(record)

    conclusions = indexed(data["结论"], "议题")
    require(conclusions.keys() >= CONCLUSION_TOPICS, "缺少体系适宜性、充分性或有效性结论")
    for row in conclusions.values():
        require(present(row, "结论") and row["输入编号"] in inputs, "体系结论缺少依据")

    decisions = indexed(data["决定"], "决定编号")
    require({row["类别"] for row in decisions.values()} >= DECISION_CATEGORIES, "缺少三类评审决定的处置记录")
    actions = indexed(data["行动"], "行动编号")
    linked = {row["行动编号"] for row in decisions.values() if row["行动编号"] is not None}
    require(linked == set(actions) and set(expected_actions) <= actions.keys(), "缺少决定关联的行动或存在多余行动")
    require(all(present(row, "决定内容") and row["输入编号"] in inputs for row in decisions.values()), "决定缺少依据")
    for row in actions.values():
        require((row["工厂"], row["产品线"]) == scope, "行动混入范围外厂线")
        require(present(row, "责任人", "期限", "验证方法", "状态"), "行动缺少责任、期限或验证方法")
        if row["状态"] in {"已验证", "已关闭"}:
            require(present(row, "验证依据"), "已关闭行动缺少效果验证依据")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--review", required=True)
    parser.add_argument("--version", required=True, type=int)
    arguments = parser.parse_args()
    check_workbook(arguments.workbook, review_number=arguments.review, version=arguments.version)
