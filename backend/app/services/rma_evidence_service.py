import uuid
from datetime import UTC, datetime
from unicodedata import normalize

from app.core.factory_scope import (
    get_user_factory_ids, get_user_product_line_codes, resolve_factory_scope, resolve_product_line_scope,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit import AuditLog
from app.models.customer_quality import RMARecord
from app.models.user import User
from app.schemas.customer_quality import RMADetailResponse, RMARecordResponse
from app.schemas.rma_evidence import (
    RMAAnalysis, RMAAnalysisDelivery, RMAAnalysisDeliveryRequest, RMAAnalysisRequest,
    RMAAuthorization, RMAAuthorizationRequest, RMAInventoryAck, RMAInventoryAckRequest, RMAInventoryState,
    RMACompensation, RMACompensationRequest, RMADisposition, RMADispositionApproval, RMADispositionApprovalRequest,
    RMADispositionRequest, RMAFormalClosure, RMAFormalClosureRequest, RMAResponsibility, RMAResponsibilityRequest,
    RMALabTransfer, RMALabTransferRequest, RMAQuarantine, RMAQuarantineRequest, RMAReceipt, RMAReceiptRequest,
    RMAUnit, RMAWorkflow,
)
from app.services.embedding_outbox import enqueue_embedding


def workflow(rma: RMARecord) -> RMAWorkflow:
    history = RMAWorkflow.model_validate(rma.workflow_evidence or {})
    if history.legacy_unit is None and not history.receipts and rma.received_date and rma.serial_number:
        # A historical receipt date and physical serial establish one identified unit.
        history.legacy_unit = RMAUnit(serial_number=rma.serial_number, accepted=True)
    return history


def units(history: RMAWorkflow) -> list[RMAUnit]:
    return ([history.legacy_unit] if history.legacy_unit else []) + [unit for receipt in history.receipts for unit in receipt.units]


def detail(rma: RMARecord) -> RMADetailResponse:
    history = workflow(rma)
    received_units = units(history)
    unknown_legacy_quantity = rma.received_date is not None and not received_units
    pending = {
        _key(serial) for request in history.quarantine_requests if _confirmed_at(request) is None
        for serial in request.serial_numbers
    }
    disposed_qty = sum(execution.quantity for execution in history.dispositions)
    return RMADetailResponse(
        **RMARecordResponse.model_validate(rma).model_dump(), requested_qty=rma.return_qty,
        product_revision=history.product_revision, customer_site=history.customer_site, authorization=history.authorization,
        fmea_reference=history.fmea_reference,
        authorization_state="authorized" if history.authorization else "pending_review",
        received_qty=None if unknown_legacy_quantity else len(received_units),
        accepted_received_qty=None if unknown_legacy_quantity else sum(unit.accepted for unit in received_units),
        receipts=history.receipts, units=received_units, quarantine_requests=history.quarantine_requests,
        lab_transfers=history.lab_transfers, analysis_records=history.analysis_records,
        responsibility_decisions=history.responsibility_decisions, disposition_approvals=history.disposition_approvals,
        dispositions=history.dispositions, disposed_qty=disposed_qty, compensations=history.compensations,
        compensated_qty=sum(row.quantity for row in history.compensations), closure=history.closure,
        inventory=RMAInventoryState(
            quarantined_qty=None if unknown_legacy_quantity else len(received_units) - len(pending) - disposed_qty,
            pending_confirmation_qty=len(pending), pending_confirmation=unknown_legacy_quantity or bool(pending),
        ),
    )


def audit(db, rma, action, actor_id, fields):
    db.add(AuditLog(
        table_name=RMARecord.__tablename__, record_id=rma.rma_id, factory_id=rma.factory_id,
        action=action, operated_by=actor_id, changed_fields=fields,
    ))


def _key(value: str) -> str:
    return normalize("NFKC", value).strip().casefold()


async def _persist(db, rma, history, action, actor_id, evidence):
    rma.workflow_evidence = history.model_dump(mode="json")
    audit(db, rma, action, actor_id, evidence.model_dump(mode="json"))
    await enqueue_embedding(db, "rma", rma.rma_id, rma.product_line_code, rma.factory_id)
    await db.commit()


def stage_authorization(db, rma: RMARecord, request: RMAAuthorizationRequest, actor_id: uuid.UUID) -> RMAAuthorization:
    history = workflow(rma)
    previous = history.authorization
    if previous is not None:
        if previous.model_dump(include=set(RMAAuthorizationRequest.model_fields)) != request.model_dump():
            raise ValueError("已批准的退货范围不可直接替换")
        return previous
    if rma.status not in {"open", "analysis", "action_pending"}:
        raise ValueError("已处置或结案的退货申请不能再批准授权")
    if request.valid_from and request.valid_until < request.valid_from:
        raise ValueError("授权到期日不能早于生效日")
    if len({_key(serial) for serial in request.serial_numbers}) != len(request.serial_numbers):
        raise ValueError("授权序列号重复")
    if request.method == "documents_only":
        if request.authorized_qty or request.serial_numbers:
            raise ValueError("仅资料的授权不得包含实物数量或序列号")
    elif (not 0 < request.authorized_qty <= rma.return_qty or not request.receiving_address
          or not (request.serial_numbers or rma.batch_no) or not rma.product_id
          or request.serial_numbers and len(request.serial_numbers) != request.authorized_qty):
        raise ValueError("实物退货授权须核对申请量、产品、序列号或批次以及收货地址")
    authorization = RMAAuthorization(
        **request.model_dump(), authorization_id=uuid.uuid4(), approved_by=actor_id, approved_at=datetime.now(UTC),
        customer_id=rma.customer_id, product_id=rma.product_id, product_revision=history.product_revision, batch_no=rma.batch_no,
    )
    history.authorization = authorization
    rma.workflow_evidence = history.model_dump(mode="json")
    audit(db, rma, "APPROVE_RETURN_AUTHORIZATION", actor_id, authorization.model_dump(mode="json"))
    return authorization


def _shipment_exception(authorization: RMAAuthorization | None, request: RMAReceiptRequest):
    if authorization is None or authorization.method == "documents_only":
        return "authorization_pending"
    if request.received_at.date() > authorization.valid_until:
        return "authorization_expired"
    if authorization.valid_from and request.received_at.date() < authorization.valid_from:
        return "authorization_not_yet_effective"
    if not request.receiving_address:
        return "address_unverified"
    if _key(request.receiving_address) != _key(authorization.receiving_address or ""):
        return "address_mismatch"
    if request.package_damaged:
        return "damaged_package"
    return None


async def record_receipt(db, rma: RMARecord, request: RMAReceiptRequest, actor_id: uuid.UUID, request_key: str | None) -> RMAReceipt:
    history = workflow(rma)
    receipt_id = history.receipt_keys.get(request_key) if request_key else None
    previous = next((row for row in history.receipts if row.receipt_id == receipt_id or row.receipt_reference == request.receipt_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMAReceiptRequest.model_fields)) != request.model_dump():
            raise ValueError("重复收货单号或请求编号对应的实收内容不一致")
        return previous
    if rma.status not in {"open", "analysis", "action_pending"}:
        raise ValueError("当前退货单不能再登记实收")
    if request.received_at > datetime.now(UTC):
        raise ValueError("实际收货时间不能晚于当前时间")
    submitted = {_key(serial) for serial in request.serial_numbers}
    if request.quantity != len(submitted) or len(submitted) != len(request.serial_numbers):
        raise ValueError("实收数量须与不重复的实际序列号一致")
    existing = units(history)
    if submitted.intersection(_key(unit.serial_number) for unit in existing):
        raise ValueError("本单已登记这些退回序列号，不能重复计入实收")

    authorization = history.authorization
    exception = _shipment_exception(authorization, request)
    allowed_serials = {_key(serial) for serial in authorization.serial_numbers} if authorization else set()
    supplied_authorized_batch = bool(authorization and authorization.batch_no and request.batch_no
                                     and _key(request.batch_no) == _key(authorization.batch_no))
    mismatched_batch = bool(authorization and request.batch_no and not supplied_authorized_batch)
    remaining = authorization.authorized_qty - sum(unit.accepted for unit in existing) if authorization else 0
    recorded_units = []
    for serial in request.serial_numbers:
        problem = exception
        if problem is None and (mismatched_batch or (
            _key(serial) not in allowed_serials if allowed_serials else not supplied_authorized_batch
        )):
            problem = "out_of_scope"
        if problem is None and remaining <= 0:
            problem = "excess_quantity"
        if problem is None:
            remaining -= 1
        recorded_units.append(RMAUnit(
            serial_number=serial, location=request.warehouse_location, received_at=request.received_at, received_by=actor_id,
            receipt_reference=request.receipt_reference, accepted=problem is None,
            exception_status="pending_review" if problem else None, exception_reason=problem,
        ))
    receipt = RMAReceipt(
        **request.model_dump(), receipt_id=uuid.uuid4(), received_by=actor_id,
        exception_reason=next((unit.exception_reason for unit in recorded_units if unit.exception_reason), None),
        accepted_qty=sum(unit.accepted for unit in recorded_units), units=recorded_units,
    )
    history.receipts.append(receipt)
    if request_key:
        history.receipt_keys[request_key] = receipt.receipt_id
    received_date = request.received_at.date()
    rma.received_date = min(rma.received_date, received_date) if rma.received_date else received_date
    await _persist(db, rma, history, "RECORD_PHYSICAL_RECEIPT", actor_id, receipt)
    return receipt


def _confirmed_at(request: RMAQuarantine) -> datetime | None:
    if request.execution_mode == "manual":
        return request.executed_at
    return next((row.recorded_at for row in request.acknowledgements if row.status == "succeeded"), None)


def _apply_hold(request: RMAQuarantine, held_units: list[RMAUnit], actor_id: uuid.UUID) -> None:
    for unit in held_units:
        unit.location = request.location
        unit.quarantine_label = request.label
        unit.warehouse_custodian_id = actor_id


def _require_open(rma: RMARecord) -> None:
    if rma.status in {"closed", "cancelled"}:
        raise ValueError("已完成的退货单不能追加处理凭证")


def _select_units(history: RMAWorkflow, serial_numbers: list[str]) -> list[RMAUnit]:
    serial_keys = [_key(serial) for serial in serial_numbers]
    by_serial = {_key(unit.serial_number): unit for unit in units(history)}
    if len(serial_keys) != len(set(serial_keys)) or not set(serial_keys).issubset(by_serial):
        raise ValueError("须核对本单已实收的不重复序列号")
    return [by_serial[serial] for serial in serial_keys]


def _validate_warehouse_time(rma: RMARecord, operation_at: datetime, physical_units: list[RMAUnit]) -> None:
    if operation_at > datetime.now(UTC) or any(
        (unit.received_at is not None and operation_at < unit.received_at)
        or (unit.received_at is None and rma.received_date and operation_at.date() < rma.received_date)
        for unit in physical_units
    ):
        raise ValueError("仓库凭证时间须在实际收货后且不晚于当前时间")


async def record_quarantine(db, rma: RMARecord, request: RMAQuarantineRequest, actor_id: uuid.UUID) -> RMAQuarantine:
    history = workflow(rma)
    previous = next((row for row in history.quarantine_requests if row.execution_reference == request.execution_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMAQuarantineRequest.model_fields)) != request.model_dump():
            raise ValueError("同一仓库执行单号不能提交不同隔离内容")
        return previous
    _require_open(rma)
    held_units = _select_units(history, request.serial_numbers)
    already_held = {_key(serial) for row in history.quarantine_requests for serial in row.serial_numbers}
    if already_held.intersection(_key(unit.serial_number) for unit in held_units):
        raise ValueError("这些实物已有隔离执行凭证或待外部回执")
    _validate_warehouse_time(rma, request.executed_at or request.requested_at, held_units)
    hold = RMAQuarantine(**request.model_dump(), requested_by=actor_id)
    if request.execution_mode == "manual":
        _apply_hold(hold, held_units, actor_id)
    history.quarantine_requests.append(hold)
    await _persist(db, rma, history, "RECORD_RETURN_QUARANTINE", actor_id, hold)
    return hold


async def acknowledge_quarantine(db, rma: RMARecord, req: RMAInventoryAckRequest, actor_id: uuid.UUID) -> RMAInventoryAck:
    history = workflow(rma)
    previous = next(
        (ack for row in history.quarantine_requests for ack in row.acknowledgements
         if ack.acknowledgement_id == req.acknowledgement_id), None,
    )
    if previous is not None:
        if previous.model_dump(include=set(RMAInventoryAckRequest.model_fields)) != req.model_dump():
            raise ValueError("同一外部回执编号不能对应不同结果")
        return previous
    _require_open(rma)
    hold = next(
        (row for row in history.quarantine_requests
         if row.execution_reference == req.execution_reference and row.execution_mode == "integrated"), None,
    )
    if hold is None or req.recorded_at < hold.requested_at or req.recorded_at > datetime.now(UTC):
        raise ValueError("隔离回执须匹配本单已登记的集成请求及其时间")
    if _confirmed_at(hold) is not None:
        raise ValueError("已确认的隔离不能被后续结果覆盖")
    ack = RMAInventoryAck(**req.model_dump(), recorded_by=actor_id)
    hold.acknowledgements.append(ack)
    if ack.status == "succeeded":
        _apply_hold(hold, _select_units(history, hold.serial_numbers), actor_id)
    await _persist(db, rma, history, "RECORD_RETURN_INVENTORY_ACK", actor_id, ack)
    return ack


async def record_lab_transfer(db, rma: RMARecord, req: RMALabTransferRequest, actor_id: uuid.UUID) -> RMALabTransfer:
    history = workflow(rma)
    previous = next((row for row in history.lab_transfers if row.reference == req.reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMALabTransferRequest.model_fields)) != req.model_dump():
            raise ValueError("同一交接凭证不能对应不同实物或实验室")
        return previous
    _require_open(rma)
    selected = _select_units(history, req.serial_numbers)
    _validate_warehouse_time(rma, req.handed_over_at, selected)
    transferred = {_key(serial) for row in history.lab_transfers for serial in row.serial_numbers}
    confirmed = {
        _key(serial) for row in history.quarantine_requests
        if (confirmed_at := _confirmed_at(row)) is not None and confirmed_at <= req.handed_over_at
        for serial in row.serial_numbers
    }
    for unit in selected:
        serial = _key(unit.serial_number)
        if serial not in confirmed or serial in transferred:
            raise ValueError("已确认隔离的同一实物才可登记一次实验室交接")
        unit.location = req.destination
    transfer = RMALabTransfer(**req.model_dump(), handed_over_by=actor_id)
    history.lab_transfers.append(transfer)
    await _persist(db, rma, history, "RECORD_RETURN_LAB_TRANSFER", actor_id, transfer)
    return transfer


async def record_analysis(db, rma: RMARecord, req: RMAAnalysisRequest, actor_id: uuid.UUID) -> RMAAnalysis:
    _require_open(rma)
    if rma.status != "analysis":
        raise ValueError("正式分析须先启动退货调查")
    history = workflow(rma)
    _select_units(history, req.serial_numbers)
    previous = next((row for row in history.analysis_records if row.evidence_reference == req.evidence_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMAAnalysisRequest.model_fields)) != req.model_dump():
            raise ValueError("同一分析证据编号不能覆盖原报告")
        return previous
    report = RMAAnalysis(
        **req.model_dump(), analysis_id=uuid.uuid4(), version=len(history.analysis_records) + 1,
        analyst_id=actor_id, recorded_at=datetime.now(UTC),
    )
    history.analysis_records.append(report)
    rma.analysis_result = req.observed_symptom
    await _persist(db, rma, history, "RECORD_RETURN_ANALYSIS", actor_id, report)
    return report


async def record_analysis_delivery(db, rma: RMARecord, report_id: uuid.UUID, req: RMAAnalysisDeliveryRequest,
                                   actor_id: uuid.UUID) -> RMAAnalysisDelivery:
    history = workflow(rma)
    report = next((row for row in history.analysis_records if row.analysis_id == report_id), None)
    if report is None or report.version != req.version:
        raise ValueError("外发回执须关联本单对应分析报告版本")
    previous = next((row for row in report.deliveries if row.receipt_reference == req.receipt_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMAAnalysisDeliveryRequest.model_fields)) != req.model_dump():
            raise ValueError("同一外发回执不能对应不同传达资料")
        return previous
    if req.delivered_at > datetime.now(UTC):
        raise ValueError("已登记的传达时间不能晚于当前时间")
    receipt = RMAAnalysisDelivery(**req.model_dump(), recorded_by=actor_id, recorded_at=datetime.now(UTC))
    report.deliveries.append(receipt)
    await _persist(db, rma, history, "RECORD_RETURN_ANALYSIS_DELIVERY", actor_id, receipt)
    return receipt


async def _require_scoped_staff(db, rma: RMARecord, user_id: uuid.UUID, module: Module, level: PermissionLevel) -> None:
    user = await db.get(User, user_id)
    if user is None or not user.is_active or await get_user_permission(user, module, db) < level:
        raise ValueError("证据责任人须为具备相应权限的在职人员")
    group_admin = await get_user_permission(user, Module.GROUP, db) >= PermissionLevel.ADMIN
    factories = resolve_factory_scope(user, await get_user_factory_ids(user, db), group_admin)
    lines = resolve_product_line_scope(user, await get_user_product_line_codes(user, db, factories.accessible_factory_ids), factories)
    if (factories.accessible_factory_ids is not None and rma.factory_id not in factories.accessible_factory_ids
            or lines.mode == "NONE" or lines.mode == "EXPLICIT" and rma.product_line_code not in lines.codes):
        raise ValueError("证据责任人须可访问该退货单所在工厂及产线")


def _current_responsibility(history: RMAWorkflow) -> list[RMAResponsibility]:
    superseded = {row.supersedes_decision_id for row in history.responsibility_decisions}
    return [row for row in history.responsibility_decisions if row.decision_id not in superseded]


async def approve_responsibility(db, rma: RMARecord, req: RMAResponsibilityRequest,
                                 actor_id: uuid.UUID) -> RMAResponsibility:
    _require_open(rma)
    if rma.status not in {"analysis", "action_pending"}:
        raise ValueError("须在调查阶段按证据审批责任")
    history = workflow(rma)
    selected = {_key(unit.serial_number) for unit in _select_units(history, req.serial_numbers)}
    previous = next((row for row in history.responsibility_decisions if row.evidence_reference == req.evidence_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMAResponsibilityRequest.model_fields)) != req.model_dump():
            raise ValueError("已有同号责任依据，请采用新的更正凭证")
        return previous
    if req.analysis_id:
        report = next((row for row in history.analysis_records if row.analysis_id == req.analysis_id), None)
        if report is None or not selected.issubset({_key(serial) for serial in report.serial_numbers}):
            raise ValueError("责任证据所引用的本单分析报告须包含这些实物")
        if report.outcome != "reproduced" and req.responsibility == "supplier":
            raise ValueError("未复现或数据不足的分析不能据此归责供应商")
    current = _current_responsibility(history)
    overlapping = [row for row in current if selected.intersection(_key(serial) for serial in row.serial_numbers)]
    if overlapping or req.supersedes_decision_id:
        if (len(overlapping) != 1 or overlapping[0].decision_id != req.supersedes_decision_id
                or selected != {_key(serial) for serial in overlapping[0].serial_numbers}):
            raise ValueError("更正须引用相同序列号范围内当前有效的责任决定")
    await _require_scoped_staff(db, rma, req.follow_up_owner_id, Module.CUSTOMER_QUALITY, PermissionLevel.CREATE)
    decision = RMAResponsibility(**req.model_dump(), decision_id=uuid.uuid4(), approved_by=actor_id, approved_at=datetime.now(UTC))
    history.responsibility_decisions.append(decision)
    responsibilities = {row.responsibility for row in _current_responsibility(history)}
    rma.responsibility = next(iter(responsibilities)) if len(responsibilities) == 1 else "unknown"
    await _persist(db, rma, history, "APPROVE_RETURN_RESPONSIBILITY", actor_id, decision)
    return decision


async def approve_disposition(db, rma: RMARecord, req: RMADispositionApprovalRequest,
                              actor_id: uuid.UUID) -> RMADispositionApproval:
    _require_open(rma)
    if rma.status != "action_pending":
        raise ValueError("进入待措施状态后才能批准实物处置")
    history = workflow(rma)
    previous = next((row for row in history.disposition_approvals if row.decision_reference == req.decision_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMADispositionApprovalRequest.model_fields)) != req.model_dump():
            raise ValueError("同一处置审批单号不能更换处置范围")
        return previous
    selected = _select_units(history, req.serial_numbers)
    approved = {_key(serial) for row in history.disposition_approvals for serial in row.serial_numbers}
    if len(selected) != req.quantity or any(not unit.accepted or _key(unit.serial_number) in approved for unit in selected):
        raise ValueError("须按已核对且未处置批准的实物身份与数量审批")
    approval = RMADispositionApproval(**req.model_dump(), approved_by=actor_id, approved_at=datetime.now(UTC))
    history.disposition_approvals.append(approval)
    await _persist(db, rma, history, "APPROVE_RETURN_DISPOSITION", actor_id, approval)
    return approval


async def execute_disposition(db, rma: RMARecord, req: RMADispositionRequest, actor_id: uuid.UUID,
                              request_key: str | None) -> RMADisposition:
    history = workflow(rma)
    prior_ref = history.disposition_keys.get(request_key) if request_key else None
    previous = next((row for row in history.dispositions if row.execution_reference in {prior_ref, req.execution_reference}), None)
    if previous is not None:
        if previous.model_dump(include=set(RMADispositionRequest.model_fields)) != req.model_dump():
            raise ValueError("同一处置执行凭证或重试编号对应不同内容")
        return previous
    _require_open(rma)
    selected = _select_units(history, req.serial_numbers)
    serials = {_key(unit.serial_number) for unit in selected}
    approval = next((row for row in history.disposition_approvals if row.decision_reference == req.decision_reference), None)
    if (approval is None or req.method != approval.method or req.quantity != len(selected)
            or not serials <= {_key(serial) for serial in approval.serial_numbers}
            or serials.intersection(_key(serial) for row in history.dispositions for serial in row.serial_numbers)):
        raise ValueError("处置执行须与已批准方式、实收序列号和剩余批准数量一致")
    _validate_warehouse_time(rma, req.executed_at, selected)
    for hold in history.quarantine_requests:
        if serials.intersection(_key(serial) for serial in hold.serial_numbers) and (
            (confirmed_at := _confirmed_at(hold)) is None or confirmed_at > req.executed_at
        ):
            raise ValueError("待隔离确认的实物不能登记后续处置")
    if req.custodian_id is not None:
        await _require_scoped_staff(db, rma, req.custodian_id, Module.ERP, PermissionLevel.VIEW)
    execution = RMADisposition(**req.model_dump(), executed_by=actor_id)
    history.dispositions.append(execution)
    if request_key:
        history.disposition_keys[request_key] = execution.execution_reference
    await _persist(db, rma, history, "EXECUTE_RETURN_DISPOSITION", actor_id, execution)
    return execution


async def record_compensation(db, rma: RMARecord, req: RMACompensationRequest, actor_id: uuid.UUID) -> RMACompensation:
    history = workflow(rma)
    previous = next((row for row in history.compensations if row.execution_reference == req.execution_reference), None)
    if previous is not None:
        if previous.model_dump(include=set(RMACompensationRequest.model_fields)) != req.model_dump():
            raise ValueError("同一补偿执行编号不能重复入账")
        return previous
    _require_open(rma)
    if sum(row.quantity for row in history.compensations) + req.quantity > rma.return_qty:
        raise ValueError("补偿累计数量不能超过退货申请范围")
    record = RMACompensation(**req.model_dump(), recorded_by=actor_id, recorded_at=datetime.now(UTC))
    history.compensations.append(record)
    await _persist(db, rma, history, "RECORD_RETURN_COMPENSATION", actor_id, record)
    return record


def stage_formal_closure(rma: RMARecord, req: RMAFormalClosureRequest, actor_id: uuid.UUID) -> RMAFormalClosure:
    history = workflow(rma)
    physical = units(history)
    relevant = {_key(unit.serial_number) for unit in physical}
    latest_reports = {}
    for report in history.analysis_records:
        for serial in report.serial_numbers:
            latest_reports[_key(serial)] = report
    decisions = _current_responsibility(history)
    if (not physical or not all(unit.accepted for unit in physical)
            or {serial for serial, report in latest_reports.items() if report.outcome == "reproduced"} != relevant
            or {_key(serial) for row in decisions if row.responsibility != "unknown" for serial in row.serial_numbers} != relevant
            or {_key(serial) for row in history.dispositions for serial in row.serial_numbers} != relevant):
        raise ValueError("结案须逐件核对实际收货、有效分析、责任批准和已经执行的处置")
    receipt_refs = [receipt.receipt_reference for receipt in history.receipts]
    if history.legacy_unit and rma.tracking_number:
        receipt_refs.insert(0, rma.tracking_number)
    if not receipt_refs:
        raise ValueError("现有收货记录缺少可核对的实收凭证")
    approval = RMAFormalClosure(
        **req.model_dump(), approved_by=actor_id, approved_at=datetime.now(UTC),
        received_qty=len(physical), disposed_qty=sum(row.quantity for row in history.dispositions),
        receipt_references=receipt_refs, disposition_references=[row.execution_reference for row in history.dispositions],
        analysis_ids=list(dict.fromkeys(report.analysis_id for report in latest_reports.values())),
        responsibility_decision_ids=[row.decision_id for row in decisions],
    )
    history.closure = approval
    rma.workflow_evidence = history.model_dump(mode="json")
    return approval
