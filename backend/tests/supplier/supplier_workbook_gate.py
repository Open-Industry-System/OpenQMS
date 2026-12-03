"""Inspect the standalone supplier Excel files used in SUP-15."""

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

SCOPE_COLUMNS = ("供应商编号", "制造地点", "收货工厂", "产品线", "物料", "物料版本")
APPROVED_COLUMNS = SCOPE_COLUMNS + ("状态", "生效日期", "有效期至", "批准单号", "审批人", "适用客户")
PERFORMANCE_COLUMNS = SCOPE_COLUMNS + (
    "评价周期", "数据状态", "数据来源", "PPM 定义", "交付准时率定义", "规则版本", "收货件数", "确认不合格件数",
    "PPM", "到期交付行", "准时交付行", "交付准时率", "质量得分", "交付得分", "服务得分", "总分", "评级", "后续行动",
)
DETAIL_COLUMNS = {
    "收货明细": ("收货单", "来料批次", "收货件数", "确认不合格件数", "检验依据"),
    "交付明细": ("计划行", "到期时间", "足量收货时间", "计划状态"),
    "扣分明细": ("事件编号", "类别", "责任状态", "本次扣分"),
}


def _rows(book, sheet: str, required: tuple[str, ...]) -> list[dict]:
    assert sheet in book.sheetnames, f"缺少工作表 {sheet}"
    headers, *rows = book[sheet].values
    assert set(required) <= set(headers), f"{sheet} 缺少列及口径 {', '.join(name for name in required if name not in headers)}"
    return [dict(zip(headers, row, strict=True)) for row in rows if any(value is not None for value in row)]


def _expect_values(row: dict, expected: dict) -> None:
    for name, value in expected.items():
        assert row[name] == value, f"{name}应为 {value}，实际 {row[name]}"


def _check_pv42_performance(row: dict, details: dict[str, list[dict]]) -> None:
    if row["数据状态"] == "待评价":
        assert row["总分"] is None and row["评级"] is None, "待评价记录应保留空总分和评级"
        return
    _expect_values(row, {"评价周期": "2026-10", "数据状态": "完整", "规则版本": "SUP-PV42-R1"})
    assert all(row[name] for name in ("数据来源", "PPM 定义", "交付准时率定义", "后续行动")), "缺少指标依据或行动"

    receipts = details["收货明细"]
    assert {record["收货单"] for record in receipts} == {"GR-01", "GR-02"}, "收货明细不完整"
    assert len(receipts) == 2 and all(record["检验依据"] for record in receipts), "收货记录重复或缺检验依据"
    received = sum(record["收货件数"] for record in receipts)
    defects = sum(record["确认不合格件数"] for record in receipts)
    assert (received, defects) == (1500, 5), "收货或确认不合格件数错误"
    _expect_values(row, {"收货件数": received, "确认不合格件数": defects, "PPM": round(defects / received * 1_000_000, 2)})

    deliveries = details["交付明细"]
    assert sorted(entry["计划行"] for entry in deliveries) == [f"DL-{index:02d}" for index in range(1, 6)], "交付计划行不完整"
    due = [entry for entry in deliveries if entry["计划状态"] == "有效"]
    on_time = sum(
        bool(entry["足量收货时间"])
        and datetime.fromisoformat(entry["足量收货时间"]) <= datetime.fromisoformat(entry["到期时间"])
        for entry in due
    )
    assert (len(due), on_time) == (4, 2), "到期行或准时行明细错误"
    _expect_values(row, {"到期交付行": len(due), "准时交付行": on_time, "交付准时率": f"{on_time / len(due):.2%}"})

    events = details["扣分明细"]
    identities = {(event["事件编号"], event["类别"]) for event in events}
    assert len(identities) == len(events), "同一类别重复扣分"
    assert identities == {("CAPA-OR-01", "CAPA"), ("AUDIT-OR-01", "审核发现"), ("STOP-OR-01", "客户中断")}, "扣分事件依据错误"
    assert all(event["责任状态"] == "已确认" for event in events), "扣分事件有待确认责任"
    assert sorted(event["本次扣分"] for event in events) == [2, 3, 5], "扣分明细错误"
    _expect_values(row, {"质量得分": 90, "交付得分": 50, "服务得分": 100})
    score = (row["质量得分"] * 35 + row["交付得分"] * 30 + row["服务得分"] * 15) / 100
    score -= sum(event["本次扣分"] for event in events)
    _expect_values(row, {"总分": score, "评级": "C"})


def check_workbook(path: Path, *, kind: str, supplier: str, schema_only: bool = False, expected: dict | None = None) -> None:
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if kind == "approved":
            rows = _rows(book, "供应商", APPROVED_COLUMNS)
            detail = {}
        else:
            rows = _rows(book, "供应商质量排名", PERFORMANCE_COLUMNS)
            detail = {sheet: _rows(book, sheet, required) for sheet, required in DETAIL_COLUMNS.items()}
        if schema_only and expected is None and kind == "performance":
            # A ranking can omit a supplier without an applicable evaluation.
            return
        selected = [row for row in rows if row["供应商编号"] == supplier]
        assert selected, f"文件缺少 {supplier} 的记录"
        if expected is not None:
            row, = selected
            _expect_values(row, expected["rows"])
            for sheet, values in expected.get("detail", {}).items():
                scoped = [entry for entry in detail[sheet] if entry.get("供应商编号") == supplier]
                assert any(all(entry.get(key) == value for key, value in values.items()) for entry in scoped), (
                    f"{sheet} 找不到可核对的 {supplier} 来源记录：{scoped}"
                )
            return
        if schema_only:
            return
        row, = selected
        _expect_values(row, {
            "制造地点": "苏州制造点", "收货工厂": "苏州工厂", "产品线": "泵阀线", "物料": "OR-PV42", "物料版本": "B"
        })
        if kind == "approved":
            _expect_values(row, {"适用客户": "客户 A", "状态": "已批准", "批准单号": "SUP-PV42-APP-01", "审批人": "周敏"})
            assert date.fromisoformat(row["生效日期"]) <= date(2026, 10, 31) <= date.fromisoformat(row["有效期至"]), "供货批准已失效"
        else:
            _check_pv42_performance(row, detail)
    finally:
        book.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--kind", choices=("approved", "performance"), required=True)
    parser.add_argument("--supplier", required=True)
    parser.add_argument("--schema-only", action="store_true")
    parser.add_argument("--expected-json", type=json.loads)
    args = parser.parse_args()
    check_workbook(args.workbook, kind=args.kind, supplier=args.supplier, schema_only=args.schema_only, expected=args.expected_json)
