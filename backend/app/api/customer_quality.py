import uuid
from datetime import date
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import check_factory_access, check_product_line_access, resolve_create_factory_id, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.schemas import complaint_evidence, rma_evidence
from app.services import complaint_evidence_service, customer_closeout_report_service, customer_quality_service, rma_evidence_service

router = APIRouter(tags=["customer-quality"])


def _check_factory_access(entity, scope: RequestScope):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="customer quality record not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="customer quality record not found")
    if hasattr(entity, "product_line_code"):
        check_product_line_access(entity.product_line_code, scope)


async def _project_record(db, scope, record, response):
    [result] = await customer_quality_service.project_corrective_links(db, scope, [record], [response])
    return result


def _resolve_allowed_pls(scope: RequestScope) -> list[str] | None:
    """Resolve allowed product line codes from scope. Returns None for ALL mode, empty list for NONE."""
    if scope.pl_scope.mode == "NONE":
        return []
    elif scope.pl_scope.mode == "EXPLICIT":
        return scope.pl_scope.codes
    return None  # ALL mode — no restriction


@router.get("/api/customers", response_model=schemas.customer_quality.CustomerListResponse)
async def list_customers(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: str | None = Query(None),
    segment: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    items, total = await customer_quality_service.list_customers(
        db, page, page_size, q, segment, scope=scope,
    )
    return schemas.customer_quality.CustomerListResponse(
        items=[schemas.customer_quality.CustomerResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/api/customers", response_model=schemas.customer_quality.CustomerResponse, status_code=201)
async def create_customer(
    req: schemas.customer_quality.CustomerCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope)
        check_factory_access(factory_id, scope)
        customer = await customer_quality_service.create_customer(db, req, scope.user.user_id, factory_id=factory_id)
        await validate_factory_invariant(customer, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return schemas.customer_quality.CustomerResponse.model_validate(customer)


@router.get("/api/customers/{customer_id}", response_model=schemas.customer_quality.CustomerResponse)
async def get_customer(
    customer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    customer = await customer_quality_service.get_customer(db, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    _check_factory_access(customer, scope)
    return schemas.customer_quality.CustomerResponse.model_validate(customer)


@router.put("/api/customers/{customer_id}", response_model=schemas.customer_quality.CustomerResponse)
async def update_customer(
    customer_id: uuid.UUID,
    req: schemas.customer_quality.CustomerUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    customer = await customer_quality_service.get_customer(db, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    _check_factory_access(customer, scope)
    try:
        customer = await customer_quality_service.update_customer(
            db, customer, req.model_dump(exclude_unset=True), scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return schemas.customer_quality.CustomerResponse.model_validate(customer)


@router.get(
    "/api/customers/{customer_id}/summary",
    response_model=schemas.customer_quality.CustomerSummaryResponse,
)
async def get_customer_summary(
    customer_id: uuid.UUID,
    product_line: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    shipment_qty: int | None = Query(None, ge=0),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    customer = await customer_quality_service.get_customer(db, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    _check_factory_access(customer, scope)
    if product_line is not None:
        check_product_line_access(product_line, scope)
    try:
        return await customer_quality_service.customer_summary(
            db, customer_id, product_line, date_from, date_to, shipment_qty,
            allowed_product_lines=_resolve_allowed_pls(scope),
        )
    except ValueError as e:
        if str(e) == "customer not found":
            raise HTTPException(status_code=404, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))


@router.get(
    "/api/customer-complaints",
    response_model=schemas.customer_quality.ComplaintListResponse,
)
async def list_complaints(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    product_line: str | None = Query(None),
    customer_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    severity: str | None = Query(None),
    overdue: bool | None = Query(None),
    assignee_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")

    allowed_pls = _resolve_allowed_pls(scope)
    if allowed_pls is not None and not allowed_pls:
        return schemas.customer_quality.ComplaintListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    # If user passed product_line, intersect with allowed_pls
    if allowed_pls is not None:
        if product_line and product_line not in allowed_pls:
            return schemas.customer_quality.ComplaintListResponse(
                items=[], total=0, page=page, page_size=page_size,
            )
        if not product_line:
            # Apply scope restriction — pass None to let service use allowed_pls
            pass

    items, total = await customer_quality_service.list_complaints(
        db, page, page_size, product_line, customer_id, status, severity, overdue, assignee_id,
        allowed_product_line_codes=allowed_pls,
        factory_id=scope.effective_factory_id,
    )
    return schemas.customer_quality.ComplaintListResponse(
        items=await customer_quality_service.project_corrective_links(
            db, scope, items, [schemas.customer_quality.ComplaintResponse.model_validate(item) for item in items],
        ),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/api/customer-complaints",
    response_model=schemas.customer_quality.ComplaintDetailResponse,
    status_code=201,
)
async def create_complaint(
    req: schemas.customer_quality.ComplaintCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        check_product_line_access(req.product_line_code, scope)
        complaint = await customer_quality_service.create_complaint(db, req, scope, factory_id=factory_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


@router.get("/api/customer-complaints/by-supplier/{supplier_id}")
async def get_complaints_by_supplier(
    supplier_id: uuid.UUID,
    page: int = Query(1, ge=1, le=2_147_483_647),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    return await customer_quality_service.get_complaints_by_supplier(
        db, supplier_id, scope=scope, page=page, page_size=page_size,
    )


@router.get(
    "/api/customer-complaints/{complaint_id}",
    response_model=schemas.customer_quality.ComplaintDetailResponse,
)
async def get_complaint(
    complaint_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    complaint = await customer_quality_service.get_complaint(db, complaint_id)
    if complaint is None:
        raise HTTPException(status_code=404, detail="complaint not found")
    _check_factory_access(complaint, scope)
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


@router.put(
    "/api/customer-complaints/{complaint_id}",
    response_model=schemas.customer_quality.ComplaintDetailResponse,
)
async def update_complaint(
    complaint_id: uuid.UUID,
    req: schemas.customer_quality.ComplaintUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if {"confirmed_serial_numbers", "confirmation_evidence_ref", "confirmed_shipment_ids", "confirmation_origin"} & req.model_fields_set and level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="确认不合格产品须由质量审批人员核对证据")
    complaint = await customer_quality_service.get_complaint(db, complaint_id)
    if complaint is None:
        raise HTTPException(status_code=404, detail="complaint not found")
    _check_factory_access(complaint, scope)
    if req.product_line_code is not None:
        check_product_line_access(req.product_line_code, scope)
        destination_factory = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        if destination_factory != complaint.factory_id:
            raise HTTPException(403, "客诉不能调整到其他工厂的产品线")
    try:
        complaint = await customer_quality_service.update_complaint(
            db, complaint, req.model_dump(exclude_unset=True), scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


async def _get_complaint_or_404(db: AsyncSession, complaint_id: uuid.UUID, scope: RequestScope, *, lock: bool = False):
    complaint = await customer_quality_service.get_complaint(db, complaint_id)
    if complaint is None:
        raise HTTPException(status_code=404, detail="complaint not found")
    _check_factory_access(complaint, scope)
    if lock:
        await db.refresh(complaint, with_for_update=True)
        _check_factory_access(complaint, scope)
    return complaint


async def _closeout_response(db, entity, scope) -> Response:
    try:
        number, workbook = await customer_closeout_report_service.export_closeout(db, entity, scope)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    filename = quote(f"{number}-closeout.xlsx", safe="")
    return Response(
        content=workbook, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}", "Cache-Control": "no-store"},
    )


@router.get("/api/customer-complaints/{complaint_id}/closeout-report")
async def export_complaint_closeout(
    complaint_id: uuid.UUID,
    format: Literal["xlsx"] = Query("xlsx"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.VIEW)
    return await _closeout_response(db, await _get_complaint_or_404(db, complaint_id, scope), scope)


@router.post(
    "/api/customer-complaints/{complaint_id}/start-investigation",
    response_model=schemas.customer_quality.ComplaintResponse,
)
async def start_complaint_investigation(
    complaint_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.transition_complaint(
            db, complaint, "start_investigation", scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, schemas.customer_quality.ComplaintResponse.model_validate(complaint))


@router.post(
    "/api/customer-complaints/{complaint_id}/mark-responded",
    response_model=schemas.customer_quality.ComplaintResponse,
)
async def mark_complaint_responded(
    complaint_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="标记正式回复需要 customer_quality 模块的 APPROVE 权限")
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.transition_complaint(
            db, complaint, "mark_responded", scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, schemas.customer_quality.ComplaintResponse.model_validate(complaint))


@router.post(
    "/api/customer-complaints/{complaint_id}/cancel",
    response_model=schemas.customer_quality.ComplaintResponse,
)
async def cancel_complaint(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintCancellationRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="取消客诉需要客户质量审批权限")
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.transition_complaint(
            db, complaint, "cancel", scope.user.user_id, cancellation=req,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, schemas.customer_quality.ComplaintResponse.model_validate(complaint))


@router.post("/api/customer-complaints/{complaint_id}/reopen", response_model=schemas.customer_quality.ComplaintDetailResponse)
async def reopen_complaint(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintReopenRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.transition_complaint(
            db, complaint, "reopen", scope.user.user_id, reopening=req,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


@router.post(
    "/api/customer-complaints/{complaint_id}/close",
    response_model=schemas.customer_quality.ComplaintDetailResponse,
)
async def close_complaint(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintCloseRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 APPROVE 权限")
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.transition_complaint(
            db, complaint, "close", scope.user.user_id, closure=req,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


@router.post("/api/customer-complaints/{complaint_id}/shipment-notifications",
             response_model=complaint_evidence.ComplaintShipmentNotice, status_code=201)
async def record_customer_shipment_notice(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintShipmentNoticeRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    complaint = await _get_complaint_or_404(db, complaint_id, scope, lock=True)
    try:
        return await complaint_evidence_service.record_shipment_notice(db, complaint, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/api/customer-complaints/{complaint_id}/schedule-replies")
async def schedule_customer_replies(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintScheduleRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    complaint = await _get_complaint_or_404(db, complaint_id, scope, lock=True)
    try:
        return await complaint_evidence_service.schedule_replies(db, complaint, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/api/customer-complaints/{complaint_id}/replies", response_model=complaint_evidence.ComplaintReply)
async def record_complaint_reply(
    complaint_id: uuid.UUID,
    req: complaint_evidence.ComplaintReplyRequest,
    idempotency_key: str | None = Header(None, min_length=1, max_length=150),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    required = PermissionLevel.CREATE if req.delivery_status == "draft" else PermissionLevel.APPROVE
    if await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db) < required:
        raise HTTPException(403, "当前账号无权保存客诉草稿或审批正式外发")
    row = await _get_complaint_or_404(db, complaint_id, scope, lock=True)
    try:
        return await complaint_evidence_service.record_reply(db, row, req, scope.user.user_id, idempotency_key)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


async def _complaint_approval_record(
    complaint_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db) < PermissionLevel.APPROVE:
        raise HTTPException(403, "需要 customer_quality 模块的 APPROVE 权限")
    return await _get_complaint_or_404(db, complaint_id, scope, lock=True)


@router.post("/api/customer-complaints/{complaint_id}/reply-receipts", response_model=complaint_evidence.ComplaintReply)
async def record_complaint_reply_receipt(
    req: complaint_evidence.ComplaintReplyReceipt,
    row=Depends(_complaint_approval_record), db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    try:
        return await complaint_evidence_service.record_receipt(db, row, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/api/customer-complaints/{complaint_id}/closure-evidence", response_model=complaint_evidence.ComplaintEvidence)
async def record_complaint_closure_evidence(
    req: complaint_evidence.ComplaintEvidenceRequest,
    row=Depends(_complaint_approval_record), db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    try:
        return await complaint_evidence_service.record_evidence(db, row, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post(
    "/api/customer-complaints/{complaint_id}/link-capa",
    response_model=schemas.customer_quality.ComplaintResponse,
)
async def link_complaint_capa(
    complaint_id: uuid.UUID,
    capa_ref_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(404, customer_quality_service.SOURCE_NOT_FOUND)
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.link_complaint_capa(
            db, complaint, capa_ref_id, scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, schemas.customer_quality.ComplaintResponse.model_validate(complaint))


@router.post(
    "/api/customer-complaints/{complaint_id}/create-capa",
    response_model=schemas.customer_quality.ComplaintResponse,
)
async def create_capa_from_complaint(
    complaint_id: uuid.UUID,
    document_no: str = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 CAPA 模块的 CREATE 权限")
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        await customer_quality_service.create_capa_from_complaint(db, complaint, document_no, scope)
    except PermissionError as exc:
        await db.rollback()
        raise HTTPException(403, "需要当前工厂和产品线的客诉及 CAPA 创建权限") from exc
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    refreshed = await customer_quality_service.get_complaint(db, complaint_id)
    return await _project_record(db, scope, refreshed, schemas.customer_quality.ComplaintResponse.model_validate(refreshed))


@router.post(
    "/api/customer-complaints/{complaint_id}/link-fmea",
    response_model=schemas.customer_quality.ComplaintDetailResponse,
)
async def link_complaint_fmea(
    complaint_id: uuid.UUID,
    fmea_ref_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(404, customer_quality_service.SOURCE_NOT_FOUND)
    complaint = await _get_complaint_or_404(db, complaint_id, scope)
    try:
        complaint = await customer_quality_service.link_complaint_fmea(
            db, complaint, fmea_ref_id, scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, complaint, await complaint_evidence_service.detail(db, complaint))


@router.get("/api/rma-records", response_model=schemas.customer_quality.RMARecordListResponse)
async def list_rma_records(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    product_line: str | None = Query(None),
    customer_id: uuid.UUID | None = Query(None),
    complaint_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    responsibility: str | None = Query(None),
    assignee_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")

    allowed_pls = _resolve_allowed_pls(scope)
    if allowed_pls is not None and not allowed_pls:
        return schemas.customer_quality.RMARecordListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    items, total = await customer_quality_service.list_rma_records(
        db, page, page_size, product_line, customer_id, complaint_id, status, responsibility, assignee_id,
        allowed_product_line_codes=allowed_pls,
        factory_id=scope.effective_factory_id,
    )
    return schemas.customer_quality.RMARecordListResponse(
        items=await customer_quality_service.project_corrective_links(
            db, scope, items, [schemas.customer_quality.RMARecordResponse.model_validate(item) for item in items],
        ),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/api/rma-records",
    response_model=schemas.customer_quality.RMADetailResponse,
    status_code=201,
)
async def create_rma_record(
    req: schemas.customer_quality.RMARecordCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if req.authorization is not None and level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="批准退货授权需要 customer_quality 模块的 APPROVE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        check_product_line_access(req.product_line_code, scope)
        rma = await customer_quality_service.create_rma_record(db, req, scope, factory_id=factory_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, rma_evidence_service.detail(rma))


@router.get(
    "/api/rma-records/{rma_id}",
    response_model=schemas.customer_quality.RMADetailResponse,
)
async def get_rma_record(
    rma_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    return await _project_record(db, scope, rma, rma_evidence_service.detail(rma))


@router.put(
    "/api/rma-records/{rma_id}",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def update_rma_record(
    rma_id: uuid.UUID,
    req: schemas.customer_quality.RMARecordUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    rma = await customer_quality_service.get_rma_record(db, rma_id)
    if rma is None:
        raise HTTPException(status_code=404, detail="RMA not found")
    _check_factory_access(rma, scope)
    try:
        if "product_line_code" in req.model_fields_set and req.product_line_code != rma.product_line_code:
            check_product_line_access(req.product_line_code, scope)
            factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
            if factory_id != rma.factory_id:
                raise ValueError("不能将退货单转入其他工厂")
        rma = await customer_quality_service.update_rma_record(
            db, rma, req.model_dump(exclude_unset=True), scope
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


async def _get_rma_or_404(db: AsyncSession, rma_id: uuid.UUID, scope: RequestScope, *, lock: bool = False):
    rma = await customer_quality_service.get_rma_record(db, rma_id)
    if rma is None:
        raise HTTPException(status_code=404, detail="RMA not found")
    _check_factory_access(rma, scope)
    if lock:
        await db.refresh(rma, with_for_update=True)
        _check_factory_access(rma, scope)
    return rma


@router.get("/api/rma-records/{rma_id}/closeout-report")
async def export_rma_closeout(
    rma_id: uuid.UUID,
    format: Literal["xlsx"] = Query("xlsx"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.VIEW)
    return await _closeout_response(db, await _get_rma_or_404(db, rma_id, scope), scope)


@router.post("/api/rma-records/{rma_id}/authorizations", response_model=rma_evidence.RMAAuthorization, status_code=201)
async def approve_rma_authorization(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAAuthorizationRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="批准退货授权需要 customer_quality 模块的 APPROVE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        approved = rma_evidence_service.stage_authorization(db, rma, req, scope.user.user_id)
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return approved


async def _require_warehouse_permission(db: AsyncSession, scope: RequestScope) -> None:
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    warehouse_level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW or warehouse_level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="登记退货实物证据需要客诉查看和仓库编辑权限")


@router.post("/api/rma-records/{rma_id}/receipts", response_model=rma_evidence.RMAReceipt, status_code=201)
async def receive_rma_goods(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAReceiptRequest,
    request_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_warehouse_permission(db, scope)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_receipt(db, rma, req, scope.user.user_id, request_key)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/quarantine", response_model=rma_evidence.RMAQuarantine, status_code=201)
async def record_rma_quarantine(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAQuarantineRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_warehouse_permission(db, scope)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_quarantine(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/inventory-acknowledgements", response_model=rma_evidence.RMAInventoryAck, status_code=201)
async def record_rma_inventory_acknowledgement(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAInventoryAckRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_warehouse_permission(db, scope)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.acknowledge_quarantine(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/lab-transfers", response_model=rma_evidence.RMALabTransfer, status_code=201)
async def record_rma_lab_handover(
    rma_id: uuid.UUID,
    req: rma_evidence.RMALabTransferRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_warehouse_permission(db, scope)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_lab_transfer(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


async def _require_rma_quality_permission(db: AsyncSession, scope: RequestScope, required: PermissionLevel) -> None:
    if await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db) < required:
        raise HTTPException(status_code=403, detail="缺少相应的客户质量处理权限")


@router.post("/api/rma-records/{rma_id}/analysis", response_model=rma_evidence.RMAAnalysis, status_code=201)
async def record_rma_analysis(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAAnalysisRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.CREATE)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_analysis(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/analysis/{report_id}/deliveries",
             response_model=rma_evidence.RMAAnalysisDelivery, status_code=201)
async def record_rma_analysis_delivery(
    rma_id: uuid.UUID,
    report_id: uuid.UUID,
    req: rma_evidence.RMAAnalysisDeliveryRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_analysis_delivery(db, rma, report_id, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/responsibility-decisions", response_model=rma_evidence.RMAResponsibility, status_code=201)
async def approve_rma_responsibility(
    rma_id: uuid.UUID,
    req: rma_evidence.RMAResponsibilityRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.approve_responsibility(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/disposition-approvals", response_model=rma_evidence.RMADispositionApproval, status_code=201)
async def approve_rma_disposition(
    rma_id: uuid.UUID,
    req: rma_evidence.RMADispositionApprovalRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.approve_disposition(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/dispositions", response_model=rma_evidence.RMADisposition, status_code=201)
async def execute_rma_disposition(
    rma_id: uuid.UUID,
    req: rma_evidence.RMADispositionRequest,
    request_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=200),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_warehouse_permission(db, scope)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.execute_disposition(db, rma, req, scope.user.user_id, request_key)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/api/rma-records/{rma_id}/compensation-records", response_model=rma_evidence.RMACompensation, status_code=201)
async def record_rma_compensation(
    rma_id: uuid.UUID,
    req: rma_evidence.RMACompensationRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _require_rma_quality_permission(db, scope, PermissionLevel.APPROVE)
    rma = await _get_rma_or_404(db, rma_id, scope, lock=True)
    try:
        return await rma_evidence_service.record_compensation(db, rma, req, scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post(
    "/api/rma-records/{rma_id}/start-analysis",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def start_rma_analysis(
    rma_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.transition_rma(db, rma, "start_analysis", scope.user.user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/mark-action-pending",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def mark_rma_action_pending(
    rma_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.transition_rma(
            db, rma, "mark_action_pending", scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/cancel",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def cancel_rma_record(
    rma_id: uuid.UUID,
    req: schemas.customer_quality.RMACancellationRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="取消退货需要 customer_quality 模块的 APPROVE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.transition_rma(db, rma, "cancel", scope.user.user_id, cancellation=req)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/close",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def close_rma_record(
    rma_id: uuid.UUID,
    req: schemas.customer_quality.RMAClosureRequest | rma_evidence.RMAFormalClosureRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 APPROVE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.transition_rma(db, rma, "close", scope.user.user_id, closure=req)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/link-complaint",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def link_rma_complaint(
    rma_id: uuid.UUID,
    complaint_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.link_rma_complaint(
            db, rma, complaint_id, scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/link-capa",
    response_model=schemas.customer_quality.RMARecordResponse,
)
async def link_rma_capa(
    rma_id: uuid.UUID,
    capa_ref_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(404, customer_quality_service.SOURCE_NOT_FOUND)
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.link_rma_capa(db, rma, capa_ref_id, scope)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, schemas.customer_quality.RMARecordResponse.model_validate(rma))


@router.post(
    "/api/rma-records/{rma_id}/link-fmea",
    response_model=schemas.customer_quality.RMADetailResponse,
)
async def link_rma_fmea(
    rma_id: uuid.UUID,
    fmea_ref_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(404, customer_quality_service.SOURCE_NOT_FOUND)
    rma = await _get_rma_or_404(db, rma_id, scope)
    try:
        rma = await customer_quality_service.link_rma_fmea(db, rma, fmea_ref_id, scope)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _project_record(db, scope, rma, rma_evidence_service.detail(rma))


@router.get(
    "/api/customer-quality/dashboard",
    response_model=schemas.customer_quality.CustomerQualityDashboardResponse,
)
async def get_customer_quality_dashboard(
    product_line: str | None = Query(None),
    customer_id: uuid.UUID | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    shipment_qty: int | None = Query(None, ge=0),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    if product_line is not None:
        check_product_line_access(product_line, scope)
    try:
        return await customer_quality_service.dashboard(
            db, product_line, customer_id, date_from, date_to, shipment_qty,
            factory_id=scope.effective_factory_id,
            allowed_product_lines=_resolve_allowed_pls(scope), allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get(
    "/api/customer-quality/customers/{customer_id}/trend",
    response_model=list[schemas.customer_quality.CustomerQualityTrendPoint],
)
async def get_customer_trend(
    customer_id: uuid.UUID,
    product_line: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    shipment_qty: int | None = Query(None, ge=0),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 VIEW 权限")
    customer = await customer_quality_service.get_customer(db, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    _check_factory_access(customer, scope)
    if product_line is not None:
        check_product_line_access(product_line, scope)
    try:
        data = await customer_quality_service.dashboard(
            db, product_line, customer_id, date_from, date_to, shipment_qty,
            factory_id=scope.effective_factory_id,
            allowed_product_lines=_resolve_allowed_pls(scope), allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return data["trend"]


# ─── SCAR creation from complaint / RMA ───

from app.schemas.customer_quality import SCARRelatedCreate


@router.post("/api/customer-complaints/{complaint_id}/create-scar")
async def create_scar_from_complaint_endpoint(
    complaint_id: uuid.UUID,
    req: SCARRelatedCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    complaint = await customer_quality_service.get_complaint(db, complaint_id)
    if complaint is None:
        raise HTTPException(status_code=404, detail="complaint not found")
    _check_factory_access(complaint, scope)
    try:
        scar = await customer_quality_service.create_scar_from_complaint(
            db, complaint_id, req.model_dump(), scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"scar_id": scar.scar_id, "scar_no": scar.scar_no}


@router.post("/api/rma-records/{rma_id}/create-scar")
async def create_scar_from_rma_endpoint(
    rma_id: uuid.UUID,
    req: SCARRelatedCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CUSTOMER_QUALITY, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 customer_quality 模块的 CREATE 权限")
    rma = await customer_quality_service.get_rma_record(db, rma_id)
    if rma is None:
        raise HTTPException(status_code=404, detail="RMA not found")
    _check_factory_access(rma, scope)
    try:
        scar = await customer_quality_service.create_scar_from_rma(
            db, rma_id, req.model_dump(), scope.user.user_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"scar_id": scar.scar_id, "scar_no": scar.scar_no}
