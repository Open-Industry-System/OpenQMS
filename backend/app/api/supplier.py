import uuid
from datetime import date as date_type
from datetime import datetime
from io import BytesIO

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select, tuple_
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
from app.models.audit_plan import AuditPlan
from app.models.supplier_shared_profile import SupplierSharedProfile
from app.services import supplier_quality_service, supplier_service
from app.services.excel_jobs import excel_slot
from app.services.report_budget import report_slot
from app.utils.excel import excel_response

router = APIRouter(prefix="/api/suppliers", tags=["suppliers"])


async def _visible_supplier(db: AsyncSession, supplier_id: uuid.UUID, scope: RequestScope, *, lock: bool = False):
    supplier = await supplier_service.get_supplier(db, supplier_id, for_update=lock)
    if supplier is None or not is_factory_visible(supplier.factory_id, scope):
        raise HTTPException(404, "supplier not found")
    check_product_line_access(supplier.product_scope, scope)
    return supplier


def _decision_version(if_match: str | None = Header(None)) -> datetime | None:
    if if_match is None:
        return None
    try:
        version = datetime.fromisoformat(if_match.strip('"'))
        if version.utcoffset() is not None:
            return version
    except ValueError:
        pass
    raise HTTPException(400, "无效的供应商审批版本，请刷新")


async def _decision_target(db: AsyncSession, supplier_id: uuid.UUID, scope: RequestScope, expected: datetime | None):
    if expected is None:
        snapshot = await _visible_supplier(db, supplier_id, scope)
        expected = snapshot.updated_at
    return await _visible_supplier(db, supplier_id, scope, lock=True), expected


async def _new_product_scope(db: AsyncSession, scope: RequestScope, factory_id: uuid.UUID, supplied: str | None):
    selected = supplied.strip() if supplied else None
    allowed = scope.pl_scope.allowed_codes
    if selected is None and allowed is not None and len(allowed) == 1:
        selected = allowed[0]
    check_product_line_access(selected, scope)
    if selected and await resolve_create_factory_id(db, scope, selected) != factory_id:
        raise HTTPException(403, "供货范围与接收工厂不一致")
    return selected


async def _supplier_responses(db: AsyncSession, scope: RequestScope, suppliers):
    # Pre-existing links may no longer point to a visible supplier audit. Match
    # the entire authorized supplier scope in one query, even for list pages.
    responses = [schemas.supplier.SupplierResponse.model_validate(item) for item in suppliers]
    linked = [item for item in responses if item.audit_plan_id]
    if linked:
        visible = set()
        if await get_user_permission(scope.user, Module.AUDIT, db) >= PermissionLevel.VIEW:
            keys = [(item.audit_plan_id, item.factory_id, item.product_scope) for item in linked if item.product_scope]
            visible = set((await db.execute(select(
                AuditPlan.audit_id, AuditPlan.factory_id, AuditPlan.product_line_code,
            ).where(
                AuditPlan.audit_category == "supplier",
                tuple_(AuditPlan.audit_id, AuditPlan.factory_id, AuditPlan.product_line_code).in_(keys),
            ))).all())
        for item in linked:
            if (item.audit_plan_id, item.factory_id, item.product_scope) not in visible:
                item.audit_plan_id = None
    return responses


async def _supplier_response(db: AsyncSession, scope: RequestScope, supplier) -> schemas.supplier.SupplierResponse:
    response, = await _supplier_responses(db, scope, [supplier])
    if supplier.shared_profile_id:
        response.unified_credit_code = await db.scalar(select(SupplierSharedProfile.unified_credit_code).where(
            SupplierSharedProfile.id == supplier.shared_profile_id,
        ))
    return response


# Export MUST be before "/{supplier_id}"
@router.get("/export")
async def export_suppliers(
    status: str | None = Query(None),
    grade: str | None = Query(None),
    search: str | None = Query(None),
    eligibility: schemas.supplier.SupplierEligibilityQuery = Depends(),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    allowed_pls = scope.pl_scope.allowed_codes
    with excel_slot(scope.user.user_id):
        excel_bytes = await supplier_service.export_suppliers_excel(
            db, status, grade, search,
            allowed_product_line_codes=allowed_pls,
            factory_id=scope.effective_factory_id,
            allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
            eligibility=eligibility,
        )
    return excel_response(excel_bytes, f"suppliers_{date_type.today().strftime('%Y%m%d')}.xlsx")


# Import MUST be before "/{supplier_id}"
@router.post("/import", openapi_extra=UPLOAD_SCHEMA)
async def import_suppliers(
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(reserve_upload),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 CREATE 权限")
    from dataclasses import asdict

    from fastapi.responses import JSONResponse

    from app.services.excel_jobs import parse_upload
    from app.utils.excel import ExcelParseError
    from app.utils.excel import ImportError as ExcelImportError

    try:
        factory_id = await resolve_create_factory_id(db, scope)
        check_factory_access(factory_id, scope)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    raw = (await read_authorized_upload(request)).data

    header_mapping = {
        "名称*": "name", "简称*": "short_name",
        "联系人": "contact_name", "电话": "contact_phone",
        "邮箱": "contact_email", "地址": "address",
        "供货范围": "product_scope",
    }
    try:
        rows = await parse_upload(scope.user.user_id, raw, header_mapping, required_headers=["名称*", "简称*"])
    except ExcelParseError as e:
        return JSONResponse(status_code=422, content={"imported_count": 0, "errors": [{"row": 0, "field": "", "message": str(e)}]})

    errors = []
    valid_rows = []
    for row in rows:
        try:
            product_scope = await _new_product_scope(db, scope, factory_id, row.get("product_scope"))
        except HTTPException as error:
            errors.append(ExcelImportError(row["_row"], "product_scope", str(error.detail)))
            continue
        valid_rows.append(row | {"product_scope": product_scope})
    imported_count = 0
    if valid_rows or not errors:
        result = await supplier_service.bulk_import_suppliers(db, valid_rows, scope.user.user_id, factory_id=factory_id)
        errors.extend(result.errors)
        imported_count = result.imported_count
    if errors:
        return JSONResponse(
            status_code=207 if imported_count else 422,
            content={"imported_count": imported_count, "errors": [asdict(e) for e in errors]},
        )
    return {"imported_count": imported_count, "errors": []}


# Import template MUST be before "/{supplier_id}"
@router.get("/import-template")
async def download_supplier_import_template():
    headers = ["名称*", "简称*", "联系人", "电话", "邮箱", "地址", "供货范围"]
    example = ["示例供应商", "示例", "张三", "13800138000", "test@example.com", "上海市", "电子元器件"]
    from app.utils.excel import create_template
    template_bytes = create_template(headers, "供应商导入模板", example)
    return excel_response(template_bytes, "supplier_import_template.xlsx")


# Stats MUST be before "/{supplier_id}" to avoid routing conflict
@router.get("/stats", response_model=schemas.supplier.SupplierStatsResponse)
async def get_stats(
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    stats = await supplier_service.get_supplier_stats(
        db,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=scope.pl_scope.allowed_codes,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )
    return schemas.supplier.SupplierStatsResponse(**stats)


# Expiry alerts MUST be before "/{supplier_id}" to avoid routing conflict
@router.get("/expiry-alerts", response_model=list[schemas.supplier.SupplierExpiryAlertResponse])
async def get_expiry_alerts(
    days: int = Query(90, ge=1, le=365),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    return await supplier_service.get_expiry_alerts(
        db, days,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=scope.pl_scope.allowed_codes,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )


# ─── Quality Dashboard ───

@router.get("/quality/dashboard", response_model=schemas.supplier.QualityDashboardResponse)
async def get_quality_dashboard(
    start_date: date_type | None = Query(None),
    end_date: date_type | None = Query(None),
    product_line_code: str | None = Query(None),
    part_no: str | None = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    if product_line_code:
        check_product_line_access(product_line_code, scope)
    return await supplier_quality_service.get_quality_dashboard(
        db, start_date, end_date, product_line_code,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=scope.pl_scope.allowed_codes,
        part_no=part_no,
    )


@router.get("/quality/supplier/{supplier_id}", response_model=schemas.supplier.SupplierQualityDetailResponse)
async def get_supplier_quality_detail(
    supplier_id: uuid.UUID,
    start_date: date_type | None = Query(None),
    end_date: date_type | None = Query(None),
    part_no: str | None = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    supplier = await _visible_supplier(db, supplier_id, scope)
    return await supplier_quality_service.get_supplier_quality_detail(
        db, str(supplier_id), start_date, end_date,
        factory_id=supplier.factory_id, allowed_product_line_codes=scope.pl_scope.allowed_codes, part_no=part_no,
    )


@router.get("/quality/compare", response_model=schemas.supplier.SupplierCompareResponse)
async def get_supplier_compare(
    supplier_ids: str = Query(..., description="Comma-separated supplier IDs"),
    start_date: date_type | None = Query(None),
    end_date: date_type | None = Query(None),
    part_no: str | None = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    try:
        ids = [uuid.UUID(item.strip()) for item in supplier_ids.split(",")]
    except ValueError as error:
        raise HTTPException(422, "供应商编号无效") from error
    for item in ids:
        await _visible_supplier(db, item, scope)
    return await supplier_quality_service.get_supplier_compare(
        db, [str(item) for item in ids], start_date, end_date,
        factory_id=scope.effective_factory_id, allowed_product_line_codes=scope.pl_scope.allowed_codes, part_no=part_no,
    )


@router.get("/quality/export")
async def export_quality_dashboard(
    start_date: date_type | None = Query(None),
    end_date: date_type | None = Query(None),
    product_line_code: str | None = Query(None),
    part_no: str | None = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    if product_line_code:
        check_product_line_access(product_line_code, scope)
    async with report_slot(scope.user.user_id):
        excel_bytes = await supplier_quality_service.export_quality_dashboard_excel(
            db, start_date, end_date, product_line_code,
            factory_id=scope.effective_factory_id,
            allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
            allowed_product_line_codes=scope.pl_scope.allowed_codes,
            part_no=part_no,
        )
    filename = f"supplier_quality_{date_type.today().strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("", response_model=schemas.supplier.SupplierListResponse)
async def list_suppliers(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: str | None = Query(None),
    grade: str | None = Query(None),
    search: str | None = Query(None),
    eligibility: schemas.supplier.SupplierEligibilityQuery = Depends(),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")

    allowed_pls = scope.pl_scope.allowed_codes
    if allowed_pls is not None and not allowed_pls:
        return schemas.supplier.SupplierListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    items, total = await supplier_service.list_suppliers(
        db, page, page_size, status, grade, search,
        allowed_product_line_codes=allowed_pls,
        factory_id=scope.effective_factory_id,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
        eligibility=eligibility,
    )
    return schemas.supplier.SupplierListResponse(
        items=await _supplier_responses(db, scope, items),
        total=total, page=page, page_size=page_size,
    )


@router.post("", response_model=schemas.supplier.SupplierResponse)
async def create_supplier(
    req: schemas.supplier.SupplierCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 CREATE 权限")
    try:
        factory_id = await resolve_create_factory_id(db, scope)
        check_factory_access(factory_id, scope)
        product_scope = await _new_product_scope(db, scope, factory_id, req.product_scope)
        supplier = await supplier_service.create_supplier(
            db, name=req.name, short_name=req.short_name,
            contact_name=req.contact_name, contact_phone=req.contact_phone,
            contact_email=req.contact_email, address=req.address,
            product_scope=product_scope, user_id=scope.user.user_id,
            factory_id=factory_id,
            unified_credit_code=req.unified_credit_code, external_supplier_code=req.external_supplier_code,
            manufacturing_site=req.manufacturing_site,
        )
        await validate_factory_invariant(supplier, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await _supplier_response(db, scope, supplier)


@router.get("/{supplier_id}/related")
async def get_supplier_related(
    supplier_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    supplier = await _visible_supplier(db, supplier_id, scope)
    return await supplier_service.get_supplier_related(
        db, supplier, allowed_product_line_codes=scope.pl_scope.allowed_codes,
    )


@router.get("/{supplier_id}", response_model=schemas.supplier.SupplierResponse)
async def get_supplier(
    supplier_id: uuid.UUID,
    response: Response,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    supplier = await _visible_supplier(db, supplier_id, scope)
    response.headers["ETag"] = f'"{supplier.updated_at.isoformat()}"'
    return await _supplier_response(db, scope, supplier)


@router.put("/{supplier_id}", response_model=schemas.supplier.SupplierResponse)
async def update_supplier(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    require_edit(level)
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    try:
        product_scope = await _new_product_scope(db, scope, supplier.factory_id, req.product_scope) if req.product_scope is not None else None
        supplier = await supplier_service.update_supplier(
            db, supplier=supplier, name=req.name, short_name=req.short_name,
            contact_name=req.contact_name, contact_phone=req.contact_phone,
            contact_email=req.contact_email, address=req.address,
            product_scope=product_scope, audit_plan_id=req.audit_plan_id, scope=scope,
            clear_audit_plan="audit_plan_id" in req.model_fields_set and req.audit_plan_id is None,
            manufacturing_site=req.manufacturing_site, change_reason=req.change_reason,
        )
        return await _supplier_response(db, scope, supplier)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{supplier_id}")
async def delete_supplier(
    supplier_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    require_edit(level)
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    try:
        await supplier_service.delete_supplier(db, supplier, scope.user.user_id)
        return {"message": "supplier deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ─── State transitions (all require manager/admin) ───

@router.post("/{supplier_id}/approve", response_model=schemas.supplier.SupplierResponse)
async def approve_supplier(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierSelectionRequest | None = None,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    expected: datetime | None = Depends(_decision_version),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 APPROVE 权限")
    supplier, expected = await _decision_target(db, supplier_id, scope, expected)
    try:
        return await _supplier_response(
            db, scope, await supplier_service.transition_supplier(
                db, supplier, "approve", scope.user.user_id, expected_updated_at=expected, evidence=req,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{supplier_id}/reject", response_model=schemas.supplier.SupplierResponse)
async def reject_supplier(
    supplier_id: uuid.UUID,
    reason: str = Query(...),
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    expected: datetime | None = Depends(_decision_version),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 APPROVE 权限")
    supplier, expected = await _decision_target(db, supplier_id, scope, expected)
    try:
        return await _supplier_response(
            db, scope, await supplier_service.transition_supplier(db, supplier, "reject", scope.user.user_id, reason=reason, expected_updated_at=expected)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{supplier_id}/confirm-approved", response_model=schemas.supplier.SupplierResponse)
async def confirm_approved(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierAdmissionRequest | None = None,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    expected: datetime | None = Depends(_decision_version),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 APPROVE 权限")
    supplier, expected = await _decision_target(db, supplier_id, scope, expected)
    if req and req.audit_plan_id and req.audit_plan_id != supplier.audit_plan_id:
        await supplier_service.require_supplier_plan(db, scope, supplier, req.audit_plan_id, supplier.product_scope)
    try:
        return await _supplier_response(
            db, scope, await supplier_service.transition_supplier(
                db, supplier, "confirm_approved", scope.user.user_id, expected_updated_at=expected, evidence=req,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{supplier_id}/suspend", response_model=schemas.supplier.SupplierResponse)
async def suspend_supplier(
    supplier_id: uuid.UUID,
    reason: str = Query(...),
    req: schemas.supplier.SupplierSuspensionRequest | None = None,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    expected: datetime | None = Depends(_decision_version),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 APPROVE 权限")
    supplier, expected = await _decision_target(db, supplier_id, scope, expected)
    try:
        return await _supplier_response(
            db, scope, await supplier_service.transition_supplier(
                db, supplier, "suspend", scope.user.user_id, reason=reason, expected_updated_at=expected, evidence=req,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{supplier_id}/reinstate", response_model=schemas.supplier.SupplierResponse)
async def reinstate_supplier(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierReinstatementRequest | None = None,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    expected: datetime | None = Depends(_decision_version),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 APPROVE 权限")
    supplier, expected = await _decision_target(db, supplier_id, scope, expected)
    try:
        return await _supplier_response(
            db, scope, await supplier_service.transition_supplier(
                db, supplier, "reinstate", scope.user.user_id, expected_updated_at=expected, evidence=req,
            )
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ─── Certifications ───

@router.get("/{supplier_id}/certifications", response_model=schemas.supplier.SupplierCertificationListResponse)
async def list_certifications(
    supplier_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    supplier = await _visible_supplier(db, supplier_id, scope)
    items = await supplier_service.list_certifications(db, supplier_id, factory_id=supplier.factory_id)
    return schemas.supplier.SupplierCertificationListResponse(
        items=[schemas.supplier.SupplierCertificationResponse.model_validate(c) for c in items]
    )


@router.post("/{supplier_id}/certifications", response_model=schemas.supplier.SupplierCertificationResponse)
async def create_certification(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierCertificationCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 CREATE 权限")
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    try:
        cert = await supplier_service.create_certification(
            db, supplier_id=supplier_id, cert_type=req.cert_type, cert_no=req.cert_no,
            issued_by=req.issued_by, issue_date=req.issue_date, expiry_date=req.expiry_date, user_id=scope.user.user_id,
            factory_id=supplier.factory_id, file_url=req.file_url, verification=req.verification_fields(),
        )
        return schemas.supplier.SupplierCertificationResponse.model_validate(cert)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/{supplier_id}/certifications/{cert_id}", response_model=schemas.supplier.SupplierCertificationResponse)
async def update_certification(
    supplier_id: uuid.UUID,
    cert_id: uuid.UUID,
    req: schemas.supplier.SupplierCertificationUpdate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    require_edit(level)
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    cert = await supplier_service.get_certification(db, cert_id)
    if cert is None or (cert.supplier_id, cert.factory_id) != (supplier_id, supplier.factory_id):
        raise HTTPException(status_code=404, detail="certification not found")
    try:
        cert = await supplier_service.update_certification(
            db, cert=cert, cert_type=req.cert_type, cert_no=req.cert_no,
            issued_by=req.issued_by, issue_date=req.issue_date, expiry_date=req.expiry_date, user_id=scope.user.user_id,
            file_url=req.file_url, verification=req.verification_fields(), renewal_of=req.renewal_of,
        )
        return schemas.supplier.SupplierCertificationResponse.model_validate(cert)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{supplier_id}/certifications/{cert_id}")
async def delete_certification(
    supplier_id: uuid.UUID,
    cert_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    require_edit(level)
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    cert = await supplier_service.get_certification(db, cert_id)
    if cert is None or (cert.supplier_id, cert.factory_id) != (supplier_id, supplier.factory_id):
        raise HTTPException(status_code=404, detail="certification not found")
    try:
        await supplier_service.delete_certification(db, cert, scope.user.user_id)
        return {"message": "certification deleted"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ─── Evaluations ───

@router.get("/{supplier_id}/evaluations", response_model=schemas.supplier.SupplierEvaluationListResponse)
async def list_evaluations(
    supplier_id: uuid.UUID,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 VIEW 权限")
    supplier = await _visible_supplier(db, supplier_id, scope)
    items = await supplier_service.list_evaluations(db, supplier_id, factory_id=supplier.factory_id)
    return schemas.supplier.SupplierEvaluationListResponse(
        items=[schemas.supplier.SupplierEvaluationResponse.from_record(e) for e in items]
    )


@router.post("/{supplier_id}/evaluations", response_model=schemas.supplier.SupplierEvaluationResponse)
async def create_evaluation(
    supplier_id: uuid.UUID,
    req: schemas.supplier.SupplierEvaluationCreate,
    db=Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 supplier 模块的 CREATE 权限")
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    if req.approved:
        raise HTTPException(409, "请先提交评价，再由有权人员审批")
    try:
        evaluation = await supplier_service.create_evaluation(db, supplier, req, scope.user.user_id)
        return schemas.supplier.SupplierEvaluationResponse.from_record(evaluation)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{supplier_id}/evaluations/{evaluation_id}/decision", response_model=schemas.supplier.SupplierEvaluationResponse)
async def decide_evaluation(
    supplier_id: uuid.UUID,
    evaluation_id: uuid.UUID,
    req: schemas.supplier.SupplierEvaluationDecision,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SUPPLIER, db)
    if level < (PermissionLevel.CREATE if req.action == "submit" else PermissionLevel.APPROVE):
        raise HTTPException(403, "当前账号无权提交或审批此评价")
    supplier = await _visible_supplier(db, supplier_id, scope, lock=True)
    evaluation = await supplier_service.get_evaluation(db, evaluation_id)
    if evaluation is None or (evaluation.supplier_id, evaluation.factory_id) != (supplier_id, supplier.factory_id):
        raise HTTPException(404, "评价不存在")
    if req.action == "submit" and level < PermissionLevel.APPROVE and evaluation.evaluated_by != scope.user.user_id:
        raise HTTPException(403, "只有编制人可提交其评价草稿")
    try:
        saved = await supplier_service.decide_evaluation(db, evaluation, req, scope.user.user_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return schemas.supplier.SupplierEvaluationResponse.from_record(saved)
