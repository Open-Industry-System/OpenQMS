import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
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
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.schemas import internal_audit
from app.services import audit_service, internal_audit_planning_service, internal_audit_service

router = APIRouter(prefix="/api/audit-programs", tags=["audit-programs"])


def _check_program_access(program: AuditProgram, scope: RequestScope) -> None:
    if not is_factory_visible(program.factory_id, scope):
        raise HTTPException(status_code=404, detail="audit program not found")
    if program.product_line_code is not None or scope.pl_scope.mode == "NONE":
        check_product_line_access(program.product_line_code, scope)


async def _scoped_internal_program(db, scope, program_id, minimum):
    if await get_user_permission(scope.user, Module.AUDIT, db) < minimum:
        raise HTTPException(403, "没有对应内审权限")
    program = await audit_service.get_audit_program(db, program_id)
    if program is None or program.audit_type == "customer":
        raise HTTPException(404, "内部审核方案不存在")
    _check_program_access(program, scope)
    return program

@router.get("", response_model=schemas.audit.AuditStatsResponse)
async def get_audit_stats(
    product_line_code: str | None = Query(None),
    as_of: date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 VIEW 权限")
    if product_line_code is not None:
        check_product_line_access(product_line_code, scope)
    allowed_lines = None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or [])
    stats = await audit_service.get_audit_stats(
        db, factory_id=scope.effective_factory_id, audit_category="internal",
        product_line_code=product_line_code,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=allowed_lines,
    )
    fields = audit_service._audit_scope_conditions(
        AuditPlan, scope.effective_factory_id, scope.factory_scope.accessible_factory_ids,
    )
    if product_line_code is not None:
        fields.append(AuditPlan.product_line_code == product_line_code)
    elif allowed_lines is not None:
        fields.append(AuditPlan.product_line_code.in_(allowed_lines))
    stats.update(await internal_audit_service.evidence_snapshot(db, fields, as_of or date.today()))
    return schemas.audit.AuditStatsResponse(**stats)


@router.get("/list", response_model=schemas.audit.AuditProgramListResponse)
async def list_audit_programs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    year: int | None = Query(None),
    audit_type: str | None = Query(None),
    status: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 VIEW 权限")
    items, total = await audit_service.list_audit_programs(
        db, page, page_size, year, audit_type, status,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
    )
    return schemas.audit.AuditProgramListResponse(
        items=[schemas.audit.AuditProgramResponse.model_validate(p) for p in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=schemas.audit.AuditProgramResponse)
async def create_audit_program(
    req: schemas.audit.AuditProgramCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 CREATE 权限")
    try:
        if req.product_line_code is not None or scope.pl_scope.mode == "NONE":
            check_product_line_access(req.product_line_code, scope)
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建审核计划方案")
        if req.factory_id is not None and req.factory_id != factory_id:
            raise HTTPException(status_code=403, detail="审核计划方案工厂与当前范围不一致")
        data = None
        if req.audit_type != "customer":
            if req.owner_id:
                await internal_audit_service.scoped_participant(
                    db, AuditProgram(factory_id=factory_id, product_line_code=req.product_line_code), req.owner_id,
                )
            data = req.model_dump(mode="json", exclude_none=True, include={
                "owner_id", "process_codes", "priority", "frequency_basis", "organizational_responsibilities",
            })
            data["applicable_assessments"] = (
                ["software_development_capability"]
                if req.audit_type == "system" and "embedded_software_development" in req.organizational_responsibilities
                else []
            )
        program = await audit_service.create_audit_program(
            db,
            program_year=req.program_year,
            audit_type=req.audit_type,
            scope=req.scope,
            criteria=req.criteria,
            user_id=scope.user.user_id,
            factory_id=factory_id,
            product_line_code=req.product_line_code,
            internal_audit_data=data,
        )
        await validate_factory_invariant(program, db)
        return schemas.audit.AuditProgramResponse.model_validate(program)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{program_id}", response_model=schemas.audit.AuditProgramResponse)
async def get_audit_program(
    program_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 VIEW 权限")
    program = await audit_service.get_audit_program(db, program_id)
    if program is None:
        raise HTTPException(status_code=404, detail="audit program not found")
    _check_program_access(program, scope)
    return schemas.audit.AuditProgramResponse.model_validate(program)


@router.put("/{program_id}", response_model=schemas.audit.AuditProgramResponse)
async def update_audit_program(
    program_id: uuid.UUID,
    req: schemas.audit.AuditProgramUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 CREATE 权限")
    program = await audit_service.get_audit_program(db, program_id)
    if program is None:
        raise HTTPException(status_code=404, detail="audit program not found")
    _check_program_access(program, scope)
    try:
        program = await audit_service.update_audit_program(
            db,
            program=program,
            program_year=req.program_year,
            audit_type=req.audit_type,
            scope=req.scope,
            criteria=req.criteria,
            status=req.status,
            user_id=scope.user.user_id,
        )
        return schemas.audit.AuditProgramResponse.model_validate(program)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{program_id}/revisions")
async def internal_program_revisions(
    program_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    program = await _scoped_internal_program(db, scope, program_id, PermissionLevel.VIEW)
    return {"items": (program.internal_audit_data or {}).get("revisions", [])}


@router.post("/{program_id}/revisions")
async def approve_internal_program_revision(
    program_id: uuid.UUID, request: internal_audit.ProgramRevisionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    program = await _scoped_internal_program(db, scope, program_id, PermissionLevel.APPROVE)
    try:
        return await internal_audit_planning_service.save_program_revision(db, program, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/{program_id}/shift-rules")
async def approve_internal_program_shift_rule(
    program_id: uuid.UUID, request: internal_audit.ShiftRuleRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    program = await _scoped_internal_program(db, scope, program_id, PermissionLevel.APPROVE)
    try:
        return await internal_audit_planning_service.approve_shift_rule(db, program, request, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{program_id}/coverage")
async def get_internal_program_coverage(
    program_id: uuid.UUID, cycle_start_year: int, cycle_end_year: int,
    process_code: list[str] = Query(min_length=1), product_line_code: str | None = Query(None),
    as_of: date | None = Query(None), policy_version: str | None = Query(None),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    program = await _scoped_internal_program(db, scope, program_id, PermissionLevel.VIEW)
    line_code = product_line_code if product_line_code is not None else program.product_line_code
    check_product_line_access(line_code, scope)
    if program.product_line_code is not None and line_code != program.product_line_code:
        raise HTTPException(400, "覆盖统计产品线必须属于审核方案")
    try:
        return await internal_audit_planning_service.cycle_coverage(
            db, program, line_code, process_code, cycle_start_year, cycle_end_year, as_of, policy_version,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.delete("/{program_id}")
async def delete_audit_program(
    program_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.AUDIT, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 CREATE 权限")
    program = await audit_service.get_audit_program(db, program_id)
    if program is None:
        raise HTTPException(status_code=404, detail="audit program not found")
    _check_program_access(program, scope)
    try:
        await audit_service.delete_audit_program(db, program, scope.user.user_id)
        return {"message": "audit program deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
