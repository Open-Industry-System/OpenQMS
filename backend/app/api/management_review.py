import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import check_factory_access, check_product_line_access, resolve_create_factory_id, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission, require_edit
from app.core.tenant import tenant_schema
from app.database import get_db
from app.models.management_review import ManagementReview
from app.models.product_line import ProductLine
from app.services import management_review_input_service as input_service
from app.services import management_review_export_service as export_service
from app.services import management_review_report_service as report_service
from app.services import management_review_service
from app.services.report_budget import ReportBudget, report_slot
from app.utils.excel import excel_response

router = APIRouter(prefix="/api/management-reviews", tags=["management-reviews"])


def _check_factory_access(entity, scope: RequestScope):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="review not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="review not found")
    if getattr(entity, "product_line_code", None):
        check_product_line_access(entity.product_line_code, scope)
    elif isinstance(entity, ManagementReview):
        codes = input_service.saved_scope(entity)
        allowed = scope.pl_scope.allowed_codes
        if allowed is not None and (not codes or not set(codes).issubset(allowed)):
            raise HTTPException(403, "无权访问评审包含的产品线")


async def _scoped_review(db, scope, review_id, minimum):
    if await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db) < minimum:
        raise HTTPException(403, "没有管理评审对应权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(404, "评审不存在")
    _check_factory_access(review, scope)
    return review


async def _check_lines(db, scope, factory_id, codes):
    for code in codes:
        check_product_line_access(code, scope)
    matching = await db.scalars(select(ProductLine.code).where(
        ProductLine.code.in_(codes), ProductLine.factory_id == factory_id, ProductLine.is_active.is_(True),
    ))
    if set(matching) != set(codes):
        raise HTTPException(403, "所选产品线必须属于当前评审工厂")


@router.get("/schedule")
async def review_schedule(
    year: int = Query(ge=1900, le=9998), as_of: date | None = None, product_line_code: str | None = None,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "没有管理评审查看权限")
    if product_line_code:
        check_product_line_access(product_line_code, scope)
    cutoff = as_of or date.today()
    year_start, year_end = date(year, 1, 1), date(year, 12, 31)
    line_query = select(ProductLine).where(ProductLine.is_active.is_(True))
    factories = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    if factories is not None:
        line_query = line_query.where(ProductLine.factory_id.in_(factories))
    allowed = [product_line_code] if product_line_code else scope.pl_scope.allowed_codes
    if allowed is not None:
        line_query = line_query.where(ProductLine.code.in_(allowed))
    items = []
    for line in await db.scalars(line_query.order_by(ProductLine.code)):
        rows = await db.scalars(select(ManagementReview).where(
            ManagementReview.factory_id == line.factory_id, ManagementReview.product_line_code == line.code,
            ManagementReview.review_date.between(year_start, year_end),
        ).order_by(ManagementReview.review_date, ManagementReview.review_id))
        completed = []
        scheduled = []
        for row in rows:
            scheduled.append(row.review_date)
            if row.status == "closed" and row.report_status == "final" and row.actual_date and row.actual_date <= cutoff:
                completed.append(row.review_id)
        items.append({
            "product_line_code": line.code, "factory_id": line.factory_id, "annual_requirement_met": bool(completed),
            "completed_review_ids": completed,
            "state": "complete" if completed else "overdue" if min(scheduled, default=year_end) < cutoff else "due",
            "scheduled_for": min(scheduled, default=None),
        })
    return {"year": year, "as_of": cutoff, "items": items}


@router.get("/people")
async def list_eligible_review_people(
    product_line_code: str | None = None,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db) < PermissionLevel.CREATE:
        raise HTTPException(403, "没有准备管理评审的权限")
    factory_id = await resolve_create_factory_id(db, scope, product_line_code=product_line_code)
    check_factory_access(factory_id, scope)
    await _check_lines(db, scope, factory_id, [product_line_code] if product_line_code else [])
    candidate = ManagementReview(factory_id=factory_id, product_line_code=product_line_code)
    lines = await input_service.actual_scope(db, candidate, scope.pl_scope.allowed_codes)
    return await input_service.eligible_people(db, candidate, lines)


@router.get("", response_model=schemas.management_review.ManagementReviewListResponse)
async def list_reviews(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    product_line_code: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 VIEW 权限")

    allowed_pls = scope.pl_scope.allowed_codes
    if product_line_code:
        check_product_line_access(product_line_code, scope)
    if allowed_pls is not None and not allowed_pls:
        return schemas.management_review.ManagementReviewListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    items, total = await management_review_service.list_reviews(
        db, page, page_size, status, product_line_code,
        allowed_product_line_codes=allowed_pls,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        shared_only=level < PermissionLevel.CREATE,
    )
    return schemas.management_review.ManagementReviewListResponse(
        items=[_review_response(r, level) for r in items],
        total=total, page=page, page_size=page_size,
    )


@router.post("", response_model=schemas.management_review.ManagementReviewResponse)
async def create_review(
    req: schemas.management_review.ManagementReviewCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        if req.factory_id is not None and req.factory_id != factory_id:
            raise HTTPException(403, "请求的工厂与授权评审工厂不一致")
        await _check_lines(db, scope, factory_id, [req.product_line_code] if req.product_line_code else req.product_line_codes or [])
        workflow = req.model_dump(mode="json", exclude_none=True, include={
            "period_start", "period_end", "as_of", "product_line_codes",
        })
        if not req.product_line_code and req.product_line_codes is None:
            candidate = ManagementReview(factory_id=factory_id)
            workflow["product_line_codes"] = await input_service.actual_scope(db, candidate, scope.pl_scope.allowed_codes)
            if not workflow["product_line_codes"]:
                raise HTTPException(403, "当前工厂没有可用于评审的授权产品线")
        review = await management_review_service.create_review(
            db,
            title=req.title,
            review_date=req.review_date,
            product_line_code=req.product_line_code,
            location=req.location,
            chair_person_id=req.chair_person_id,
            participants=req.participants,
            user_id=scope.user.user_id,
            factory_id=factory_id,
            workflow_data=workflow,
        )
        await validate_factory_invariant(review, db)
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _review_response(review, level):
    result = schemas.management_review.ManagementReviewResponse.model_validate(review)
    if level < PermissionLevel.CREATE:
        result = result.model_copy(update=dict.fromkeys((
            "participants", "meeting_minutes", "data_package", "manual_inputs", "generated_report", "attachments",
        )))
    return result


@router.get("/{review_id}", response_model=schemas.management_review.ManagementReviewResponse)
async def get_review(
    review_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 VIEW 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    if level < PermissionLevel.CREATE and (review.status != "closed" or review.report_status != "final"):
        if not any(row.responsible_id == scope.user.user_id for row in await management_review_service.list_outputs(db, review_id)):
            raise HTTPException(404, "评审尚未共享")
    return _review_response(review, level)


@router.get("/{review_id}/input-snapshots")
async def list_input_snapshots(
    review_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    return {"items": input_service.snapshots(review)}


@router.get("/{review_id}/participants")
async def list_review_participants(
    review_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    lines = await input_service.actual_scope(db, review, scope.pl_scope.allowed_codes)
    return await input_service.eligible_people(db, review, lines)


@router.get("/{review_id}/input-snapshots/{snapshot_id}")
async def get_input_snapshot(
    review_id: uuid.UUID, snapshot_id: str,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    snapshot = next((row for row in input_service.snapshots(review) if row["snapshot_id"] == snapshot_id), None)
    if snapshot is None:
        raise HTTPException(404, "评审材料版本不存在")
    return snapshot


@router.get("/{review_id}/input-checklist")
async def review_input_checklist(
    review_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    return {"items": input_service.checklist(review)}


@router.put("/{review_id}/input-checklist/{key}")
async def record_input_applicability(
    review_id: uuid.UUID, key: str, req: schemas.management_review.InputDispositionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.APPROVE)
    await management_review_service.lock_review(db, review)
    if key not in input_service.TOPICS:
        raise HTTPException(404, "评审输入项目不存在")
    if review.report_status == "final" or review.status == "closed":
        raise HTTPException(409, "已签发的评审须通过修订保存新输入")
    if req.state == "not_applicable" and not (req.reason or "").strip():
        raise HTTPException(400, "须记录判定不适用的原因")
    result = {"key": key, "state": req.state, "reason": req.reason, "decided_by": str(scope.user.user_id)}
    data = dict(review.workflow_data or {})
    previous = data.get("input_dispositions", {})
    review.workflow_data = data | {"input_dispositions": previous | {key: result}}
    input_service.record_input_event(db, review, scope.user.user_id, "INPUT_APPLICABILITY", result)
    await db.commit()
    return result


@router.get("/{review_id}/input-conflicts/{key}")
async def get_input_conflict(
    review_id: uuid.UUID, key: str, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    conflict = (review.workflow_data or {}).get("input_conflicts", {}).get(key)
    if conflict is None:
        raise HTTPException(404, "评审输入没有来源冲突")
    return conflict


@router.post("/{review_id}/input-conflicts/{key}/resolve")
async def resolve_input_conflict(
    review_id: uuid.UUID, key: str, req: schemas.management_review.InputConflictResolutionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.APPROVE)
    await management_review_service.lock_review(db, review)
    if review.report_status == "final" or review.status == "closed":
        raise HTTPException(409, "已签发的评审须先登记修订原因")
    data = dict(review.workflow_data or {})
    conflicts = data.get("input_conflicts", {})
    conflict = conflicts.get(key)
    if conflict is None:
        raise HTTPException(404, "评审输入没有来源冲突")
    if conflict["state"] != "unresolved" or not req.reason.strip():
        raise HTTPException(400, "处理来源冲突时须记录采信理由")
    resolved = conflict | req.model_dump() | {"resolved_by": str(scope.user.user_id), "state": "resolved"}
    review.workflow_data = data | {"input_conflicts": conflicts | {key: resolved}}
    input_service.record_input_event(db, review, scope.user.user_id, "INPUT_CONFLICT_RESOLVE", {"key": key, **resolved})
    await db.commit()
    return resolved


@router.get("/{review_id}/additional-review-assessments")
async def list_additional_review_assessments(
    review_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.CREATE)
    return {"items": (review.workflow_data or {}).get("risk_assessments", [])}


@router.post("/{review_id}/additional-review-assessments")
async def record_additional_review_assessment(
    review_id: uuid.UUID, req: schemas.management_review.ReviewRiskAssessmentRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    review = await _scoped_review(db, scope, review_id, PermissionLevel.APPROVE)
    await management_review_service.lock_review(db, review)
    try:
        if (req.decision == "schedule") != bool(req.scheduled_for) or not req.reason.strip():
            raise ValueError("须说明加审决定，加审时登记计划日期")
        line_codes = await input_service.actual_scope(db, review, scope.pl_scope.allowed_codes)
        await input_service.find_assessment_source(db, review, req, line_codes)
        await input_service.check_person(db, review.factory_id, line_codes, req.owner_id)
        data = dict(review.workflow_data or {})
        existing = data.get("risk_assessments", [])
        payload = req.model_dump(mode="json")
        for row in existing:
            if row["risk_id"] == payload["risk_id"] and row["source_type"] == payload["source_type"]:
                if all(row[key] == value for key, value in payload.items()):
                    return row
                raise HTTPException(409, "该来源已有加审决定")
        result = payload | {"assessment_id": str(uuid.uuid4()), "approved_by": str(scope.user.user_id)}
        review.workflow_data = data | {"risk_assessments": [*existing, result]}
        input_service.record_input_event(db, review, scope.user.user_id, "ADDITIONAL_REVIEW_ASSESSMENT", result)
        await db.commit()
        return result
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.put("/{review_id}", response_model=schemas.management_review.ManagementReviewResponse)
async def update_review(
    review_id: uuid.UUID,
    req: schemas.management_review.ManagementReviewUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    require_edit(level)
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        fields = req.model_dump(exclude_unset=True)
        await _check_lines(db, scope, review.factory_id, [req.product_line_code] if req.product_line_code else req.product_line_codes or [])
        review = await management_review_service.update_review(
            db, review, user_id=scope.user.user_id, **fields,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{review_id}")
async def delete_review(
    review_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 ADMIN 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        await management_review_service.delete_review(db, review, scope.user.user_id)
        return {"message": "review deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/collect-data", response_model=schemas.management_review.ManagementReviewResponse)
async def collect_data(
    review_id: uuid.UUID,
    req: schemas.management_review.CollectDataRequest | None = None,
    period_from: date | None = None,
    as_of: date | AwareDatetime | None = None,
    period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.collect_data(
            db, review, scope.user.user_id, period_from=req.period_start if req and req.period_start else period_from,
            as_of=req.as_of if req and req.as_of else as_of, period=period,
            period_end=req.period_end if req else None, reason=req.reason if req else None,
            allowed_codes=scope.pl_scope.allowed_codes,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/refresh-data", response_model=schemas.management_review.ManagementReviewResponse)
async def refresh_data(
    review_id: uuid.UUID,
    req: schemas.management_review.CollectDataRequest | None = None,
    period_from: date | None = None,
    as_of: date | AwareDatetime | None = None,
    period: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.refresh_data(
            db, review, scope.user.user_id, period_from=req.period_start if req and req.period_start else period_from,
            as_of=req.as_of if req and req.as_of else as_of, period=period,
            period_end=req.period_end if req else None, reason=req.reason if req else None,
            allowed_codes=scope.pl_scope.allowed_codes,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/back-to-draft", response_model=schemas.management_review.ManagementReviewResponse)
async def back_to_draft(
    review_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.back_to_draft(db, review, scope.user.user_id)
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/start-review", response_model=schemas.management_review.ManagementReviewResponse)
async def start_review(
    review_id: uuid.UUID,
    req: schemas.management_review.StartReviewRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.start_review(
            db, review, scope.user.user_id, snapshot_id=req.snapshot_id if req else None,
            participants=req.participants if req else None,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/close", response_model=schemas.management_review.ManagementReviewResponse)
async def close_review(
    review_id: uuid.UUID,
    req: schemas.management_review.CloseReviewRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 APPROVE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.close_review(
            db, review, scope.user.user_id, report_version=req.report_version if req else None,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/reopen", response_model=schemas.management_review.ManagementReviewResponse)
async def reopen_review(
    review_id: uuid.UUID,
    req: schemas.management_review.ReopenReviewRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 APPROVE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await management_review_service.reopen_review(
            db, review, scope.user.user_id, reason=req.reason, base_version=req.base_version,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{review_id}/outputs", response_model=list[schemas.management_review.ReviewOutputResponse])
async def list_outputs(
    review_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 VIEW 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    outputs = await management_review_service.list_outputs(db, review_id)
    if level < PermissionLevel.CREATE:
        outputs = [output for output in outputs if output.responsible_id == scope.user.user_id]
    return [schemas.management_review.ReviewOutputResponse.model_validate(o) for o in outputs]


@router.post("/{review_id}/outputs", response_model=schemas.management_review.ReviewOutputResponse)
async def create_output(
    review_id: uuid.UUID,
    req: schemas.management_review.ReviewOutputCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        output = await management_review_service.create_output(
            db, review_id,
            category=req.category,
            description=req.description,
            responsible_id=req.responsible_id,
            due_date=req.due_date,
            user_id=scope.user.user_id,
            source_ids=req.source_ids, priority=req.priority, verification_method=req.verification_method,
        )
        return schemas.management_review.ReviewOutputResponse.model_validate(output)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/{review_id}/outputs/{output_id}", response_model=schemas.management_review.ReviewOutputResponse)
async def update_output(
    review_id: uuid.UUID,
    output_id: uuid.UUID,
    req: schemas.management_review.ReviewOutputUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 management_review 模块访问权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    outputs = await management_review_service.list_outputs(db, review_id)
    output = next((o for o in outputs if o.output_id == output_id), None)
    if output is None:
        raise HTTPException(status_code=404, detail="output not found")
    try:
        fields = req.model_dump(exclude_unset=True)
        if level < PermissionLevel.EDIT and (
            output.responsible_id != scope.user.user_id
            or set(fields) - {"status", "completion_notes", "implementation_evidence"}
            or review.report_status != "final"
        ):
            raise HTTPException(403, "只可更新分派给本人的已发布行动进度")
        output = await management_review_service.update_output(
            db, output,
            user_id=scope.user.user_id,
            **fields,
        )
        return schemas.management_review.ReviewOutputResponse.model_validate(output)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{review_id}/outputs/{output_id}")
async def delete_output(
    review_id: uuid.UUID,
    output_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 ADMIN 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    outputs = await management_review_service.list_outputs(db, review_id)
    output = next((o for o in outputs if o.output_id == output_id), None)
    if output is None:
        raise HTTPException(status_code=404, detail="output not found")
    try:
        await management_review_service.delete_output(db, output, scope.user.user_id)
        return {"message": "output deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/outputs/{output_id}/verify", response_model=schemas.management_review.ReviewOutputResponse)
async def verify_output(
    review_id: uuid.UUID,
    output_id: uuid.UUID,
    req: schemas.management_review.ReviewOutputVerify,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 APPROVE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    outputs = await management_review_service.list_outputs(db, review_id)
    output = next((o for o in outputs if o.output_id == output_id), None)
    if output is None:
        raise HTTPException(status_code=404, detail="output not found")
    try:
        output = await management_review_service.verify_output(
            db, output,
            verification_notes=req.verification_notes,
            user_id=scope.user.user_id,
            outcome=req.outcome, evidence=req.evidence,
        )
        return schemas.management_review.ReviewOutputResponse.model_validate(output)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Report endpoints

@router.post("/{review_id}/report/generate", response_model=schemas.management_review.ReportGenerateResponse)
async def generate_report(
    review_id: uuid.UUID,
    req: schemas.management_review.ReportGenerateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        report_llm_timeout = getattr(request.app.state, "report_llm_timeout", None)
        content = await report_service.generate_report(
            db, review, scope.user,
            use_llm=req.use_llm,
            report_llm_timeout=report_llm_timeout,
            tenant_schema=tenant_schema(request),
        )
        # NO db.commit() here — generate_report commits internally (service L264)
        return schemas.management_review.ReportGenerateResponse(
            report_status=review.report_status,
            generated_report=schemas.management_review.ReportContent.model_validate(content),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/report/save-draft", response_model=schemas.management_review.ReportGenerateResponse)
async def save_report_draft(
    review_id: uuid.UUID,
    req: schemas.management_review.ReportSaveDraftRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 CREATE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        content = await report_service.save_report_draft(
            db, review, req.generated_report.model_dump(exclude_none=True), scope.user,
        )
        return schemas.management_review.ReportGenerateResponse(
            report_status=review.report_status,
            generated_report=schemas.management_review.ReportContent.model_validate(content),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/report/finalize", response_model=schemas.management_review.ReportVersionResponse)
async def finalize_report(
    review_id: uuid.UUID,
    req: schemas.management_review.SignoffRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 APPROVE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        snapshot = await report_service.finalize_report(db, review, scope.user, signoff=req, enforce=True)
        return schemas.management_review.ReportVersionResponse.model_validate(snapshot)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{review_id}/report/reopen", response_model=schemas.management_review.ManagementReviewResponse)
async def reopen_report(
    review_id: uuid.UUID,
    req: schemas.management_review.ReopenReviewRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 management_review 模块的 APPROVE 权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    try:
        review = await report_service.reopen_report_to_draft(
            db, review, scope.user, reason=req.reason, base_version=req.base_version, affected_scope=req.affected_scope,
        )
        return schemas.management_review.ManagementReviewResponse.model_validate(review)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{review_id}/report/versions", response_model=list[schemas.management_review.ReportVersionResponse])
async def list_report_versions(
    review_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="没有查阅评审完整报告的权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    versions = await report_service.list_report_versions(db, review_id)
    return [schemas.management_review.ReportVersionResponse.model_validate(v) for v in versions]


@router.get("/{review_id}/report/versions/{report_id}", response_model=schemas.management_review.ReportVersionResponse)
async def get_report_version(
    review_id: uuid.UUID,
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="没有查阅评审完整报告的权限")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    version = await report_service.get_report_version(db, report_id)
    if version is None or version.review_id != review_id:
        raise HTTPException(status_code=404, detail="report version not found")
    return schemas.management_review.ReportVersionResponse.model_validate(version)


@router.get("/{review_id}/report/export", response_model=schemas.management_review.ReportExportResponse)
async def export_report(
    review_id: uuid.UUID,
    format: Literal["markdown", "xlsx"] = "markdown",
    version_no: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MANAGEMENT_REVIEW, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="没有导出评审完整报告的权限")
    if format == "xlsx":
        async with report_slot(scope.user.user_id):
            budget = ReportBudget()
            review = await export_service.review_scope(db, review_id, budget)
            if review is None:
                raise HTTPException(404, "review not found")
            _check_factory_access(review, scope)
            version = await export_service.signed_version(db, review_id, version_no, budget)
            if version is None:
                raise HTTPException(404, "指定的正式签发版本不存在")
            try:
                content = await export_service.build_workbook(version)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            return excel_response(content, f"{review.doc_no}-V{version.version_no}.xlsx")
    review = await management_review_service.get_review(db, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    _check_factory_access(review, scope)
    version = await report_service.get_signed_report(db, review_id, version_no)
    if version is None:
        raise HTTPException(404, "指定的正式签发版本不存在")
    markdown = report_service.export_report_markdown(version.content)
    return schemas.management_review.ReportExportResponse(markdown=markdown)
