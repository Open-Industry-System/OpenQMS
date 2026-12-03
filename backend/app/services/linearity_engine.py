"""Linearity calculation engine — linear regression of bias vs reference value."""


from collections import defaultdict
from math import isclose

from app.models.linearity import LinearityMeasurement, LinearityResult, LinearityStudy


def compute_linearity(study: LinearityStudy, measurements: list[LinearityMeasurement]) -> LinearityResult:
    n = len(measurements)
    if n < 2:
        raise ValueError("need at least 2 measurements for linearity study")

    x = [m.reference_value for m in measurements]
    y = [m.measured_value - m.reference_value for m in measurements]  # bias
    references: dict[float, list[float]] = defaultdict(list)
    for reference, bias in zip(x, y, strict=True):
        references[reference].append(bias)
    minimum_repeats = study.sample_size_per_reference or 1
    if len(references) < 2 or any(len(readings) < minimum_repeats for readings in references.values()):
        raise ValueError("每个参考点须具备计划要求的重复读数，并覆盖至少两个参考点。")

    x_mean = sum(x) / n
    y_mean = sum(y) / n

    ss_xy = sum((xi - x_mean) * (yi - y_mean) for xi, yi in zip(x, y, strict=False))
    ss_xx = sum((xi - x_mean) ** 2 for xi in x)

    slope = ss_xy / ss_xx if ss_xx != 0 else 0
    intercept = y_mean - slope * x_mean

    # R-squared
    ss_yy = sum((yi - y_mean) ** 2 for yi in y)
    r_squared = (ss_xy ** 2) / (ss_xx * ss_yy) if ss_xx != 0 and ss_yy != 0 else 0

    # Linearity = slope × process variation (use tolerance if available)
    tolerance = 0
    if study.tolerance_upper is not None and study.tolerance_lower is not None:
        tolerance = study.tolerance_upper - study.tolerance_lower
    process_var = tolerance if tolerance > 0 else max(x) - min(x)
    linearity = abs(slope) * process_var
    linearity_percent = (linearity / process_var * 100) if process_var > 0 else None

    # Bias at lower and upper reference values
    bias_at_lower = slope * min(x) + intercept
    bias_at_upper = slope * max(x) + intercept

    lower, upper = min(x), max(x)
    covers_range = (
        (study.tolerance_lower is None or lower <= study.tolerance_lower or isclose(lower, study.tolerance_lower))
        and (study.tolerance_upper is None or upper >= study.tolerance_upper or isclose(upper, study.tolerance_upper))
    )
    maximum_point_bias = max(abs(sum(readings) / len(readings)) for readings in references.values())
    if not covers_range:
        conclusion = "适用范围不足"
    elif linearity_percent is not None and linearity_percent < 5 and maximum_point_bias < 0.05 * process_var:
        conclusion = "可接受"
    else:
        conclusion = "不可接受"

    return LinearityResult(
        study_id=study.study_id,
        factory_id=study.factory_id,
        slope=slope,
        intercept=intercept,
        r_squared=r_squared,
        linearity=linearity,
        linearity_percent=linearity_percent,
        bias_at_lower=bias_at_lower,
        bias_at_upper=bias_at_upper,
        conclusion=conclusion,
    )
