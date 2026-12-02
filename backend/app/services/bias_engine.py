"""Bias calculation engine — one-sample t-test against reference value."""

import math
from statistics import mean, stdev

from app.models.bias import BiasMeasurement, BiasResult, BiasStudy


def _two_tailed_probability(t: float, degrees_of_freedom: int) -> float:
    # Substituting t = sqrt(df) tan(angle) leaves the integral of cos(angle)^(df - 1).
    # Integrate numerator and normalizing denominator with the same reduction formula.
    angle = math.atan2(abs(t), math.sqrt(degrees_of_freedom))
    sine, cosine = math.sin(angle), math.cos(angle)
    exponent = degrees_of_freedom - 1
    if exponent % 2:
        integral, total, first_power = sine, 1.0, 3
    else:
        integral, total, first_power = angle, math.pi / 2, 2
    for power in range(first_power, exponent + 1, 2):
        factor = (power - 1) / power
        integral = factor * integral + sine * cosine ** (power - 1) / power
        total *= factor
    return max(0.0, 1.0 - integral / total)


def _critical_value_95(degrees_of_freedom: int) -> float:
    lower, upper = 0.0, 16.0
    for _ in range(45):
        midpoint = (lower + upper) / 2
        if _two_tailed_probability(midpoint, degrees_of_freedom) > 0.05:
            lower = midpoint
        else:
            upper = midpoint
    return (lower + upper) / 2


def compute_bias(study: BiasStudy, measurements: list[BiasMeasurement]) -> BiasResult:
    n = len(measurements)
    if n < max(2, study.sample_size or 0):
        raise ValueError("偏倚研究的读数不足，须先达到计划样本量。")
    values = [m.value for m in measurements]
    mean_val = mean(values)
    bias = mean_val - study.reference_value
    std_dev = stdev(values)
    if std_dev == 0:
        raise ValueError("偏倚研究读数无变差，无法估计置信区间。")
    se = std_dev / math.sqrt(n)
    t_stat = bias / se
    df = n - 1
    p_value = _two_tailed_probability(t_stat, df)
    t_crit = _critical_value_95(df)
    ci_lower = bias - t_crit * se
    ci_upper = bias + t_crit * se
    # Acceptance requires both a small relative bias and a non-significant t-test.
    ref = abs(study.reference_value)
    bias_percent = bias / ref * 100 if ref else None
    if bias_percent is None:
        conclusion = "数据不足"
    else:
        conclusion = "可接受" if abs(bias_percent) < 5 and p_value > 0.05 else "不可接受"
    return BiasResult(
        study_id=study.study_id,
        factory_id=study.factory_id,
        mean=mean_val,
        bias=bias,
        bias_percent=bias_percent,
        std_dev=std_dev,
        t_statistic=t_stat,
        p_value=p_value,
        lower_ci=ci_lower,
        upper_ci=ci_upper,
        conclusion=conclusion,
    )
