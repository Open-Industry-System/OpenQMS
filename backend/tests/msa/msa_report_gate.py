"""MSA-13. Verify a standalone Chinese Markdown bias study report."""

import argparse
import math
import re
import statistics
from decimal import Decimal
from pathlib import Path

READINGS = tuple(
    map(Decimal, ("0.051", "0.052", "0.053", "0.054", "0.055", "0.055", "0.056", "0.057", "0.058", "0.059"))
)


def require(text, pattern, field):
    assert re.search(pattern, text, re.M), f"缺少或写错 {field}"


def check_report(text, study_no, factory, gauge_no, draft=False):
    header, *sections = re.split(r"(?m)^##\s+", text)
    for name, value in {
        "研究编号": study_no,
        "工厂": factory,
        "工序": "OP20",
        "特性": "PC-20",
        "量具": gauge_no,
    }.items():
        require(header, rf"^{name}.*{re.escape(value)}", name)
    require(header, r"^版本.*\bV1\b", "报告版本")
    require(header, r"^单位.*\bmm\b", "单位 mm")
    require(header, r"^状态.*(待复核|待确认|草稿|进行中)" if draft else r"^状态.*已确认", "研究状态")
    require(header, r"^校准依据.*(待补|未提供|未关联)" if draft else r"^校准依据.*CAL-PV42-017", "校准依据")

    def section(label):
        matches = [part for part in sections if part.splitlines()[0] == label]
        assert len(matches) == 1, f"缺少或重复 {label}"
        return matches[0]

    design = section("研究方案")
    require(design, "偏倚", "研究方法")
    require(design, r"参考值.*0\.050(?:0)?\s*mm", "参考值")
    require(design, "适用范围.*OP20", "适用范围")
    require(design, "独立参考|参考依据|溯源", "参考值来源")

    raw = section("原始读数")
    values = re.findall(r"(?m)^\|\s*(\d+)\s*\|\s*(\d+\.\d+)\s*\|\s*$", raw)
    assert [(int(n), Decimal(value)) for n, value in values] == list(enumerate(READINGS, 1)), "原始读数或顺序有误"

    metrics = section("计算结果")
    require(metrics, r"均值.*0\.055(?:0)?\s*mm", "均值 0.055 mm")
    require(metrics, r"偏倚.*\+?0\.005(?:0)?\s*mm", "偏倚 +0.005 mm")
    interval = re.search(r"95%.*置信区间.*\[\s*(\d+\.\d+)\s*,\s*(\d+\.\d+)\s*\]", metrics)
    assert interval, "缺少 95% 置信区间"
    # Student t(9), two-sided 95% interval from the reference readings.
    margin = 2.2621571628 * statistics.stdev(map(float, READINGS)) / math.sqrt(len(READINGS))
    lower, upper = map(float, interval.groups())
    assert math.isclose(lower, 0.005 - margin, abs_tol=0.00005), "95% 置信区间下限有误"
    assert math.isclose(upper, 0.005 + margin, abs_tol=0.00005), "95% 置信区间上限有误"
    require(metrics, "图|分布", "测量结果图表或引用")

    decision = section("判定和复核")
    if draft:
        require(decision, "待复核|待确认", "待复核状态")
    else:
        require(decision, r"判定依据.*BIAS-R1", "判定规则版本")
        require(decision, "条件接受", "研究结论")
        require(decision, "仅限工装验证", "适用限制")
        require(decision, "更换工装.*复评", "复评条件")
        require(decision, "周敏", "确认人")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("运行门禁测试需启用 Python 断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--study-no", default="MSA-PV42")
    parser.add_argument("--factory", default="苏州工厂")
    parser.add_argument("--gauge-no", default="G-PV42-017")
    parser.add_argument("--draft", action="store_true")
    args = parser.parse_args()
    check_report(args.file.read_text(encoding="utf-8-sig"), args.study_no, args.factory, args.gauge_no, args.draft)
