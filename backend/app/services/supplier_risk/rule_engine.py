"""Pure-function rule engine for supplier risk evaluation.

Each rule receives a SupplierRiskInput dataclass and a thresholds dict,
and returns a RuleResult. No DB access, no side effects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.services.supplier_receipt_metrics import summarize_receipts
# ── Data structures ──────────────────────────────────────────────────


@dataclass
class SupplierRiskInput:
    supplier: Any
    inspections: list[Any] = field(default_factory=list)
    scars: list[Any] = field(default_factory=list)
    evaluations: list[Any] = field(default_factory=list)
    certifications: list[Any] = field(default_factory=list)
    capa_incidents: list[Any] = field(default_factory=list)  # 01.6
    assessment: dict | None = None


@dataclass
class RuleResult:
    rule_id: str
    triggered: bool
    score: float  # 0-100, 0 when not triggered
    detail: str
    category: str  # "quality" | "delivery" | "compliance"
    critical: bool = False
    evidence: dict = field(default_factory=dict)
    source_refs: list[dict] = field(default_factory=list)


# ── Helper ───────────────────────────────────────────────────────────


def _in_window(d: date | None, window_days: int, ref: date | None = None) -> bool:
    """Return True if *d* falls within [ref - window_days, ref]."""
    if d is None:
        return False
    ref = ref or date.today()
    return 0 <= (ref - d).days <= window_days


def _receipt_window(data: SupplierRiskInput, days: int) -> tuple[list[dict], date, date]:
    start = max(data.assessment["start"], data.assessment["end"] - timedelta(days=days))
    end = data.assessment["end"]
    return [row for row in data.assessment["receipts"] if start <= row["inspection_date"] <= end], start, end


# ── R01  PPM超标 ────────────────────────────────────────────────────


def rule_r01_ppm(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    ppm_limit: int = thresholds.get("ppm_limit", 1000)
    window_days: int = thresholds.get("window_days", 90)
    if data.assessment is not None:
        rows, start, end = _receipt_window(data, window_days)
        counts = summarize_receipts(rows)
        ppm = counts["ppm"]
        triggered = ppm is not None and ppm > ppm_limit
        basis = {
            "status": "no_activity" if not rows else "pending_verification" if ppm is None else "available",
            "inspection_ids": [str(row["source_inspection_id"]) for row in rows],
            "inspection_numbers": [row["inspection_no"] for row in rows],
            "start_date": start.isoformat(), "end_date": end.isoformat(), "threshold": ppm_limit,
            "receipt_qty": counts["received_qty"], "defect_qty": counts["confirmed_nonconforming_qty"],
            "ppm": ppm, "sample_defect_rate": counts["sample_nonconformance_rate"],
        }
        return RuleResult(
            "R01", triggered, round(min(ppm / ppm_limit * 50, 100), 2) if triggered else 0,
            f"PPM {ppm:.0f}，限值 {ppm_limit}" if ppm is not None else "整批 PPM 待核对",
            "quality", evidence=basis, source_refs=[{"lot_no": row["lot_no"]} for row in rows if row["lot_no"]],
        )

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
            detail=f"PPM {ppm:.0f} 超过限值 {ppm_limit}",
            category="quality",
        )
    return RuleResult(rule_id="R01", triggered=False, score=0,
                      detail=f"PPM {ppm:.0f} 在限值 {ppm_limit} 以内", category="quality")


# ── R02  批次合格率下降 ──────────────────────────────────────────────


def rule_r02_acceptance_rate_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    acceptance_rate_min: float = thresholds.get("acceptance_rate_min", 0.9)
    decline_ratio: float = thresholds.get("decline_ratio", 0.1)
    window_days: int = thresholds.get("window_days", 90)
    compare_window_days: int = thresholds.get("compare_window_days", 180)
    if data.assessment is not None:
        rows, start, _ = _receipt_window(data, window_days)
        counts = summarize_receipts(rows)
        current_rate = counts["batch_acceptance_rate"]
        previous_rows, _, _ = _receipt_window(data, compare_window_days)
        previous_rate = summarize_receipts([item for item in previous_rows if item["inspection_date"] < start])["batch_acceptance_rate"]
        decline = (previous_rate - current_rate) / previous_rate if previous_rate and current_rate is not None else 0
        below = current_rate is not None and current_rate < acceptance_rate_min
        score = max((1 - current_rate / acceptance_rate_min) * 100 if below else 0, decline * 100 if decline > decline_ratio else 0)
        return RuleResult(
            "R02", bool(score), round(min(score, 100), 2),
            f"批次合格率 {current_rate:.2%}" if current_rate is not None else "期内无已判定批次", "quality",
            evidence={"accepted_batches": counts["accepted_count"], "decided_batches": counts["total_inspections"],
                      "acceptance_rate": current_rate, "threshold": acceptance_rate_min,
                      "inspection_ids": [str(row["source_inspection_id"]) for row in rows if row["outcome"] != "pending"]},
        )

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
        details.append(f"当前合格率 {current_rate:.2%} 低于下限 {acceptance_rate_min:.2%}")

    if current_rate is not None and previous_rate is not None and previous_rate > 0:
        decline = (previous_rate - current_rate) / previous_rate
        if decline > decline_ratio:
            s = decline * 100
            scores.append(s)
            details.append(f"合格率下降 {decline:.2%} 超过阈值 {decline_ratio:.2%}")

    if scores:
        score = round(min(max(scores), 100), 2)
        return RuleResult(rule_id="R02", triggered=True, score=score,
                          detail="; ".join(details), category="quality")
    return RuleResult(rule_id="R02", triggered=False, score=0,
                      detail="批次合格率正常", category="quality")


# ── R03  连续拒收 ────────────────────────────────────────────────────


def rule_r03_consecutive_rejection(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    consecutive_batches: int = thresholds.get("consecutive_batches", 3)
    batch_limit: int = thresholds.get("batch_limit", 10)
    if data.assessment is not None:
        decided = [row for row in reversed(data.assessment["receipts"]) if row["outcome"] != "pending"][:batch_limit]
        rejected = []
        for row in decided:
            if row["outcome"] != "rejected":
                break
            rejected.append(row)
        count = len(rejected)
        triggered = count >= consecutive_batches
        return RuleResult(
            "R03", triggered, round(min(count / consecutive_batches * 60, 100), 2) if triggered else 0,
            f"连续拒收 {count} 批，阈值 {consecutive_batches}", "quality",
            evidence={"rejected_batches": count, "threshold": consecutive_batches,
                      "inspection_ids": [str(row["source_inspection_id"]) for row in rejected]},
            source_refs=[{"lot_no": row["lot_no"]} for row in rejected if row["lot_no"]],
        )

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
            detail=f"连续 {consecutive} 批拒收，超过阈值 {consecutive_batches}",
            category="quality",
        )
    return RuleResult(rule_id="R03", triggered=False, score=0,
                      detail=f"连续拒收 {consecutive} 批，未超阈值", category="quality")


# ── R04  SCAR超期未关闭 ──────────────────────────────────────────────


def rule_r04_scar_overdue(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    open_days_limit: int = thresholds.get("open_days_limit", 30)

    today = data.assessment["end"] if data.assessment is not None else date.today()
    max_overdue = 0

    for scar in data.scars:
        if (scar.status == "closed" and (not getattr(scar, "closed_date", None) or scar.closed_date <= today)) or scar.issued_date is None:
            continue
        overdue = (today - scar.issued_date).days - open_days_limit
        if overdue > max_overdue:
            max_overdue = overdue

    if max_overdue > 0:
        score = min(max_overdue / open_days_limit * 50, 100)
        return RuleResult(
            rule_id="R04", triggered=True, score=round(score, 2),
            detail=f"SCAR 最长超期 {max_overdue} 天（限值 {open_days_limit} 天）",
            category="quality",
        )
    return RuleResult(rule_id="R04", triggered=False, score=0,
                      detail="无超期未关闭SCAR", category="quality")


# ── R05  SCAR频发 ────────────────────────────────────────────────────


def rule_r05_scar_frequent(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    scar_count_limit: int = thresholds.get("scar_count_limit", 3)
    window_days: int = thresholds.get("window_days", 90)

    today = data.assessment["end"] if data.assessment is not None else date.today()
    count = sum(1 for scar in data.scars
                if scar.issued_date is not None and _in_window(scar.issued_date, window_days, today))

    if count > scar_count_limit:
        score = min(count / scar_count_limit * 50, 100)
        return RuleResult(
            rule_id="R05", triggered=True, score=round(score, 2),
            detail=f"窗口期内 {count} 个SCAR，超过限值 {scar_count_limit}",
            category="quality",
        )
    return RuleResult(rule_id="R05", triggered=False, score=0,
                      detail=f"窗口期内 {count} 个SCAR，未超限值", category="quality")


# ── R06  交付准时率下降 ──────────────────────────────────────────────


def rule_r06_delivery_score_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    delivery_score_min: float = thresholds.get("delivery_score_min", 70)
    decline_ratio: float = thresholds.get("decline_ratio", 0.15)
    if data.assessment is not None:
        basis = data.assessment["delivery"] | {"threshold": delivery_score_min / 100}
        rate = basis["on_time_rate"]
        triggered = rate is not None and rate < basis["threshold"]
        score = (1 - rate / basis["threshold"]) * 100 if triggered else 0
        if rate is None and data.evaluations:
            evaluation = data.evaluations[0]
            basis["formal_delivery_score"] = evaluation.delivery_score
            basis["source_evaluation_id"] = str(evaluation.eval_id)
            triggered = evaluation.delivery_score < delivery_score_min
            score = (1 - evaluation.delivery_score / delivery_score_min) * 100 if triggered else 0
        return RuleResult("R06", triggered, round(score, 2), f"交付准时率 {rate:.2%}" if rate is not None else "交付证据待核对",
                          "delivery", evidence=basis)

    evals = data.evaluations  # already sorted by created_at desc
    if not evals:
        return RuleResult(rule_id="R06", triggered=False, score=0,
                          detail="无评价数据", category="delivery")

    latest = evals[0]
    scores = []
    details = []

    if latest.delivery_score < delivery_score_min:
        s = (1 - latest.delivery_score / delivery_score_min) * 100
        scores.append(s)
        details.append(f"交付分数 {latest.delivery_score:.1f} 低于下限 {delivery_score_min}")

    if len(evals) >= 2:
        prev = evals[1]
        if prev.delivery_score > 0:
            decline = (prev.delivery_score - latest.delivery_score) / prev.delivery_score
            if decline > decline_ratio:
                s = decline * 100
                scores.append(s)
                details.append(f"交付分数下降 {decline:.2%} 超过阈值 {decline_ratio:.2%}")

    if scores:
        score = round(min(max(scores), 100), 2)
        return RuleResult(rule_id="R06", triggered=True, score=score,
                          detail="; ".join(details), category="delivery")
    return RuleResult(rule_id="R06", triggered=False, score=0,
                      detail="交付准时率正常", category="delivery")


# ── R07  评级降级 ────────────────────────────────────────────────────


def rule_r07_grade_downgrade(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    from_grades: list[str] = thresholds.get("from_grades", ["A", "B"])
    to_grades: list[str] = thresholds.get("to_grades", ["C", "D"])

    evals = data.evaluations
    evidence = {}
    if data.assessment is not None:
        evidence = {"formal_grade": evals[0].grade if evals else None,
                    "pending_evaluation_ids": data.assessment["pending_evaluation_ids"]}
    if len(evals) < 2:
        return RuleResult(rule_id="R07", triggered=False, score=0,
                          detail="评价数据不足，无法比较", category="delivery", evidence=evidence)

    prev, latest = evals[1], evals[0]
    if prev.grade in from_grades and latest.grade in to_grades:
        return RuleResult(
            rule_id="R07", triggered=True, score=80,
            detail=f"评级从 {prev.grade} 降为 {latest.grade}",
            category="delivery",
            evidence=evidence,
        )
    return RuleResult(rule_id="R07", triggered=False, score=0,
                      detail=f"评级 {latest.grade}，无降级", category="delivery", evidence=evidence)


# ── R08  证书即将过期 ────────────────────────────────────────────────


def rule_r08_cert_expiry(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    warning_days: list[int] = thresholds.get("warning_days", [90, 60, 30])
    required_types = thresholds.get("required_types")

    today = data.assessment["end"] if data.assessment is not None else date.today()
    max_score = 0
    nearest_days = None
    nearest_cert = None

    for cert in data.certifications:
        if required_types and cert.cert_type not in required_types:
            continue
        verification = getattr(cert, "verification_data", None) or {}
        active_as_of = not verification.get("verification_effective_date") or verification["verification_effective_date"] <= today.isoformat()
        if active_as_of and verification.get("verification_status") == "revoked":
            return RuleResult("R08", True, 100, "必需证书已撤销", "compliance",
                              evidence={"cert_id": str(cert.cert_id), "status": "revoked"})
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
            nearest_cert = cert

    if max_score > 0:
        detail = f"最近证书剩余 {nearest_days} 天" if nearest_days is not None else "证书已过期"
        evidence = {"status": "expiring" if nearest_days >= 0 else "expired", "days_left": nearest_days}
        if getattr(nearest_cert, "cert_id", None):
            evidence["cert_id"] = str(nearest_cert.cert_id)
        return RuleResult(rule_id="R08", triggered=True, score=max_score,
                          detail=detail, category="compliance", evidence=evidence)
    return RuleResult(rule_id="R08", triggered=False, score=0,
                      detail="无即将过期证书", category="compliance")


# ── R09  评价分数下滑 ────────────────────────────────────────────────


def rule_r09_score_decline(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    score_decline_limit: float = thresholds.get("score_decline_limit", 15)

    evals = data.evaluations
    if len(evals) < 2:
        return RuleResult(rule_id="R09", triggered=False, score=0,
                          detail="评价数据不足，无法比较", category="compliance")

    prev, latest = evals[1], evals[0]
    decline = prev.total_score - latest.total_score

    if decline > score_decline_limit:
        score = min(decline / score_decline_limit * 50, 100)
        return RuleResult(
            rule_id="R09", triggered=True, score=round(score, 2),
            detail=f"评价分数下降 {decline:.1f}，超过阈值 {score_decline_limit}",
            category="compliance",
        )
    return RuleResult(rule_id="R09", triggered=False, score=0,
                      detail="评价分数稳定", category="compliance")


# ── R10  安全缺陷检测 ────────────────────────────────────────────────


def rule_r10_safety_defect(data: SupplierRiskInput, thresholds: dict) -> RuleResult:
    keywords: list[str] = thresholds.get("keywords", ["安全", "安全特性", "safety"])
    if data.assessment is not None:
        for insp in data.inspections:
            if insp.has_safety_defect and insp.status in {"judged", "closed", "completed"} and insp.inspection_result in {
                "rejected", "reject", "concession",
            }:
                return RuleResult("R10", True, 100, "来料检验已确认安全缺陷", "compliance", critical=True,
                                  evidence={"inspection_ids": [str(insp.inspection_id)]}, source_refs=[{"lot_no": insp.lot_no}])
        return RuleResult("R10", False, 0, "无已确认的来料安全缺陷", "compliance")

    for insp in data.inspections:
        desc = insp.defect_description
        if desc is None:
            continue
        desc_lower = desc.lower()
        for kw in keywords:
            if kw.lower() in desc_lower:
                return RuleResult(
                    rule_id="R10", triggered=True, score=100,
                    detail=f"检测到安全缺陷关键词「{kw}」",
                    category="compliance", critical=True,
                )

    return RuleResult(rule_id="R10", triggered=False, score=0,
                      detail="未检测到安全缺陷", category="compliance", critical=False)


# ── R11  CAPA 来料不良影响（severity + repeat 计分；disposition 仅追溯）──

_SEVERITY_RANK = {
    "致命": 4, "严重": 3, "一般": 2, "轻微": 1,
    "fatal": 4, "serious": 3, "general": 2,
    "critical": 4, "major": 3, "minor": 1,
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
                          detail="无 CAPA 来料不良输入", category="quality", critical=False)

    # 最高严重度；同级取较新 created_at，再取较小 input_id（不依赖调用方排序）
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

    # Design §5.5: 致命/严重 → 高分, 一般 → 中, 轻微 → 低.
    # base_score is the mid (一般) tier; severe adds a bonus; minor is half base.
    if rank >= 3:  # 致命/严重
        score = float(base_score) + float(severe_bonus)
        critical = True
    elif rank <= 1:  # 轻微
        score = float(base_score) * 0.5
        critical = False
    else:  # 一般
        score = float(base_score)
        critical = False
    if repeat:
        score += float(repeat_bonus)
    score = min(score, 100.0)

    disp = getattr(top, "disposition", "") or ""
    matched = getattr(top, "matched_capa_nos", []) or []
    detail_parts = [f"严重度: {top.severity}", f"处置: {disp}"]
    if matched:
        detail_parts.append(f"关联历史: {', '.join(matched)}")
    detail_parts.append(f"重复: {'是' if repeat else '否'}" + ("（待确认，provisional）" if provisional else ""))
    # Design: error-status historical inputs remain incidents but mark prior failure.
    if getattr(top, "status", None) == "error":
        detail_parts.append("曾失败")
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
        if data.assessment is not None:
            result.evidence["rule_version"] = getattr(cfg, "rule_version", 1)
            if getattr(cfg, "config_id", None):
                result.evidence["config_id"] = str(cfg.config_id)
        results.append(result)

    return results, failed_rule_ids
