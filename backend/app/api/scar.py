import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission, require_edit
from app.database import get_db
from app.models.supplier import SupplierSCAR
from app.schemas import scar as scar_schemas
from app.services import (
    scar_closeout_service, scar_effectiveness_service, scar_issuance_service, scar_reply_service, scar_report_service, scar_service,
)
from app.services.report_budget import ReportBudget, report_slot
from app.utils.excel import excel_response

router = APIRouter(prefix="/api/scars", tags=["scars"])


def _check_scar_access(entity: SupplierSCAR, scope: RequestScope) -> None:
    if not is_factory_visible(entity.factory_id, scope):
        raise HTTPException(status_code=404, detail="SCAR not found")
    check_product_line_access(entity.product_line_code, scope)
    supplier = entity.supplier
    if (not supplier or supplier.factory_id != entity.factory_id
            or (supplier.product_scope is None and scope.pl_scope.mode != "ALL")
            or (supplier.product_scope is not None and supplier.product_scope != entity.product_line_code)):
        raise HTTPException(404, "SCAR not found")


def _to_response(s: SupplierSCAR) -> scar_schemas.SCARResponse:
    return scar_schemas.SCARResponse(
        scar_id=s.scar_id,
        scar_no=s.scar_no,
        supplier_id=s.supplier_id,
        supplier_name=s.supplier.name if s.supplier else None,
        supplier_no=s.supplier.supplier_no if s.supplier else None,
        source_type=s.source_type,
        source_id=s.source_id,
        description=s.description,
        product_line_code=s.product_line_code,
        requested_action=s.requested_action,
        supplier_response=s.supplier_response,
        status=s.status,
        capa_ref_id=s.capa_ref_id,
        resolution_summary=s.resolution_summary,
        issued_by=s.issued_by,
        issued_date=s.issued_date,
        due_date=s.due_date,
        closed_date=s.closed_date,
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


def _to_detail(s: SupplierSCAR, scope: RequestScope) -> scar_schemas.SCARDetailResponse:
    # Actions reload their response after commit. Recheck the current supplier
    # before including any personal contact fields from the refreshed record.
    _check_scar_access(s, scope)
    replies = scar_reply_service.reply_history(s)
    latest_reply = replies[-1].version if replies else None
    verification = scar_effectiveness_service.verification_history(s)
    issuance = scar_issuance_service.history_for(s)
    active_evidence = scar_closeout_service.active_evidence_reply(issuance, latest_reply)
    reported = next((item for item in reversed(issuance.reported_corrective_reviews) if item.reply_version == active_evidence), None)
    closures = issuance.closures or issuance.legacy_closures
    latest_deliveries = {item.version: index for index, item in enumerate(issuance.deliveries)}
    return scar_schemas.SCARDetailResponse(
        **_to_response(s).model_dump(), factory_id=s.factory_id, reply_versions=replies,
        **issuance.draft.model_dump(),
        affected_lots=issuance.draft.lot_numbers,
        sources=scar_issuance_service.sources_for(s, issuance),
        pending_checks=scar_issuance_service.pending_checks(s, issuance),
        supplier_contact_email=s.supplier.contact_email,
        supplier_contact_name=s.supplier.contact_name,
        drafted_by=issuance.drafted_by,
        draft_submissions=issuance.draft_submissions,
        issued_versions=[*issuance.versions, *issuance.content_revisions],
        deliveries=[item.model_copy(update={"retry_allowed": item.state == "failed" and latest_deliveries[item.version] == index})
                    for index, item in enumerate(issuance.deliveries)],
        milestones=scar_issuance_service.milestones(issuance),
        deadline_change_history=issuance.deadline_changes,
        stage_receipts=issuance.stage_receipts,
        containment=issuance.containment_records[-1] if issuance.containment_records else None,
        containment_history=issuance.containment_records,
        corrective_review=scar_closeout_service.current_review(issuance, active_evidence),
        corrective_review_history=issuance.corrective_reviews,
        closure=closures[-1] if s.status == "closed" and closures else None,
        closure_history=closures,
        root_causes=reported.root_causes if reported else replies[-1].root_causes if replies else [],
        corrective_actions=reported.corrective_actions if reported else [],
        similar_scope_review=reported.similar_scope_review if reported else None,
        reopen_reason=issuance.reopenings[-1].reason if issuance.reopenings else None,
        prior_scar_id=issuance.recurrence.prior_scar_id if issuance.recurrence else None,
        recurrence=issuance.recurrence,
        verification_plan=scar_effectiveness_service.current_plan(verification, active_evidence),
        verification_plan_history=verification.plans,
        effectiveness=scar_effectiveness_service.current_effectiveness(verification, active_evidence),
        effectiveness_history=verification.runs,
    )


@router.get("", response_model=scar_schemas.SCARListResponse)
async def list_scars(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None, description="Comma-separated statuses"),
    supplier_id: uuid.UUID | None = Query(None),
    source_type: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if perm_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 scar 模块的 VIEW 权限")

    statuses = status.split(",") if status else None
    allowed_pls = scope.pl_scope.allowed_codes
    if allowed_pls is not None and not allowed_pls:
        return scar_schemas.SCARListResponse(items=[], total=0, page=page, page_size=page_size)

    items, total = await scar_service.list_scars(
        db, page, page_size, statuses, supplier_id, source_type,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=allowed_pls,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )
    return scar_schemas.SCARListResponse(
        items=[_to_response(s) for s in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/{scar_id}", response_model=scar_schemas.SCARDetailResponse)
async def get_scar(
    scar_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if perm_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 scar 模块的 VIEW 权限")

    scar = await scar_service.get_scar(db, scar_id)
    if not scar:
        raise HTTPException(404, "SCAR not found")
    return _to_detail(scar, scope)


@router.post("", response_model=scar_schemas.SCARDetailResponse)
async def create_scar(
    req: scar_schemas.SCARCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if perm_level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 scar 模块的 CREATE 权限")

    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_product_line_access(req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建 SCAR")
        scar = await scar_service.create_scar(
            db,
            supplier_id=req.supplier_id,
            source_type=req.source_type,
            source_id=req.source_id,
            description=req.description,
            product_line_code=req.product_line_code,
            requested_action=req.requested_action,
            due_date=req.due_date,
            user_id=scope.user.user_id,
            factory_id=factory_id,
            draft_facts=scar_schemas.SCARDraftFacts.model_validate(req.model_dump()),
            prior_scar_id=req.prior_scar_id, recurrence_at=req.recurrence_at,
        )
        await validate_factory_invariant(scar, db)
        return _to_detail(scar, scope)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/{scar_id}/report")
async def download_scar_report(
    scar_id: uuid.UUID,
    format: Literal["xlsx"] = "xlsx",
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SCAR, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 scar 模块的 VIEW 权限")
    async with report_slot(scope.user.user_id):
        budget = ReportBudget()
        record = await scar_report_service.report_record(db, scope, budget, scar_id)
        if not record:
            raise HTTPException(404, "SCAR not found")
        # report_record applies both SCAR and supplier scope in one query.
        scar, supplier_no = record
        try:
            can_view_capa = await get_user_permission(scope.user, Module.CAPA, db) >= PermissionLevel.VIEW
            data = await scar_report_service.build_report(
                db, scar, budget, supplier_no, can_view_capa=can_view_capa,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
    response = excel_response(data, f"{scar.scar_no}.{format}")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.put("/{scar_id}", response_model=scar_schemas.SCARDetailResponse)
async def update_scar(
    scar_id: uuid.UUID,
    req: scar_schemas.SCARUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if (req.deadline_change or req.revision_reason) and perm_level < PermissionLevel.APPROVE:
        raise HTTPException(403, "阶段延期与正式更正需要 SCAR 审批权限")
    require_edit(perm_level)

    scar = await scar_service.get_scar(db, scar_id)
    if not scar:
        raise HTTPException(404, "SCAR not found")
    _check_scar_access(scar, scope)
    try:
        scar = await scar_service.update_scar(
            db, scar,
            user_id=scope.user.user_id,
            description=req.description,
            requested_action=req.requested_action,
            due_date=req.due_date,
            details=req,
        )
        return _to_detail(scar, scope)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/{scar_id}/deliveries", response_model=scar_schemas.SCARDelivery)
async def record_delivery(
    scar_id: uuid.UUID,
    req: scar_schemas.SCARDeliveryRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SCAR, db) < PermissionLevel.APPROVE:
        raise HTTPException(403, "登记外发或接收凭证需要 SCAR 审批权限")
    scar = await scar_service.get_scar(db, scar_id, for_update=True)
    if scar is None:
        raise HTTPException(404, "SCAR not found")
    _check_scar_access(scar, scope)
    try:
        delivery, changed = scar_issuance_service.record_delivery(db, scar, req, scope.user.user_id)
        if changed:
            await db.commit()
        return delivery
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{scar_id}/transition", response_model=scar_schemas.SCARDetailResponse)
async def transition_scar(
    scar_id: uuid.UUID,
    req: scar_schemas.SCARTransitionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    idempotency_key: str | None = Header(None, max_length=200),
):
    # Permission check
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if perm_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 scar 模块的 VIEW 权限")

    if req.action in ("return_draft", "issue", "approve_verification_plan", "record_corrective_review", "verify", "reject", "close", "reopen"):
        if perm_level < PermissionLevel.APPROVE:
            raise HTTPException(403, "需要 manager 或 admin 权限")
    elif req.action in ("submit", "start", "respond", "record_containment_supplement", "record_effectiveness_submission"):
        if perm_level < PermissionLevel.CREATE:
            raise HTTPException(403, "需要 engineer 或更高权限")

    scar = await scar_service.get_scar(db, scar_id)
    if not scar:
        raise HTTPException(404, "SCAR not found")
    _check_scar_access(scar, scope)
    try:
        scar = await scar_service.transition_scar(
            db, scar, req.action, user_id=scope.user.user_id, details=req, request_key=idempotency_key,
        )
        return _to_detail(scar, scope)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/{scar_id}/link-capa", response_model=scar_schemas.SCARResponse)
async def link_capa(
    scar_id: uuid.UUID,
    req: scar_schemas.SCARLinkCAPARequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # SCAR CREATE + CAPA EDIT (writes capa.scar_ref_id)
    perm_level = await get_user_permission(scope.user, Module.SCAR, db)
    if perm_level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 scar 模块的 CREATE 权限")
    capa_level = await get_user_permission(scope.user, Module.CAPA, db)
    if capa_level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    scar = await scar_service.get_scar(db, scar_id)
    if not scar:
        raise HTTPException(404, "SCAR not found")
    _check_scar_access(scar, scope)
    try:
        scar = await scar_service.link_capa(
            db, scar, req.capa_ref_id, scope.user.user_id, scope
        )
        _check_scar_access(scar, scope)
        return _to_response(scar)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
