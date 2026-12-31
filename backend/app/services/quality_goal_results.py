"""Calculate and freeze quality-goal results from scoped business evidence."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.models.audit import AuditLog
from app.models.customer_quality import CustomerComplaint, ShipmentRecord
from app.models.erp import ERPConnection, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.quality_goal import QualityGoal
from app.schemas.quality_goal import QualityGoalAdjustment
from app.services.report_budget import ReportBudget
from app.services.quality_goal_service import CUSTOMER_PPM, IQC_METRIC, _record_event, definition_at, lock_goal, parse_target


def monthly_window(period: str, timezone: str = "Asia/Shanghai") -> tuple[datetime, datetime]:
    try:
        first = date.fromisoformat(f"{period}-01")
        following = date(first.year + (first.month == 12), 1 if first.month == 12 else first.month + 1, 1)
    except ValueError:
        raise ValueError("实绩期间须使用 YYYY-MM") from None
    zone = ZoneInfo(timezone)
    return datetime.combine(first, time.min, zone), datetime.combine(following, time.min, zone)


def _numerical_result(target: str, unit: str, numerator: int, denominator: int, is_incomplete: bool) -> dict:
    if is_incomplete:
        return {"status": "data_pending", "actual_value": None, "gap": None}
    if denominator <= 0:
        return {"status": "no_activity", "actual_value": None, "gap": None}
    threshold, operation = parse_target(target)
    if threshold is None:
        raise ValueError("目标版本缺少有效的目标值")
    actual = Decimal(numerator) * (100 if unit == "%" else 1_000_000) / denominator
    gap = threshold - actual if operation == "at_most" else actual - threshold
    return {"status": "achieved" if gap >= 0 else "not_achieved", "actual_value": str(actual), "gap": str(gap)}


def _source(record_id: uuid.UUID, module: str, line: str, numerator: int, denominator: int, **attributes) -> dict:
    return {"record_id": str(record_id), "module": module, "product_line_code": line,
            "numerator": numerator, "denominator": denominator, "included_in_numerator": numerator > 0,
            "included_in_denominator": denominator > 0, **attributes}


async def _iqc_sources(db, factory_id, line, start, end, as_of, budget=None) -> tuple[list[dict], list[str]]:
    local_end = min(end, as_of.astimezone(start.tzinfo))
    budget = budget or ReportBudget()
    rows = await budget.fetch(db, select(
        IqcInspection.inspection_id, IqcInspection.supplier_id, IqcInspection.part_no, IqcInspection.part_revision,
        IqcInspection.lot_no, IqcInspection.inspection_result, IqcInspection.re_inspection,
        IqcInspection.parent_inspection_id, IqcInspection.status, IqcInspection.judged_at, IqcInspection.inspection_no,
        IqcInspection.created_at,
    ).where(
        IqcInspection.factory_id == factory_id, IqcInspection.product_line_code == line,
        IqcInspection.created_at <= as_of,
        func.coalesce(IqcInspection.judged_at, IqcInspection.created_at) >= start,
        func.coalesce(IqcInspection.judged_at, IqcInspection.created_at) < local_end,
    ).order_by(func.coalesce(IqcInspection.judged_at, IqcInspection.created_at),
               IqcInspection.created_at, IqcInspection.inspection_id))
    # A CTE joined to the budget totals may change row order.
    rows.sort(key=lambda row: (row.judged_at or row.created_at, row.created_at, row.inspection_id))
    fields = AuditLog.changed_fields
    original_judgments = {}
    if rows:
        audits = await budget.fetch(db, select(
            AuditLog.record_id, AuditLog.operated_at, AuditLog.log_id,
            fields["inspection_result"].astext.label("inspection_result"),
        ).where(
            AuditLog.table_name == IqcInspection.__tablename__,
            AuditLog.record_id.in_([row.inspection_id for row in rows]),
            or_(AuditLog.factory_id.is_(None), AuditLog.factory_id == factory_id),
            AuditLog.action == "UPDATE",
            fields["status"]["after"].astext == "judged",
            fields["inspection_result"].astext.in_(("accepted", "rejected")),
            AuditLog.operated_at <= as_of,
        ).order_by(AuditLog.operated_at, AuditLog.log_id))
        for audit in sorted(audits, key=lambda row: (row.operated_at, row.log_id)):
            original_judgments.setdefault(audit.record_id, audit)
    sources = []
    lots = set()
    for row in rows:
        identity = (row.supplier_id, row.part_no, row.part_revision, row.lot_no or str(row.inspection_id))
        original = original_judgments.get(row.inspection_id)
        judgment = original.inspection_result if original else row.inspection_result
        reason = None
        if row.re_inspection or row.parent_inspection_id:
            reason = "复检批次"
        elif not original and (row.status not in {"judged", "closed", "completed", "consumed", "acceptance", "rejected", "concession"}
                               or row.judged_at is None):
            reason = "无首次正式判定"
        elif judgment not in {"accepted", "rejected", "concession"}:
            reason = "判定状态待确认"
        elif identity in lots:
            reason = "同一供方、零件与批次已计入首次判定"
        if reason is None:
            lots.add(identity)
        sources.append(_source(row.inspection_id, "iqc", line, int(reason is None and judgment == "accepted"),
                               int(reason is None), judgment=judgment, exclusion_reason=reason,
                               judgment_evidence_id=str(original.log_id) if original else None,
                               source_number=row.inspection_no))
    return sources, []


async def _customer_sources(db, factory_id, line, start, end, as_of, budget) -> tuple[list[dict], list[str]]:
    through = min(end, as_of.astimezone(start.tzinfo))
    shipments = await budget.fetch(db, select(
        ShipmentRecord.shipment_id, ShipmentRecord.shipment_date, ShipmentRecord.quantity, ShipmentRecord.batch_no,
    ).where(
        ShipmentRecord.factory_id == factory_id, ShipmentRecord.product_line_code == line,
        ShipmentRecord.shipment_date >= start.date(),
        ShipmentRecord.shipment_date < end.date(), ShipmentRecord.shipment_date <= through.date(),
    ).order_by(ShipmentRecord.shipment_date, ShipmentRecord.shipment_id))
    shipments.sort(key=lambda row: (row.shipment_date, row.shipment_id))
    complaints = await budget.fetch(db, select(
        CustomerComplaint.complaint_id, CustomerComplaint.received_date, CustomerComplaint.impact_qty,
        CustomerComplaint.customer_id, CustomerComplaint.serial_number, CustomerComplaint.complaint_no,
    ).where(
        CustomerComplaint.factory_id == factory_id, CustomerComplaint.product_line_code == line,
        CustomerComplaint.received_date >= start.date(), CustomerComplaint.received_date < end.date(),
        CustomerComplaint.closed_at <= as_of, CustomerComplaint.status == "closed",
    ).order_by(CustomerComplaint.received_date, CustomerComplaint.complaint_id))
    complaints.sort(key=lambda row: (row.received_date, row.complaint_id))
    coverage = await budget.fetch(db, select(ERPSyncJob.status, ERPSyncJob.checkpoint).join(ERPConnection).where(
        ERPSyncJob.factory_id == factory_id, ERPConnection.factory_id == factory_id,
        ERPConnection.product_line_code == line, ERPSyncJob.data_type == "shipments",
    ))
    missing = [] if coverage and all(job.status == "completed" and job.checkpoint and job.checkpoint >= through for job in coverage) else ["ERP 发运同步"]
    sources = [
        _source(row.shipment_id, "customer_quality", line, 0, row.quantity, source_number=row.batch_no or str(row.shipment_id))
        for row in shipments
    ]
    seen = set()
    for row in complaints:
        serial = (row.customer_id, row.serial_number or str(row.complaint_id))
        if serial in seen or not row.impact_qty:
            continue
        seen.add(serial)
        sources.append(_source(row.complaint_id, "customer_quality", line, row.impact_qty, 0, source_number=row.complaint_no))
    return sources, missing


async def _line_result(db, goal, line, target, start, end, as_of, formula, budget) -> dict:
    function = {IQC_METRIC: _iqc_sources, CUSTOMER_PPM: _customer_sources}.get(formula)
    if not function:
        raise ValueError("此质量目标未配置可用的来源口径")
    sources, missing = await function(db, goal.factory_id, line, start, end, as_of, budget)
    numerator, denominator = sum(row["numerator"] for row in sources), sum(row["denominator"] for row in sources)
    return {"product_line_code": line, "numerator": numerator, "denominator": denominator, "sources": sources,
            "missing_sources": missing, **_numerical_result(target["target_value"], target["unit"], numerator, denominator, bool(missing))}


def stored_results(goal: QualityGoal, period: str) -> list[dict]:
    return ((goal.goal_data or {}).get("results") or {}).get(period, [])


def result_for(goal: QualityGoal, period: str, version: int | None = None) -> dict:
    versions = stored_results(goal, period)
    if version is not None:
        versioned = next((item for item in versions if item["version"] == version), None)
        if not versioned:
            raise LookupError("未找到指定周期结果版本")
        return versioned
    if versions:
        return versions[-1]
    start, _ = monthly_window(period)
    target = definition_at(goal, start.date())
    actual, _ = parse_target(target.get("historic_actual_value"))
    if actual is None and not ((goal.goal_data or {}).get("versions") or []):
        raise LookupError("尚无周期结果")
    return {"period": period, "target_version": target["version"], "target_value": target["target_value"], "unit": target["unit"],
            "actual_value": str(actual) if actual is not None else None, "status": "data_pending", "sources": [],
            "confirmed": False, "line_breakdown": []}


def _append_result(goal: QualityGoal, period: str, result: dict) -> dict:
    metadata = goal.goal_data or {}
    versions = stored_results(goal, period)
    result = result | {"result_id": str(uuid.uuid4()), "version": len(versions) + 1}
    goal.goal_data = metadata | {"results": (metadata.get("results") or {}) | {period: [*versions, result]}}
    return result


async def calculate(
    db: AsyncSession, goal: QualityGoal, period: str, as_of: datetime, actor_id: uuid.UUID, allowed_lines: list[str] | None,
) -> dict:
    goal = await lock_goal(db, goal)
    budget = ReportBudget()
    existing = stored_results(goal, period)
    if existing and existing[-1].get("method") == "manual":
        raise FileExistsError("自动回补与已批准的人工更正冲突，须复核后另行更正")
    basic_start, _ = monthly_window(period)
    target = definition_at(goal, basic_start.date())
    start, end = monthly_window(period, (target.get("definition") or {}).get("timezone") or "Asia/Shanghai")
    if as_of <= start:
        raise ValueError("统计截止时间须在选定期间开始后")
    formula = target.get("data_source_formula") or goal.data_source_formula
    result = {
        "period": period, "goal_id": str(goal.goal_id), "target_version": target["version"], "target_value": target["target_value"],
        "unit": target["unit"], "as_of": as_of.isoformat(), "calculated_at": datetime.now(UTC).isoformat(),
        "period_ended": as_of >= end, "method": "automatic", "confirmed": False,
    }
    if goal.product_line_code:
        row = await _line_result(db, goal, goal.product_line_code, target, start, end, as_of, formula, budget)
        result |= row | {"scope_complete": not row["missing_sources"], "line_breakdown": []}
    else:
        child_rows = await budget.fetch(db, select(QualityGoal).where(
            QualityGoal.parent_id == goal.goal_id, QualityGoal.factory_id == goal.factory_id,
            QualityGoal.status.in_(("active", "archived")),
        ).order_by(QualityGoal.product_line_code, QualityGoal.goal_id))
        children = sorted((row[0] for row in child_rows), key=lambda child: (child.product_line_code or "", child.goal_id))
        scope_limited = any(allowed_lines is not None and child.product_line_code not in allowed_lines for child in children)
        breakdown, sources, missing = [], [], []
        seen = set()
        for child in children:
            line = child.product_line_code
            if not line or line in seen or (allowed_lines is not None and line not in allowed_lines):
                continue
            seen.add(line)
            child_target = definition_at(child, start.date())
            if child_target["unit"] != target["unit"] or child_target.get("data_source_formula") != formula:
                breakdown.append({"product_line_code": line, "status": "not_comparable", "included_in_rollup": False,
                                  "exclusion_reason": "来源口径或单位不一致"})
                continue
            row = await _line_result(db, child, line, child_target, start, end, as_of, formula, budget)
            incomplete = bool(row["missing_sources"])
            if incomplete:
                missing.extend(f"{line} {name}" for name in row["missing_sources"])
            else:
                sources.extend(row["sources"])
            breakdown.append({key: value for key, value in row.items() if key != "sources"}
                             | {"included_in_rollup": not incomplete})
        numerator, denominator = sum(row["numerator"] for row in sources), sum(row["denominator"] for row in sources)
        result |= _numerical_result(target["target_value"], target["unit"], numerator, denominator, bool(missing)) | {
            "numerator": numerator, "denominator": denominator, "sources": sources, "missing_sources": missing,
            "scope_complete": not scope_limited and bool(breakdown) and all(row["included_in_rollup"] for row in breakdown),
            "line_breakdown": breakdown,
        }
        if scope_limited:
            return result
    current = existing[-1] if existing else None
    if current and all(current.get(key) == result[key] for key in ("as_of", "numerator", "denominator", "status", "sources")):
        return current
    # The stored JSON also contains older versions and repeats evidence IDs
    # in the history. Refuse a write that would make the goal unexportable.
    async with db.begin_nested():
        result = _append_result(goal, period, result)
        _record_event(goal, "calculated", actor_id, at=result["calculated_at"], period=period, result_id=result["result_id"],
                      source_ids=[row["record_id"] for row in result["sources"]])
        await db.flush()
        await ReportBudget().reserve(db, select(QualityGoal).where(QualityGoal.goal_id == goal.goal_id))
    await db.commit()
    return result


def _replace_result(goal: QualityGoal, period: str, updated: dict) -> None:
    metadata = goal.goal_data or {}
    results = metadata.get("results") or {}
    goal.goal_data = metadata | {"results": results | {
        period: [updated if row["result_id"] == updated["result_id"] else row for row in results[period]],
    }}


def follow_up_for(goal: QualityGoal, period: str) -> dict | None:
    return ((goal.goal_data or {}).get("follow_ups") or {}).get(period)


def save_follow_up(goal: QualityGoal, period: str, record: dict) -> None:
    metadata = goal.goal_data or {}
    goal.goal_data = metadata | {"follow_ups": (metadata.get("follow_ups") or {}) | {period: record}}


async def confirm(db: AsyncSession, goal: QualityGoal, period: str, result_id: uuid.UUID, actor_id: uuid.UUID) -> dict:
    goal = await lock_goal(db, goal)
    result = result_for(goal, period)
    if result.get("result_id") != str(result_id):
        raise ValueError("仅当前周期结果可以确认")
    if result["confirmed"]:
        return result
    if not result["period_ended"] or result["status"] == "data_pending" or not result["scope_complete"]:
        raise ValueError("统计期间或来源证据尚未完整")
    at = datetime.now(UTC).isoformat()
    result = result | {"confirmed": True, "confirmed_by": str(actor_id), "confirmed_at": at}
    _replace_result(goal, period, result)
    _record_event(goal, "confirmed", actor_id, at=at, period=period, result_id=result["result_id"], goal_version=result["target_version"])
    if result["status"] == "not_achieved" and not follow_up_for(goal, period):
        _, end = monthly_window(period)
        task = {"task_id": str(uuid.uuid4()), "result_id": result["result_id"], "period": period, "kind": "corrective_action",
                "assignee_id": str(goal.owner_id), "due_date": (end.date() + timedelta(days=10)).isoformat(),
                "measures": "核对本期未达标来源并提交整改方案",
                "gap": result["gap"], "detail_url": f"/quality-goals?goal={goal.goal_id}&period={period}", "status": "open"}
        save_follow_up(goal, period, task)
        _record_event(goal, "follow_up_created", actor_id, at=at, period=period, result_id=result["result_id"], task_id=task["task_id"])
    db.add(AuditLog(table_name="quality_goals", record_id=goal.goal_id, action="UPDATE",
                    changed_fields={"confirmed_result": result["result_id"], "period": period},
                    operated_by=actor_id, factory_id=goal.factory_id))
    await db.commit()
    return result


def manual_adjustments(goal: QualityGoal, period: str) -> list[dict]:
    return ((goal.goal_data or {}).get("adjustments") or {}).get(period, [])


def _save_adjustments(goal: QualityGoal, period: str, values: list[dict]) -> None:
    metadata = goal.goal_data or {}
    goal.goal_data = metadata | {"adjustments": (metadata.get("adjustments") or {}) | {period: values}}


async def propose_adjustment(
    db: AsyncSession, goal: QualityGoal, period: str, request: QualityGoalAdjustment,
    user_id: uuid.UUID, *, is_approver: bool,
) -> dict:
    goal = await lock_goal(db, goal)
    if goal.owner_id != user_id and not is_approver:
        raise PermissionError("仅目标责任人可提交实绩更正")
    start, end = monthly_window(period)
    target = definition_at(goal, start.date())
    if not goal.product_line_code or target["unit"] != request.unit or not request.reason.strip():
        raise ValueError("更正须提供一致的厂线、单位和更正理由")
    if request.unit == "%" and request.numerator > request.denominator:
        raise ValueError("合格批数不能超过已判定批数")
    computed = _numerical_result(target["target_value"], target["unit"], request.numerator, request.denominator, False)
    declared, _ = parse_target(request.actual_value)
    if declared is None or declared != Decimal(computed["actual_value"]):
        raise ValueError("更正实绩无法从分子、分母复算")
    if request.evidence.module != "iqc" or target.get("data_source_formula") != IQC_METRIC:
        raise ValueError("须提供适用来源模块的正式证据")
    row = await db.get(IqcInspection, request.evidence.record_id, options=[noload(IqcInspection.items)])
    if (not row or row.factory_id != goal.factory_id or row.product_line_code != goal.product_line_code
            or not row.judged_at or not start <= row.judged_at < end):
        raise ValueError("更正证据须来自同厂线及同统计期间的正式判定")
    values = manual_adjustments(goal, period)
    payload = request.model_dump(mode="json")
    match = next((entry for entry in values if entry["evidence"] == payload["evidence"]), None)
    if match:
        if all(match[key] == value for key, value in payload.items()):
            return match
        raise FileExistsError("此来源已经用于实绩更正，请使用新证据")
    adjustment = payload | {"adjustment_id": str(uuid.uuid4()), "status": "pending", "proposed_by": str(user_id),
                            "proposed_at": datetime.now(UTC).isoformat(), "target_version": target["version"]}
    _save_adjustments(goal, period, [*values, adjustment])
    _record_event(goal, "adjustment_proposed", user_id, period=period, adjustment_id=adjustment["adjustment_id"])
    await db.commit()
    return adjustment


async def approve_adjustment(db: AsyncSession, goal: QualityGoal, period: str, adjustment_id: uuid.UUID, user_id: uuid.UUID) -> dict:
    goal = await lock_goal(db, goal)
    values = manual_adjustments(goal, period)
    entry = next((value for value in values if value["adjustment_id"] == str(adjustment_id)), None)
    if not entry or entry["status"] != "pending":
        raise ValueError("未找到待复核的手工更正")
    if entry["proposed_by"] == str(user_id):
        raise PermissionError("须由独立审批人复核更正")
    start, end = monthly_window(period)
    target = definition_at(goal, start.date())
    if target["version"] != entry["target_version"]:
        raise ValueError("目标版本已变更，须重新复核更正")
    now = datetime.now(UTC)
    approved = entry | {"status": "approved", "reviewed_by": str(user_id), "reviewed_at": now.isoformat()}
    _save_adjustments(goal, period, [approved if value is entry else value for value in values])
    result = _append_result(goal, period, {
        "goal_id": str(goal.goal_id), "period": period, "target_version": target["version"], "target_value": target["target_value"],
        "unit": target["unit"], "as_of": now.isoformat(), "calculated_at": now.isoformat(), "period_ended": now >= end,
        "method": "manual", "confirmed": False, "scope_complete": True, "line_breakdown": [],
        "sources": [_source(uuid.UUID(entry["evidence"]["record_id"]), entry["evidence"]["module"], goal.product_line_code,
                            entry["numerator"], entry["denominator"], exclusion_reason=None)],
        "missing_sources": [], "numerator": entry["numerator"], "denominator": entry["denominator"],
        **_numerical_result(target["target_value"], target["unit"], entry["numerator"], entry["denominator"], False),
    })
    _record_event(goal, "adjustment_approved", user_id, period=period, result_id=result["result_id"],
                  adjustment_id=approved["adjustment_id"], goal_version=target["version"])
    db.add(AuditLog(table_name="quality_goals", record_id=goal.goal_id, action="UPDATE",
                    changed_fields={"approved_adjustment": approved["adjustment_id"], "result": result["result_id"]},
                    operated_by=user_id, factory_id=goal.factory_id))
    await db.commit()
    return approved
