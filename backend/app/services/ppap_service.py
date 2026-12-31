import uuid
from datetime import UTC, date, datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, selectinload

from app.models.audit import AuditLog
from app.models.product_line import ProductLine
from app.models.supplier import Supplier, SupplierPPAPElement, SupplierPPAPSubmission
from app.services import ppap_evidence
from app.services.ppap_attachments import check_revision_evidence, read_clean_evidence
from app.services.ppap_urls import safe_evidence_url, validate_evidence_url

_UNSET = object()  # sentinel: distinguish omitted args from explicit None
MANUFACTURING_FIELDS = ("manufacturing_site", "manufacturing_scope", "submission_reason")
MASTER_SAMPLE = (19, "标准样件", "Master Sample")


PPAP_TRANSITIONS = {
    "submit":   ("draft",         "under_review"),
    "approve":  ("under_review",  "approved"),
    "reject":   ("under_review",  "rejected"),
    "resubmit": ("rejected",      "under_review"),
}

PPAP_ELEMENTS = [
    (1,  "设计记录", "Design Records"),
    (2,  "工程变更文件", "Authorized Engineering Change Documents"),
    (3,  "客户工程批准", "Customer Engineering Approval"),
    (4,  "设计 FMEA", "Design FMEA"),
    (5,  "过程流程图", "Process Flow Diagrams"),
    (6,  "过程 FMEA", "Process FMEA"),
    (7,  "控制计划", "Control Plan"),
    (8,  "测量系统分析", "Measurement System Analysis"),
    (9,  "尺寸结果", "Dimensional Results"),
    (10, "材料/性能试验结果", "Material / Performance Test Results"),
    (11, "初始过程研究", "Initial Process Studies"),
    (12, "合格实验室文件", "Qualified Laboratory Documentation"),
    (13, "外观批准报告", "Appearance Approval Report"),
    (14, "样件", "Sample Production Parts"),
    (15, "检具", "Checking Aids"),
    (16, "客户特殊要求", "Customer-Specific Requirements"),
    (17, "零件提交保证书", "Part Submission Warrant — PSW"),
    (18, "散装材料要求检查表", "Bulk Material Requirements Checklist"),
]

LEVEL_REQUIRED = {
    1: {17},
    2: {1, 17},
    3: set(range(1, 16)) | {17},
    4: set(range(1, 18)),
    5: set(range(1, 19)),
}


async def _next_ppap_no(db: AsyncSession) -> str:
    today = datetime.now(UTC).strftime("%y%m%d")
    prefix = f"PPAP-{today}"
    result = await db.execute(
        select(SupplierPPAPSubmission.ppap_no)
        .where(SupplierPPAPSubmission.ppap_no.like(f"{prefix}-%"))
        .order_by(SupplierPPAPSubmission.ppap_no.desc())
        .limit(1)
    )
    last = result.scalar_one_or_none()
    if last:
        seq = int(last.split("-")[-1]) + 1
    else:
        seq = 1
    return f"{prefix}-{seq:03d}"


def _build_elements(submission_id: uuid.UUID, submission_level: int, review_data: dict | None = None) -> list[SupplierPPAPElement]:
    required_nos = LEVEL_REQUIRED.get(submission_level, set())
    elements = []
    for no, name_cn, name_en in ([*PPAP_ELEMENTS, MASTER_SAMPLE] if review_data is not None else PPAP_ELEMENTS):
        elements.append(SupplierPPAPElement(
            submission_id=submission_id,
            element_no=no,
            element_name=f"{name_cn} ({name_en})",
            required=(no in required_nos),
            status="pending",
            sort_order=no,
        ))
    if review_data is not None:
        _apply_material_requirements(elements, submission_level, review_data)
    return elements


def _apply_material_requirements(elements: list[SupplierPPAPElement], submission_level: int, review_data: dict) -> None:
    requirements = review_data.get("customer_material_requirements") or []
    requested = {item["material"]: item["disposition"] for item in requirements}
    matches = {element.element_name.split(" (", 1)[0]: element for element in elements}
    if requested.keys() - matches.keys():
        raise ValueError("对客清单含未知材料")
    if len(requested) != len(requirements):
        raise ValueError("对客清单包含重复材料")
    required = LEVEL_REQUIRED[submission_level]
    for name, element in matches.items():
        explicit = requested.get(name)
        element.disposition = explicit or ("submit" if element.element_no in required else "retain")
        element.required = explicit in {"submit", "retain"} if explicit else element.element_no in required


async def _recalculate_elements(db: AsyncSession, submission_id: uuid.UUID, submission_level: int,
                                review_data: dict | None, revision: int) -> None:
    """Update required flags on existing elements when level changes."""
    required_nos = LEVEL_REQUIRED.get(submission_level, set())
    result = await db.execute(
        select(SupplierPPAPElement).where(
            SupplierPPAPElement.submission_id == submission_id, SupplierPPAPElement.document_revision == revision,
        )
    )
    elements = result.scalars().all()
    if review_data is not None:
        if not any(element.element_no == MASTER_SAMPLE[0] for element in elements):
            master = _build_elements(submission_id, submission_level, {})[-1]
            master.document_revision = revision
            db.add(master)
            elements.append(master)
        _apply_material_requirements(elements, submission_level, review_data)
        return
    for el in elements:
        el.required = el.element_no in required_nos


def _supplier_reference(supplier_id, factory_id, product_line_code):
    return and_(
        Supplier.supplier_id == supplier_id,
        Supplier.factory_id == factory_id,
        or_(Supplier.product_scope.is_(None), Supplier.product_scope == product_line_code),
    )


async def _lock_supplier_reference(
    db: AsyncSession, supplier_id: uuid.UUID, factory_id: uuid.UUID, product_line_code: str | None,
) -> None:
    # Select fresh columns, not a potentially stale identity-map instance. A shared
    # row lock prevents concurrent supplier reassignment until the PPAP commits.
    found = await db.scalar(select(Supplier.supplier_id).where(
        _supplier_reference(supplier_id, factory_id, product_line_code),
    ).with_for_update(read=True))
    if found is None:
        raise ValueError("供应商不存在或不在提交厂线范围内")
    if product_line_code is not None:
        line = await db.scalar(select(ProductLine.code).where(
            ProductLine.code == product_line_code, ProductLine.factory_id == factory_id,
        ).with_for_update(read=True))
        if line is None:
            raise ValueError("产品线与提交工厂不一致")


def _visible_submissions():
    # Fetch supplier details in the same scoped statement. Legacy or subsequently
    # invalid links must not enter either the result page or the total count.
    parent = SupplierPPAPSubmission
    return select(parent).join(Supplier, _supplier_reference(
        parent.supplier_id, parent.factory_id, parent.product_line_code,
    )).options(
        contains_eager(parent.supplier),
        selectinload(parent.elements),
    ).execution_options(populate_existing=True)


async def list_ppaps(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    statuses: list[str] | None = None,
    supplier_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> tuple[list[SupplierPPAPSubmission], int]:
    query = _visible_submissions()
    if statuses:
        query = query.where(SupplierPPAPSubmission.status.in_(statuses))
    if supplier_id:
        query = query.where(SupplierPPAPSubmission.supplier_id == supplier_id)
    if factory_id:
        query = query.where(SupplierPPAPSubmission.factory_id == factory_id)
    if accessible_factory_ids is not None:
        query = query.where(SupplierPPAPSubmission.factory_id.in_(accessible_factory_ids))
    if allowed_product_line_codes is not None:
        query = query.where(SupplierPPAPSubmission.product_line_code.in_(allowed_product_line_codes))

    count_query = query.with_only_columns(func.count())
    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(SupplierPPAPSubmission.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())
    return items, total


async def get_ppap(db: AsyncSession, submission_id: uuid.UUID) -> SupplierPPAPSubmission | None:
    return await db.scalar(_visible_submissions().where(SupplierPPAPSubmission.submission_id == submission_id))


async def create_ppap(
    db: AsyncSession,
    *,
    supplier_id: uuid.UUID,
    factory_id: uuid.UUID,
    part_no: str,
    part_name: str,
    user_id: uuid.UUID,
    submission_level: int = 3,
    submission_date: date | None = None,
    customer_name: str | None = None,
    product_line_code: str | None = None,
    notes: str | None = None,
    submission_direction: str | None = None,
    drawing_revision: str | None = None,
    trial_batch_no: str | None = None,
    customer_requirement_version: str | None = None,
    manufacturing_site: str | None = _UNSET,
    manufacturing_scope: dict | None = _UNSET,
    submission_reason: str | None = _UNSET,
    customer_material_requirements: list[dict] | None = _UNSET,
) -> SupplierPPAPSubmission:
    await _lock_supplier_reference(db, supplier_id, factory_id, product_line_code)
    metadata = {key: value for key, value in {
        "manufacturing_site": manufacturing_site, "manufacturing_scope": manufacturing_scope,
        "submission_reason": submission_reason, "customer_material_requirements": customer_material_requirements,
    }.items() if value is not _UNSET} or None
    for attempt in range(3):
        ppap_no = await _next_ppap_no(db)
        ppap = SupplierPPAPSubmission(
            ppap_no=ppap_no,
            supplier_id=supplier_id,
            part_no=part_no,
            part_name=part_name,
            submission_level=submission_level,
            submission_date=submission_date,
            customer_name=customer_name,
            product_line_code=product_line_code,
            notes=notes,
            created_by=user_id,
            factory_id=factory_id,
            submission_direction=submission_direction,
            drawing_revision=drawing_revision,
            trial_batch_no=trial_batch_no,
            customer_requirement_version=customer_requirement_version,
            review_data=metadata,
        )
        try:
            async with db.begin_nested():
                db.add(ppap)
                await db.flush()
            break
        except IntegrityError as e:
            if "uq_ppap_no" not in str(e.orig) and "ppap_no" not in str(e.orig):
                raise
            if attempt == 2:
                raise ValueError("PPAP 编号生成冲突，请重试")
            continue

    # Auto-generate 18 elements
    for el in _build_elements(ppap.submission_id, submission_level, metadata):
        db.add(el)

    db.add(AuditLog(
        table_name="supplier_ppap_submissions",
        record_id=ppap.submission_id,
        action="CREATE",
        changed_fields={"ppap_no": ppap_no, "supplier_id": str(supplier_id), "part_no": part_no, "part_name": part_name, "submission_level": submission_level},
        operated_by=user_id,
        factory_id=ppap.factory_id,
    ))
    await db.commit()
    return await get_ppap(db, ppap.submission_id)


async def update_ppap(
    db: AsyncSession,
    ppap: SupplierPPAPSubmission,
    *,
    user_id: uuid.UUID,
    part_no: str | None = _UNSET,
    part_name: str | None = _UNSET,
    submission_level: int | None = _UNSET,
    customer_name: str | None = _UNSET,
    product_line_code: str | None = _UNSET,
    notes: str | None = _UNSET,
    submission_direction: str | None = _UNSET,
    drawing_revision: str | None = _UNSET,
    trial_batch_no: str | None = _UNSET,
    customer_requirement_version: str | None = _UNSET,
    manufacturing_site: str | None = _UNSET,
    manufacturing_scope: dict | None = _UNSET,
    submission_reason: str | None = _UNSET,
    customer_material_requirements: list[dict] | None = _UNSET,
) -> SupplierPPAPSubmission:
    expected_scope = ppap.factory_id, ppap.product_line_code, ppap.supplier_id
    # Lock supplier before submission, in the same order as supplier admission.
    await _lock_supplier_reference(db, ppap.supplier_id, ppap.factory_id, ppap.product_line_code)
    if product_line_code is not _UNSET and product_line_code != ppap.product_line_code:
        await _lock_supplier_reference(db, ppap.supplier_id, ppap.factory_id, product_line_code)
    await db.refresh(ppap, with_for_update=True)
    if expected_scope != (ppap.factory_id, ppap.product_line_code, ppap.supplier_id):
        raise ValueError("提交范围已变化，请重新加载")
    if ppap.status != "draft":
        raise ValueError("仅草稿状态可以编辑")

    # Guard: non-nullable fields must not be explicitly None
    if part_no is not _UNSET and part_no is None:
        raise ValueError("零件号不能为空")
    if part_name is not _UNSET and part_name is None:
        raise ValueError("零件名称不能为空")
    if submission_level is not _UNSET and submission_level is None:
        raise ValueError("提交等级不能为空")

    changed: dict[str, object] = {}

    if part_no is not _UNSET:
        ppap.part_no = part_no
        changed["part_no"] = part_no
    if part_name is not _UNSET:
        ppap.part_name = part_name
        changed["part_name"] = part_name
    if submission_level is not _UNSET:
        ppap.submission_level = submission_level
        changed["submission_level"] = submission_level
    if customer_name is not _UNSET:
        ppap.customer_name = customer_name
        changed["customer_name"] = customer_name
    if product_line_code is not _UNSET:
        ppap.product_line_code = product_line_code
        changed["product_line_code"] = product_line_code
    if notes is not _UNSET:
        ppap.notes = notes
        changed["notes"] = notes
    for key, value in {
        "submission_direction": submission_direction,
        "drawing_revision": drawing_revision,
        "trial_batch_no": trial_batch_no,
        "customer_requirement_version": customer_requirement_version,
    }.items():
        if value is not _UNSET:
            setattr(ppap, key, value)
            changed[key] = value

    updated_metadata = {key: value for key, value in {
        "manufacturing_site": manufacturing_site, "manufacturing_scope": manufacturing_scope,
        "submission_reason": submission_reason, "customer_material_requirements": customer_material_requirements,
    }.items() if value is not _UNSET}
    if updated_metadata:
        ppap.review_data = (ppap.review_data or {}) | updated_metadata
        changed.update(updated_metadata)
    if submission_level is not _UNSET or updated_metadata:
        await _recalculate_elements(db, ppap.submission_id, ppap.submission_level, ppap.review_data, ppap.revision)

    if changed:
        db.add(AuditLog(
            table_name="supplier_ppap_submissions",
            record_id=ppap.submission_id,
            action="UPDATE",
            changed_fields={k: str(v) for k, v in changed.items()},
            operated_by=user_id,
        ))

    await db.commit()
    return await get_ppap(db, ppap.submission_id)


async def lock_editable_submission(db: AsyncSession, submission_id: uuid.UUID) -> SupplierPPAPSubmission:
    parent = await db.get(SupplierPPAPSubmission, submission_id, populate_existing=True, with_for_update=True)
    if parent is None or parent.status not in ("draft", "under_review"):
        raise ValueError("仅草稿或评审中的提交可以编辑元素")
    return parent


async def update_element(
    db: AsyncSession,
    element: SupplierPPAPElement,
    *,
    user_id: uuid.UUID,
    status: str | None = _UNSET,
    notes: str | None = _UNSET,
    file_url: str | None = _UNSET,
    disposition: str | None = _UNSET,
    source_version: str | None = _UNSET,
    evidence: dict | None = _UNSET,
    customer_waiver: dict | None = _UNSET,
) -> SupplierPPAPElement:
    parent = await lock_editable_submission(db, element.submission_id)
    await db.refresh(element)
    if element.document_revision != parent.revision:
        raise ValueError("历史版本的证据已归档")

    # Guard: status must not be None if explicitly passed
    if status is not _UNSET and status is None:
        raise ValueError("元素状态不能为空")

    changed: dict[str, object] = {}
    metadata = dict(element.review_data or {})
    if file_url is not _UNSET or status == "approved":
        validate_evidence_url(element.file_url if file_url is _UNSET else file_url)
    if evidence is not _UNSET:
        if evidence:
            validate_evidence_url(evidence.get("file_url"))
        metadata["evidence"] = evidence
        changed["evidence"] = evidence
    if customer_waiver is not _UNSET:
        if customer_waiver:
            validate_evidence_url(customer_waiver.get("file_url"))
        metadata["customer_waiver"] = customer_waiver
        changed["customer_waiver"] = customer_waiver
    if status in ("in_review", "approved", "not_applicable"):
        await read_clean_evidence(db, element.element_id)
    if status == "not_applicable" and parent.review_data is not None:
        reason = (notes if notes is not _UNSET else element.notes) or ""
        if not reason.strip():
            raise ValueError("材料不适用必须填写原因")
        if element.required:
            ppap_evidence.validate_waiver(parent, element, metadata.get("customer_waiver"))
    if status == "approved" and metadata.get("evidence"):
        validate_evidence_url(metadata["evidence"].get("file_url"))
        await ppap_evidence.validate_material(db, parent, element, metadata["evidence"])
    if metadata != element.review_data and metadata:
        element.review_data = metadata

    for key, value in {"disposition": disposition, "source_version": source_version}.items():
        if value is not _UNSET and value != getattr(element, key):
            setattr(element, key, value)
            changed[key] = value
    if file_url is not _UNSET and file_url != element.file_url:
        element.file_url = file_url
        changed["file_url"] = file_url
        if file_url:
            element.evidence_revision = parent.revision
    if changed and status is _UNSET:
        status = "pending"

    if status is not _UNSET:
        old_status = element.status
        element.status = status
        changed["status"] = f"{old_status} -> {status}"
        if status == "pending":
            element.reviewed_by = None
            element.reviewed_at = None
        else:
            element.reviewed_by = user_id
            element.reviewed_at = datetime.now(UTC)
            changed["reviewed_by"] = str(user_id)

    if notes is not _UNSET:
        element.notes = notes
        changed["notes"] = notes

    if changed:
        db.add(AuditLog(
            table_name="supplier_ppap_elements",
            record_id=element.element_id,
            action="UPDATE",
            changed_fields={k: str(v) for k, v in changed.items()},
            operated_by=user_id,
            factory_id=parent.factory_id,
        ))

    await db.commit()
    await db.refresh(element)
    return element


async def transition_ppap(
    db: AsyncSession,
    ppap: SupplierPPAPSubmission,
    action: str,
    user_id: uuid.UUID,
    rejection_reason: str | None = None,
    expected_revision: int | None = None,
    customer_decision: dict | None = None,
) -> SupplierPPAPSubmission:
    if action not in {*PPAP_TRANSITIONS, "register_customer_submission", "register_customer_decision"}:
        raise ValueError(f"无效动作: {action}")

    await db.refresh(ppap, with_for_update=True)
    if expected_revision is not None and ppap.revision != expected_revision:
        raise ValueError("提交版本已变更，请刷新后重新评审")
    if action in {"register_customer_submission", "register_customer_decision"}:
        if action == "register_customer_submission":
            await check_revision_evidence(db, ppap)
        return await _register_customer_record(db, ppap, action, user_id, customer_decision)
    if customer_decision is not None:
        raise ValueError("客户决定须在完成内部评审并登记对客提交后另行录入")
    expected_from, to_status = PPAP_TRANSITIONS[action]
    if ppap.status != expected_from:
        raise ValueError(f"当前状态 {ppap.status} 不允许执行 {action}（需要 {expected_from}）")

    metadata = ppap.review_data
    if action in ("submit", "approve"):
        await check_revision_evidence(db, ppap)
    if metadata is not None and action == "submit":
        for key, label, value in (
            ("drawing_revision", "图纸版本", ppap.drawing_revision),
            ("manufacturing_site", "制造地点", metadata.get("manufacturing_site")),
            ("manufacturing_scope", "生产范围", metadata.get("manufacturing_scope")),
            ("submission_reason", "提交原因", metadata.get("submission_reason")),
        ):
            if not value:
                raise ValueError(f"内审前必须填写{label}")
    if action == "approve":
        result = await db.execute(
            select(SupplierPPAPElement).where(
                SupplierPPAPElement.submission_id == ppap.submission_id,
                SupplierPPAPElement.document_revision == ppap.revision,
                SupplierPPAPElement.required == True,
            ).execution_options(populate_existing=True)
        )
        elements = result.scalars().all()
        not_approved = []
        for element in elements:
            if element.status == "not_applicable" and metadata is not None:
                ppap_evidence.validate_waiver(ppap, element, element.customer_waiver)
                continue
            has_evidence = safe_evidence_url(element.file_url) or element.evidence_filename
            if element.status != "approved" or (metadata is not None and not has_evidence):
                name = element.element_name.split(" (", 1)[0]
                not_approved.append(f"{name}（留存）" if element.disposition == "retain" else name)
            if element.evidence:
                validate_evidence_url(element.evidence.get("file_url"))
                await ppap_evidence.validate_material(db, ppap, element, element.evidence)
        if not_approved:
            raise ValueError(f"存在未批准的必填元素：{'、'.join(not_approved)}")

    rejection_reason = (rejection_reason or "").strip()
    if action == "reject" and not rejection_reason:
        raise ValueError("驳回原因不能为空")

    old_status = ppap.status
    if metadata is not None and action == "resubmit":
        to_status = "draft"
        await _archive_rejected_revision(db, ppap)
    ppap.status = to_status

    if action == "submit":
        if ppap.submission_date is None:
            ppap.submission_date = date.today()
    elif action == "approve":
        ppap.approved_by = user_id
        ppap.approved_at = datetime.now(UTC)
    elif action == "reject":
        ppap.rejection_reason = rejection_reason
    elif action == "resubmit":
        ppap.revision += 1
        if metadata is None:
            await db.execute(update(SupplierPPAPElement).where(
                SupplierPPAPElement.submission_id == ppap.submission_id,
                SupplierPPAPElement.document_revision == ppap.revision - 1,
            ).values(document_revision=ppap.revision))

    db.add(AuditLog(
        table_name="supplier_ppap_submissions",
        record_id=ppap.submission_id,
        action="TRANSITION",
        old_values={"status": old_status},
        new_values={"status": to_status, "revision": ppap.revision},
        operated_by=user_id,
        factory_id=ppap.factory_id,
    ))
    await db.commit()
    return await get_ppap(db, ppap.submission_id)


async def _archive_rejected_revision(db: AsyncSession, ppap: SupplierPPAPSubmission) -> None:
    metadata = ppap.review_data or {}
    old_revision = {
        "revision": ppap.revision, "rejection_reason": ppap.rejection_reason,
        "part_no": ppap.part_no, "customer_name": ppap.customer_name, "drawing_revision": ppap.drawing_revision,
        "manufacturing_site": metadata.get("manufacturing_site"),
    }
    materials = await db.scalars(select(SupplierPPAPElement).where(
        SupplierPPAPElement.submission_id == ppap.submission_id,
        SupplierPPAPElement.document_revision == ppap.revision,
    ))
    for old in materials:
        db.add(SupplierPPAPElement(
            submission_id=ppap.submission_id, document_revision=ppap.revision + 1, element_no=old.element_no,
            element_name=old.element_name, sort_order=old.sort_order, required=old.required, disposition=old.disposition,
        ))
    ppap.review_data = metadata | {"revision_history": [*(metadata.get("revision_history") or []), old_revision]}
    ppap.rejection_reason = None
    ppap.submission_date = None
    ppap.approved_by = None
    ppap.approved_at = None


async def _register_customer_record(
    db: AsyncSession, ppap: SupplierPPAPSubmission, action: str, user_id: uuid.UUID, document: dict | None,
) -> SupplierPPAPSubmission:
    metadata = ppap.review_data or {}
    if ppap.status != "approved" or ppap.submission_direction != "outbound" or not ppap.approved_by:
        raise ValueError("仅已经内部批准的对客提交可以登记客户凭证")
    if not document or document.get("revision") != ppap.revision or document.get("customer_name") != ppap.customer_name:
        raise ValueError("客户凭证必须匹配客户及当前提交版本")
    if any(document.get(field) != expected for field, expected in {
        "part_no": ppap.part_no, "drawing_revision": ppap.drawing_revision, "manufacturing_site": metadata.get("manufacturing_site"),
    }.items()) or not all(document.get(field) for field in ("part_no", "drawing_revision", "manufacturing_site", "receipt_no")):
        raise ValueError("客户凭证必须覆盖对客提交的零件、图纸版本和制造地点")
    try:
        occurred_at = datetime.fromisoformat(document["decided_at"])
        if occurred_at.utcoffset() is None:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("须登记客户凭证的实际时间和时区") from None
    if occurred_at > datetime.now(UTC) or ppap.approved_at is None or occurred_at < ppap.approved_at:
        raise ValueError("客户凭证时间须在内部批准后且已实际发生")
    if action == "register_customer_submission":
        if metadata.get("customer_submission"):
            raise ValueError("此版本已登记对客提交凭证")
        key = "customer_submission"
        signed = document | {"status": "submitted"}
    else:
        submission = metadata.get("customer_submission")
        if not submission or submission.get("revision") != ppap.revision or occurred_at < datetime.fromisoformat(submission["decided_at"]):
            raise ValueError("须先登记本版本的对客提交凭证")
        key = "customer_decision"
        if (metadata.get(key) or {}).get("status") in {"approved", "rejected"}:
            raise ValueError("此版本已有客户最终决定")
        status = document.get("status")
        if (status not in {"approved", "interim_approved", "rejected"} or not document.get("production_scope")
                or not document.get("receipt_reference")):
            raise ValueError("缺少客户决定及其明确适用的生产范围")
        if status == "interim_approved":
            try:
                expiry = datetime.fromisoformat(document["expires_at"])
                valid = expiry.utcoffset() is not None and expiry > occurred_at
            except (KeyError, TypeError, ValueError):
                valid = False
            if not valid or type(document.get("quantity_limit")) is not int or document["quantity_limit"] <= 0 or not document.get("batch_no"):
                raise ValueError("客户临时批准须限定试产批次、件数和截止时间")
        signed = document
    ppap.review_data = metadata | {key: signed | {"recorded_by": str(user_id), "recorded_at": datetime.now(UTC).isoformat()}}
    db.add(AuditLog(table_name="supplier_ppap_submissions", record_id=ppap.submission_id, action="TRANSITION",
                    changed_fields={"action": action, "revision": ppap.revision, "receipt_no": document["receipt_no"]},
                    operated_by=user_id, factory_id=ppap.factory_id))
    await db.commit()
    return await get_ppap(db, ppap.submission_id)


async def delete_ppap(
    db: AsyncSession,
    ppap: SupplierPPAPSubmission,
    user_id: uuid.UUID,
) -> None:
    await db.refresh(ppap, with_for_update=True)
    if ppap.status != "draft":
        raise ValueError("仅草稿状态可以删除")

    db.add(AuditLog(
        table_name="supplier_ppap_submissions",
        record_id=ppap.submission_id,
        action="DELETE",
        operated_by=user_id,
    ))
    await db.delete(ppap)
    await db.commit()
