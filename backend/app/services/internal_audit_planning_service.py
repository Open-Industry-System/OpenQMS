"""Approved annual planning rules, actual cycle coverage and auditor eligibility."""

import re
from collections import defaultdict
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.services import internal_audit_service as internal


def plan_processes(plan, program, audit_scope=None):
    configured = (program.internal_audit_data or {}).get("process_codes", [])
    checklist = {row.get("process_code") for row in plan.checklist if isinstance(row, dict) and row.get("process_code")}
    named = re.findall(r"(?<![A-Z0-9])OP\d+(?![A-Z0-9])", audit_scope or plan.audit_scope, re.IGNORECASE)
    return set(configured) | checklist | {process.upper() for process in named}


def require_independence(user, plan, processes, team_members=None):
    memberships = plan.team_members if team_members is None else team_members
    owner = any(
        str(row.get("user_id")) == str(user.user_id) and row.get("role") in {"process_owner", "process_responsible"}
        and (not row.get("process_code") or not processes or row["process_code"] in processes)
        for row in memberships if isinstance(row, dict)
    )
    responsible = set((user.auditor_info or {}).get("responsible_processes", []))
    if owner or responsible.intersection(processes):
        raise ValueError("审核员不能审核自己负责的过程")


async def validate_auditor(db, plan, user_id, audit_scope=None, team_members=None):
    if user_id is None:
        raise ValueError("开始审核前须指定合格的审核组长")
    user = await internal.scoped_participant(db, plan, user_id)
    program = await db.get(AuditProgram, plan.program_id)
    info = user.auditor_info or {}
    if not info or info.get("is_auditor") is False or program.audit_type not in info.get("qualifications", []):
        raise ValueError("审核员没有本审核类型的资格")
    try:
        qualification_date = datetime.fromisoformat(info["last_qualification_date"]).date()
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("审核员缺少有效的资格记录日期") from error
    if not 0 <= (date.today() - qualification_date).days <= 365:
        raise ValueError("审核员资格日期无效或已过期")
    processes = plan_processes(plan, program, audit_scope)
    authorized_processes = info.get("process_codes")
    if program.audit_type == "process" and authorized_processes is not None and not processes <= set(authorized_processes):
        raise ValueError("审核员没有相关制造过程的资格")
    require_independence(user, plan, processes, team_members)


async def qualification_history(db, auditor, year, line_codes, factory_ids):
    query = select(AuditPlan).where(
        AuditPlan.audit_category == "internal", AuditPlan.status == "completed",
        AuditPlan.actual_date.between(date(year, 1, 1), date(year, 12, 31)),
    )
    if line_codes is not None:
        query = query.where(AuditPlan.product_line_code.in_(line_codes))
    if factory_ids is not None:
        query = query.where(AuditPlan.factory_id.in_(factory_ids))
    ids = []
    for plan in await db.scalars(query.order_by(AuditPlan.actual_date, AuditPlan.audit_id)):
        if plan.lead_auditor == auditor.user_id or any(
            str(row.get("user_id")) == str(auditor.user_id) and row.get("role") in {"auditor", "lead_auditor"}
            for row in plan.team_members if isinstance(row, dict)
        ):
            ids.append(str(plan.audit_id))
    logs = await db.scalars(select(AuditLog).where(
        AuditLog.table_name == "users", AuditLog.record_id == auditor.user_id, AuditLog.action == "UPDATE",
        AuditLog.changed_fields.has_key("auditor_info"),
    ).order_by(AuditLog.operated_at, AuditLog.log_id))
    versions = []
    for event in logs:
        after = event.changed_fields["auditor_info"]["after"]
        if after is not None:
            versions.append(after | {"recorded_at": event.operated_at.isoformat(), "approved_by": str(event.operated_by)})
    return {
        "annual_audit_count": len(ids), "completed_audit_ids": ids, "versions": versions,
        "minimum_annual_audits": (auditor.auditor_info or {}).get("minimum_annual_audits"),
    }


async def lock_program(db, program):
    current = await db.scalar(select(AuditProgram).where(
        AuditProgram.program_id == program.program_id, AuditProgram.audit_type != "customer",
    ).with_for_update().execution_options(populate_existing=True))
    if current is None:
        raise ValueError("内部审核方案不存在")


async def save_program_revision(db, program, request, user_id):
    await lock_program(db, program)
    if (request.decision == "add_audit") != bool(request.additional_date):
        raise ValueError("追加审核须记录计划日期，保留计划时无需追加日期")
    data = dict(program.internal_audit_data or {})
    revisions = data.get("revisions", [])
    payload = request.model_dump(mode="json")
    for prior in revisions:
        if all(prior.get(key) == value for key, value in payload.items()):
            return prior
    revision_id = str(uuid4())
    revision = payload | {
        "revision_id": revision_id, "approved_by": str(user_id), "approved_at": datetime.now(UTC).isoformat(),
        "previous": {"scope": program.scope, "criteria": program.criteria, "status": program.status},
    }
    if request.additional_date:
        next_plan = AuditPlan(
            audit_id=uuid4(), plan_no=f"IA-{request.additional_date.year}-{uuid4().hex[:12].upper()}",
            program_id=program.program_id, factory_id=program.factory_id, product_line_code=program.product_line_code,
            audit_category="internal", audit_scope=f"{program.scope} / {request.process_code}",
            audit_criteria=program.criteria, planned_date=request.additional_date,
            checklist=[], team_members=[], status="planned", created_by=user_id,
            internal_audit_data={"program_revision_id": revision_id},
        )
        db.add(next_plan)
        revision["additional_audit_id"] = str(next_plan.audit_id)
        internal.add_event(db, next_plan, user_id, "CREATE", {"program_revision_id": revision_id})
        if program.status == "completed":
            program.status = "active"
    program.internal_audit_data = data | {"revisions": [*revisions, revision]}
    db.add(AuditLog(
        table_name="audit_programs", record_id=program.program_id, factory_id=program.factory_id,
        action="UPDATE", changed_fields={"approved_revision": revision}, operated_by=user_id,
    ))
    await db.commit()
    return revision


async def approve_shift_rule(db, program, request, user_id):
    await lock_program(db, program)
    if program.audit_type != "process" or any(
        not shift.strip() or amount <= 0 for shift, amount in request.minimum_audits_per_shift.items()
    ):
        raise ValueError("仅过程审核可批准有效的班次与最少频次")
    data = dict(program.internal_audit_data or {})
    rules = data.get("shift_rules", [])
    if any(row["process_code"] == request.process_code and (
        row["customer_requirement_revision"] == request.customer_requirement_revision
        or row["effective_on"] == request.effective_on.isoformat()
    ) for row in rules):
        raise ValueError("班次规则版本和生效日期必须唯一")
    rule = request.model_dump(mode="json") | {"approved_by": str(user_id), "approved_at": datetime.now(UTC).isoformat()}
    program.internal_audit_data = data | {"shift_rules": [*rules, rule]}
    db.add(AuditLog(
        table_name="audit_programs", record_id=program.program_id, factory_id=program.factory_id,
        action="UPDATE", changed_fields={"shift_rule": rule}, operated_by=user_id,
    ))
    await db.commit()
    return rule


def valid_sample(sample, plan, process, shift, cycle_from, cycle_until):
    if not isinstance(sample, dict):
        return False
    try:
        taken = datetime.fromisoformat(sample["taken_at"])
        UUID(sample["examiner_id"])
    except (KeyError, TypeError, ValueError):
        return False
    return bool(
        taken.tzinfo is not None and cycle_from <= taken.date() <= cycle_until
        and sample.get("factory_id") == str(plan.factory_id)
        and sample.get("product_line_code") == plan.product_line_code
        and sample.get("process_code", process) == process and sample.get("shift") == shift
        and sample.get("sample_id") and sample.get("evidence_refs")
    )


async def cycle_coverage(db, program, line_code, process_codes, start_year, end_year, as_of=None, policy_version=None):
    if not 1900 <= start_year <= end_year <= 9999:
        raise ValueError("审核周期年份无效")
    start = date(start_year, 1, 1)
    through = min(as_of or date(end_year, 12, 31), date(end_year, 12, 31))
    scope = select(AuditPlan).join(AuditProgram, AuditProgram.program_id == AuditPlan.program_id).where(
        AuditPlan.audit_category == "internal", AuditPlan.factory_id == program.factory_id,
        AuditPlan.product_line_code == line_code, AuditProgram.audit_type == program.audit_type,
        AuditProgram.program_year.between(start_year, end_year), AuditPlan.status != "cancelled",
        AuditPlan.planned_date.between(start, date(end_year, 12, 31)),
    ).order_by(AuditPlan.actual_date, AuditPlan.audit_id)
    sampled = defaultdict(set)
    planned_shifts = defaultdict(set)
    codes = set(process_codes)
    for plan in await db.scalars(scope):
        for row in plan.checklist:
            process, shift = internal.scope_key(row)
            if process not in codes:
                continue
            if shift:
                planned_shifts[process].add(shift)
            if (not plan.actual_date or not start <= plan.actual_date <= through
                    or plan.status not in {"in_progress", "completed", "suspended"}
                    or row.get("result") not in {"conforming", "nonconforming", "符合", "不符合"}):
                continue
            if program.audit_type == "process":
                proven = any(valid_sample(sample, plan, process, shift, start, through) for sample in row.get("samples", []))
                if proven:
                    sampled[process, shift].add(str(plan.audit_id))
            elif row.get("evidence") or any(
                valid_sample(sample, plan, process, shift, start, through) for sample in row.get("samples", [])
            ):
                sampled[process, None].add(str(plan.audit_id))
    rows = []
    applied_versions = set()
    rules = (program.internal_audit_data or {}).get("shift_rules", [])
    for process in dict.fromkeys(process_codes):
        eligible_rules = [row for row in rules if row["process_code"] == process and date.fromisoformat(row["effective_on"]) <= through]
        active = max(eligible_rules, key=lambda row: row["effective_on"], default=None)
        if active:
            applied_versions.add(active["customer_requirement_revision"])
        if policy_version is not None and (active is None or active["customer_requirement_revision"] != policy_version):
            raise ValueError("指定的客户要求版本在该日期未生效")
        if program.audit_type == "process":
            minimums = active["minimum_audits_per_shift"] if active else {shift: 1 for shift in sorted(planned_shifts[process])}
        else:
            minimums = {None: 1}
        for shift, minimum in minimums.items():
            ids = sorted(sampled[process, shift])
            rows.append({
                "process_code": process, "shift": shift, "completed_count": len(ids), "minimum_audit_count": minimum,
                "audit_ids": ids, "status": "covered" if len(ids) >= minimum else "missing",
                "policy_version": active["customer_requirement_revision"] if active else None,
            })
    return {
        "cycle_start_year": start_year, "cycle_end_year": end_year, "as_of": through.isoformat(),
        "policy_version": next(iter(applied_versions)) if len(applied_versions) == 1 else None, "items": rows,
    }
