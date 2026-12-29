"""Linearity calculation engine — linear regression of bias vs reference value."""


from collections import defaultdict
from math import fsum, isclose, isfinite, sqrt
from statistics import mean

from app.models.linearity import LinearityMeasurement, LinearityResult, LinearityStudy


def compute_linearity(study: LinearityStudy, measurements: list[LinearityMeasurement]) -> LinearityResult:
    n = len(measurements)
    if n < 2:
        raise ValueError("need at least 2 measurements for linearity study")

    x = [m.reference_value for m in measurements]
    y = [m.measured_value - m.reference_value for m in measurements]  # bias
    range_error = "参考值、测量值或公差超出线性研究可计算的数值范围，请检查数值及单位。"
    if not all(isfinite(value) for values in (x, y) for value in values):
        raise ValueError(range_error)
    if any(
        limit is not None and not isfinite(limit)
        for limit in (study.tolerance_lower, study.tolerance_upper)
    ):
        raise ValueError(range_error)
    lower, upper = min(x), max(x)
    reference_span = upper - lower
    if not isfinite(reference_span):
        raise ValueError(range_error)

    references: dict[float, list[float]] = defaultdict(list)
    for reference, bias in zip(x, y, strict=True):
        references[reference].append(bias)
    minimum_repeats = study.sample_size_per_reference or 1
    if len(references) < 2 or any(len(readings) < minimum_repeats for readings in references.values()):
        raise ValueError("每个参考点须具备计划要求的重复读数，并覆盖至少两个参考点。")

    x_mean, y_mean = mean(x), mean(y)
    x_offsets = [value - x_mean for value in x]
    y_offsets = [value - y_mean for value in y]
    x_scale = max(map(abs, x_offsets))
    y_scale = max(map(abs, y_offsets))
    if not isfinite(y_scale):
        raise ValueError(range_error)

    # Square only dimensionless offsets so changing units cannot overflow or
    # underflow the sum of squares. Constant bias retains zero R-squared.
    slope = r_squared = 0.0
    if y_scale:
        normalized_x = [offset / x_scale for offset in x_offsets]
        normalized_y = [offset / y_scale for offset in y_offsets]
        ss_xx = fsum(value * value for value in normalized_x)
        ss_yy = fsum(value * value for value in normalized_y)
        ss_xy = fsum(a * b for a, b in zip(normalized_x, normalized_y, strict=True))
        normalized_slope = ss_xy / ss_xx
        slope = (normalized_slope * y_scale) / x_scale
        r_squared = min(1.0, (ss_xy / sqrt(ss_xx * ss_yy)) ** 2)

    intercept = y_mean - slope * x_mean

    # Linearity = slope × process variation (use tolerance if available)
    tolerance = 0
    if study.tolerance_upper is not None and study.tolerance_lower is not None:
        tolerance = study.tolerance_upper - study.tolerance_lower
    if not isfinite(tolerance):
        raise ValueError(range_error)
    process_var = tolerance if tolerance > 0 else reference_span
    linearity = abs(slope) * process_var
    linearity_percent = abs(slope) * 100

    # Bias at lower and upper reference values
    bias_at_lower = y_mean + slope * (lower - x_mean)
    bias_at_upper = y_mean + slope * (upper - x_mean)
    if not all(isfinite(value) for value in (slope, intercept, linearity, linearity_percent, bias_at_lower, bias_at_upper)):
        raise ValueError(range_error)

    covers_range = (
        (study.tolerance_lower is None or lower <= study.tolerance_lower or isclose(lower, study.tolerance_lower))
        and (study.tolerance_upper is None or upper >= study.tolerance_upper or isclose(upper, study.tolerance_upper))
    )
    maximum_point_bias = max(abs(mean(readings)) for readings in references.values())
    if not covers_range:
        conclusion = "适用范围不足"
    elif linearity_percent < 5 and maximum_point_bias < 0.05 * process_var:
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
