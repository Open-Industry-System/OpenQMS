"""CP-11. Validate a separately opened Chinese Markdown control plan."""

import argparse
import re
from pathlib import Path


def check_plan(text: str, document_no: str, factory: str, pfmea: str, status: str) -> None:
    header, sep, body = text.partition("## 控制明细")
    assert sep, "缺少控制明细"
    for value in (document_no, "PV-42", "图纸 B", factory, status, pfmea):
        assert value in header, f"表头缺少 {value}"
    assert re.search(r"\bV1(?:\.0)?\b", header, re.I), "表头缺少版本"
    assert re.search(r"阶段.*(?:量产|生产)", header), "表头缺少生产阶段"

    columns = {
        "工序",
        "特性编号",
        "产品特性",
        "过程特性",
        "分类",
        "规格",
        "评价方法",
        "样本量",
        "频率",
        "控制方法",
        "反应计划",
    }
    keys = None
    rows = []
    for line in body.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if columns.issubset(cells):
            keys = cells
        elif keys and not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            assert len(cells) == len(keys), f"明细列数错误：{line}"
            rows.append(dict(zip(keys, cells, strict=True)))

    checks = {
        "SC-20": {
            "工序": "OP20",
            "产品特性": "密封圈装配到位",
            "过程特性": "",
            "分类": "SC",
            "规格": "整圈正确入槽",
            "评价方法": "到位检具",
            "样本量": r"^1\s*件$",
            "频率": "逐件|每件",
            "控制方法": "到位确认",
            "反应计划": "暂停装配.*通知班组长.*隔离.*受影响产品",
        },
        "PC-20": {
            "工序": "OP20",
            "产品特性": "",
            "过程特性": "导向套定位间隙",
            "规格": r"≤\s*0\.10\s*mm\b",
            "评价方法": "塞规",
            "样本量": r"^1\s*次$",
            "频率": "换班.*换工装",
            "控制方法": "工装点检",
            "反应计划": "停用工装.*调整.*质量复核.*恢复",
        },
    }
    for code, rules in checks.items():
        matching = [row for row in rows if row["特性编号"] == code]
        assert len(matching) == 1, f"{code} 应有一条独立的场景明细"
        for column, pattern in rules.items():
            value = matching[0][column]
            matched = re.search(pattern, value) if pattern else not value
            assert matched, f"{code} 的 {column} 缺失或写错：{value!r}"


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("运行门禁测试需启用 Python 断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--document-no", default="CP-PV42")
    parser.add_argument("--factory", default="苏州工厂")
    parser.add_argument("--pfmea", default="PFMEA-PV42 V1")
    parser.add_argument("--status", choices=["草稿", "已批准"], default="已批准")
    args = parser.parse_args()
    check_plan(args.file.read_text(encoding="utf-8-sig"), args.document_no, args.factory, args.pfmea, args.status)
