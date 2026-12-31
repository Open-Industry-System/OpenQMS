import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy import Text, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import authorize_object, check_factory_access, check_product_line_access, is_factory_visible, resolve_create_factory_id, validate_factory_invariant
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.core.tenant import tenant_schema
from app.database import get_db
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.capa import CAPAEightD, CapaPptExport
from app.models.capa_d3 import (
    CapaD3AdviceAdoption,
    CapaD3AdviceGeneration,
    CapaD3AiAdvice,
    CapaD3ContainmentSnapshot,
    CapaD3Execution,
    CapaD3ImpactReport,
    CapaD3ImportRun,
)
from app.models.fmea import FMEADocument
from app.schemas.capa import (
    AdvanceRequest,
    CAPAAdvanceResponse,
    CAPAConfirmNoAffected,
    CAPACreate,
    CAPAListResponse,
    CAPAResponse,
    CAPATriggerScarRequest,
    CAPAUpdate,
    ConfirmRepeatRequest,
    D4RecommendationResponse,
    D5RecommendationResponse,
    LinkedScarSchema,
    SupplierRiskInputProjection,
)
from app.schemas import scar as scar_schemas
from app.schemas.capa_d3 import (
    D3AdviceItem,
    D3AdviceRequest,
    D3AdviceResponse,
    D3AdviceRunningResponse,
    D3AdoptionResponse,
    D3DecisionRequest,
    D3ExecutionRequest,
    D3ExecutionResponse,
    D3ExecutionUpdateRequest,
    D3ImportRequest,
    D3ImportResponse,
    D3ReportResponse,
    D3ReportRunningResponse,
    D3RunResponse,
    D3SnapshotResponse,
    ProvenanceEntry,
)
from app.schemas.capa_draft import DraftRequest, DraftResponse
from app.schemas.capa_d5_measure import D5MeasureItem, D5MeasureList, D5ProposalItem, D5ProposalList
from app.schemas.capa_d5_staff import D5Adopt, D5Withdraw
from app.schemas.capa_outcome_review import CapaOutcomeReview
from app.schemas.capa_ppt import PptExportDetailResponse
from app.schemas.capa_verification import (
    D5SourceConfirmation, D5SourceReview,
    AdoptRequest, AdoptResponse, D7AutoFillRequest, D7AutoFillResponse,
    D7NodeActionCreate, D7NodeActionResponse,
    VerificationCreate, VerificationCreatedResponse, VerificationResponse, VerificationUpdate,
)
from app.schemas.lessons_learned import LessonsLearnedRequest, LessonsLearnedResponse
from app.schemas.recommendation_stage import StageRunSchema
from app.schemas.capa_doc_gate import DeferRequest, DocGateDecisionResponse, WaiverRequest
from app.schemas.capa_lateral_diffusion import LateralDecisionRequest, ManualLateralRequest
from app.services import capa_d3_containment_service
from app.services import capa_d7_action_service
from app.services import capa_doc_gate_service
from app.services import capa_gate_evidence
from app.schemas.capa_gate_evidence import (
    ContainmentRelease, CorrectiveAction, EffectivenessVerification, RecurrenceCreate, ReopenRequest,
)
from app.services import capa_ppt_review_service, capa_ppt_service, capa_service
from app.services import capa_scar_service, supplier_reference
from app.services import capa_verification_service
from app.services.agent.permissions.derived_sources import SourceRevisionConflict, SourceUnavailable
from app.models.supplier import SupplierSCAR
from app.services.capa_d7_action_service import ConflictError
from app.services.capa_current_access import current_capa_actor_target
from app.services.capa_draft_service import generate_draft
from app.services.hybrid_recommendation_pipeline import HybridRecommendationPipeline, RecommendationContext
from app.services.lessons_learned.service import LessonsLearnedService
from app.services.agent import provider_adapter
from app.state_machines.eightd_state import EightDState, _linear_next_safe
from app.utils.pptx import pptx_response


class VerificationDeclarationRoute(APIRoute):
    """Only the new declaration branch suppresses validation input echoes."""
    def get_route_handler(self):
        original = super().get_route_handler()
        if self.endpoint.__name__ not in {'create_verification_ep', 'confirm_d5_source'}:
            return original

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                if self.endpoint.__name__ == 'confirm_d5_source':
                    raise HTTPException(422, 'Invalid source confirmation') from None
                if isinstance(exc.body, dict) and 'source_declaration' in exc.body:
                    # Pydantic still owns declaration/request structure (422).
                    # Only a well-formed, present declaration with source_ref's
                    # object shape as the sole error follows the new 400 table.
                    errors = exc.errors()
                    if (exc.body['source_declaration'] is not None and errors
                            and all(error['loc'] == ('body', 'source_ref') for error in errors)):
                        raise HTTPException(status_code=400, detail='Invalid source_ref') from None
                    raise HTTPException(status_code=422, detail='Invalid verification declaration request') from None
                raise
        return handle


router = APIRouter(prefix="/api/capa", tags=["capa"], route_class=VerificationDeclarationRoute)

D4_RETRY_THRESHOLD = 3


@router.get('/{report_id}/outcome-review', response_model=CapaOutcomeReview)
async def get_outcome_review(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.core.tenant_transaction import TenantUnavailable
    from app.services.capa_outcome_review import read_outcome_review
    from app.services.capa_review_guard import OutcomeReviewConflict, OutcomeReviewLimit

    headers = {'Cache-Control': 'no-store'}
    try:
        result = await read_outcome_review(db, scope, report_id)
    except (PermissionError, TenantUnavailable):
        return JSONResponse(status_code=403, content={'detail': 'CAPA_OUTCOME_REVIEW_ACCESS_DENIED'}, headers=headers)
    except LookupError:
        return JSONResponse(status_code=404, content={'detail': 'CAPA_OUTCOME_REVIEW_UNAVAILABLE'}, headers=headers)
    except (OutcomeReviewConflict, OutcomeReviewLimit) as exc:
        return JSONResponse(status_code=409, content={'detail': str(exc)}, headers=headers)
    return JSONResponse(content=result.model_dump(mode='json'), headers=headers)


async def _d5_read_response(db, scope, report_id, *, kind, page=1, page_size=20, item_id=None, task_id=None, state=None):
    from app.core.tenant_transaction import TenantUnavailable
    from app.services import capa_d5_measures

    headers = {'Cache-Control': 'no-store'}
    read = getattr(capa_d5_measures, 'read_d5_' + kind)
    try:
        result = (await read(db, scope, report_id, item_id) if item_id is not None
                  else await read(db, scope, report_id, page=page, page_size=page_size,
                      **({'task_id': task_id, 'state': state} if kind == 'proposals' else {})))
    except (PermissionError, TenantUnavailable):
        return JSONResponse(status_code=403, content={'detail': 'D5 access denied'}, headers=headers)
    except LookupError:
        return JSONResponse(status_code=404, content={'detail': 'D5 item unavailable'}, headers=headers)
    return JSONResponse(content=result.model_dump(mode='json'), headers=headers)


@router.get('/{report_id}/d5-proposals', response_model=D5ProposalList)
async def list_d5_proposals(
    report_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    task_id: uuid.UUID | None = Query(None),
    state: Literal['pending'] | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    return await _d5_read_response(db, scope, report_id, kind='proposals', page=page, page_size=page_size, task_id=task_id, state=state)


@router.get('/{report_id}/d5-proposals/{proposal_id}', response_model=D5ProposalItem)
async def get_d5_proposal(
    report_id: uuid.UUID,
    proposal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    return await _d5_read_response(db, scope, report_id, kind='proposal', item_id=proposal_id)


@router.get('/{report_id}/d5-measures', response_model=D5MeasureList)
async def list_d5_measures(
    report_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    return await _d5_read_response(db, scope, report_id, kind='measures', page=page, page_size=page_size)


@router.get('/{report_id}/d5-measures/{measure_id}', response_model=D5MeasureItem)
async def get_d5_measure(
    report_id: uuid.UUID,
    measure_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    return await _d5_read_response(db, scope, report_id, kind='measure', item_id=measure_id)


@router.get("", response_model=CAPAListResponse)
async def list_capas(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = None,
    product_line: str | None = None,
    overdue: bool = Query(False),
    pending_action: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Permission check
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")

    # Product line filtering
    allowed_pls = None
    if scope.pl_scope.mode == "NONE":
        return CAPAListResponse(items=[], total=0, page=page, page_size=page_size)
    elif scope.pl_scope.mode == "EXPLICIT":
        allowed_pls = scope.pl_scope.codes

    try:
        items, total = await capa_service.list_capas(
            db, page, page_size, status, product_line,
            overdue=overdue, pending_action=pending_action,
            allowed_product_line_codes=allowed_pls,
            factory_id=scope.effective_factory_id,
            actor_id=scope.user.user_id,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    return CAPAListResponse(
        items=[await _capa_response_with_projections(db, c, scope.user.user_id) for c in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/supplier-options")
async def list_capa_supplier_options(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Lightweight supplier picker for CAPA create/edit.

    Gated by CAPA CREATE (not Module.SUPPLIER VIEW) so CAPA operators can
    associate a supplier without full supplier-module access.

    Scope rules (fail closed):
    - Prefer ``effective_factory_id``; if unset, require a single accessible
      factory (multi-factory without selection → empty, no cross-factory leak).
    - Apply product-line scope: NONE → empty; EXPLICIT → filter product_scope.
    """
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 CREATE 权限")
    from app.services import supplier_service

    factory_id = scope.effective_factory_id
    if factory_id is None:
        accessible = scope.factory_scope.accessible_factory_ids
        if accessible is None:
            # group admin, all factories: still require explicit selection to avoid
            # tenant-wide dump from the CAPA picker
            return {"items": [], "total": 0, "page": page, "page_size": page_size}
        if len(accessible) == 1:
            factory_id = next(iter(accessible))
        else:
            # multi-factory without effective selection → empty (no leak)
            return {"items": [], "total": 0, "page": page, "page_size": page_size}

    # Product-line scope
    allowed_pls = None
    pl_scope = scope.pl_scope
    if pl_scope.mode == "NONE":
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
    if pl_scope.mode == "EXPLICIT" and pl_scope.codes:
        allowed_pls = list(pl_scope.codes)

    items, total = await supplier_service.list_suppliers(
        db, page=page, page_size=page_size, search=search,
        factory_id=factory_id,
        allowed_product_line_codes=allowed_pls,
    )
    return {
        "items": [
            {
                "supplier_id": str(s.supplier_id),
                "supplier_no": s.supplier_no,
                "name": s.name,
                "status": s.status,
            }
            for s in items
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("", response_model=CAPAResponse, status_code=201)
async def create_capa(
    req: CAPACreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_product_line_access(req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建 CAPA")
        if req.origin and req.origin.kind == "iqc_inspection" and await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.VIEW:
            raise HTTPException(403, "登记来料来源需要 IQC 查看权限")
        evidence, existing = await capa_gate_evidence.prepare_origin(db, req, factory_id)
        if existing:
            return await get_capa(existing, db, scope)
        capa = await capa_service.create_capa(
            db, req.title, req.document_no, req.severity, req.due_date,
            scope.user.user_id, req.product_line_code, factory_id=factory_id,
            supplier_id=req.supplier_id, gate_evidence=evidence,
        )
        await validate_factory_invariant(capa, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _capa_response_with_projections(db, capa, scope.user.user_id)


@router.get("/by-fmea-node/{fmea_id}")
async def get_capas_by_fmea_node(
    fmea_id: uuid.UUID,
    fmea_node_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")

    fmea = await authorize_object(db, scope, FMEADocument, fmea_id, Module.FMEA)
    capas = await capa_service.get_capas_by_fmea_node(
        db, str(fmea_id), fmea_node_id,
        accessible_factory_ids=scope.factory_scope.accessible_factory_ids,
        effective_factory_id=fmea.factory_id,
    )
    return [row for row in capas if row.get("product_line_code") == fmea.product_line_code]


@router.get("/capabilities")
async def capa_capabilities(
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """返回 CAPA 页面功能开关。具体报告的预览权限由预览接口独立校验。"""
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    from app.services.agent import provider_adapter
    from app.services.agent.provider_adapter import ProviderNotConfiguredError
    try:
        pc = await provider_adapter.build_client(db)
        ai_draft_enabled = True
        llm_provider_name = pc.model or settings.LLM_MODEL or None
    except ProviderNotConfiguredError:
        ai_draft_enabled = False
        llm_provider_name = None
    return {
        "ai_draft_enabled": ai_draft_enabled,
        "d4_text_preview_enabled": settings.CAPA_D4_TEXT_PREVIEW_ENABLED,
        "fmea_impact_enabled": bool(getattr(db.info.get("r7_impact_pilot"), "automation", None)),
        "llm_provider": llm_provider_name,
    }


async def _authorize_capa_root(db, scope, report_id, *, allow_controlled=True):
    from app.services.capa_d4_material import authorize_root, require_legacy_root_only
    try:
        authority = await authorize_root(db, scope.user.user_id, report_id)
        from app.services.capa_legacy_capture import authorize_bound_sources
        await authorize_bound_sources(db,scope.user.user_id,report_id,d_step="d5")
        if not allow_controlled:
            await require_legacy_root_only(db, report_id)
        return authority
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found") from None


async def _capa_response_with_projections(db: AsyncSession, capa: CAPAEightD, actor_id=None, *, material_fence=None, fresh=False) -> CAPAResponse:
    """Build CAPAResponse with scar / d3 lots / supplier_risk_input / supplier label projections."""
    from app.services.capa_d4_material import read_root
    from app.services.capa_legacy_capture import authorize_bound_sources
    if actor_id is None:
        raise PermissionError("Current actor required")
    try:
        root = await read_root(db, actor_id, capa.report_id)
        await authorize_bound_sources(db, actor_id, capa.report_id, d_step='d5')
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    values = {name: getattr(capa, name) for name in CAPAResponse.model_fields
              if name != "d4_root_cause" and hasattr(capa, name)}
    if capa.fmea_ref_id or capa.fmea_node_id:
        from types import SimpleNamespace

        from app.services.agent.permissions.derived_sources import SourceUnavailable
        from app.services.fmea_agent_sources import visible_fmea_source

        try:
            actor = SimpleNamespace(user=SimpleNamespace(user_id=actor_id))
            source = await visible_fmea_source(db, actor, capa.fmea_ref_id)
            if (source.factory_id, source.product_line_code) != (capa.factory_id, capa.product_line_code):
                raise SourceUnavailable()
        except SourceUnavailable:
            values["fmea_ref_id"] = values["fmea_node_id"] = None
    values["d4_root_cause"] = root
    from app.services.capa_d4_material import material_version
    projection_version=material_fence if material_fence is not None else await material_version(db,capa.report_id)
    from app.services.capa_r6_local_closure import prevention_text
    values["d7_prevention"] = await prevention_text(db,actor_id,capa.report_id,values.get("d7_prevention"))
    resp = CAPAResponse.model_validate(values)
    resp.material_version = projection_version
    from app.services.capa_entry_switch import status as entry_status
    entry = await entry_status(db)
    resp.entry_phase, resp.entry_epoch = entry.state, entry.epoch
    # Existing records can refer to a supplier that has since changed scope.
    # Do not serialize an inaccessible id, label, risk history or SCAR link.
    async def visible(supplier_id):
        return await supplier_reference.visible_supplier(
            db, supplier_id, capa.factory_id, capa.product_line_code, actor_id,
        )

    supplier = await visible(capa.supplier_id) if capa.supplier_id else None
    linked = None
    if capa.scar_ref_id is not None and (supplier or not capa.supplier_id):
        scar = await db.scalar(select(SupplierSCAR).where(
            SupplierSCAR.scar_id == capa.scar_ref_id,
            SupplierSCAR.factory_id == capa.factory_id,
            SupplierSCAR.product_line_code == capa.product_line_code,
        ).execution_options(populate_existing=True))
        if scar is not None and (
            (supplier and supplier.supplier_id == scar.supplier_id)
            or (not capa.supplier_id and await visible(scar.supplier_id))
        ):
            linked = LinkedScarSchema(
                scar_id=scar.scar_id, scar_no=scar.scar_no, status=scar.status,
                supplier_id=scar.supplier_id,
            )
    lots = await capa_scar_service.load_d3_affected_lots(db, capa, fresh=fresh)

    supplier_risk_input = None
    from app.models.supplier_risk_capa_input import SupplierRiskCapaInput
    from app.models.supplier_risk import SupplierRiskAlert

    risk_origin = await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.linked_capa_id == capa.report_id, SupplierRiskAlert.supplier_id == capa.supplier_id,
        SupplierRiskAlert.factory_id == capa.factory_id, SupplierRiskAlert.product_line_code == capa.product_line_code,
    ).limit(1)) if supplier else None
    initial_risk_draft = risk_origin is not None and capa.status == "D1_TEAM"
    if initial_risk_draft:
        lots = list(dict.fromkeys([*lots, *(risk_origin.workflow_data or {}).get("capa_intake_lots", [])]))

    inp = (
        await db.execute(
            select(SupplierRiskCapaInput).where(SupplierRiskCapaInput.capa_id == capa.report_id)
            .execution_options(populate_existing=fresh)
        )
    ).scalar_one_or_none()
    if supplier and inp and (inp.supplier_id, inp.factory_id, inp.product_line_code) == (
        supplier.supplier_id, capa.factory_id, capa.product_line_code,
    ):
        linked_alert = None
        if inp.linked_alert_id is not None:
            alert = await db.get(SupplierRiskAlert, inp.linked_alert_id, populate_existing=fresh)
            if alert and (alert.supplier_id, alert.factory_id, alert.product_line_code) == (
                supplier.supplier_id, capa.factory_id, capa.product_line_code,
            ):
                linked_alert = {
                    "alert_id": str(alert.alert_id),
                    "risk_level": alert.risk_level,
                }
        supplier_risk_input = SupplierRiskInputProjection(
            input_id=inp.input_id,
            status=inp.status,
            repeat_suggested=inp.repeat_suggested,
            repeat_detection_status=inp.repeat_detection_status,
            repeat_confirmed=inp.repeat_confirmed,
            matched_capa_nos=list(inp.matched_capa_nos or []),
            evaluated_risk_level=inp.evaluated_risk_level,
            evaluated_risk_score=inp.evaluated_risk_score,
            evaluated_at=inp.evaluated_at,
            linked_alert=linked_alert,
        )

    from app.services.capa_lateral_diffusion_service import _build_projection
    lateral_diffusion = await _build_projection(db, capa.report_id, fresh=fresh)
    assessments = (capa.gate_evidence or {}).get("lateral_assessments")
    if assessments is not None:
        lateral_diffusion = {**(lateral_diffusion or {}), "assessments": assessments}

    try:
        resp.d4_root_cause = await read_root(db, actor_id, capa.report_id)
        await authorize_bound_sources(db, actor_id, capa.report_id, d_step='d5')
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    if projection_version!=await material_version(db,capa.report_id):
        raise HTTPException(status_code=409,detail='CAPA_MATERIAL_CHANGED',headers={'Cache-Control':'no-store'})
    return resp.model_copy(
        update={
            "scar_ref_id": linked.scar_id if linked else None,
            "linked_scar": linked,
            "d3_affected_lots": lots,
            "submission_status": "draft" if initial_risk_draft else capa.status,
            "supplier_risk_input": supplier_risk_input,
            "supplier_id": supplier.supplier_id if supplier else None,
            "supplier_no": supplier.supplier_no if supplier else None,
            "supplier_name": supplier.name if supplier else None,
            "lateral_diffusion": lateral_diffusion,
            "sources": await capa_gate_evidence.linked_sources(db, capa),
        }
    )


def _scar_to_response(s) -> scar_schemas.SCARResponse:
    """Map SupplierSCAR (with optional supplier relationship) to SCARResponse."""
    return scar_schemas.SCARResponse(
        scar_id=s.scar_id,
        scar_no=s.scar_no,
        supplier_id=s.supplier_id,
        supplier_name=s.supplier.name if getattr(s, "supplier", None) else None,
        supplier_no=s.supplier.supplier_no if getattr(s, "supplier", None) else None,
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


@router.get("/{report_id}", response_model=CAPAResponse)
async def get_capa(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_current_access import current_capa_access
    from app.services.capa_d4_material import material_version

    for attempt in range(2):
        level = await get_user_permission(scope.user, Module.CAPA, db)
        if level < PermissionLevel.VIEW:
            raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
        await _authorize_capa_root(db, scope, report_id)
        # Fence every body read, including the report itself. A retry refreshes
        # only projected business rows; actor/scope objects are never expired.
        before = await material_version(db, report_id)
        report = await capa_service.get_capa(db, report_id, fresh=True)
        if report is None or not is_factory_visible(report.factory_id, scope):
            raise HTTPException(status_code=404, detail="8D report not found")
        check_product_line_access(report.product_line_code, scope)
        try:
            result = await _capa_response_with_projections(db, report, scope.user.user_id,
                material_fence=before, fresh=True)
            levels, _, _ = await current_capa_access(db, scope)
            if levels.get(Module.AUDIT, PermissionLevel.NONE) >= PermissionLevel.VIEW:
                result.source_finding_id = await db.scalar(select(AuditFinding.finding_id).join(
                    AuditPlan, AuditPlan.audit_id == AuditFinding.audit_id,
                ).where(
                    AuditFinding.capa_ref_id == report.report_id, AuditFinding.factory_id == report.factory_id,
                    AuditPlan.factory_id == report.factory_id, AuditPlan.product_line_code == report.product_line_code,
                    AuditPlan.audit_category == "internal",
                ).order_by(AuditFinding.created_at, AuditFinding.finding_id).limit(1))
                levels, _, _ = await current_capa_access(db, scope)
                if levels.get(Module.AUDIT, PermissionLevel.NONE) < PermissionLevel.VIEW:
                    result.source_finding_id = None
            # Root-only authorization omits known legacy D5-only sources.
            await _authorize_capa_root(db, scope, report_id)
            if before != await material_version(db, report_id):
                raise HTTPException(409, 'CAPA_MATERIAL_CHANGED', headers={'Cache-Control':'no-store'})
            return result
        except PermissionError:
            raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
        except HTTPException as exc:
            if attempt or exc.status_code != 409 or exc.detail != 'CAPA_MATERIAL_CHANGED':
                raise


@router.post("/{report_id}/trigger-scar", response_model=scar_schemas.SCARResponse)
async def trigger_scar(
    report_id: uuid.UUID,
    body: CAPATriggerScarRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    if await get_user_permission(scope.user, Module.SCAR, db) < PermissionLevel.CREATE:
        raise HTTPException(403, "需要供应商整改建单权限")
    try:
        scar = await capa_scar_service.trigger_scar_from_capa(
            db,
            report_id,
            supplier_id=body.supplier_id,
            user_id=scope.user.user_id,
            scope=scope,
            description=body.description,
            requested_action=body.requested_action,
            due_date=body.due_date,
            affected_batches=body.affected_batches,
            existing_scar_id=body.existing_scar_id,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _scar_to_response(scar)


@router.post("/{report_id}/confirm-repeat", response_model=CAPAResponse)
async def confirm_repeat(
    report_id: uuid.UUID,
    body: ConfirmRepeatRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Confirm/deny supplier-risk repeat flag and re-evaluate risk in one transaction."""
    capa_level = await get_user_permission(scope.user, Module.CAPA, db)
    if capa_level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    risk_level = await get_user_permission(scope.user, Module.SUPPLIER_RISK, db)
    if risk_level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要供应商风险模块的 EDIT 权限")

    from app.models.supplier_risk_capa_input import SupplierRiskCapaInput
    from app.services.supplier_risk.exceptions import SupplierRiskConfigurationError
    from app.services.supplier_risk.service import evaluate_supplier_risk_in_tx

    # Lock order: capa → input (design §5.4). Lock metadata before body.
    await _authorize_capa_root(db, scope, report_id)
    await db.scalar(select(CAPAEightD.report_id).where(
        CAPAEightD.report_id == report_id).with_for_update())
    await _authorize_capa_root(db, scope, report_id)
    capa = (
        await db.execute(
            select(CAPAEightD)
            .where(CAPAEightD.report_id == report_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(status_code=404, detail="8D report not found")
    check_product_line_access(capa.product_line_code, scope)

    inp = (
        await db.execute(
            select(SupplierRiskCapaInput)
            .where(SupplierRiskCapaInput.capa_id == report_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if inp is None:
        raise HTTPException(status_code=404, detail="无供应商风险输入记录")
    if inp.status != "processed":
        raise HTTPException(status_code=409, detail="风险输入尚未处理完成，无法确认")
    if capa.supplier_id is None or inp.supplier_id != capa.supplier_id:
        raise HTTPException(status_code=400, detail="输入记录与 8D 供应商不一致")

    old_level = inp.evaluated_risk_level
    inp.repeat_confirmed = body.repeat_confirmed
    try:
        alert, _score, _results, _event_type = await evaluate_supplier_risk_in_tx(
            db,
            inp.supplier_id,
            inp.product_line_code,
            force_update=True,
            trigger_input=inp,
        )
    except SupplierRiskConfigurationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    new_level = inp.evaluated_risk_level
    alert_id = inp.linked_alert_id or (alert.alert_id if alert is not None else None)
    db.add(
        AuditLog(
            table_name="capa_eightd",
            record_id=report_id,
            action="SUPPLIER_RISK_CHANGED",
            operated_by=scope.user.user_id,
            factory_id=inp.factory_id,
            changed_fields={
                "old_level": old_level,
                "new_level": new_level,
                "repeat_confirmed": body.repeat_confirmed,
                "alert_id": str(alert_id) if alert_id else None,
            },
        )
    )
    await db.commit()
    await db.refresh(capa)
    return await _capa_response_with_projections(db, capa, scope.user.user_id)


@router.put("/{report_id}", response_model=CAPAResponse)
async def update_capa(
    report_id: uuid.UUID,
    req: CAPAUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(status_code=404, detail="8D report not found")
    check_product_line_access(capa.product_line_code, scope)
    update_data = req.model_dump(exclude_unset=True)
    # Fresh admission precedes any parent lock. The service then locks,
    # refreshes authority/target, and checks a destination against live scope.
    try:
        capa = await current_capa_actor_target(db, scope.user.user_id, report_id, PermissionLevel.EDIT)
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    try:
        capa = await capa_service.update_capa(db, capa, update_data, scope.user.user_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _capa_response_with_projections(db, capa, scope.user.user_id)


async def require_advance_permission(
    report_id: uuid.UUID,
    body: AdvanceRequest | None = None,
    scope: RequestScope = Depends(get_request_scope),
    db: AsyncSession = Depends(get_db),
) -> tuple[RequestScope, Any]:
    actor_id = uuid.UUID(str(scope.user.user_id))
    try:
        from app.services.capa_d4_material import authorize_root
        await authorize_root(db, actor_id, report_id, PermissionLevel.EDIT)
        capa = await current_capa_actor_target(db, actor_id, report_id, PermissionLevel.EDIT)
        if not is_factory_visible(capa.factory_id, scope):
            raise LookupError("8D report not found")
        from app.services.capa_review_guard import lock_capa_parent
        capa = await lock_capa_parent(db, report_id, actor_id=actor_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="编辑权限不足")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    target = body.target_state if body else None
    # target_state=None（线性 advance）时算出实际 target，否则归档边 (D8_CLOSURE→ARCHIVED)
    # 因 target=None 不命中 approve_edges，会误落 EDIT 分支放行 field_qe 归档。
    target = target or _linear_next_safe(capa.status)
    # APPROVE 边：审批 / 驳回 / 归档（capa.status 此时为锁后刷新值，与 advance_capa 迁移同一状态）
    approve_edges = (
        (EightDState.D8_APPROVAL_PENDING.value, EightDState.D8_CLOSURE.value),
        (EightDState.D8_APPROVAL_PENDING.value, EightDState.D7_PREVENTION.value),
        (EightDState.D8_CLOSURE.value, EightDState.ARCHIVED.value),
    )
    required = PermissionLevel.APPROVE if (
        capa.status, target.value if target else None
    ) in approve_edges else PermissionLevel.EDIT
    try:
        capa = await current_capa_actor_target(db, actor_id, report_id, required)
    except PermissionError:
        raise HTTPException(status_code=403, detail="审批权限不足" if required == PermissionLevel.APPROVE else "编辑权限不足")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    if not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(status_code=404, detail="8D report not found")
    check_product_line_access(capa.product_line_code, scope)
    return scope, capa


async def _evidence_capa(
    db: AsyncSession, report_id: uuid.UUID, scope: RequestScope, permission: PermissionLevel,
) -> CAPAEightD:
    actor_id = scope.user.user_id
    try:
        report = await current_capa_actor_target(db, actor_id, report_id, permission)
        if not is_factory_visible(report.factory_id, scope):
            raise LookupError("8D report not found")
        check_product_line_access(report.product_line_code, scope)
        if permission > PermissionLevel.VIEW:
            from app.services.capa_review_guard import lock_capa_parent
            report = await lock_capa_parent(db, report_id, actor_id=actor_id, required_level=permission)
            if not is_factory_visible(report.factory_id, scope):
                raise LookupError("8D report not found")
            check_product_line_access(report.product_line_code, scope)
    except PermissionError as exc:
        raise HTTPException(403, "当前权限无法处理 8D 证据") from exc
    except LookupError as exc:
        raise HTTPException(404, "8D report not found") from exc
    return report


@router.get("/{report_id}/participants")
async def list_capa_participants(
    report_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.apqp_participants import list_active_participants

    report = await _evidence_capa(db, report_id, scope, PermissionLevel.EDIT)
    people = await list_active_participants(db, report.factory_id, report.product_line_code)
    return {"items": [
        {"user_id": person.user_id, "display_name": person.display_name, "username": person.username}
        for person in people
    ]}


@router.get("/{report_id}/evidence-export")
async def export_closure_evidence(
    report_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_d4_material import legacy_capa_read_binding
    from app.services.capa_evidence_export import build_workbook, reserve_report
    from app.services.capa_r6_local_closure import require_ordinary_full_material
    from app.services.report_budget import ReportBudget, report_slot

    try:
        async with report_slot(scope.user.user_id):
            before = await legacy_capa_read_binding(db, scope.user, report_id)
            await require_ordinary_full_material(db, report_id)
            budget = ReportBudget()
            await reserve_report(db, report_id, budget)
            report = await _evidence_capa(db, report_id, scope, PermissionLevel.VIEW)
            workbook = await build_workbook(db, report, scope=scope, budget=budget)
            await require_ordinary_full_material(db, report_id)
            if before != await legacy_capa_read_binding(db, scope.user, report_id):
                raise HTTPException(409, "CAPA_MATERIAL_CHANGED", headers={"Cache-Control": "no-store"})
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE", headers={"Cache-Control": "no-store"}) from None
    except LookupError:
        raise HTTPException(404, "8D report not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(
        workbook, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="8d-evidence-{report_id}.xlsx"',
                 "Cache-Control": "no-store"},
    )


@router.post("/{report_id}/recurrences", response_model=CAPAResponse)
async def record_recurrence(
    report_id: uuid.UUID, body: RecurrenceCreate,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.CREATE)
    try:
        child_id = await capa_gate_evidence.record_recurrence(db, report, body, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    from app.services.capa_current_access import current_capa_access, current_capa_target_metadata

    try:
        _, factories, lines = await current_capa_access(db, scope)
        child = await current_capa_target_metadata(db, child_id, factories, lines)
        if not is_factory_visible(child.factory_id, scope):
            raise LookupError("8D report not found")
        check_product_line_access(child.product_line_code, scope)
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None
    except LookupError:
        raise HTTPException(404, "8D report not found") from None
    return await get_capa(child_id, db, scope)


@router.get("/{report_id}/lateral-diffusion/manual-assessment")
async def list_manual_lateral_candidates(
    report_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_lateral_diffusion_service import manual_assessment_candidates

    report = await _evidence_capa(db, report_id, scope, PermissionLevel.APPROVE)
    try:
        return {"items": await manual_assessment_candidates(db, report, scope)}
    except LookupError:
        raise HTTPException(404, "8D report not found") from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{report_id}/lateral-diffusion/manual-assessment")
async def record_manual_lateral_assessment(
    report_id: uuid.UUID, body: ManualLateralRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.agent_runtime.control_authority_fence import ControlFenceBusy
    from app.services.capa_lateral_diffusion_service import record_manual_assessments

    report = await _evidence_capa(db, report_id, scope, PermissionLevel.APPROVE)
    try:
        return await record_manual_assessments(db, report, body, scope)
    except ControlFenceBusy:
        raise HTTPException(409, "CAPA_MATERIAL_CHANGED") from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{report_id}/reopen", response_model=CAPAResponse)
async def reopen_closed_report(
    report_id: uuid.UUID, body: ReopenRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.APPROVE)
    try:
        return await capa_gate_evidence.reopen(db, report, body, scope.user.user_id)
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{report_id}/corrective-actions")
async def list_corrective_actions(
    report_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_d4_material import material_version

    await _authorize_capa_root(db, scope, report_id)
    before = await material_version(db, report_id)
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.VIEW)
    try:
        actions = await capa_gate_evidence.visible_actions(db, report, scope)
        await _authorize_capa_root(db, scope, report_id)
        if before != await material_version(db, report_id):
            raise HTTPException(409, "CAPA_MATERIAL_CHANGED", headers={"Cache-Control": "no-store"})
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None
    return {"items": actions}


@router.post("/{report_id}/corrective-actions")
async def record_corrective_action(
    report_id: uuid.UUID, body: CorrectiveAction,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if body.measure_id:
        from app.services.capa_entry_switch import admit
        await admit(db, "current")
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.EDIT)
    try:
        return await capa_gate_evidence.add_action(db, report, body, scope.user.user_id)
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{report_id}/effectiveness-verifications")
async def list_effectiveness_verifications(
    report_id: uuid.UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.VIEW)
    return {"items": capa_gate_evidence.records(report, "effectiveness_verifications")}


@router.post("/{report_id}/effectiveness-verifications")
async def record_effectiveness_verification(
    report_id: uuid.UUID, body: EffectivenessVerification,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.EDIT)
    try:
        return await capa_gate_evidence.add_verification(db, report, body, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{report_id}/d3/containment-release")
async def release_containment(
    report_id: uuid.UUID, body: ContainmentRelease,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    report = await _evidence_capa(db, report_id, scope, PermissionLevel.APPROVE)
    try:
        return await capa_gate_evidence.release_containment(db, report, body, scope.user.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{report_id}/advance", response_model=CAPAAdvanceResponse)
async def advance_capa(
    report_id: uuid.UUID,
    body: AdvanceRequest | None = None,
    db: AsyncSession = Depends(get_db),
    result: tuple[RequestScope, Any] = Depends(require_advance_permission),
):
    from app.services.knowledge_sink_service import (
        KnowledgeSinkBlockedError,
        KnowledgeSinkFailedError,
    )
    from app.services.capa_lateral_diffusion_service import (
        LateralBlockedError,
        LateralFailedError,
    )

    from app.services.capa_review_guard import OutcomeReviewRequired, OutcomeReviewConflict, OutcomeReviewLimit
    scope, capa = result
    actor_id = uuid.UUID(str(scope.user.user_id))
    from_status = capa.status
    try:
        capa = await capa_service.advance_capa(
            db, capa, actor_id, body or AdvanceRequest()
        )
    except (OutcomeReviewRequired, OutcomeReviewConflict, OutcomeReviewLimit) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except PermissionError:
        raise HTTPException(status_code=403, detail="CAPA_OUTCOME_REVIEW_ACCESS_DENIED")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except KnowledgeSinkBlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "blocked",
                "reason": "llm_unavailable",
                "message": str(e),
            },
        )
    except KnowledgeSinkFailedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "failed",
                "reason": "llm_failed",
                "message": str(e),
            },
        )
    except LateralBlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "blocked",
                "stage": "lateral_diffusion",
                "message": str(e),
            },
        )
    except LateralFailedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "failed",
                "stage": "lateral_diffusion",
                "message": str(e),
            },
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await db.commit()
    warning = None
    if from_status == EightDState.D4_ROOT_CAUSE.value and (capa.d4_retry_count or 0) >= D4_RETRY_THRESHOLD:
        warning = "建议升级处理（D4 验证已回退 {} 次）".format(capa.d4_retry_count)
    return CAPAAdvanceResponse(
        capa=await _capa_response_with_projections(db, capa, scope.user.user_id),
        warning=warning,
    )


@router.post("/{report_id}/link-fmea", response_model=CAPAResponse)
async def link_fmea(
    report_id: uuid.UUID,
    fmea_id: uuid.UUID,
    fmea_node_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 FMEA 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        capa = await current_capa_actor_target(db, scope.user.user_id, report_id, PermissionLevel.EDIT)
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    try:
        capa = await capa_service.link_fmea(db, capa, fmea_id, scope.user.user_id, fmea_node_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="目标 FMEA 不存在")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return await _capa_response_with_projections(db, capa, scope.user.user_id)


@router.get("/{report_id}/related-fmea")
async def get_related_fmea(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")

    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 FMEA 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = (
        await db.execute(
            select(CAPAEightD).where(CAPAEightD.report_id == report_id)
        )
    ).scalar_one_or_none()
    if not capa:
        raise HTTPException(status_code=404, detail="CAPA not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    if not capa.fmea_ref_id:
        return {"fmea_id": None, "document_no": None, "fmea_node_id": None}

    fmea = await authorize_object(db, scope, FMEADocument, capa.fmea_ref_id, Module.FMEA)
    if (fmea.factory_id, fmea.product_line_code) != (capa.factory_id, capa.product_line_code):
        raise HTTPException(404, "目标 FMEA 不存在")
    return {
        "fmea_id": str(capa.fmea_ref_id),
        "document_no": fmea.document_no,
        "fmea_node_id": capa.fmea_node_id,
    }


@router.get("/{report_id}/d7-fmea-recommendations")
async def get_d7_fmea_recommendations(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    # Require both CAPA VIEW and FMEA VIEW
    capa_level = await get_user_permission(scope.user, Module.CAPA, db)
    if capa_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 CAPA 模块的 VIEW 权限")
    fmea_level = await get_user_permission(scope.user, Module.FMEA, db)
    if fmea_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 FMEA 模块的 VIEW 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)

    # Resolve product line scope
    allowed_pls = scope.pl_scope.allowed_codes
    if allowed_pls is not None and not allowed_pls:
        return {"recommendations": []}

    # Fetch FMEA documents — always same product line as CAPA, plus RLS filter
    fmea_query = select(FMEADocument).where(FMEADocument.product_line_code == capa.product_line_code)
    if scope.effective_factory_id:
        fmea_query = fmea_query.where(FMEADocument.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            fmea_query = fmea_query.where(FMEADocument.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            fmea_query = fmea_query.where(False)
    if allowed_pls is not None:
        fmea_query = fmea_query.where(FMEADocument.product_line_code.in_(allowed_pls))
    fmea_result = await db.execute(fmea_query)
    fmea_docs = [
        {
            "fmea_id": f.fmea_id,
            "document_no": f.document_no,
            "graph_data": f.graph_data,
        }
        for f in fmea_result.scalars().all()
    ]

    capa_data = {
        "fmea_ref_id": capa.fmea_ref_id,
        "fmea_node_id": capa.fmea_node_id,
        "d4_root_cause": capa.d4_root_cause or "",
        "d5_correction": capa.d5_correction,
        "product_line_code": capa.product_line_code,
    }

    from app.services.capa_service import get_d7_recommendations
    recs = get_d7_recommendations(capa_data, fmea_docs, allowed_pls)
    return {"recommendations": recs}


@router.get("/{report_id}/d4-fmea-recommendations", response_model=D4RecommendationResponse)
async def get_d4_fmea_recommendations(
    report_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    capa_level = await get_user_permission(scope.user, Module.CAPA, db)
    if capa_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 CAPA 模块的 VIEW 权限")
    fmea_level = await get_user_permission(scope.user, Module.FMEA, db)
    if fmea_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 FMEA 模块的 VIEW 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    from app.services.capa_entry_switch import admit
    await admit(db, 'legacy')
    from app.services.capa_d4_material import require_legacy_root_only
    try:
        await require_legacy_root_only(db, report_id)
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None

    allowed_pls = scope.pl_scope.allowed_codes
    if allowed_pls is not None and not allowed_pls:
        return {"items": []}

    # Preload FMEA docs for all allowed product lines (not just current CAPA's PL)
    # SemanticSearchSource may retrieve cross-PL matches; doc_map must cover them
    fmea_query = select(FMEADocument)
    if scope.effective_factory_id:
        fmea_query = fmea_query.where(FMEADocument.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            fmea_query = fmea_query.where(FMEADocument.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            fmea_query = fmea_query.where(False)
    if allowed_pls is not None:
        fmea_query = fmea_query.where(FMEADocument.product_line_code.in_(allowed_pls))
    # admin (allowed_pls=None): load all FMEA docs
    fmea_result = await db.execute(fmea_query)
    fmea_docs = [
        {"fmea_id": f.fmea_id, "document_no": f.document_no, "graph_data": f.graph_data, "product_line_code": f.product_line_code, "factory_id": str(f.factory_id), "lock_version": f.lock_version}
        for f in fmea_result.scalars().all()
    ]

    linked_fmea = None
    if capa.fmea_ref_id:
        for doc in fmea_docs:
            if doc["fmea_id"] == capa.fmea_ref_id:
                linked_fmea = doc
                break

    embedding_provider = request.app.state.embedding_provider
    from app.services.agent import provider_adapter
    from app.services.agent.provider_adapter import ProviderNotConfiguredError
    try:
        pc = await provider_adapter.build_client(db)
    except ProviderNotConfiguredError:
        pc = None
    llm_timeout = getattr(request.app.state, "llm_timeout", None)
    pipeline = HybridRecommendationPipeline(db, pc, embedding_provider, llm_timeout=llm_timeout)

    context = RecommendationContext(
        capa_data={
            "d2_description": capa.d2_description or "",
            "d3_interim": capa.d3_interim or "",
            "fmea_ref_id": capa.fmea_ref_id,
            "fmea_node_id": capa.fmea_node_id,
            "product_line_code": capa.product_line_code,
            "report_id": capa.report_id,
        },
        user_product_lines=allowed_pls,
        stage="d4",
        factory_id=capa.factory_id,   # R13-修复：源查询按 factory_id 隔离
        fmea_docs=fmea_docs,
        linked_fmea=linked_fmea,
    )

    try:
        result = await pipeline.recommend(
            context,
            user=scope.user,
            report_id=report_id,
            factory_id=capa.factory_id,
            tenant_schema=tenant_schema(request),
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    await db.commit()
    await _authorize_capa_root(db, scope, report_id)
    await admit(db, "legacy")
    from app.services.capa_d4_material import require_legacy_candidate_bindings
    try:
        await require_legacy_candidate_bindings(db, result.source_bindings, actor=scope.user)
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    if result.blocked:
        raise HTTPException(
            status_code=422,
            detail={"blocked": True, "reason": "LLM credentials not configured",
                    "stages": [StageRunSchema(**s.__dict__).model_dump() for s in result.stages]},
        )
    return {
        "stages": [StageRunSchema(**s.__dict__).model_dump() for s in result.stages],
        "items": [c.to_d4_schema() for c in result.items],
    }


@router.get("/{report_id}/d5-fmea-recommendations", response_model=D5RecommendationResponse)
async def get_d5_fmea_recommendations(
    report_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    capa_level = await get_user_permission(scope.user, Module.CAPA, db)
    if capa_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 CAPA 模块的 VIEW 权限")
    fmea_level = await get_user_permission(scope.user, Module.FMEA, db)
    if fmea_level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 FMEA 模块的 VIEW 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    from app.services.capa_entry_switch import admit
    await admit(db, 'legacy')
    from app.services.capa_d4_material import require_legacy_root_only
    try:
        await require_legacy_root_only(db, report_id)
    except PermissionError:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE") from None

    allowed_pls = scope.pl_scope.allowed_codes
    if allowed_pls is not None and not allowed_pls:
        return {"existing_controls": [], "general_suggestions": []}

    # Preload FMEA docs for all allowed product lines (not just current CAPA's PL)
    # SemanticSearchSource may retrieve cross-PL matches; doc_map must cover them
    fmea_query = select(FMEADocument)
    if scope.effective_factory_id:
        fmea_query = fmea_query.where(FMEADocument.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            fmea_query = fmea_query.where(FMEADocument.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            fmea_query = fmea_query.where(False)
    if allowed_pls is not None:
        fmea_query = fmea_query.where(FMEADocument.product_line_code.in_(allowed_pls))
    # admin (allowed_pls=None): load all FMEA docs
    fmea_result = await db.execute(fmea_query)
    fmea_docs = [
        {"fmea_id": f.fmea_id, "document_no": f.document_no, "graph_data": f.graph_data, "product_line_code": f.product_line_code, "factory_id": str(f.factory_id), "lock_version": f.lock_version}
        for f in fmea_result.scalars().all()
    ]

    linked_fmea = None
    if capa.fmea_ref_id:
        for doc in fmea_docs:
            if doc["fmea_id"] == capa.fmea_ref_id:
                linked_fmea = doc
                break

    embedding_provider = request.app.state.embedding_provider
    from app.services.agent import provider_adapter
    from app.services.agent.provider_adapter import ProviderNotConfiguredError
    try:
        pc = await provider_adapter.build_client(db)
    except ProviderNotConfiguredError:
        pc = None
    llm_timeout = getattr(request.app.state, "llm_timeout", None)
    pipeline = HybridRecommendationPipeline(db, pc, embedding_provider, llm_timeout=llm_timeout)

    context = RecommendationContext(
        capa_data={
            "d4_root_cause": capa.d4_root_cause or "",
            "d2_description": capa.d2_description or "",
            "fmea_ref_id": capa.fmea_ref_id,
            "fmea_node_id": capa.fmea_node_id,
            "product_line_code": capa.product_line_code,
            "report_id": capa.report_id,
        },
        user_product_lines=allowed_pls,
        stage="d5",
        factory_id=capa.factory_id,   # R13-修复：源查询按 factory_id 隔离
        fmea_docs=fmea_docs,
        linked_fmea=linked_fmea,
    )

    try:
        result = await pipeline.recommend(
            context,
            user=scope.user,
            report_id=report_id,
            factory_id=capa.factory_id,
            tenant_schema=tenant_schema(request),
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    await db.commit()
    await _authorize_capa_root(db, scope, report_id)
    await admit(db, "legacy")
    from app.services.capa_d4_material import require_legacy_candidate_bindings
    try:
        await require_legacy_candidate_bindings(db, result.source_bindings, actor=scope.user)
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    if result.blocked:
        raise HTTPException(
            status_code=422,
            detail={"blocked": True, "reason": "LLM credentials not configured",
                    "stages": [StageRunSchema(**s.__dict__).model_dump() for s in result.stages]},
        )

    existing_controls = []
    general_suggestions = []
    for c in result.items:
        control = c.to_d5_control_schema()
        if control:
            existing_controls.append(control)
        else:
            general_suggestions.append(c.to_d5_suggestion_schema())

    return {
        "stages": [StageRunSchema(**s.__dict__).model_dump() for s in result.stages],
        "existing_controls": existing_controls,
        "general_suggestions": general_suggestions,
    }


@router.get("/{report_id}/draft/capabilities")
async def draft_capabilities(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """获取当前 CAPA 报告可生成 AI 草稿的步骤列表"""
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if not capa:
        raise HTTPException(status_code=404, detail="CAPA 报告不存在")
    check_factory_access(capa.factory_id, scope)

    current_status = capa.status
    if current_status in ("ARCHIVED", "CLOSED", "D1_TEAM"):
        return {"available_steps": [], "current_step": current_status}

    # 根据当前状态返回可用步骤（仅 D2_DESCRIPTION ~ D8_CLOSURE）
    status_to_steps = {
        "D2_DESCRIPTION": ["d2"],
        "D3_INTERIM": ["d3"],
        "D4_ROOT_CAUSE": ["d4"],
        "D5_CORRECTION": ["d5"],
        "D6_VERIFICATION": ["d6"],
        "D7_PREVENTION": ["d7"],
        "D8_CLOSURE": ["d8"],
        # 新壳状态：无可用编辑步骤（D7 已冻结、D8 待审批冻结）
        "D7_COMPLETED": [],
        "D8_GATE_PENDING": [],
        "D8_APPROVAL_PENDING": [],
    }

    from app.services.capa_entry_switch import status as entry_status
    phase = (await entry_status(db)).state
    return {
        "available_steps": [step for step in status_to_steps.get(current_status, [])
            if step not in {"d4", "d5"} or phase == "legacy"],
        "current_step": current_status,
    }


@router.post("/{report_id}/draft/{step}", response_model=DraftResponse)
async def draft_capa_step(
    report_id: uuid.UUID,
    step: str,
    req: DraftRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """为指定步骤生成 AI 草稿"""
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    if step not in {"d2", "d3", "d4", "d5", "d6", "d7", "d8"}:
        raise HTTPException(status_code=400, detail="无效的步骤")
    result = await generate_draft(db, report_id, step, req, scope.user, request, scope=scope)
    return DraftResponse(**result)


@router.post("/{report_id}/lessons-learned", response_model=LessonsLearnedResponse)
async def get_capa_lessons(
    report_id: uuid.UUID,
    request: Request,
    req: LessonsLearnedRequest | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Get lessons learned recommendations for a newly created CAPA."""
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa_doc = await capa_service.get_capa(db, report_id)
    if capa_doc is None:
        raise HTTPException(status_code=404, detail="CAPA not found")
    check_factory_access(capa_doc.factory_id, scope)

    # Check FMEA VIEW permission since service may query FMEA sources
    fmea_level = await get_user_permission(scope.user, Module.FMEA, db)
    has_fmea_view = fmea_level >= PermissionLevel.VIEW

    embedding = getattr(request.app.state, "embedding_provider", None)
    service = LessonsLearnedService(db, embedding)
    try:
        result = await service.recommend(
            report_id, "capa", req.problem_description if req else None, scope.user,
            skip_fmea_sources=not has_fmea_view,
        )
        await db.commit()
        await service.require_current_release()
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE", headers={'Cache-Control': 'no-store'}) from None
    return JSONResponse(content=jsonable_encoder(result), headers={'Cache-Control': 'no-store'})


@router.post("/{report_id}/adopt-recommendation", response_model=AdoptResponse)
async def adopt_recommendation_ep(
    report_id: uuid.UUID, req: AdoptRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    from app.services.capa_entry_switch import admit
    await admit(db, 'legacy')
    check_product_line_access(capa.product_line_code, scope)
    try:
        adoption, field_value = await capa_verification_service.adopt_recommendation(db, capa, req, scope.user)
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    await _authorize_capa_root(db, scope, report_id)
    return AdoptResponse(adoption_id=adoption.adoption_id, d_step=req.d_step, field_value=field_value)


from app.schemas.capa_verification import VerificationSourceResponse, VerificationCreatedSourceResponse

async def _verification_source_response(db,scope,report_id,rec,created=False):
    from app.services.capa_verification_sources import known_origins,authorize_verifications
    try:
        await authorize_verifications(db,report_id,actor_id=scope.user.user_id)
        origins=await known_origins(db,report_id,rec.verification_id)
        response=(VerificationCreatedSourceResponse if created else VerificationSourceResponse).model_validate({
            **VerificationCreatedResponse.model_validate(rec).model_dump(),
            'known_source_origins':origins[rec.verification_id][1]})
        await authorize_verifications(db,report_id,actor_id=scope.user.user_id)
        return response
    except PermissionError:
        raise HTTPException(403,'Verification source unavailable') from None

@router.get("/{report_id}/d5-source-confirmation", response_model=D5SourceReview)
async def review_d5_source(
    report_id: uuid.UUID, request: Request, response: Response,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_d5_source_confirmation import review
    response.headers['Cache-Control'] = 'no-store'
    return await review(db, scope, report_id, request)


@router.post("/{report_id}/d5-source-confirmation")
async def confirm_d5_source(
    report_id: uuid.UUID, req: D5SourceConfirmation, request: Request,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_d5_source_confirmation import confirm
    from app.services.capa_review_guard import ReviewedContentLocked
    try:
        return await confirm(db, scope, report_id, request, req)
    except (PermissionError, LookupError):
        raise HTTPException(403, 'Source unavailable') from None
    except (ValueError, ReviewedContentLocked):
        raise HTTPException(409, 'Source confirmation changed') from None


@router.post("/{report_id}/root-cause-verifications", response_model=VerificationCreatedSourceResponse)
async def create_verification_ep(
    report_id: uuid.UUID, req: VerificationCreate, request: Request,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        rec = await capa_verification_service.create_verification(db, capa, req, scope.user, request=request)
    except SourceRevisionConflict:
        raise HTTPException(status_code=409, detail="Source revision conflict") from None
    except SourceUnavailable:
        raise HTTPException(status_code=403, detail="Source unavailable") from None
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except LookupError:
        raise HTTPException(status_code=404, detail="目标 FMEA 不存在")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _authorize_capa_root(db, scope, report_id)
    return await _verification_source_response(db,scope,report_id,rec,created=True)


@router.get("/{report_id}/root-cause-verifications", response_model=list[VerificationSourceResponse])
async def list_verifications_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        items = await capa_verification_service.list_verifications(db, capa, actor_id=scope.user.user_id)
    except PermissionError:
        await db.rollback()
        raise HTTPException(status_code=403, detail='Verification source unavailable') from None
    await _authorize_capa_root(db, scope, report_id)
    return [await _verification_source_response(db,scope,report_id,i) for i in items]


@router.patch("/{report_id}/root-cause-verifications/{vid}", response_model=VerificationSourceResponse)
async def update_verification_ep(
    report_id: uuid.UUID, vid: uuid.UUID, req: VerificationUpdate,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        rec = await capa_verification_service.update_verification(db, capa, vid, req, scope.user)
    except LookupError:
        raise HTTPException(status_code=404, detail="verification not found")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _authorize_capa_root(db, scope, report_id)
    return await _verification_source_response(db,scope,report_id,rec)


@router.post("/{report_id}/d7-node-actions", response_model=D7NodeActionResponse)
async def d7_record_action_ep(
    report_id: uuid.UUID, req: D7NodeActionCreate,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 fmea 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        rec = await capa_d7_action_service.record_d7_action(db, capa, req, scope.user)
    except LookupError:
        raise HTTPException(status_code=404, detail="目标 FMEA 不存在")
    except PermissionError:
        raise HTTPException(status_code=403, detail="目标 FMEA 跨工厂")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return D7NodeActionResponse.model_validate(rec)


@router.get("/{report_id}/d7-node-actions", response_model=list[D7NodeActionResponse])
async def d7_list_actions_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    # D7 action 行含 fmea_id/node_id/control 状态，属 FMEA 衍生数据——读也要 FMEA VIEW（与 POST 对齐，防 CAPA-only 用户绕过 FMEA 权限读 D7 元数据）
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 fmea 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    items = await capa_d7_action_service.list_d7_actions(db, capa)
    return [D7NodeActionResponse.model_validate(i) for i in items]


@router.post("/{report_id}/d7-auto-fill", response_model=D7AutoFillResponse)
async def d7_auto_fill_ep(
    report_id: uuid.UUID, req: D7AutoFillRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 fmea 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        rec, info = await capa_d7_action_service.auto_fill_d7(db, capa, req, scope.user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError:
        raise HTTPException(status_code=404, detail="目标 FMEA 不存在")
    except PermissionError:
        raise HTTPException(status_code=403, detail="目标 FMEA 跨工厂")
    except ConflictError:
        raise HTTPException(status_code=409, detail="已自动回填")
    return D7AutoFillResponse(action_id=rec.action_id,
                              prevention_control_node_id=info["prevention_control_node_id"],
                              prevention_control_name_after=info["prevention_control_name_after"],
                              is_new_control=info["is_new_control"])


@router.post("/{report_id}/sink-knowledge")
async def sink_knowledge(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Manual knowledge resink for closed CAPA (D8_CLOSURE / ARCHIVED)."""
    from app.services.knowledge_sink_service import (
        KnowledgeSinkBlockedError,
        KnowledgeSinkFailedError,
        sink_capa_on_close,
    )

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    if capa.status not in (EightDState.D8_CLOSURE.value, EightDState.ARCHIVED.value):
        raise HTTPException(
            status_code=400,
            detail="仅 D8_CLOSURE / ARCHIVED 状态可手动重沉淀",
        )
    try:
        entry = await sink_capa_on_close(db, capa, scope.user.user_id, manual=True)
        await db.commit()
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except KnowledgeSinkBlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "blocked",
                "reason": "llm_unavailable",
                "message": str(e),
            },
        )
    except KnowledgeSinkFailedError as e:
        raise HTTPException(
            status_code=422,
            detail={
                "outcome": "failed",
                "reason": "llm_failed",
                "message": str(e),
            },
        )
    return {
        "entry_id": str(entry.entry_id),
        "source_type": entry.source_type,
        "source_id": str(entry.source_id),
        "document_no": entry.document_no,
        "title": entry.title,
        "embedding_status": entry.embedding_status,
        "content_hash": entry.content_hash,
        "llm_status": entry.llm_status,
    }


from app.schemas.capa_ppt import PptExportRequest

@router.post("/{report_id}/ppt-export")
async def export_ppt(
    report_id: uuid.UUID,
    request: Request,
    body: PptExportRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(404, "CAPA 不存在")
    check_product_line_access(capa.product_line_code, scope)
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.CREATE:  # engineer+（L2=CREATE，seed quality_engineer capa=2）
        raise HTTPException(403, "生成权限不足（需 engineer+）")
    if capa.status not in (EightDState.D8_CLOSURE.value, EightDState.ARCHIVED.value):
        raise HTTPException(400, "8D 未关闭，不可生成 PPT")

    # 预生成 export 元数据
    export_id = uuid.uuid4()
    generated_at = datetime.now(UTC)
    version = generated_at.strftime("%Y%m%dT%H%M%SZ")
    tenant = tenant_schema(request)

    # 解析 LLM provider client（None = 未配置）
    local_mode = body is not None and body.review_mode == 'local'
    pc = None
    if not local_mode:
        try:
            pc = await provider_adapter.build_client(db)
        except provider_adapter.ProviderNotConfiguredError:
            pc = None

    # 审查闭环 + 渲染：审查闭环异常（非 LLM 缺失）/ 渲染失败均属故事 §92 FAILED 条件 → 500，不落 export
    try:
        from app.services.capa_d4_material import material_version
        export_material_version = await material_version(db, report_id)
        content, review = await capa_ppt_review_service.review_and_correct(
            db, report_id, pc, tenant, scope=scope,
        )
        if local_mode:
            review.report = {**(review.report or {}), 'model_review': 'NOT_EXECUTED', 'reason': 'explicit_local_rules'}
        # 最终渲染一次（审查后 review_status 已知）
        meta = capa_ppt_service.ExportMeta(
            export_id=export_id, version=version,
            generated_at=generated_at, generated_by=scope.user.user_id,
        )
        pptx_bytes = capa_ppt_service.render_pptx(content, meta, review.status, review.rounds)
    except PermissionError:
        raise HTTPException(403, "D5_FULL_MATERIAL_UNAVAILABLE")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(500, "PPT 生成失败（审查闭环异常或渲染失败）")

    # 写 capa_ppt_export + PPT_GENERATED 审计
    export = CapaPptExport(
        export_id=export_id, capa_id=report_id, factory_id=capa.factory_id,
        tenant_schema=tenant, generated_at=generated_at, generated_by=scope.user.user_id,
        version=version, file_url=None,
        review_status=review.status, review_rounds=review.rounds, review_report=review.report,
    )
    db.add(export)
    db.add(AuditLog(
        table_name="capa_eightd", record_id=report_id, action="PPT_GENERATED",
        changed_fields={"export_id": str(export_id), "version": version,
                        "review_status": review.status, "review_rounds": review.rounds},
        operated_by=scope.user.user_id, factory_id=capa.factory_id, tenant_schema=tenant,
    ))
    await db.commit()

    await _authorize_capa_root(db, scope, report_id)
    if await material_version(db, report_id) != export_material_version:
        raise HTTPException(403, "D4_MATERIAL_UNAVAILABLE")
    try:
        await capa_ppt_service.authorize_ppt_material(db,report_id,scope=scope)
    except PermissionError:
        raise HTTPException(403,'PPT_MATERIAL_UNAVAILABLE',headers={'Cache-Control':'no-store'}) from None
    headers = {
        "Cache-Control": "no-store",
        "X-PPT-Review-Status": review.status,
        "X-PPT-Review-Rounds": str(review.rounds),
        "X-PPT-Export-Id": str(export_id),
    }
    return pptx_response(pptx_bytes, f"8D_{capa.document_no}_{version}.pptx", headers)


@router.get("/{report_id}/ppt-exports/{export_id}", response_model=PptExportDetailResponse)
async def get_ppt_export(
    report_id: uuid.UUID,
    export_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(404, "CAPA 不存在")
    check_factory_access(capa.factory_id, scope)
    check_product_line_access(capa.product_line_code, scope)
    try:
        export = await capa_ppt_service.get_export(db, export_id, report_id,scope=scope)
    except PermissionError:
        raise HTTPException(403,'PPT_MATERIAL_UNAVAILABLE',headers={'Cache-Control':'no-store'}) from None
    if export is None:
        raise HTTPException(404, "PPT 生成记录不存在")
    response.headers['Cache-Control']='no-store'
    return PptExportDetailResponse(
        export_id=str(export.export_id), capa_id=str(export.capa_id),
        generated_at=export.generated_at, generated_by=str(export.generated_by),
        version=export.version, review_status=export.review_status,
        review_rounds=export.review_rounds, review_report=export.review_report,
    )


# ===== D3 Containment endpoints (US-E2E-01.1 Task 6) =====


def _d3_check_scope(entity, scope: RequestScope):
    """Wrap factory/product-line checks to raise 404 (information hiding)."""
    try:
        if (
            scope.effective_factory_id is not None
            and entity.factory_id != scope.effective_factory_id
        ):
            raise HTTPException(status_code=404, detail="8D report not found")
        check_factory_access(entity.factory_id, scope)
        check_product_line_access(getattr(entity, "product_line_code", None), scope)
    except HTTPException:
        raise HTTPException(status_code=404, detail="8D report not found")


def _assert_d3_stage(capa: CAPAEightD):
    if capa.status != EightDState.D3_INTERIM.value:
        raise HTTPException(status_code=400, detail="仅 D3 阶段可操作")


@router.post("/{report_id}/d3/import", response_model=D3ImportResponse)
async def d3_import_ep(
    report_id: uuid.UUID, req: D3ImportRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)
    try:
        result = await capa_d3_containment_service.import_containment_data(
            db, capa.report_id, scope.user, req.model_dump(),
            expected_scope=(capa.factory_id, capa.product_line_code),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return D3ImportResponse(**result)


D3_RUN_PAGE_BYTES = 128 * 1024
D3_SNAPSHOT_PAGE_BYTES = 2 * 1024 * 1024


async def _d3_page(db, query, model, byte_limit, *json_fields):
    # Check JSONB in PostgreSQL before decoding the page into Python. These
    # payloads are immutable. Include metadata in the exact wire-size check.
    size = sum(func.octet_length(field.cast(Text)) for field in json_fields)
    page = query.with_only_columns(size.label("bytes")).subquery()
    if (await db.scalar(select(func.sum(page.c.bytes))) or 0) > byte_limit:
        raise HTTPException(413, "D3_RESPONSE_LIMIT")
    items = await db.scalars(query)
    body = b"[" + b",".join(model.model_validate(item).model_dump_json().encode() for item in items) + b"]"
    if len(body) > byte_limit:
        raise HTTPException(413, "D3_RESPONSE_LIMIT")
    return Response(body, media_type="application/json")


@router.get("/{report_id}/d3/runs", response_model=list[D3RunResponse])
async def d3_list_runs_ep(
    report_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=50),
    offset: int = Query(0, ge=0, le=50),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    query = (
        select(CapaD3ImportRun)
        .where(CapaD3ImportRun.in_scope(capa))
        .order_by(CapaD3ImportRun.created_at, CapaD3ImportRun.run_id)
        .limit(limit).offset(offset)
    )
    return await _d3_page(
        db, query, D3RunResponse, D3_RUN_PAGE_BYTES,
        CapaD3ImportRun.analysis_context, CapaD3ImportRun.imported_types,
    )


async def _resolve_d3_run(
    db: AsyncSession, capa: CAPAEightD, run_id: uuid.UUID | None
) -> CapaD3ImportRun | None:
    selector = CapaD3ImportRun.run_id == run_id if run_id else CapaD3ImportRun.is_current.is_(True)
    return await db.scalar(select(CapaD3ImportRun).where(CapaD3ImportRun.in_scope(capa), selector))


@router.get("/{report_id}/d3/snapshots", response_model=list[D3SnapshotResponse])
async def d3_list_snapshots_ep(
    report_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(None),
    limit: int = Query(4, ge=1, le=4),
    offset: int = Query(0, ge=0, le=4),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    target_run = await _resolve_d3_run(db, capa, run_id)
    if target_run is None:
        return []
    query = (
        select(CapaD3ContainmentSnapshot)
        .where(CapaD3ContainmentSnapshot.run_id == target_run.run_id)
        .order_by(CapaD3ContainmentSnapshot.created_at, CapaD3ContainmentSnapshot.snapshot_type)
        .limit(limit).offset(offset)
    )
    return await _d3_page(
        db, query, D3SnapshotResponse, D3_SNAPSHOT_PAGE_BYTES,
        CapaD3ContainmentSnapshot.payload,
    )


@router.get("/{report_id}/d3/report", response_model=D3ReportResponse)
async def d3_get_report_ep(
    report_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    target_run = await _resolve_d3_run(db, capa, run_id)
    if target_run is None:
        raise HTTPException(status_code=404, detail="当前导入运行不存在")
    # Spec §7: GET returns the "当前代报告" = the is_current=true report (what the
    # D3→D4 gate also reads). A failed/superseded retry does NOT switch current
    # (spec §4.3), so the still-valid current report stays visible. When no current
    # exists yet (first attempt failed before any success), fall back to the latest
    # attempt so the UI can surface the failure + retry.
    current_report = await db.scalar(
        select(CapaD3ImpactReport)
        .where(
            CapaD3ImpactReport.run_id == target_run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    latest_attempt = await db.scalar(
        select(CapaD3ImpactReport)
        .where(CapaD3ImpactReport.run_id == target_run.run_id)
        .order_by(CapaD3ImpactReport.created_at.desc())
        .limit(1)
    )
    report = current_report or latest_attempt
    if report is None:
        raise HTTPException(status_code=404, detail="D3 影响报告不存在")
    resp = D3ReportResponse.model_validate(report)
    shipment_status = (target_run.analysis_context or {}).get("shipment_source_status")
    if shipment_status:
        resp.source_availability = {"shipment": shipment_status}
        if shipment_status == "unavailable":
            resp.unresolved_sources = ["shipment"]
    # If the current (valid) report differs from the newest attempt and that
    # newest attempt failed/superseded, surface it so the UI shows a retry banner
    # without hiding the still-valid current data.
    if (
        current_report is not None
        and latest_attempt is not None
        and latest_attempt.report_id != current_report.report_id
        and latest_attempt.status in ("failed", "superseded")
    ):
        resp.latest_attempt_status = latest_attempt.status
        resp.latest_attempt_error = latest_attempt.error
    return resp


@router.post("/{report_id}/d3/report")
async def d3_generate_report_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)

    current_run = await _resolve_d3_run(db, capa, None)
    if current_run is None:
        raise HTTPException(status_code=400, detail="需先导入遏制数据")

    # 1. Already running -> 202
    running_report = await db.scalar(
        select(CapaD3ImpactReport)
        .where(
            CapaD3ImpactReport.run_id == current_run.run_id,
            CapaD3ImpactReport.status == "running",
        )
    )
    if running_report is not None:
        retry_after = capa_d3_containment_service.RETRY_AFTER_SECONDS
        return JSONResponse(
            status_code=202,
            content={"report_id": str(running_report.report_id), "status": "running"},
            headers={"Retry-After": str(retry_after)},
        )

    # 2. POST = manual regeneration (per spec §7: "手动重生成当前 run 报告（重试）").
    #    Any existing done/failed/superseded report is demoted (is_current=false) by the
    #    service's 4-step promotion when the new report succeeds. Running → 202 (above).
    #    No early-return of the existing done report.
    result = await capa_d3_containment_service.generate_impact_report(
        db, current_run.run_id, scope.user
    )
    if result["status"] == "blocked":
        raise HTTPException(
            status_code=422,
            detail={"blocked": True, "message": "LLM 凭证未配置，报告生成被阻断"},
        )
    if result["status"] == "running":
        retry_after = result.get("retry_after", capa_d3_containment_service.RETRY_AFTER_SECONDS)
        return JSONResponse(
            status_code=202,
            content={"report_id": str(result["report_id"]), "status": "running"},
            headers={"Retry-After": str(retry_after)},
        )

    # done / failed / superseded -> return the report row
    report_id_out = result.get("report_id")
    if report_id_out:
        report = await db.get(CapaD3ImpactReport, uuid.UUID(report_id_out))
    else:
        report = await db.scalar(
            select(CapaD3ImpactReport)
            .where(CapaD3ImpactReport.run_id == current_run.run_id)
            .order_by(CapaD3ImpactReport.created_at.desc())
            .limit(1)
        )
    if report is None:
        raise HTTPException(status_code=404, detail="D3 影响报告不存在")
    return D3ReportResponse.model_validate(report)
"""D3 Advice endpoint implementation to append to capa.py"""

# ===== D3 Advice endpoints (US-E2E-01.1 Task 8) =====


@router.post("/{report_id}/d3/advice")
async def d3_generate_advice_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    """POST /d3/advice: Generate AI advice for a CAPA's current impact report."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)

    # Find current run -> current report
    current_run = await _resolve_d3_run(db, capa, None)
    if current_run is None:
        raise HTTPException(status_code=400, detail="需先导入遏制数据")

    current_report = await db.scalar(
        select(CapaD3ImpactReport)
        .where(
            CapaD3ImpactReport.run_id == current_run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    if current_report is None:
        raise HTTPException(status_code=400, detail="需先生成影响报告")

    # 1. Already running -> 202
    running_gen = await db.scalar(
        select(CapaD3AdviceGeneration)
        .where(
            CapaD3AdviceGeneration.report_id == current_report.report_id,
            CapaD3AdviceGeneration.status == "running",
        )
    )
    if running_gen is not None:
        retry_after = capa_d3_containment_service.RETRY_AFTER_SECONDS
        return JSONResponse(
            status_code=202,
            content={"generation_id": str(running_gen.generation_id), "status": "running"},
            headers={"Retry-After": str(retry_after)},
        )

    # 2. POST = manual regeneration (per spec §7: "手动重生成当前 run 建议（重试）").
    #    Any existing done/failed generation is demoted by the service's 5-step
    #    promotion when the new generation succeeds. Running → 202 (above).
    #    No early-return of the existing done generation.
    result = await capa_d3_containment_service.generate_advice(
        db, capa.report_id, current_report.report_id, scope.user, None
    )
    if result["status"] == "blocked":
        raise HTTPException(
            status_code=422,
            detail={"blocked": True, "message": "LLM 凭证未配置，建议生成被阻断"},
        )
    if result["status"] == "running":
        retry_after = result.get("retry_after", capa_d3_containment_service.RETRY_AFTER_SECONDS)
        return JSONResponse(
            status_code=202,
            content={"generation_id": str(result["generation_id"]), "status": "running"},
            headers={"Retry-After": str(retry_after)},
        )

    # done / failed -> return advice list (done) or failed status
    gen_id = result.get("generation_id")
    if gen_id:
        gen = await db.get(CapaD3AdviceGeneration, uuid.UUID(str(gen_id)))
        if gen and gen.status == "done":
            return await _build_advice_response(db, gen)
        if gen and gen.status == "failed":
            return D3AdviceResponse(advice=[], status="failed", error=gen.error)

    # failed generation without a retrievable gen row
    return D3AdviceResponse(advice=[], status="failed", error=result.get("error"))


@router.get("/{report_id}/d3/advice", response_model=D3AdviceResponse)
async def d3_get_advice_ep(
    report_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    """GET /d3/advice: Return current generation's advice list with provenance and adoption status.
    Optional run_id queries a specific (historical) run's report/generation."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)

    target_run = await _resolve_d3_run(db, capa, run_id)
    if target_run is None:
        return D3AdviceResponse(advice=[])

    current_report = await db.scalar(
        select(CapaD3ImpactReport)
        .where(
            CapaD3ImpactReport.run_id == target_run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    if current_report is None:
        return D3AdviceResponse(advice=[])

    # Spec §7: GET returns the "当前 advice generation" = the is_current=true
    # generation (what the D3→D4 gate also reads). A failed retry does NOT switch
    # current (spec §4.4), so the still-valid current advice stays visible. When no
    # current exists yet (first attempt failed before any success), fall back to the
    # latest attempt so the UI can surface the failure + retry.
    current_gen = await db.scalar(
        select(CapaD3AdviceGeneration)
        .where(
            CapaD3AdviceGeneration.report_id == current_report.report_id,
            CapaD3AdviceGeneration.is_current == True,
        )
    )
    latest_gen = await db.scalar(
        select(CapaD3AdviceGeneration)
        .where(CapaD3AdviceGeneration.report_id == current_report.report_id)
        .order_by(CapaD3AdviceGeneration.created_at.desc())
        .limit(1)
    )
    gen = current_gen or latest_gen
    if gen is None:
        return D3AdviceResponse(advice=[])

    resp = await _build_advice_response(db, gen)
    # If the current (valid) generation differs from the newest attempt and that
    # newest attempt failed, surface it so the UI shows a retry banner without
    # hiding the still-valid current advice.
    if (
        current_gen is not None
        and latest_gen is not None
        and latest_gen.generation_id != current_gen.generation_id
        and latest_gen.status == "failed"
    ):
        resp.latest_attempt_status = "failed"
        resp.latest_attempt_error = latest_gen.error
    return resp


async def _build_advice_response(db: AsyncSession, gen: CapaD3AdviceGeneration) -> D3AdviceResponse:
    """Build D3AdviceResponse from a current advice generation."""
    advice_rows = (
        await db.execute(
            select(CapaD3AiAdvice).where(
                CapaD3AiAdvice.generation_id == gen.generation_id
            )
        )
    ).scalars().all()

    # Fetch adoption status for each advice
    advice_ids = [a.advice_id for a in advice_rows]
    adoptions = {}
    if advice_ids:
        adoption_rows = (
            await db.execute(
                select(CapaD3AdviceAdoption).where(
                    CapaD3AdviceAdoption.advice_id.in_(advice_ids)
                )
            )
        ).scalars().all()
        for ad in adoption_rows:
            adoptions[ad.advice_id] = ad.decision

    items = []
    for a in advice_rows:
        provenance = [
            ProvenanceEntry(
                source_type=p["source_type"],
                snapshot_id=uuid.UUID(p["snapshot_id"]) if p.get("snapshot_id") else None,
                record_key=p["record_key"],
                stage=p.get("stage", "llm_advice"),
            )
            for p in (a.source_provenance or [])
        ]
        items.append(
            D3AdviceItem(
                advice_id=a.advice_id,
                advice_type=a.advice_type,
                advice_text=a.advice_text,
                source_provenance=provenance,
                target_batch_refs=a.target_batch_refs,
                adoption_status=adoptions.get(a.advice_id),
            )
        )

    return D3AdviceResponse(
        advice=items,
        status=gen.status if gen.status in ("done", "failed") else "done",
        error=gen.error if gen.status == "failed" else None,
    )


# ===== D3 Advice Adoption endpoints (US-E2E-01.1 Task 9) =====


@router.post("/{report_id}/d3/advice/{advice_id}/decision")
async def d3_decision_advice_ep(
    report_id: uuid.UUID,
    advice_id: uuid.UUID,
    req: D3DecisionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /d3/advice/{advice_id}/decision: Adopt or reject an advice item."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)

    try:
        result = await capa_d3_containment_service.adopt_advice(
            db, report_id, advice_id, req.decision, req.adopted_text, scope.user
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except IntegrityError:
        # CHECK constraint: rejected requires NULL adopted_text
        raise HTTPException(
            status_code=400, detail="rejected decision requires adopted_text to be null"
        )

    await db.commit()
    return {"adoption_id": result["adoption_id"]}


@router.get("/{report_id}/d3/adoptions", response_model=list[D3AdoptionResponse])
async def d3_list_adoptions_ep(
    report_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """GET /d3/adoptions: Return list of adoptions for the selected run's generation."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)

    target_run = await _resolve_d3_run(db, capa, run_id)
    if target_run is None:
        return []

    current_report = await db.scalar(
        select(CapaD3ImpactReport).where(
            CapaD3ImpactReport.run_id == target_run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    if current_report is None:
        return []

    current_gen = await db.scalar(
        select(CapaD3AdviceGeneration).where(
            CapaD3AdviceGeneration.report_id == current_report.report_id,
            CapaD3AdviceGeneration.is_current == True,
        )
    )
    if current_gen is None:
        return []

    # Get advice IDs for this generation
    advice_rows = (
        await db.execute(
            select(CapaD3AiAdvice.advice_id).where(
                CapaD3AiAdvice.generation_id == current_gen.generation_id
            )
        )
    ).scalars().all()

    if not advice_rows:
        return []

    # Get adoptions for these advice IDs
    adoptions = (
        await db.execute(
            select(CapaD3AdviceAdoption).where(
                CapaD3AdviceAdoption.advice_id.in_(advice_rows)
            )
        )
    ).scalars().all()

    return [D3AdoptionResponse.model_validate(a) for a in adoptions]


# ===== D3 Execution endpoints (US-E2E-01.1 Task 10) =====


@router.post("/{report_id}/d3/execution")
async def d3_record_execution_ep(
    report_id: uuid.UUID,
    req: D3ExecutionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /d3/execution: Record a containment execution.

    Note: Uses report_id as both CAPA ID and URL parameter.
    """
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)

    try:
        # Find current report
        current_run = await _resolve_d3_run(db, capa, None)
        if current_run is None:
            raise HTTPException(status_code=400, detail="需先导入遏制数据")

        current_report = await db.scalar(
            select(CapaD3ImpactReport).where(
                CapaD3ImpactReport.run_id == current_run.run_id,
                CapaD3ImpactReport.is_current == True,
            )
        )
        if current_report is None:
            raise HTTPException(status_code=400, detail="需先生成影响报告")

        # First param is capa_id, second is report_id
        result = await capa_d3_containment_service.record_execution(
            db, capa.report_id, current_report.report_id, scope.user, req.model_dump()
        )
        # Re-fetch to get full data
        execution = await db.get(CapaD3Execution, uuid.UUID(result["execution_id"]))
        await db.commit()
        return D3ExecutionResponse.model_validate(execution)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.patch("/{report_id}/d3/execution/{execution_id}")
async def d3_update_execution_ep(
    report_id: uuid.UUID,
    execution_id: uuid.UUID,
    req: D3ExecutionUpdateRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """PATCH /d3/execution/{id}: Update execution status/text/evidence."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    from app.services.capa_review_guard import lock_capa_parent
    try:
        capa = await lock_capa_parent(db, report_id, actor_id=scope.user.user_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found") from None
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    _assert_d3_stage(capa)

    try:
        from app.services.capa_d4_material import bump_material

        await capa_d3_containment_service.update_execution(
            db, report_id, execution_id, scope.user, req.model_dump(exclude_unset=True)
        )
        await bump_material(db, report_id)
        await db.commit()
        execution = await db.get(CapaD3Execution, execution_id)
        return D3ExecutionResponse.model_validate(execution)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

@router.get("/{report_id}/d3/executions", response_model=list[D3ExecutionResponse])
async def d3_list_executions_ep(
    report_id: uuid.UUID,
    run_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """GET /d3/executions: List executions for current report.
    Optional run_id queries a specific (historical) run's report executions."""
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 VIEW 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)

    target_run = await _resolve_d3_run(db, capa, run_id)
    if target_run is None:
        return []

    current_report = await db.scalar(
        select(CapaD3ImpactReport).where(
            CapaD3ImpactReport.run_id == target_run.run_id,
            CapaD3ImpactReport.is_current == True,
        )
    )
    if current_report is None:
        return []

    executions = (
        await db.execute(
            select(CapaD3Execution)
            .where(CapaD3Execution.report_id == current_report.report_id)
            .order_by(CapaD3Execution.created_at)
        )
    ).scalars().all()

    return [D3ExecutionResponse.model_validate(e) for e in executions]


# ===== D8 Doc Update Gate endpoints (US-E2E-01.7 Task 5) =====


def _assert_d8_gate_stage(capa: CAPAEightD):
    if capa.status in (EightDState.D8_CLOSURE.value, EightDState.ARCHIVED.value):
        from app.services.capa_review_guard import ReviewedContentLocked
        raise ReviewedContentLocked()
    if capa.status != EightDState.D8_GATE_PENDING.value:
        raise HTTPException(status_code=400, detail="仅 D8_GATE_PENDING 阶段可操作")


async def _load_capa_for_doc_gate(
    report_id: uuid.UUID, db: AsyncSession, scope: RequestScope, min_level: PermissionLevel
) -> CAPAEightD:
    if await get_user_permission(scope.user, Module.CAPA, db) < min_level:
        raise HTTPException(
            status_code=403,
            detail=f"需要 capa 模块的 {min_level.name} 权限",
        )
    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None:
        raise HTTPException(status_code=404, detail="8D report not found")
    _d3_check_scope(capa, scope)
    try:
        return await current_capa_actor_target(db, scope.user.user_id, report_id, min_level)
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"需要 capa 模块的 {min_level.name} 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")


@router.post("/{report_id}/doc-gate/impact")
async def doc_gate_impact_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /doc-gate/impact: generate LLM impact analysis (explicit, not in advance)."""
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.EDIT)
    _assert_d8_gate_stage(capa)
    try:
        result = await capa_doc_gate_service.generate_impact_analysis(
            db, capa, scope.user.user_id
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except ValueError as e:
        if "BLOCKED" in str(e):
            raise HTTPException(
                status_code=422, detail={"blocked": True, "message": str(e)}
            )
        raise HTTPException(status_code=400, detail=str(e))
    return result


@router.get("/{report_id}/doc-gate/impact")
async def doc_gate_get_impact_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """GET /doc-gate/impact: latest analysis (incl failed)."""
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.VIEW)
    result = await capa_doc_gate_service.get_latest_analysis(db, capa, scope.user.user_id)
    if result is None:
        raise HTTPException(status_code=404, detail="尚未生成影响分析")
    return result


@router.post("/{report_id}/doc-gate/audit")
async def doc_gate_audit_ep(
    report_id: uuid.UUID,
    body: dict | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /doc-gate/audit: run version-diff + key-point coverage audit."""
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.EDIT)
    _assert_d8_gate_stage(capa)
    try:
        result = await capa_doc_gate_service.run_audit(db, capa, scope.user.user_id,manual_command=body)
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except capa_doc_gate_service.ManualDecisionConflict:
        raise HTTPException(status_code=409,detail="Manual decision material changed") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Serialize UUID fields for JSON
    for a in result.get("audits", []):
        if "doc_id" in a and a["doc_id"] is not None:
            a["doc_id"] = str(a["doc_id"])
    return result


@router.get("/{report_id}/doc-gate/audit")
async def doc_gate_get_audit_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """GET /doc-gate/audit: latest audit_run rows for current analysis."""
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgAudit

    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.VIEW)
    analysis = await db.scalar(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id,
            CapaDocgAnalysis.is_current == True,
        )
    )
    if analysis is None:
        raise HTTPException(status_code=404, detail="尚未生成影响分析")
    # Latest audit_run_id by audited_at
    latest_run = await db.scalar(
        select(CapaDocgAudit.audit_run_id)
        .where(CapaDocgAudit.analysis_id == analysis.analysis_id)
        .order_by(CapaDocgAudit.audited_at.desc())
        .limit(1)
    )
    if latest_run is None:
        return {"audit_run_id": None, "audits": []}
    rows = (
        await db.execute(
            select(CapaDocgAudit).where(
                CapaDocgAudit.analysis_id == analysis.analysis_id,
                CapaDocgAudit.audit_run_id == latest_run,
            )
        )
    ).scalars().all()
    return {
        "audit_run_id": str(latest_run),
        "audits": [
            {
                "doc_type": r.doc_type,
                "doc_id": str(r.doc_id),
                "doc_name": r.doc_name,
                "status": r.status,
                "version_bump": r.version_bump,
                "covered_count": r.covered_count,
                "total_count": r.total_count,
                "coverage": r.coverage,
                "version_before": r.version_before,
                "version_after": r.version_after,
            }
            for r in rows
        ],
    }


@router.post("/{report_id}/doc-gate/defer")
async def doc_gate_defer_ep(
    report_id: uuid.UUID,
    body: DeferRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /doc-gate/defer: record deferred decision (still blocks gate)."""
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.EDIT)
    _assert_d8_gate_stage(capa)
    try:
        owner_id = uuid.UUID(body.owner_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="owner_id 非法")
    try:
        result = await capa_doc_gate_service.record_defer(
            db, capa, body.reason, owner_id, body.deadline, scope.user.user_id,manual_command=body.model_dump(mode="json",include={'operation_key','expected_material_version','expected_analysis_id'},exclude_none=True)
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except capa_doc_gate_service.ManualDecisionConflict:
        raise HTTPException(status_code=409,detail="Manual decision material changed") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return result


@router.post("/{report_id}/doc-gate/confirm-no-affected")
async def doc_gate_confirm_no_affected_ep(
    report_id: uuid.UUID,
    body: CAPAConfirmNoAffected | None = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /doc-gate/confirm-no-affected: engineer confirms empty affected_docs."""
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.EDIT)
    _assert_d8_gate_stage(capa)
    try:
        result = await capa_doc_gate_service.confirm_no_affected(
            db, capa, scope.user.user_id, body.reason if body else None,
            manual_command=body.model_extra if body else None,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except capa_doc_gate_service.ManualDecisionConflict:
        raise HTTPException(status_code=409,detail="Manual decision material changed") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return result


@router.get("/{report_id}/doc-gate/decision", response_model=DocGateDecisionResponse)
async def doc_gate_get_decision_ep(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """GET /doc-gate/decision: latest decision for current analysis."""
    from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgDecision

    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.VIEW)
    analysis = await db.scalar(
        select(CapaDocgAnalysis).where(
            CapaDocgAnalysis.capa_id == capa.report_id,
            CapaDocgAnalysis.is_current == True,
        )
    )
    if analysis is None:
        return DocGateDecisionResponse(decision=None)
    dec = await db.scalar(
        select(CapaDocgDecision)
        .where(CapaDocgDecision.analysis_id == analysis.analysis_id)
        .order_by(CapaDocgDecision.revision.desc(), CapaDocgDecision.decided_at.desc())
        .limit(1)
    )
    if dec is None:
        return DocGateDecisionResponse(decision=None)
    return DocGateDecisionResponse(
        decision=dec.decision,
        no_affected_confirmed=dec.no_affected_confirmed,
        version_snapshot=dec.version_snapshot or [],
        revision=dec.revision,
        defer_reason=dec.defer_reason,
        defer_owner=str(dec.defer_owner) if dec.defer_owner else None,
        defer_deadline=str(dec.defer_deadline) if dec.defer_deadline else None,
        waiver_reason=dec.waiver_reason,
        waiver_items=dec.waiver_items,
        decided_at=dec.decided_at.isoformat() if dec.decided_at else None,
    )


@router.post("/{report_id}/doc-gate/waiver")
async def doc_gate_waiver_ep(
    report_id: uuid.UUID,
    body: WaiverRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """POST /doc-gate/waiver: manager-authorized structured waiver for blocked_modify.

    Only waives exact CP modify keypoints that the latest blocked audit left
    uncovered AND that are still absent from the live latest CP version. Other
    docs remain under C8. Requires APPROVE. Audited via DOC_GATE_WAIVER.
    """
    capa = await _load_capa_for_doc_gate(report_id, db, scope, PermissionLevel.APPROVE)
    _assert_d8_gate_stage(capa)
    try:
        result = await capa_doc_gate_service.record_gate_waiver(
            db,
            capa,
            body.reason,
            [item.model_dump() for item in body.items],
            scope.user.user_id,manual_command=body.model_dump(mode="json",include={'operation_key','expected_material_version','expected_analysis_id'},exclude_none=True),
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 APPROVE 权限")
    except LookupError:
        raise HTTPException(status_code=404, detail="8D report not found")
    except capa_doc_gate_service.ManualDecisionConflict:
        raise HTTPException(status_code=409,detail="Manual decision material changed") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return result



@router.post("/{report_id}/lateral-diffusion/decide")
async def decide_lateral_route(
    report_id: uuid.UUID,
    req: LateralDecisionRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.schemas.capa_lateral_diffusion import LateralDecisionRequest
    from app.services.capa_lateral_diffusion_service import (
        ConflictError as LateralConflictError,
        decide_lateral,
    )

    # re-validate body type for runtime import order
    if not isinstance(req, LateralDecisionRequest):
        req = LateralDecisionRequest.model_validate(req)

    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(status_code=404, detail="8D report not found")
    check_product_line_access(capa.product_line_code, scope)

    try:
        out = await decide_lateral(db, report_id, req, scope.user.user_id)
        await db.commit()
        return out
    except LateralConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        msg = str(e)
        if "not found" in msg or "no lateral check" in msg:
            raise HTTPException(status_code=404, detail=msg)
        if "no similar products" in msg:
            raise HTTPException(status_code=422, detail=msg)
        raise HTTPException(status_code=400, detail=msg)


@router.post("/{report_id}/lateral-diffusion/rerun")
async def rerun_lateral_route(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.services.capa_lateral_diffusion_service import (
        ConflictError as LateralConflictError,
        LateralBlockedError,
        LateralFailedError,
        rerun_lateral,
    )

    level = await get_user_permission(scope.user, Module.CAPA, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 capa 模块的 EDIT 权限")

    await _authorize_capa_root(db, scope, report_id)
    capa = await capa_service.get_capa(db, report_id)
    if capa is None or not is_factory_visible(capa.factory_id, scope):
        raise HTTPException(status_code=404, detail="8D report not found")
    check_product_line_access(capa.product_line_code, scope)

    try:
        out = await rerun_lateral(db, report_id, scope.user.user_id)
        await db.commit()
        return out
    except PermissionError:
        raise HTTPException(status_code=403, detail="D4_MATERIAL_UNAVAILABLE") from None
    except LateralBlockedError as e:
        raise HTTPException(
            status_code=422,
            detail={"outcome": "blocked", "stage": "lateral_diffusion", "message": str(e)},
        )
    except LateralFailedError as e:
        raise HTTPException(
            status_code=422,
            detail={"outcome": "failed", "stage": "lateral_diffusion", "message": str(e)},
        )
    except LateralConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))




async def _d5_staff_response(db, scope, report_id, proposal_id, operation, request):
    from app.core.tenant_transaction import TenantUnavailable
    from app.services.capa_d5_proposals import staff_action
    from app.services.agent_runtime.control_authority_fence import ControlFenceBusy
    from app.services.capa_review_guard import ReviewedContentLocked
    from sqlalchemy.exc import DBAPIError
    headers = {'Cache-Control': 'no-store'}
    try:
        result = await staff_action(db, scope, report_id, proposal_id, operation=operation,
            operation_key=request.operation_key,
            value=request.final_text if operation == 'adopt' else request.reason)
    except (PermissionError, LookupError, TenantUnavailable):
        await db.rollback()
        return JSONResponse(status_code=404, content={'detail':'D5 item unavailable'}, headers=headers)
    except ValueError:
        await db.rollback()
        return JSONResponse(status_code=409, content={'detail':'D5 operation conflict'}, headers=headers)
    except (ControlFenceBusy, ReviewedContentLocked):
        await db.rollback()
        return JSONResponse(status_code=409, content={'detail':'D5 operation conflict'}, headers=headers)
    except DBAPIError as exc:
        await db.rollback()
        if getattr(exc.orig, 'sqlstate', None) != '55P03': raise
        return JSONResponse(status_code=409, content={'detail':'D5 operation conflict'}, headers=headers)
    return JSONResponse(content=jsonable_encoder(result), headers=headers)


@router.post('/{report_id}/d5-proposals/{proposal_id}/adopt')
async def adopt_d5_proposal(report_id: uuid.UUID, proposal_id: uuid.UUID, request: D5Adopt,
        db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    return await _d5_staff_response(db, scope, report_id, proposal_id, 'adopt', request)


@router.post('/{report_id}/d5-proposals/{proposal_id}/withdraw')
async def withdraw_d5_proposal(report_id: uuid.UUID, proposal_id: uuid.UUID, request: D5Withdraw,
        db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    return await _d5_staff_response(db, scope, report_id, proposal_id, 'withdraw', request)
