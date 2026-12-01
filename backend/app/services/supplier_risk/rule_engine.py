"""Pure-function rule engine for supplier risk evaluation.

Each rule receives a SupplierRiskInput dataclass and a thresholds dict,
and returns a RuleResult. No DB access, no side effects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

# ── Data structures ──────────────────────────────────────────────────


@dataclass
class SupplierRiskInput:
    supplier: Any
    inspections: list[Any] = field(default_factory=list)
    scars: list[Any] = field(default_factory=list)
    evaluations: list[Any] = field(default_factory=list)
    certifications: list[Any] = field(default_factory=list)
    capa_incidents: list[Any] = field(default_factory=list)  # 01.6


@dataclass
class RuleResult:
    rule_id: str
    triggered: bool
    score: float  # 0-100, 0 when not triggered
    detail: str
    category: str  # "quality" | "delivery" | "compliance"
    critical: bool = False


# ── Helper ───────────────────────────────────────────────────────────


def _in_window(d: date | None, window_days: int, ref: date | None = None) -> bool:
    """Return True if *d* falls within [ref - window_days, ref]."""
    if d is None:
        return False
    ref = ref or date.today()
    return (ref - d).days <= window_days


# ── R01  PPMexceeded ────────────────────────────────────────────────────


def rule_r01_ppm(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    ppm_limit: int = thresholds.get("ppm_limit", 1000)
    window_days: int = thresholds.get("window_days", 90)

    today = date.today()
    total_lot = 0
    total_defect = 0

    for insp in data.inspections:
        if not _in_window(insp.inspection_date, window_days, today):
            continue
        lot = insp.lot_qty
        if lot is None or lot == 0:
            continue
        total_lot += lot
        if insp.inspection_result == "rejected":
            total_defect += insp.defect_qty

    ppm = (total_defect / total_lot * 1_000_000) if total_lot > 0 else 0

    if ppm > ppm_limit:
        score = min(ppm / ppm_limit * 50, 100)
        return RuleResult(
            rule_id="R01",
            triggered=True,
            score=round(score, 2),
            detail=f"PPM {ppm:.0f} exceeds limit {ppm_limit}",
            category="quality",
        )
    return RuleResult(rule_id="R01", triggered=False, score=0,
                      detail=f"PPM {ppm:.0f} within limit {ppm_limit}", category="quality")


# ── R02  lot acceptance rate declining ──────────────────────────────────────────────


def rule_r02_acceptance_rate_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    acceptance_rate_min: float = thresholds.get("acceptance_rate_min", 0.9)
    decline_ratio: float = thresholds.get("decline_ratio", 0.1)
    window_days: int = thresholds.get("window_days", 90)
    compare_window_days: int = thresholds.get("compare_window_days", 180)

    today = date.today()
    judged_statuses = {"judged", "closed"}

    def _rate(start_ago: int, end_ago: int) -> float | None:
        """Acceptance rate in period [today - start_ago, today - end_ago)."""
        total = accepted = 0
        for insp in data.inspections:
            if insp.status not in judged_statuses or insp.inspection_date is None:
                continue
            days_ago = (today - insp.inspection_date).days
            if end_ago <= days_ago < start_ago:
                total += 1
                if insp.inspection_result == "accepted":
                    accepted += 1
        return accepted / total if total > 0 else None

    current_rate = _rate(window_days, 0)
    previous_rate = _rate(compare_window_days, window_days)

    scores = []
    details = []

    if current_rate is not None and current_rate < acceptance_rate_min:
        s = (1 - current_rate / acceptance_rate_min) * 100
        scores.append(s)
        details.append(f"current acceptance rate {current_rate:.2%} below the lower limit {acceptance_rate_min:.2%}")

    if current_rate is not None and previous_rate is not None and previous_rate > 0:
        decline = (previous_rate - current_rate) / previous_rate
        if decline > decline_ratio:
            s = decline * 100
            scores.append(s)
            details.append(f"Acceptance rate dropped {decline:.2%}, above the threshold {decline_ratio:.2%}")

    if scores:
        score = round(min(max(scores), 100), 2)
        return RuleResult(rule_id="R02", triggered=True, score=score,
                          detail="; ".join(details), category="quality")
    return RuleResult(rule_id="R02", triggered=False, score=0,
                      detail="Batch acceptance rate normal", category="quality")


# ── R03  consecutive rejections ────────────────────────────────────────────────────


def rule_r03_consecutive_rejection(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    consecutive_batches: int = thresholds.get("consecutive_batches", 3)
    batch_limit: int = thresholds.get("batch_limit", 10)

    eligible = [
        insp for insp in data.inspections
        if insp.status in ("judged", "closed") and insp.inspection_date is not None
    ]
    eligible.sort(key=lambda x: x.inspection_date, reverse=True)
    eligible = eligible[:batch_limit]

    consecutive = 0
    for insp in eligible:
        if insp.inspection_result == "rejected":
            consecutive += 1
        else:
            break

    if consecutive >= consecutive_batches:
        score = min(consecutive / consecutive_batches * 60, 100)
        return RuleResult(
            rule_id="R03", triggered=True, score=round(score, 2),
            detail=f"{consecutive} consecutive lots rejected, threshold {consecutive_batches} exceeded",
            category="quality",
        )
    return RuleResult(rule_id="R03", triggered=False, score=0,
                      detail=f"{consecutive} consecutive lots rejected, threshold not exceeded", category="quality")


# ── R04  SCARoverdue and open ──────────────────────────────────────────────


def rule_r04_scar_overdue(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    open_days_limit: int = thresholds.get("open_days_limit", 30)

    today = date.today()
    max_overdue = 0

    for scar in data.scars:
        if scar.status == "closed" or scar.issued_date is None:
            continue
        overdue = (today - scar.issued_date).days - open_days_limit
        if overdue > max_overdue:
            max_overdue = overdue

    if max_overdue > 0:
        score = min(max_overdue / open_days_limit * 50, 100)
        return RuleResult(
            rule_id="R04", triggered=True, score=round(score, 2),
            detail=f"SCAR overdue by up to {max_overdue} days (limit {open_days_limit} days)",
            category="quality",
        )
    return RuleResult(rule_id="R04", triggered=False, score=0,
                      detail="No overdue open SCAR", category="quality")


# ── R05  SCARfrequent ────────────────────────────────────────────────────


def rule_r05_scar_frequent(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    scar_count_limit: int = thresholds.get("scar_count_limit", 3)
    window_days: int = thresholds.get("window_days", 90)

    today = date.today()
    count = sum(1 for scar in data.scars
                if scar.issued_date is not None and _in_window(scar.issued_date, window_days, today))

    if count > scar_count_limit:
        score = min(count / scar_count_limit * 50, 100)
        return RuleResult(
            rule_id="R05", triggered=True, score=round(score, 2),
            detail=f"{count} SCAR in window, limit {scar_count_limit} exceeded",
            category="quality",
        )
    return RuleResult(rule_id="R05", triggered=False, score=0,
                      detail=f"{count} SCAR in window, limit not exceeded", category="quality")


# ── R06  on-time delivery rate declining ──────────────────────────────────────────────


def rule_r06_delivery_score_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    delivery_score_min: float = thresholds.get("delivery_score_min", 70)
    decline_ratio: float = thresholds.get("decline_ratio", 0.15)

    evals = data.evaluations  # already sorted by created_at desc
    if not evals:
        return RuleResult(rule_id="R06", triggered=False, score=0,
                          detail="No evaluation data", category="delivery")

    latest = evals[0]
    scores = []
    details = []

    if latest.delivery_score < delivery_score_min:
        s = (1 - latest.delivery_score / delivery_score_min) * 100
        scores.append(s)
        details.append(f"delivery score {latest.delivery_score:.1f} below the lower limit {delivery_score_min}")

    if len(evals) >= 2:
        prev = evals[1]
        if prev.delivery_score > 0:
            decline = (prev.delivery_score - latest.delivery_score) / prev.delivery_score
            if decline > decline_ratio:
                s = decline * 100
                scores.append(s)
                details.append(f"Delivery score dropped {decline:.2%}, above the threshold {decline_ratio:.2%}")

    if scores:
        score = round(min(max(scores), 100), 2)
        return RuleResult(rule_id="R06", triggered=True, score=score,
                          detail="; ".join(details), category="delivery")
    return RuleResult(rule_id="R06", triggered=False, score=0,
                      detail="On-time delivery normal", category="delivery")


# ── R07  rating downgrade ────────────────────────────────────────────────────


def rule_r07_grade_downgrade(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    from_grades: list[str] = thresholds.get("from_grades", ["A", "B"])
    to_grades: list[str] = thresholds.get("to_grades", ["C", "D"])

    evals = data.evaluations
    if len(evals) < 2:
        return RuleResult(rule_id="R07", triggered=False, score=0,
                          detail="Insufficient evaluation data to compare", category="delivery")

    prev, latest = evals[1], evals[0]
    if prev.grade in from_grades and latest.grade in to_grades:
        return RuleResult(
            rule_id="R07", triggered=True, score=80,
            detail=f"Grade downgraded from {prev.grade} to {latest.grade}",
            category="delivery",
        )
    return RuleResult(rule_id="R07", triggered=False, score=0,
                      detail=f"Grade {latest.grade}, no downgrade", category="delivery")


# ── R08  certificate expiring soon ────────────────────────────────────────────────


def rule_r08_cert_expiry(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    warning_days: list[int] = thresholds.get("warning_days", [90, 60, 30])

    today = date.today()
    max_score = 0
    nearest_days = None

    for cert in data.certifications:
        if cert.expiry_date is None:
            continue
        days_left = (cert.expiry_date - today).days
        if days_left < 0:
            # Already expired — treat as most urgent
            cert_score = 100
        elif days_left < warning_days[2]:  # <30
            cert_score = 100
        elif days_left < warning_days[1]:  # 30-60
            cert_score = 60
        elif days_left < warning_days[0]:  # 60-90
            cert_score = 30
        else:
            cert_score = 0

        if cert_score > max_score:
            max_score = cert_score
            nearest_days = days_left

    if max_score > 0:
        detail = f"Nearest certificate expires in {nearest_days} days" if nearest_days is not None else "Certificate expired"
        return RuleResult(rule_id="R08", triggered=True, score=max_score,
                          detail=detail, category="compliance")
    return RuleResult(rule_id="R08", triggered=False, score=0,
                      detail="No certificates about to expire", category="compliance")


# ── R09  evaluation score declining ────────────────────────────────────────────────


def rule_r09_score_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    score_decline_limit: float = thresholds.get("score_decline_limit", 15)

    evals = data.evaluations
    if len(evals) < 2:
        return RuleResult(rule_id="R09", triggered=False, score=0,
                          detail="Insufficient evaluation data to compare", category="compliance")

    prev, latest = evals[1], evals[0]
    decline = prev.total_score - latest.total_score

    if decline > score_decline_limit:
        score = min(decline / score_decline_limit * 50, 100)
        return RuleResult(
            rule_id="R09", triggered=True, score=round(score, 2),
            detail=f"Evaluation score dropped by {decline:.1f}, threshold {score_decline_limit} exceeded",
            category="compliance",
        )
    return RuleResult(rule_id="R09", triggered=False, score=0,
                      detail="Evaluation score stable", category="compliance")


# ── R10  safety defect detection ────────────────────────────────────────────────


def rule_r10_safety_defect(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    keywords: list[str] = thresholds.get("keywords", ["safety", "Sicherheit", "sicherheitsrelevant"])

    for insp in data.inspections:
        desc = insp.defect_description
        if desc is None:
            continue
        desc_lower = desc.lower()
        for kw in keywords:
            if kw.lower() in desc_lower:
                return RuleResult(
                    rule_id="R10", triggered=True, score=100,
                    detail=f"Safety defect keyword \"{kw}\" detected",
                    category="compliance", critical=True,
                )

    return RuleResult(rule_id="R10", triggered=False, score=0,
                      detail="No safety defects detected", category="compliance", critical=False)


# ── R11  CAPA incoming defect impact (severity + repeat score; disposition only for traceability)──

_SEVERITY_RANK = {
    "fatal": 4, "serious": 3, "general": 2, "minor": 1,
    "critical": 4, "major": 3,
}

_CREATED_AT_MIN = datetime.min.replace(tzinfo=timezone.utc)


def capa_incident_sort_key(i) -> tuple:
    """Deterministic CAPA incident ranking for R11 / inject re-sort.

    Higher rank first, then newer created_at, then smaller input_id.
    Use with ``max(..., key=capa_incident_sort_key)`` or
    ``sorted(..., key=capa_incident_sort_key, reverse=True)``.
    """
    rank = _SEVERITY_RANK.get(getattr(i, "severity", ""), 2)
    created = getattr(i, "created_at", None)
    if created is None:
        created_key = _CREATED_AT_MIN
    elif created.tzinfo is None:
        created_key = created.replace(tzinfo=timezone.utc)
    else:
        created_key = created
    iid = getattr(i, "input_id", None)
    # Invert input_id so max()/reverse sorted prefer smaller ids among ties.
    iid_str = str(iid) if iid is not None else ""
    return (rank, created_key, tuple(-ord(c) for c in iid_str))


def rule_r11_capa_issue(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    base_score: int = thresholds.get("base_score", 10)
    severe_bonus: int = thresholds.get("severe_bonus", 10)
    repeat_bonus: int = thresholds.get("repeat_bonus", 10)

    incidents = data.capa_incidents
    if not incidents:
        return RuleResult(rule_id="R11", triggered=False, score=0,
                          detail="No CAPA incoming defect input", category="quality", critical=False)

    # highest severity; on ties the newer created_at, then the smaller input_id (independent of caller order)
    top = max(incidents, key=capa_incident_sort_key)
    rank = _SEVERITY_RANK.get(getattr(top, "severity", ""), 2)

    repeat_confirmed = getattr(top, "repeat_confirmed", None)
    repeat_suggested = getattr(top, "repeat_suggested", None)
    if repeat_confirmed is not None:
        repeat = bool(repeat_confirmed)
        provisional = False
    else:
        # All inputs not yet human-confirmed are provisional (even if suggested is None).
        repeat = bool(repeat_suggested) if repeat_suggested is not None else False
        provisional = True

    # Design §5.5: fatal/serious -> high score, general -> medium, minor -> low.
    # base_score is the mid (general) tier; severe adds a bonus; minor is half base.
    if rank >= 3:  # fatal/serious
        score = float(base_score) + float(severe_bonus)
        critical = True
    elif rank <= 1:  # minor
        score = float(base_score) * 0.5
        critical = False
    else:  # general
        score = float(base_score)
        critical = False
    if repeat:
        score += float(repeat_bonus)
    score = min(score, 100.0)

    disp = getattr(top, "disposition", "") or ""
    matched = getattr(top, "matched_capa_nos", []) or []
    detail_parts = [f"Severity: {top.severity}", f"Disposition: {disp}"]
    if matched:
        detail_parts.append(f"Linked history: {', '.join(matched)}")
    detail_parts.append(f"Repeat: {'yes' if repeat else 'no'}" + (" (to be confirmed, provisional)" if provisional else ""))
    # Design: error-status historical inputs remain incidents but mark prior failure.
    if getattr(top, "status", None) == "error":
        detail_parts.append("Failed before")
    return RuleResult(rule_id="R11", triggered=True, score=round(score, 2),
                      detail="; ".join(detail_parts), category="quality", critical=critical)


# ── Registry ─────────────────────────────────────────────────────────


RULE_REGISTRY: list[tuple[str, object, str, int, bool]] = [
    ("R01", rule_r01_ppm, "quality", 15, False),
    ("R02", rule_r02_acceptance_rate_decline, "quality", 12, False),
    ("R03", rule_r03_consecutive_rejection, "quality", 18, False),
    ("R04", rule_r04_scar_overdue, "quality", 10, False),
    ("R05", rule_r05_scar_frequent, "quality", 12, False),
    ("R06", rule_r06_delivery_score_decline, "delivery", 12, False),
    ("R07", rule_r07_grade_downgrade, "delivery", 10, False),
    ("R08", rule_r08_cert_expiry, "compliance", 8, False),
    ("R09", rule_r09_score_decline, "compliance", 8, False),
    ("R10", rule_r10_safety_defect, "compliance", 15, True),
    ("R11", rule_r11_capa_issue, "quality", 1, False),
]

_REGISTRY_MAP: dict[str, tuple[object, str, int, bool]] = {
    rid: (fn, cat, w, crit) for rid, fn, cat, w, crit in RULE_REGISTRY
}


# ── Runner ───────────────────────────────────────────────────────────


def run_all_rules(
    data: SupplierRiskInput,
    configs: list[Any],
) -> tuple[list[RuleResult], list[str]]:
    """Execute all enabled rules from *configs*.

    *configs* items must have attributes: ``.rule_id``, ``.enabled``,
    ``.thresholds``, ``.weight``, ``.category``.

    Returns (results, failed_rule_ids).
    """
    results: list[RuleResult] = []
    failed_rule_ids: list[str] = []

    for cfg in configs:
        if not cfg.enabled:
            continue
        entry = _REGISTRY_MAP.get(cfg.rule_id)
        if entry is None:
            failed_rule_ids.append(cfg.rule_id)
            continue
        fn, _cat, _weight, _crit = entry
        try:
            result = fn(data, cfg.thresholds)
        except Exception:
            failed_rule_ids.append(cfg.rule_id)
            continue
        results.append(result)

    return results, failed_rule_ids
