"""Source evidence and immutable input versions for management reviews."""

import uuid
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import or_, select

from app.core.factory_scope import get_user_factory_ids, get_user_product_line_codes
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.customer_quality import CustomerComplaint
from app.models.erp import ERPConnection, ERPSyncJob
from app.models.factory import UserFactory
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.plm import PLMChangeOrder
from app.models.product_line import ProductLine
from app.models.role import UserProductLine
from app.models.user import User
from app.services import quality_goal_results

TOPICS = {
    "previous_review_actions": "system", "external_factors": "manual", "customer_satisfaction": "system_or_manual",
    "quality_goals": "system", "process_performance": "system_or_manual", "product_conformity": "system",
    "capa_stats": "system", "equipment_monitoring": "system_or_manual", "internal_audits": "system",
    "supplier_performance": "system", "resource_adequacy": "manual", "risk_action_effectiveness": "manual",
    "improvement_opportunities": "manual", "copq": "system_or_manual", "process_efficiency": "system_or_manual",
    "manufacturing_feasibility": "manual", "maintenance_performance": "system_or_manual",
    "warranty_performance": "system_or_manual", "customer_scorecard": "system_or_manual", "fmea_risks": "system",
    "field_failures": "system_or_manual", "field_safety": "system_or_manual",
}


def clean_json(value):
    if isinstance(value, (uuid.UUID, date, datetime)):
        return value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    if isinstance(value, dict):
        return {key: clean_json(field) for key, field in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(field) for field in value]
    return value


def period_values(review_date, fields):
    start = fields.get("period_start")
    end = fields.get("period_end")
    cutoff = fields.get("as_of")
    start = date.fromisoformat(start) if isinstance(start, str) else start
    end = date.fromisoformat(end) if isinstance(end, str) else end
    cutoff = datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
    if start and end and start > end:
        raise ValueError("评审期间起始不能晚于结束")
    if cutoff and (cutoff.date() > review_date or (end and cutoff.date() < end)):
        raise ValueError("数据截止时间不得晚于评审日期或早于统计期间结束")
    if end and end > review_date:
        raise ValueError("统计期间结束不能晚于评审日期")
    return start, end, cutoff


def saved_scope(review: ManagementReview) -> list[str]:
    """Only a missing workflow key permits fallback to the original package."""
    if review.product_line_code:
        return [review.product_line_code]
    workflow = review.workflow_data or {}
    if "product_line_codes" in workflow:
        codes = workflow["product_line_codes"]
    else:
        codes = ((review.data_package or {}).get("scope") or {}).get("product_line_codes")
    if not isinstance(codes, list) or not all(isinstance(code, str) and code for code in codes):
        return []
    return codes


async def actual_scope(db, review, allowed_codes=None):
    # Derive a default only for a new review, never from a historical reader's grants.
    if review.review_id is not None or review.product_line_code:
        codes = saved_scope(review)
        if allowed_codes is not None and not set(codes).issubset(allowed_codes):
            return []
        return codes
    conditions = [ProductLine.factory_id == review.factory_id, ProductLine.is_active.is_(True)]
    if allowed_codes is not None:
        conditions.append(ProductLine.code.in_(allowed_codes))
    return list(await db.scalars(select(ProductLine.code).where(*conditions).order_by(ProductLine.code)))


async def check_person(db, factory_id, line_codes, user_id):
    user = await db.get(User, user_id)
    if not user or not user.is_active:
        raise ValueError("参与人员不存在或已经停用")
    if user.role_definition and user.role_definition.bypass_row_level_security:
        return user
    factories = await get_user_factory_ids(user, db) or [user.factory_id]
    lines = await get_user_product_line_codes(user, db, factories)
    if factory_id not in factories or (line_codes and not set(lines).intersection(line_codes)):
        raise ValueError("参与人员必须属于评审工厂和所选产品线")
    return user


async def verify_people(db, factory_id, line_codes, chair, participants):
    if chair:
        await check_person(db, factory_id, line_codes, chair)
    for participant in participants or []:
        try:
            user_id = uuid.UUID(str(participant["user_id"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("参与人须对应用户记录") from error
        await check_person(db, factory_id, line_codes, user_id)


async def eligible_people(db, review, lines):
    assigned = select(UserFactory.user_id).where(
        UserFactory.user_id == User.user_id, UserFactory.factory_id == review.factory_id,
    ).exists()
    line = select(UserProductLine.user_id).where(
        UserProductLine.user_id == User.user_id, UserProductLine.product_line_code.in_(lines),
    ).exists()
    rows = await db.execute(select(User.user_id, User.username, User.display_name).where(
        User.is_active.is_(True), or_(User.factory_id == review.factory_id, assigned), line,
    ).order_by(User.display_name, User.username))
    return [dict(row) for row in rows.mappings()]


def snapshots(review):
    workflow = review.workflow_data or {}
    rows = {row["snapshot_id"]: row for row in workflow.get("input_snapshots", [])}
    current = review.data_package or {}
    if current.get("snapshot_id"):
        rows[current["snapshot_id"]] = current
    return list(rows.values())


def retain_snapshot(review, package):
    data = dict(review.workflow_data or {})
    data["input_snapshots"] = snapshots(review)
    review.workflow_data = data
    review.data_package = package


async def derive_inputs(db, review, pkg, line_codes, start, end, cutoff):
    previous = await previous_actions(db, review, line_codes, cutoff)
    pkg["previous_review_actions"] = previous
    inputs = {key: value for key, value in pkg.items() if key in TOPICS}
    sources = []
    for line in line_codes:
        rows, _ = await quality_goal_results._iqc_sources(
            db, review.factory_id, line, datetime.combine(start or date(1900, 1, 1), time.min, cutoff.tzinfo),
            datetime.combine(end + timedelta(days=1), time.min, cutoff.tzinfo), cutoff,
        )
        sources.extend(row | {"included": row["included_in_denominator"]} for row in rows)
    numerator = sum(row["numerator"] for row in sources)
    denominator = sum(row["denominator"] for row in sources)
    inputs["product_conformity"] = {"iqc_first_pass_batches": {
        "numerator": numerator, "denominator": denominator, "actual_value": numerator * 100 / denominator if denominator else None,
        "state": "available" if denominator else "unavailable", "sources": sources, "unit": "%",
    }}
    manual = review.manual_inputs or {}
    for name in TOPICS:
        entry = manual.get(name)
        if not isinstance(entry, dict):
            continue
        if name in inputs and entry.get("applicable") is not False:
            continue
        state = entry.get("state")
        if entry.get("applicable") is False:
            state = "not_applicable" if entry.get("reason") and entry.get("decided_by") else "pending"
        elif "complete" in entry:
            state = "available" if entry["complete"] and entry.get("source_ref") else "partial"
        elif entry.get("value") is None:
            state = "unavailable"
        inputs[name] = dict(entry) | {"state": state or "pending"}
    failed_sync = await db.scalar(select(ERPSyncJob).join(ERPConnection).where(
        ERPSyncJob.factory_id == review.factory_id, ERPConnection.factory_id == review.factory_id,
        ERPConnection.product_line_code.in_(line_codes), ERPSyncJob.data_type == "shipments", ERPSyncJob.status == "failed",
    ).order_by(ERPSyncJob.created_at.desc()).limit(1))
    if failed_sync:
        inputs["customer_performance"] = {
            "state": "partial" if failed_sync.checkpoint else "unavailable", "source_id": str(failed_sync.job_id),
            "last_verified_snapshot_id": (review.data_package or {}).get("snapshot_id"),
            "reason": failed_sync.error_message,
        }
    return inputs


async def audit_input(db, review, lines, cutoff, start, existing):
    ids = [uuid.UUID(value) for value in existing["open_required_finding_ids"]]
    major_ids = await db.scalars(select(AuditFinding.finding_id).where(
        AuditFinding.finding_id.in_(ids), AuditFinding.finding_type == "major_nc",
    ).order_by(AuditFinding.created_at, AuditFinding.finding_id))
    # Earlier audit checklists recorded an uncovered shift before process identifiers were added.
    query = select(AuditPlan).where(
        AuditPlan.audit_category == "internal", AuditPlan.factory_id == review.factory_id,
        AuditPlan.product_line_code.in_(lines), AuditPlan.status != "cancelled", AuditPlan.planned_date <= cutoff,
    ).order_by(AuditPlan.planned_date, AuditPlan.audit_id)
    if start:
        query = query.where(AuditPlan.planned_date >= start)
    uncovered = list(existing["uncovered_scope"])
    for plan in await db.scalars(query):
        for row in plan.checklist:
            if isinstance(row, dict) and row.get("result") == "not_covered" and row.get("shift") and not row.get("process_code"):
                entry = {"audit_id": str(plan.audit_id), "shift": row["shift"]}
                if entry not in uncovered:
                    uncovered.append(entry)
    return existing | {"open_major_finding_ids": [str(value) for value in major_ids], "uncovered_scope": uncovered}


async def previous_actions(db, review, lines, cutoff):
    rows = await db.scalars(select(ReviewOutput).join(ManagementReview).where(
        ReviewOutput.factory_id == review.factory_id, ManagementReview.factory_id == review.factory_id,
        ManagementReview.product_line_code.in_(lines), ManagementReview.review_id != review.review_id,
        ManagementReview.status == "closed", ManagementReview.review_date < review.review_date,
        ReviewOutput.created_at <= cutoff,
    ).order_by(ReviewOutput.created_at, ReviewOutput.output_id))
    counts = {"pending": 0, "in_progress": 0, "completed": 0, "verified": 0}
    items = []
    overdue = []
    for output in rows:
        status = "completed" if output.verified_at and output.verified_at > cutoff.date() else output.status
        counts[status] = counts.get(status, 0) + 1
        items.append({
            "source_output_id": str(output.output_id), "review_id": str(output.review_id), "status": status,
            "responsible_id": str(output.responsible_id) if output.responsible_id else None,
            "due_date": output.due_date.isoformat() if output.due_date else None, "description": output.description,
        })
        if status != "verified" and output.due_date and output.due_date < cutoff.date():
            overdue.append(str(output.output_id))
    return counts | {
        "total_outputs": len(items), "overdue_output_ids": overdue, "items": items,
        "completion_rate": round((counts["verified"] + counts["completed"]) / len(items), 3) if items else 0,
    }


def checklist(review):
    data = (review.workflow_data or {}).get("input_dispositions", {})
    inputs = (review.data_package or {}).get("inputs") or {}
    return [
        {"key": key, "source_type": source, "state": "available" if isinstance(inputs, dict) and key in inputs else "pending"}
        | data.get(key, {}) for key, source in TOPICS.items()
    ]


def apply_manual_update(review, incoming, reviewer):
    data = dict(review.workflow_data or {})
    conflicts = dict(data.get("input_conflicts", {}))
    materials = dict(review.manual_inputs or {})
    package = review.data_package or {}
    current = package.get("inputs", {})
    for key, entry in incoming.items():
        if not isinstance(entry, dict) or "value" not in entry:
            materials[key] = entry
            continue
        if not entry.get("source_ref"):
            raise ValueError("人工材料须提供原始来源凭证")
        if str(entry.get("factory_id")) != str(review.factory_id) or (
            review.product_line_code and entry.get("product_line_code") != review.product_line_code
        ):
            raise ValueError("人工材料必须属于评审工厂和产品线")
        if any(package.get(part) and package[part] != entry.get(part) for part in ("period_start", "period_end")):
            raise ValueError("人工材料与当前快照的统计期间不一致")
        prior = materials.get(key)
        history = (prior or {}).get("history", []) if isinstance(prior, dict) else []
        material = entry | {"recorded_by": str(reviewer), "recorded_at": datetime.now(UTC).isoformat()}
        if isinstance(prior, dict):
            material["history"] = [*history, {key: value for key, value in prior.items() if key != "history"}]
        materials[key] = material
        old = current.get(key) if isinstance(current, dict) else None
        if isinstance(old, dict) and old.get("actual_value") is not None and str(old["actual_value"]) != str(entry["value"]):
            previous = conflicts.get(key)
            conflict = {"state": "unresolved", "system": {"value": old["actual_value"], "source_ref": old.get("source_ref")},
                        "manual": material}
            if previous:
                conflict["history"] = [*previous.get("history", []), {k: v for k, v in previous.items() if k != "history"}]
            conflicts[key] = conflict
    review.workflow_data = data | {"input_conflicts": conflicts}
    return materials


async def find_assessment_source(db, review, request, line_codes):
    if request.source_type == "audit_finding":
        source = await db.scalar(select(AuditFinding.finding_id).join(AuditPlan).where(
            AuditFinding.finding_id == request.risk_id, AuditFinding.factory_id == review.factory_id,
            AuditPlan.factory_id == review.factory_id, AuditPlan.product_line_code.in_(line_codes),
        ))
    elif request.source_type == "complaint":
        source = await db.scalar(select(CustomerComplaint.complaint_id).where(
            CustomerComplaint.complaint_id == request.risk_id, CustomerComplaint.factory_id == review.factory_id,
            CustomerComplaint.product_line_code.in_(line_codes),
        ))
    else:
        source = await db.scalar(select(PLMChangeOrder.change_id).where(
            PLMChangeOrder.change_id == request.risk_id, PLMChangeOrder.factory_id == review.factory_id,
            PLMChangeOrder.product_line_code.in_(line_codes),
        ))
    if not source:
        raise ValueError("风险应对应本评审厂线的现有来源")


def record_input_event(db, review, user_id, action, payload):
    db.add(AuditLog(
        table_name="management_reviews", record_id=review.review_id, factory_id=review.factory_id,
        operated_by=user_id, action=action, changed_fields=payload,
    ))
