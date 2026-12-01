"""DF-06/18. Compare actual scoring entry points to the reviewed DFMEA examples."""

import re
from itertools import product
from pathlib import Path

import pytest

from app.services.action_priority import calculate_ap
from app.state_machines.fmea_state import compute_ap, compute_rpn

FEATURE = (
    Path(__file__).resolve().parents[3]
    / "docs/user-stories/US-E2E-02-fmea-lifecycle/dfmea-human-gates.feature"
)


def score_range(cell):
    bounds = [int(value) for value in cell.split("-")]
    return range(bounds[0], bounds[-1] + 1)


@pytest.fixture(scope="module")
def handbook_ap():
    feature = FEATURE.read_text(encoding="utf-8")
    scenario = feature.split("Scenario Outline: DF-06 ", 1)[1].split("Scenario", 1)[0]
    matrix = {}
    for s_range, o_range, priorities in re.findall(
        r"\|\s*([\d-]+)\s*\|\s*([\d-]+)\s*\|\s*([HML]{4})\s*\|", scenario
    ):
        for s, o in product(score_range(s_range), score_range(o_range)):
            for detection_group, priority in zip(("1", "2-4", "5-6", "7-10"), priorities, strict=True):
                for d in score_range(detection_group):
                    assert (s, o, d) not in matrix, f"DF-06 重复的评分组合 {(s, o, d)}"
                    matrix[s, o, d] = priority
    assert matrix.keys() == set(product(range(1, 11), repeat=3))
    return matrix


@pytest.mark.parametrize("lookup", [calculate_ap, compute_ap], ids=["submission", "graph"])
def test_df06_all_handbook_priorities(lookup, handbook_ap):
    mismatches = []
    for scores, expected in handbook_ap.items():
        actual = lookup(*scores)
        if actual != expected:
            mismatches.append(f"{scores}: expected {expected}, got {actual}")
    assert not mismatches, "\n".join(mismatches)


def test_df18_rpn_is_product_for_every_rating_combination(handbook_ap):
    for s, o, d in handbook_ap:
        assert compute_rpn(s, o, d) == s * o * d, (s, o, d)


@pytest.mark.parametrize("scores, priority", [((9, 8, 1), "H"), ((3, 8, 3), "L")])
def test_df18_equal_rpn_can_have_different_priorities(scores, priority):
    assert compute_rpn(*scores) == 72
    assert calculate_ap(*scores) == compute_ap(*scores) == priority
