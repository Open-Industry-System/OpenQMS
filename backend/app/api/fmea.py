import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import authorize_object, check_factory_access, check_product_line_access, resolve_create_factory_id, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.core.tenant import tenant_schema
from app.database import get_db
from app.schemas.fmea import (
    FMEACreate,
    FMEAListResponse,
    FMEAResponse,
    FMEAUpdate,
    TransitionRequest,
)
from app.schemas.lessons_learned import LessonsLearnedRequest, LessonsLearnedResponse
from app.services import fmea_service
from app.services.lessons_learned.service import LessonsLearnedService

router = APIRouter(prefix="/api/fmea", tags=["fmea"])


@router.get("", response_model=FMEAListResponse)
async def list_fmeas(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = None,
    product_line: str | None = None,
    high_rpn: bool = Query(False),
    pending: bool = Query(False),
    fmea_type: Literal["PFMEA", "DFMEA"] | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the fmea module")

    # Product line filtering
    allowed_pls = None
    if scope.pl_scope.mode == "NONE":
        return FMEAListResponse(items=[], total=0, page=page, page_size=page_size)
    elif scope.pl_scope.mode == "EXPLICIT":
        allowed_pls = scope.pl_scope.codes

    items, total = await fmea_service.list_fmeas(
        db, page, page_size, status, product_line,
        high_rpn=high_rpn,
        pending=pending,
        allowed_product_line_codes=allowed_pls,
        factory_id=scope.effective_factory_id,
        accessible_factory_ids=scope.factory_scope.accessible_factory_ids,
        fmea_type=fmea_type,
        search=search,
    )
    return FMEAListResponse(
        items=[FMEAResponse.model_validate(f) for f in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=FMEAResponse, status_code=201)
async def create_fmea(
    req: FMEACreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="CREATE permission required for the fmea module")
    try:
        check_product_line_access(req.product_line_code, scope)
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        fmea = await fmea_service.create_fmea(
            db, req.title, req.document_no, req.fmea_type,
            scope.user.user_id, req.product_line_code, factory_id=factory_id,
        )
        await validate_factory_invariant(fmea, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return FMEAResponse.model_validate(fmea)


@router.get("/{fmea_id}", response_model=FMEAResponse)
async def get_fmea(
    fmea_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the fmea module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    return FMEAResponse.model_validate(fmea)


@router.put("/{fmea_id}", response_model=FMEAResponse)
async def update_fmea(
    fmea_id: uuid.UUID,
    req: FMEAUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    if req.product_line_code is not None:
        destination_factory = await resolve_create_factory_id(db, scope, req.product_line_code)
        check_factory_access(destination_factory, scope)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="EDIT permission required for the fmea module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    if fmea.status not in ("draft", "rework"):
        raise HTTPException(status_code=409, detail="Not editable in the current status (draft/rework only)")
    graph_dict = None
    if req.graph_data is not None:
        graph_dict = req.graph_data.model_dump(mode="json")
        for node_model, node_dict in zip(req.graph_data.nodes, graph_dict["nodes"]):
            if "characteristics" not in node_model.model_fields_set:
                node_dict.pop("characteristics", None)
    try:
        fmea = await fmea_service.update_fmea(
            db, fmea, req.title, graph_dict, scope.user.user_id, req.product_line_code,
            lock_version=req.lock_version,
            confirmed_latest_lock_version=req.confirmed_latest_lock_version,
            adoptions=req.adoptions, scope=scope,
        )
    except ValueError as e:
        error_msg = str(e)
        if error_msg == "lock_version_mismatch":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "detail": "Document has been modified by another user.",
                    "conflict": {
                        "saved_by": None,
                        "saved_at": None,
                        "latest_lock_version": fmea.lock_version,
                    },
                },
            ) from e
        if error_msg == "lock_version_changed_again":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "detail": "Document was modified again while you were reviewing. Please refresh.",
                    "conflict": {
                        "saved_by": None,
                        "saved_at": None,
                        "latest_lock_version": fmea.lock_version,
                    },
                },
            ) from e
        if error_msg == "step6_completed_fields_required":
            raise HTTPException(
                status_code=422,
                detail="Completed optimization actions require action_taken/completion_date/revised_occurrence/revised_detection/revised_ap",
            ) from e
        if error_msg == "step6_not_executed_reason_required":
            raise HTTPException(
                status_code=422,
                detail="not_executed optimization actions require control_sufficiency_reason or risk_acceptance_reason on the linked failure cause",
            ) from e
        if error_msg == "step6_management_review_required":
            raise HTTPException(
                status_code=422,
                detail="Failure chains with S=9–10 and AP=H/M require management_review_evidence on the linked failure cause",
            ) from e
        raise HTTPException(status_code=400, detail=error_msg) from e
    return FMEAResponse.model_validate(fmea)


@router.delete("/{fmea_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_fmea(
    fmea_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="EDIT permission required for the fmea module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    check_product_line_access(fmea.product_line_code, scope)
    # Only allow deleting draft or rework (rejected) FMEAs
    if fmea.status not in ("draft", "rework"):
        raise HTTPException(status_code=400, detail="Only FMEAs in draft or rework status can be deleted")
    await fmea_service.delete_fmea(db, fmea_id, scope.user.user_id, scope=scope)


async def require_transition_permission(
    req: TransitionRequest,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
) -> RequestScope:
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="EDIT permission required for the fmea module")
    if req.target_status in ("approved", "rework") and level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="Insufficient approval permission")
    if req.target_status == "rework" and not (req.reason and req.reason.strip()):
        raise HTTPException(status_code=422, detail="Rejection requires a non-empty reason")
    return scope


@router.post("/{fmea_id}/transition", response_model=FMEAResponse)
async def transition_fmea(
    fmea_id: uuid.UUID,
    req: TransitionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(require_transition_permission),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    check_factory_access(fmea.factory_id, scope)
    if req.target_status == "in_review":
        wizard_scope = (fmea.graph_data or {}).get("wizardScope") or {}
        if wizard_scope.get("wizard_completed") is not True:
            raise HTTPException(status_code=422, detail="Wizard not completed; cannot submit for review")
    try:
        fmea = await fmea_service.transition_fmea(db, fmea, req.target_status, scope.user.user_id, req.reason, scope=scope)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return FMEAResponse.model_validate(fmea)


import time
from collections import defaultdict

from app.schemas.recommendation import RecommendRequest, RecommendResponse
from app.services.recommendation_service import RecommendationService

# Simple in-memory rate limiter
_rate_store: dict[str, list[float]] = defaultdict(list)
_RATE_LIMITS = {"per_user": (5, 1.0), "per_fmea": (20, 1.0)}


def _check_rate_limit(key: str, limit: tuple[int, float]) -> bool:
    """Returns True if allowed, False if rate limited."""
    now = time.time()
    window = limit[1]
    max_req = limit[0]
    entries = _rate_store[key]
    _rate_store[key] = [t for t in entries if now - t < window]
    if len(_rate_store[key]) >= max_req:
        return False
    _rate_store[key].append(now)
    return True


from app.graph.deps import get_graph_repository
from app.graph.repository import FMEAGraphRepository


def _recommend_anchor(trigger_type: str, context: dict) -> str:
    """Anchor text of the short-input guard; '' when no anchor is available.

    failure_mode comes from function_description; dfmea_tool/dfmea_trend come from the 5T scope fields
    (task -> title -> team); all other triggers come from failure_mode. input_text is the final fallback for all trigger
    .

    NOTE: dict.get(k, default) also returns "" when the stored value is "", hence the `or` fallback chain; otherwise
    an empty function_description key would hide a filled failure_mode/input_text.
    """
    if trigger_type == "failure_mode":
        return context.get("function_description") or context.get("input_text") or ""
    if trigger_type in ("dfmea_tool", "dfmea_trend", "pfmea_tool", "pfmea_trend"):
        return (
            context.get("task")
            or context.get("fmea_title")
            or context.get("team")
            or context.get("input_text")
            or ""
        )
    return context.get("failure_mode") or context.get("input_text") or ""


@router.post("/{fmea_id}/recommend", response_model=RecommendResponse)
async def recommend(
    fmea_id: uuid.UUID,
    request: RecommendRequest,
    fastapi_request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    graph_repo: FMEAGraphRepository = Depends(get_graph_repository),
):
    # Permission check
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="EDIT permission required for the fmea module")

    # Rate limiting (unchanged)
    user_key = f"rec_user:{scope.user.user_id}"
    fmea_key = f"rec_fmea:{fmea_id}"
    if not _check_rate_limit(user_key, _RATE_LIMITS["per_user"]):
        raise HTTPException(status_code=429, detail="Too many requests, please try again later")
    if not _check_rate_limit(fmea_key, _RATE_LIMITS["per_fmea"]):
        raise HTTPException(status_code=429, detail="Too many requests for this document, please try again later")

    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    # only editable states (draft/rework) may trigger AI recommendations -- consistent with the PUT gate,
    # so no content is fed into a locked (in_review/approved/archived) FMEA.
    if fmea.status not in ("draft", "rework"):
        raise HTTPException(status_code=409, detail="Not editable in the current status (draft/rework only)")

    # compute effective_scope early (the short-input early return needs the correct value too)
    requested_scope = getattr(request, "scope", "global")
    has_kg = await get_user_permission(scope.user, Module.KNOWLEDGE_GRAPH, db) >= PermissionLevel.VIEW
    effective_scope = "current_product_line" if (not has_kg and requested_scope == "global") else requested_scope

    # Early-return when there is no usable anchor text. The anchor depends on
    # the trigger type: failure_mode is derived from function_description, while
    # effect/cause/measure/optimization/prevention_control/detection_control are derived from failure_mode. input_text
    # (what the user typed in the cell) is a last-resort fallback.
    # NOTE: dict.get("k", default) returns the stored value even when it is "" —
    # so we chain with `or` instead, otherwise an empty function_description key
    # would gate effect/cause triggers even when failure_mode is filled.
    anchor = _recommend_anchor(request.trigger_type, request.context)
    if len(anchor) < 2:
        return RecommendResponse(
            suggestions=[], source="rule", cached=False,
            llm_available=False, graph_match_count=0,
            effective_scope=effective_scope,
        )

    llm_timeout = getattr(fastapi_request.app.state, "llm_timeout", None)
    embedding = getattr(fastapi_request.app.state, "embedding_provider", None)
    service = RecommendationService(db=db, graph_repo=graph_repo, llm_timeout=llm_timeout, embedding=embedding)
    result = await service.recommend(
        fmea_id, request, scope.user, scope, tenant_schema=tenant_schema(fastapi_request),
    )
    await db.commit()
    return result


@router.get("/{fmea_id}/graph")
async def get_fmea_graph(
    fmea_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the fmea module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    return fmea.graph_data


@router.get("/{fmea_id}/severity-warnings")
async def severity_warnings(
    fmea_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the fmea module")
    fmea = await fmea_service.get_fmea(db, fmea_id)
    if fmea is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")
    from app.services.special_characteristic_service import check_severity_compliance
    return await check_severity_compliance(db, fmea_id)


@router.post("/{fmea_id}/lessons-learned", response_model=LessonsLearnedResponse)
async def get_fmea_lessons(
    fmea_id: uuid.UUID,
    request: Request,
    req: LessonsLearnedRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Get lessons learned recommendations for a newly created FMEA."""
    from app.models.fmea import FMEADocument
    await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    level = await get_user_permission(scope.user, Module.FMEA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="VIEW permission required for the fmea module")
    from app.services.fmea_service import get_fmea
    fmea_doc = await get_fmea(db, fmea_id)
    if fmea_doc is None:
        raise HTTPException(status_code=404, detail="FMEA not found")
    # Factory access check
    if scope.effective_factory_id and fmea_doc.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="FMEA not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if fmea_doc.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="FMEA not found")

    embedding = getattr(request.app.state, "embedding_provider", None)
    service = LessonsLearnedService(db, embedding)
    result = await service.recommend(fmea_id, "fmea", req.problem_description if req else None, scope.user)
    await db.commit()
    return result