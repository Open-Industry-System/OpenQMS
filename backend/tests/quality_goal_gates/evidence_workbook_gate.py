"""Read a quality-goal evidence workbook without an OpenQMS connection."""

import argparse
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

HEADERS = {
    "目标": ("目标编号", "版本", "工厂", "产品线", "指标", "公式", "单位", "方向", "目标值", "生效月", "失效月", "责任人"),
    "实绩": ("目标编号", "周期", "版本", "工厂", "产品线", "截止时间", "生成时间", "分子", "分母", "实际值", "结果"),
    "来源": ("目标编号", "周期", "来源编号", "工厂", "产品线", "分子", "分母", "纳入", "说明"),
    "行动": ("目标编号", "周期", "行动编号", "工厂", "产品线", "责任人", "期限", "措施", "状态"),
    "历史": ("目标编号", "版本", "事件", "操作人", "时间", "依据"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def provided(row, *keys):
    return all(row[key] is not None and str(row[key]).strip() for key in keys)


def read_sheet(book, name, headers):
    rows = book[name].values
    actual = next(rows, ())
    require(len(actual) == len(headers) and set(actual) == set(headers), f"{name}的必要列不完整")
    return [dict(zip(actual, row, strict=True)) for row in rows if any(value is not None for value in row)]


def numeric(value):
    try:
        result = Decimal(str(value))
        require(result.is_finite(), "指标数据必须是有效数值")
        return result
    except InvalidOperation as exc:
        raise ValueError("指标数据必须是有效数值") from exc


def check_workbook(source, *, goal_number, period, allowed_lines=None):
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        require(set(HEADERS) <= set(workbook.sheetnames), "缺少目标、实绩、来源、行动或历史表")
        data = {name: read_sheet(workbook, name, headers) for name, headers in HEADERS.items()}
    finally:
        workbook.close()

    definitions = {(row["目标编号"], row["版本"]): row for row in data["目标"]}
    require(len(definitions) == len(data["目标"]), "目标版本重复")
    actuals = {(row["目标编号"], row["周期"]): row for row in data["实绩"]}
    require(len(actuals) == len(data["实绩"]), "同一目标周期重复")
    require((goal_number, period) in actuals, "缺少选定目标和周期的实绩")
    snapshots = {row["目标编号"]: row for row in data["实绩"]}
    require(all(row["周期"] == period for row in data["实绩"]), "证据包混入未选周期")

    for name in ("来源", "行动"):
        require(all((row["目标编号"], row["周期"]) in actuals for row in data[name]), f"{name}缺少对应的实绩")
    history = {(row["目标编号"], row["版本"]) for row in data["历史"] if row["事件"] == "目标批准"}
    require(all(provided(row, *HEADERS["历史"]) and (row["目标编号"], row["版本"]) in definitions
                for row in data["历史"]), "签核历史缺少人员、时间或匹配版本")
    exported_factory = actuals[(goal_number, period)]["工厂"]
    for key, definition in definitions.items():
        require(key in history, "缺少对应目标版本的签核")
        require(provided(definition, *[name for name in HEADERS["目标"] if name != "失效月"]), "目标定义缺少范围或口径")
        require(definition["工厂"] == exported_factory and key[0] in snapshots
                and definition["产品线"] == snapshots[key[0]]["产品线"], "目标定义混入未选范围")
        require(allowed_lines is None or definition["产品线"] in allowed_lines or definition["产品线"] == "工厂汇总",
                "目标定义混入未授权产品线")

    for key, result in actuals.items():
        definition = definitions.get((key[0], result["版本"]))
        require(definition is not None and definition["生效月"] <= period
                and (not definition["失效月"] or period < definition["失效月"]), "实绩引用了当期无效的目标版本")
        scope = result["工厂"], result["产品线"]
        require(scope == (definition["工厂"], definition["产品线"]), "实绩与目标的厂线不一致")
        require(isinstance(result["截止时间"], (date, datetime)) and isinstance(result["生成时间"], (date, datetime))
                and str(result["截止时间"]) <= str(result["生成时间"]), "截止时间或生成时间缺失或冲突")
        sources = [row for row in data["来源"] if (row["目标编号"], row["周期"]) == key]
        require(len({row["来源编号"] for row in sources}) == len(sources), "实绩来源重复计入")
        for row in sources:
            require(provided(row, "来源编号", "工厂", "产品线", "纳入", "说明"), "来源缺少标识或统计说明")
            require(row["工厂"] == scope[0] and (scope[1] == "工厂汇总" or row["产品线"] == scope[1])
                    and (allowed_lines is None or row["产品线"] in allowed_lines), "来源混入范围外厂线")
            require(row["纳入"] in {"是", "否"}, "来源未标明是否纳入")
        included = [row for row in sources if row["纳入"] == "是"]
        if result["结果"] in {"达标", "未达标"}:
            require(included and provided(result, "分子", "分母", "实际值"), "实绩缺少分子、分母或依据")
            numerator, denominator = (numeric(result[name]) for name in ("分子", "分母"))
            require(denominator > 0 and numerator >= 0, "实绩分子或分母非法")
            require((numerator, denominator) == tuple(sum(numeric(row[field]) for row in included)
                    for field in ("分子", "分母")), "来源分子分母与实绩不一致")
            factor = {"%": 100, "PPM": 1_000_000}.get(definition["单位"])
            require(factor is not None, "实绩公式的单位不可复核")
            value = numerator * factor / denominator
            require(abs(value - numeric(result["实际值"])) <= Decimal("0.000001"), "实绩无法按来源复算")
            limit = numeric(definition["目标值"])
            direction = definition["方向"]
            require(direction in {"≥", "≤"}, "目标比较方向非法")
            achieved = value >= limit if direction == "≥" else value <= limit
            require(result["结果"] == ("达标" if achieved else "未达标"), "达标判定与当期目标不一致")
        else:
            require(result["结果"] in {"数据待确认", "无业务量"} and result["实际值"] is None,
                    "待确认或无业务量被写成实际零值")
            if result["结果"] == "无业务量":
                require(result["分母"] == 0, "无业务量须有零分母依据")
        actions = [row for row in data["行动"] if (row["目标编号"], row["周期"]) == key]
        require(all((row["工厂"], row["产品线"]) == scope and provided(row, *HEADERS["行动"])
                    for row in actions), "行动缺少措施、责任、期限或匹配厂线")
        if result["结果"] == "未达标":
            require(len(actions) == 1, "未达标结果须有唯一跟进行动")
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook")
    parser.add_argument("--goal", required=True)
    parser.add_argument("--period", required=True)
    parser.add_argument("--line", action="append", dest="allowed_lines")
    arguments = parser.parse_args()
    check_workbook(arguments.workbook, goal_number=arguments.goal, period=arguments.period,
                   allowed_lines=arguments.allowed_lines)
