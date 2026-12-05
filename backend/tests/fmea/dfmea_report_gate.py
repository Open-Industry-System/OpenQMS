"""DF-10 / DF-18. Check a saved Markdown export independently of the editor."""

import argparse
import re
from pathlib import Path


def table_rows(text, required):
    """Read matching Markdown tables by column name, regardless of column order."""
    rows = []
    headers = None
    for line in text.splitlines():
        if not line.strip().startswith("|"):
            headers = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if required.issubset(cells):
            headers = cells
        elif headers and not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            assert len(cells) == len(headers), f"表格行的列数不符：{line}"
            rows.append(dict(zip(headers, cells, strict=True)))
    return rows


def contains(text, *patterns):
    for pattern in patterns:
        assert re.search(pattern, text), f"DFMEA 文件缺少或写错了 {pattern}"


def check_pump(text, document_no):
    # The sample layout is an adapter. The expectations concern the version,
    # each element's function and the values belonging to each failure chain.
    sections = re.split(r"(?m)^##\s+", text)
    header = sections[0]
    contains(header, re.escape(document_no), r"\bV1\b", "草稿")

    def section(label):
        matches = [part for part in sections[1:] if re.match(label, part.splitlines()[0])]
        assert len(matches) == 1, f"期望一处 {label}，实际 {len(matches)} 处"
        return matches[0]

    structure = table_rows(section("产品结构"), {"层级", "产品要素", "功能与要求"})
    assert [(row["层级"], row["产品要素"]) for row in structure] == [
        ("上一级", "泵体总成"),
        ("关注要素", "静密封组件"),
        ("下一级", "密封圈"),
    ], "产品结构层级或部件有误"
    for row, function in zip(structure, ["保持工作压力", "限制接口泄漏", "保持足够压缩量"], strict=True):
        contains(row["功能与要求"], function)

    chain_a, chain_b = section(r"链\s*A\b"), section(r"链\s*B\b")
    for chain, cause, pc, dc, scores in [
        (
            chain_a,
            "沟槽公差与密封圈截面下限叠加",
            "设计公差分析",
            "极限尺寸样件压力循环试验",
            [("初评", 8, 4, 5, "M", 160), ("验证后复评", 8, 2, 3, "L", 48)],
        ),
        (chain_b, "材料压缩永久变形过大", "选材规范", "热老化后的密封力保持试验", [("初评", 8, 2, 4, "L", 64)]),
    ]:
        for label, value in [
            ("FM", "静密封组件.*密封界面泄漏"),
            ("FE", "客户设备无法保持工作压力"),
            ("FC", cause),
            ("PC", pc),
            ("DC", dc),
        ]:
            contains(chain, rf"[（(]{label}[）)].*{value}")
        rows = table_rows(chain, {"评估", "S", "O", "D", "AP", "RPN"})
        actual = [(r["评估"], int(r["S"]), int(r["O"]), int(r["D"]), r["AP"], int(r["RPN"])) for r in rows]
        assert sorted(actual) == sorted(scores), f"{chain.splitlines()[0]} 评分有误：{actual}"

    contains(
        chain_a,
        "林妍",
        "收紧沟槽公差",
        "DV-017",
        r"(目标|计划)[^，。；\n]*11\s*(?:月\s*|-|/)20",
        r"实际[^，。；\n]*11\s*(?:月\s*|-|/)19",
    )
    contains(chain_b, "维持现行控制")
    contains(section("结果"), r"密封接口公差要求.*过程设计", r"企业风险等级.*待定")


def check_bands(text, configured):
    columns = {"S", "O", "D", "RPN", "AP", "企业风险等级"}
    rows = table_rows(text, columns)
    # DF-18 uses a test policy starting a second band at 72. No standard cutoff.
    expected = {
        (7, 5, 2): ("M", "第一档"),
        (9, 8, 1): ("H", "第二档"),
        (3, 8, 3): ("L", "第二档"),
        (5, 5, 3): ("L", "第二档"),
    }
    seen = []
    for row in rows:
        sod = tuple(int(row[key]) for key in ("S", "O", "D"))
        assert sod in expected, f"未预期的 S/O/D：{sod}"
        s, o, d = sod
        ap, band = expected[sod]
        assert int(row["RPN"]) == s * o * d, f"{sod} 的 RPN 乘积有误"
        assert row["AP"] == ap, f"{sod} 应按表得到 AP={ap}"
        assert row["企业风险等级"] == (band if configured else "待定"), f"{sod} 的企业分档有误"
        seen.append(sod)
    assert sorted(seen) == sorted(expected), f"需要四条独立的 DF-18 评分记录，实际为 {seen}"


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("运行门禁测试需启用 Python 断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["pump", "bands", "no-bands"])
    parser.add_argument("file", type=Path, help="从被测系统生成的 UTF-8 Markdown 文件")
    parser.add_argument("--document-no", default="DFMEA-PV42")
    args = parser.parse_args()
    report = args.file.read_text(encoding="utf-8-sig")
    if args.case == "pump":
        check_pump(report, args.document_no)
    else:
        check_bands(report, configured=args.case == "bands")
    print(f"通过 {args.case} · {args.file.name}")
