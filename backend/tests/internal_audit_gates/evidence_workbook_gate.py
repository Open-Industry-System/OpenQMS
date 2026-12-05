"""Read an internal audit evidence package without an OpenQMS connection."""

import argparse

from openpyxl import load_workbook

HEADERS = {
    "审核": ("审核编号", "年度方案", "工厂", "产品线", "审核类型", "审核日期", "准则版本", "当前报告版本", "签发人", "签发日期",
           "接收管理者", "截止日期", "状态", "计划覆盖数", "结案人", "结案日期"),
    "覆盖": ("过程", "班次", "工厂", "产品线", "结果", "原始证据", "未覆盖原因", "补审责任人", "补审期限"),
    "发现项": ("编号", "等级", "要求", "现场事实", "工厂", "产品线", "责任人", "期限", "整改措施", "状态", "关联8D", "验证要求次数"),
    "验证": ("发现项", "原始证据", "工厂", "产品线", "班次", "样本编号", "实际结果", "验证人", "日期", "结论"),
    "历史": ("报告版本", "签发人", "签发日期", "变更原因", "签发记录"),
}
NONCONFORMITY = {"重大不符合", "一般不符合"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def has_fields(row, *keys):
    return all(row[key] is not None and str(row[key]).strip() for key in keys)


def sheet_rows(sheet, expected):
    rows = sheet.values
    headers = next(rows, ())
    require(len(headers) == len(expected) and set(headers) == set(expected), f"{sheet.title}的列不完整")
    return [dict(zip(headers, row, strict=True)) for row in rows if any(value is not None for value in row)]


def check_workbook(source, *, audit_number, expected_findings=None, report_version=None):
    book = load_workbook(source, read_only=True, data_only=True)
    try:
        require(set(HEADERS) <= set(book.sheetnames), "缺少内部审核证据工作表")
        data = {name: sheet_rows(book[name], headers) for name, headers in HEADERS.items()}
    finally:
        book.close()

    require(len(data["审核"]) == 1, "证据包只应包含所选内审")
    audit = data["审核"][0]
    require(audit["审核编号"] == audit_number, "审核编号不匹配")
    require(has_fields(audit, *HEADERS["审核"][:-2]), "缺少报告签发、范围或截止时间")
    current = audit["当前报告版本"]
    require(report_version is None or current == report_version, "当前报告版本不匹配")
    history = data["历史"]
    versions = [row["报告版本"] for row in history]
    require(type(current) is int and current > 0 and len(versions) == current
            and set(versions) == set(range(1, current + 1)), "报告版本与历史不一致")
    require(all(has_fields(row, *HEADERS["历史"]) for row in history), "缺少签发历史")
    latest = next(row for row in history if row["报告版本"] == current)
    require((latest["签发人"], latest["签发日期"]) == (audit["签发人"], audit["签发日期"]), "签发信息与当前历史不一致")

    scope = (audit["工厂"], audit["产品线"])
    for name in ("覆盖", "发现项", "验证"):
        require(all((row["工厂"], row["产品线"]) == scope for row in data[name]), f"{name}中有超出审核厂线的记录")
    coverage = data["覆盖"]
    require(len({(row["过程"], row["班次"]) for row in coverage}) == len(coverage) == audit["计划覆盖数"], "缺少或重复班次覆盖记录")
    for row in coverage:
        require(has_fields(row, "过程", "班次", "结果"), "覆盖记录缺少过程、班次或结论")
        if row["结果"] == "已审核":
            require(has_fields(row, "原始证据"), "已审核范围缺少凭据")
        elif row["结果"] == "未覆盖":
            require(has_fields(row, "未覆盖原因", "补审责任人", "补审期限"), "未覆盖范围缺少原因或补审安排")
        else:
            raise ValueError("未知覆盖结果")

    findings = {row["编号"]: row for row in data["发现项"]}
    require(len(findings) == len(data["发现项"]), "发现项编号重复")
    if expected_findings is not None:
        require(set(findings) == set(expected_findings), "发现项与内审原记录不一致")
    for finding in findings.values():
        require(has_fields(finding, "编号", "等级", "要求", "现场事实", "状态"), "发现项缺少要求或事实")
        if finding["等级"] in NONCONFORMITY:
            require(has_fields(finding, "责任人", "期限"), "不符合项缺少责任人或期限")

    verifications = data["验证"]
    require(all(row["发现项"] in findings and has_fields(row, *HEADERS["验证"]) for row in verifications), "验证证据无法追到有效发现项")
    for number, finding in findings.items():
        if finding["等级"] not in NONCONFORMITY or finding["状态"] != "已关闭":
            continue
        require(has_fields(finding, "整改措施"), "已关闭不符合项缺少整改措施")
        require(finding["等级"] != "重大不符合" or has_fields(finding, "关联8D"), "重大不符合项缺少关联8D")
        proof = [row for row in verifications if row["发现项"] == number and row["结论"] == "通过"]
        count = finding["验证要求次数"]
        require(type(count) is int and count > 0 and len({row["样本编号"] for row in proof}) == len(proof) >= count,
                "通过的独立验证样本不足或重复")
        require(all(row["验证人"] != finding["责任人"] for row in proof), "整改责任人不能代替独立复核")
    if audit["状态"] == "已结案":
        require(has_fields(audit, "结案人", "结案日期") and all(row["结果"] == "已审核" for row in coverage), "结案签核或承诺覆盖不完整")
        require(all(row["状态"] == "已关闭" for row in findings.values() if row["等级"] in NONCONFORMITY), "必关项仍未关闭")
    else:
        require(audit["状态"] == "已签发待整改", "未知审核状态")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--audit-number", required=True)
    parser.add_argument("--finding", action="append", dest="expected_findings")
    parser.add_argument("--report-version", type=int)
    args = parser.parse_args()
    check_workbook(args.workbook, audit_number=args.audit_number, expected_findings=args.expected_findings,
                   report_version=args.report_version)
