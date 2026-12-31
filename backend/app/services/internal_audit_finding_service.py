"""Internal audit finding provenance, follow-up and effectiveness verification."""

import re
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.capa import CAPAEightD
from app.services import audit_service, internal_audit_service as internal


async def lock_finding(db, plan, finding):
    await internal.lock_plan(db, plan)
    internal.require_editable(plan)
    current = await db.scalar(
        select(AuditFinding).where(
            AuditFinding.finding_id == finding.finding_id, AuditFinding.audit_id == plan.audit_id,
            AuditFinding.factory_id == plan.factory_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if current is None or current.status == "closed":
        raise ValueError("已结案的审核发现项须通过复审修订")
    return current


async def create_finding(db, plan, request, user_id):
    await internal.lock_plan(db, plan)
    if plan.status != "in_progress":
        raise ValueError("仅执行中的内部审核可新增发现项")
    evidence = [*request.evidence, *[{"reference": ref} for ref in request.evidence_refs]]
    number = (request.finding_no or "").strip()
    criterion = (request.clause_ref or "").strip()
    if not criterion or not request.description.strip() or not evidence:
        raise ValueError("发现项须记录适用准则、现场事实及证据")
    approved = re.split(r"\s*/\s*|\n", plan.audit_criteria)
    scoped_clauses = [
        str(row.get("clause", "")) for row in plan.checklist
        if row.get("basis_status") != "draft" and row.get("result") != "not_applicable"
    ]
    base = criterion.split("§", 1)[0].strip()
    if base not in {*approved, *scoped_clauses} and not any(
        entry and criterion.startswith(f"{entry} ") for entry in (*approved, *scoped_clauses)
    ):
        raise ValueError("发现项准则须来自本次审核的适用准则")
    for entry in evidence:
        if (not str(entry.get("reference") or "").strip()
                or entry.get("factory_id", str(plan.factory_id)) != str(plan.factory_id)
                or entry.get("product_line_code", plan.product_line_code) != plan.product_line_code):
            raise ValueError("发现项证据须有编号且属于审核工厂与产品线")
    if request.assignee_id:
        assignee = await internal.scoped_participant(db, plan, request.assignee_id)
        if await get_user_permission(assignee, Module.AUDIT, db) < PermissionLevel.EDIT:
            raise ValueError("整改责任人须有内部审核编辑权限")
    if number:
        previous = await db.scalar(select(AuditFinding).where(
            AuditFinding.audit_id == plan.audit_id, AuditFinding.internal_audit_data["finding_no"].astext == number,
        ))
        if previous:
            if (previous.finding_type == request.finding_type and previous.description == request.description
                    and previous.clause_ref == request.clause_ref
                    and (previous.internal_audit_data or {}).get("evidence") == evidence):
                return previous
            raise ValueError("相同发现项编号须登记正式更正")
    data = request.model_dump(mode="json", exclude_none=True, include={"process_code", "shift", "lot_no", "assignee_id"})
    return await audit_service.create_audit_finding(
        db, audit_id=plan.audit_id, clause_ref=request.clause_ref, finding_type=request.finding_type,
        description=request.description, root_cause=request.root_cause, correction=request.correction,
        corrective_action=request.corrective_action, due_date=request.due_date,
        user_id=user_id, factory_id=plan.factory_id,
        internal_audit_data=data | {"evidence": evidence, "finding_no": number or str(uuid4())},
    )


async def update_follow_up(db, plan, finding, request, user_id):
    await lock_finding(db, plan, finding)
    data = dict(finding.internal_audit_data or {})
    previous = data.get("follow_up", {})
    if not request.action_required and finding.finding_type in {"major_nc", "minor_nc"}:
        raise ValueError("不符合项必须落实整改")
    if request.action_required:
        if not request.assignee_id or not request.due_date or not (request.next_action or "").strip():
            raise ValueError("整改任务须明确责任人、期限和下一步")
    if request.assignee_id:
        assignee = await internal.scoped_participant(db, plan, request.assignee_id)
        if request.action_required and await get_user_permission(assignee, Module.AUDIT, db) < PermissionLevel.EDIT:
            raise ValueError("整改责任人须有内部审核编辑权限")
    assignment = request.model_dump(mode="json")
    if previous and all(previous.get(key) == value for key, value in assignment.items()):
        return previous
    if previous and previous["assignee_id"] != assignment["assignee_id"] and not (request.reason or "").strip():
        raise ValueError("改派须说明原因")
    history = previous.get("assignment_history", [])
    entry = {
        "previous_assignee_id": previous.get("assignee_id"), "assignee_id": assignment["assignee_id"],
        "due_date": assignment["due_date"], "reason": request.reason, "changed_by": str(user_id),
        "changed_at": datetime.now(UTC).isoformat(),
    }
    task = assignment | {
        "task_id": previous.get("task_id") or str(uuid4()), "assignment_history": [*history, entry],
        "reminders": previous.get("reminders", []),
    }
    finding.internal_audit_data = data | {"follow_up": task, "assignee_id": assignment["assignee_id"]}
    finding.due_date = request.due_date
    internal.add_event(db, finding, user_id, "UPDATE", {"follow_up": task})
    await db.commit()
    return task


async def remind_follow_up(db, plan, finding, request_id, user_id):
    await lock_finding(db, plan, finding)
    data = dict(finding.internal_audit_data or {})
    task = data.get("follow_up")
    if not task or not task["action_required"]:
        raise ValueError("此发现项没有待处理的整改任务")
    reminders = task.get("reminders", [])
    for previous in reminders:
        if previous["request_id"] == request_id:
            return previous
    result = {
        "request_id": request_id, "reminder_id": str(uuid4()), "task_id": task["task_id"],
        "reminded_by": str(user_id), "reminded_at": datetime.now(UTC).isoformat(),
        "assignee_id": task["assignee_id"],
    }
    finding.internal_audit_data = data | {"follow_up": task | {"reminders": [*reminders, result]}}
    internal.add_event(db, finding, user_id, "CREATE", {"follow_up_reminder": result})
    await db.commit()
    return result


def verification_passed(finding, request):
    criteria = request.criteria
    implementation = request.implementation
    release_check = request.release_block_check
    if (criteria.lower_limit_mm > criteria.upper_limit_mm
            or not implementation.get("document_no") or not implementation.get("version")
            or not implementation.get("reference") or not release_check.get("reference")
            or release_check.get("blocked_before_inspection") is not True):
        return False
    data = finding.internal_audit_data or {}
    if ((data.get("process_code") and data["process_code"] != criteria.process_code)
            or (data.get("shift") and data["shift"] != criteria.shift)):
        return False
    distinct = set()
    try:
        effective = date.fromisoformat(implementation["effective_date"])
        for record in request.records:
            key = record["changeover_id"]
            measured = datetime.fromisoformat(record["measured_at"])
            actual = record.get("outer_diameter_mm")
            if (not isinstance(key, str) or not key.strip() or key in distinct or measured.tzinfo is None
                    or measured.date() < effective or record.get("process_code") != criteria.process_code
                    or record.get("shift") != criteria.shift or record.get("spec_revision") != criteria.spec_revision
                    or not record.get("reference") or type(actual) not in {int, float}
                    or not criteria.lower_limit_mm <= actual <= criteria.upper_limit_mm):
                return False
            distinct.add(key)
    except (KeyError, ValueError, TypeError):
        return False
    return len(distinct) >= criteria.minimum_changeovers


async def verify_finding(db, plan, finding, request, user_id):
    await lock_finding(db, plan, finding)
    data = dict(finding.internal_audit_data or {})
    if str(user_id) == data.get("assignee_id"):
        raise PermissionError("整改责任人不能独立验证自己的整改")
    verifier = await internal.scoped_participant(db, plan, user_id)
    info = verifier.auditor_info or {}
    if not info or info.get("is_auditor") is False or request.criteria.process_code in info.get("responsible_processes", []):
        raise PermissionError("审核员须对整改过程保持独立")
    passed = verification_passed(finding, request)
    result = request.model_dump(mode="json") | {
        "verification_id": str(uuid4()), "verified_by": str(user_id), "verified_at": datetime.now(UTC).isoformat(),
        "result": "passed" if passed else "failed",
    }
    finding.internal_audit_data = data | {"verifications": [*data.get("verifications", []), result]}
    if not passed:
        finding.status = "in_progress"
    internal.add_event(db, finding, user_id, "UPDATE", {"effectiveness_verification": result})
    await db.commit()
    return result


async def scoped_capa(db, plan, capa_id):
    capa = await db.get(CAPAEightD, capa_id, with_for_update=True) if capa_id else None
    if not capa or capa.factory_id != plan.factory_id or capa.product_line_code != plan.product_line_code:
        raise ValueError("关联 8D 必须属于同一工厂和产品线")
    return capa


async def link_capa(db, plan, finding, capa_id, user_id):
    finding = await lock_finding(db, plan, finding)
    await audit_service.authorized_finding_capa(db, plan, capa_id, user_id, PermissionLevel.VIEW)
    if finding.capa_ref_id == capa_id:
        return finding
    if finding.capa_ref_id is not None:
        raise ValueError("发现项已关联 8D")
    linked_finding = await db.scalar(select(AuditFinding.finding_id).where(AuditFinding.capa_ref_id == capa_id).limit(1))
    if linked_finding:
        raise ValueError("该 8D 已关联其他发现项")
    finding.capa_ref_id = capa_id
    internal.add_event(db, finding, user_id, "UPDATE", {"capa_ref_id": {"before": None, "after": str(capa_id)}})
    await db.commit()
    await db.refresh(finding)
    return finding


async def close_finding(db, plan, finding, user_id):
    await lock_finding(db, plan, finding)
    if internal.action_required(finding):
        attempts = (finding.internal_audit_data or {}).get("verifications", [])
        if (not finding.root_cause or not finding.corrective_action
                or not attempts or attempts[-1]["result"] != "passed"):
            raise ValueError("结案前须登记原因、纠正措施与独立验证通过的记录")
        if finding.finding_type == "major_nc":
            capa = await scoped_capa(db, plan, finding.capa_ref_id)
            if capa.status != "D8_CLOSURE":
                raise ValueError("重大不符合项的关联 8D 尚未结案")
    previous = finding.status
    finding.status = "closed"
    finding.closed_at = datetime.now(UTC)
    internal.add_event(db, finding, user_id, "TRANSITION", {
        "status": {"before": previous, "after": "closed"}, "closed_at": finding.closed_at.isoformat(),
    })
    await db.commit()
    await db.refresh(finding)
    return finding


async def current_tasks(db, user_id, as_of, factory_ids, product_line_codes):
    task_data = AuditFinding.internal_audit_data["follow_up"]
    conditions = [
        AuditPlan.audit_category == "internal", AuditPlan.status.in_(["in_progress", "suspended"]),
        AuditFinding.factory_id == AuditPlan.factory_id, AuditFinding.status != "closed",
        task_data["assignee_id"].astext == str(user_id), task_data["action_required"].as_boolean().is_(True),
    ]
    if factory_ids is not None:
        conditions.append(AuditPlan.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        conditions.append(AuditPlan.product_line_code.in_(product_line_codes))
    findings = await db.scalars(select(AuditFinding).join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id).where(
        *conditions,
    ).order_by(AuditFinding.due_date, AuditFinding.finding_id))
    tasks = []
    day = (as_of or datetime.now(UTC)).date().isoformat()
    for finding in findings:
        internal_data = finding.internal_audit_data or {}
        task = internal_data["follow_up"]
        path = f"/internal-audits/{finding.audit_id}"
        tasks.append({
            "id": task["task_id"], "source_id": str(finding.finding_id), "owner_id": str(user_id),
            "source_type": "internal_audit", "title": internal_data.get("finding_no") or "内部审核整改",
            "due_date": task["due_date"], "action": task["next_action"], "detail_url": path, "target_path": path,
            "task_kind": "internal_audit", "task_id": task["task_id"], "record_url": path,
            "reason": task["next_action"], "status": "overdue" if task["due_date"] < day else "pending",
        })
    return tasks
