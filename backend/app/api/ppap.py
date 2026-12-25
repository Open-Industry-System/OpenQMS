import re
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.authorized_upload import UPLOAD_SCHEMA, read_authorized_upload, reserve_upload
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import check_product_line_access, is_factory_visible, resolve_create_factory_id
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.core.ppap_scan_limits import scan_request
from app.database import get_db
from app.schemas import ppap as ppap_schemas
from app.services import ppap_package_service, ppap_service

router = APIRouter(prefix="/api/ppap", tags=["ppap"])


def _check_factory_access(entity, scope: RequestScope):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="PPAP not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="PPAP not found")


async def _get_scoped_ppap(db: AsyncSession, ppap_id: uuid.UUID, scope: RequestScope):
    ppap = await ppap_service.get_ppap(db, ppap_id)
    if ppap is None:
        raise HTTPException(404, "PPAP not found")
    _check_factory_access(ppap, scope)
    check_product_line_access(ppap.product_line_code, scope)
    return ppap


def _to_response(ppap) -> ppap_schemas.PPAPResponse:
    """Convert SupplierPPAPSubmission ORM object with loaded supplier and elements to PPAPResponse."""
    return ppap_schemas.PPAPResponse(
        submission_id=ppap.submission_id,
        ppap_no=ppap.ppap_no,
        supplier_id=ppap.supplier_id,
        factory_id=ppap.factory_id,
        supplier_name=ppap.supplier.name if ppap.supplier else None,
        supplier_no=ppap.supplier.supplier_no if ppap.supplier else None,
        part_no=ppap.part_no,
        part_name=ppap.part_name,
        submission_level=ppap.submission_level,
        submission_date=ppap.submission_date,
        customer_name=ppap.customer_name,
        submission_direction=ppap.submission_direction,
        drawing_revision=ppap.drawing_revision,
        trial_batch_no=ppap.trial_batch_no,
        customer_requirement_version=ppap.customer_requirement_version,
        product_line_code=ppap.product_line_code,
        status=ppap.status,
        revision=ppap.revision,
        rejection_reason=ppap.rejection_reason,
        approved_by=ppap.approved_by,
        approved_at=ppap.approved_at,
        notes=ppap.notes,
        created_by=ppap.created_by,
        created_at=ppap.created_at,
        updated_at=ppap.updated_at,
        elements=[ppap_schemas.PPAPElementResponse.model_validate(element) for element in ppap.current_elements],
        **{key: (ppap.review_data or {}).get(key) for key in ppap_service.MANUFACTURING_FIELDS},
        customer_decision=(ppap.review_data or {}).get("customer_decision") or {"status": "not_submitted"},
        customer_submission=(ppap.review_data or {}).get("customer_submission"),
        revision_history=[
            version | {"elements": [ppap_schemas.PPAPElementResponse.model_validate(element).model_dump(mode="json")
                                    for element in ppap.elements if element.document_revision == version["revision"]]}
            for version in (ppap.review_data or {}).get("revision_history", [])
        ],
    )


@router.get("", response_model=ppap_schemas.PPAPListResponse)
async def list_ppaps(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None, description="Comma-separated statuses"),
    supplier_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 VIEW 权限")

    # Product line filtering via RequestScope
    if scope.pl_scope.mode == "NONE":
        return ppap_schemas.PPAPListResponse(items=[], total=0, page=page, page_size=page_size)
    allowed_pls = scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None

    statuses = status.split(",") if status else None
    items, total = await ppap_service.list_ppaps(
        db, page, page_size, statuses, supplier_id,
        factory_id=scope.effective_factory_id,
        accessible_factory_ids=scope.factory_scope.accessible_factory_ids,
        allowed_product_line_codes=allowed_pls,
    )
    return ppap_schemas.PPAPListResponse(
        items=[_to_response(s) for s in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/{ppap_id}", response_model=ppap_schemas.PPAPResponse)
async def get_ppap(
    ppap_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 VIEW 权限")

    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    return _to_response(ppap)


@router.get("/{ppap_id}/customer-package", response_class=Response)
async def download_customer_package(
    ppap_id: uuid.UUID,
    revision: int = Query(..., ge=1),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(403, "下载对客资料包需要 PPAP APPROVE 权限")
    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    try:
        with scan_request(db, scope.user.user_id, "package"):
            content = await ppap_package_service.build_customer_package(db, ppap, revision)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", ppap.ppap_no)
    return Response(content, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{filename}-V{revision}-customer.zip"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("", response_model=ppap_schemas.PPAPResponse)
async def create_ppap(
    req: ppap_schemas.PPAPCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 CREATE 权限")

    check_product_line_access(req.product_line_code, scope)
    try:
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=req.product_line_code)
        if not is_factory_visible(factory_id, scope):
            raise HTTPException(403, "提交工厂不在请求作用域")
        ppap = await ppap_service.create_ppap(
            db,
            **req.model_dump(exclude_unset=True),
            user_id=scope.user.user_id,
            factory_id=factory_id,
        )
        return _to_response(ppap)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/{ppap_id}", response_model=ppap_schemas.PPAPResponse)
async def update_ppap(
    ppap_id: uuid.UUID,
    req: ppap_schemas.PPAPUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 CREATE 权限")

    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    if "product_line_code" in req.model_fields_set:
        check_product_line_access(req.product_line_code, scope)
    try:
        ppap = await ppap_service.update_ppap(
            db, ppap,
            user_id=scope.user.user_id,
            **req.model_dump(exclude_unset=True),
        )
        return _to_response(ppap)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/{ppap_id}/elements/{element_id}", response_model=ppap_schemas.PPAPElementResponse)
async def update_ppap_element(
    ppap_id: uuid.UUID,
    element_id: uuid.UUID,
    req: ppap_schemas.PPAPElementUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 CREATE 权限")
    if (req.status in {"approved", "not_applicable"} or req.customer_waiver is not None) and level < PermissionLevel.APPROVE:
        raise HTTPException(403, "材料批准和不适用确认需要 PPAP APPROVE 权限")

    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    element = next((item for item in ppap.current_elements if item.element_id == element_id), None)
    if element is None:
        raise HTTPException(404, "PPAP element not found")
    try:
        action = "review" if req.status in {"in_review", "approved", "not_applicable"} else None
        with scan_request(db, scope.user.user_id, action):
            element = await ppap_service.update_element(
                db, element,
                user_id=scope.user.user_id,
                **req.model_dump(exclude_unset=True),
            )
        return ppap_schemas.PPAPElementResponse.model_validate(element)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/{ppap_id}/elements/{element_id}/evidence", response_model=ppap_schemas.PPAPElementResponse, openapi_extra=UPLOAD_SCHEMA)
async def upload_ppap_evidence(
    ppap_id: uuid.UUID,
    element_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(reserve_upload),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(403, "上传证据需要 PPAP CREATE 权限")
    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    element = next((item for item in ppap.current_elements if item.element_id == element_id), None)
    if element is None:
        raise HTTPException(404, "PPAP element not found")
    try:
        with scan_request(db, scope.user.user_id, "upload"):
            file = await read_authorized_upload(request)
            element = await ppap_package_service.store_evidence(
                db, element, file.filename or "", file.data, scope.user.user_id, content_type=file.content_type,
            )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return ppap_schemas.PPAPElementResponse.model_validate(element)


@router.get("/{ppap_id}/elements/{element_id}/evidence", response_class=Response)
async def download_ppap_evidence(
    ppap_id: uuid.UUID,
    element_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 PPAP 模块的 VIEW 权限")
    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    element = next((item for item in ppap.elements if item.element_id == element_id), None)
    if element is None:
        raise HTTPException(404, "PPAP evidence not found")
    try:
        with scan_request(db, scope.user.user_id, "download"):
            evidence = await ppap_package_service.read_evidence(db, element)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    if evidence is None:
        raise HTTPException(404, "PPAP evidence not found")
    filename, content = evidence
    return Response(content, media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/{ppap_id}/transition", response_model=ppap_schemas.PPAPResponse)
async def transition_ppap(
    ppap_id: uuid.UUID,
    req: ppap_schemas.PPAPTransitionRequest,
    if_match: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    perm_level = await get_user_permission(scope.user, Module.PPAP, db)
    if req.action in ("approve", "reject", "register_customer_submission", "register_customer_decision"):
        if perm_level < PermissionLevel.APPROVE:
            raise HTTPException(403, "需要 manager 或 admin 权限")
    elif req.action in ("submit", "resubmit"):
        if perm_level < PermissionLevel.CREATE:
            raise HTTPException(403, "需要 engineer 或更高权限")

    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    if if_match is not None and re.fullmatch(r'"[1-9][0-9]{0,9}"', if_match) is None:
        raise HTTPException(400, "If-Match 应为带引号的提交版本号")
    try:
        action = "transition" if req.action in {"submit", "approve", "register_customer_submission"} else None
        with scan_request(db, scope.user.user_id, action):
            ppap = await ppap_service.transition_ppap(
                db, ppap, req.action, user_id=scope.user.user_id,
                rejection_reason=req.rejection_reason,
                expected_revision=int(if_match[1:-1]) if if_match else None,
                customer_decision=req.customer_decision,
            )
        return _to_response(ppap)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/{ppap_id}")
async def delete_ppap(
    ppap_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.PPAP, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 PPAP 模块的 CREATE 权限")

    ppap = await _get_scoped_ppap(db, ppap_id, scope)
    try:
        await ppap_service.delete_ppap(db, ppap, scope.user.user_id)
        return {"message": "PPAP 已删除"}
    except ValueError as e:
        raise HTTPException(400, str(e))
