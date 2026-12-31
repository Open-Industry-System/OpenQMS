import re
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.customer_quality import Customer
from app.core.factory_scope import get_user_factory_ids, get_user_product_line_codes
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.user import User
from app.schemas import audit as inputs
from app.services.audit_service import authorized_finding_capa
from app.services.customer_audit_service import lock_customer_finding, lock_customer_plan


def _audit(db, plan, record, action, payload, user_id):
    db.add(AuditLog(
        table_name=record.__tablename__, record_id=getattr(record, "finding_id", plan.audit_id),
        action=action, changed_fields=payload, operated_by=user_id, factory_id=plan.factory_id,
    ))


async def _check_customer(db: AsyncSession, plan: AuditPlan, customer_id: uuid.UUID | None):
    if customer_id is None:
        raise ValueError("客户确认必须关联客户档案")
    customer = await db.get(Customer, customer_id)
    if customer is None or customer.factory_id != plan.factory_id:
        raise ValueError("凭据客户不属于该审核范围")
    if (plan.customer_id and customer_id != plan.customer_id) or (
        not plan.customer_id and customer.name != plan.customer_name
    ):
        raise ValueError("凭据客户与审核客户不一致")
    return customer


async def add_report(db: AsyncSession, plan: AuditPlan, request: inputs.CustomerAuditReportRequest, user_id):
    plan = await lock_customer_plan(db, plan)
    if plan.status in {"completed", "cancelled"}:
        raise ValueError("已关闭的审核应登记关联复审")
    record = request.model_dump(mode="json", exclude_none=True)
    if not request.attachment.get("reference") and not request.attachment.get("file_url"):
        raise ValueError("正式客户报告须保留原件引用")
    if any(not entry.get("check_id") or not entry.get("reason") for entry in request.not_covered):
        raise ValueError("未覆盖项须保留限制依据")
    if request.customer_conclusion == "limited_scope" and not request.not_covered:
        raise ValueError("范围受限须登记未覆盖项")
    if plan.customer_report_no and request.external_report_no != plan.customer_report_no:
        raise ValueError("报告编号与建档报告不一致")
    data = dict(plan.customer_audit_data or {})
    reports = data.get("reports", [])
    previous = next((entry for entry in reports if entry["version"] == request.version), None)
    if previous:
        if previous == record:
            return previous
        raise ValueError("同版本报告已经留存，登记更正须使用新版本")
    if reports and (request.version <= reports[-1]["version"] or not request.correction_reason):
        raise ValueError("报告更正须使用更新版本并注明原因")
    plan.customer_report_no = request.external_report_no
    plan.customer_audit_data = {
        **data, "reports": [*reports, record], "report_status": "report_recorded",
        "customer_conclusion": request.customer_conclusion,
    }
    _audit(db, plan, plan, "CUSTOMER_REPORT", record, user_id)
    await db.commit()
    return record


async def add_verification(db, plan, finding, request: inputs.CustomerVerificationRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    if request.verifier_id is not None and request.verifier_id != user_id:
        raise ValueError("验证人须为当前执行验证的质量负责人")
    criteria = request.criteria
    data = dict(finding.customer_audit_data or {})
    if criteria.lower_limit_mm > criteria.upper_limit_mm or (
        data.get("process_code") and data["process_code"] != criteria.process_step
    ):
        raise ValueError("验证条件与发现项范围不一致")
    attempts = data.get("verifications", [])
    rule = criteria.model_dump(mode="json")
    if attempts and attempts[-1]["criteria"] != rule:
        raise ValueError("验证按已记录的准则执行。准则变更需要正式更正")
    records = request.records
    verified = (
        len(records) >= criteria.minimum_changeovers
        and len({item.changeover_id for item in records}) == len(records)
        and len({item.record_reference for item in records}) == len(records)
        and all(
            item.process_step == criteria.process_step and item.spec_revision == criteria.spec_revision
            and item.date >= criteria.correction_effective_date
            and criteria.lower_limit_mm <= item.outer_diameter_mm <= criteria.upper_limit_mm
            for item in records
        )
    )
    entry = {
        "verification_id": str(uuid.uuid4()), "criteria": rule, "verifier_id": str(user_id),
        "verified_at": datetime.now(UTC).isoformat(), "result": "passed" if verified else "failed",
        "records": [item.model_dump(mode="json") for item in records],
    }
    data["verifications"] = [*attempts, entry]
    data["effectiveness_status"] = entry["result"]
    data["pending_action"] = None if verified else {
        "assignee_id": data.get("assignee_id") or str(finding.created_by), "action": "correct_and_reverify",
    }
    if finding.customer_confirmed:
        finding.customer_confirmed = False
        finding.customer_confirmation_date = None
        finding.customer_confirmation_attachments = []
        data["requires_new_submission"] = True
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_FINDING_VERIFY", entry, user_id)
    await db.commit()
    return entry


async def record_submission(db, plan, finding, request: inputs.CustomerAuditSubmissionRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    await _check_customer(db, plan, request.customer_id)
    if (request.delivery_status == "delivered") != bool((request.delivery_reference or "").strip()):
        raise ValueError("已送达版本必须提供实际送达回执")
    if not request.recipient.strip() or any(not value.strip() for value in request.evidence_references):
        raise ValueError("提交记录须保留接收人和证据编号")
    record = request.model_dump(mode="json")
    data = dict(finding.customer_audit_data or {})
    submissions = data.get("submissions", [])
    existing = next((row for row in submissions if row["version"] == request.version), None)
    if existing:
        if existing == record:
            return existing
        if existing["delivery_status"] == "delivered" or any(
            value != record[key] for key, value in existing.items() if key not in {"delivery_status", "delivery_reference"}
        ):
            raise ValueError("已登记的提交版本和证据不可改写")
    data["submissions"] = sorted(
        [row for row in submissions if row["version"] != request.version] + [record],
        key=lambda row: row["version"],
    )
    current = data.get("current_submitted_version") or 0
    if request.delivery_status == "delivered" and request.version > current:
        data["current_submitted_version"] = request.version
        data["requires_new_submission"] = False
        finding.customer_confirmed = False
        finding.customer_confirmation_date = None
        finding.customer_confirmation_attachments = []
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_SUBMISSION", record, user_id)
    await db.commit()
    return record


def _legacy_versioned_reply(attachments, version):
    # Older imports have no submission row. Their source document must identify the version explicitly.
    marker = re.compile(rf"(?<![A-Za-z0-9])v{version}(?!\d)", re.IGNORECASE)
    return any(marker.search(row.file_name) for row in attachments)


async def apply_finding_confirmation(db, plan, finding, request: inputs.CustomerConfirmationRequest, user_id):
    if not request.attachments or any(not row.file_name.strip() or not row.file_url.strip() for row in request.attachments):
        raise ValueError("须提供客户回复原件引用")
    if request.finding_id != finding.finding_id or not (request.confirmer_name or "").strip():
        raise ValueError("请选择客户回复覆盖的发现项并填写实际确认人")
    if request.decision not in {"plan_accepted", "supplement_required", "corrective_action_accepted"}:
        raise ValueError("请选择对应发现项的客户决定")
    await _check_customer(db, plan, request.customer_id)
    if request.decision == "supplement_required" and not request.missing_evidence:
        raise ValueError("客户要求补件时必须说明缺少的证据")

    data = dict(finding.customer_audit_data or {})
    submissions = data.get("submissions", [])
    version = request.evidence_version
    if not version or (
        not any(row["version"] == version and row["delivery_status"] == "delivered" for row in submissions)
        if submissions else not _legacy_versioned_reply(request.attachments, version)
    ):
        raise ValueError("客户回复必须对应已经送达的证据版本")
    history = data.get("confirmation_history", [])
    payload = request.model_dump(mode="json", exclude_none=True, exclude={"report_version", "findings", "scope", "zero_findings"})
    if any(all(old.get(key) == value for key, value in payload.items()) for old in history):
        return finding
    current_version = data.get("current_submitted_version") or version
    data["current_submitted_version"] = current_version
    data["confirmation_history"] = [*history, {
        **payload, "recorded_by": str(user_id), "recorded_at": datetime.now(UTC).isoformat(),
    }]
    if version == current_version and not data.get("requires_new_submission"):
        finding.customer_confirmed = request.decision == "corrective_action_accepted"
        finding.customer_confirmation_date = request.confirmation_date if finding.customer_confirmed else None
        finding.customer_confirmation_attachments = payload["attachments"] if finding.customer_confirmed else []
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_CONFIRM", payload, user_id)
    return finding


async def record_finding_confirmation(db, plan, finding, request: inputs.CustomerConfirmationRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    await apply_finding_confirmation(db, plan, finding, request, user_id)
    await db.commit()
    await db.refresh(finding)
    return finding


async def record_plan_confirmation(db, plan, request: inputs.CustomerConfirmationRequest, user_id):
    plan = await lock_customer_plan(db, plan)
    if plan.status in {"completed", "cancelled"}:
        raise ValueError("已关闭的审核应登记关联复审")
    if not request.attachments or any(not row.file_name.strip() or not row.file_url.strip() for row in request.attachments):
        raise ValueError("须提供客户函原件引用")
    decision = request.decision or "report_received"
    if decision not in {"report_received", "final_report_accepted", "findings_accepted"}:
        raise ValueError("审核级确认须区分报告签收、正式审核结论与逐项接收")
    if request.customer_id is not None or decision != "report_received":
        await _check_customer(db, plan, request.customer_id)
    if decision == "final_report_accepted" and (not request.report_version or not (request.scope or "").strip()):
        raise ValueError("正式审核结论须注明实际范围和报告版本")
    data = dict(plan.customer_audit_data or {})
    reports = data.get("reports", [])
    if reports and request.report_version and not any(row["version"] == request.report_version for row in reports):
        raise ValueError("客户函所列报告版本不存在")
    if decision == "findings_accepted":
        if not request.findings:
            raise ValueError("客户函须明确列出接受的发现项和证据版本")
        for line in request.findings:
            item_id = line.get("finding_id")
            try:
                finding_id = uuid.UUID(str(item_id))
            except ValueError as error:
                raise ValueError("客户函内发现项编号无效") from error
            finding = await db.scalar(select(AuditFinding).where(
                AuditFinding.finding_id == finding_id, AuditFinding.audit_id == plan.audit_id,
                AuditFinding.factory_id == plan.factory_id,
            ))
            if finding is None or finding.status == "closed":
                raise ValueError("客户函中的发现项不属于当前待确认审核")
            entry = inputs.CustomerConfirmationRequest(
                confirmation_date=request.confirmation_date, attachments=request.attachments,
                customer_id=request.customer_id, finding_id=finding_id,
                evidence_version=line.get("evidence_version"), confirmer_name=line.get("confirmer_name"),
                decision="corrective_action_accepted",
            )
            await apply_finding_confirmation(db, plan, finding, entry, user_id)
    payload = request.model_dump(mode="json", exclude_none=True) | {"decision": decision}
    confirmations = data.get("report_confirmations", [])
    if payload not in confirmations:
        plan.customer_audit_data = {**data, "report_confirmations": [*confirmations, payload]}
        plan.customer_confirmation_doc = payload["attachments"]
        _audit(db, plan, plan, "CUSTOMER_CONFIRM", payload, user_id)
    await db.commit()
    await db.refresh(plan)
    return plan


async def record_criteria_revision(db, plan, request: inputs.CustomerAuditRevisionRequest, user_id):
    plan = await lock_customer_plan(db, plan)
    if plan.status in {"completed", "cancelled"}:
        raise ValueError("已关闭的审核应登记关联复审")
    if not request.source.get("reference") or not request.source.get("kind"):
        raise ValueError("准则变更须登记客户依据")
    if any(row.get("result") == "not_applicable" and not row.get("exclusion_reason") for row in request.checklist):
        raise ValueError("不适用的检查项须登记排除依据")
    data = dict(plan.customer_audit_data or {})
    rows = data.get("criteria_revisions", [])
    if not rows:
        versions = {row["criteria_version"] for row in plan.checklist if isinstance(row, dict) and row.get("criteria_version")}
        if len(versions) == 1:
            rows = [{
                "criteria_version": next(iter(versions)), "audit_criteria": plan.audit_criteria,
                "audit_scope": plan.audit_scope, "checklist": plan.checklist,
            }]
    if rows and request.criteria_version <= rows[-1]["criteria_version"]:
        raise ValueError("审核准则修订须使用更新版本")
    entry = request.model_dump(mode="json")
    plan.customer_audit_data = {**data, "criteria_revisions": [*rows, entry]}
    plan.audit_criteria, plan.audit_scope, plan.checklist = request.audit_criteria, request.audit_scope, request.checklist
    _audit(db, plan, plan, "CUSTOMER_CRITERIA_REVISION", entry, user_id)
    await db.commit()
    return entry


async def record_grade_correction(db, plan, finding, request: inputs.CustomerAuditCorrectionRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    if request.finding_type == finding.finding_type or not request.reason.strip() or not request.customer_source_ref.strip():
        raise ValueError("更正须改为新的发现项级别并注明客户依据")
    data = dict(finding.customer_audit_data or {})
    entry = request.model_dump(mode="json") | {"previous_finding_type": finding.finding_type}
    data["corrections"] = [*data.get("corrections", []), entry]
    finding.finding_type = request.finding_type
    finding.customer_confirmed = False
    finding.customer_confirmation_date = None
    finding.customer_confirmation_attachments = []
    if data.get("current_submitted_version"):
        data["requires_new_submission"] = True
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_GRADE_CORRECTION", entry, user_id)
    await db.commit()
    return entry


async def create_reaudit(db, plan, request: inputs.CustomerReauditRequest, user_id):
    plan = await lock_customer_plan(db, plan)
    if plan.status != "completed":
        raise ValueError("仅可从已结案的客户审核登记复审")
    if request.affected_finding_id and not await db.scalar(select(AuditFinding.finding_id).where(
        AuditFinding.finding_id == request.affected_finding_id, AuditFinding.audit_id == plan.audit_id,
        AuditFinding.factory_id == plan.factory_id,
    )):
        raise ValueError("复审发现项不属于原审核")
    data = dict(plan.customer_audit_data or {})
    prior = data.get("reaudits", [])
    existing = next((row for row in prior if row["source_ref"] == request.source_ref), None)
    if existing:
        return await db.get(AuditPlan, uuid.UUID(existing["audit_id"]))
    audit_id = uuid.uuid4()
    attachment = request.model_dump(mode="json")
    next_plan = AuditPlan(
        audit_id=audit_id, audit_category="customer", plan_no=f"{plan.plan_no[:35]}-R-{audit_id.hex[:8]}",
        program_id=plan.program_id, factory_id=plan.factory_id, product_line_code=plan.product_line_code,
        audit_scope=plan.audit_scope, audit_criteria=plan.audit_criteria, planned_date=plan.planned_date,
        status="planned", customer_id=plan.customer_id, customer_name=plan.customer_name,
        customer_type=plan.customer_type, audit_mode=plan.audit_mode, lead_auditor=plan.lead_auditor,
        team_members=plan.team_members, checklist=[],
        customer_audit_data={"parent_audit_id": str(plan.audit_id), "reaudit_reason": attachment},
        created_by=user_id,
    )
    db.add(next_plan)
    plan.customer_audit_data = {**data, "reaudits": [*prior, attachment | {"audit_id": str(audit_id)}]}
    _audit(db, next_plan, next_plan, "CUSTOMER_REAUDIT", attachment | {"parent_audit_id": str(plan.audit_id)}, user_id)
    await db.commit()
    await db.refresh(next_plan)
    return next_plan


async def record_finding_link(db, plan, finding, request: inputs.CustomerAuditLinkRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    if request.kind == "capa":
        related = await authorized_finding_capa(db, plan, request.record_id, user_id, PermissionLevel.VIEW)
        if finding.capa_ref_id and finding.capa_ref_id != related.report_id:
            raise ValueError("发现项已关联另一份 8D")
        finding.capa_ref_id = related.report_id
        fulfilled = related.status == "D8_CLOSURE"
    else:
        related = await db.get(ControlPlan, request.record_id)
        if not related or related.factory_id != plan.factory_id or related.product_line_code != plan.product_line_code:
            raise ValueError("关联单据须属于本审核工厂和产品线")
        item = await db.get(ControlPlanItem, request.control_item_id) if request.control_item_id else None
        shopfloor = request.shopfloor_evidence or {}
        fulfilled = bool(
            request.revision == related.version and related.status == "approved" and request.effective_date
            and item and item.cp_id == related.cp_id and item.step_no == request.process_step
            and (finding.customer_audit_data or {}).get("process_code", request.process_step) in {None, request.process_step}
            and shopfloor.get("reference") and shopfloor.get("in_use_revision") == request.revision
        )
    data = dict(finding.customer_audit_data or {})
    links = data.get("links", [])
    item = request.model_dump(mode="json", exclude_none=True) | {
        "document_no": related.document_no, "requirement_satisfied": fulfilled,
    }
    if item in links:
        return item
    data["links"] = [
        row for row in links if (row["kind"], row["record_id"]) != (request.kind, str(request.record_id))
    ] + [item]
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_FINDING_LINK", item, user_id)
    await db.commit()
    return item


async def _check_task_owner(db, plan, owner_id):
    owner = await db.get(User, owner_id)
    if not owner or not owner.is_active or await get_user_permission(owner, Module.CUSTOMER_AUDIT, db) < PermissionLevel.VIEW:
        raise ValueError("任务负责人须为有客户审核权限的启用账号")
    if await get_user_permission(owner, Module.GROUP, db) >= PermissionLevel.ADMIN:
        return
    factories = await get_user_factory_ids(owner, db) or ([owner.factory_id] if owner.factory_id else [])
    lines = await get_user_product_line_codes(owner, db, factories)
    if plan.factory_id not in factories or (not owner.role_definition.bypass_row_level_security and plan.product_line_code not in lines):
        raise ValueError("任务负责人不在审核工厂和产品线范围")


async def schedule_audit(db, plan, request: inputs.CustomerAuditScheduleRequest, user_id):
    plan = await lock_customer_plan(db, plan)
    if plan.status != "planned":
        raise ValueError("只有计划中的客户审核可调整资料准备任务")
    if not request.source.get("kind") or not request.source.get("reference"):
        raise ValueError("审核日程须关联客户来函")
    await _check_task_owner(db, plan, request.assignee_id)
    data = dict(plan.customer_audit_data or {})
    history = data.get("schedule_history", [])
    entry = request.model_dump(mode="json", exclude_none=True)
    prior = data.get("schedule_task")
    if history and history[-1] == entry:
        return {"task_id": prior["id"]}
    if history and entry["planned_date"] != history[-1]["planned_date"] and not (request.reason or "").strip():
        raise ValueError("客户改期须登记原因")
    source_ref = request.source["reference"]
    if any(row["source"]["reference"] == source_ref for row in history):
        raise ValueError("该来函已登记，请保留原日程记录")
    task_id = prior["id"] if prior else str(uuid.uuid4())
    notifications = data.get("schedule_notifications", [])
    data["schedule_history"] = [*history, entry]
    data["schedule_notifications"] = [*notifications, {"source_ref": source_ref, "owner_id": str(request.assignee_id)}]
    data["schedule_task"] = {
        "id": task_id, "source_id": str(plan.audit_id), "owner_id": str(request.assignee_id),
        "source_type": "customer_audit", "title": "准备客户审核资料", "action": "prepare_customer_audit",
        "due_date": entry["planned_date"], "required_documents": entry["required_documents"],
        "reason": request.reason, "target_path": f"/customer-audits/{plan.audit_id}",
    }
    plan.planned_date = request.planned_date
    plan.customer_audit_data = data
    _audit(db, plan, plan, "CUSTOMER_AUDIT_SCHEDULE", entry, user_id)
    await db.commit()
    return {"task_id": task_id}


async def schedule_finding_followup(db, plan, finding, request: inputs.CustomerAuditFollowupRequest, user_id):
    finding = await lock_customer_finding(db, plan, finding)
    await _check_task_owner(db, plan, request.assignee_id)
    data = dict(finding.customer_audit_data or {})
    prior = data.get("followup")
    entry = request.model_dump(mode="json")
    if prior and prior["request_ref"] == request.request_ref:
        if prior["request"] == entry:
            return {"task_id": prior["id"]}
        raise ValueError("同一催办编号已登记其他内容")
    task_id = prior["id"] if prior else _finding_task_id(finding)
    data["assignee_id"] = str(request.assignee_id)
    data["missing_requirements"] = [
        field for field in data.get("missing_requirements", []) if field not in {"owner", "deadline"}
    ]
    data["followup"] = {
        "id": task_id, "source_id": str(finding.finding_id), "owner_id": str(request.assignee_id),
        "source_type": "customer_audit", "title": "跟进客户审核发现项", "action": request.action,
        "due_date": request.due_date.isoformat(), "reason": request.reason,
        "request_ref": request.request_ref, "request": entry, "target_path": f"/customer-audits/{plan.audit_id}",
    }
    finding.due_date = request.due_date
    finding.customer_audit_data = data
    _audit(db, plan, finding, "CUSTOMER_FINDING_FOLLOWUP", entry, user_id)
    await db.commit()
    return {"task_id": task_id}


def _finding_task_id(finding):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"/customer-audits/{finding.audit_id}/findings/{finding.finding_id}/followup"))


async def current_tasks(db, user_id, as_of, factory_ids, product_line_codes):
    conditions = [AuditPlan.audit_category == "customer", AuditPlan.status.in_(["planned", "in_progress"])]
    if factory_ids is not None:
        conditions.append(AuditPlan.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        conditions.append(AuditPlan.product_line_code.in_(product_line_codes))
    preparation = AuditPlan.customer_audit_data["schedule_task"]
    follows = AuditFinding.customer_audit_data["followup"]
    plans = await db.scalars(select(preparation).where(
        *conditions, AuditPlan.status == "planned", preparation["owner_id"].astext == str(user_id),
    ))
    rows = list(plans)
    assigned = AuditFinding.customer_audit_data["assignee_id"].astext
    findings = await db.scalars(select(AuditFinding).join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id).where(
        *conditions, AuditFinding.factory_id == AuditPlan.factory_id, AuditFinding.status != "closed",
        or_(follows["owner_id"].astext == str(user_id), assigned == str(user_id),
            assigned.is_(None) & (AuditFinding.created_by == user_id)),
    ))
    day = (as_of.date() if as_of else date.today()).isoformat()
    for finding in findings:
        evidence = finding.customer_audit_data or {}
        followup = evidence.get("followup")
        replies = [
            row for row in evidence.get("confirmation_history", [])
            if row["evidence_version"] == evidence.get("current_submitted_version")
            and row["confirmation_date"] <= day
        ]
        if (
            replies and replies[-1]["decision"] == "supplement_required" and not finding.customer_confirmed
            and (evidence.get("assignee_id") or str(finding.created_by)) == str(user_id)
        ):
            reply = replies[-1]
            rows.append({
                "id": followup["id"] if followup else _finding_task_id(finding),
                "source_id": str(finding.finding_id), "owner_id": str(user_id), "source_type": "customer_audit",
                "title": f"{finding.customer_finding_no or ''} 客户补件".strip(), "action": "supplement_customer_evidence",
                "due_date": finding.due_date.isoformat() if finding.due_date else None,
                "reason": "、".join(reply.get("missing_evidence", [])), "target_path": f"/customer-audits/{finding.audit_id}",
            })
        elif followup and followup["owner_id"] == str(user_id):
            rows.append(followup)
    tasks = []
    for row in rows:
        task = {key: value for key, value in row.items() if key not in {"request", "request_ref"}}
        task["status"] = "overdue" if task["due_date"] and task["due_date"] < day else "pending"
        task.update(task_kind="customer_audit", task_id=task["id"], record_url=task["target_path"])
        tasks.append(task)
    return tasks
