import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import check_product_line_access, is_factory_visible, resolve_create_factory_id
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.schemas import apqp as apqp_schemas
from app.services import apqp_report, apqp_service

router = APIRouter(prefix="/api/apqp-projects", tags=["apqp"])

PHASE_NAMES = {
    1: "策划与定义",
    2: "产品设计与开发",
    3: "过程设计与开发",
    4: "产品与过程确认",
    5: "量产启动与反馈",
}


def _scope_filters(scope: RequestScope) -> dict:
    return {
        "factory_id": scope.effective_factory_id,
        "accessible_factory_ids": scope.factory_scope.accessible_factory_ids,
        "allowed_product_line_codes": None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or []),
    }


async def _scoped_project(db: AsyncSession, project_id: uuid.UUID, scope: RequestScope):
    project = await apqp_service.get_project(db, project_id)
    if not project or not is_factory_visible(project.factory_id, scope):
        raise HTTPException(404, "APQP project not found")
    check_product_line_access(project.product_line_code, scope)
    return project


async def _source_permissions(db: AsyncSession, scope: RequestScope) -> tuple[bool, bool]:
    can_view_fmea = await get_user_permission(scope.user, Module.FMEA, db) >= PermissionLevel.VIEW
    can_view_ppap = await get_user_permission(scope.user, Module.PPAP, db) >= PermissionLevel.VIEW
    return can_view_fmea, can_view_ppap


def _set_review_etag(response: Response, project) -> None:
    review = apqp_service.current_review(project)
    token = (review.get("review_id") or review.get("timestamp")) if review else None
    if token and project.phase_status == "pending_approval":
        response.headers["ETag"] = f'"{token}"'


def _to_response(p, can_view_fmea: bool, can_view_ppap: bool) -> apqp_schemas.APQPProjectResponse:
    hidden_codes = []
    if not can_view_fmea:
        hidden_codes.extend(doc.document_no for doc in (p.dfmea, p.pfmea, p.control_plan) if doc)
    if not can_view_ppap and p.ppap_submission:
        hidden_codes.extend((p.ppap_submission.ppap_no, p.ppap_submission.part_no, p.ppap_submission.part_name))
    history = p.gate_history
    if hidden_codes and history:
        history = [
            entry | {"references": [ref for ref in entry["references"]
                                    if not any(code and code in str(ref) for code in hidden_codes)]}
            if "references" in entry else entry for entry in history
        ]
    return apqp_schemas.APQPProjectResponse(
        project_id=p.project_id,
        factory_id=p.factory_id,
        project_code=p.project_code,
        project_name=p.project_name,
        product_name=p.product_name,
        product_line_code=p.product_line_code,
        customer_name=p.customer_name,
        description=p.description,
        target_sop_date=p.target_sop_date,
        team_members=p.team_members,
        current_phase=p.current_phase,
        phase_name=PHASE_NAMES.get(p.current_phase, ""),
        phase_status=p.phase_status,
        project_status=p.project_status,
        phase_1_completed_at=p.phase_1_completed_at,
        phase_2_completed_at=p.phase_2_completed_at,
        phase_3_completed_at=p.phase_3_completed_at,
        phase_4_completed_at=p.phase_4_completed_at,
        phase_5_completed_at=p.phase_5_completed_at,
        gate_approved_by=p.gate_approved_by,
        gate_approved_by_name=(p.gate_approver.display_name or p.gate_approver.username) if p.gate_approver else None,
        gate_approved_at=p.gate_approved_at,
        gate_comments=p.gate_comments,
        gate_history=history,
        dfmea_id=p.dfmea_id,
        dfmea_document_no=p.dfmea.document_no if p.dfmea and can_view_fmea else None,
        pfmea_id=p.pfmea_id,
        pfmea_document_no=p.pfmea.document_no if p.pfmea and can_view_fmea else None,
        control_plan_id=p.control_plan_id,
        control_plan_document_no=p.control_plan.document_no if p.control_plan and can_view_fmea else None,
        ppap_submission_id=p.ppap_submission_id,
        ppap_submission_part_no=p.ppap_submission.part_no if p.ppap_submission and can_view_ppap else None,
        ppap_submission_part_name=p.ppap_submission.part_name if p.ppap_submission and can_view_ppap else None,
        created_by=p.created_by,
        created_by_name=(p.creator.display_name or p.creator.username) if p.creator else "",
        created_at=p.created_at,
        updated_at=p.updated_at,
        **apqp_service.plan_response_data(p),
    )


@router.get("", response_model=apqp_schemas.APQPProjectListResponse)
async def list_projects(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    project_status: str | None = Query(None),
    current_phase: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 planning 模块的 VIEW 权限")
    items, total = await apqp_service.list_projects(
        db, page, page_size, project_status, current_phase,
        **_scope_filters(scope),
    )
    source_permissions = await _source_permissions(db, scope)
    return apqp_schemas.APQPProjectListResponse(
        items=[_to_response(p, *source_permissions) for p in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/stats", response_model=apqp_schemas.APQPProjectStatsResponse)
async def get_stats(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 planning 模块的 VIEW 权限")
    return await apqp_service.get_stats(db, **_scope_filters(scope))


@router.get("/{project_id}", response_model=apqp_schemas.APQPProjectResponse)
async def get_project(
    project_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 planning 模块的 VIEW 权限")
    project = await _scoped_project(db, project_id, scope)
    _set_review_etag(response, project)
    return _to_response(project, *await _source_permissions(db, scope))


@router.get("/{project_id}/report")
async def download_report(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.PLANNING, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 planning 模块的 VIEW 权限")
    project = await _scoped_project(db, project_id, scope)
    report = await apqp_report.render_project_report(db, _to_response(project, *await _source_permissions(db, scope)))
    return Response(report, media_type="text/markdown", headers={
        "Content-Disposition": f'attachment; filename="APQP-{project_id}.md"',
    })


@router.post("", response_model=apqp_schemas.APQPProjectResponse)
async def create_project(
    req: apqp_schemas.APQPProjectCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 planning 模块的 CREATE 权限")
    try:
        check_product_line_access(req.product_line_code, scope)
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        if not is_factory_visible(factory_id, scope) or (req.factory_id and req.factory_id != factory_id):
            raise HTTPException(403, "项目工厂与当前作用域不一致")
        plan_data = req.model_dump(mode="json", include=set(apqp_schemas.ProjectPlanData.model_fields), exclude_unset=True)
        project = await apqp_service.create_project(
            db,
            project_name=req.project_name,
            product_name=req.product_name,
            product_line_code=req.product_line_code,
            user_id=scope.user.user_id,
            customer_name=req.customer_name,
            description=req.description,
            target_sop_date=req.target_sop_date,
            team_members=req.team_members,
            dfmea_id=req.dfmea_id,
            pfmea_id=req.pfmea_id,
            control_plan_id=req.control_plan_id,
            ppap_submission_id=req.ppap_submission_id,
            factory_id=factory_id,
            plan_data={"workflow_version": 1, **plan_data},
        )
        return _to_response(project, *await _source_permissions(db, scope))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/{project_id}", response_model=apqp_schemas.APQPProjectResponse)
async def update_project(
    project_id: uuid.UUID,
    req: apqp_schemas.APQPProjectUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PLANNING, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 planning 模块的 CREATE 权限")
    project = await _scoped_project(db, project_id, scope)
    if project.project_status != "active":
        raise HTTPException(400, "只能编辑进行中的项目")
    try:
        if "factory_id" in req.model_fields_set and req.factory_id != project.factory_id:
            raise HTTPException(403, "不能变更既有项目工厂")
        plan_keys = set(apqp_schemas.ProjectPlanData.model_fields)
        plan_data = req.model_dump(mode="json", include=plan_keys, exclude_unset=True)
        update_data = req.model_dump(exclude=plan_keys | {"factory_id"}, exclude_unset=True)
        project = await apqp_service.update_project(
            db, project, user_id=scope.user.user_id, plan_data=plan_data, **update_data,
        )
        return _to_response(project, *await _source_permissions(db, scope))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/{project_id}/transition", response_model=apqp_schemas.APQPProjectResponse)
async def transition_project(
    project_id: uuid.UUID,
    req: apqp_schemas.APQPGateTransitionRequest,
    response: Response,
    if_match: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    perm_level = await get_user_permission(scope.user, Module.PLANNING, db)
    if req.action in ("approve_gate", "reject_gate", "approve_gate_zero", "resolve_condition"):
        if perm_level < PermissionLevel.APPROVE:
            raise HTTPException(403, "需要经理或管理员权限")
    elif req.action in ("submit_gate",):
        if perm_level < PermissionLevel.CREATE:
            raise HTTPException(403, "需要工程师或更高权限")
    elif req.action == "cancel":
        if perm_level < PermissionLevel.ADMIN:
            raise HTTPException(403, "仅管理员可取消项目")

    project = await _scoped_project(db, project_id, scope)
    try:
        project = await apqp_service.transition_project(
            db, project, req.action, scope.user.user_id, scope.user.display_name or scope.user.username, req.comments,
            review_token=if_match, decision=req.decision, conditions=req.review_conditions,
            condition_id=req.condition_id, planning_admin=perm_level >= PermissionLevel.ADMIN,
        )
        _set_review_etag(response, project)
        return _to_response(project, *await _source_permissions(db, scope))
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as e:
        raise HTTPException(400, str(e))
