import uuid
from datetime import UTC, datetime, timedelta
from unicodedata import normalize
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord, ShipmentRecord
from app.schemas.complaint_evidence import (
    ComplaintCloseRequest, ComplaintClosure, ComplaintDelivery, ComplaintDeliveryRecord, ComplaintDuplicateReview,
    ComplaintEvidence, ComplaintEvidenceRequest, ComplaintImpactConfirmation, ComplaintIntake, ComplaintPreviousClosure,
    ComplaintReopening, ComplaintReopenRequest, ComplaintReply, ComplaintReplyReceipt, ComplaintReplySchedule,
    ComplaintReplyRequest, ComplaintSource, ComplaintWorkflow,
    ComplaintScheduleRequest, ComplaintShipmentNotice, ComplaintShipmentNoticeRequest,
)
from app.schemas.customer_quality import ComplaintCreate, ComplaintDetailResponse, ComplaintResponse
from app.services.embedding_outbox import enqueue_embedding

REPLY_STAGES = {"acknowledge": "acknowledgement", "preliminary": "preliminary", "final": "final"}
REPLY_STAGE_LABELS = {"acknowledge": "接收确认", "preliminary": "初步回复", "final": "最终答复"}


def workflow(complaint: CustomerComplaint) -> ComplaintWorkflow:
    return ComplaintWorkflow.model_validate(complaint.workflow_evidence or {})


def _audit(db, complaint, action, actor_id, fields):
    db.add(AuditLog(
        table_name=CustomerComplaint.__tablename__, record_id=complaint.complaint_id, factory_id=complaint.factory_id,
        action=action, operated_by=actor_id, changed_fields=fields,
    ))


def _keys(site: str | None, case_no: str | None) -> tuple[str | None, str | None]:
    if not site or not case_no:
        return None, None
    return tuple(normalize("NFKC", value).strip().casefold() for value in (site, case_no))


async def prepare_intake(db, data: ComplaintCreate, factory_id, actor_id) -> tuple[ComplaintIntake, CustomerComplaint | None]:
    now = datetime.now(UTC)
    if data.received_at and (data.received_at.date() != data.received_date or data.received_at > now):
        raise ValueError("客户实际接收时间须与接收日期一致且不能晚于当前时间")
    site_key, case_key = _keys(data.customer_site, data.customer_case_no)
    source = ComplaintSource(**data.source.model_dump(), recorded_by=actor_id, recorded_at=now) if data.source else None
    if case_key:
        # A customer row lock is already held by the caller, including when the case does not exist yet.
        existing = await db.scalar(select(CustomerComplaint).where(
            CustomerComplaint.customer_id == data.customer_id, CustomerComplaint.factory_id == factory_id,
            text("(workflow_evidence #>> '{intake,site_key}') = :original_site").bindparams(original_site=site_key),
            text("(workflow_evidence #>> '{intake,case_key}') = :original_case").bindparams(original_case=case_key),
        ).with_for_update())
        if existing is not None:
            history = workflow(existing)
            if existing.product_line_code != data.product_line_code or any(value and original and value != original for value, original in (
                (data.product_id, existing.product_id), (data.batch_no, existing.batch_no),
                (data.product_revision, history.intake.product_revision),
            )):
                raise ValueError("客户原单号已存在，新增来源前须核对产品、版本、批次和厂线")
            if data.prior_complaint_id and data.prior_complaint_id != history.intake.prior_complaint_id:
                raise ValueError("客户原单已记录其他历史来源")
            if source and not any((previous.channel, previous.reference) == (source.channel, source.reference)
                                  for previous in history.intake.sources):
                history.intake.sources.append(source)
                existing.workflow_evidence = history.model_dump(mode="json")
                _audit(db, existing, "ADD_CUSTOMER_SOURCE", actor_id, source.model_dump(mode="json"))
                await db.commit()
                await db.refresh(existing)
            return history.intake, existing

    if data.prior_complaint_id:
        prior = await db.get(CustomerComplaint, data.prior_complaint_id)
        if (prior is None or prior.status != "closed" or prior.closed_at is None or source is None
                or (prior.factory_id, prior.product_line_code, prior.customer_id, prior.product_id) != (
                    factory_id, data.product_line_code, data.customer_id, data.product_id)
                or not prior.batch_no or not data.batch_no or prior.batch_no == data.batch_no
                or data.received_at and data.received_at <= prior.closed_at):
            raise ValueError("仅可用实际客户来件关联同范围已结案且不同批次的原客诉")

    duplicate_review = None
    if case_key is None and data.product_id and data.batch_no:
        candidates = await db.scalars(select(CustomerComplaint.complaint_id).where(
            CustomerComplaint.customer_id == data.customer_id, CustomerComplaint.factory_id == factory_id,
            CustomerComplaint.product_line_code == data.product_line_code, CustomerComplaint.product_id == data.product_id,
            CustomerComplaint.batch_no == data.batch_no,
            CustomerComplaint.received_date.between(data.received_date - timedelta(days=7), data.received_date),
        ).order_by(CustomerComplaint.received_date.desc(), CustomerComplaint.complaint_id).limit(10))
        duplicate_review = ComplaintDuplicateReview(candidate_ids=list(candidates))
    return ComplaintIntake(
        customer_site=data.customer_site, customer_case_no=data.customer_case_no, site_key=site_key, case_key=case_key,
        product_revision=data.product_revision, received_at=data.received_at, sources=[source] if source else [],
        duplicate_review=duplicate_review, prior_complaint_id=data.prior_complaint_id,
    ), None


def confirmation_policy(customer: Customer | None) -> tuple[bool, str | None]:
    for item in reversed(customer.csr_list or [] if customer else []):
        if isinstance(item, dict) and item.get("type") == "complaint_closure" and type(item.get("customer_confirmation_required")) is bool:
            return item["customer_confirmation_required"], item.get("reference") if isinstance(item.get("reference"), str) else None
    return False, None


async def detail(db: AsyncSession, complaint: CustomerComplaint) -> ComplaintDetailResponse:
    history = workflow(complaint)
    required, policy_reference = confirmation_policy(await db.get(Customer, complaint.customer_id))
    confirmed = history.impact_confirmation
    prior_approvals = {item.closed_at: item for item in history.closure_history}
    shipments = []
    if complaint.batch_no:
        query = select(ShipmentRecord).where(
            ShipmentRecord.factory_id == complaint.factory_id, ShipmentRecord.customer_id == complaint.customer_id,
            ShipmentRecord.product_line_code == complaint.product_line_code, ShipmentRecord.batch_no == complaint.batch_no,
        )
        if history.intake.customer_site:
            query = query.where(ShipmentRecord.destination == history.intake.customer_site)
        shipments = list(await db.scalars(query.order_by(ShipmentRecord.shipment_date, ShipmentRecord.shipment_id)))
    return ComplaintDetailResponse(
        **ComplaintResponse.model_validate(complaint).model_dump(),
        **history.intake.model_dump(exclude={"site_key", "case_key"}), reply_history=history.reply_history,
        closure_evidence=history.closure_evidence, closure_history=history.closure_history,
        customer_confirmation_required=required, customer_confirmation_policy=policy_reference,
        reported_quantity=history.reported_quantity if history.reported_quantity is not None else complaint.impact_qty,
        confirmed_quantity=len(confirmed.serial_numbers) if confirmed else None,
        confirmed_serial_numbers=confirmed.serial_numbers if confirmed else [],
        confirmation_evidence_ref=confirmed.evidence_reference if confirmed else None,
        confirmed_shipment_ids=confirmed.shipments if confirmed else {},
        confirmation_origin=confirmed.origin if confirmed else None,
        fmea_reference=history.fmea_reference,
        reopenings=history.reopenings,
        previous_closures=[
            ComplaintPreviousClosure(closed_at=row.previous_closed_at, approval=prior_approvals.get(row.previous_closed_at))
            for row in history.reopenings
        ],
        additional_reported_serial_numbers=[serial for row in history.reopenings for serial in row.new_serial_numbers],
        shipment_notices=history.shipment_notices, reply_schedule=history.reply_schedule,
        affected_scope={
            "customer_shipments": [{
                "shipment_id": str(row.shipment_id), "shipment_date": row.shipment_date.isoformat(),
                "quantity": row.quantity, "destination": row.destination,
            } for row in shipments],
            "shipment_quantity": sum(row.quantity for row in shipments) if shipments else None,
            "shipment_status": "matched" if shipments else "pending_verification",
            "shipment_status_reason": None if shipments else "未找到同客户、工厂、产品线和批次的实际发运",
            "supplier_lot_status": "pending_verification",
            "supplier_lot_status_reason": "待按实际装配和领用证明关联来料批次",
        },
    )


async def stage_confirmed_impact(db, complaint, history, values, actor_id):
    serials = values.get("confirmed_serial_numbers")
    reference = values.get("confirmation_evidence_ref")
    if serials is None or not reference:
        raise ValueError("确认影响产品须提供实际序列号和判定凭证")
    unique = {}
    for serial in serials:
        unique.setdefault(normalize("NFKC", serial).casefold(), serial)
    serial_numbers = list(unique.values())
    if values.get("impact_qty", len(serial_numbers)) != len(serial_numbers):
        raise ValueError("确认数量须与不重复的已核实序列号一致")
    shipment_links = values.get("confirmed_shipment_ids") or {}
    if not set(shipment_links) <= set(serial_numbers):
        raise ValueError("发运凭证只能关联已核实的同一序列号")
    for shipment_id in set(shipment_links.values()):
        shipment = await db.get(ShipmentRecord, shipment_id)
        linked_qty = sum(link == shipment_id for link in shipment_links.values())
        if (shipment is None or (shipment.factory_id, shipment.customer_id, shipment.product_line_code, shipment.batch_no) != (
                complaint.factory_id, complaint.customer_id, complaint.product_line_code, complaint.batch_no)
                or history.intake.customer_site and shipment.destination != history.intake.customer_site
                or linked_qty > shipment.quantity):
            raise ValueError("逐件发运凭证与本单客户、厂线、批次、地点或实际数量不符")
    previous = history.impact_confirmation
    origin = values.get("confirmation_origin")
    if previous is not None and previous.evidence_reference == reference:
        if (previous.serial_numbers, previous.shipments, previous.origin) != (serial_numbers, shipment_links, origin):
            raise ValueError("同一确认凭证不可覆盖原判定范围")
        return previous
    return ComplaintImpactConfirmation(
        serial_numbers=serial_numbers, evidence_reference=reference, shipments=shipment_links,
        confirmed_by=actor_id, confirmed_at=datetime.now(UTC), origin=origin,
    )


async def record_shipment_notice(db, complaint, request: ComplaintShipmentNoticeRequest, actor_id) -> ComplaintShipmentNotice:
    if complaint.status in {"closed", "cancelled"}:
        raise ValueError("已完成的客诉不能登记新发运通知")
    history = workflow(complaint)
    previous = next((row for row in history.shipment_notices if row.notice_version == request.notice_version), None)
    if previous is not None:
        if previous.model_dump(include=set(ComplaintShipmentNoticeRequest.model_fields)) != request.model_dump():
            raise ValueError("现有通知版本须保留原送达或未送达证据")
        return previous
    now = datetime.now(UTC)
    if request.notified_at > now or request.recipient_confirmed_at and (
        request.delivery_status != "delivered" or not request.notified_at <= request.recipient_confirmed_at <= now
    ):
        raise ValueError("客户确认时间须对应真实已通知的结果")
    evidence = request.shipment_evidence
    serials = {normalize("NFKC", serial).casefold() for serial in evidence.confirmed_serial_numbers}
    shipment = await db.get(ShipmentRecord, evidence.shipment_id)
    if (shipment is None or request.recipient_customer_id != complaint.customer_id
            or not complaint.batch_no or (shipment.factory_id, shipment.product_line_code, shipment.customer_id, shipment.batch_no) != (
                complaint.factory_id, complaint.product_line_code, complaint.customer_id, complaint.batch_no,
            )
            or shipment.destination != request.recipient_site
            or history.intake.customer_site and history.intake.customer_site != request.recipient_site
            or shipment.shipment_date > request.notified_at.date()
            or request.affected_quantity != len(serials) or len(serials) != len(evidence.confirmed_serial_numbers)
            or not request.affected_quantity <= min(shipment.quantity, complaint.impact_qty)):
        raise ValueError("通知范围须与实际发运的客户、地点、产线、批次和已核对的序列号一致")
    if history.impact_confirmation and not serials <= {
        normalize("NFKC", serial).casefold() for serial in history.impact_confirmation.serial_numbers
    }:
        raise ValueError("发运通知含有未确认影响的序列号")
    notice = ComplaintShipmentNotice(
        **request.model_dump(), notice_id=uuid.uuid4(), shipment_id=shipment.shipment_id,
        containment_task_id=uuid.uuid5(complaint.complaint_id, f"shipment-containment:{shipment.shipment_id}"),
        requires_follow_up=request.delivery_status != "delivered",
        recorded_by=actor_id, recorded_at=now,
    )
    history.shipment_notices.append(notice)
    complaint.workflow_evidence = history.model_dump(mode="json")
    _audit(db, complaint, "RECORD_SHIPMENT_NOTICE", actor_id, notice.model_dump(mode="json"))
    await enqueue_embedding(db, "complaint", complaint.complaint_id, complaint.product_line_code, complaint.factory_id)
    await db.commit()
    return notice


def _completed_stages(history: ComplaintWorkflow, as_of: datetime) -> set[str]:
    minimum_version = history.reopenings[-1].previous_final_version if history.reopenings else 0
    effective = {reply.stage for reply in history.reply_history
                 if reply.version > minimum_version and reply.approval_by and reply.delivery_reference
                 and reply.delivery_status in {"sent", "delivered"} and (reply.delivered_at or reply.recorded_at) <= as_of}
    return {stage for stage, reply_stage in REPLY_STAGES.items() if reply_stage in effective}


def _current_reply_task(complaint, history: ComplaintWorkflow, as_of: datetime) -> dict | None:
    schedule = history.reply_schedule
    if schedule is None or as_of < schedule.checked_at:
        return None
    completed = _completed_stages(history, as_of)
    stage = next((stage for stage in REPLY_STAGES if stage not in completed), None)
    if stage is None:
        return None
    due_at = getattr(schedule.deadlines, stage)
    task_id = str(uuid.uuid5(complaint.complaint_id, f"customer-reply:{stage}"))
    return {
        "id": task_id, "task_id": task_id, "source_id": str(complaint.complaint_id), "owner_id": str(complaint.assignee_id),
        "task_kind": "customer_complaint_reply", "title": complaint.complaint_no, "stage": stage,
        "status": "overdue" if as_of > due_at else "pending", "due_at": due_at.isoformat(),
        "due_date": due_at.date().isoformat(), "reason": REPLY_STAGE_LABELS[stage],
        "record_url": f"/customer-quality/complaints/{complaint.complaint_id}",
    }


async def schedule_replies(db, complaint, request: ComplaintScheduleRequest, actor_id) -> dict:
    if complaint.status in {"closed", "cancelled"} or complaint.assignee_id is None:
        raise ValueError("须为未完成的客诉指定负责人后安排回复")
    try:
        zone = ZoneInfo(request.factory_timezone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError("需要有效的工厂 IANA 时区") from error
    dates = [getattr(request.deadlines, stage) for stage in REPLY_STAGES]
    now = datetime.now(UTC)
    if (request.checked_at > now or dates != sorted(set(dates))
            or any(instant.utcoffset() != instant.astimezone(zone).utcoffset() for instant in (*dates, request.checked_at))):
        raise ValueError("阶段期限须按工厂本地时间依次填写，核对时点不得在未来")
    history = workflow(complaint)
    if not set(request.completed_stages) <= _completed_stages(history, request.checked_at):
        raise ValueError("已完成的回复阶段须有实际发送凭证")
    old = history.reply_schedule
    if old is None or old.model_dump(include=set(ComplaintScheduleRequest.model_fields)) != request.model_dump():
        current = ComplaintReplySchedule(**request.model_dump(), recorded_by=actor_id, recorded_at=now)
        if old and current.checked_at < old.checked_at:
            raise ValueError("请刷新后记录当前回复期限")
        history.reply_schedule = current
        complaint.workflow_evidence = history.model_dump(mode="json")
        _audit(db, complaint, "SCHEDULE_CUSTOMER_REPLIES", actor_id, current.model_dump(mode="json"))
        await db.commit()
    return _current_reply_task(complaint, history, request.checked_at) or {"task_id": None, "status": "complete"}


async def current_tasks(db, user_id, as_of, factory_ids, product_line_codes) -> list[dict]:
    query = select(CustomerComplaint).where(
        CustomerComplaint.assignee_id == user_id, CustomerComplaint.status.in_(["open", "investigating", "responded"]),
        func.jsonb_typeof(CustomerComplaint.workflow_evidence["reply_schedule"]) == "object",
    )
    if factory_ids is not None:
        query = query.where(CustomerComplaint.factory_id.in_(factory_ids))
    if product_line_codes is not None:
        query = query.where(CustomerComplaint.product_line_code.in_(product_line_codes))
    instant = as_of or datetime.now(UTC)
    return [task for row in await db.scalars(query)
            if (task := _current_reply_task(row, workflow(row), instant)) is not None]


def _delivery_event(request: ComplaintDelivery, actor_id) -> ComplaintDeliveryRecord:
    fields = request.model_dump(include={"delivery_status", "delivery_reference", "delivered_at"})
    if (request.delivery_status == "draft") != (request.delivery_reference is None):
        raise ValueError("录入外发结果时须提供实际发送或回执凭证，草稿不使用外发凭证")
    now = datetime.now(UTC)
    if request.delivered_at and (request.delivery_status != "delivered" or request.delivered_at > now):
        raise ValueError("送达时间须对应实际送达结果且不能晚于当前时间")
    return ComplaintDeliveryRecord(**fields, recorded_by=actor_id, recorded_at=now)


def _ensure_case_editable(complaint):
    if complaint.status not in {"open", "investigating", "responded"}:
        raise ValueError("当前客诉状态不允许新增正式回复或结案凭证")


async def record_reply(db, complaint, request: ComplaintReplyRequest, actor_id, request_key) -> ComplaintReply:
    history = workflow(complaint)
    by_version = {reply.version: reply for reply in history.reply_history}
    by_key = history.reply_keys.get(request_key) if request_key else None
    previous = next((reply for reply in history.reply_history if reply.reply_id == by_key), None) if by_key else by_version.get(request.version)
    if previous:
        original = previous.model_dump(include={"stage", "version", "text", "report_reference", "channel", "recipient_customer_id"})
        original.update(previous.delivery_history[0].model_dump(include={"delivery_status", "delivery_reference", "delivered_at"}))
        if original != request.model_dump() | {"version": request.version or previous.version} or previous.recorded_by != actor_id:
            raise ValueError("回复版本或重复请求编号已用于其他内容")
        return previous
    _ensure_case_editable(complaint)
    if request.recipient_customer_id != complaint.customer_id:
        raise ValueError("回复收件方与客诉客户不一致")
    highest = max(by_version, default=0)
    version = request.version or highest + 1
    if version <= highest:
        raise ValueError("只能新增高于当前版本的回复")
    event = _delivery_event(request, actor_id)
    _ensure_unique_delivery(history, version, event.delivery_reference)
    reply = ComplaintReply(
        **(request.model_dump() | {"version": version}), reply_id=uuid.uuid4(), recorded_by=actor_id,
        recorded_at=event.recorded_at, approval_by=actor_id if event.delivery_status != "draft" else None,
        delivery_history=[event],
    )
    history.reply_history.append(reply)
    if request_key:
        history.reply_keys[request_key] = reply.reply_id
    complaint.workflow_evidence = history.model_dump(mode="json")
    _audit(db, complaint, "RECORD_COMPLAINT_REPLY", actor_id, reply.model_dump(mode="json"))
    await db.commit()
    return reply


def _ensure_unique_delivery(history, version, reference):
    if reference and any(reply.version != version and any(record.delivery_reference == reference for record in reply.delivery_history)
                         for reply in history.reply_history):
        raise ValueError("外发凭证已用于其他回复版本")


async def record_receipt(db, complaint, request: ComplaintReplyReceipt, actor_id) -> ComplaintReply:
    history = workflow(complaint)
    reply = next((reply for reply in history.reply_history if reply.version == request.version), None)
    if reply is None or request.delivery_status == "draft":
        raise ValueError("外发回执须对应已保存的回复版本")
    event = _delivery_event(request, actor_id)
    _ensure_unique_delivery(history, request.version, event.delivery_reference)
    if any((old.delivery_status, old.delivery_reference, old.delivered_at) == (event.delivery_status, event.delivery_reference, event.delivered_at)
           for old in reply.delivery_history):
        return reply
    _ensure_case_editable(complaint)
    reply.delivery_history.append(event)
    if reply.delivery_status != "delivered" or event.delivery_status == "delivered" and reply.delivered_at is None:
        reply.delivery_status, reply.delivery_reference, reply.delivered_at = event.delivery_status, event.delivery_reference, event.delivered_at
    reply.approval_by = reply.approval_by or actor_id
    complaint.workflow_evidence = history.model_dump(mode="json")
    _audit(db, complaint, "RECORD_REPLY_RECEIPT", actor_id, {"version": reply.version, **event.model_dump(mode="json")})
    await db.commit()
    return reply


async def record_evidence(db, complaint, request: ComplaintEvidenceRequest, actor_id) -> ComplaintEvidence:
    _ensure_case_editable(complaint)
    history = workflow(complaint)
    allowed = {"disposition": {"completed", "not_required"}, "corrective_evidence": {"verified", "not_required"},
               "customer_confirmation": {"accepted", "rejected"}}
    if request.status not in allowed[request.kind]:
        raise ValueError("该结案凭证的结论与业务类型不一致")
    if request.kind == "customer_confirmation" and not any(
        reply.version == request.reply_version and reply.stage == "final" and reply.delivery_status == "delivered"
        for reply in history.reply_history
    ):
        raise ValueError("客户确认须关联已送达的同一终稿版本")
    previous = next((item for item in history.closure_evidence if (item.kind, item.reference) == (request.kind, request.reference)), None)
    if previous is not None:
        if previous.model_dump(include=set(ComplaintEvidenceRequest.model_fields)) != request.model_dump():
            raise ValueError("结案凭证编号已用于其他内容")
        return previous
    evidence = ComplaintEvidence(**request.model_dump(), evidence_id=uuid.uuid4(), recorded_by=actor_id, recorded_at=datetime.now(UTC))
    history.closure_evidence.append(evidence)
    complaint.workflow_evidence = history.model_dump(mode="json")
    _audit(db, complaint, "RECORD_CLOSURE_EVIDENCE", actor_id, evidence.model_dump(mode="json"))
    await db.commit()
    return evidence


def delivered_final(history: ComplaintWorkflow) -> ComplaintReply:
    reply = next((reply for reply in reversed(history.reply_history) if reply.stage == "final"), None)
    if (reply is None or reply.delivery_status != "delivered" or not reply.delivery_reference or not reply.approval_by
            or history.reopenings and reply.version <= history.reopenings[-1].previous_final_version):
        raise ValueError("当前终稿须已有审批及实际送达凭证")
    return reply


def stage_reopening(complaint, request: ComplaintReopenRequest, actor_id) -> ComplaintReopening:
    history = workflow(complaint)
    previous = next((row for row in history.reopenings if row.customer_evidence_ref == request.customer_evidence_ref), None)
    if previous is not None:
        if previous.model_dump(include=set(ComplaintReopenRequest.model_fields)) != request.model_dump():
            raise ValueError("同一补充凭证不能修改原报告内容")
        return previous
    if complaint.status != "closed" or complaint.closed_at is None:
        raise ValueError("仅可凭客户新报序列号重开已结案客诉")
    known = [complaint.serial_number] if complaint.serial_number else []
    if history.impact_confirmation:
        known.extend(history.impact_confirmation.serial_numbers)
    known.extend(serial for row in history.reopenings for serial in row.new_serial_numbers)
    was_reported = {normalize("NFKC", serial).casefold() for serial in known}
    reported = {normalize("NFKC", serial).casefold() for serial in request.new_serial_numbers}
    if len(reported) != len(request.new_serial_numbers) or was_reported & reported:
        raise ValueError("补充的客户序列号已登记或有重复")
    reopening = ComplaintReopening(
        **request.model_dump(), reopened_by=actor_id, reopened_at=datetime.now(UTC), previous_closed_at=complaint.closed_at,
        previous_final_version=max((reply.version for reply in history.reply_history), default=0),
    )
    history.reopenings.append(reopening)
    history.reply_schedule = None
    complaint.workflow_evidence = history.model_dump(mode="json")
    return reopening


async def _verify_rma_disposition(db, complaint, references: set[str]) -> bool:
    rmas = list(await db.scalars(select(RMARecord).where(RMARecord.complaint_id == complaint.complaint_id)))
    if not rmas:
        return False
    if any(row.factory_id != complaint.factory_id or row.customer_id != complaint.customer_id
           or row.product_line_code != complaint.product_line_code or row.status != "closed" for row in rmas):
        raise ValueError("关联退货单须完成同范围的实际收货和处置后关闭")
    audits = await db.scalars(select(AuditLog).where(
        AuditLog.table_name == RMARecord.__tablename__, AuditLog.record_id.in_([row.rma_id for row in rmas]),
        AuditLog.action == "TRANSITION", AuditLog.changed_fields["status"]["after"].astext == "closed",
    ))
    evidence_ids = set()
    verified_references = set()
    for audit in audits:
        proof = (audit.changed_fields or {}).get("closure") or {}
        dispositions = set(proof.get("disposition_references") or ([proof["disposition_reference"]] if proof.get("disposition_reference") else []))
        if dispositions and dispositions <= references and proof.get("received_qty", 0) > 0 and proof["received_qty"] == proof.get("disposed_qty"):
            evidence_ids.add(audit.record_id)
            verified_references.update(dispositions)
    if evidence_ids != {row.rma_id for row in rmas} or verified_references != references:
        raise ValueError("客诉结案须引用每张关联退货单已经核对的实收及处置凭证")
    return True


async def verify_closure(db, complaint, request: ComplaintCloseRequest, actor_id, now) -> ComplaintClosure:
    history = workflow(complaint)
    actual = delivered_final(history)
    supplied = request.final_reply
    if (supplied.version, supplied.delivery_status, supplied.delivery_reference, supplied.delivered_at) != (
        actual.version, "delivered", actual.delivery_reference, actual.delivered_at,
    ) or actual.delivered_at is None:
        raise ValueError("结案凭证必须是当前终稿的实际送达编号及时间")
    references = set(request.disposition.references)
    if not references or request.disposition.status not in {"completed", "complete", "not_required"}:
        raise ValueError("缺少实际处置凭证或无须处置的批准依据")
    linked_rmas = await _verify_rma_disposition(db, complaint, references)
    disposition_status = "completed" if request.disposition.status == "complete" else request.disposition.status
    if linked_rmas and request.disposition.status == "not_required" or not linked_rmas and not references <= {
        item.reference for item in history.closure_evidence if item.kind == "disposition" and item.status == disposition_status
    }:
        raise ValueError("处置凭证与已核对的实际记录不一致")
    correction = request.corrective_evidence
    if complaint.capa_ref_id:
        capa = await db.get(CAPAEightD, complaint.capa_ref_id)
        if (capa is None or capa.factory_id != complaint.factory_id or capa.product_line_code != complaint.product_line_code
                or capa.status not in {"D8_CLOSURE", "CLOSED", "ARCHIVED"} or correction.status != "verified"
                or correction.reference != capa.document_no):
            raise ValueError("关联纠正单须已完成验证与签核，并引用该正式单号")
    elif correction.status not in {"verified", "not_required"} or not any(
        item.kind == "corrective_evidence" and (item.status, item.reference) == (correction.status, correction.reference)
        for item in history.closure_evidence
    ):
        raise ValueError("缺少已经核对的纠正证据或无须纠正的批准依据")
    required, policy_reference = confirmation_policy(await db.get(Customer, complaint.customer_id))
    confirmation = request.customer_confirmation
    latest = next((item for item in reversed(history.closure_evidence)
                   if item.kind == "customer_confirmation" and item.reply_version == actual.version), None)
    if latest and latest.status == "rejected":
        raise ValueError("客户拒绝当前版本，须继续调查或重新回复")
    if required or confirmation and confirmation.status == "accepted":
        if (confirmation is None or confirmation.status != "accepted" or confirmation.reply_version != actual.version
                or latest is None or latest.status != "accepted" or latest.reference != confirmation.reference):
            raise ValueError("按客户约定须保留当前终稿的实际接受凭证")
    elif confirmation and (confirmation.status != "not_required" or policy_reference and confirmation.reference != policy_reference):
        raise ValueError("客户确认条件与已登记的约定不一致")
    closure = ComplaintClosure(**request.model_dump(), closed_by=actor_id, closed_at=now)
    history.closure_history.append(closure)
    complaint.workflow_evidence = history.model_dump(mode="json")
    return closure
