"""Internal audit evidence, signed versions and closure."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import or_, select

from app.core.factory_scope import get_user_factory_ids, get_user_product_line_codes
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.factory import UserFactory
from app.models.role import UserProductLine
from app.models.user import User
from app.services import audit_service


async def lock_plan(db, plan):
    current = await db.scalar(
        select(AuditPlan).where(AuditPlan.audit_id == plan.audit_id, AuditPlan.audit_category == "internal")
        .with_for_update().execution_options(populate_existing=True)
    )
    if current is None:
        raise ValueError("内部审核不存在")
    return current


def require_editable(plan):
    if plan.status in {"cancelled", "completed"}:
        raise ValueError("已结案或取消的内部审核须通过复审修订")


def add_event(db, record, user_id, action, changed):
    key = record.finding_id if isinstance(record, AuditFinding) else record.audit_id
    db.add(AuditLog(
        table_name=record.__tablename__, record_id=key, operated_by=user_id,
        factory_id=record.factory_id, action=action, changed_fields=changed,
    ))


async def scoped_participant(db, plan, user_id):
    member = await db.get(User, user_id)
    if not member or not member.is_active:
        raise ValueError("审核参与人不存在或已停用")
    factories = await get_user_factory_ids(member, db) or ([member.factory_id] if member.factory_id else [])
    lines = await get_user_product_line_codes(member, db, factories)
    tenant_wide = member.role_definition and member.role_definition.bypass_row_level_security
    if not tenant_wide and (plan.factory_id not in factories or (
        plan.product_line_code is not None and plan.product_line_code not in lines
    )):
        raise ValueError("审核参与人必须属于审核工厂及产品线")
    return member


async def list_participants(db, plan):
    assigned_factory = select(UserFactory.user_id).where(
        UserFactory.user_id == User.user_id, UserFactory.factory_id == plan.factory_id,
    ).exists()
    query = select(User.user_id, User.username, User.display_name).where(
        User.is_active.is_(True), or_(User.factory_id == plan.factory_id, assigned_factory),
    )
    if plan.product_line_code is not None:
        query = query.where(select(UserProductLine.user_id).where(
            UserProductLine.user_id == User.user_id, UserProductLine.product_line_code == plan.product_line_code,
        ).exists())
    return [dict(row) for row in (await db.execute(query.order_by(User.display_name, User.username))).mappings()]


async def validate_checklist(db, plan, checklist, *, revision=False):
    program = await db.get(AuditProgram, plan.program_id)
    previous = {row.get("item_no"): row for row in plan.checklist if isinstance(row, dict) and row.get("item_no")}
    seen_items = set()
    seen_samples = set()
    for row in checklist:
        if not isinstance(row, dict):
            raise ValueError("检查表项目必须是记录")
        item_no = row.get("item_no")
        if item_no:
            if not isinstance(item_no, str):
                raise ValueError("检查表项目编号须是文本")
            if item_no in seen_items:
                raise ValueError("检查表项目编号重复")
            seen_items.add(item_no)
        if row.get("audit_type") and row["audit_type"] != program.audit_type:
            raise ValueError("检查表类型必须与审核方案一致")
        if row.get("basis_status") == "draft":
            raise ValueError("检查表只能使用已批准准则")
        if program.audit_type != "product" and row.get("evidence_type") == "routine_iqc":
            raise ValueError("常规产品检验不能充当体系或过程审核证据")
        original = previous.get(item_no)
        if original and not revision:
            for basis in ("audit_type", "template_id", "template_version", "clause", "basis_status"):
                if basis in original and row.get(basis) != original[basis]:
                    raise ValueError("已采样检查表的准则只能通过批准修订")
        if row.get("result") in {"not_applicable", "不适用"} and not str(row.get("reason") or "").strip():
            raise ValueError("标记不适用时须记录原因")
        if row.get("result") == "not_covered":
            if revision and "samples" not in row and not row.get("evidence") and not row.get("limitation_reason"):
                continue
            if row.get("samples") or not row.get("limitation_reason") or not row.get("follow_up_due_date"):
                raise ValueError("未覆盖项目须保存限制原因与跟进日期")
            try:
                date.fromisoformat(row["follow_up_due_date"])
            except (ValueError, TypeError) as error:
                raise ValueError("补审期限格式无效") from error
            continue
        if "samples" not in row:
            continue
        samples = row["samples"]
        if not isinstance(samples, list):
            raise ValueError("检查表样本须是列表")
        if row.get("result") in {"conforming", "nonconforming", "符合", "不符合"} and not samples:
            raise ValueError("检查结论须有实际取样记录")
        for sample in samples:
            if not isinstance(sample, dict):
                raise ValueError("样本必须是记录")
            key = sample.get("sample_id")
            if not isinstance(key, str) or not key.strip() or key in seen_samples:
                raise ValueError("样本编号不能为空或重复")
            if (sample.get("factory_id") != str(plan.factory_id)
                    or sample.get("product_line_code") != plan.product_line_code
                    or sample.get("shift") != row.get("shift")
                    or sample.get("process_code", row.get("process_code")) != row.get("process_code")):
                raise ValueError("样本须属于审核工厂、产品线和实际班次")
            references = sample.get("evidence_refs")
            if (not isinstance(references, list) or not references
                    or not all(isinstance(ref, str) and ref.strip() for ref in references)
                    or not sample.get("examiner_id") or not sample.get("taken_at")):
                raise ValueError("样本须记录证据编号、审核员与取样时间")
            try:
                examiner = UUID(sample["examiner_id"])
                date_taken = datetime.fromisoformat(sample["taken_at"])
            except (ValueError, TypeError) as error:
                raise ValueError("样本审核员与取样时间格式无效") from error
            if date_taken.tzinfo is None:
                raise ValueError("样本时间须包含时区")
            await scoped_participant(db, plan, examiner)
            seen_samples.add(key)
    if plan.status != "planned" and not revision and any(
        item_no not in seen_items and (row.get("samples") or row.get("evidence")) for item_no, row in previous.items()
    ):
        raise ValueError("须通过批准修订移除已取证的检查项")


async def change_criteria(db, plan, request, user_id):
    await lock_plan(db, plan)
    require_editable(plan)
    await validate_checklist(db, plan, request.checklist, revision=True)
    data = dict(plan.internal_audit_data or {})
    change = request.model_dump(mode="json") | {
        "revision_id": str(uuid4()), "approved_by": str(user_id), "approved_at": datetime.now(UTC).isoformat(),
        "previous": {"audit_criteria": plan.audit_criteria, "checklist": plan.checklist},
    }
    data["criteria_revisions"] = [*data.get("criteria_revisions", []), change]
    plan.audit_criteria = request.audit_criteria
    plan.checklist = request.checklist
    plan.internal_audit_data = data
    add_event(db, plan, user_id, "UPDATE", {"criteria_revision": change})
    await db.commit()
    return change


async def plan_findings(db, plan):
    return list(await db.scalars(select(AuditFinding).where(
        AuditFinding.audit_id == plan.audit_id, AuditFinding.factory_id == plan.factory_id,
    ).order_by(AuditFinding.created_at, AuditFinding.finding_id)))


def scope_key(item):
    if isinstance(item, dict):
        process, shift = item.get("process_code"), item.get("shift")
        if isinstance(process, str) and isinstance(shift, str):
            return process, shift
    return None, None


def coverage_from_checklist(plan, cutoff=None):
    examined = set()
    uncovered = set()
    for row in plan.checklist:
        key = scope_key(row)
        if not all(key):
            continue
        samples = row.get("samples") or []
        evidence = bool(samples or row.get("evidence"))
        if cutoff and samples:
            evidence = any(
                str(sample.get("taken_at") or "")[:10] <= cutoff.isoformat()
                for sample in samples if isinstance(sample, dict) and sample.get("taken_at")
            )
        if row.get("result") in {"conforming", "nonconforming", "符合", "不符合"} and evidence:
            examined.add(key)
        elif row.get("result") not in {"not_applicable", "不适用"}:
            uncovered.add(key)
    return examined - uncovered, uncovered


def reports(plan):
    return (plan.internal_audit_data or {}).get("reports", [])


def latest_published_report(plan):
    return next((report for report in reversed(reports(plan)) if report["status"] == "published"), None)


async def add_report(db, plan, request, user_id):
    await lock_plan(db, plan)
    if plan.status != "in_progress":
        raise ValueError("仅执行中的内部审核可起草报告")
    if request.criteria_version != plan.audit_criteria:
        raise ValueError("审核报告须引用当前批准的准则")
    if plan.actual_date and request.report_date < plan.actual_date:
        raise ValueError("报告日期不能早于审核日期")
    payload = request.model_dump(mode="json")
    actual = [scope_key(row) for row in payload["actual_scope"]]
    missing = [scope_key(row) for row in payload["uncovered_scope"]]
    examined, uncovered = coverage_from_checklist(plan)
    if (len(actual) != len(set(actual)) or len(missing) != len(set(missing))
            or set(actual) != examined or set(missing) != uncovered):
        raise ValueError("报告范围须与检查表中的实际取证和未覆盖范围一致")
    for row in payload["uncovered_scope"]:
        if date.fromisoformat(row["follow_up_due_date"]) < request.report_date:
            raise ValueError("补审期限不能早于报告日期")
        row["follow_up_task_id"] = str(uuid4())
        if not plan.lead_auditor:
            raise ValueError("未覆盖项目须确定补审责任人")
        row["follow_up_owner_id"] = str(plan.lead_auditor)
    findings = await plan_findings(db, plan)
    if set(request.finding_ids) != {row.finding_id for row in findings} or len(request.finding_ids) != len(findings):
        raise ValueError("报告须完整列出本次审核的发现项")
    existing = reports(plan)
    last = latest_published_report(plan)
    if last and (request.supersedes_version != last["version"] or not (request.change_reason or "").strip()):
        raise ValueError("更正报告须标明前一签发版本与更正原因")
    if not last and request.supersedes_version:
        raise ValueError("指定的前一签发报告不存在")
    draft = existing[-1] if existing and existing[-1]["status"] == "draft" else None
    report = payload | {
        "version": draft["version"] if draft else len(existing) + 1, "status": "draft", "drafted_by": str(user_id),
        "drafted_at": datetime.now(UTC).isoformat(),
    }
    history = existing[:-1] if draft else existing
    plan.internal_audit_data = dict(plan.internal_audit_data or {}) | {"reports": [*history, report]}
    add_event(db, plan, user_id, "UPDATE" if draft else "CREATE", {"report_version": report["version"]})
    await db.commit()
    return report


async def publish_report(db, plan, version, request, user_id):
    await lock_plan(db, plan)
    if plan.status != "in_progress":
        raise ValueError("仅执行中的内部审核可签发报告")
    if plan.lead_auditor != user_id:
        raise PermissionError("仅本次审核的组长可签发报告")
    history = reports(plan)
    current = next((report for report in history if report["version"] == version), None)
    if current is None:
        raise ValueError("审核报告版本不存在")
    if current["status"] == "published":
        return current
    findings = await plan_findings(db, plan)
    examined, uncovered = coverage_from_checklist(plan)
    if ({str(row.finding_id) for row in findings} != set(current["finding_ids"])
            or {scope_key(row) for row in current["actual_scope"]} != examined
            or {scope_key(row) for row in current["uncovered_scope"]} != uncovered
            or current["criteria_version"] != plan.audit_criteria):
        raise ValueError("发现项、覆盖范围或准则已变化，须更新报告后签发")
    for recipient in set(request.recipient_ids):
        await scoped_participant(db, plan, recipient)
    signed = current | {
        "status": "published", "published_by": str(user_id), "published_at": datetime.now(UTC).isoformat(),
        "recipient_ids": [str(recipient) for recipient in dict.fromkeys(request.recipient_ids)],
        "checklist": plan.checklist,
        "findings_snapshot": [{"finding_id": str(row.finding_id), "finding_type": row.finding_type,
            "clause_ref": row.clause_ref, "description": row.description,
            "finding_no": (row.internal_audit_data or {}).get("finding_no"),
            "evidence": (row.internal_audit_data or {}).get("evidence", [])} for row in findings],
    }
    plan.internal_audit_data = dict(plan.internal_audit_data or {}) | {
        "reports": [signed if row["version"] == version else row for row in history],
    }
    add_event(db, plan, user_id, "UPDATE", {"published_report_version": version})
    await db.commit()
    return signed


def action_required(finding):
    return finding.finding_type in {"major_nc", "minor_nc"} or bool(
        (finding.internal_audit_data or {}).get("follow_up", {}).get("action_required")
    )


async def evidence_snapshot(db, fields, cutoff, period_from=None):
    if period_from and period_from > cutoff:
        raise ValueError("统计开始日期不能晚于截止日期")
    plans = await db.scalars(select(AuditPlan).where(
        AuditPlan.audit_category == "internal", AuditPlan.status != "cancelled", *fields,
        AuditPlan.planned_date <= cutoff,
    ).order_by(AuditPlan.planned_date, AuditPlan.audit_id))
    planned_scope = []
    actual_scope = []
    missing_scope = []
    plan_ids = []
    for plan in plans:
        if period_from and (plan.actual_date or plan.planned_date) < period_from:
            continue
        plan_ids.append(plan.audit_id)
        examined, uncovered = coverage_from_checklist(plan, cutoff)
        if not plan.actual_date or plan.actual_date > cutoff:
            examined = set()
        for process, shift in sorted({scope_key(item) for item in plan.checklist if all(scope_key(item))}):
            scope_entry = {"audit_id": str(plan.audit_id), "process_code": process, "shift": shift}
            planned_scope.append(scope_entry)
            if (process, shift) in examined:
                actual_scope.append(scope_entry)
            elif (process, shift) in uncovered or plan.planned_date <= cutoff:
                missing_scope.append(scope_entry)
    rows = await db.scalars(select(AuditFinding).join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id).where(
        AuditFinding.audit_id.in_(plan_ids), AuditFinding.factory_id == AuditPlan.factory_id,
    ).order_by(AuditFinding.created_at, AuditFinding.finding_id))
    eligible = [row for row in rows if row.created_at.date() <= cutoff
                and (period_from is None or row.created_at.date() >= period_from)]
    closed = {
        row.finding_id for row in eligible if row.closed_at and row.closed_at.date() <= cutoff
    }
    required = [row for row in eligible if action_required(row)]
    pending = [row for row in required if row.finding_id not in closed]
    closed_required = len(required) - len(pending)
    return {
        "as_of": cutoff.isoformat(), "period_from": period_from.isoformat() if period_from else None,
        "total_findings": len(eligible), "closed_findings": len(closed), "open_findings": len(eligible) - len(closed),
        "source_finding_ids": [str(row.finding_id) for row in eligible],
        "required_findings": len(required), "closed_required_findings": closed_required,
        "open_required_finding_ids": [str(row.finding_id) for row in pending],
        "closure_rate": round(closed_required / len(required), 3) if required else 0,
        "planned_coverage": planned_scope, "actual_coverage": actual_scope, "uncovered_scope": missing_scope,
        "overdue_findings": [str(row.finding_id) for row in pending if row.due_date and row.due_date < cutoff],
    }


async def complete_plan(db, plan, report_version, user_id):
    await lock_plan(db, plan)
    if plan.status != "in_progress":
        raise ValueError("仅执行中的内部审核可结案")
    report = latest_published_report(plan)
    if report is None or report["version"] != report_version or report["uncovered_scope"]:
        raise ValueError("须选择最新且覆盖完整的已签发报告才能结案")
    if any(row["status"] == "draft" for row in reports(plan)):
        raise ValueError("须先处理未签发的报告版本")
    current_findings = await plan_findings(db, plan)
    if {str(row.finding_id) for row in current_findings} != set(report["finding_ids"]):
        raise ValueError("发现项已变化，须更新并签发报告")
    if any(action_required(row) and row.status != "closed" for row in current_findings):
        raise ValueError("须完成所有必需的整改与有效性验证")
    if any(row.finding_type in {"observation", "ofi"} and row.status != "closed"
           and not (row.internal_audit_data or {}).get("follow_up", {}).get("assessment") for row in current_findings):
        raise ValueError("观察项和改进机会须先记录评估结论")
    signed_facts = {row["finding_id"]: (row["finding_type"], row["clause_ref"], row["description"])
                    for row in report["findings_snapshot"]}
    if plan.checklist != report["checklist"] or plan.audit_criteria != report["criteria_version"] or any(
        (row.finding_type, row.clause_ref, row.description) != signed_facts[str(row.finding_id)]
        for row in current_findings
    ):
        raise ValueError("检查表、准则或发现项事实已变化，须修订并重新签发报告")
    data = dict(plan.internal_audit_data or {}) | {
        "closed_report_version": report_version, "closed_by": str(user_id), "closed_at": datetime.now(UTC).isoformat(),
    }
    plan.internal_audit_data = data
    return await change_status(db, plan, "completed", user_id, {
        "closed_report_version": report_version, "closed_at": data["closed_at"],
    })


async def change_status(db, plan, status, user_id, fields):
    previous = plan.status
    plan.status = status
    add_event(db, plan, user_id, "TRANSITION", {"status": {"before": previous, "after": status}, **fields})
    program = await db.get(AuditProgram, plan.program_id, with_for_update=True)
    if program:
        await audit_service._update_program_status(db, program)
    await db.commit()
    await db.refresh(plan)
    return plan


async def create_reaudit(db, plan, request, user_id):
    await lock_plan(db, plan)
    if plan.status != "completed":
        raise ValueError("仅已结案内部审核可登记关联复审")
    if request.related_finding_id and request.related_finding_id not in {
        row.finding_id for row in await plan_findings(db, plan)
    }:
        raise ValueError("关联发现项必须属于原审核")
    known_version = (plan.internal_audit_data or {}).get("closed_report_version")
    if known_version is not None and known_version != request.previous_report_version:
        raise ValueError("前次结案报告版本不匹配")
    request_data = request.model_dump(mode="json")
    data = dict(plan.internal_audit_data or {})
    previous = data.get("re_audits", [])
    for entry in previous:
        if entry["request"] == request_data:
            return await db.get(AuditPlan, UUID(entry["audit_id"]))
    year = date.today().year
    next_plan = AuditPlan(
        audit_id=uuid4(), plan_no=f"IA-{year}-{uuid4().hex[:12].upper()}",
        program_id=plan.program_id, factory_id=plan.factory_id, product_line_code=plan.product_line_code,
        audit_category="internal", audit_scope=plan.audit_scope, audit_criteria=plan.audit_criteria,
        planned_date=date.today(), lead_auditor=plan.lead_auditor, team_members=plan.team_members,
        checklist=[], status="planned", created_by=user_id,
        internal_audit_data={"parent_audit_id": str(plan.audit_id), "source": request_data},
    )
    db.add(next_plan)
    plan.internal_audit_data = data | {"re_audits": [*previous, {
        "audit_id": str(next_plan.audit_id), "request": request_data,
    }]}
    add_event(db, next_plan, user_id, "CREATE", {"parent_audit_id": str(plan.audit_id), **request_data})
    await db.commit()
    await db.refresh(next_plan)
    return next_plan
