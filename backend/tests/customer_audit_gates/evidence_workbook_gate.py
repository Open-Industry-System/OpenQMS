"""Read a customer audit evidence workbook without OpenQMS or database access."""

import argparse
from collections import defaultdict

from openpyxl import load_workbook

HEADERS = {
    "审核": ("审核编号", "客户", "工厂", "产品线", "审核日期", "准则版本", "实际范围", "结论", "当前报告版本", "结案编号", "审批人", "结案日期"),
    "报告": ("版本", "文件", "客户结论", "实际范围"),
    "发现项": ("编号", "级别", "条款", "事实", "责任人", "期限", "整改措施", "验证结论", "状态", "当前证据版本"),
    "证据": ("发现项", "版本", "工厂", "产品线", "类型", "凭据"),
    "客户回复": ("发现项", "证据版本", "客户", "决定", "确认人", "日期", "凭据"),
    "关联": ("发现项", "类型", "编号", "版本", "状态"),
}
MANDATORY = {"重大不符合", "一般不符合"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def present(row, *keys):
    return all(row[key] is not None and str(row[key]).strip() for key in keys)


def read_rows(sheet, expected_headers):
    rows = sheet.values
    headers = next(rows, ())
    require(set(headers) == set(expected_headers) and len(headers) == len(expected_headers), f"{sheet.title}列不匹配")
    return [dict(zip(headers, row, strict=True)) for row in rows if any(value is not None for value in row)]


def check_workbook(source, *, audit_number, expected_findings=None):
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        require(set(HEADERS) <= set(workbook.sheetnames), "缺少审核证据工作表")
        data = {name: read_rows(workbook[name], columns) for name, columns in HEADERS.items()}
    finally:
        workbook.close()

    require(len(data["审核"]) == 1, "证据包应只包含所选审核")
    audit = data["审核"][0]
    require(audit["审核编号"] == audit_number, "审核编号不匹配")
    require(present(audit, *HEADERS["审核"]), "审核范围、结论或结案信息缺失")

    reports = data["报告"]
    report_versions = [row["版本"] for row in reports]
    latest = audit["当前报告版本"]
    require(type(latest) is int and latest >= 1, "当前报告版本无效")
    require(len(report_versions) == latest and set(report_versions) == set(range(1, latest + 1)), "报告版本历史不完整")
    for report in reports:
        require(present(report, *HEADERS["报告"]), "报告缺少文件、结论或范围")
    current = next(report for report in reports if report["版本"] == latest)
    require(current["实际范围"] == audit["实际范围"] and current["客户结论"] == audit["结论"], "结案信息与当前报告不一致")

    findings = {row["编号"]: row for row in data["发现项"]}
    require(len(findings) == len(data["发现项"]), "发现项编号重复")
    if expected_findings is not None:
        require(set(findings) == set(expected_findings), "导出发现项与审核记录不一致")
    for finding in findings.values():
        require(present(finding, "编号", "级别", "条款", "事实", "状态"), "发现项缺少条款或事实")

    evidence_by_version = defaultdict(set)
    for evidence in data["证据"]:
        require(evidence["发现项"] in findings and present(evidence, *HEADERS["证据"]), "证据无法追溯到发现项和版本")
        require((evidence["工厂"], evidence["产品线"]) == (audit["工厂"], audit["产品线"]), "证据工厂或产品线超出审核范围")
        evidence_by_version[evidence["发现项"], evidence["版本"]].add(evidence["类型"])

    accepted = set()
    for reply in data["客户回复"]:
        require(reply["客户"] == audit["客户"] and present(reply, "决定", "确认人", "日期", "凭据"), "客户回复缺少实际确认人或凭据")
        if reply["发现项"] is not None:
            key = (reply["发现项"], reply["证据版本"])
            require(key in evidence_by_version, "客户回复未对应到有效的发现项证据版本")
            if reply["决定"] == "确认整改完成":
                accepted.add(key)
        else:
            require(reply["决定"] in {"签收报告", "确认整场结案"}, "整场回复不能代替逐项确认")

    for finding in findings.values():
        if finding["级别"] in MANDATORY:
            key = (finding["编号"], finding["当前证据版本"])
            require(present(finding, *HEADERS["发现项"]) and finding["验证结论"] == "通过" and finding["状态"] == "已关闭", "必关项的整改、验证或关闭信息缺失")
            require({"整改执行", "有效性验证"} <= evidence_by_version[key], "当前版本缺少整改或有效性验证凭据")
            require(key in accepted, "客户尚未确认必关项的当前证据版本")

    for link in data["关联"]:
        require(link["发现项"] in findings and present(link, *HEADERS["关联"]), "关联记录无法追溯到发现项及正式版本")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--audit-number", required=True)
    parser.add_argument("--finding", action="append", dest="expected_findings")
    args = parser.parse_args()
    check_workbook(args.workbook, audit_number=args.audit_number, expected_findings=args.expected_findings)
