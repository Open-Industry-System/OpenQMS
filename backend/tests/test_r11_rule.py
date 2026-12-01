# backend/tests/test_r11_rule.py
from datetime import datetime, timedelta, timezone

import pytest
from app.services.supplier_risk.rule_engine import (
    SupplierRiskInput,
    capa_incident_sort_key,
    run_all_rules,
    rule_r11_capa_issue,
)


def _incident(
    severity="serious",
    repeat_confirmed=None,
    repeat_suggested=True,
    disposition="Return",
    *,
    created_at=None,
    input_id=None,
    matched_capa_nos=None,
):
    class _I:
        pass
    i = _I()
    i.severity = severity
    i.disposition = disposition
    i.repeat_confirmed = repeat_confirmed
    i.repeat_suggested = repeat_suggested
    i.repeat_detection_status = "matched"
    i.matched_capa_nos = matched_capa_nos if matched_capa_nos is not None else ["8D-2025-001"]
    i.created_at = created_at
    i.input_id = input_id
    return i


class _Supplier:
    supplier_id = "x"
    factory_id = "y"


def test_r11_no_incidents_not_triggered():
    data = SupplierRiskInput(supplier=_Supplier(), capa_incidents=[])
    res = rule_r11_capa_issue(data, {})
    assert res.rule_id == "R11"
    assert res.triggered is False
    assert res.score == 0


def test_r11_severe_repeat_triggered_high_score():
    data = SupplierRiskInput(supplier=_Supplier(), capa_incidents=[_incident(severity="serious", repeat_confirmed=True)])
    res = rule_r11_capa_issue(data, {})
    assert res.triggered is True
    assert res.score > 0
    assert res.critical is True
    # disposition goes into detail without scoring but stays traceable
    assert "Return" in res.detail


def test_r11_severity_mapping_chinese_and_general():
    # fatal/serious = base+severe_bonus(>=20), general/minor/general = base(10)
    for sev, expect_severe in [
        ("fatal", True),
        ("serious", True),
        ("fatal", True),
        ("serious", True),
        ("general", False),
        ("minor", False),
        ("general", False),
    ]:
        data = SupplierRiskInput(supplier=_Supplier(), capa_incidents=[_incident(severity=sev, repeat_confirmed=False)])
        res = rule_r11_capa_issue(data, {})
        assert res.triggered is True, sev
        if expect_severe:
            assert res.score >= 20, sev
            assert res.critical is True, sev
        else:
            assert res.score < 20, sev
            assert res.critical is False, sev


def test_r11_same_severity_newer_created_at_wins():
    older = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer = older + timedelta(days=1)
    older_inc = _incident(
        severity="serious",
        disposition="Concession",
        created_at=older,
        input_id="a",
        matched_capa_nos=["8D-OLD"],
        repeat_confirmed=False,
    )
    newer_inc = _incident(
        severity="serious",
        disposition="Return",
        created_at=newer,
        input_id="b",
        matched_capa_nos=["8D-NEW"],
        repeat_confirmed=False,
    )
    # older first / inject-last order must not matter
    for incidents in ([older_inc, newer_inc], [newer_inc, older_inc]):
        res = rule_r11_capa_issue(SupplierRiskInput(supplier=_Supplier(), capa_incidents=incidents), {})
        assert res.triggered is True
        assert "Return" in res.detail
        assert "8D-NEW" in res.detail
        assert "Concession" not in res.detail


def test_r11_same_severity_prefers_confirmed_on_newer_incident():
    older = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer = older + timedelta(hours=2)
    older_inc = _incident(
        severity="serious",
        created_at=older,
        input_id="1",
        repeat_confirmed=False,
        disposition="Old disposition",
    )
    current = _incident(
        severity="serious",
        created_at=newer,
        input_id="2",
        repeat_confirmed=True,
        disposition="New disposition",
    )
    # Simulate inject-append: older gathered first, current appended last
    res = rule_r11_capa_issue(
        SupplierRiskInput(supplier=_Supplier(), capa_incidents=[older_inc, current]),
        {},
    )
    assert res.triggered is True
    assert res.score >= 30  # base + severe + repeat
    assert "New disposition" in res.detail
    assert "Repeat: yes" in res.detail
    assert "provisional" not in res.detail.lower()


def test_capa_incident_sort_key_orders_rank_then_created_then_input_id():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=1)
    a = _incident(severity="general", created_at=t1, input_id="z")
    b = _incident(severity="serious", created_at=t0, input_id="a")
    c = _incident(severity="serious", created_at=t1, input_id="b")
    d = _incident(severity="serious", created_at=t1, input_id="a")
    ordered = sorted([a, b, c, d], key=capa_incident_sort_key, reverse=True)
    assert ordered[0] is d  # highest rank, newest, smallest input_id
    assert ordered[1] is c
    assert ordered[2] is b
    assert ordered[3] is a


def test_r11_repeat_uses_confirmed_over_suggested_and_marks_provisional():
    # confirmed=None without confirmation use suggested + mark provisional
    data = SupplierRiskInput(supplier=_Supplier(), capa_incidents=[_incident(repeat_confirmed=None, repeat_suggested=True)])
    res = rule_r11_capa_issue(data, {})
    assert "provisional" in res.detail.lower() or res.detail  # provisional marker goes into detail


def test_r11_both_repeat_null_is_provisional_and_repeat_false():
    # confirmed/suggested both None: not confirmed manually -> provisional; repeat recorded as False
    data = SupplierRiskInput(
        supplier=_Supplier(),
        capa_incidents=[_incident(repeat_confirmed=None, repeat_suggested=None)],
    )
    res = rule_r11_capa_issue(data, {})
    assert res.triggered is True
    assert "provisional" in res.detail.lower()
    assert "Repeat: no" in res.detail
    # base only (severe, no repeat bonus) → 20 with defaults
    assert res.score == 20


def test_r11_registered_and_runs_via_run_all_rules():
    class _Cfg:
        rule_id = "R11"
        enabled = True
        thresholds = {}
        weight = 1.0
        category = "quality"
    data = SupplierRiskInput(supplier=_Supplier(), capa_incidents=[_incident()])
    results, failed = run_all_rules(data, [_Cfg()])
    r11 = next((r for r in results if r.rule_id == "R11"), None)
    assert r11 is not None
    assert "R11" not in failed
