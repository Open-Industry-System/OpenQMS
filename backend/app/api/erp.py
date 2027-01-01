"""ERP API routes."""
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.erp_deps import require_erp_api_key
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    apply_integration_scope,
    authorize_object,
    check_factory_access,
    check_product_line_access,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.audit import AuditLog
from app.models.customer_quality import Customer
from app.models.erp import (
    ERPConnection,
    ERPCostRecord,
    ERPCustomer,
    ERPInventoryBalance,
    ERPLocation,
    ERPMaterial,
    ERPPurchaseOrder,
    ERPSalesOrder,
    ERPShipment,
    ERPSupplier,
    ERPSyncJob,
)
from app.models.supplier import Supplier
from app.schemas import erp as schemas
from app.schemas.production_trace import ProductionTrace
from app.services.connector_retry import allow_probe
from app.services.erp_connector import test_erp_connection
from app.services.erp_crypto import encrypt_credential, sanitize_config
from app.services.erp_service import ERPIngestionService, ERPTraceabilityService
from app.services.erp_service import supplier_scope as _supplier_scope
from app.services.ingest_auth import issue_key, reject_submitted_key
from app.services.ingest_budget import require_storage, reserve_ingest
from app.services.integration_health import read_connection_health
from app.services.production_trace import trace_lot

router = APIRouter(prefix="/api/erp", tags=["erp"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _check_factory_access(entity, scope: RequestScope, db: AsyncSession):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    product_line = getattr(entity, "product_line_code", None)
    if not isinstance(entity, ERPConnection) and getattr(entity, "connection_id", None):
        parent = await db.get(ERPConnection, entity.connection_id)
        if parent is None:
            raise HTTPException(status_code=404, detail="对象不存在")
        await _check_factory_access(parent, scope, db)
        if entity.factory_id != parent.factory_id or product_line != parent.product_line_code:
            raise HTTPException(status_code=404, detail="对象不存在")
    try:
        check_product_line_access(product_line, scope)
    except HTTPException:
        raise HTTPException(status_code=404, detail="对象不存在")
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="Connection not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="Connection not found")


def _validate_rest_config(connector_type: str, config: dict) -> dict:
    if connector_type != "rest":
        return config
    try:
        validated = schemas.RESTConfig.model_validate(config)
    except ValidationError as e:
        errors = e.errors(include_input=False, include_context=False)[:16]
        detail = errors[0]["msg"] if len(errors) == 1 else errors
        raise HTTPException(status_code=400, detail=detail)
    return validated.model_dump(exclude_none=True)


def _process_credentials(config: dict) -> dict:
    auth_config = config.get("auth_config")
    if not auth_config:
        return config
    # NOTE: username is NOT encrypted — needed in plaintext for Basic auth
    for field in ("outbound_api_key", "token", "password", "secret"):
        plaintext = auth_config.get(field)
        if plaintext:
            encrypted_field = f"{field}_encrypted"
            auth_config[encrypted_field] = encrypt_credential(plaintext)
            auth_config.pop(field, None)
    return config


def _mask_entity(entity, permission_level: int):
    """Apply field-level masking for viewer/QE roles on supplier/customer data.

    Mask when permission_level < 4 (APPROVE). Manager/admin or any role with
    level >= 4 sees full values. Uses resolved module-level permission, not
    role_key, so custom roles with ERP level 4/5 are correctly handled.
    """
    from copy import copy

    if permission_level >= 4:  # APPROVE or above
        return entity

    # Only mask ERPSupplier and ERPCustomer
    is_supplier = hasattr(entity, "bank_info")
    is_customer = hasattr(entity, "tax_id") and not is_supplier
    if not is_supplier and not is_customer:
        return entity

    masked = copy(entity)
    if is_supplier:
        if getattr(masked, "bank_info", None):
            masked.bank_info = "***"
        if getattr(masked, "tax_id", None):
            tid = masked.tax_id
            masked.tax_id = tid[:6] + "****" if len(tid) > 6 else "****"
    if is_customer:
        if getattr(masked, "tax_id", None):
            tid = masked.tax_id
            masked.tax_id = tid[:6] + "****" if len(tid) > 6 else "****"
    return masked


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

@router.post("/connections")
async def create_connection(
    data: schemas.ERPConnectionCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="权限不足")

    reject_submitted_key(data.config)
    config = _validate_rest_config(data.connector_type, data.config)
    config = _process_credentials(config)

    check_product_line_access(data.product_line_code, scope)
    factory_id = await resolve_create_factory_id(db, scope, product_line_code=data.product_line_code)
    check_factory_access(factory_id, scope)
    conn = ERPConnection(
        name=data.name,
        connector_type=data.connector_type,
        config=config,
        product_line_code=data.product_line_code,
        created_by=scope.user.user_id,
        factory_id=factory_id,
    )
    db.add(conn)
    await db.flush()

    await validate_factory_invariant(conn, db)

    # Create sync jobs for all 9 data types
    for data_type in ["suppliers", "customers", "materials", "locations",
                      "purchase_orders", "sales_orders", "inventory_balances",
                      "shipments", "cost_records"]:
        db.add(ERPSyncJob(connection_id=conn.connection_id, data_type=data_type, factory_id=conn.factory_id))

    await db.commit()
    out = schemas.ERPConnectionOut.model_validate(conn)
    out.config = sanitize_config(out.config)
    return out


@router.get("/connections")
async def list_connections(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")

    query = select(ERPConnection)
    # Factory filtering
    if scope.effective_factory_id:
        query = query.where(ERPConnection.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        if scope.factory_scope.accessible_factory_ids:
            query = query.where(ERPConnection.factory_id.in_(scope.factory_scope.accessible_factory_ids))
        else:
            query = query.where(False)
    # Product line filtering
    if scope.pl_scope.mode == "NONE":
        return schemas.ERPConnectionListResponse(items=[], total=0, page=page, page_size=page_size)
    elif scope.pl_scope.mode == "EXPLICIT":
        query = query.where(ERPConnection.product_line_code.in_(scope.pl_scope.codes or []))

    total_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = total_result.scalar()

    result = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    items = result.scalars().all()
    health = await read_connection_health(db, items, ERPSyncJob)

    # Explicitly sanitize config for each item (defense-in-depth: schema
    # validator also runs, but explicit sanitize_config is belt-and-suspenders).
    sanitized_items = []
    for i in items:
        out = schemas.ERPConnectionListItem.model_validate({
            **schemas.ERPConnectionOut.model_validate(i).model_dump(),
            "health": health[i.connection_id],
        })
        out.config = sanitize_config(out.config)
        sanitized_items.append(out)

    return schemas.ERPConnectionListResponse(
        items=sanitized_items,
        total=total, page=page, page_size=page_size,
    )


@router.get("/connections/{connection_id}")
async def get_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")

    conn = await db.get(ERPConnection, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    await _check_factory_access(conn, scope, db)
    out = schemas.ERPConnectionOut.model_validate(conn)
    out.config = sanitize_config(out.config)
    return out


@router.post("/connections/{connection_id}/rotate-inbound-key")
async def rotate_inbound_key(
    connection_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    conn = await authorize_object(
        db, scope, ERPConnection, connection_id, Module.ERP, PermissionLevel.APPROVE, lock=True,
    )
    if not conn.is_active:
        raise HTTPException(404, "Connection not found")
    await _check_factory_access(conn, scope, db)
    token = issue_key(conn, db, scope.user.user_id)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"inbound_api_key": token}


@router.put("/connections/{connection_id}")
async def update_connection(
    connection_id: uuid.UUID,
    data: schemas.ERPConnectionUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="权限不足")

    conn = await db.get(ERPConnection, connection_id, with_for_update=True, populate_existing=True)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    await _check_factory_access(conn, scope, db)

    if "product_line_code" in data.model_fields_set:
        check_product_line_access(data.product_line_code, scope)
    if data.product_line_code is not None:
        destination_factory = await resolve_create_factory_id(db, scope, data.product_line_code)
        check_factory_access(destination_factory, scope)
        if destination_factory != conn.factory_id:
            raise HTTPException(status_code=403, detail="产品线必须属于当前工厂")

    # Validate new product_line_code BEFORE applying changes
    if data.product_line_code is not None and data.product_line_code != conn.product_line_code:
        if scope.pl_scope.mode == "NONE" or scope.pl_scope.mode == "EXPLICIT" and data.product_line_code not in (scope.pl_scope.codes or []):
            raise HTTPException(status_code=403, detail="无权访问该产品线")

    if ("product_line_code" in data.model_fields_set and data.product_line_code != conn.product_line_code
            and await ERPIngestionService.has_history(db, conn.connection_id)):
        raise HTTPException(409, "已有历史数据或正在同步，请新建 ERP 连接")
    reject_submitted_key(data.config)
    if data.config is not None:
        data.config = _validate_rest_config(data.connector_type or conn.connector_type, data.config)
        data.config = _process_credentials(data.config)
    elif data.connector_type == "rest" and conn.connector_type != "rest":
        # A mock connection can contain unvalidated settings.
        _validate_rest_config("rest", conn.config or {})

    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(conn, field, value)

    await db.commit()
    await db.refresh(conn)
    out = schemas.ERPConnectionOut.model_validate(conn)
    out.config = sanitize_config(out.config)
    return out


@router.delete("/connections/{connection_id}")
async def delete_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.ADMIN:
        raise HTTPException(status_code=403, detail="权限不足")

    conn = await db.get(ERPConnection, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    await _check_factory_access(conn, scope, db)
    await db.delete(conn)
    await db.commit()
    return {"message": "Deleted"}


@router.post("/connections/{connection_id}/test")
async def test_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="权限不足")

    conn = await db.get(ERPConnection, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    await _check_factory_access(conn, scope, db)

    if not await allow_probe(db, scope.user.user_id):
        raise HTTPException(status_code=429, detail="连接测试过于频繁", headers={"Retry-After": "60"})

    # The connector decrypts at the send boundary. Never mutate the stored
    # nested auth_config by adding plaintext to a shallow copy.
    return await test_erp_connection(conn.connector_type, conn.config)



@router.post("/connections/{connection_id}/sync")
async def trigger_sync(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """Schedule a sync for this connection.

    Jobs are picked up by the background sync loop within ~60s.
    For synchronous execution in tests, call ERPSyncService.sync_all() directly.
    """
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="权限不足")

    conn = await db.get(ERPConnection, connection_id)
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    await _check_factory_access(conn, scope, db)
    if not conn.is_active:
        raise HTTPException(status_code=400, detail="Connection is inactive")

    # Reset all jobs to pending
    await db.execute(
        text("UPDATE erp_sync_jobs SET status = 'pending', next_run_at = NOW() WHERE connection_id = :conn_id")
        .bindparams(conn_id=str(connection_id))
    )
    await db.commit()
    return {"message": "Sync scheduled", "connection_id": str(connection_id)}


# ---------------------------------------------------------------------------
# Ingestion (API Key auth)
# ---------------------------------------------------------------------------

@router.post("/ingest")
async def ingest_data(
    request: Request,
    data: schemas.ERPIngestRequest,
    db: AsyncSession = Depends(get_db),
    connection: ERPConnection = Depends(require_erp_api_key),
):
    if not connection.is_active:
        raise HTTPException(status_code=401, detail="Connection is inactive")
    await reserve_ingest(db, connection, len(data.items), len(await request.body()))
    try:
        result = await ERPIngestionService.ingest(db, {
            "data_type": data.data_type,
            "connection_id": str(connection.connection_id),
            "items": data.items,
        }, authenticated=connection)
        await db.flush()
        await require_storage(db)
        await db.commit()
        return result
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(409, "ERP 连接已变更，请重新认证") from exc
    except Exception:
        await db.rollback()
        raise


# ---------------------------------------------------------------------------
# Data queries
# ---------------------------------------------------------------------------

async def _supplier_record(db, scope, supplier_id, *, write=False, target_id=None):
    source = _supplier_scope(
        apply_integration_scope(select(ERPSupplier), ERPSupplier, ERPConnection, scope),
        check_target=not write,
    ).where(ERPSupplier.erp_supplier_id == supplier_id).execution_options(populate_existing=True)
    supplier = await db.scalar(source)
    if supplier is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    if not write:
        return supplier

    # Match import lock order: connection, optional target, ERP mapping.
    try:
        parent = await ERPIngestionService.connection_scope(db, supplier.connection_id, supplier.factory_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Supplier not found") from exc
    if target_id is not None:
        target = await authorize_object(db, scope, Supplier, target_id, Module.SUPPLIER, lock=True)
        check_product_line_access(target.product_scope, scope)
        if target.factory_id != parent.factory_id or target.product_scope != parent.product_line_code:
            raise HTTPException(status_code=404, detail="Supplier not found")
    supplier = await db.scalar(source.where(
        ERPSupplier.connection_id == parent.connection_id,
    ).with_for_update(of=ERPSupplier))
    if supplier is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    supplier.openqms_supplier_id = target_id
    supplier.link_status = "linked" if target_id else "unlinked"
    db.add(AuditLog(
        table_name="erp_suppliers", record_id=supplier_id, factory_id=supplier.factory_id,
        action="ERP_SUPPLIER_LINK" if target_id else "ERP_SUPPLIER_UNLINK",
        new_values={"supplier_id": str(target_id) if target_id else None}, operated_by=scope.user.user_id,
    ))
    await db.commit()
    return supplier


async def _list_entities(
    db: AsyncSession, scope: RequestScope, model, out_schema,
    page: int, page_size: int,
    filters: dict = None,
):
    query = apply_integration_scope(select(model), model, ERPConnection, scope)
    if model is ERPSupplier:
        query = _supplier_scope(query.execution_options(populate_existing=True))

    if filters:
        for field, value in filters.items():
            if value:
                query = query.where(getattr(model, field) == value)
    total_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = total_result.scalar()
    result = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    items = result.scalars().all()
    # Apply masking for supplier/customer responses
    perm_level = await get_user_permission(scope.user, Module.ERP, db)
    masked_items = [_mask_entity(i, perm_level.value) for i in items]
    return {
        "items": [out_schema.model_validate(m) for m in masked_items],
        "total": total, "page": page, "page_size": page_size,
    }


@router.get("/suppliers")
async def list_suppliers(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    link_status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPSupplier, schemas.SupplierOut, page, page_size,
                                {"link_status": link_status})


@router.get("/suppliers/{supplier_id}")
async def get_supplier(
    supplier_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")

    sup = await _supplier_record(db, scope, supplier_id)
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.SupplierOut.model_validate(_mask_entity(sup, perm.value))


@router.post("/suppliers/{supplier_id}/link")
async def link_supplier(
    supplier_id: uuid.UUID,
    data: schemas.LinkSupplierRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="权限不足")

    sup = await _supplier_record(db, scope, supplier_id, write=True, target_id=data.supplier_id)
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.SupplierOut.model_validate(_mask_entity(sup, perm.value))


@router.post("/suppliers/{supplier_id}/unlink")
async def unlink_supplier(
    supplier_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="权限不足")

    sup = await _supplier_record(db, scope, supplier_id, write=True)
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.SupplierOut.model_validate(_mask_entity(sup, perm.value))


@router.get("/customers")
async def list_customers(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    link_status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPCustomer, schemas.CustomerOut, page, page_size,
                                {"link_status": link_status})


@router.get("/customers/{customer_id}")
async def get_customer(
    customer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")

    cust = await db.get(ERPCustomer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    await _check_factory_access(cust, scope, db)
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.CustomerOut.model_validate(_mask_entity(cust, perm.value))


@router.post("/customers/{customer_id}/link")
async def link_customer(
    customer_id: uuid.UUID,
    data: schemas.LinkCustomerRequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="权限不足")

    # Check both object boundaries before taking write locks. Follow the
    # importer's lock order: connection, OpenQMS customer, ERP mapping.
    scoped = apply_integration_scope(
        select(ERPCustomer), ERPCustomer, ERPConnection, scope,
    ).where(
        ERPCustomer.erp_customer_id == customer_id,
        ERPCustomer.factory_id == ERPConnection.factory_id,
    )
    source = await db.scalar(scoped)
    if source is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    try:
        parent = await ERPIngestionService.connection_scope(db, source.connection_id, source.factory_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Customer not found") from exc
    target = await authorize_object(
        db, scope, Customer, data.customer_id, Module.CUSTOMER_QUALITY, lock=True,
    )
    if target.factory_id != parent.factory_id:
        raise HTTPException(status_code=404, detail="Customer not found")
    cust = await db.scalar(scoped.where(
        ERPCustomer.connection_id == parent.connection_id,
    ).with_for_update(of=ERPCustomer).execution_options(populate_existing=True))
    if cust is None or (cust.product_line_code is not None and cust.product_line_code != parent.product_line_code):
        raise HTTPException(status_code=404, detail="Customer not found")
    cust.openqms_customer_id = target.customer_id
    cust.link_status = "linked"
    await db.commit()
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.CustomerOut.model_validate(_mask_entity(cust, perm.value))


@router.post("/customers/{customer_id}/unlink")
async def unlink_customer(
    customer_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="权限不足")

    cust = await db.get(ERPCustomer, customer_id)
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    await _check_factory_access(cust, scope, db)
    cust.openqms_customer_id = None
    cust.link_status = "unlinked"
    await db.commit()
    perm = await get_user_permission(scope.user, Module.ERP, db)
    return schemas.CustomerOut.model_validate(_mask_entity(cust, perm.value))


@router.get("/materials")
async def list_materials(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPMaterial, schemas.MaterialOut, page, page_size)


@router.get("/locations")
async def list_locations(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPLocation, schemas.LocationOut, page, page_size)


@router.get("/purchase-orders")
async def list_purchase_orders(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPPurchaseOrder, schemas.PurchaseOrderOut, page, page_size)


@router.get("/sales-orders")
async def list_sales_orders(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPSalesOrder, schemas.SalesOrderOut, page, page_size)


@router.get("/inventory-balances")
async def list_inventory_balances(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPInventoryBalance, schemas.InventoryBalanceOut, page, page_size)


@router.get("/shipments")
async def list_shipments(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPShipment, schemas.ShipmentOut, page, page_size)


@router.get("/cost-records")
async def list_cost_records(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    return await _list_entities(db, scope, ERPCostRecord, schemas.CostRecordOut, page, page_size)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@router.get("/dashboard")
async def get_dashboard(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")

    kpis: list[schemas.DashboardKPI] = []

    if (scope.factory_scope.accessible_factory_ids == [] or scope.pl_scope.mode == "NONE"
            or (scope.pl_scope.mode == "EXPLICIT" and not scope.pl_scope.codes)):
        return schemas.ERPDashboardResponse(
            sync_health=[], coq_summary={}, pending_actions=[],
            inventory_alerts=[], shipment_risks=[], kpis=[],
        )

    def scoped(model, *columns):
        query = apply_integration_scope(select(*columns).select_from(model), model, ERPConnection, scope)
        if model is not ERPConnection:
            query = query.where(model.factory_id == ERPConnection.factory_id)
        if model is ERPSupplier:
            query = _supplier_scope(query)
        return query

    conn_active, conn_total = (await db.execute(scoped(
        ERPConnection, func.count().filter(ERPConnection.is_active), func.count(),
    ))).one()
    kpis.append(schemas.DashboardKPI(
        label="活跃连接", value=f"{conn_active}/{conn_total}",
        status="success" if conn_active > 0 else "error",
    ))

    jobs = (await db.execute(scoped(
        ERPSyncJob, ERPSyncJob.data_type, ERPSyncJob.status, ERPSyncJob.completed_at,
    ))).all()
    sync_health = [{"data_type": job.data_type, "status": job.status, "last_sync": job.completed_at} for job in jobs]
    sync_success = sum(job.status == "completed" for job in jobs)
    sync_failed = sum(job.status == "failed" for job in jobs)
    kpis.append(schemas.DashboardKPI(
        label="同步状态",
        value=f"{sync_success} 成功 / {sync_failed} 失败",
        status="error" if sync_failed > 0 else "success" if sync_success > 0 else "warning",
    ))

    for model, label in ((ERPSupplier, "供应商关联率"), (ERPCustomer, "客户关联率")):
        linked, total = (await db.execute(scoped(
            model, func.count().filter(model.link_status == "linked"), func.count(),
        ))).one()
        kpis.append(schemas.DashboardKPI(
            label=label, value=f"{linked}/{total}",
            status="success" if total == 0 or linked / total >= 0.5 else "warning",
        ))

    coq_total = float(await db.scalar(scoped(ERPCostRecord, func.sum(ERPCostRecord.amount))) or 0)
    kpis.append(schemas.DashboardKPI(
        label="质量成本总计", value=f"¥{coq_total:,.2f}",
        status="warning" if coq_total > 0 else "success",
    ))
    costs = scoped(ERPCostRecord, ERPCostRecord.cost_category, func.sum(ERPCostRecord.amount))
    costs = costs.where(ERPCostRecord.cost_date >= func.date_trunc("month", func.now()))
    coq_summary = {category: float(total) for category, total in (
        await db.execute(costs.group_by(ERPCostRecord.cost_category))
    ).all()}

    return schemas.ERPDashboardResponse(
        sync_health=sync_health,
        coq_summary=coq_summary,
        pending_actions=[],
        inventory_alerts=[],
        shipment_risks=[],
        kpis=kpis,
    )


# ---------------------------------------------------------------------------
# Traceability
# ---------------------------------------------------------------------------

@router.get("/production-trace", response_model=ProductionTrace)
async def production_trace(
    response: Response,
    lot_no: str = Query(..., min_length=1, max_length=100),
    product_line_code: str | None = Query(None, min_length=1, max_length=50),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await trace_lot(db, scope, lot_no, product_line_code=product_line_code)
    except PermissionError:
        raise HTTPException(403, "当前无权查看追溯结果") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/traceability")
async def query_traceability(
    lot_no: str,
    direction: str = Query("forward", pattern=r"^(forward|backward)$"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.ERP, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="权限不足")
    factories = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    lines = None if scope.pl_scope.mode == "ALL" else scope.pl_scope.codes or []
    return await ERPTraceabilityService.query(
        db, lot_no, direction, factory_ids=factories, product_line_codes=lines,
        include_mes=await get_user_permission(scope.user, Module.MES, db) >= PermissionLevel.VIEW,
    )
