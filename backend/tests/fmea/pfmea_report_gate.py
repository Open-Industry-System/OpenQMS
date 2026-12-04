"""PF-10/PF-18. Verify the saved Chinese Markdown result independently of the editor."""

import argparse
import re
from pathlib import Path

from dfmea_report_gate import check_bands, table_rows


def require(text, *patterns):
    for pattern in patterns:
        assert re.search(pattern, text), f"PFMEA 当前段缺少或写错 {pattern}：{text.splitlines()[0]}"


def check_pump(text, document_no, factory, product_line):
    header, *sections = re.split(r"(?m)^##\s+", text)
    require(header, re.escape(document_no), r"\bV1\b", "草稿", re.escape(factory), re.escape(product_line))

    def section(pattern):
        found = [part for part in sections if re.match(pattern, part.splitlines()[0])]
        assert len(found) == 1, f"结果文件应有一个 {pattern} 段落"
        return found[0]

    structure = section("过程结构")
    steps = table_rows(structure, {"工序", "名称", "功能要求"})
    assert [(row["工序"], row["名称"]) for row in steps] == [
        ("OP10", "来料准备"),
        ("OP20", "密封圈装配"),
        ("OP30", "气密检查"),
    ]
    require(steps[1]["功能要求"], "密封圈正确入槽", "装配后密封界面完整")
    require(structure, "人员.*装配手法", "设备.*导向工装", "材料.*密封圈批次", "环境.*工位清洁")
    require(structure, "产品特性.*密封圈装配到位.*SC", "过程特性.*导向套定位间隙")

    specifications = [
        (
            r"链\s*A\b",
            "设备.*导向套磨损",
            "换班点检",
            "OP30.*气密试验",
            [("初评", 8, 4, 5, "M", 160), ("验证后复评", 8, 2, 3, "L", 48)],
        ),
        (r"链\s*B\b", "人员.*返工.*受力不均", "返工.*标准作业", "返工.*复检", [("初评", 8, 2, 4, "L", 64)]),
    ]
    for label, cause, prevention, detection, expected in specifications:
        chain = section(label)
        require(
            chain,
            "失效模式.*OP20.*密封圈未完全入槽",
            "本厂.*线下返工.*5",
            "(发运至工厂|客户).*停线超过一个完整班次.*8",
            "终端用户.*失去泵的辅助功能.*6",
            f"失效起因.*{cause}",
            f"预防控制.*{prevention}",
            f"探测控制.*{detection}",
        )
        rows = table_rows(chain, {"评估", "S", "O", "D", "AP", "RPN"})
        ratings = [(r["评估"], int(r["S"]), int(r["O"]), int(r["D"]), r["AP"], int(r["RPN"])) for r in rows]
        assert sorted(ratings) == sorted(expected), f"{label} 的评分记录有误：{ratings}"

    require(
        section(r"链\s*A\b"),
        "林艳",
        "更换导向套",
        "PV-017",
        r"(目标|计划)[^，。；\n]*11\s*(?:月\s*|-|/)20",
        r"实际[^，。；\n]*11\s*(?:月\s*|-|/)19",
    )
    require(section(r"链\s*B\b"), "维持现行控制", "复评.*(未开展|不适用)")
    require(section("结果"), "剩余风险", "控制计划.*OP20.*密封圈装配到位", "控制计划.*到位", "企业风险等级.*待定")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("运行门禁测试需启用 Python 断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["pump", "bands", "no-bands"])
    parser.add_argument("file", type=Path)
    parser.add_argument("--document-no", default="PFMEA-PV42")
    parser.add_argument("--factory", default="苏州工厂")
    parser.add_argument("--product-line", default="泵阀线")
    args = parser.parse_args()
    report = args.file.read_text(encoding="utf-8-sig")
    if args.case == "pump":
        check_pump(report, args.document_no, args.factory, args.product_line)
    else:
        check_bands(report, configured=args.case == "bands")
