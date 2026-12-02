"""Attribute-study agreement and decision errors against known references."""

from collections import defaultdict
from itertools import combinations
from typing import Iterable

from app.models.attribute import AttributeMeasurement, AttributeResult, AttributeStudy

_ACCEPT = {"接受", "合格", "通过", "pass", "accept", "accepted", "1"}
_REJECT = {"拒绝", "不合格", "不通过", "fail", "reject", "rejected", "0"}


def _decision(value: str, *, reference: bool = False) -> bool | None:
    normalized = (value or "").strip().casefold()
    if reference and not normalized:
        return None
    if normalized in _ACCEPT:
        return True
    if normalized in _REJECT:
        return False
    raise ValueError("计数型研究判定必须是接受或拒绝。")


def _kappa(pairs: Iterable[tuple[bool, bool]]) -> float | None:
    total = agreement = first_accept = second_accept = 0
    for first, second in pairs:
        total += 1
        agreement += first == second
        first_accept += first
        second_accept += second
    if not total:
        return None
    expected_count = first_accept * second_accept + (total - first_accept) * (total - second_accept)
    denominator = total * total - expected_count
    if not denominator:
        return None
    return (agreement * total - expected_count) / denominator


def compute_attribute(study: AttributeStudy, measurements: list[AttributeMeasurement]) -> AttributeResult:
    if not measurements:
        raise ValueError("计数型研究没有读数。")

    decisions_by_cell: dict[tuple[str, str], dict[int, bool]] = defaultdict(dict)
    decisions_by_trial: dict[tuple[str, int], list[bool]] = defaultdict(list)
    standards: dict[str, bool] = {}
    observations: list[tuple[str, bool]] = []
    for reading in measurements:
        if not reading.appraiser_name.strip() or not reading.part_no.strip():
            raise ValueError("计数型研究须注明评价人和样件。")
        standard = _decision(reading.known_standard, reference=True)
        if standard is not None:
            if reading.part_no in standards and standards[reading.part_no] != standard:
                raise ValueError("同一样件的参考判定不一致。")
            standards[reading.part_no] = standard

        decision = _decision(reading.appraiser_decision)
        decisions = decisions_by_cell[reading.appraiser_name, reading.part_no]
        trial_no = reading.trial_no if reading.trial_no is not None else len(decisions) + 1
        if trial_no < 1 or trial_no in decisions:
            raise ValueError("同一评价人和样件的测量轮次无效或重复。")
        decisions[trial_no] = decision
        decisions_by_trial[reading.part_no, trial_no].append(decision)
        observations.append((reading.part_no, decision))

    known = [(standards[part], decision) for part, decision in observations if part in standards]
    accepted_reference = sum(standard for standard, _ in known)
    rejected_reference = len(known) - accepted_reference
    correct = sum(standard == decision for standard, decision in known)
    misses = sum(not standard and decision for standard, decision in known)
    false_alarms = sum(standard and not decision for standard, decision in known)
    effectiveness = 100 * correct / len(known) if known else None
    miss_rate = 100 * misses / rejected_reference if rejected_reference else None
    false_alarm_rate = 100 * false_alarms / accepted_reference if accepted_reference else None

    kappa_within = _kappa(
        pair for decisions in decisions_by_cell.values() for pair in combinations(decisions.values(), 2)
    )
    kappa_between = _kappa(pair for decisions in decisions_by_trial.values() for pair in combinations(decisions, 2))
    kappa_vs_standard = _kappa(known) if accepted_reference and rejected_reference else None

    if len(known) != len(observations) or miss_rate is None or false_alarm_rate is None:
        conclusion = "数据不足"
    elif effectiveness >= 90 and miss_rate <= 2 and false_alarm_rate <= 5:
        conclusion = "可接受"
    elif effectiveness >= 80:
        conclusion = "条件接受"
    else:
        conclusion = "不可接受"

    return AttributeResult(
        study_id=study.study_id,
        factory_id=study.factory_id,
        effectiveness=effectiveness,
        miss_rate=miss_rate,
        false_alarm_rate=false_alarm_rate,
        reference_accept_count=accepted_reference,
        reference_reject_count=rejected_reference,
        kappa_within=kappa_within,
        kappa_vs_standard=kappa_vs_standard,
        kappa_between=kappa_between,
        conclusion=conclusion,
    )
