import uuid
from datetime import UTC, date, datetime

from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer
from app.schemas.audit import AuditFindingCreate, AuditFindingUpdate
from app.services.audit_service import audit_customer_filter, audit_pending_confirmation_conditions
from app.services.embedding_outbox import enqueue_embedding

VALID_CUSTOMER_TYPES = {"OEM", "Tier 1", "Tier 2", "other", "其他"}
VALID_AUDIT_MODES = {"on_site", "remote"}
NONCONFORMITIES = {"major_nc", "minor_nc"}


async def lock_customer_plan(db: AsyncSession, plan: AuditPlan) -> AuditPlan:
    locked = await db.scalar(
        select(AuditPlan).where(AuditPlan.audit_id == plan.audit_id, AuditPlan.audit_category == "customer")
        .with_for_update().execution_options(populate_existing=True)
    )
    if locked is None:
        raise ValueError("客户审核不存在")
    return locked


async def lock_customer_finding(db: AsyncSession, plan: AuditPlan, finding: AuditFinding) -> AuditFinding:
    await lock_customer_plan(db, plan)
    locked = await db.scalar(
        select(AuditFinding).where(
            AuditFinding.finding_id == finding.finding_id, AuditFinding.audit_id == plan.audit_id,
            AuditFinding.factory_id == plan.factory_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if locked is None:
        raise ValueError("客户审核发现项不存在")
    if plan.status in {"completed", "cancelled"} or locked.status == "closed":
        raise ValueError("已结案或取消的客户审核发现项须通过关联复审更正")
    return locked


async def create_customer_finding(
    db: AsyncSession, plan: AuditPlan, request: AuditFindingCreate, user_id: uuid.UUID,
) -> AuditFinding:
    await lock_customer_plan(db, plan)
    if plan.status in {"completed", "cancelled"}:
        raise ValueError("已结案或取消的客户审核不能新增发现项")
    number = (request.customer_finding_no or "").strip() or None
    if number:
        found = await db.scalar(select(AuditFinding).where(
            AuditFinding.audit_id == plan.audit_id, AuditFinding.customer_finding_no == number,
        ))
        if found:
            if found.description != request.description or found.finding_type != request.finding_type:
                raise ValueError("相同客户发现项编号需要登记正式更正")
            return found
    for entry in request.evidence:
        if not entry.get("reference") or entry.get("factory_id", str(plan.factory_id)) != str(plan.factory_id):
            raise ValueError("发现项证据必须有可追溯编号并属于审核工厂")
        if entry.get("product_line_code", plan.product_line_code) != plan.product_line_code:
            raise ValueError("发现项证据必须属于审核产品线")
    requirement = dict(request.action_requirement or {})
    if request.finding_type in NONCONFORMITIES:
        if requirement.get("required") is False:
            raise ValueError("客户不符合项须落实整改")
        requirement["required"] = True
    else:
        requirement.setdefault("required", False)
    missing = []
    if requirement["required"]:
        if request.assignee_id is None:
            missing.append("owner")
        if request.due_date is None:
            missing.append("deadline")
    finding = AuditFinding(
        audit_id=plan.audit_id, factory_id=plan.factory_id, customer_finding_no=number,
        clause_ref=request.clause_ref, finding_type=request.finding_type, description=request.description,
        root_cause=request.root_cause, correction=request.correction, corrective_action=request.corrective_action,
        due_date=request.due_date, status="open", created_by=user_id,
        customer_audit_data={
            "process_code": request.process_code, "criteria_version": request.criteria_version,
            "assignee_id": str(request.assignee_id) if request.assignee_id else None,
            "evidence": request.evidence, "action_requirement": requirement, "missing_requirements": missing,
        },
    )
    db.add(finding)
    await db.flush()
    db.add(AuditLog(
        table_name="audit_findings", record_id=finding.finding_id, action="CREATE",
        changed_fields={"customer_finding_no": number, "finding_type": finding.finding_type},
        operated_by=user_id, factory_id=plan.factory_id,
    ))
    await enqueue_embedding(db, "audit_finding", finding.finding_id, plan.product_line_code, plan.factory_id)
    await db.commit()
    await db.refresh(finding)
    return finding


async def update_customer_finding(
    db: AsyncSession, plan: AuditPlan, finding: AuditFinding, request: AuditFindingUpdate, user_id: uuid.UUID,
) -> AuditFinding:
    finding = await lock_customer_finding(db, plan, finding)
    if request.finding_type is not None and request.finding_type != finding.finding_type:
        raise ValueError("客户发现项级别须通过正式更正登记")
    if request.capa_ref_id is not None:
        raise ValueError("请通过 8D 关联入口选择整改记录")
    changed = {}
    updates = request.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    data = dict(finding.customer_audit_data or {})
    for field in ("remediation", "disposition"):
        value = updates.pop(field, None)
        if value is not None and value != data.get(field):
            changed[field] = {"before": data.get(field), "after": value}
            data[field] = value
    for field in ("clause_ref", "description", "root_cause", "correction", "corrective_action", "due_date"):
        if field in updates and getattr(finding, field) != getattr(request, field):
            previous = getattr(finding, field)
            if isinstance(previous, date):
                previous = previous.isoformat()
            changed[field] = {"before": previous, "after": updates[field]}
            setattr(finding, field, getattr(request, field))
    if changed:
        if finding.due_date and "deadline" in data.get("missing_requirements", []):
            data["missing_requirements"] = [item for item in data["missing_requirements"] if item != "deadline"]
        finding.customer_audit_data = data
        db.add(AuditLog(
            table_name="audit_findings", record_id=finding.finding_id, action="UPDATE",
            changed_fields=changed, operated_by=user_id, factory_id=plan.factory_id,
        ))
        await enqueue_embedding(db, "audit_finding", finding.finding_id, plan.product_line_code, plan.factory_id)
    await db.commit()
    await db.refresh(finding)
    return finding


async def _get_or_create_customer_program(
    db: AsyncSession, year: int, user_id: uuid.UUID, factory_id: uuid.UUID | None = None,
) -> AuditProgram:
    """Return the default customer audit program for a year, creating if needed.
    Uses deterministic program_no so concurrent requests collide on uniqueness."""
    query = select(AuditProgram).where(
        AuditProgram.audit_type == "customer",
        AuditProgram.program_year == year,
    )
    if factory_id is not None:
        query = query.where(AuditProgram.factory_id == factory_id).order_by(AuditProgram.created_at).limit(1)
    result = await db.execute(query)
    program = result.scalar_one_or_none()
    if program:
        return program

    program = AuditProgram(
        program_no=f"AP-{year}-CUS-{factory_id.hex}" if factory_id else f"AP-{year}-CUS-001",
        program_year=year,
        audit_type="customer",
        scope="客户审核方案",
        criteria="客户审核标准",
        status="active",
        created_by=user_id,
        factory_id=factory_id,
    )
    db.add(program)
    if factory_id is not None:
        await db.flush()
        return program
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        result = await db.execute(
            select(AuditProgram).where(
                AuditProgram.audit_type == "customer",
                AuditProgram.program_year == year,
            )
        )
        program = result.scalar_one()
    return program


async def _generate_customer_audit_no(db: AsyncSession, year: int) -> str:
    prefix = f"CA-{year}"
    result = await db.execute(
        select(func.count()).where(AuditPlan.plan_no.like(f"{prefix}-%"))
    )
    count = result.scalar() or 0
    return f"{prefix}-{count + 1:03d}"


async def create_customer_audit(
    db: AsyncSession,
    *,
    audit_scope: str,
    audit_criteria: str,
    planned_date: date,
    customer_name: str,
    customer_type: str,
    audit_mode: str | None,
    lead_auditor: uuid.UUID | None,
    team_members: list | None,
    checklist: list | None,
    product_line_code: str | None,
    user_id: uuid.UUID,
    factory_id: uuid.UUID | None = None,
    customer_id: uuid.UUID | None = None,
    customer_report_no: str | None = None,
    customer_audit_data: dict | None = None,
    source: dict | None = None,
) -> AuditPlan:
    if not customer_id and (not customer_name or not customer_name.strip()):
        raise ValueError("customer_name is required")
    if customer_type not in VALID_CUSTOMER_TYPES:
        raise ValueError(f"invalid customer_type: {customer_type}")
    if audit_mode and audit_mode not in VALID_AUDIT_MODES:
        raise ValueError(f"invalid audit_mode: {audit_mode}")

    if factory_id is not None:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || :audit_key, 0))"),
            {"audit_key": ":customer-audit"},
        )
    if customer_id is not None:
        customer = await db.get(Customer, customer_id)
        if customer is None or customer.factory_id != factory_id:
            raise ValueError("客户不属于审核接收工厂")
        customer_name = customer.name
    elif customer_report_no:
        raise ValueError("客户报告编号必须关联客户档案")
    customer_report_no = (customer_report_no or "").strip() or None
    if source is not None and (not source.get("kind") or not source.get("reference")):
        raise ValueError("客户来函必须保留来源类型和编号")
    if customer_id is not None and customer_report_no:
        prior = await db.scalar(
            select(AuditPlan).where(
                AuditPlan.customer_id == customer_id, AuditPlan.customer_report_no == customer_report_no,
            ).with_for_update()
        )
        if prior is not None:
            if prior.factory_id != factory_id or prior.product_line_code != product_line_code:
                raise ValueError("该客户报告已关联其他审核范围")
            data = dict(prior.customer_audit_data or {})
            sources = data.get("sources", [])
            if source is not None and source not in sources:
                data["sources"] = [*sources, source]
                prior.customer_audit_data = data
                db.add(AuditLog(
                    table_name="audit_plans", record_id=prior.audit_id, action="ADD_CUSTOMER_SOURCE",
                    changed_fields={"source": source}, operated_by=user_id, factory_id=prior.factory_id,
                ))
            await db.commit()
            await db.refresh(prior)
            return prior

    if factory_id is None:
        program = await _get_or_create_customer_program(db, planned_date.year, user_id)
    else:
        program = await _get_or_create_customer_program(db, planned_date.year, user_id, factory_id)
    plan_no = await _generate_customer_audit_no(db, planned_date.year)

    plan = AuditPlan(
        plan_no=plan_no,
        program_id=program.program_id,
        audit_scope=audit_scope,
        audit_criteria=audit_criteria,
        planned_date=planned_date,
        lead_auditor=lead_auditor,
        team_members=team_members or [],
        checklist=checklist or [],
        status="planned",
        audit_category="customer",
        customer_name=customer_name,
        customer_type=customer_type,
        audit_mode=audit_mode,
        created_by=user_id,
        product_line_code=product_line_code,
        factory_id=factory_id,
        customer_id=customer_id,
        customer_report_no=customer_report_no,
        customer_audit_data={**(customer_audit_data or {}), "sources": [source] if source else []},
    )
    db.add(plan)
    await db.flush()  # populate plan.audit_id

    audit_log = AuditLog(
        table_name="audit_plans",
        record_id=plan.audit_id,
        action="CREATE",
        changed_fields={"audit_category": "customer", "customer_name": customer_name},
        operated_by=user_id,
    )
    db.add(audit_log)

    await db.commit()
    await db.refresh(plan)
    return plan


async def list_customer_audits(
    db: AsyncSession,
    page: int,
    page_size: int,
    customer_type: str | None = None,
    audit_mode: str | None = None,
    customer_name: str | None = None,
    status: str | None = None,
    product_line_code: str | None = None,
) -> tuple[list[AuditPlan], int]:
    query = select(AuditPlan).where(AuditPlan.audit_category == "customer")
    count_query = select(func.count()).select_from(AuditPlan).where(AuditPlan.audit_category == "customer")

    if customer_type:
        query = query.where(AuditPlan.customer_type == customer_type)
        count_query = count_query.where(AuditPlan.customer_type == customer_type)
    if audit_mode:
        query = query.where(AuditPlan.audit_mode == audit_mode)
        count_query = count_query.where(AuditPlan.audit_mode == audit_mode)
    if customer_name:
        query = query.where(AuditPlan.customer_name.ilike(f"%{customer_name}%"))
        count_query = count_query.where(AuditPlan.customer_name.ilike(f"%{customer_name}%"))
    if status:
        query = query.where(AuditPlan.status == status)
        count_query = count_query.where(AuditPlan.status == status)
    if product_line_code:
        query = query.where(AuditPlan.product_line_code == product_line_code)
        count_query = count_query.where(AuditPlan.product_line_code == product_line_code)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    query = query.order_by(AuditPlan.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())

    return items, total


async def update_customer_audit(
    db: AsyncSession,
    plan: AuditPlan,
    *,
    user_id: uuid.UUID,
    customer_name: str | None = None,
    customer_type: str | None = None,
    audit_mode: str | None = None,
    audit_scope: str | None = None,
    audit_criteria: str | None = None,
    planned_date: date | None = None,
    actual_date: date | None = None,
    lead_auditor: uuid.UUID | None = None,
    team_members: list | None = None,
    checklist: list | None = None,
    product_line_code: str | None = None,
) -> AuditPlan:
    if plan.status in {"completed", "cancelled"}:
        raise ValueError("已结案或取消的客户审核须另开关联复审")
    if customer_name is not None and plan.customer_id and customer_name != plan.customer_name:
        raise ValueError("客户名称来自客户档案")
    if checklist is not None and any(
        entry.get("result") == "not_applicable" and not entry.get("exclusion_reason")
        for entry in checklist if isinstance(entry, dict)
    ):
        raise ValueError("不适用的检查项必须说明排除依据")
    changed: dict = {}
    if customer_name is not None and customer_name != plan.customer_name:
        changed["customer_name"] = {"before": plan.customer_name, "after": customer_name}
        plan.customer_name = customer_name
    if customer_type is not None and customer_type != plan.customer_type:
        if customer_type not in VALID_CUSTOMER_TYPES:
            raise ValueError(f"invalid customer_type: {customer_type}")
        changed["customer_type"] = {"before": plan.customer_type, "after": customer_type}
        plan.customer_type = customer_type
    if audit_mode is not None and audit_mode != plan.audit_mode:
        if audit_mode not in VALID_AUDIT_MODES:
            raise ValueError(f"invalid audit_mode: {audit_mode}")
        changed["audit_mode"] = {"before": plan.audit_mode, "after": audit_mode}
        plan.audit_mode = audit_mode
    if audit_scope is not None and audit_scope != plan.audit_scope:
        changed["audit_scope"] = {"before": plan.audit_scope, "after": audit_scope}
        plan.audit_scope = audit_scope
    if audit_criteria is not None and audit_criteria != plan.audit_criteria:
        changed["audit_criteria"] = {"before": plan.audit_criteria, "after": audit_criteria}
        plan.audit_criteria = audit_criteria
    if planned_date is not None and planned_date != plan.planned_date:
        changed["planned_date"] = {"before": plan.planned_date.isoformat() if plan.planned_date else None, "after": planned_date.isoformat()}
        plan.planned_date = planned_date
    if actual_date is not None and actual_date != plan.actual_date:
        changed["actual_date"] = {"before": plan.actual_date.isoformat() if plan.actual_date else None, "after": actual_date.isoformat()}
        plan.actual_date = actual_date
    if lead_auditor is not None and lead_auditor != plan.lead_auditor:
        changed["lead_auditor"] = {"before": str(plan.lead_auditor), "after": str(lead_auditor)}
        plan.lead_auditor = lead_auditor
    if team_members is not None and team_members != plan.team_members:
        changed["team_members"] = {"before": plan.team_members, "after": team_members}
        plan.team_members = team_members
    if checklist is not None and checklist != plan.checklist:
        changed["checklist"] = {"before": plan.checklist, "after": checklist}
        plan.checklist = checklist
    if product_line_code is not None and product_line_code != plan.product_line_code:
        changed["product_line_code"] = {"before": plan.product_line_code, "after": product_line_code}
        plan.product_line_code = product_line_code

    if changed:
        audit_log = AuditLog(
            table_name="audit_plans",
            record_id=plan.audit_id,
            action="UPDATE",
            changed_fields=changed,
            operated_by=user_id,
        )
        db.add(audit_log)

    await db.commit()
    await db.refresh(plan)
    return plan


async def complete_customer_audit(db: AsyncSession, plan: AuditPlan, user_id: uuid.UUID) -> AuditPlan:
    if plan.factory_id:
        plan = await lock_customer_plan(db, plan)
    if plan.status != "in_progress":
        raise ValueError("only in-progress audits can be completed")

    result = await db.execute(
        select(AuditFinding.finding_id, AuditFinding.status, AuditFinding.customer_confirmed)
        .where(AuditFinding.audit_id == plan.audit_id, AuditFinding.status != "closed")
    )
    unclosed = result.all()
    if unclosed:
        raise ValueError(f"cannot complete: {len(unclosed)} finding(s) not closed")

    result = await db.execute(
        select(AuditFinding.finding_id)
        .where(
            AuditFinding.audit_id == plan.audit_id,
            AuditFinding.status == "closed",
            AuditFinding.customer_confirmed == False,
        )
    )
    unconfirmed = result.all()
    if plan.factory_id and unconfirmed:
        ids = [row[0] for row in unconfirmed]
        unconfirmed = list(await db.scalars(select(AuditFinding.finding_id).where(
            AuditFinding.finding_id.in_(ids),
            AuditFinding.finding_type.in_(NONCONFORMITIES)
            | (AuditFinding.customer_audit_data["action_requirement"]["required"].as_boolean().is_(True)),
        )))
    if unconfirmed:
        raise ValueError(f"cannot complete: {len(unconfirmed)} finding(s) not customer-confirmed")

    data = dict(plan.customer_audit_data or {})
    report_confirmations = data.get("report_confirmations", [])
    latest_confirmation = report_confirmations[-1] if report_confirmations else None
    if plan.factory_id and (
        not plan.actual_date
        or (latest_confirmation and latest_confirmation["decision"] != "final_report_accepted")
        or not plan.customer_confirmation_doc
    ):
        raise ValueError("结案前须记录正式客户结论和实际审核范围")
    plan.status = "completed"
    if not plan.actual_date:
        plan.actual_date = datetime.now(UTC).date()
    if plan.factory_id:
        closure = {
            "number": f"{plan.plan_no}-CLOSE",
            "closed_at": datetime.now(UTC).isoformat(),
            "approved_by": str(user_id),
        }
        plan.customer_audit_data = {**data, "closure": closure}

    audit_log = AuditLog(
        table_name="audit_plans",
        record_id=plan.audit_id,
        action="TRANSITION",
        changed_fields={"status": {"before": "in_progress", "after": "completed"}},
        operated_by=user_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(plan)
    return plan


async def transition_finding(
    db: AsyncSession,
    finding: AuditFinding,
    *,
    action: str,
    user_id: uuid.UUID,
    customer_confirmed: bool | None = None,
    customer_confirmation_date: date | None = None,
    customer_confirmation_attachments: list | None = None,
    plan: AuditPlan | None = None,
) -> AuditFinding:
    old_status = finding.status

    # Stage new values locally; do not write to ORM until all validation passes
    new_customer_confirmed = customer_confirmed if customer_confirmed is not None else finding.customer_confirmed
    new_customer_confirmation_date = customer_confirmation_date if customer_confirmation_date is not None else finding.customer_confirmation_date
    new_customer_confirmation_attachments = (
        customer_confirmation_attachments if customer_confirmation_attachments is not None else finding.customer_confirmation_attachments
    )
    new_status = finding.status

    if action == "start_progress":
        if finding.status != "open":
            raise ValueError("only open findings can start progress")
        new_status = "in_progress"

    elif action == "close":
        if finding.status not in ("open", "in_progress"):
            raise ValueError("only open or in_progress findings can be closed")
        data = finding.customer_audit_data or {}
        needs_action = finding.finding_type in NONCONFORMITIES or data.get("action_requirement", {}).get("required", False)
        if plan is not None and not needs_action:
            if not (data.get("disposition") or {}).get("evaluation") and not finding.correction:
                raise ValueError("观察项须登记评估结论")
        elif not finding.root_cause:
            raise ValueError("root_cause is required before closing")
        if (plan is None or needs_action) and not finding.corrective_action:
            raise ValueError("corrective_action is required before closing")
        if plan is not None and needs_action and data.get("effectiveness_status") != "passed":
            raise ValueError("请先通过对本发现项的有效性验证")
        if plan is not None and any(
            link["kind"] == "control_plan" and not link["requirement_satisfied"] for link in data.get("links", [])
        ):
            raise ValueError("请先完成关联控制计划的批准和现场换版核对")

        if finding.capa_ref_id:
            capa_result = await db.execute(
                select(CAPAEightD.status).where(CAPAEightD.report_id == finding.capa_ref_id)
            )
            capa_status = capa_result.scalar_one_or_none()
            if capa_status != "D8_CLOSURE":
                raise ValueError(f"linked CAPA status is '{capa_status}', must be 'D8_CLOSURE'")

        plan_result = await db.execute(
            select(AuditPlan.audit_category).where(AuditPlan.audit_id == finding.audit_id)
        )
        audit_category = plan_result.scalar_one_or_none()
        if audit_category == "customer" and (plan is None or needs_action) and not new_customer_confirmed:
            raise ValueError("customer confirmation is required before closing customer audit finding")

        new_status = "closed"

    else:
        raise ValueError(f"invalid action: {action}")

    # All validations passed — apply staged values
    finding.customer_confirmed = new_customer_confirmed
    finding.customer_confirmation_date = new_customer_confirmation_date
    finding.customer_confirmation_attachments = new_customer_confirmation_attachments
    finding.status = new_status
    if new_status == "closed":
        finding.closed_at = datetime.now(UTC)

    audit_log = AuditLog(
        table_name="audit_findings",
        record_id=finding.finding_id,
        action="TRANSITION",
        changed_fields={
            "status": {"before": old_status, "after": finding.status},
            "action": action,
        },
        operated_by=user_id,
    )
    db.add(audit_log)

    await db.commit()
    await db.refresh(finding)
    return finding


async def customer_confirm_finding(
    db: AsyncSession,
    finding: AuditFinding,
    *,
    confirmation_date: date,
    attachments: list,
    user_id: uuid.UUID,
) -> AuditFinding:
    """Mark a finding as customer-confirmed without changing its workflow status."""
    plan_result = await db.execute(
        select(AuditPlan.audit_category).where(AuditPlan.audit_id == finding.audit_id)
    )
    audit_category = plan_result.scalar_one_or_none()
    if audit_category != "customer":
        raise ValueError("finding does not belong to a customer audit")

    finding.customer_confirmed = True
    finding.customer_confirmation_date = confirmation_date
    finding.customer_confirmation_attachments = attachments

    audit_log = AuditLog(
        table_name="audit_findings",
        record_id=finding.finding_id,
        action="CUSTOMER_CONFIRM",
        changed_fields={
            "customer_confirmed": {"before": False, "after": True},
            "customer_confirmation_date": confirmation_date.isoformat(),
        },
        operated_by=user_id,
    )
    db.add(audit_log)

    await db.commit()
    await db.refresh(finding)
    return finding


async def get_customer_audit_stats(
    db: AsyncSession,
    product_line_code: str | None = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
    customer_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    include_details: bool = False,
) -> dict:
    plan_conditions = [AuditPlan.audit_category == "customer", AuditPlan.status != "cancelled"]
    if customer_id:
        plan_conditions.append(audit_customer_filter(customer_id))
    if date_from:
        plan_conditions.append(AuditPlan.planned_date >= date_from)
    if date_to:
        plan_conditions.append(AuditPlan.planned_date <= date_to)
    if product_line_code is not None:
        plan_conditions.append(AuditPlan.product_line_code == product_line_code)
    if factory_id is not None:
        plan_conditions.append(AuditPlan.factory_id == factory_id)
    if allowed_factory_ids is not None:
        plan_conditions.append(AuditPlan.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        plan_conditions.append(AuditPlan.product_line_code.in_(allowed_product_line_codes))
    finding_join_conditions = [*plan_conditions, AuditFinding.factory_id == AuditPlan.factory_id]

    total_result = await db.execute(
        select(func.count()).select_from(AuditPlan).where(*plan_conditions)
    )
    total = total_result.scalar() or 0

    planned_result = await db.execute(
        select(func.count()).select_from(AuditPlan).where(
            *plan_conditions, AuditPlan.status == "planned"
        )
    )
    planned = planned_result.scalar() or 0

    in_progress_result = await db.execute(
        select(func.count()).select_from(AuditPlan).where(
            *plan_conditions, AuditPlan.status == "in_progress"
        )
    )
    in_progress = in_progress_result.scalar() or 0

    completed_result = await db.execute(
        select(func.count()).select_from(AuditPlan).where(
            *plan_conditions, AuditPlan.status == "completed"
        )
    )
    completed = completed_result.scalar() or 0

    open_findings_result = await db.execute(
        select(func.count())
        .select_from(AuditFinding)
        .join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
        .where(
            *finding_join_conditions,
            AuditFinding.status.in_(["open", "in_progress"]),
        )
    )
    open_findings = open_findings_result.scalar() or 0

    major_nc_result = await db.execute(
        select(func.count())
        .select_from(AuditFinding)
        .join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
        .where(
            *finding_join_conditions,
            AuditFinding.finding_type == "major_nc",
            AuditFinding.status.in_(["open", "in_progress"]),
        )
    )
    major_nc = major_nc_result.scalar() or 0

    confirmed_result = await db.execute(
        select(func.count())
        .select_from(AuditFinding)
        .join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
        .where(
            *finding_join_conditions,
            AuditFinding.customer_confirmed == True,
        )
    )
    confirmed = confirmed_result.scalar() or 0

    pending_result = await db.execute(
        select(func.count())
        .select_from(AuditFinding)
        .join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
        .where(
            *finding_join_conditions,
            *audit_pending_confirmation_conditions(),
        )
    )
    pending = pending_result.scalar() or 0

    stats = {
        "total_customer_audits": total,
        "planned": planned,
        "in_progress": in_progress,
        "completed": completed,
        "open_findings": open_findings,
        "major_nc_count": major_nc,
        "customer_confirmed_count": confirmed,
        "pending_confirmation_count": pending,
    }
    if include_details:
        result = await db.execute(
            select(
                func.count().filter(AuditFinding.status == "closed"),
                func.count().filter(and_(*audit_pending_confirmation_conditions(), AuditFinding.due_date < date.today())),
                func.count().filter(AuditFinding.finding_type.in_(["observation", "ofi"])),
            ).select_from(AuditFinding).join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
            .where(*finding_join_conditions)
        )
        closed, overdue, observations = result.one()
        stats.update(closed_findings_count=closed, overdue_count=overdue, observation_count=observations)
    return stats
