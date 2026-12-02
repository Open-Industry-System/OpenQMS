"""Check a formal 8D evidence workbook without OpenQMS or a database."""

import argparse
from datetime import date, datetime

from openpyxl import load_workbook

HEADERS = {
    "结案": ("8D单号", "工厂", "产品线", "料号", "料号版本", "异常批次", "结案状态", "关闭版本", "审批人", "审批日期",
           "生成日期", "要求独立批次", "每批样本量", "每批允许超差件数"),
    "阶段": ("阶段", "摘要"),
    "遏制": ("批次", "工厂", "产品线", "隔离量", "分选合格量", "报废量", "剩余隔离量", "凭据"),
    "根因": ("编号", "类型", "结论", "验证结果", "凭据"),
    "措施": ("编号", "根因编号", "措施", "责任人", "实施日期", "凭据"),
    "验证": ("制造批次", "工厂", "产品线", "料号版本", "日期", "样本量", "超差数", "首件外径mm", "下限mm", "上限mm", "凭据"),
    "关联": ("类型", "单号", "版本", "状态"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def complete(row):
    return all(value is not None and str(value).strip() for value in row.values())


def quantities(*items):
    return all(type(value) is int and value >= 0 for value in items)


def on_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"日期无效 {value}") from exc


def sheet_rows(sheet, expected):
    rows = sheet.values
    header = next(rows, ())
    require(len(header) == len(expected) and set(header) == set(expected), f"{sheet.title}列不完整")
    return [dict(zip(header, row, strict=True)) for row in rows if any(value is not None for value in row)]


def check_workbook(source, *, report_number, lot=None, closure_version=None):
    book = load_workbook(source, read_only=True, data_only=True)
    try:
        require(set(HEADERS) <= set(book.sheetnames), "缺少结案证据工作表")
        data = {sheet: sheet_rows(book[sheet], headers) for sheet, headers in HEADERS.items()}
    finally:
        book.close()

    require(len(data["结案"]) == 1, "证据包须对应一张正式关闭的8D")
    report = data["结案"][0]
    require(complete(report) and report["结案状态"] == "已关闭", "缺少正式结案依据")
    require(report["8D单号"] == report_number and (lot is None or report["异常批次"] == lot), "单号或异常批次不符")
    require(closure_version is None or report["关闭版本"] == closure_version, "关闭版本不符")
    require(on_date(report["生成日期"]) >= on_date(report["审批日期"]), "生成时间早于审批")
    scope = (report["工厂"], report["产品线"])
    phases = data["阶段"]
    require(len(phases) == 8 and all(complete(row) for row in phases)
            and {row["阶段"] for row in phases} == {f"D{n}" for n in range(1, 9)}, "D1至D8阶段不完整")

    containment = data["遏制"]
    require(any(row["批次"] == report["异常批次"] for row in containment), "缺少异常批次的遏制记录")
    for row in containment:
        require((row["工厂"], row["产品线"]) == scope, "遏制记录超出厂线范围")
        quantity, good, scrap, remaining = (row[key] for key in HEADERS["遏制"][3:7])
        require(complete(row) and quantities(quantity, good, scrap, remaining)
                and quantity == good + scrap + remaining, "遏制数量或凭据不一致")

    causes = {row["编号"]: row for row in data["根因"]}
    require(len(causes) == len(data["根因"]) and all(complete(row) for row in causes.values()), "根因重复或凭据缺失")
    passed = {key: row for key, row in causes.items() if row["验证结果"] == "通过"}
    require({"发生", "漏检"} <= {row["类型"] for row in passed.values()}, "缺少已验证的发生或漏检根因")
    actions = data["措施"]
    require(actions and all(complete(row) for row in actions), "永久措施缺少实施证据")
    require({row["根因编号"] for row in actions} == set(passed), "措施与已验证根因不对应")
    implemented = max(on_date(row["实施日期"]) for row in actions)

    records = data["验证"]
    batches, sample, defects = (report[key] for key in HEADERS["结案"][-3:])
    require(quantities(batches, sample, defects) and batches > 0 and sample > 0 and defects <= sample, "验证条件无效")
    require(len({row["制造批次"] for row in records}) == len(records) >= batches, "独立验证批次不足或重复")
    for row in records:
        require(complete(row), "验证批次缺少实测或凭据")
        require((row["工厂"], row["产品线"]) == scope and row["料号版本"] == report["料号版本"], "验证厂线或料号版本不一致")
        require(implemented <= on_date(row["日期"]) <= on_date(report["审批日期"]), "验证日期超出实施后至关闭前的范围")
        require(quantities(row["样本量"], row["超差数"]) and row["样本量"] >= sample
                and row["超差数"] <= defects, "验证样本量或超差数不符合验收条件")
        diameter, lower, upper = (row[key] for key in HEADERS["验证"][7:10])
        require(all(type(value) in {int, float} for value in (diameter, lower, upper))
                and lower <= diameter <= upper, "首件实测外径不符合规格")
    require(all(complete(row) for row in data["关联"]), "关联记录缺少版本或状态")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--report-number", required=True)
    parser.add_argument("--lot")
    parser.add_argument("--closure-version")
    args = parser.parse_args()
    check_workbook(args.workbook, report_number=args.report_number, lot=args.lot, closure_version=args.closure_version)
