"""Read the IQC-16 inspection evidence independently of the product exporter.

The reference workbook describes one readable field layout. If the product uses
another export layout, map its fields to the same acceptance rules here.
"""

import argparse
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

REPORT = "检验报告"
ITEMS = "检验项目"
MEASUREMENTS = "样件实测"
EVENTS = "判定与处置"
DEVIATIONS = "让步授权"
KEY = "检验单号"
ITEM = "项目编号"
HEADERS = {
    REPORT: (KEY, "供应商编号", "制造地点", "接收工厂", "产品线", "采购行", "收货单", "制造批", "子批",
             "料号", "物料版本", "收货数量", "标准版本", "模板版本", "检验水平", "抽样状态", "样本量字码",
             "计划样本数", "实检样本数", "样本不合格件数", "整批不合格确认状态", "整批已确认不合格件数",
             "原判定", "当前判定", "原检验单号"),
    ITEMS: (KEY, ITEM, "项目名称", "检验类型", "方法", "单位", "规格下限", "规格上限", "样本数",
            "接收数 Ac", "拒收数 Re"),
    MEASUREMENTS: (KEY, ITEM, "样件编号", "来源收货单", "制造批", "记录编号", "实测值", "结果",
                   "量具", "校准证据", "校准有效期", "检验员", "检验时间"),
    EVENTS: (KEY, "处置编号", "事件", "制造批", "子批", "数量", "执行人", "时间", "依据", "单据或回执"),
    DEVIATIONS: (KEY, "授权编号", "客户", "客户授权要求", "客户授权文件", "制造批", "用途", "批准数量",
                 "已放行数量", "有效起始日", "有效截止日", "标识", "批准人"),
}


def _read_sheet(book, name):
    assert name in book.sheetnames, f"缺少工作表 {name}"
    rows = iter(book[name].values)
    header = next(rows, ())
    names = [field for field in header if field is not None]
    assert len(set(names)) == len(names), f"{name} 存在重复字段"
    missing = set(HEADERS[name]) - set(names)
    assert not missing, f"{name} 缺少字段 {', '.join(sorted(missing))}"
    return [dict(zip(header, row, strict=True)) for row in rows if any(value is not None for value in row)]


def _require(row, fields, label):
    for field in fields:
        value = row[field]
        assert value is not None and value != "", f"{label}缺少{field}"


def _whole(value, label):
    assert type(value) is int and value >= 0, f"{label}应为非负整数"
    return value


def _numeric(value, label):
    assert type(value) in {int, float}, f"{label}应为数值"
    return Decimal(str(value))


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    assert isinstance(value, str), "证据日期缺失"
    return date.fromisoformat(value[:10])


def _unique_index(rows, *fields):
    result = {tuple(row[field] for field in fields): row for row in rows}
    assert all(all(key for key in group) for group in result) and len(result) == len(rows), (
        f"缺少或重复 {', '.join(fields)}"
    )
    return result


def _item_results(summary, items, measurements):
    assert items and measurements, "缺少检验项目或样件原始记录"
    item_by_key = _unique_index(items, ITEM)
    _unique_index(measurements, "记录编号")
    all_samples = set()
    failed_samples = set()
    reject = False
    assert all((row[ITEM],) in item_by_key for row in measurements), "实测记录未关联到检验项目"
    for item in items:
        rows = [row for row in measurements if row[ITEM] == item[ITEM]]
        item_samples = set()
        item_failures = set()
        _require(item, ("项目名称", "检验类型", "方法"), "检验项目")
        assert item["检验类型"] in {"计数", "计量"}, "无效检验类型"
        for row in rows:
            _require(row, ("样件编号", "检验员", "检验时间"), "样件记录")
            assert (row["来源收货单"], row["制造批"]) == (summary["收货单"], summary["制造批"]), "样件来源与报告批次不一致"
            assert row["结果"] in {"合格", "不合格"}, "缺少样件判定"
            item_samples.add(row["样件编号"])
            if item["检验类型"] == "计量":
                _require(item, ("单位", "规格下限", "规格上限"), "计量项目")
                _require(row, ("量具", "校准证据", "校准有效期"), "计量记录")
                actual = _numeric(row["实测值"], "实测值")
                lower = _numeric(item["规格下限"], "规格下限")
                upper = _numeric(item["规格上限"], "规格上限")
                assert (row["结果"] == "合格") == (lower <= actual <= upper), "实测结果与正式规格不符"
                assert _day(row["检验时间"]) <= _day(row["校准有效期"]), "量具校准已过有效期"
            if row["结果"] == "不合格":
                item_failures.add(row["样件编号"])
        assert len(item_samples) == _whole(item["样本数"], "项目样本数"), "实测记录未覆盖项目样本数"
        all_samples |= item_samples
        failed_samples |= item_failures
        if item["检验类型"] == "计数":
            ac = _whole(item["接收数 Ac"], "接收数 Ac")
            re = _whole(item["拒收数 Re"], "拒收数 Re")
            assert ac < re <= len(item_samples), "接收数或拒收数超出样本范围"
            assert len(item_failures) <= ac or len(item_failures) >= re, "检验项目判定未完成"
            reject |= len(item_failures) >= re
        else:
            reject |= bool(item_failures)
    return len(all_samples), len(failed_samples), reject


def _event_totals(summary, events):
    _unique_index(events, "处置编号")
    judges = [row for row in events if row["事件"] == "正式判定"]
    assert len(judges) == 1, "缺少唯一的正式判定记录"
    judge, = judges
    assert judge["依据"] == summary["原判定"], "原判定与历史证据不符"
    for event in events:
        _require(event, ("事件", "执行人", "时间", "依据", "单据或回执"), "处置记录")
        assert (event["制造批"], event["子批"]) == (summary["制造批"], summary["子批"]), "处置批次不一致"
        _whole(event["数量"], "处置数量")
    releases = [row for row in events if row["事件"] in {"正式放行", "让步放行"}]
    assert sum(row["数量"] for row in releases) <= summary["收货数量"], "实际放行超过批次数量"
    if summary["当前判定"] == "拒收":
        assert sum(row["数量"] for row in releases) == 0, "拒收批次有未经批准的放行"
    return [row for row in releases if row["事件"] == "让步放行"]


def _check_deviation(summary, approvals, releases):
    if summary["当前判定"] != "让步接收":
        assert not releases and not approvals, "非让步检验单存在让步授权或放行"
        return
    assert summary["原判定"] == "拒收", "让步接收须保留原拒收"
    assert len(approvals) == 1, "缺少唯一的让步授权"
    approval, = approvals
    _require(approval, ("授权编号", "用途", "标识", "批准人"), "让步授权")
    assert approval["客户授权要求"] in {"需要", "不适用"}, "缺少客户授权适用性"
    if approval["客户授权要求"] == "需要":
        _require(approval, ("客户", "客户授权文件"), "让步授权")
    assert approval["制造批"] == summary["制造批"], "让步授权批次不一致"
    approved = _whole(approval["批准数量"], "批准数量")
    used = _whole(approval["已放行数量"], "已放行数量")
    assert used == sum(row["数量"] for row in releases) <= approved <= summary["收货数量"], "让步放行数量无法与授权对账"
    start = _day(approval["有效起始日"])
    end = _day(approval["有效截止日"])
    assert start <= end, "让步有效期前后倒置"
    assert all(start <= _day(row["时间"]) <= end for row in releases), "让步放行超出有效期"


def _check_report(summary, items, measurements, events, approvals):
    _require(summary, ("供应商编号", "制造地点", "接收工厂", "产品线", "采购行", "收货单", "制造批",
                       "料号", "物料版本", "标准版本", "模板版本", "检验水平", "抽样状态",
                       "原判定", "当前判定"), "检验报告")
    received = _whole(summary["收货数量"], "收货数量")
    planned = _whole(summary["计划样本数"], "计划样本数")
    inspected, rejected, any_failure = _item_results(summary, items, measurements)
    assert 0 < planned <= inspected <= received, "检验数量未覆盖计划或超过收货数量"
    assert inspected == summary["实检样本数"] and rejected == summary["样本不合格件数"], "样本统计无法复算"
    confirmation = summary["整批不合格确认状态"]
    if confirmation == "待确认":
        assert summary["整批已确认不合格件数"] is None, "不能把样本不合格写成整批确认值"
    else:
        assert confirmation == "已确认", "缺少整批不合格确认状态"
        quantity = _whole(summary["整批已确认不合格件数"], "整批已确认不合格件数")
        assert rejected <= quantity <= received, "整批确认值超出样本或收货范围"
        assert any(row["事件"] == "全数分选确认" and row["数量"] == quantity for row in events), "整批确认缺少依据"
    assert summary["原判定"] == ("拒收" if any_failure else "接收"), "原判定与检验项目结论不符"
    assert summary["当前判定"] in {"接收", "拒收", "让步接收"}, "当前判定无效"
    releases = _event_totals(summary, events)
    _check_deviation(summary, approvals, releases)


def _check_pv42(summary, items):
    expected = {
        "IQC-PV42-L1120": ("L1120", 500, 2, "待确认", None, "IQC-OR-PV42-V1", "拒收"),
        "IQC-PV42-L1120-R1": ("L1120", 498, 0, "待确认", None, "IQC-OR-PV42-V2", "接收"),
        "IQC-PV42-L1120-C": ("L1120-C", 500, 2, "已确认", 2, "IQC-OR-PV42-V1", "让步接收"),
    }
    recorded = (
        summary["制造批"], summary["收货数量"], summary["样本不合格件数"], summary["整批不合格确认状态"],
        summary["整批已确认不合格件数"], summary["模板版本"], summary["当前判定"],
    )
    assert summary[KEY] in expected and recorded == expected[summary[KEY]], "PV-42 批次、统计、历史版本或判定错误"
    assert (summary["料号"], summary["物料版本"], summary["计划样本数"]) == ("OR-PV42", "B", 80)
    appearance, = [row for row in items if row[ITEM] == "APPEARANCE"]
    size, = [row for row in items if row[ITEM] == "DIAMETER"]
    assert (appearance["接收数 Ac"], appearance["拒收数 Re"]) == (0, 1), "PV-42 外观需满足零缺陷接收"
    expected_limits = (19.95, 20.05) if summary[KEY].endswith("-R1") else (19.90, 20.10)
    assert (size["规格下限"], size["规格上限"]) == expected_limits, "历史尺寸限值与当时模板不一致"


def read_evidence(source):
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        return {
            name: [] if name == DEVIATIONS and name not in workbook.sheetnames else _read_sheet(workbook, name)
            for name in HEADERS
        }
    finally:
        workbook.close()


def check_workbook(path, *, inspection_no, pv42=False):
    sheets = read_evidence(path)
    summaries = _unique_index(sheets[REPORT], KEY)
    summary = summaries.get((inspection_no,))
    assert summary is not None, f"文件缺少检验单 {inspection_no}"
    for rows in sheets.values():
        assert all((row[KEY],) in summaries for row in rows), "存在未关联的检验证据"
    parent = summary["原检验单号"]
    if parent:
        assert parent != inspection_no, "复检关联到自身"
        original = summaries.get((parent,))
        assert original and original["原判定"] == "拒收", "复检缺少原拒收判定"
        assert original["制造批"] == summary["制造批"], "复检错关联制造批"

    items = [row for row in sheets[ITEMS] if row[KEY] == inspection_no]
    measurements = [row for row in sheets[MEASUREMENTS] if row[KEY] == inspection_no]
    events = [row for row in sheets[EVENTS] if row[KEY] == inspection_no]
    approvals = [row for row in sheets[DEVIATIONS] if row[KEY] == inspection_no]
    _check_report(summary, items, measurements, events, approvals)
    if pv42:
        _check_pv42(summary, items)


def check_historical_workbook(path, *, inspection_no, lot):
    evidence = read_evidence(path)
    matching = [row for row in evidence[REPORT] if row[KEY] == inspection_no]
    assert len(matching) == 1, "历史报告缺少唯一检验单"
    summary, = matching
    assert summary["制造批"] == lot, "历史报告缺少对应制造批"
    assert summary["原判定"] == "拒收", "历史报告缺少原拒收结论"
    events = [row for row in evidence[EVENTS] if row[KEY] == inspection_no and row["事件"] == "正式判定"]
    assert len(events) == 1 and events[0]["依据"] == "拒收", "历史报告缺少原判定记录"
    _require(events[0], ("执行人",), "历史判定")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--inspection", required=True)
    parser.add_argument("--legacy-lot", help="Validate available facts for a previously imported inspection")
    args = parser.parse_args()
    if args.legacy_lot:
        check_historical_workbook(args.workbook, inspection_no=args.inspection, lot=args.legacy_lot)
    else:
        check_workbook(args.workbook, inspection_no=args.inspection)
