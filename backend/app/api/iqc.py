import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.authorized_upload import UPLOAD_SCHEMA, read_authorized_upload, reserve_upload
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_factory_access,
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission, require_edit
from app.database import get_db
from app.models.iqc_aql_profile import IqcAqlProfile
from app.models.iqc_aql_quality_snapshot import IqcAqlQualitySnapshot
from app.models.iqc_aql_recommendation import IqcAqlRecommendation
from app.models.iqc_inspection import IqcInspection
from app.schemas.iqc_aql import (
    AqlConfigResponse,
    AqlConfigUpdate,
    AqlPreviewRequest,
    AqlPreviewResponse,
    AqlProfileCreate,
    AqlProfileListResponse,
    AqlProfileResponse,
    AqlProfileUpdate,
    AqlQualitySnapshotResponse,
    AqlQualitySnapshotTrendResponse,
    AqlRecommendationApproveRequest,
    AqlRecommendationListResponse,
    AqlRecommendationRejectRequest,
    AqlRecommendationResponse,
    AqlTriggerRequest,
)
from app.schemas.iqc_investigation import (
    ConfirmedInvestigationDraft, InvestigationConfirm, InvestigationHandoff, InvestigationPreview, InvestigationReceipt,
)
from app.services import (
    iqc_amendment_service,
    iqc_history_service,
    iqc_inspection_service,
    iqc_inventory_service,
    iqc_investigation_service,
    iqc_material_service,
    iqc_measurement_service,
    iqc_report_service,
    iqc_template_service,
)
from app.services.agent.assistant_capacity import AssistantBusy
from app.services.agent.pi_agent import PiUnavailable
from app.services.agent.provider_adapter import ProviderNotConfiguredError
from app.services.agent_runtime.control_authority_fence import ControlFenceBusy
from app.services.aql_engine import calculate_aql_plan
from app.services.egress_guard import GuardedProviderError
from app.services.iqc_aql_service import (
    AqlConfigManager,
    AqlService,
    ProfileManager,
    QualitySnapshotCalculator,
    RecommendationManager,
    RuleEngine,
    require_supply,
    valid_profile_supply,
)
from app.services.report_budget import report_slot
from app.utils.excel import excel_response

router = APIRouter(prefix="/api/iqc", tags=["iqc"])


def _check_factory_access(entity, scope: RequestScope):
    if not is_factory_visible(getattr(entity, "factory_id", None), scope):
        raise HTTPException(status_code=404, detail="记录不存在")
    if hasattr(entity, "product_line_code"):
        check_product_line_access(entity.product_line_code, scope)


# ─── Material routes ───

@router.get("/materials", response_model=schemas.iqc.IqcMaterialListResponse)
async def list_materials(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    search: str | None = Query(None),
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return schemas.iqc.IqcMaterialListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    # Merge query param with scope: if user specified product_line_code, validate it's in their scope
    if product_line_code:
        if allowed_pls is not None and product_line_code not in allowed_pls:
            raise HTTPException(status_code=403, detail=f"无权访问产品线 '{product_line_code}'")
        filter_codes = [product_line_code]
    else:
        filter_codes = allowed_pls

    items, total = await iqc_material_service.list_materials(
        db, page, page_size, search, product_line_code,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=filter_codes,
    )
    return schemas.iqc.IqcMaterialListResponse(
        items=[schemas.iqc.IqcMaterialResponse.model_validate(m) for m in items],
        total=total, page=page, page_size=page_size,
    )


@router.post("/materials", response_model=schemas.iqc.IqcMaterialResponse)
async def create_material(
    req: schemas.iqc.IqcMaterialCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_factory_access(factory_id, scope)
        check_product_line_access(req.product_line_code, scope)
        material = await iqc_material_service.create_material(
            db,
            part_no=req.part_no,
            part_name=req.part_name,
            part_spec=req.part_spec,
            material_type=req.material_type,
            default_aql=req.default_aql,
            default_inspection_level=req.default_inspection_level,
            unit=req.unit,
            product_line_code=req.product_line_code,
            user_id=scope.user.user_id,
            factory_id=factory_id,
        )
        await validate_factory_invariant(material, db)
        return schemas.iqc.IqcMaterialResponse.model_validate(material)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/materials/import", openapi_extra=UPLOAD_SCHEMA)
async def import_materials(
    request: Request,
    product_line_code: str = Query("DC-DC-100"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(reserve_upload),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    from dataclasses import asdict

    from fastapi.responses import JSONResponse

    from app.services.excel_jobs import parse_upload
    from app.utils.excel import ExcelParseError

    factory_id = await resolve_create_factory_id(db, scope, product_line_code=product_line_code)
    check_factory_access(factory_id, scope)
    check_product_line_access(product_line_code, scope)
    raw = (await read_authorized_upload(request)).data

    header_mapping = {
        "物料号*": "part_no", "名称*": "part_name", "规格": "part_spec",
        "类型": "material_type", "默认AQL": "default_aql", "检验水平": "default_inspection_level",
        "单位": "unit", "产品线": "product_line_code",
    }
    try:
        rows = await parse_upload(scope.user.user_id, raw, header_mapping, required_headers=["物料号*", "名称*"])
    except ExcelParseError as e:
        return JSONResponse(status_code=422, content={"imported_count": 0, "errors": [{"row": 0, "field": "", "message": str(e)}]})

    result = await iqc_material_service.bulk_import_materials(
        db, rows, product_line_code, scope.user.user_id, factory_id=factory_id,
    )
    if result.errors:
        return JSONResponse(status_code=422, content={"imported_count": 0, "errors": [asdict(e) for e in result.errors]})
    return {"imported_count": result.imported_count, "errors": []}


@router.get("/materials/import-template")
async def download_material_import_template():
    from app.utils.excel import create_template
    headers = ["物料号*", "名称*", "规格", "类型", "默认AQL", "检验水平", "单位", "产品线"]
    example = ["PN-001", "示例物料", "10x20mm", "raw", "0.65", "II", "pcs", "DC-DC-100"]
    template_bytes = create_template(headers, "物料导入模板", example)
    return excel_response(template_bytes, "iqc_material_import_template.xlsx")


@router.get("/materials/{material_id}", response_model=schemas.iqc.IqcMaterialResponse)
async def get_material(
    material_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    material = await iqc_material_service.get_material(db, material_id)
    if not material:
        raise HTTPException(404, "物料不存在")
    _check_factory_access(material, scope)
    return schemas.iqc.IqcMaterialResponse.model_validate(material)


@router.put("/materials/{material_id}", response_model=schemas.iqc.IqcMaterialResponse)
async def update_material(
    material_id: uuid.UUID,
    req: schemas.iqc.IqcMaterialUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    require_edit(level)

    # Fetch to check factory access
    material = await iqc_material_service.get_material(db, material_id)
    if not material:
        raise HTTPException(404, "物料不存在")
    _check_factory_access(material, scope)

    try:
        material = await iqc_material_service.update_material(
            db, material_id, scope.user.user_id,
            **req.model_dump(exclude_none=True),
        )
        return schemas.iqc.IqcMaterialResponse.model_validate(material)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/materials/{material_id}")
async def delete_material(
    material_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 ADMIN 权限")

    # Fetch to check factory access
    material = await iqc_material_service.get_material(db, material_id)
    if not material:
        raise HTTPException(404, "物料不存在")
    _check_factory_access(material, scope)

    try:
        await iqc_material_service.delete_material(db, material_id, scope.user.user_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


# ─── Template routes ───

@router.get("/templates", response_model=schemas.iqc.IqcTemplateListResponse)
async def list_templates(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    material_id: uuid.UUID | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    items, total = await iqc_template_service.list_templates(db, page, page_size, material_id, scope=scope)
    return schemas.iqc.IqcTemplateListResponse(
        items=[schemas.iqc.IqcTemplateResponse.model_validate(t) for t in items],
        total=total, page=page, page_size=page_size,
    )


@router.post("/templates", response_model=schemas.iqc.IqcTemplateResponse)
async def create_template(
    req: schemas.iqc.IqcTemplateCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        template = await iqc_template_service.create_template(
            db,
            template_name=req.template_name,
            material_id=req.material_id,
            items=[i.model_dump() for i in req.items],
            user_id=scope.user.user_id,
            scope=scope,
        )
        return schemas.iqc.IqcTemplateResponse.model_validate(template)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/templates/{template_id}", response_model=schemas.iqc.IqcTemplateResponse)
async def get_template(
    template_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    template = await iqc_template_service.get_template(db, template_id, scope=scope)
    return schemas.iqc.IqcTemplateResponse.model_validate(template)


@router.put("/templates/{template_id}", response_model=schemas.iqc.IqcTemplateResponse)
async def update_template(
    template_id: uuid.UUID,
    req: schemas.iqc.IqcTemplateCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    require_edit(level)

    try:
        template = await iqc_template_service.update_template(
            db, template_id, req.template_name, scope=scope, material_id=req.material_id,
            items=[i.model_dump() for i in req.items],
            user_id=scope.user.user_id,
        )
        return schemas.iqc.IqcTemplateResponse.model_validate(template)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/templates/{template_id}")
async def delete_template(
    template_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 ADMIN 权限")

    try:
        await iqc_template_service.delete_template(db, template_id, scope.user.user_id, scope=scope)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


# ─── Inspection routes (list BEFORE /{id}) ───

@router.get("/inspections", response_model=schemas.iqc.IqcInspectionListResponse)
async def list_inspections(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = Query(None),
    inspection_result: str | None = Query(None),
    supplier_id: uuid.UUID | None = Query(None),
    material_id: uuid.UUID | None = Query(None),
    keyword: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    date_basis: Literal["inspection_date", "judged_at"] = "inspection_date",
    workbench_metric: Literal["abnormal_iqc"] | None = None,
    as_of: AwareDatetime | None = None,
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return schemas.iqc.IqcInspectionListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    # Merge query param with scope
    if product_line_code:
        if allowed_pls is not None and product_line_code not in allowed_pls:
            raise HTTPException(status_code=403, detail=f"无权访问产品线 '{product_line_code}'")
        filter_codes = [product_line_code]
    else:
        filter_codes = allowed_pls

    items, total = await iqc_inspection_service.list_inspections(
        db, page, page_size, status, inspection_result,
        supplier_id, material_id, keyword, date_from, date_to, product_line_code,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=filter_codes,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        date_basis=date_basis, metric=workbench_metric, as_of=as_of,
    )
    return schemas.iqc.IqcInspectionListResponse(
        items=[schemas.iqc.IqcInspectionResponse.model_validate(i) for i in items],
        total=total, page=page, page_size=page_size,
    )


@router.post("/inspections", response_model=schemas.iqc.IqcInspectionResponse)
async def create_inspection(
    req: schemas.iqc.IqcInspectionCreate,
    idempotency_key: str | None = Header(None, max_length=150),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        check_product_line_access(req.product_line_code, scope)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(status_code=403, detail="无权在目标工厂创建检验单")
        inspection = await iqc_inspection_service.create_inspection(
            db,
            supplier_id=req.supplier_id,
            inspection_mode=req.inspection_mode,
            material_id=req.material_id,
            template_id=req.template_id,
            part_no=req.part_no,
            part_name=req.part_name,
            part_revision=req.part_revision,
            lot_no=req.lot_no,
            lot_qty=req.lot_qty,
            aql_level=req.aql_level,
            inspection_level=req.inspection_level,
            inspection_date=req.inspection_date,
            product_line_code=req.product_line_code,
            user_id=scope.user.user_id,
            factory_id=factory_id,
            erp_purchase_order_id=req.erp_purchase_order_id,
            purchase_order_no=req.purchase_order_no,
            purchase_order_line=req.purchase_order_line,
            receipt_no=req.receipt_no,
            receipt_line=req.receipt_line,
            supplier_site=req.supplier_site,
            idempotency_key=idempotency_key,
        )
        await validate_factory_invariant(inspection, db)
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ─── AQL calculate endpoint (before /{id}) ───

@router.post("/calculate-aql", response_model=schemas.iqc.AqlCalculateResponse)
async def calculate_aql(
    req: schemas.iqc.AqlCalculateRequest,
    scope: RequestScope = Depends(get_request_scope),
):
    # Stateless calculation — basic auth check only
    try:
        plan = calculate_aql_plan(
            req.lot_qty, req.aql_level, req.inspection_level,
            sampling_standard=req.sampling_standard,
            inspection_regime=req.inspection_regime,
        )
        return schemas.iqc.AqlCalculateResponse(**plan)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ─── Stats endpoint (before /{id}) ───

@router.get("/stats", response_model=schemas.iqc.IqcStatsResponse)
async def get_stats(
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return schemas.iqc.IqcStatsResponse(
            total_inspections=0, accepted_count=0, rejected_count=0,
            concession_count=0, acceptance_rate=0, rejection_rate=0,
        )
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    if product_line_code:
        if allowed_pls is not None and product_line_code not in allowed_pls:
            raise HTTPException(status_code=403, detail=f"无权访问产品线 '{product_line_code}'")
        filter_codes = [product_line_code]
    else:
        filter_codes = allowed_pls

    stats = await iqc_inspection_service.get_stats(
        db, product_line_code,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=filter_codes,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )
    return schemas.iqc.IqcStatsResponse(**stats)


# ─── Inspection detail routes ───

@router.get("/inspections/{inspection_id}", response_model=schemas.iqc.IqcInspectionDetailResponse, response_model_exclude_unset=True)
async def get_inspection(
    inspection_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)
    ledger = iqc_inventory_service.LotLedger(inspection, await iqc_inventory_service.inventory_events(db, inspection))
    containment = await iqc_inventory_service.containment_state(
        db, inspection, ledger=ledger,
        include_erp=await get_user_permission(scope.user, Module.ERP, db) >= PermissionLevel.VIEW,
        include_mes=await get_user_permission(scope.user, Module.MES, db) >= PermissionLevel.VIEW,
    )
    values = schemas.iqc.IqcInspectionResponse.model_validate(inspection).model_dump()
    values["linked_capa_id"] = await iqc_inspection_service.linked_capa_id(db, inspection, scope.user.user_id)
    if inspection.inspection_result == "rejected" and not inspection.part_revision:
        values["part_revision"] = await iqc_inventory_service.received_part_revision(db, inspection)
    return schemas.iqc.IqcInspectionDetailResponse(
        **values,
        inventory_disposition={"available_qty": ledger.available},
        release=ledger.release_state(ledger.releases[-1]) if ledger.releases else None,
        containment=containment, dispositions=[ledger.disposition_state(event) for event in ledger.dispositions],
        concession=ledger.concession_state(),
        release_review_required=bool(ledger.amendments),
        investigation_available=await iqc_investigation_service.available(db, scope, inspection),
    )


def _investigation_error(error: Exception) -> HTTPException:
    headers = {"Cache-Control": "no-store"}
    if isinstance(error, PermissionError):
        return HTTPException(404, "调查建议不可用", headers=headers)
    if isinstance(error, iqc_investigation_service.InvestigationChanged):
        return HTTPException(409, "检验资料已变化或草稿未就绪，请重新准备", headers=headers)
    return HTTPException(503, "暂时无法准备调查，请稍后重试", headers=headers)


@router.post("/inspections/{inspection_id}/investigations/preview", response_model=InvestigationPreview)
async def preview_investigation(inspection_id: uuid.UUID, response: Response,
                                db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await iqc_investigation_service.prepare(db, scope, inspection_id)
    except (PermissionError, iqc_investigation_service.InvestigationChanged, AssistantBusy, ControlFenceBusy,
            PiUnavailable, ProviderNotConfiguredError, GuardedProviderError, TimeoutError) as error:
        raise _investigation_error(error) from None


@router.post("/inspections/{inspection_id}/investigations/confirm", response_model=ConfirmedInvestigationDraft)
async def confirm_investigation(inspection_id: uuid.UUID, body: InvestigationConfirm, response: Response,
                                db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    response.headers["Cache-Control"] = "no-store"
    try:
        draft = await iqc_investigation_service.confirm(db, scope, inspection_id, body.version)
    except (PermissionError, iqc_investigation_service.InvestigationChanged, ControlFenceBusy) as error:
        raise _investigation_error(error) from None
    return ConfirmedInvestigationDraft(d2_draft=draft)


@router.post("/inspections/{inspection_id}/investigations/handoff", response_model=InvestigationReceipt)
async def handoff_investigation(inspection_id: uuid.UUID, body: InvestigationHandoff, response: Response,
                                db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    response.headers["Cache-Control"] = "no-store"
    try:
        report_id = await iqc_investigation_service.handoff(db, scope, inspection_id, body)
    except (PermissionError, ControlFenceBusy, iqc_investigation_service.InvestigationChanged) as error:
        raise _investigation_error(error) from None
    return InvestigationReceipt(report_id=report_id)


@router.get("/inspections/{inspection_id}/history", response_model=schemas.iqc.IqcInspectionHistory)
async def get_inspection_history(inspection_id: uuid.UUID, db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 IQC 模块的 VIEW 权限")
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if inspection is None:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)
    history = await iqc_history_service.inspection_history(db, inspection)
    history.can_amend = history.can_amend and level >= PermissionLevel.APPROVE
    for event in history.events:
        if event.impact_review is not None:
            event.impact_review = await _visible_impact_review(db, scope, event.impact_review)
    return history


async def _visible_impact_review(db, scope, review: schemas.iqc.IqcImpactReview) -> schemas.iqc.IqcImpactReview:
    if await get_user_permission(scope.user, Module.ERP, db) < PermissionLevel.VIEW:
        review.shipment_numbers = []
    if await get_user_permission(scope.user, Module.MES, db) < PermissionLevel.VIEW:
        review.work_order_numbers = []
    if await get_user_permission(scope.user, Module.SCAR, db) < PermissionLevel.VIEW:
        review.scar_ids = []
    return review


async def _inventory_inspection(db, scope, inspection_id, module, permission):
    if (await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.VIEW
            or await get_user_permission(scope.user, module, db) < permission):
        raise HTTPException(403, "当前账号无权执行本项库存操作")
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id, for_update=True)
    if inspection is None:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)
    return inspection


@router.post("/inspections/{inspection_id}/release", response_model=schemas.iqc.IqcReleaseState)
async def release_stock(inspection_id: uuid.UUID, req: schemas.iqc.IqcInventoryRelease,
                        idempotency_key: str | None = Header(None, min_length=1, max_length=150),
                        db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.ERP, PermissionLevel.EDIT)
    try:
        return await iqc_inventory_service.release_inventory(db, inspection, req, scope.user.user_id, idempotency_key or str(uuid.uuid4()))
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/inspections/{inspection_id}/release/{release_id}/receipts", response_model=schemas.iqc.IqcReleaseState)
async def record_release_receipt(inspection_id: uuid.UUID, release_id: uuid.UUID, req: schemas.iqc.IqcReleaseReceipt,
                                 db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.APPROVE)
    try:
        return await iqc_inventory_service.receive_release(db, inspection, release_id, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/inspections/{inspection_id}/hold", response_model=schemas.iqc.IqcContainmentState)
async def hold_stock(inspection_id: uuid.UUID, req: schemas.iqc.IqcInventoryHold,
                     idempotency_key: str | None = Header(None, min_length=1, max_length=150),
                     db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.APPROVE)
    try:
        return await iqc_inventory_service.hold_inventory(db, inspection, req, scope.user.user_id, idempotency_key or str(uuid.uuid4()))
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/inspections/{inspection_id}/dispositions", response_model=schemas.iqc.IqcDispositionState)
async def disposition_stock(inspection_id: uuid.UUID, req: schemas.iqc.IqcDispositionCreate,
                            idempotency_key: str | None = Header(None, min_length=1, max_length=150),
                            db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.APPROVE)
    try:
        return await iqc_inventory_service.request_disposition(db, inspection, req, scope.user.user_id, idempotency_key or str(uuid.uuid4()))
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/inspections/{inspection_id}/dispositions/{disposition_id}/receipts", response_model=schemas.iqc.IqcDispositionState)
async def record_disposition_receipt(inspection_id: uuid.UUID, disposition_id: uuid.UUID, req: schemas.iqc.IqcDispositionReceipt,
                                     db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.ERP, PermissionLevel.EDIT)
    try:
        return await iqc_inventory_service.receive_disposition(db, inspection, disposition_id, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/inspections/{inspection_id}/containment/customer-notices", response_model=schemas.iqc.IqcCustomerNotice)
async def record_customer_notice(inspection_id: uuid.UUID, req: schemas.iqc.IqcCustomerNotice,
                                 db=Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.APPROVE)
    try:
        return await iqc_inventory_service.record_customer_notice(db, inspection, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.get("/inspections/{inspection_id}/report")
async def download_inspection_report(
    inspection_id: uuid.UUID,
    format: Literal["xlsx"] = "xlsx",
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")
    async with report_slot(scope.user.user_id):
        inspection = await iqc_inspection_service.inspection_header(db, inspection_id, lock=True)
        if not inspection:
            raise HTTPException(status_code=404, detail="检验单不存在")
        _check_factory_access(inspection, scope)
        try:
            report = await iqc_report_service.build_inspection_report(db, inspection)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    return excel_response(report, f"{inspection.inspection_no}.{format}")


@router.put("/inspections/{inspection_id}", response_model=schemas.iqc.IqcInspectionResponse)
async def update_inspection(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcInspectionUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    require_edit(level)

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.update_inspection(
            db, inspection_id, scope.user.user_id,
            **req.model_dump(exclude_none=True),
        )
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/inspections/{inspection_id}")
async def delete_inspection(
    inspection_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 ADMIN 权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        await iqc_inspection_service.delete_inspection(db, inspection_id, scope.user.user_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/inspections/{inspection_id}/start", response_model=schemas.iqc.IqcInspectionResponse)
async def start_inspection(
    inspection_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.start_inspection(db, inspection_id, scope.user.user_id)
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/inspections/{inspection_id}/measurement-gauges", response_model=list[schemas.iqc.IqcMeasurementGaugeOption])
async def list_measurement_gauges(
    inspection_id: uuid.UUID, search: str | None = Query(default=None, max_length=100),
    db=Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.EDIT:
        raise HTTPException(403, "量具选择需要 IQC 模块的 EDIT 权限")
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if inspection is None:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)
    if inspection.status != "inspecting":
        raise HTTPException(409, "量具选择仅供检验中录入实测使用")
    return await iqc_measurement_service.measurement_gauges(db, inspection, search)


@router.put("/inspections/{inspection_id}/items", response_model=schemas.iqc.IqcInspectionResponse)
async def update_items(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcBatchItemUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    require_edit(level)

    # Fetch to check factory access
    inspection = await iqc_inspection_service.inspection_header(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.update_items(
            db, inspection_id,
            [i.model_dump(exclude_none=True) for i in req.items],
            scope.user.user_id,
        )
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/inspections/{inspection_id}/judge", response_model=schemas.iqc.IqcInspectionJudgeResponse)
async def judge_inspection(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcInspectionJudge,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="正式来料判定需要 IQC 模块的 APPROVE 权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.judge_inspection(
            db, inspection_id, req.inspection_result, req.defect_qty,
            req.defect_description, req.sample_qty, scope.user.user_id,
            has_safety_defect=req.has_safety_defect,
            linked_customer_complaint_id=req.linked_customer_complaint_id,
            required_documents=req.required_documents,
            decision_reason=req.decision_reason,
            part_revision=req.part_revision,
            measurement_evidence=req.measurement_evidence,
            confirmed_repeat=req.confirmed_repeat,
        )
        return schemas.iqc.IqcInspectionJudgeResponse.model_validate(inspection).model_copy(
            update={"decision_reason": req.decision_reason}
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/inspections/{inspection_id}/request-reinspect", response_model=schemas.iqc.IqcInspectionResponse)
async def request_reinspect(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcReinspectionRequest | None = None,
    idempotency_key: str | None = Header(None, max_length=150),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.request_reinspect(
            db, inspection_id, scope.user.user_id, req, idempotency_key=idempotency_key,
        )
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


async def _approval_inspection(
    inspection_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    return await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.APPROVE)


@router.post("/inspections/{inspection_id}/concession", response_model=schemas.iqc.IqcConcessionResponse)
async def approve_concession(
    req: schemas.iqc.IqcInspectionConcession,
    inspection: IqcInspection = Depends(_approval_inspection),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    try:
        concession = await iqc_inventory_service.approve_concession(db, inspection, req, scope.user.user_id)
        values = schemas.iqc.IqcInspectionResponse.model_validate(inspection).model_dump()
        return schemas.iqc.IqcConcessionResponse(
            **(values | {"part_revision": concession.part_revision}), concession=concession,
        )
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/inspections/{inspection_id}/amendments", response_model=schemas.iqc.IqcAmendmentResponse)
async def amend_inspection(
    req: schemas.iqc.IqcAmendmentRequest,
    inspection: IqcInspection = Depends(_approval_inspection),
    idempotency_key: str | None = Header(None, min_length=1, max_length=150),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    try:
        result = await iqc_amendment_service.amend_inspection(db, inspection, req, scope.user.user_id, idempotency_key)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    if result.impact_review is not None:
        result.impact_review = await _visible_impact_review(db, scope, result.impact_review)
    return result


@router.post("/inspections/{inspection_id}/close", response_model=schemas.iqc.IqcInspectionResponse)
async def close_inspection(
    inspection_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 APPROVE 权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.close_inspection(db, inspection_id, scope.user.user_id)
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/inspections/{inspection_id}/trigger-scar", response_model=schemas.iqc.IqcInspectionResponse)
async def trigger_scar(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcScarLinkRequest | None = None,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.SCAR, db) < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 SCAR 创建权限")

    # Fetch to check factory access
    inspection = await iqc_inspection_service.get_inspection(db, inspection_id)
    if not inspection:
        raise HTTPException(404, "检验单不存在")
    _check_factory_access(inspection, scope)

    try:
        inspection = await iqc_inspection_service.trigger_scar(
            db, inspection_id, scope.user.user_id, req.scar_id if req else None, scope=scope,
        )
        return schemas.iqc.IqcInspectionResponse.model_validate(inspection)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/inspections/{inspection_id}/trigger-capa", response_model=schemas.iqc.IqcInspectionResponse)
async def trigger_capa(
    inspection_id: uuid.UUID,
    req: schemas.iqc.IqcCapaLinkRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    inspection = await _inventory_inspection(db, scope, inspection_id, Module.IQC, PermissionLevel.EDIT)
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.CREATE:
        raise HTTPException(403, "需要 CAPA 创建权限")
    try:
        result = await iqc_inspection_service.trigger_capa(
            db, inspection.inspection_id, scope.user.user_id, req.reason, req.lot_no,
        )
        return schemas.iqc.IqcInspectionResponse.model_validate(result)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


# ─── AQL Profile routes ───

async def _check_aql_supply(db, scope, supplier_id, material_id, product_line_code=None):
    try:
        material = await require_supply(db, supplier_id, material_id, product_line_code)
    except ValueError as exc:
        raise HTTPException(404, "供货范围不存在") from exc
    _check_factory_access(material, scope)
    return material


async def _check_profile_supply(db, scope, profile):
    _check_factory_access(profile, scope)
    material = await _check_aql_supply(
        db, scope, profile.supplier_id, profile.material_id, profile.product_line_code,
    )
    if material.factory_id != profile.factory_id:
        raise HTTPException(404, "供货范围不存在")


async def _check_recommendation_access(db, scope, recommendation):
    _check_factory_access(recommendation, scope)
    profile = await db.get(IqcAqlProfile, recommendation.profile_id)
    if not profile or (
        profile.factory_id, profile.supplier_id, profile.material_id
    ) != (recommendation.factory_id, recommendation.supplier_id, recommendation.material_id):
        raise HTTPException(404, "建议档案不存在")
    await _check_profile_supply(db, scope, profile)


@router.get("/aql-profiles", response_model=AqlProfileListResponse)
async def list_aql_profiles(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    state: str | None = Query(None),
    supplier_id: uuid.UUID | None = Query(None),
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return AqlProfileListResponse(items=[], total=0, page=page, page_size=page_size)
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    # Merge query param with scope
    if product_line_code:
        if allowed_pls is not None and product_line_code not in allowed_pls:
            raise HTTPException(status_code=403, detail=f"无权访问产品线 '{product_line_code}'")
        effective_pl = product_line_code
    else:
        # When no explicit filter, use scope codes
        effective_pl = None  # will be handled via allowed_pls below

    from sqlalchemy import func, select
    q = select(IqcAqlProfile).where(valid_profile_supply())
    count_q = select(func.count(IqcAqlProfile.profile_id)).where(valid_profile_supply())

    # Factory filter
    if scope.effective_factory_id:
        q = q.where(IqcAqlProfile.factory_id == scope.effective_factory_id)
        count_q = count_q.where(IqcAqlProfile.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            q = q.where(IqcAqlProfile.factory_id.in_(scope.factory_scope.accessible_factory_ids))
            count_q = count_q.where(IqcAqlProfile.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            return AqlProfileListResponse(items=[], total=0, page=page, page_size=page_size)

    # Product line filter from scope
    if allowed_pls is not None:
        q = q.where(IqcAqlProfile.product_line_code.in_(allowed_pls))
        count_q = count_q.where(IqcAqlProfile.product_line_code.in_(allowed_pls))

    if state:
        q = q.where(IqcAqlProfile.state == state)
        count_q = count_q.where(IqcAqlProfile.state == state)
    if supplier_id:
        q = q.where(IqcAqlProfile.supplier_id == supplier_id)
        count_q = count_q.where(IqcAqlProfile.supplier_id == supplier_id)
    if effective_pl:
        q = q.where(IqcAqlProfile.product_line_code == effective_pl)
        count_q = count_q.where(IqcAqlProfile.product_line_code == effective_pl)
    total = (await db.execute(count_q)).scalar() or 0
    items = (await db.execute(
        q.order_by(IqcAqlProfile.updated_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return AqlProfileListResponse(
        items=[AqlProfileResponse.model_validate(p) for p in items],
        total=total, page=page, page_size=page_size,
    )


@router.post("/aql-profiles", response_model=AqlProfileResponse)
async def create_aql_profile(
    req: AqlProfileCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        material = await _check_aql_supply(db, scope, req.supplier_id, req.material_id, req.product_line_code)
        profile = await ProfileManager.get_or_create_profile(
            db, req.supplier_id, req.material_id, req.product_line_code, scope.user.user_id,
        )
        await _check_profile_supply(db, scope, profile)
        if profile.factory_id != material.factory_id or profile.product_line_code != req.product_line_code:
            raise HTTPException(404, "抽样档案与当前供货范围不符")
        await validate_factory_invariant(profile, db)
        await db.commit()
        return AqlProfileResponse.model_validate(profile)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/aql-profiles/{profile_id}", response_model=AqlProfileResponse)
async def get_aql_profile(
    profile_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    from sqlalchemy import select
    result = await db.execute(select(IqcAqlProfile).where(IqcAqlProfile.profile_id == profile_id))
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "AQL档案不存在")
    await _check_profile_supply(db, scope, profile)
    return AqlProfileResponse.model_validate(profile)


@router.put("/aql-profiles/{profile_id}", response_model=AqlProfileResponse)
async def update_aql_profile(
    profile_id: uuid.UUID,
    req: AqlProfileUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    require_edit(level)

    from sqlalchemy import select
    result = await db.execute(select(IqcAqlProfile).where(IqcAqlProfile.profile_id == profile_id))
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "AQL档案不存在")
    await _check_profile_supply(db, scope, profile)
    changed = {}
    for key, val in req.model_dump(exclude_none=True).items():
        old = getattr(profile, key)
        if val != old:
            changed[key] = {"before": old, "after": val}
            setattr(profile, key, val)
    if changed:
        from app.models.audit import AuditLog
        db.add(AuditLog(
            table_name="iqc_aql_profiles",
            record_id=profile_id,
            action="UPDATE",
            changed_fields=changed,
            operated_by=scope.user.user_id,
        ))
        await db.commit()
    return AqlProfileResponse.model_validate(profile)


@router.get("/aql-profiles/{profile_id}/history", response_model=AqlQualitySnapshotTrendResponse)
async def get_aql_profile_history(
    profile_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    from sqlalchemy import select
    # Get profile to find supplier_id/material_id
    result = await db.execute(select(IqcAqlProfile).where(IqcAqlProfile.profile_id == profile_id))
    profile = result.scalar_one_or_none()
    if not profile:
        raise HTTPException(404, "AQL档案不存在")
    await _check_profile_supply(db, scope, profile)
    snapshots = (await db.execute(
        select(IqcAqlQualitySnapshot)
        .where(
            IqcAqlQualitySnapshot.supplier_id == profile.supplier_id,
            IqcAqlQualitySnapshot.material_id == profile.material_id,
            IqcAqlQualitySnapshot.factory_id == profile.factory_id,
        )
        .order_by(IqcAqlQualitySnapshot.snapshot_at.desc())
    )).scalars().all()
    return AqlQualitySnapshotTrendResponse(
        snapshots=[AqlQualitySnapshotResponse.model_validate(s) for s in snapshots],
    )


# ─── AQL Recommendation routes ───

@router.get("/aql-recommendations", response_model=AqlRecommendationListResponse)
async def list_aql_recommendations(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = Query(None),
    direction: str | None = Query(None),
    supplier_id: uuid.UUID | None = Query(None),
    material_id: uuid.UUID | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return AqlRecommendationListResponse(items=[], total=0, page=page, page_size=page_size)
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    from sqlalchemy import func, select
    profile_join = (
        (IqcAqlRecommendation.profile_id == IqcAqlProfile.profile_id)
        & (IqcAqlRecommendation.factory_id == IqcAqlProfile.factory_id)
        & (IqcAqlRecommendation.supplier_id == IqcAqlProfile.supplier_id)
        & (IqcAqlRecommendation.material_id == IqcAqlProfile.material_id)
    )
    q = select(IqcAqlRecommendation).join(IqcAqlProfile, profile_join).where(valid_profile_supply())
    count_q = select(func.count(IqcAqlRecommendation.recommendation_id)).join(IqcAqlProfile, profile_join).where(valid_profile_supply())

    # Factory filter
    if scope.effective_factory_id:
        q = q.where(IqcAqlRecommendation.factory_id == scope.effective_factory_id)
        count_q = count_q.where(IqcAqlRecommendation.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            q = q.where(IqcAqlRecommendation.factory_id.in_(scope.factory_scope.accessible_factory_ids))
            count_q = count_q.where(IqcAqlRecommendation.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            return AqlRecommendationListResponse(items=[], total=0, page=page, page_size=page_size)

    # Product line filter from scope
    if allowed_pls is not None:
        q = q.where(IqcAqlProfile.product_line_code.in_(allowed_pls))
        count_q = count_q.where(IqcAqlProfile.product_line_code.in_(allowed_pls))

    if status_filter := status:
        q = q.where(IqcAqlRecommendation.status == status_filter)
        count_q = count_q.where(IqcAqlRecommendation.status == status_filter)
    if direction:
        q = q.where(IqcAqlRecommendation.direction == direction)
        count_q = count_q.where(IqcAqlRecommendation.direction == direction)
    if supplier_id:
        q = q.where(IqcAqlRecommendation.supplier_id == supplier_id)
        count_q = count_q.where(IqcAqlRecommendation.supplier_id == supplier_id)
    if material_id:
        q = q.where(IqcAqlRecommendation.material_id == material_id)
        count_q = count_q.where(IqcAqlRecommendation.material_id == material_id)
    total = (await db.execute(count_q)).scalar() or 0
    items = (await db.execute(
        q.order_by(IqcAqlRecommendation.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return AqlRecommendationListResponse(
        items=[AqlRecommendationResponse.model_validate(r) for r in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/aql-recommendations/{recommendation_id}", response_model=AqlRecommendationResponse)
async def get_aql_recommendation(
    recommendation_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)
    return AqlRecommendationResponse.model_validate(rec)


@router.post("/aql-recommendations/{recommendation_id}/engineer-approve", response_model=AqlRecommendationResponse)
async def engineer_approve_recommendation(
    recommendation_id: uuid.UUID,
    req: AqlRecommendationApproveRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Fetch to check factory access
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.approve(
            db, recommendation_id, scope.user.user_id, is_engineer=True, reason=req.reason,
        )
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/{recommendation_id}/engineer-reject", response_model=AqlRecommendationResponse)
async def engineer_reject_recommendation(
    recommendation_id: uuid.UUID,
    req: AqlRecommendationRejectRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Fetch to check factory access
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.reject(db, recommendation_id, scope.user.user_id, reason=req.reason, is_engineer=True)
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/{recommendation_id}/forward", response_model=AqlRecommendationResponse)
async def forward_recommendation(
    recommendation_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Fetch to check factory access
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.forward(db, recommendation_id, scope.user.user_id)
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/{recommendation_id}/manager-approve", response_model=AqlRecommendationResponse)
async def manager_approve_recommendation(
    recommendation_id: uuid.UUID,
    req: AqlRecommendationApproveRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 APPROVE 权限")

    # Fetch to check factory access
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.approve(
            db, recommendation_id, scope.user.user_id, is_engineer=False, reason=req.reason,
        )
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/{recommendation_id}/manager-reject", response_model=AqlRecommendationResponse)
async def manager_reject_recommendation(
    recommendation_id: uuid.UUID,
    req: AqlRecommendationRejectRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 APPROVE 权限")

    # Fetch to check factory access
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.reject(db, recommendation_id, scope.user.user_id, reason=req.reason, is_engineer=False)
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/{recommendation_id}/expired", response_model=AqlRecommendationResponse)
async def mark_recommendation_expired(
    recommendation_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    # Check scope against the same locked revision used for expiry.
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlRecommendation).where(IqcAqlRecommendation.recommendation_id == recommendation_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    rec = result.scalar_one_or_none()
    if not rec:
        raise HTTPException(404, "建议记录不存在")
    await _check_recommendation_access(db, scope, rec)

    try:
        rec = await RecommendationManager.mark_expired(db, recommendation_id)
        await db.commit()
        return AqlRecommendationResponse.model_validate(rec)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/trigger", response_model=AqlRecommendationResponse | None)
async def trigger_aql_evaluation(
    req: AqlTriggerRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        await _check_aql_supply(db, scope, req.supplier_id, req.material_id)
        recommendation = await AqlService.on_inspection_judged(
            db, req.supplier_id, req.material_id,
        )
        await db.commit()
        if recommendation:
            return AqlRecommendationResponse.model_validate(recommendation)
        return None
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-recommendations/preview", response_model=AqlPreviewResponse)
async def preview_aql_recommendation(
    req: AqlPreviewRequest,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 CREATE 权限")

    try:
        material = await _check_aql_supply(db, scope, req.supplier_id, req.material_id, req.product_line_code)
        ctx = await QualitySnapshotCalculator.calculate(db, req.supplier_id, req.material_id, material.product_line_code)
        engine = RuleEngine()
        rule_result = engine.evaluate(ctx)
        profile = await ProfileManager.get_profile(db, req.supplier_id, req.material_id)
        from app.services.iqc_aql_service import get_aql_by_state
        base_aql = profile.base_aql if profile else 1.0
        current_aql = profile.current_aql if profile else 1.0
        min_aql = profile.min_aql if profile else None
        max_aql = profile.max_aql if profile else None
        recommended_aql = get_aql_by_state(
            base_aql, rule_result["target_state"], rule_result.get("aql_steps", 0),
            current_aql=current_aql, min_aql=min_aql, max_aql=max_aql,
        )
        return AqlPreviewResponse(
            target_state=rule_result["target_state"],
            recommended_aql=recommended_aql,
            direction=rule_result["direction"],
            trigger_rules=[{"rule_id": rule_result["rule_id"], "reason": rule_result["reason_cn"]}],
            evidence=rule_result,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


# ─── AQL Quality Snapshot routes ───

@router.get("/aql-quality-snapshot/{supplier_id}/{material_id}", response_model=AqlQualitySnapshotResponse)
async def get_quality_snapshot(
    supplier_id: uuid.UUID,
    material_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    material = await _check_aql_supply(db, scope, supplier_id, material_id)
    from sqlalchemy import select
    result = await db.execute(
        select(IqcAqlQualitySnapshot)
        .where(
            IqcAqlQualitySnapshot.supplier_id == supplier_id,
            IqcAqlQualitySnapshot.material_id == material_id,
            IqcAqlQualitySnapshot.factory_id == material.factory_id,
            select(IqcAqlProfile.profile_id).where(
                IqcAqlProfile.supplier_id == supplier_id, IqcAqlProfile.material_id == material_id,
                IqcAqlProfile.factory_id == material.factory_id,
                IqcAqlProfile.product_line_code == material.product_line_code,
            ).exists(),
        )
        .order_by(IqcAqlQualitySnapshot.snapshot_at.desc())
        .limit(1)
    )
    snapshot = result.scalar_one_or_none()
    if not snapshot:
        raise HTTPException(404, "质量快照不存在")
    _check_factory_access(snapshot, scope)
    return AqlQualitySnapshotResponse.model_validate(snapshot)


@router.get("/aql-quality-snapshot/{supplier_id}/{material_id}/trend", response_model=AqlQualitySnapshotTrendResponse)
async def get_quality_snapshot_trend(
    supplier_id: uuid.UUID,
    material_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    material = await _check_aql_supply(db, scope, supplier_id, material_id)
    from sqlalchemy import select
    snapshots = (await db.execute(
        select(IqcAqlQualitySnapshot)
        .where(
            IqcAqlQualitySnapshot.supplier_id == supplier_id,
            IqcAqlQualitySnapshot.material_id == material_id,
            IqcAqlQualitySnapshot.factory_id == material.factory_id,
            select(IqcAqlProfile.profile_id).where(
                IqcAqlProfile.supplier_id == supplier_id, IqcAqlProfile.material_id == material_id,
                IqcAqlProfile.factory_id == material.factory_id,
                IqcAqlProfile.product_line_code == material.product_line_code,
            ).exists(),
        )
        .order_by(IqcAqlQualitySnapshot.snapshot_at.desc())
    )).scalars().all()
    return AqlQualitySnapshotTrendResponse(
        snapshots=[AqlQualitySnapshotResponse.model_validate(s) for s in snapshots],
    )


# ─── AQL Config routes ───

@router.get("/aql-config")
async def list_aql_configs(
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 VIEW 权限")

    configs = await AqlConfigManager.list_all(db, product_line_code, scope=scope)
    return [AqlConfigResponse.model_validate(c) for c in configs]


@router.put("/aql-config/{config_key}", response_model=AqlConfigResponse)
async def update_aql_config(
    config_key: str,
    req: AqlConfigUpdate,
    product_line_code: str | None = Query(None),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 ADMIN 权限")

    try:
        cfg = await AqlConfigManager.set(db, config_key, req.config_value, product_line_code, scope=scope)
        result = AqlConfigResponse.model_validate(cfg)
        await db.commit()
        return result
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/aql-config/reset")
async def reset_aql_configs(
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.IQC, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="需要 IQC 模块的 ADMIN 权限")

    configs = await AqlConfigManager.reset_defaults(db, scope=scope)
    result = [AqlConfigResponse.model_validate(c) for c in configs]
    await db.commit()
    return result
