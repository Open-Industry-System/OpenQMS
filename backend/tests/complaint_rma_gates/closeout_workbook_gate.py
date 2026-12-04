"""CQ-18 readable evidence checker for a candidate XLSX closeout format.

Sheet and column names describe a test representation. The business checks
apply to equivalent export layouts with the same evidence.
"""

import argparse
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

SUMMARY = "结案"
UNITS = "影响产品"
REPLIES = "客户回复"
AUTHORIZATION = "退货授权"
RECEIPTS = "实收"
ANALYSIS = "分析和责任"
DISPOSITION = "处置"
ACTIONS = "关联整改"
HEADERS = {
    SUMMARY: (
        "单号", "类型", "状态", "客户编号", "客户地点", "工厂", "产品线", "料号", "版本", "制造批",
        "客诉单号", "RMA单号", "原始反馈", "反馈证据", "疑似数量", "确认不合格数",
        "最终回复版本", "客户确认要求", "客户确认凭证", "客户确认时间",
        "实收数量", "送检数量", "处置数量", "责任", "整改要求", "结案人", "结案时间", "结案依据",
    ),
    UNITS: ("序列号", "制造批", "判定", "确认依据", "发运单号"),
    REPLIES: ("版本", "类型", "回复内容", "交付状态", "实际收件方", "发出时间", "交付凭证"),
    AUTHORIZATION: ("RMA单号", "申请数量", "批准数量", "批准序列号", "批准人", "授权凭证"),
    RECEIPTS: ("序列号", "制造批", "实收时间", "签收人", "签收凭证", "收货范围", "异常依据"),
    ANALYSIS: ("序列号", "检验方法", "试验记录", "检验人员", "分析结论", "责任", "归责依据", "批准人", "批准时间"),
    DISPOSITION: ("序列号", "处置决定", "批准凭证", "执行人", "执行时间", "执行凭证"),
    ACTIONS: ("类型", "单号", "问题来源", "当时状态"),
}


def read_rows(sheet):
    headers, *records = sheet.values
    expected = HEADERS[sheet.title]
    assert len(headers) == len(set(headers)), f"{sheet.title}列名重复"
    assert set(expected) <= set(headers), f"{sheet.title}缺少字段"
    return [dict(zip(headers, row, strict=True)) for row in records if any(value is not None for value in row)]


def require(row, fields, label):
    for field in fields:
        assert row[field] is not None and str(row[field]).strip(), f"{label}缺少{field}"


def sequence(rows, key):
    values = [row[key] for row in rows]
    assert all(values) and len(set(values)) == len(values), f"{key}缺失或重复"
    return set(values)


def quantity(value):
    assert type(value) is int and value >= 0, "数量应为非负整数"
    return value


def instant(value):
    assert value is not None, "缺少时间"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    assert isinstance(value, datetime), "时间格式无效"
    return value if value.tzinfo else value.replace(tzinfo=ZoneInfo("Asia/Shanghai"))


def check_complaint(summary, units, replies, closed_at):
    if not summary["客诉单号"]:
        assert not units and not replies, "独立退货包含无关客诉信息"
        return set()
    require(summary, ("原始反馈", "反馈证据", "最终回复版本", "客户确认要求"), "结案")
    investigated = sequence(units, "序列号")
    confirmed = set()
    for unit in units:
        require(unit, ("制造批", "判定", "发运单号"), "影响产品")
        assert unit["制造批"] == summary["制造批"], "影响产品制造批错配"
        assert unit["判定"] in {"疑似", "确认不合格", "确认合格"}, "影响产品判定无效"
        if unit["判定"] == "确认不合格":
            require(unit, ("确认依据",), "影响产品")
            confirmed.add(unit["序列号"])
    assert quantity(summary["确认不合格数"]) == len(confirmed), "确认不合格数与逐件证据不符"
    quantity(summary["疑似数量"])
    versions = sequence(replies, "版本")
    assert versions == set(range(1, max(versions, default=0) + 1)), "缺少原始回复版本或版本断档"
    assert quantity(summary["最终回复版本"]) in versions, "缺少最终回复版本"
    for reply in replies:
        require(reply, ("类型", "回复内容", "交付状态"), "回复版本")
        assert reply["类型"] in {"接收确认", "初步回复", "最终答复"}, "回复类型无效"
        assert reply["交付状态"] in {"草稿", "已发出", "失败", "待核实"}, "交付状态无效"
        if reply["交付状态"] == "已发出":
            require(reply, ("实际收件方", "发出时间", "交付凭证"), "回复版本")
            assert instant(reply["发出时间"]) <= closed_at, "回复晚于结案"
    final, = [reply for reply in replies if reply["版本"] == summary["最终回复版本"]]
    assert (final["类型"], final["交付状态"]) == ("最终答复", "已发出"), "结案须引用已实际发出的最终答复"
    assert summary["客户确认要求"] in {"要求", "无需"}, "客户确认要求无效"
    if summary["客户确认要求"] == "要求":
        require(summary, ("客户确认凭证", "客户确认时间"), "结案")
        assert instant(final["发出时间"]) <= instant(summary["客户确认时间"]) <= closed_at, "客户确认时间与结案不符"
    return investigated


def check_return(summary, authorization, receipts, analyses, dispositions, investigated, closed_at):
    if not summary["RMA单号"]:
        assert not any((authorization, receipts, analyses, dispositions)), "客诉无实物退回却带有退货记录"
        return
    assert len(authorization) == 1, "缺少唯一退货授权"
    approved, = authorization
    require(approved, ("RMA单号", "批准人", "授权凭证"), "退货授权")
    assert approved["RMA单号"] == summary["RMA单号"], "退货授权关联错误"
    approved_qty = quantity(approved["批准数量"])
    assert approved_qty <= quantity(approved["申请数量"]), "授权数量超过申请"
    actual_serials = sequence(receipts, "序列号")
    in_scope = {receipt["序列号"] for receipt in receipts if receipt["收货范围"] == "授权范围"}
    if approved["批准序列号"]:
        approved_serials = {serial.strip() for serial in approved["批准序列号"].split(",")}
        assert len(approved_serials) == approved_qty and in_scope <= approved_serials, "授权范围实收序列号错配"
    assert len(in_scope) <= approved_qty, "授权范围实收超过授权数量"
    assert quantity(summary["实收数量"]) == len(actual_serials), "实收数量与签收凭证不符"
    if summary["客诉单号"]:
        assert in_scope <= investigated, "退货实收与客诉序列号错配"
    for receipt in receipts:
        require(receipt, ("制造批", "实收时间", "签收人", "签收凭证"), "退货实收")
        assert receipt["收货范围"] in {"授权范围", "异常收货"}, "缺少收货范围分类"
        if receipt["收货范围"] == "授权范围":
            assert receipt["制造批"] == summary["制造批"], "退货实收制造批错配"
        else:
            require(receipt, ("异常依据",), "异常收货")
        assert instant(receipt["实收时间"]) <= closed_at, "签收晚于结案"

    analyzed = sequence(analyses, "序列号")
    assert analyzed <= actual_serials and len(analyzed) == summary["送检数量"], "送检序列号与实收证据不符"
    for analysis in analyses:
        require(analysis, ("检验方法", "试验记录", "检验人员", "分析结论"), "分析记录")
        assert analysis["分析结论"] in {"已复现", "未发现故障", "数据不足"}, "分析结论无效"
        assert analysis["责任"] in {"待定", "自制", "供应商", "运输", "客户使用"}, "责任分类无效"
        assert analysis["责任"] == summary["责任"], "结案责任与分析记录不符"
        if analysis["责任"] != "待定":
            require(analysis, ("归责依据", "批准人", "批准时间"), "责任认定")
            assert instant(analysis["批准时间"]) <= closed_at, "责任批准晚于结案"
    disposed = sequence(dispositions, "序列号")
    assert disposed == actual_serials and len(disposed) == summary["处置数量"], "处置序列号与实收证据不符"
    for disposition in dispositions:
        require(disposition, ("处置决定", "批准凭证", "执行人", "执行时间", "执行凭证"), "实际处置")
        assert instant(disposition["执行时间"]) <= closed_at, "处置执行晚于结案"


def check_workbook(source, *, document_no, kind):
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        sheets = {}
        for name in HEADERS:
            assert name in workbook.sheetnames, f"缺少{name}工作表"
            sheets[name] = read_rows(workbook[name])
    finally:
        workbook.close()
    assert len(sheets[SUMMARY]) == 1, "需提供唯一正式结案记录"
    summary, = sheets[SUMMARY]
    assert (summary["单号"], summary["类型"], summary["状态"]) == (document_no, kind, "已关闭"), "结案单号、类型或状态不符"
    require(summary, ("客户编号", "客户地点", "工厂", "产品线", "料号", "版本", "制造批", "结案人", "结案时间", "结案依据"), "结案")
    owner_field = "客诉单号" if kind == "客诉" else "RMA单号"
    assert summary[owner_field] == document_no, "结案单与来源单关系不符"
    closed_at = instant(summary["结案时间"])
    investigated = check_complaint(summary, sheets[UNITS], sheets[REPLIES], closed_at)
    check_return(summary, sheets[AUTHORIZATION], sheets[RECEIPTS], sheets[ANALYSIS], sheets[DISPOSITION], investigated, closed_at)

    assert summary["整改要求"] in {"需要", "无需"}, "缺少适用的整改要求"
    actions = sheets[ACTIONS]
    assert summary["整改要求"] == "无需" or actions, "缺少适用整改关联"
    sequence(actions, "单号")
    for action in actions:
        require(action, ("类型", "问题来源", "当时状态"), "关联整改")
        assert action["类型"] in {"8D", "SCAR", "FMEA", "控制计划"}, "整改类型无效"
        assert action["问题来源"] in {summary["RMA单号"], summary["客诉单号"]}, "整改来源属于其他问题"
    return sheets


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--document", required=True)
    parser.add_argument("--kind", required=True, choices=("客诉", "RMA"))
    args = parser.parse_args()
    check_workbook(args.source, document_no=args.document, kind=args.kind)
