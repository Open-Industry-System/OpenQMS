import json
import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.audit import AuditLog
from app.models.audit_plan import AuditPlan
from app.schemas import internal_audit
from app.services import (
    audit_service, customer_audit_evidence_service, customer_audit_report_service, customer_audit_service,
    internal_audit_planning_service, internal_audit_report_service, internal_audit_service,
)
from app.services.report_budget import ReportBudget, report_slot
from app.utils.excel import excel_response

router = APIRouter(prefix="/api/audit-plans", tags=["audit-plans"])

_TEMPLATES_PATH = Path(__file__).parent.parent / "data" / "checklist_templates.json"
CHECKLIST_TEMPLATES: list[dict] = json.loads(_TEMPLATES_PATH.read_text(encoding="utf-8"))


async def get_scoped_audit_plan(
    db: AsyncSession, audit_id: uuid.UUID, scope: RequestScope,
) -> AuditPlan:
    plan = await audit_service.get_audit_plan(db, audit_id)
    if plan is None or not is_factory_visible(plan.factory_id, scope):
        raise HTTPException(status_code=404, detail="audit plan not found")
    check_product_line_access(plan.product_line_code, scope)
    return plan


async def require_audit_access(
    db: AsyncSession, scope: RequestScope, category: str | None, level: PermissionLevel,
) -> None:
    module = Module.CUSTOMER_AUDIT if category == "customer" else Module.AUDIT
    if await get_user_permission(scope.user, module, db) < level:
        raise HTTPException(status_code=403, detail=f"需要 {module.value} 模块的 {level.name} 权限")


async def scoped_customer_audit(db: AsyncSession, audit_id: uuid.UUID, scope: RequestScope, level: PermissionLevel):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    if plan.audit_category != "customer":
        raise HTTPException(404, "客户审核不存在")
    await require_audit_access(db, scope, "customer", level)
    return plan

@router.get("/checklist-templates")
async def get_checklist_templates(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 VIEW 权限")
    return CHECKLIST_TEMPLATES


@router.get("/customer-stats", response_model=schemas.audit.CustomerAuditStatsResponse)
async def get_customer_audit_stats(
    product_line_code: str | None = Query(None),
    customer_id: uuid.UUID | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await require_audit_access(db, scope, "customer", PermissionLevel.VIEW)
    stats = await customer_audit_service.get_customer_audit_stats(
        db, product_line_code=product_line_code, factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
        customer_id=customer_id, date_from=date_from, date_to=date_to, include_details=True,
    )
    return schemas.audit.CustomerAuditStatsResponse(**stats)


@router.get("", response_model=schemas.audit.AuditPlanListResponse)
async def list_audit_plans(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    program_id: uuid.UUID | None = Query(None),
    status: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    audit_category: str | None = Query(None),
    customer_type: str | None = Query(None),
    audit_mode: str | None = Query(None),
    customer_name: str | None = Query(None),
    product_line_code: str | None = Query(None),
    customer_id: uuid.UUID | None = Query(None),
    finding_stage: str | None = Query(None),
    year: int | None = Query(None, ge=1900, le=9999),
    audit_type: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if audit_category is None:
        await require_audit_access(db, scope, None, PermissionLevel.VIEW)
        excluded_category = None if await get_user_permission(scope.user, Module.CUSTOMER_AUDIT, db) >= PermissionLevel.VIEW else "customer"
    else:
        await require_audit_access(db, scope, audit_category, PermissionLevel.VIEW)
        excluded_category = None
    # Apply product line scope
    allowed_pls = None
    if scope.pl_scope.mode == "NONE":
        return schemas.audit.AuditPlanListResponse(items=[], total=0, page=page, page_size=page_size)
    elif scope.pl_scope.mode == "EXPLICIT":
        allowed_pls = scope.pl_scope.codes
    items, total = await audit_service.list_audit_plans(
        db, page, page_size, program_id, status, date_from, date_to,
        audit_category, customer_type, audit_mode, customer_name, product_line_code,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=allowed_pls,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        excluded_category=excluded_category,
        customer_id=customer_id, finding_stage=finding_stage, program_year=year, audit_type=audit_type,
    )
    return schemas.audit.AuditPlanListResponse(
        items=[schemas.audit.AuditPlanResponse.model_validate(p) for p in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=schemas.audit.AuditPlanResponse)
async def create_audit_plan(
    req: schemas.audit.AuditPlanCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await require_audit_access(db, scope, req.audit_category, PermissionLevel.CREATE)
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_product_line_access(req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建审核计划")
        if req.audit_category == "customer":
            if req.factory_id is not None and req.factory_id != factory_id:
                raise HTTPException(status_code=403, detail="申请的审核工厂与产品线不一致")
            plan = await customer_audit_service.create_customer_audit(
                db,
                audit_scope=req.audit_scope,
                audit_criteria=req.audit_criteria,
                planned_date=req.planned_date,
                customer_name=req.customer_name,
                customer_type=req.customer_type,
                audit_mode=req.audit_mode,
                lead_auditor=req.lead_auditor,
                team_members=req.team_members,
                checklist=req.checklist,
                product_line_code=req.product_line_code,
                user_id=scope.user.user_id,
                factory_id=factory_id,
                customer_id=req.customer_id,
                customer_report_no=req.external_report_no,
                customer_audit_data=req.model_dump(
                    mode="json", exclude_none=True,
                    include={"customer_site", "product_id", "product_revision", "process_code", "customer_auditors"},
                ),
                source=req.source,
            )
        else:
            program = await audit_service.get_audit_program(db, req.program_id)
            if program is None or program.factory_id != factory_id:
                raise HTTPException(status_code=404, detail="audit program not found")
            if program.product_line_code is not None:
                check_product_line_access(program.product_line_code, scope)
                if req.product_line_code != program.product_line_code:
                    raise ValueError("审核计划必须在所属方案的产品线创建")
            if req.audit_category == "internal" and req.lead_auditor is not None:
                candidate = AuditPlan(
                    program_id=program.program_id, factory_id=factory_id, product_line_code=req.product_line_code,
                    audit_scope=req.audit_scope, checklist=req.checklist or [], team_members=req.team_members or [],
                )
                await internal_audit_planning_service.validate_auditor(db, candidate, req.lead_auditor)
            plan = await audit_service.create_audit_plan(
                db,
                program_id=req.program_id,
                audit_scope=req.audit_scope,
                audit_criteria=req.audit_criteria,
                planned_date=req.planned_date,
                lead_auditor=req.lead_auditor,
                team_members=req.team_members,
                checklist=req.checklist,
                user_id=scope.user.user_id,
                product_line_code=req.product_line_code,
                factory_id=factory_id,
                audit_category=req.audit_category,
            )
        await validate_factory_invariant(plan, db)
        return schemas.audit.AuditPlanResponse.model_validate(plan)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{audit_id}", response_model=schemas.audit.AuditPlanResponse)
async def get_audit_plan(
    audit_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    return schemas.audit.AuditPlanResponse.model_validate(plan)


@router.put("/{audit_id}", response_model=schemas.audit.AuditPlanResponse)
async def update_audit_plan(
    audit_id: uuid.UUID,
    req: schemas.audit.AuditPlanUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.EDIT)
    try:
        if plan.audit_category == "internal":
            await internal_audit_service.lock_plan(db, plan)
            check_product_line_access(plan.product_line_code, scope)
            internal_audit_service.require_editable(plan)
            if plan.status != "planned" and any(
                value is not None and value != getattr(plan, field)
                for field, value in (
                    ("audit_criteria", req.audit_criteria), ("audit_scope", req.audit_scope),
                    ("planned_date", req.planned_date), ("product_line_code", req.product_line_code),
                )
            ):
                raise ValueError("已开始的审核须通过批准修订改变准则或范围")
            if req.checklist is not None:
                await internal_audit_service.validate_checklist(db, plan, req.checklist)
            if (req.lead_auditor is not None or req.team_members is not None or req.audit_scope is not None) and (
                req.lead_auditor or plan.lead_auditor
            ):
                await internal_audit_planning_service.validate_auditor(
                    db, plan, req.lead_auditor or plan.lead_auditor, req.audit_scope, req.team_members,
                )
        if req.product_line_code is not None and req.product_line_code != plan.product_line_code:
            check_product_line_access(req.product_line_code, scope)
            destination = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
            if destination != plan.factory_id:
                raise ValueError("审核计划的产品线必须属于原工厂")
        if plan.audit_category == "customer":
            plan = await customer_audit_service.update_customer_audit(
                db,
                plan,
                user_id=scope.user.user_id,
                customer_name=req.customer_name,
                customer_type=req.customer_type,
                audit_mode=req.audit_mode,
                audit_scope=req.audit_scope,
                audit_criteria=req.audit_criteria,
                planned_date=req.planned_date,
                actual_date=req.actual_date,
                lead_auditor=req.lead_auditor,
                team_members=req.team_members,
                checklist=req.checklist,
                product_line_code=req.product_line_code,
            )
        else:
            plan = await audit_service.update_audit_plan(
                db,
                plan=plan,
                audit_scope=req.audit_scope,
                audit_criteria=req.audit_criteria,
                planned_date=req.planned_date,
                actual_date=req.actual_date,
                lead_auditor=req.lead_auditor,
                team_members=req.team_members,
                checklist=req.checklist,
                user_id=scope.user.user_id,
                product_line_code=req.product_line_code,
            )
        return schemas.audit.AuditPlanResponse.model_validate(plan)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{audit_id}")
async def delete_audit_plan(
    audit_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.EDIT)
    try:
        if plan.audit_category == "internal":
            await internal_audit_service.lock_plan(db, plan)
            check_product_line_access(plan.product_line_code, scope)
            retained = (plan.internal_audit_data or {}).keys()
            if plan.status != "planned" or {"program_revision_id", "parent_audit_id"}.intersection(retained):
                raise ValueError("只能删除尚未执行且未关联复审或追加任务的计划")
        await audit_service.delete_audit_plan(db, plan, scope.user.user_id)
        return {"message": "audit plan deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{audit_id}/start", response_model=schemas.audit.AuditPlanResponse)
async def start_audit_plan(
    audit_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.CREATE)
    try:
        if plan.audit_category == "internal":
            await internal_audit_service.lock_plan(db, plan)
            check_product_line_access(plan.product_line_code, scope)
            if plan.status not in {"planned", "suspended"}:
                raise ValueError("仅计划中或已暂停的审核可开始")
            await internal_audit_planning_service.validate_auditor(db, plan, plan.lead_auditor)
            if plan.actual_date is None:
                plan.actual_date = date.today()
            await internal_audit_service.change_status(
                db, plan, "in_progress", scope.user.user_id, {"actual_date": plan.actual_date.isoformat()},
            )
        else:
            plan = await audit_service.start_audit_plan(db, plan, scope.user.user_id)
        return schemas.audit.AuditPlanResponse.model_validate(plan)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{audit_id}/complete", response_model=schemas.audit.AuditPlanResponse)
async def complete_audit_plan(
    audit_id: uuid.UUID,
    req: internal_audit.CompleteAuditRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.APPROVE)
    try:
        if plan.audit_category == "customer":
            plan = await customer_audit_service.complete_customer_audit(db, plan, scope.user.user_id)
        elif plan.audit_category == "internal":
            plan = await internal_audit_service.complete_plan(
                db, plan, req.report_version if req else None, scope.user.user_id,
            )
        else:
            plan = await audit_service.complete_audit_plan(db, plan, scope.user.user_id)
        return schemas.audit.AuditPlanResponse.model_validate(plan)
    except PermissionError as error:
        raise HTTPException(403, "当前无权完成此审核") from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{audit_id}/cancel", response_model=schemas.audit.AuditPlanResponse)
async def cancel_audit_plan(
    audit_id: uuid.UUID,
    req: schemas.audit.CustomerAuditCancellationRequest | internal_audit.InternalScheduleChangeRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.CREATE)
    try:
        if plan.audit_category == "customer":
            if req is not None and not isinstance(req, schemas.audit.CustomerAuditCancellationRequest):
                raise ValueError("取消客户审核须记录客户通知依据")
            plan = await customer_audit_service.lock_customer_plan(db, plan)
            if plan.status not in {"planned", "in_progress"} or (plan.status == "in_progress" and req is None):
                raise ValueError("已开始的客户审核须凭客户通知取消并保留历史")
            if req is not None:
                cancellation = req.model_dump(mode="json")
                plan.customer_audit_data = {**(plan.customer_audit_data or {}), "cancellation": cancellation}
            previous = plan.status
            plan.status = "cancelled"
            db.add(AuditLog(
                table_name="audit_plans", record_id=plan.audit_id, action="TRANSITION",
                changed_fields={"status": {"before": previous, "after": "cancelled"}},
                operated_by=scope.user.user_id, factory_id=plan.factory_id,
            ))
            await db.commit()
            await db.refresh(plan)
        elif plan.audit_category == "internal":
            await require_audit_access(db, scope, plan.audit_category, PermissionLevel.APPROVE)
            await internal_audit_service.lock_plan(db, plan)
            check_product_line_access(plan.product_line_code, scope)
            if plan.status != "planned" or req is None or not req.reason.strip():
                raise ValueError("仅计划中的内部审核可凭批准原因取消")
            await internal_audit_service.change_status(db, plan, "cancelled", scope.user.user_id, {"reason": req.reason})
        else:
            plan = await audit_service.cancel_audit_plan(db, plan, scope.user.user_id)
        return schemas.audit.AuditPlanResponse.model_validate(plan)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{audit_id}/suspend")
async def suspend_internal_audit(
    audit_id: uuid.UUID, req: internal_audit.InternalScheduleChangeRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.APPROVE)
    try:
        await internal_audit_service.lock_plan(db, plan)
        if plan.status != "in_progress" or not req.follow_up_date or not req.reason.strip():
            raise ValueError("暂停执行中的内部审核须记录原因和后续日期")
        suspension = req.model_dump(mode="json", exclude_none=True)
        plan.internal_audit_data = dict(plan.internal_audit_data or {}) | {"suspension": suspension}
        await internal_audit_service.change_status(db, plan, "suspended", scope.user.user_id, suspension)
        return {"status": plan.status, **suspension}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/{audit_id}/customer-confirm", response_model=schemas.audit.AuditPlanResponse)
async def confirm_customer_audit(
    audit_id: uuid.UUID,
    req: schemas.audit.CustomerConfirmationRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.EDIT)
    if plan.audit_category != "customer":
        raise HTTPException(status_code=400, detail="not a customer audit")

    try:
        plan = await customer_audit_evidence_service.record_plan_confirmation(db, plan, req, scope.user.user_id)
    except ValueError as error:
        await db.rollback()
        raise HTTPException(400, str(error)) from error
    return schemas.audit.AuditPlanResponse.model_validate(plan)


@router.get("/{audit_id}/findings", response_model=schemas.audit.AuditFindingListResponse)
async def get_plan_findings(
    audit_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = Query(None),
    stage: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    items, total = await audit_service.list_audit_findings(
        db, page, page_size, audit_id=audit_id, status=status, factory_id=plan.factory_id,
        finding_stage=stage if plan.audit_category == "customer" else None,
    )
    findings = [schemas.audit.AuditFindingResponse.model_validate(f) for f in items]
    if plan.audit_category == "customer" and stage:
        for finding in findings:
            if finding.assignee_id is None and "owner" not in finding.missing_requirements:
                # Legacy findings were tracked by their record owner before explicit assignments.
                finding.assignee_id = finding.created_by
    return schemas.audit.AuditFindingListResponse(
        items=findings,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{audit_id}/reports")
async def audit_reports(audit_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    rows = internal_audit_service.reports(plan) if plan.audit_category == "internal" else (plan.customer_audit_data or {}).get("reports", [])
    return {"items": rows, "current_version": rows[-1]["version"] if rows else None}


@router.get("/{audit_id}/participants")
async def internal_audit_participants(
    audit_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.VIEW)
    return await internal_audit_service.list_participants(db, plan)


@router.post("/{audit_id}/reports")
async def register_audit_report(
    audit_id: uuid.UUID, request: schemas.audit.CustomerAuditReportRequest | internal_audit.InternalReportRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.CREATE)
    try:
        if plan.audit_category == "internal" and isinstance(request, internal_audit.InternalReportRequest):
            return await internal_audit_service.add_report(db, plan, request, scope.user.user_id)
        if plan.audit_category == "customer" and isinstance(request, schemas.audit.CustomerAuditReportRequest):
            return await customer_audit_evidence_service.add_report(db, plan, request, scope.user.user_id)
        raise ValueError("报告字段与审核类型不匹配")
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{audit_id}/reports/{version}/publish")
async def publish_internal_report(
    audit_id: uuid.UUID, version: int, request: internal_audit.PublishReportRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    if plan.audit_category != "internal":
        raise HTTPException(404, "内部审核不存在")
    await require_audit_access(db, scope, "internal", PermissionLevel.CREATE)
    try:
        return await internal_audit_service.publish_report(db, plan, version, request, scope.user.user_id)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{audit_id}/revisions")
async def audit_revisions(audit_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.VIEW)
    data = plan.internal_audit_data if plan.audit_category == "internal" else plan.customer_audit_data
    return {"items": (data or {}).get("criteria_revisions", [])}


@router.post("/{audit_id}/revisions")
async def revise_audit_criteria(
    audit_id: uuid.UUID, request: schemas.audit.CustomerAuditRevisionRequest | internal_audit.InternalRevisionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.APPROVE)
    try:
        if plan.audit_category == "internal" and isinstance(request, internal_audit.InternalRevisionRequest):
            return await internal_audit_service.change_criteria(db, plan, request, scope.user.user_id)
        if plan.audit_category == "customer" and isinstance(request, schemas.audit.CustomerAuditRevisionRequest):
            return await customer_audit_evidence_service.record_criteria_revision(db, plan, request, scope.user.user_id)
        raise ValueError("准则修订字段与审核类型不匹配")
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{audit_id}/re-audits", response_model=schemas.audit.AuditPlanResponse)
async def register_reaudit(
    audit_id: uuid.UUID, request: internal_audit.InternalReauditRequest | schemas.audit.CustomerReauditRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await get_scoped_audit_plan(db, audit_id, scope)
    await require_audit_access(db, scope, plan.audit_category, PermissionLevel.APPROVE)
    try:
        if plan.audit_category == "internal" and isinstance(request, internal_audit.InternalReauditRequest):
            return await internal_audit_service.create_reaudit(db, plan, request, scope.user.user_id)
        if plan.audit_category == "customer" and isinstance(request, schemas.audit.CustomerReauditRequest):
            return await customer_audit_evidence_service.create_reaudit(db, plan, request, scope.user.user_id)
        raise ValueError("复审字段与审核类型不匹配")
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{audit_id}/schedule")
async def schedule_customer_audit(
    audit_id: uuid.UUID, request: schemas.audit.CustomerAuditScheduleRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    plan = await scoped_customer_audit(db, audit_id, scope, PermissionLevel.CREATE)
    try:
        return await customer_audit_evidence_service.schedule_audit(db, plan, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{audit_id}/export")
async def export_customer_audit(
    audit_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    async with report_slot(scope.user.user_id):
        # Authorize using only fixed-size identity fields before reading the JSON evidence.
        identity = (await db.execute(select(
            AuditPlan.audit_category, AuditPlan.factory_id, AuditPlan.product_line_code,
        ).where(AuditPlan.audit_id == audit_id))).one_or_none()
        if identity is None or not is_factory_visible(identity.factory_id, scope):
            raise HTTPException(404, "audit plan not found")
        check_product_line_access(identity.product_line_code, scope)
        await require_audit_access(db, scope, identity.audit_category, PermissionLevel.VIEW)
        if identity.audit_category == "internal":
            service = internal_audit_report_service
            evidence = AuditPlan.internal_audit_data
        elif identity.audit_category == "customer":
            service = customer_audit_report_service
            evidence = AuditPlan.customer_audit_data
        else:
            raise HTTPException(404, "无可导出的审核证据")
        budget = ReportBudget()
        records = await budget.fetch(db, select(
            AuditPlan.audit_id, AuditPlan.factory_id, AuditPlan.product_line_code, AuditPlan.plan_no,
            AuditPlan.audit_scope, AuditPlan.audit_criteria, AuditPlan.status, AuditPlan.program_id,
            AuditPlan.customer_name, AuditPlan.actual_date, AuditPlan.planned_date, evidence,
        ).where(
            AuditPlan.audit_id == audit_id, AuditPlan.factory_id == identity.factory_id,
            AuditPlan.product_line_code.is_not_distinct_from(identity.product_line_code),
            AuditPlan.audit_category == identity.audit_category,
        ), json_paths=service.PLAN_PATHS)
        if not records:
            raise HTTPException(404, "audit plan not found")
        plan = records[0]
        try:
            report = await service.build_report(db, plan, budget)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return excel_response(report, f"{plan.plan_no}.xlsx")
