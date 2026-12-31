import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.api.audit_plan import get_scoped_audit_plan, require_audit_access
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import is_factory_visible, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.schemas import internal_audit
from app.services import audit_service, customer_audit_evidence_service, customer_audit_service, internal_audit_finding_service

router = APIRouter(prefix="/api/audit-findings", tags=["audit-findings"])


async def _get_scoped_finding(
    db: AsyncSession, finding_id: uuid.UUID, scope: RequestScope,
) -> tuple[AuditFinding, AuditPlan]:
    finding = await audit_service.get_audit_finding(db, finding_id)
    if finding is None or not is_factory_visible(finding.factory_id, scope):
        raise HTTPException(status_code=404, detail="audit finding not found")
    plan = await get_scoped_audit_plan(db, finding.audit_id, scope)
    if finding.factory_id != plan.factory_id:
        raise HTTPException(status_code=404, detail="audit finding not found")
    return finding, plan


async def _customer_finding(db, finding_id, scope, level):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    if plan.audit_category != "customer":
        raise HTTPException(404, "客户审核发现项不存在")
    await require_audit_access(db, scope, "customer", level)
    return finding, plan

@router.get("", response_model=schemas.audit.AuditFindingListResponse)
async def list_audit_findings(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    audit_id: uuid.UUID | None = Query(None),
    finding_type: str | None = Query(None),
    status: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if audit_id:
        parent = await get_scoped_audit_plan(db, audit_id, scope)
        await require_audit_access(db, scope, parent.audit_category, PermissionLevel.VIEW)
        excluded_category = None
    else:
        await require_audit_access(db, scope, None, PermissionLevel.VIEW)
        excluded_category = None if await get_user_permission(scope.user, Module.CUSTOMER_AUDIT, db) >= PermissionLevel.VIEW else "customer"
    items, total = await audit_service.list_audit_findings(
        db, page, page_size, audit_id, finding_type, status,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
        excluded_category=excluded_category,
    )
    return schemas.audit.AuditFindingListResponse(
        items=[schemas.audit.AuditFindingResponse.model_validate(f) for f in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=schemas.audit.AuditFindingResponse)
async def create_audit_finding(
    req: schemas.audit.AuditFindingCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    try:
        parent_plan = await get_scoped_audit_plan(db, req.audit_id, scope)
        await require_audit_access(db, scope, parent_plan.audit_category, PermissionLevel.CREATE)
        if parent_plan.audit_category == "customer":
            finding = await customer_audit_service.create_customer_finding(db, parent_plan, req, scope.user.user_id)
            return schemas.audit.AuditFindingResponse.model_validate(finding)
        if parent_plan.audit_category == "internal":
            return await internal_audit_finding_service.create_finding(db, parent_plan, req, scope.user.user_id)
        parent_plan = await audit_service.lock_supplier_plan(db, parent_plan)
        if parent_plan.status != "in_progress":
            raise ValueError("仅执行中的供应商审核可登记发现项")
        finding = await audit_service.create_audit_finding(
            db,
            audit_id=req.audit_id,
            clause_ref=req.clause_ref,
            finding_type=req.finding_type,
            description=req.description,
            root_cause=req.root_cause,
            correction=req.correction,
            corrective_action=req.corrective_action,
            due_date=req.due_date,
            user_id=scope.user.user_id,
            factory_id=parent_plan.factory_id,
        )
        await validate_factory_invariant(finding, db)
        return schemas.audit.AuditFindingResponse.model_validate(finding)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{finding_id}", response_model=schemas.audit.AuditFindingResponse)
async def get_audit_finding(
    finding_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    return schemas.audit.AuditFindingResponse.model_validate(finding)


@router.put("/{finding_id}", response_model=schemas.audit.AuditFindingResponse)
async def update_audit_finding(
    finding_id: uuid.UUID,
    req: schemas.audit.AuditFindingUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.EDIT)
    try:
        if plan.audit_category == "customer":
            finding = await customer_audit_service.update_customer_finding(db, plan, finding, req, scope.user.user_id)
            return schemas.audit.AuditFindingResponse.model_validate(finding)
        if plan.audit_category == "internal":
            finding = await internal_audit_finding_service.lock_finding(db, plan, finding)
            if req.capa_ref_id is not None:
                raise ValueError("现有 8D 须通过审核发现项的专用关联入口登记")
            if req.finding_type is not None and req.finding_type != finding.finding_type:
                if not (req.change_reason or "").strip():
                    raise ValueError("修改发现项分级须记录原因")
                if req.description is not None and req.description != finding.description:
                    raise ValueError("分级更正须保留原始现场事实")
        else:
            finding = await audit_service.lock_supplier_finding(db, plan, finding)
        finding = await audit_service.update_audit_finding(
            db,
            finding=finding,
            clause_ref=req.clause_ref,
            finding_type=req.finding_type,
            description=req.description,
            root_cause=req.root_cause,
            correction=req.correction,
            corrective_action=req.corrective_action,
            due_date=req.due_date,
            user_id=scope.user.user_id,
            change_reason=req.change_reason if plan.audit_category == "internal" else None,
        )
        return schemas.audit.AuditFindingResponse.model_validate(finding)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{finding_id}/transition", response_model=schemas.audit.AuditFindingResponse)
async def transition_audit_finding(
    finding_id: uuid.UUID,
    req: schemas.audit.FindingTransitionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    level = PermissionLevel.APPROVE if req.action == "close" else PermissionLevel.CREATE
    await require_audit_access(db, scope, plan.audit_category, level)
    try:
        if plan.audit_category == "customer":
            if any(value is not None for value in (
                req.customer_confirmed, req.customer_confirmation_date, req.customer_confirmation_attachments,
            )):
                raise ValueError("客户确认只能通过登记客户回复更新")
            finding = await customer_audit_service.lock_customer_finding(db, plan, finding)
        elif plan.audit_category == "internal":
            if req.action == "close":
                return await internal_audit_finding_service.close_finding(db, plan, finding, scope.user.user_id)
            if any(value is not None for value in (
                req.customer_confirmed, req.customer_confirmation_date, req.customer_confirmation_attachments,
            )):
                raise ValueError("内部审核发现项不适用客户确认")
            finding = await internal_audit_finding_service.lock_finding(db, plan, finding)
        else:
            if req.action == "close":
                return await audit_service.close_audit_finding(
                    db, plan, finding, scope.user.user_id, req.effectiveness_evidence,
                )
            finding = await audit_service.lock_supplier_finding(db, plan, finding)
        finding = await customer_audit_service.transition_finding(
            db,
            finding,
            action=req.action,
            user_id=scope.user.user_id,
            customer_confirmed=req.customer_confirmed,
            customer_confirmation_date=req.customer_confirmation_date,
            customer_confirmation_attachments=req.customer_confirmation_attachments,
            plan=plan if plan.audit_category == "customer" else None,
        )
        return schemas.audit.AuditFindingResponse.model_validate(finding)
    except PermissionError as error:
        raise HTTPException(403, "当前无权关闭此发现项") from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{finding_id}/customer-confirm", response_model=schemas.audit.AuditFindingResponse)
async def confirm_customer_finding(
    finding_id: uuid.UUID,
    req: schemas.audit.CustomerConfirmationRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _customer_finding(db, finding_id, scope, PermissionLevel.CREATE)
    try:
        finding = await customer_audit_evidence_service.record_finding_confirmation(
            db, plan, finding, req, scope.user.user_id,
        )
        return schemas.audit.AuditFindingResponse.model_validate(finding)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{finding_id}/effectiveness-verifications")
async def verification_history(
    finding_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    data = finding.internal_audit_data if plan.audit_category == "internal" else finding.customer_audit_data
    return {"items": (data or {}).get("verifications", [])}


@router.post("/{finding_id}/effectiveness-verifications")
async def verify_customer_finding(
    finding_id: uuid.UUID, request: schemas.audit.CustomerVerificationRequest | internal_audit.VerificationRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    level = PermissionLevel.EDIT if plan.audit_category == "internal" else PermissionLevel.APPROVE
    await require_audit_access(db, scope, plan.audit_category, level)
    try:
        if plan.audit_category == "internal" and isinstance(request, internal_audit.VerificationRequest):
            return await internal_audit_finding_service.verify_finding(db, plan, finding, request, scope.user.user_id)
        if plan.audit_category == "customer" and isinstance(request, schemas.audit.CustomerVerificationRequest):
            return await customer_audit_evidence_service.add_verification(db, plan, finding, request, scope.user.user_id)
        raise ValueError("有效性验证字段与审核类型不匹配")
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{finding_id}/submissions")
async def submission_history(
    finding_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, _ = await _customer_finding(db, finding_id, scope, PermissionLevel.VIEW)
    return {"items": (finding.customer_audit_data or {}).get("submissions", [])}


@router.post("/{finding_id}/submissions")
async def register_submission(
    finding_id: uuid.UUID, request: schemas.audit.CustomerAuditSubmissionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _customer_finding(db, finding_id, scope, PermissionLevel.CREATE)
    try:
        return await customer_audit_evidence_service.record_submission(db, plan, finding, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{finding_id}/corrections")
async def correction_history(
    finding_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, _ = await _customer_finding(db, finding_id, scope, PermissionLevel.VIEW)
    return {"items": (finding.customer_audit_data or {}).get("corrections", [])}


@router.post("/{finding_id}/corrections")
async def register_grade_correction(
    finding_id: uuid.UUID, request: schemas.audit.CustomerAuditCorrectionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _customer_finding(db, finding_id, scope, PermissionLevel.APPROVE)
    try:
        return await customer_audit_evidence_service.record_grade_correction(db, plan, finding, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{finding_id}/links")
async def register_finding_link(
    finding_id: uuid.UUID, request: schemas.audit.CustomerAuditLinkRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _customer_finding(db, finding_id, scope, PermissionLevel.CREATE)
    try:
        return await customer_audit_evidence_service.record_finding_link(db, plan, finding, request, scope.user.user_id)
    except PermissionError as error:
        raise HTTPException(403, "无权关联该范围的 CAPA") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{finding_id}/followup")
async def schedule_customer_finding_followup(
    finding_id: uuid.UUID, request: schemas.audit.CustomerAuditFollowupRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _customer_finding(db, finding_id, scope, PermissionLevel.CREATE)
    try:
        return await customer_audit_evidence_service.schedule_finding_followup(
            db, plan, finding, request, scope.user.user_id,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{finding_id}/close", response_model=schemas.audit.AuditFindingResponse)
async def close_audit_finding(
    finding_id: uuid.UUID,
    req: schemas.audit.FindingClosureRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.APPROVE)
    try:
        if plan.audit_category == "customer":
            finding = await customer_audit_service.lock_customer_finding(db, plan, finding)
            finding = await customer_audit_service.transition_finding(
                db, finding, action="close", user_id=scope.user.user_id, plan=plan,
            )
        elif plan.audit_category == "internal":
            finding = await internal_audit_finding_service.close_finding(db, plan, finding, scope.user.user_id)
        else:
            finding = await audit_service.close_audit_finding(
                db, plan, finding, scope.user.user_id, req.effectiveness_evidence if req else None,
            )
        return schemas.audit.AuditFindingResponse.model_validate(finding)
    except PermissionError as error:
        raise HTTPException(403, "当前无权关闭此发现项") from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/{finding_id}/follow-up")
async def update_internal_finding_follow_up(
    finding_id: uuid.UUID, request: internal_audit.FollowUpRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核发现项不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.EDIT)
    try:
        return await internal_audit_finding_service.update_follow_up(db, plan, finding, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{finding_id}/follow-up/remind")
async def remind_internal_finding_follow_up(
    finding_id: uuid.UUID, request: internal_audit.FollowUpReminderRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核发现项不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.EDIT)
    try:
        return await internal_audit_finding_service.remind_follow_up(
            db, plan, finding, request.request_id, scope.user.user_id,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/{finding_id}/capa-link", response_model=schemas.audit.AuditFindingResponse)
async def link_internal_finding_capa(
    finding_id: uuid.UUID, request: internal_audit.CAPALinkRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核发现项不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.EDIT)
    try:
        return await internal_audit_finding_service.link_capa(db, plan, finding, request.capa_id, scope.user.user_id)
    except PermissionError as error:
        raise HTTPException(403, "无权关联该范围的 CAPA") from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{finding_id}/create-capa")
async def create_capa_from_finding(
    finding_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    finding, plan = await _get_scoped_finding(db, finding_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.CREATE)
    try:
        if plan.audit_category == "customer":
            finding = await customer_audit_service.lock_customer_finding(db, plan, finding)
        elif plan.audit_category == "internal":
            finding = await internal_audit_finding_service.lock_finding(db, plan, finding)
        else:
            finding = await audit_service.lock_supplier_finding(db, plan, finding)
        if plan.audit_category == "internal" and finding.capa_ref_id:
            # A replay still returns the linked report identifier and number.
            capa = await audit_service.authorized_finding_capa(
                db, plan, finding.capa_ref_id, scope.user.user_id, PermissionLevel.CREATE,
            )
        else:
            capa = await audit_service.create_capa_from_finding(db, finding, scope.user.user_id, parent_plan=plan)
        return {
            "message": "CAPA created",
            "capa_id": str(capa.report_id),
            "document_no": capa.document_no,
        }
    except PermissionError as error:
        raise HTTPException(403, "无权在该范围创建 CAPA") from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
