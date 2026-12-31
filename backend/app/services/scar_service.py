import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager

from app.core.factory_scope import check_product_line_access, is_factory_visible
from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.role import RoleDefinition, RolePermission
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User
from app.schemas.scar import SCARDraftFacts, SCARIssuanceHistory, SCARRecurrence, SCARTransitionRequest, SCARUpdate
from app.services import scar_closeout_service, scar_containment_service, scar_effectiveness_service, scar_issuance_service, scar_reply_service
from app.services.embedding_outbox import enqueue_embedding
from app.services import supplier_reference

if TYPE_CHECKING:
    from app.core.deps import RequestScope

SCAR_TRANSITIONS = {
    "issue": ("draft", "open"),
    "start":   ("open",         "in_progress"),
    "respond": ("in_progress",  "responded"),
    "record_effectiveness_submission": ("responded", "responded"),
    "record_corrective_review": ("responded", "responded"),
    "approve_verification_plan": ("responded", "responded"),
    "verify":  ("responded",    "verified"),
    "reject":  ("responded",    "open"),
    "close":   ("verified",     "closed"),
    "reopen":  ("verified",     "in_progress"),
}

async def _next_scar_no(db: AsyncSession) -> str:
    today = datetime.now(UTC).strftime("%y%m%d")
    prefix = f"SCAR-{today}"
    result = await db.execute(
        select(SupplierSCAR.scar_no)
        .where(SupplierSCAR.scar_no.like(f"{prefix}-%"))
        .order_by(SupplierSCAR.scar_no.desc())
        .limit(1)
    )
    last = result.scalar_one_or_none()
    if last:
        seq = int(last.split("-")[-1]) + 1
    else:
        seq = 1
    return f"{prefix}-{seq:03d}"


async def list_scars(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    statuses: list[str] | None = None,
    supplier_id: uuid.UUID | None = None,
    source_type: str | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> tuple[list[SupplierSCAR], int]:
    supplier_join = supplier_reference.scar_supplier_join(allowed_product_line_codes)
    query = (select(SupplierSCAR).join(Supplier, supplier_join)
             .options(contains_eager(SupplierSCAR.supplier)).execution_options(populate_existing=True))
    count_query = select(func.count()).select_from(SupplierSCAR).join(Supplier, supplier_join)

    if factory_id:
        query = query.where(SupplierSCAR.factory_id == factory_id)
        count_query = count_query.where(SupplierSCAR.factory_id == factory_id)
    if allowed_factory_ids is not None:
        query = query.where(SupplierSCAR.factory_id.in_(allowed_factory_ids))
        count_query = count_query.where(SupplierSCAR.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        query = query.where(SupplierSCAR.product_line_code.in_(allowed_product_line_codes))
        count_query = count_query.where(SupplierSCAR.product_line_code.in_(allowed_product_line_codes))

    if statuses:
        query = query.where(SupplierSCAR.status.in_(statuses))
        count_query = count_query.where(SupplierSCAR.status.in_(statuses))
    if supplier_id:
        query = query.where(SupplierSCAR.supplier_id == supplier_id)
        count_query = count_query.where(SupplierSCAR.supplier_id == supplier_id)
    if source_type:
        query = query.where(SupplierSCAR.source_type == source_type)
        count_query = count_query.where(SupplierSCAR.source_type == source_type)

    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(SupplierSCAR.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())
    return items, total


async def get_scar(db: AsyncSession, scar_id: uuid.UUID, *, for_update: bool = False) -> SupplierSCAR | None:
    query = (
        select(SupplierSCAR)
        .join(Supplier, SupplierSCAR.supplier)
        .options(contains_eager(SupplierSCAR.supplier))
        .where(SupplierSCAR.scar_id == scar_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update(of=SupplierSCAR)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def require_scar_create(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Hold the live role and target grant until the creation or link commits."""
    granted = await db.scalar(
        select(RolePermission.id).select_from(User)
        .join(RoleDefinition, RoleDefinition.id == User.role_id)
        .join(RolePermission, RolePermission.role_id == RoleDefinition.id)
        .where(User.user_id == user_id, User.is_active.is_(True), RoleDefinition.is_active.is_(True),
               RolePermission.module == Module.SCAR, RolePermission.permission_level >= PermissionLevel.CREATE)
        .with_for_update(read=True)
    )
    if granted is None:
        raise HTTPException(403, "需要供应商整改建单权限")


async def require_scar_target(
    db: AsyncSession, scope: "RequestScope", user_id: uuid.UUID,
    supplier_id: uuid.UUID, factory_id: uuid.UUID | None, line: str | None,
) -> Supplier:
    if scope.user.user_id != user_id or not is_factory_visible(factory_id, scope):
        raise HTTPException(403, "无权在目标工厂创建 SCAR")
    check_product_line_access(line, scope)
    supplier = await supplier_reference.require_supplier(db, supplier_id, factory_id, line, user_id)
    await require_scar_create(db, user_id)
    return supplier


async def stage_scar_draft(
    db: AsyncSession,
    *,
    supplier_id: uuid.UUID,
    source_type: str,
    description: str,
    user_id: uuid.UUID,
    source_id: uuid.UUID | None = None,
    product_line_code: str | None = None,
    requested_action: str | None = None,
    due_date: date | None = None,
    factory_id: uuid.UUID | None = None,
    draft_facts: SCARDraftFacts | None = None,
    prior_scar_id: uuid.UUID | None = None,
    recurrence_at: datetime | None = None,
) -> SupplierSCAR:
    if factory_id is None:
        factory_id = await db.scalar(select(Supplier.factory_id).where(Supplier.supplier_id == supplier_id))
    await supplier_reference.require_supplier(db, supplier_id, factory_id, product_line_code, user_id)
    await require_scar_create(db, user_id)
    if source_type == "audit_finding":
        if not source_id or not draft_facts or not draft_facts.process_scope:
            raise ValueError("请提供供应商审核发现及对应审核过程")
        await scar_issuance_service.audit_source(db, source_id, factory_id, product_line_code)
    issuance = SCARIssuanceHistory(draft=draft_facts or SCARDraftFacts(), drafted_by=user_id)
    if prior_scar_id is not None or recurrence_at is not None:
        if not (source_type == "iqc" and source_id and prior_scar_id and recurrence_at and recurrence_at <= datetime.now(UTC)):
            raise ValueError("复发须关联旧单、最新来料拒收及实际复发时间")
        source = await db.scalar(select(IqcInspection).where(
            IqcInspection.inspection_id == source_id, IqcInspection.supplier_id == supplier_id,
            IqcInspection.factory_id == factory_id, IqcInspection.product_line_code == product_line_code,
            IqcInspection.inspection_result == "rejected", IqcInspection.status.in_(("judged", "closed")),
        ).with_for_update(of=IqcInspection))
        previous = await db.scalar(select(SupplierSCAR).where(
            SupplierSCAR.scar_id == prior_scar_id, SupplierSCAR.supplier_id == supplier_id,
            SupplierSCAR.factory_id == factory_id, SupplierSCAR.product_line_code == product_line_code,
            SupplierSCAR.status == "closed",
        ))
        if source is None or previous is None or previous.source_id == source_id or (
            previous.closed_date and recurrence_at.date() < previous.closed_date
        ):
            raise ValueError("复发来源与旧单或本次来料拒收的供应商、批次和厂线不符")
        existing = await db.scalar(select(SupplierSCAR).where(
            SupplierSCAR.factory_id == factory_id, SupplierSCAR.product_line_code == product_line_code,
            SupplierSCAR.supplier_id == supplier_id, SupplierSCAR.source_type == "iqc", SupplierSCAR.source_id == source_id,
        ).order_by(SupplierSCAR.created_at).limit(1))
        if existing is not None:
            recorded = scar_issuance_service.history_for(existing).recurrence
            if recorded is None or recorded.prior_scar_id != prior_scar_id or recorded.occurred_at != recurrence_at:
                raise ValueError("本批已存在整改记录，请核对原单")
            return await get_scar(db, existing.scar_id)
        issuance.recurrence = SCARRecurrence(
            prior_scar_id=prior_scar_id, prior_scar_no=previous.scar_no, occurred_at=recurrence_at, recorded_by=user_id,
        )

    # Generate SCAR number with retry on collision
    for attempt in range(3):
        scar_no = await _next_scar_no(db)
        scar = SupplierSCAR(
            scar_no=scar_no,
            supplier_id=supplier_id,
            source_type=source_type,
            source_id=source_id,
            description=description,
            product_line_code=product_line_code,
            requested_action=requested_action,
            due_date=due_date,
            factory_id=factory_id,
            status="draft",
            issuance_history=issuance.model_dump(mode="json"),
        )
        try:
            async with db.begin_nested():
                db.add(scar)
                await db.flush()
            break
        except IntegrityError as e:
            if "supplier_scars_scar_no" not in str(e.orig):
                raise
            if attempt == 2:
                raise ValueError("SCAR 编号生成冲突，请重试")
            continue

    db.add(AuditLog(
        table_name="supplier_scars",
        record_id=scar.scar_id,
        action="CREATE",
        changed_fields={"scar_no": scar.scar_no, "supplier_id": str(supplier_id), "source_type": source_type, "description": description},
        operated_by=user_id,
    ))
    if issuance.recurrence:
        db.add(AuditLog(
            table_name="supplier_scars", record_id=scar.scar_id, action="RECORD_RECURRENCE", factory_id=factory_id,
            changed_fields=issuance.recurrence.model_dump(mode="json"), operated_by=user_id,
        ))
    await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
    return scar


async def create_scar(
    db: AsyncSession,
    *,
    supplier_id: uuid.UUID,
    source_type: str,
    description: str,
    user_id: uuid.UUID,
    source_id: uuid.UUID | None = None,
    product_line_code: str | None = None,
    requested_action: str | None = None,
    due_date: date | None = None,
    factory_id: uuid.UUID | None = None,
    draft_facts: SCARDraftFacts | None = None,
    prior_scar_id: uuid.UUID | None = None,
    recurrence_at: datetime | None = None,
) -> SupplierSCAR:
    scar = await stage_scar_draft(
        db, supplier_id=supplier_id, source_type=source_type, description=description, user_id=user_id,
        source_id=source_id, product_line_code=product_line_code, requested_action=requested_action,
        due_date=due_date, factory_id=factory_id, draft_facts=draft_facts, prior_scar_id=prior_scar_id,
        recurrence_at=recurrence_at,
    )
    await db.commit()
    await db.refresh(scar)
    # Re-load with supplier relationship
    return await get_scar(db, scar.scar_id)


async def _create_scar_without_commit(
    db: AsyncSession,
    *,
    scope: "RequestScope",
    supplier_id: uuid.UUID,
    source_type: str,
    source_id: uuid.UUID,
    description: str,
    requested_action: str | None = None,
    due_date: date | None = None,
    issued_by: uuid.UUID,
    product_line_code: str | None = None,
    factory_id: uuid.UUID | None = None,
    capa_ref_id: uuid.UUID | None = None,
    draft_facts: SCARDraftFacts | None = None,
) -> SupplierSCAR:
    """Create SCAR without committing — caller must commit."""
    scar_factory_id = factory_id or await db.scalar(
        select(Supplier.factory_id).where(Supplier.supplier_id == supplier_id)
    )
    await require_scar_target(db, scope, issued_by, supplier_id, scar_factory_id, product_line_code)

    for attempt in range(3):
        scar_no = await _next_scar_no(db)
        scar = SupplierSCAR(
            scar_no=scar_no,
            supplier_id=supplier_id,
            factory_id=scar_factory_id,
            source_type=source_type,
            source_id=source_id,
            description=description,
            product_line_code=product_line_code,
            requested_action=requested_action,
            due_date=due_date,
            issued_by=None if draft_facts else issued_by,
            issued_date=None if draft_facts else date.today(),
            capa_ref_id=capa_ref_id,
            status="draft" if draft_facts else "open",
            issuance_history=SCARIssuanceHistory(draft=draft_facts, drafted_by=issued_by).model_dump(mode="json")
            if draft_facts else {},
        )
        try:
            async with db.begin_nested():
                db.add(scar)
                await db.flush()
            break
        except IntegrityError as e:
            if "supplier_scars_scar_no" not in str(e.orig):
                raise
            if attempt == 2:
                raise ValueError("SCAR 编号生成冲突，请重试")
            continue
    return scar


async def update_scar(
    db: AsyncSession,
    scar: SupplierSCAR,
    *,
    user_id: uuid.UUID,
    description: str | None = None,
    requested_action: str | None = None,
    due_date: date | None = None,
    details: SCARUpdate | None = None,
) -> SupplierSCAR:
    scar = await get_scar(db, scar.scar_id, for_update=True)
    if scar is None:
        raise ValueError("SCAR 不存在")
    history = scar_issuance_service.history_for(scar)
    if details and details.revision_reason:
        if details.deadline_change or due_date is not None:
            raise ValueError("阶段期限和正式内容更正须分别审批")
        if scar_issuance_service.revise_published_content(
            db, scar, description=description, requested_action=requested_action, reason=details.revision_reason, actor=user_id,
        ):
            await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
            await db.commit()
        return await get_scar(db, scar.scar_id)
    if details and details.deadline_change:
        if description is not None or requested_action is not None:
            raise ValueError("阶段延期与内容修改需分别审批")
        scar_issuance_service.extend_deadline(db, scar, details.deadline_change, user_id)
        await db.commit()
        return await get_scar(db, scar.scar_id)
    if history.versions:
        raise ValueError("已发内容需要正式更正，编辑草稿不能改写正式版本")
    if scar.status == "pending_approval":
        raise ValueError("待审批草稿须由审批人退回后修改")
    if details and scar.status == "draft":
        updates = details.model_dump(exclude_unset=True, include=set(SCARDraftFacts.model_fields))
        history.draft = SCARDraftFacts.model_validate(history.draft.model_dump() | updates)
        scar.issuance_history = history.model_dump(mode="json")
    if description is not None:
        scar.description = description
    if requested_action is not None:
        scar.requested_action = requested_action
    if due_date is not None:
        scar.due_date = due_date

    db.add(AuditLog(
        table_name="supplier_scars",
        record_id=scar.scar_id,
        action="UPDATE",
        changed_fields={k: v for k, v in {"description": description, "requested_action": requested_action, "due_date": str(due_date) if due_date else None}.items() if v is not None},
        operated_by=user_id,
    ))
    await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
    await db.commit()
    return await get_scar(db, scar.scar_id)


async def transition_scar(
    db: AsyncSession,
    scar: SupplierSCAR,
    action: str,
    user_id: uuid.UUID,
    supplier_response: str | None = None,
    resolution_summary: str | None = None,
    *,
    details: SCARTransitionRequest | None = None,
    request_key: str | None = None,
) -> SupplierSCAR:
    if action not in SCAR_TRANSITIONS and action not in {"record_containment_supplement", "submit", "return_draft"}:
        raise ValueError(f"无效动作: {action}")

    scar = await get_scar(db, scar.scar_id, for_update=True)
    if scar is None:
        raise ValueError("SCAR 不存在")
    request = details or SCARTransitionRequest(
        action=action, supplier_response=supplier_response, resolution_summary=resolution_summary,
    )
    if action in {"submit", "return_draft"}:
        if await scar_issuance_service.update_draft_submission(db, scar, request, user_id):
            await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
            await db.commit()
        return await get_scar(db, scar.scar_id)
    if action == "issue":
        changed = await scar_issuance_service.issue(db, scar, request, user_id, request_key)
        if changed:
            await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
            await db.commit()
        return await get_scar(db, scar.scar_id)
    if action == "record_containment_supplement":
        if scar.status not in {"in_progress", "responded", "verified"} or request.containment is None:
            raise ValueError("当前阶段不可补登遏制记录，或缺少遏制记录")
        changed = await scar_containment_service.record_containment(
            db, scar, request.containment, user_id, expected_version=request.expected_containment_version,
        )
        if changed:
            await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
            await db.commit()
        return await get_scar(db, scar.scar_id)
    expected_from, to_status = SCAR_TRANSITIONS[action]
    if action == "record_corrective_review" and scar.status == "verified":
        expected_from = "verified"
    if action == "reopen" and scar.status == "closed":
        expected_from = "closed"
    if scar.status != expected_from:
        raise ValueError(f"当前状态 {scar.status} 不允许执行 {action}（需要 {expected_from}）")

    if action == "close" and not (request.resolution_summary or "").strip():
        raise ValueError("解决摘要为必填项")

    revision = None
    effectiveness = None
    if action == "respond":
        revision = await scar_reply_service.record_reply(db, scar, request, user_id)
        if scar_issuance_service.record_stage_receipt(scar, request.stage, revision) == "containment":
            if request.containment is not None:
                await scar_containment_service.record_containment(db, scar, request.containment, user_id)
            to_status = scar.status
    elif action == "reject":
        revision = await scar_reply_service.return_reply(db, scar, request, user_id)
    elif action == "approve_verification_plan":
        revision = scar_reply_service.current_reply(scar, request.reply_version)
        await scar_effectiveness_service.approve_plan(db, scar, revision, request, user_id)
        await db.commit()
        return await get_scar(db, scar.scar_id)
    elif action == "record_effectiveness_submission":
        revision = scar_reply_service.current_reply(scar, request.reply_version)
        scar_issuance_service.record_effectiveness_submission(db, scar, revision, request, user_id)
        await db.commit()
        return await get_scar(db, scar.scar_id)
    elif action == "record_corrective_review":
        await scar_closeout_service.review_corrective_work(db, scar, request, user_id)
        await db.commit()
        return await get_scar(db, scar.scar_id)
    elif action == "reopen" and expected_from == "closed":
        scar_closeout_service.reopen_formal_closeout(db, scar, request, user_id)
    elif action == "verify":
        revision = scar_reply_service.current_reply(scar, request.reply_version)
        formal = bool(scar_issuance_service.history_for(scar).versions)
        if formal and scar_issuance_service.verification_receipt(scar, revision.version) is None:
            raise ValueError("正式发出的单据须先登记本版效果证据的实际收件")
        if any(value is not None for value in (
            request.root_causes, request.corrective_actions, request.similar_scope_review, request.document_updates,
        )):
            await scar_closeout_service.review_reported_corrective_work(db, scar, request, revision, user_id)
        effectiveness = await scar_effectiveness_service.verify_effectiveness(db, scar, revision, request, user_id)
        if formal:
            scar_issuance_service.mark_effectiveness_evidence_reviewed(scar, revision.version)
        if effectiveness.result == "failed":
            to_status = scar.status

    closure = None
    if action == "close" and scar_issuance_service.history_for(scar).versions:
        closure = await scar_closeout_service.sign_closeout(db, scar, request, user_id)
    elif action == "close" and scar.source_type == "iqc":
        closure = await scar_closeout_service.sign_legacy_iqc_closeout(db, scar, request, user_id)
    old_status = scar.status
    scar.status = to_status

    if to_status == "closed":
        scar.resolution_summary = closure.resolution_summary if closure else request.resolution_summary.strip()
        scar.closed_date = closure.signed_at.date() if closure else date.today()

    db.add(AuditLog(
        table_name="supplier_scars",
        record_id=scar.scar_id,
        action=("VERIFY_EFFECTIVENESS" if action == "verify" else "RECORD_STAGE_REPLY") if to_status == old_status else "TRANSITION",
        old_values={"status": old_status},
        new_values={"status": to_status},
        changed_fields=(
            {"reply_version": revision.version, "plan_version": effectiveness.plan_version, "result": effectiveness.result}
            if effectiveness else {"reply_version": revision.version} if revision else None
        ),
        operated_by=user_id,
        factory_id=scar.factory_id,
    ))

    # Project SCAR status change onto linked CAPA audit trail (read-time linked_scar + this log)
    if scar.capa_ref_id is not None and to_status != old_status:
        db.add(AuditLog(
            table_name="capa_eightd",
            record_id=scar.capa_ref_id,
            action="SCAR_STATUS_SYNCED",
            operated_by=user_id,
            factory_id=scar.factory_id,
            changed_fields={
                "capa_id": str(scar.capa_ref_id),
                "scar_id": str(scar.scar_id),
                "scar_no": scar.scar_no,
                "scar_status": to_status,
                "old_status": old_status,
                "new_status": to_status,
            },
        ))

    if to_status == "closed":
        from app.services.supplier_risk.service import refresh_open_alert_evidence

        await refresh_open_alert_evidence(db, scar.supplier_id, scar.factory_id, scar.product_line_code, scar_id=scar.scar_id)

    if action == "respond":
        await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
    await db.commit()
    return await get_scar(db, scar.scar_id)


async def link_capa(
    db: AsyncSession,
    scar: SupplierSCAR,
    capa_ref_id: uuid.UUID,
    user_id: uuid.UUID,
    scope: "RequestScope",
) -> SupplierSCAR:
    """Bidirectional SCAR↔CAPA link with factory/PL/1:1 guards (US-E2E-01.5 §5.4)."""
    from app.services.capa_scar_service import load_capa_visible_or_404

    # Source SCAR product-line (403). Factory visibility is enforced by the route.
    check_product_line_access(scar.product_line_code, scope)

    # Target CAPA: factory invisible / missing → LookupError (route maps to 404)
    capa = await load_capa_visible_or_404(db, capa_ref_id, scope)

    if capa.factory_id != scar.factory_id:
        raise ValueError("SCAR 与 CAPA 必须同厂")
    if scar.product_line_code != capa.product_line_code:
        raise ValueError("SCAR 与 CAPA 必须同产品线")

    # Target CAPA product-line (403) — complements same-PL invariant above
    check_product_line_access(capa.product_line_code, scope)

    # Lock CAPA row for concurrent bind races; refresh identity map
    result = await db.execute(
        select(CAPAEightD)
        .where(CAPAEightD.report_id == capa_ref_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    capa = result.scalar_one()

    # Re-validate after lock (TOCTOU: concurrent CAPA PL/factory change)
    if capa.factory_id != scar.factory_id:
        raise ValueError("SCAR 与 CAPA 必须同厂")
    if scar.product_line_code != capa.product_line_code:
        raise ValueError("SCAR 与 CAPA 必须同产品线")
    if capa.supplier_id and capa.supplier_id != scar.supplier_id:
        raise ValueError("SCAR 与 CAPA 必须对应同一供应商")
    check_product_line_access(capa.product_line_code, scope)

    if scar.capa_ref_id == capa.report_id and capa.scar_ref_id == scar.scar_id:
        return await get_scar(db, scar.scar_id)
    if capa.scar_ref_id is not None and capa.scar_ref_id != scar.scar_id:
        raise ValueError("目标 8D 已关联其他 SCAR")
    if scar.capa_ref_id is not None and scar.capa_ref_id != capa.report_id:
        raise ValueError("SCAR 已关联其他 8D，禁止换绑")

    try:
        scar.capa_ref_id = capa.report_id
        capa.scar_ref_id = scar.scar_id
        db.add(AuditLog(
            table_name="supplier_scars",
            record_id=scar.scar_id,
            action="LINK_CAPA",
            changed_fields={"capa_ref_id": str(capa_ref_id)},
            operated_by=user_id,
        ))
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        err = str(getattr(e, "orig", e))
        if "uq_capa_eightd_scar_ref_id" in err or "uq_supplier_scars_capa_ref_id" in err:
            raise ValueError("关联冲突：1:1 约束") from e
        raise
    return await get_scar(db, scar.scar_id)
