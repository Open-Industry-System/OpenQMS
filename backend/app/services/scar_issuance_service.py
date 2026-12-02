import hashlib
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import SupplierSCAR
from app.schemas.scar import (
    SCARApprovedDeadlineChange,
    SCARContentRevision,
    SCARDeadlineChange,
    SCARDelivery,
    SCARDeliveryRequest,
    SCARDraftFacts,
    SCARDraftSubmission,
    SCARIssuanceHistory,
    SCARIssuedVersion,
    SCARMilestone,
    SCARReplyVersion,
    SCARStage,
    SCARStageReceipt,
    SCARSourceLink,
    SCARTransitionRequest,
)
from app.services.scar_reply_service import get_responsible_user

STAGES: tuple[SCARStage, ...] = ("containment", "corrective_plan", "effectiveness")


def history_for(scar: SupplierSCAR) -> SCARIssuanceHistory:
    return SCARIssuanceHistory.model_validate(scar.issuance_history or {})


def sources_for(scar: SupplierSCAR, history: SCARIssuanceHistory) -> list[SCARSourceLink]:
    primary = [SCARSourceLink(type=scar.source_type, id=scar.source_id)] if scar.source_id else []
    return [*primary, *(item for item in history.source_links if item not in primary)]


def link_source(db: AsyncSession, scar: SupplierSCAR, kind: str, identifier: uuid.UUID, actor: uuid.UUID) -> None:
    history = history_for(scar)
    link = SCARSourceLink(type=kind, id=identifier)
    if link in sources_for(scar, history):
        return
    history.source_links.append(link)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, "LINK_SCAR_SOURCE", actor, link.model_dump(mode="json"))


def draft_from_inspection(supplier, inspection: IqcInspection) -> SCARDraftFacts:
    scope = supplier.approval_scope or {}
    version = inspection.part_revision or (scope.get("part_revision") if inspection.part_no == scope.get("part_no") else None)
    return SCARDraftFacts(
        manufacturing_site=scope.get("manufacturing_site") or supplier.manufacturing_site or supplier.address,
        part_no=inspection.part_no, part_revision=version, lot_numbers=[inspection.lot_no] if inspection.lot_no else [],
        evidence_refs=[str(inspection.inspection_id)],
    )


def pending_checks(scar: SupplierSCAR, history: SCARIssuanceHistory) -> list[str]:
    if history.versions or scar.status not in {"draft", "pending_approval"}:
        return []
    pending = []
    if scar.source_type != "audit_finding" and not draft_source_ids(scar, history.draft):
        pending.append("source_evidence")
    if not history.draft.manufacturing_site:
        pending.append("manufacturing_site")
    if not history.draft.process_scope and not (history.draft.part_no and history.draft.part_revision):
        pending.append("product_scope")
    return pending


def _published_history(scar: SupplierSCAR) -> SCARIssuanceHistory:
    if scar.status in {"draft", "pending_approval"} or not scar.issued_date:
        raise ValueError("须先正式发出本单")
    history = history_for(scar)
    if not history.versions and not history.content_revisions:
        history.content_revisions.append(SCARContentRevision(
            version=1, description=scar.description, requested_action=scar.requested_action,
            original_issued_on=scar.issued_date, origin="legacy_snapshot",
        ))
    return history


def revise_published_content(db, scar, *, description, requested_action, reason, actor) -> bool:
    if scar.status == "closed":
        raise ValueError("已关闭单据须先正式重开")
    history = _published_history(scar)
    next_description = description.strip() if description is not None else scar.description
    next_action = requested_action.strip() if requested_action is not None else scar.requested_action
    if not next_description or requested_action is not None and not next_action:
        raise ValueError("正式更正须保留问题与整改要求")
    if (next_description, next_action) == (scar.description, scar.requested_action):
        return False
    versions = [*history.versions, *history.content_revisions]
    version = SCARContentRevision(
        version=max(item.version for item in versions) + 1, description=next_description,
        requested_action=next_action, revision_reason=reason, approved_by=actor,
        approved_at=datetime.now(UTC), origin="approved_correction",
    )
    history.content_revisions.append(version)
    scar.description, scar.requested_action = next_description, next_action
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, "APPROVE_SCAR_CORRECTION", actor, version.model_dump(mode="json"))
    return True


def record_delivery(db: AsyncSession, scar: SupplierSCAR, req: SCARDeliveryRequest, actor: uuid.UUID) -> tuple[SCARDelivery, bool]:
    history = _published_history(scar)
    formal = next((item for item in history.versions if item.version == req.version), None)
    correction = next((item for item in history.content_revisions if item.version == req.version), None)
    if not formal and not correction:
        raise ValueError("请核对原发出版本")
    expected_recipient = formal.recipient.email if formal else (
        history.versions[-1].recipient.email if history.versions else scar.supplier.contact_email
    )
    if not expected_recipient or req.recipient.casefold() != expected_recipient.strip().casefold():
        raise ValueError("接收凭证与该单已登记联系人不一致")
    attempts = [item for item in history.deliveries if item.version == req.version]
    prior = next((item for item in attempts if item.state == req.state and item.reference == req.reference), None)
    if prior:
        return prior, False
    now = datetime.now(UTC)
    occurred = req.occurred_at or now
    earliest = formal.issued_at if formal else correction.approved_at
    if occurred > now or earliest and occurred < earliest or occurred.date() < scar.issued_date:
        raise ValueError("凭证时间不在该版本发出范围内")
    delivery = SCARDelivery(
        version=req.version, channel="manual" if req.state == "manual_handover" else "mail_record",
        state=req.state, reference=req.reference, recorded_by=actor, recorded_at=now,
        recipient=req.recipient, occurred_at=occurred, received_at=occurred if req.state == "received" else None,
        retry_allowed=req.state == "failed",
    )
    history.deliveries.append(delivery)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, "RECORD_SCAR_DELIVERY", actor, delivery.model_dump(mode="json"))
    return delivery, True


def _audit(db: AsyncSession, scar: SupplierSCAR, action: str, actor: uuid.UUID, fields: dict) -> None:
    db.add(AuditLog(
        table_name=SupplierSCAR.__tablename__, record_id=scar.scar_id, factory_id=scar.factory_id,
        action=action, operated_by=actor, changed_fields=fields,
    ))


async def update_draft_submission(db, scar, request, actor: uuid.UUID) -> bool:
    history = history_for(scar)
    prior = history.draft_submissions[-1] if history.draft_submissions else None
    if request.action == "submit":
        if (scar.status == "pending_approval" and prior and prior.approver_id == request.approver_id
                and prior.submitted_by == actor):
            return False
        if scar.status != "draft" or history.versions or history.drafted_by not in {None, actor}:
            raise ValueError("仅草稿责任人可以提交本单审批")
        if request.approver_id is None or request.approver_id == actor or not scar.requested_action or not scar.product_line_code:
            raise ValueError("请填写要求措施并指定本厂线其他质量审批人")
        approver = await get_responsible_user(db, scar, request.approver_id)
        if await get_user_permission(approver, Module.SCAR, db) < PermissionLevel.APPROVE:
            raise ValueError("指定人员须拥有该厂线 SCAR 审批权限")
        submission = SCARDraftSubmission(submitted_by=actor, submitted_at=datetime.now(UTC), approver_id=approver.user_id)
        history.drafted_by = history.drafted_by or actor
        history.draft_submissions.append(submission)
        scar.status = "pending_approval"
        _audit(db, scar, "SUBMIT_SCAR_DRAFT", actor, submission.model_dump(mode="json"))
    else:
        if scar.status != "pending_approval" or prior is None or prior.approver_id != actor or not request.reason:
            raise ValueError("须由本次指定审批人凭原因退回当前草稿")
        prior.returned_at = datetime.now(UTC)
        prior.return_reason = request.reason
        scar.status = "draft"
        _audit(db, scar, "RETURN_SCAR_DRAFT", actor, prior.model_dump(mode="json"))
    scar.issuance_history = history.model_dump(mode="json")
    return True


def draft_source_ids(scar: SupplierSCAR, facts: SCARDraftFacts) -> set[uuid.UUID]:
    if scar.source_type not in {"iqc", "manual", "capa", "risk_alert"}:
        return set()
    ids = {scar.source_id} if scar.source_type == "iqc" and scar.source_id else set()
    for entry in facts.evidence_refs:
        try:
            ids.add(uuid.UUID(entry))
        except ValueError:
            continue
    return ids


async def audit_source(db: AsyncSession, finding_id, factory_id, line) -> AuditPlan:
    plan = await db.scalar(select(AuditPlan).join(AuditFinding, AuditFinding.audit_id == AuditPlan.audit_id).where(
        AuditFinding.finding_id == finding_id, AuditFinding.factory_id == factory_id,
        AuditPlan.factory_id == factory_id, AuditPlan.product_line_code == line, AuditPlan.audit_category == "supplier",
    ))
    if plan is None:
        raise ValueError("审核发现必须来自同工厂和产品线的供应商审核")
    return plan


async def _checked_facts(db: AsyncSession, scar: SupplierSCAR, facts: SCARDraftFacts) -> SCARDraftFacts:
    if scar.source_type == "audit_finding":
        plan = await audit_source(db, scar.source_id, scar.factory_id, scar.product_line_code)
        if plan.status != "completed" or not facts.process_scope or not facts.manufacturing_site or not (
            facts.manufacturing_site in plan.audit_scope or scar.supplier.name in plan.audit_scope
        ):
            raise ValueError("请核对已完成的供应商制造地点和过程审核")
        return facts
    source_ids = draft_source_ids(scar, facts)
    originals = (await db.scalars(select(IqcInspection).where(
        IqcInspection.inspection_id.in_(source_ids),
        IqcInspection.supplier_id == scar.supplier_id,
        IqcInspection.factory_id == scar.factory_id,
        IqcInspection.product_line_code == scar.product_line_code,
        IqcInspection.status == "judged",
        IqcInspection.inspection_result == "rejected",
    ))).all()
    source_parts = {item.part_no for item in originals if item.part_no}
    source_lots = {item.lot_no for item in originals if item.lot_no}
    if len(originals) != len(source_ids) or len(source_parts) != 1 or not source_lots:
        raise ValueError("请关联同供应商、工厂、产品线和单一料号的正式来料拒收记录")
    part_no, = source_parts
    if facts.part_no not in (None, part_no) or set(facts.lot_numbers) - source_lots:
        raise ValueError("草稿料号或批次与来料拒收来源不一致")
    if not facts.manufacturing_site or not facts.part_revision:
        raise ValueError("发单前请补充制造地点与物料版本")
    return facts.model_copy(update={
        "part_no": part_no, "lot_numbers": sorted(source_lots),
        "evidence_refs": list(dict.fromkeys([*facts.evidence_refs, *(str(item.inspection_id) for item in originals)])),
    })


async def issue(
    db: AsyncSession,
    scar: SupplierSCAR,
    request: SCARTransitionRequest,
    actor: uuid.UUID,
    request_key: str | None,
) -> bool:
    history = history_for(scar)
    digest = hashlib.sha256(request.model_dump_json(
        exclude={
            "containment", "expected_containment_version", "corrective_review",
            "expected_corrective_review_version", "monitoring_plan", "prior_closure_version",
        },
    ).encode()).hexdigest()
    submission = history.draft_submissions[-1] if history.draft_submissions else None
    if scar.status == "pending_approval":
        if submission is None or submission.approver_id != actor or submission.returned_at is not None:
            raise ValueError("待审批草稿只能由本次指定审批人发出")
    elif scar.status != "draft" or submission is not None:
        if request_key and request_key == history.issue_request_key and digest == history.issue_request_digest:
            return False
        raise ValueError("草稿需要完成当前审批路径，请刷新单据")
    recipient = request.recipient
    supplier = scar.supplier
    if (
        recipient is None or not recipient.active or recipient.supplier_id != scar.supplier_id
        or not supplier.contact_name or not supplier.contact_email or supplier.status != "approved"
        or recipient.email.casefold() != supplier.contact_email.strip().casefold()
    ):
        raise ValueError("接收方须为当前已批准供应商的有效联系人")
    if not (scar.description or "").strip() or not (scar.requested_action or "").strip() or not scar.product_line_code:
        raise ValueError("发单前请填写问题、要求措施及接收产品线")
    now = datetime.now(UTC)
    handed_over_at = request.handed_over_at or now
    deadlines = request.deadlines
    if deadlines is None or not handed_over_at < deadlines.containment < deadlines.corrective_plan < deadlines.effectiveness:
        raise ValueError("三阶段期限须在发出后依次递增")
    if request.channel != "manual" or request.delivery_reference is None or handed_over_at > now:
        raise ValueError("请登记实际人工转交凭证与转交时间")
    if request.owner_id is None:
        raise ValueError("请选择阶段负责人")
    owner = await get_responsible_user(db, scar, request.owner_id)
    facts = await _checked_facts(db, scar, history.draft)
    version = SCARIssuedVersion(
        version=1, scar_no=scar.scar_no, description=scar.description, requested_action=scar.requested_action,
        scope=facts, factory_id=scar.factory_id, product_line_code=scar.product_line_code,
        source_type=scar.source_type, source_id=scar.source_id, recipient=recipient,
        recipient_name=supplier.contact_name, deadlines=deadlines,
        owner_id=owner.user_id, owner_name=owner.display_name or owner.username,
        issued_by=actor, issued_at=handed_over_at, approved_at=now,
    )
    history.draft = facts
    history.versions.append(version)
    history.deliveries.append(SCARDelivery(
        version=version.version, channel="manual", reference=request.delivery_reference,
        recorded_at=now, recorded_by=actor, recipient=recipient.email, occurred_at=handed_over_at,
    ))
    history.issue_request_key = request_key
    history.issue_request_digest = digest
    scar.issuance_history = history.model_dump(mode="json")
    scar.status = "open"
    scar.issued_by = actor
    scar.issued_date = handed_over_at.date()
    scar.due_date = deadlines.effectiveness.date()
    _audit(db, scar, "ISSUE", actor, {"version": version.version, "issued_at": handed_over_at.isoformat()})
    return True


def _dates_for(history: SCARIssuanceHistory, as_of: datetime | None = None) -> dict[str, datetime]:
    if not history.versions:
        return {}
    dates = history.versions[-1].deadlines.model_dump()
    for change in history.deadline_changes:
        if as_of is None or change.approved_at <= as_of:
            dates[change.stage] = change.new_due_at
    return dates


def containment_complete(history: SCARIssuanceHistory, as_of: datetime) -> bool:
    evidence_by_lot = {
        record.lot_no: record.complete for record in history.containment_records if record.recorded_at <= as_of
    }
    required_lots = history.versions[-1].scope.lot_numbers if history.versions else evidence_by_lot.keys()
    return bool(required_lots) and all(evidence_by_lot.get(lot) for lot in required_lots)


def milestones(history: SCARIssuanceHistory, as_of: datetime | None = None) -> list[SCARMilestone]:
    now = as_of or datetime.now(UTC)
    dates = _dates_for(history, now)
    received = {receipt.stage: receipt for receipt in history.stage_receipts if receipt.received_at <= now}
    stages = []
    for phase in STAGES:
        if phase not in dates:
            continue
        due_at = dates[phase]
        receipt = received.get(phase)
        if receipt:
            stages.append(SCARMilestone(
                name=phase, due_at=due_at, received_at=receipt.received_at,
                submission_status="on_time" if receipt.received_at <= due_at else "late",
                evidence_pending=not (containment_complete(history, now) if phase == "containment" else receipt.has_evidence),
                source_message_id=receipt.source_message_id,
                reply_version=receipt.reply_version,
            ))
        else:
            stages.append(SCARMilestone(name=phase, due_at=due_at, submission_status="awaiting", overdue=due_at < now))
    return stages


def record_stage_receipt(scar: SupplierSCAR, request_stage: SCARStage | None, reply: SCARReplyVersion) -> SCARStage | None:
    history = history_for(scar)
    formal = bool(history.versions)
    if not formal and request_stage != "containment":
        return None
    completed = {receipt.stage for receipt in history.stage_receipts}
    expected = next((stage for stage in STAGES if stage not in completed), None)
    if "corrective_plan" in completed and request_stage in (None, "corrective_plan") and reply.replaces_reply_version:
        return None
    if request_stage == "effectiveness":
        raise ValueError("请用效果证据收件登记，保留已批准计划关联的整改回复版本")
    if request_stage not in (None, expected):
        raise ValueError("请选择当前等待回复的阶段")
    if expected is None:
        return None
    if request_stage is None or reply.received_at is None:
        raise ValueError("正式发出的单据须登记当前阶段和实际收件时间")
    if formal and reply.received_at < history.versions[-1].issued_at:
        raise ValueError("阶段回复收件时间不能早于发出时间")
    history.stage_receipts.append(SCARStageReceipt(
        stage=expected, reply_version=reply.version, received_at=reply.received_at, has_evidence=False,
        source_message_id=reply.source_message_id, supplier_responder=reply.supplier_responder, channel=reply.channel,
        evidence_refs=[ref for ref in reply.evidence_refs if isinstance(ref, str)], recorded_by=reply.recorded_by,
    ))
    scar.issuance_history = history.model_dump(mode="json")
    return expected


def record_effectiveness_submission(
    db: AsyncSession,
    scar: SupplierSCAR,
    reply: SCARReplyVersion,
    request: SCARTransitionRequest,
    actor: uuid.UUID,
) -> None:
    history = history_for(scar)
    if not history.versions or not any(entry.stage == "corrective_plan" for entry in history.stage_receipts):
        raise ValueError("请先完成正式发单及整改方案收件登记")
    issued = history.versions[-1]
    if (
        request.received_at is None or not issued.issued_at <= request.received_at <= datetime.now(UTC)
        or request.manufacturing_site != issued.scope.manufacturing_site
        or not (request.supplier_response or "").strip()
        or not (request.supplier_responder and request.channel and request.source_message_id and request.evidence_refs)
        or not all(isinstance(ref, str) for ref in request.evidence_refs)
    ):
        raise ValueError("请核对制造地点、实际收件时间及效果证据原件引用")
    if any(
        entry.stage == "effectiveness" and (entry.reply_version == reply.version
            or (entry.source_message_id, entry.channel) == (request.source_message_id, request.channel))
        for entry in history.stage_receipts
    ):
        raise ValueError("本版已有收件记录，或同一来源已登记")
    receipt = SCARStageReceipt(
        stage="effectiveness", reply_version=reply.version, received_at=request.received_at, has_evidence=False,
        source_message_id=request.source_message_id, channel=request.channel, supplier_responder=request.supplier_responder,
        evidence_refs=request.evidence_refs, recorded_by=actor,
        content=request.supplier_response,
    )
    history.stage_receipts.append(receipt)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, "RECORD_EFFECTIVENESS_SUBMISSION", actor, receipt.model_dump(mode="json"))


def verification_receipt(scar: SupplierSCAR, reply_version: int) -> SCARStageReceipt | None:
    history = history_for(scar)
    return next((receipt for receipt in reversed(history.stage_receipts)
                 if receipt.stage == "effectiveness" and receipt.reply_version == reply_version), None)


def mark_effectiveness_evidence_reviewed(scar: SupplierSCAR, reply_version: int) -> None:
    history = history_for(scar)
    for receipt in history.stage_receipts:
        if receipt.stage == "effectiveness" and receipt.reply_version == reply_version:
            receipt.has_evidence = True
            scar.issuance_history = history.model_dump(mode="json")
            return


def extend_deadline(db: AsyncSession, scar: SupplierSCAR, change: SCARDeadlineChange, actor: uuid.UUID) -> None:
    history = history_for(scar)
    dates = _dates_for(history)
    if scar.status in {"draft", "closed"} or change.stage not in dates:
        raise ValueError("只有正式进行中的阶段可延期")
    if any(receipt.stage == change.stage for receipt in history.stage_receipts):
        raise ValueError("已有收件记录的阶段不能变更承诺期限")
    if change.old_due_at != dates[change.stage] or change.new_due_at <= change.old_due_at:
        raise ValueError("请核对当前承诺期限，并填写更晚的截止时间")
    dates[change.stage] = change.new_due_at
    if not dates["containment"] < dates["corrective_plan"] < dates["effectiveness"]:
        raise ValueError("延期后的阶段期限必须保持原有先后顺序")
    approved = SCARApprovedDeadlineChange(**change.model_dump(), approved_by=actor, approved_at=datetime.now(UTC))
    history.deadline_changes.append(approved)
    scar.issuance_history = history.model_dump(mode="json")
    scar.due_date = dates["effectiveness"].date()
    _audit(db, scar, "EXTEND_DEADLINE", actor, approved.model_dump(mode="json"))


async def current_tasks(
    db: AsyncSession,
    user_id: uuid.UUID,
    as_of: datetime | None,
    factory_ids: list[uuid.UUID] | None,
    product_line_codes: list[str] | None,
) -> list[dict]:
    query = select(SupplierSCAR).where(
        SupplierSCAR.status.not_in(("draft", "closed", "verified")),
        SupplierSCAR.issuance_history["versions"][-1]["owner_id"].astext == str(user_id),
    )
    if factory_ids is not None:
        query = query.where(SupplierSCAR.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        query = query.where(SupplierSCAR.product_line_code.in_(product_line_codes))

    tasks = []
    for scar in await db.scalars(query):
        history = history_for(scar)
        if as_of is not None and history.versions[-1].issued_at > as_of:
            continue
        stage_statuses = milestones(history, as_of)
        current = next((stage for stage in stage_statuses if stage.received_at is None), None)
        if current is None:
            current = next((stage for stage in reversed(stage_statuses) if stage.evidence_pending), None)
        if current:
            tasks.append({
                "scar_id": str(scar.scar_id), "scar_no": scar.scar_no, "owner_id": str(user_id),
                "stage": current.name, "due_at": current.due_at, "overdue": current.overdue,
                "record_url": f"/scars/{scar.scar_id}",
            })
    return sorted(tasks, key=lambda item: (item["due_at"], item["scar_no"]))
