import copy
import uuid
from datetime import UTC, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.mes_deps import require_mes_api_key
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    authorize_object,
    check_factory_access,
    check_product_line_access,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.mes import (
    MESConnection,
    MESEquipmentStatus,
    MESProductionOrder,
    MESScrapRecord,
    MESSyncJob,
)
from app.models.product_line import ProductLine
from app.schemas import mes as schemas
from app.services.connector_retry import allow_probe
from app.services.connector_security import credential_context
from app.services.ingest_auth import issue_key, reject_submitted_key
from app.services.ingest_budget import require_storage, reserve_ingest
from app.services.integration_health import read_connection_health
from app.services.mes_connector import get_mes_connector_by_config, test_mes_connection
from app.services.mes_crypto import encrypt_bound_credential, encrypt_credential, sanitize_config
from app.services.mes_measurement_budget import MeasurementBusy
from app.services.mes_service import MESIngestionService, MESPushService, MESSyncService, valid_mes_line

router = APIRouter(prefix="/api/mes", tags=["mes"])


# ---------------------------------------------------------------------------
# Helper: factory access check
# ---------------------------------------------------------------------------

def _check_factory_access(entity, scope: RequestScope):
    """Raise 404 if entity's factory_id is not in the user's accessible factories."""
    if not hasattr(entity, "factory_id") or entity.factory_id is None:
        return
    if scope.effective_factory_id and entity.factory_id != scope.effective_factory_id:
        raise HTTPException(status_code=404, detail="Connection not found")
    if scope.factory_scope.accessible_factory_ids is not None:
        if entity.factory_id not in scope.factory_scope.accessible_factory_ids:
            raise HTTPException(status_code=404, detail="Connection not found")


# ---------------------------------------------------------------------------
# Helper: validate REST config
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Helper: process credentials in config
# ---------------------------------------------------------------------------

def _process_credentials(config: dict) -> dict:
    """Encrypt outbound credentials. Mutates config in place."""
    auth_config = config.get("auth_config")
    if not auth_config:
        return config

    # Encrypt outbound credentials
    for field in ("outbound_api_key", "token", "password", "secret", "username"):
        plaintext = auth_config.get(field)
        if plaintext:
            encrypted_field = f"{field}_encrypted"
            auth_config[encrypted_field] = (
                encrypt_bound_credential(plaintext, credential_context(config))
                if config.get("base_url") else encrypt_credential(plaintext)
            )
            auth_config.pop(field, None)

    return config


# ---------------------------------------------------------------------------
# Helper: strip "***" placeholders from auth_config
# ---------------------------------------------------------------------------

def _prepare_connection_update(old_type: str, old: dict, new_type: str, submitted: dict) -> dict:
    """Retained credentials cannot cross connector, auth or canonical origin."""
    merged = {**copy.deepcopy(old), **copy.deepcopy(submitted)}
    def boundary(connector_type, config):
        if connector_type != "rest":
            return connector_type
        try:
            return credential_context(config)
        except ValueError:
            # Legacy malformed origins can be repaired, but never retain secrets.
            return (connector_type, "invalid-origin")
    if boundary(old_type, old) != boundary(new_type, merged):
        # Accept only fresh plaintext fields explicitly re-entered by the user.
        supplied_auth = submitted.get("auth_config") or {}
        merged["auth_config"] = {k: v for k, v in supplied_auth.items()
                                 if not k.endswith(("_encrypted", "_hash")) and v not in ("***", "********")}
    return merged


def _strip_placeholder_credentials(config: dict) -> dict:
    """Remove fields with '***' placeholder values from auth_config."""
    auth_config = config.get("auth_config")
    if not auth_config:
        return config

    keys_to_remove = [k for k, v in auth_config.items() if v == "***"]
    for k in keys_to_remove:
        auth_config.pop(k, None)

    return config


# ---------------------------------------------------------------------------
# Helper: apply factory + product-line scope filters to a query
# ---------------------------------------------------------------------------

def _apply_scope_filters(query, model, scope: RequestScope):
    """Apply factory_id and product_line_code filters based on RequestScope."""
    if scope.effective_factory_id:
        query = query.where(model.factory_id == scope.effective_factory_id)
    if scope.factory_scope.accessible_factory_ids is not None:
        query = query.where(model.factory_id.in_(scope.factory_scope.accessible_factory_ids))
    if scope.pl_scope.mode == "NONE":
        return query.where(False)
    if scope.pl_scope.mode == "EXPLICIT":
        query = query.where(model.product_line_code.in_(scope.pl_scope.codes or []))
    return query.where(valid_mes_line(model))


async def _locked_line_factory(db, scope, code, expected=None):
    check_product_line_access(code, scope)
    factory_id = await db.scalar(
        select(ProductLine.factory_id).where(ProductLine.code == code).with_for_update(read=True)
    )
    if (factory_id is None or (expected is not None and factory_id != expected)
            or (scope.effective_factory_id is not None and scope.effective_factory_id != factory_id)):
        raise HTTPException(404, "Product line not found")
    check_factory_access(factory_id, scope)
    return factory_id


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

@router.get("/connections", response_model=schemas.MESConnectionListResponse)
async def list_connections(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    # Product line filtering
    if scope.pl_scope.mode == "NONE":
        return schemas.MESConnectionListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    query = select(MESConnection).where(MESConnection.is_active == True)
    query = _apply_scope_filters(query, MESConnection, scope)

    count_query = select(func.count()).select_from(MESConnection).where(MESConnection.is_active == True)
    count_query = _apply_scope_filters(count_query, MESConnection, scope)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()
    health = await read_connection_health(db, items, MESSyncJob)

    return schemas.MESConnectionListResponse(
        items=[
            schemas.MESConnectionListItem.model_validate({
                **{k: getattr(c, k) for k in c.__mapper__.columns.keys()},
                "config": sanitize_config(c.config),
                "health": health[c.connection_id],
            })
            for c in items
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/connections", response_model=schemas.MESConnectionResponse, status_code=201)
async def create_connection(
    req: schemas.MESConnectionCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    # Validate REST config first
    reject_submitted_key(req.config)
    config = _validate_rest_config(req.connector_type, req.config)

    # Process credentials
    config = _process_credentials(config)

    factory_id = await _locked_line_factory(db, scope, req.product_line_code)
    connection = MESConnection(
        name=req.name,
        connector_type=req.connector_type,
        config=config,
        product_line_code=req.product_line_code,
        created_by=scope.user.user_id,
        is_active=True,
        factory_id=factory_id,
    )
    db.add(connection)
    await db.flush()

    # Validate factory_id consistency
    await validate_factory_invariant(connection, db)

    # Create 4 sync jobs
    await MESSyncService.create_sync_jobs_for_connection(db, connection.connection_id)

    await db.commit()
    await db.refresh(connection)

    return schemas.MESConnectionResponse.model_validate({
        **{k: getattr(connection, k) for k in connection.__mapper__.columns.keys()},
        "config": sanitize_config(connection.config),
    })


@router.get("/connections/{connection_id}", response_model=schemas.MESConnectionResponse)
async def get_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    conn = await db.get(MESConnection, connection_id)
    if not conn or not conn.is_active:
        raise HTTPException(status_code=404, detail="Connection not found")

    _check_factory_access(conn, scope)

    # Product line access check
    if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        if conn.product_line_code not in scope.pl_scope.codes:
            raise HTTPException(status_code=404, detail="Connection not found")
    elif scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=404, detail="Connection not found")

    return schemas.MESConnectionResponse.model_validate({
        **{k: getattr(conn, k) for k in conn.__mapper__.columns.keys()},
        "config": sanitize_config(conn.config),
    })


@router.post("/connections/{connection_id}/rotate-inbound-key")
async def rotate_inbound_key(
    connection_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    conn = await authorize_object(
        db, scope, MESConnection, connection_id, Module.MES, PermissionLevel.APPROVE, lock=True,
    )
    if not conn.is_active:
        raise HTTPException(404, "Connection not found")
    await _locked_line_factory(db, scope, conn.product_line_code, conn.factory_id)
    token = issue_key(conn, db, scope.user.user_id)
    await MESPushService.cancel_pending(db, connection_id)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"inbound_api_key": token}


@router.put("/connections/{connection_id}", response_model=schemas.MESConnectionResponse)
async def update_connection(
    connection_id: uuid.UUID,
    req: schemas.MESConnectionUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    conn = await authorize_object(
        db, scope, MESConnection, connection_id, Module.MES, PermissionLevel.APPROVE, lock=True,
    )
    if not conn.is_active:
        raise HTTPException(status_code=404, detail="Connection not found")
    _check_factory_access(conn, scope)
    await _locked_line_factory(db, scope, conn.product_line_code, conn.factory_id)
    if req.product_line_code is not None and req.product_line_code != conn.product_line_code:
        await _locked_line_factory(db, scope, req.product_line_code, conn.factory_id)

    reject_submitted_key(req.config)
    # Merge config
    if req.config is not None or req.connector_type is not None:
        try:
            merged_config = _prepare_connection_update(
                conn.connector_type, conn.config or {}, req.connector_type or conn.connector_type, req.config or {}
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        merged_config = _strip_placeholder_credentials(merged_config)

        # Validate merged config
        connector_type = req.connector_type or conn.connector_type
        merged_config = _validate_rest_config(connector_type, merged_config)

        # Process credentials
        merged_config = _process_credentials(merged_config)

        # Final guard: validate resulting connector_type + config
        try:
            get_mes_connector_by_config(connector_type, merged_config)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        conn.config = merged_config

    if req.connector_type is not None:
        conn.connector_type = req.connector_type

    if req.name is not None:
        conn.name = req.name

    if req.is_active is not None:
        conn.is_active = req.is_active

    if req.product_line_code is not None:
        conn.product_line_code = req.product_line_code

    if db.is_modified(conn):
        await MESPushService.cancel_pending(db, connection_id)
    await validate_factory_invariant(conn, db)
    await db.commit()
    await db.refresh(conn)

    return schemas.MESConnectionResponse.model_validate({
        **{k: getattr(conn, k) for k in conn.__mapper__.columns.keys()},
        "config": sanitize_config(conn.config),
    })


@router.delete("/connections/{connection_id}", status_code=204)
async def delete_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    conn = await db.get(MESConnection, connection_id, with_for_update=True, populate_existing=True)
    if not conn or not conn.is_active:
        raise HTTPException(status_code=404, detail="Connection not found")

    _check_factory_access(conn, scope)

    # Product line access check
    if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        if conn.product_line_code not in scope.pl_scope.codes:
            raise HTTPException(status_code=404, detail="Connection not found")
    elif scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=404, detail="Connection not found")

    # Soft delete
    conn.is_active = False

    # Cancel running/pending sync jobs
    await db.execute(
        select(MESSyncJob)
        .where(MESSyncJob.connection_id == connection_id)
        .where(MESSyncJob.status.in_(["pending", "running"]))
    )
    # Update sync jobs to cancelled
    from sqlalchemy import update as sa_update
    await db.execute(
        sa_update(MESSyncJob)
        .where(MESSyncJob.connection_id == connection_id)
        .where(MESSyncJob.status.in_(["pending", "running"]))
        .values(status="cancelled")
    )

    await MESPushService.cancel_pending(db, connection_id)
    await db.commit()
    return None


@router.post("/connections/{connection_id}/test")
async def test_connection(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    conn = await db.get(MESConnection, connection_id)
    if not conn or not conn.is_active:
        raise HTTPException(status_code=404, detail="Connection not found")

    _check_factory_access(conn, scope)

    # Product line access check
    if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        if conn.product_line_code not in scope.pl_scope.codes:
            raise HTTPException(status_code=404, detail="Connection not found")
    elif scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=404, detail="Connection not found")

    # Validate config completeness
    config = conn.config or {}
    if conn.connector_type == "rest":
        if not config.get("base_url"):
            return {"ok": False, "error": "Missing base_url in config"}
        if not config.get("endpoints"):
            return {"ok": False, "error": "Missing endpoints in config"}

    if not await allow_probe(db, scope.user.user_id):
        raise HTTPException(status_code=429, detail="连接测试过于频繁", headers={"Retry-After": "60"})

    # Lightweight HTTP probe
    result = await test_mes_connection(conn, db)
    return result


# ---------------------------------------------------------------------------
# Ingest (API Key auth, no JWT)
# ---------------------------------------------------------------------------

@router.post("/ingest")
async def ingest_data(
    request: Request,
    db: AsyncSession = Depends(get_db),
    conn: MESConnection = Depends(require_mes_api_key),
):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    # Validate body is a dict
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    # Pre-check data_type
    data_type = body.get("data_type")
    if not data_type:
        raise HTTPException(status_code=400, detail="Missing data_type")

    # Enforce product_line_code from connection
    body["connection_id"] = str(conn.connection_id)
    if conn.product_line_code:
        body["product_line_code"] = conn.product_line_code
    # Pass factory_id from connection for ingestion
    if conn.factory_id:
        body["factory_id"] = str(conn.factory_id)

    # Manual validation with TypeAdapter
    adapter = TypeAdapter(schemas.MESIngestRequest)
    try:
        validated = adapter.validate_python(body)
    except ValidationError as e:
        errors = e.errors(include_input=False, include_context=False)[:16]
        detail = errors[0]["msg"] if len(errors) == 1 else errors
        raise HTTPException(status_code=400, detail=detail)

    records = len(validated.values) if validated.data_type == "measurement" else 1
    await reserve_ingest(db, conn, records, len(await request.body()))
    try:
        # Recheck the same authenticated version and server-side scope for every data type.
        result = await MESIngestionService.ingest(db, validated.model_dump(), authenticated=conn)
    except MeasurementBusy as exc:
        raise HTTPException(429, "MES_MEASUREMENT_BUSY", headers={"Retry-After": "60"}) from exc
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.flush()
    await require_storage(db)
    await db.commit()
    return result


# ---------------------------------------------------------------------------
# Manual sync
# ---------------------------------------------------------------------------

@router.post("/connections/{connection_id}/sync", status_code=202)
async def manual_sync(
    connection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 APPROVE 权限")

    conn = await db.get(MESConnection, connection_id)
    if not conn or not conn.is_active:
        raise HTTPException(status_code=404, detail="Connection not found")

    _check_factory_access(conn, scope)

    # Product line access check
    if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        if conn.product_line_code not in scope.pl_scope.codes:
            raise HTTPException(status_code=404, detail="Connection not found")
    elif scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=404, detail="Connection not found")

    try:
        result = await MESSyncService.manual_sync(db, connection_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return result


# ---------------------------------------------------------------------------
# Production Orders
# ---------------------------------------------------------------------------

@router.get("/production-orders", response_model=schemas.MESProductionOrderListResponse)
async def list_production_orders(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    status: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 VIEW 权限")

    # Product line filtering
    if scope.pl_scope.mode == "NONE":
        return schemas.MESProductionOrderListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    query = select(MESProductionOrder)
    if status:
        query = query.where(MESProductionOrder.status == status)
    query = _apply_scope_filters(query, MESProductionOrder, scope)
    query = query.order_by(MESProductionOrder.started_at.desc())

    # Count query
    count_query = select(func.count()).select_from(query.subquery())
    total_res = await db.execute(count_query)
    total = total_res.scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    return schemas.MESProductionOrderListResponse(
        items=[schemas.MESProductionOrderResponse.model_validate(o) for o in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/production-orders/{order_id}", response_model=schemas.MESProductionOrderResponse)
async def get_production_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 VIEW 权限")

    order = await db.scalar(_apply_scope_filters(
        select(MESProductionOrder).where(MESProductionOrder.order_id == order_id), MESProductionOrder, scope,
    ))
    if not order:
        raise HTTPException(status_code=404, detail="Production order not found")

    _check_factory_access(order, scope)

    # Product line access check
    if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        if order.product_line_code not in scope.pl_scope.codes:
            raise HTTPException(status_code=404, detail="Production order not found")
    elif scope.pl_scope.mode == "NONE":
        raise HTTPException(status_code=404, detail="Production order not found")

    return schemas.MESProductionOrderResponse.model_validate(order)


# ---------------------------------------------------------------------------
# Equipment Status
# ---------------------------------------------------------------------------

@router.get("/equipment-status", response_model=list[schemas.MESEquipmentStatusResponse])
async def list_equipment_status(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 VIEW 权限")

    # Product line filtering
    if scope.pl_scope.mode == "NONE":
        return []

    query = select(MESEquipmentStatus)
    query = _apply_scope_filters(query, MESEquipmentStatus, scope)
    query = query.order_by(MESEquipmentStatus.recorded_at.desc())

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    return [schemas.MESEquipmentStatusResponse.model_validate(e) for e in items]


# ---------------------------------------------------------------------------
# Scrap Records
# ---------------------------------------------------------------------------

@router.get("/scrap-records", response_model=schemas.MESScrapRecordListResponse)
async def list_scrap_records(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    defect_type: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 VIEW 权限")

    # Product line filtering
    if scope.pl_scope.mode == "NONE":
        return schemas.MESScrapRecordListResponse(
            items=[], total=0, page=page, page_size=page_size,
        )

    query = select(MESScrapRecord)
    if defect_type:
        query = query.where(MESScrapRecord.defect_type == defect_type)
    query = _apply_scope_filters(query, MESScrapRecord, scope)
    query = query.order_by(MESScrapRecord.recorded_at.desc())

    # Count query
    count_query = select(func.count()).select_from(query.subquery())
    total_res = await db.execute(count_query)
    total = total_res.scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    return schemas.MESScrapRecordListResponse(
        items=[schemas.MESScrapRecordResponse.model_validate(s) for s in items],
        total=total,
        page=page,
        page_size=page_size,
    )


# ---------------------------------------------------------------------------
# Dashboard (DB aggregation only)
# ---------------------------------------------------------------------------

@router.get("/dashboard", response_model=schemas.MESDashboardResponse)
async def get_dashboard(
    request: Request,
    product_line_code: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.MES, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 mes 模块的 VIEW 权限")

    # Product line isolation via scope
    if scope.pl_scope.mode == "NONE" or (scope.pl_scope.mode == "EXPLICIT" and not scope.pl_scope.codes):
        return schemas.MESDashboardResponse(
            equipment_summary=[],
            running_count=0,
            down_count=0,
            total_planned=0,
            total_actual=0,
            scrap_by_category={},
            scrap_trend_7d=[],
        )

    # Determine effective product line codes
    if product_line_code:
        # If a specific product line is requested, enforce access
        if scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
            if product_line_code not in scope.pl_scope.codes:
                raise HTTPException(status_code=403, detail="无权访问该产线")
        effective_codes = [product_line_code]
    elif scope.pl_scope.mode == "EXPLICIT" and scope.pl_scope.codes:
        effective_codes = scope.pl_scope.codes
    else:
        effective_codes = None  # ALL mode — no PL filter

    # Factory filter helpers
    effective_factory_id = scope.effective_factory_id
    accessible_factory_ids = scope.factory_scope.accessible_factory_ids

    # Equipment summary: latest per equipment via ROW_NUMBER
    from sqlalchemy import desc
    from sqlalchemy.orm import aliased

    eq_sub = (
        select(
            MESEquipmentStatus,
            func.row_number().over(
                partition_by=[MESEquipmentStatus.connection_id, MESEquipmentStatus.equipment_code],
                order_by=desc(MESEquipmentStatus.recorded_at),
            ).label("rn"),
        )
    )
    eq_sub = eq_sub.where(valid_mes_line(MESEquipmentStatus))
    if effective_codes:
        eq_sub = eq_sub.where(MESEquipmentStatus.product_line_code.in_(effective_codes))
    # Factory filtering
    if effective_factory_id:
        eq_sub = eq_sub.where(MESEquipmentStatus.factory_id == effective_factory_id)
    if accessible_factory_ids is not None:
        eq_sub = eq_sub.where(MESEquipmentStatus.factory_id.in_(accessible_factory_ids))
    eq_subq = eq_sub.subquery()
    eq_alias = aliased(MESEquipmentStatus, eq_subq)
    eq_query = select(eq_alias).where(eq_subq.c.rn == 1)
    eq_result = await db.execute(eq_query)
    equipment_rows = eq_result.scalars().all()

    equipment_summary = []
    running_count = 0
    down_count = 0
    for row in equipment_rows:
        equipment_summary.append(schemas.MESEquipmentSummary(
            connection_id=str(row.connection_id),
            equipment_code=row.equipment_code,
            equipment_name=row.equipment_name,
            status=row.status,
            availability=float(row.availability) if row.availability is not None else None,
            performance=float(row.performance) if row.performance is not None else None,
            quality=float(row.quality) if row.quality is not None else None,
            oee=float(row.oee) if row.oee is not None else None,
        ))
        if row.status == "running":
            running_count += 1
        elif row.status == "down":
            down_count += 1

    # Today's production aggregate
    today = datetime.now(UTC).date()
    prod_query = select(
        func.coalesce(func.sum(MESProductionOrder.planned_qty), 0).label("total_planned"),
        func.coalesce(func.sum(MESProductionOrder.actual_qty), 0).label("total_actual"),
    ).where(func.date(MESProductionOrder.started_at) == today)
    prod_query = prod_query.where(valid_mes_line(MESProductionOrder))
    if effective_codes:
        prod_query = prod_query.where(MESProductionOrder.product_line_code.in_(effective_codes))
    if effective_factory_id:
        prod_query = prod_query.where(MESProductionOrder.factory_id == effective_factory_id)
    if accessible_factory_ids is not None:
        prod_query = prod_query.where(MESProductionOrder.factory_id.in_(accessible_factory_ids))
    prod_result = await db.execute(prod_query)
    prod_row = prod_result.one_or_none()
    total_planned = int(prod_row.total_planned) if prod_row else 0
    total_actual = int(prod_row.total_actual) if prod_row else 0

    # Scrap by category (today)
    scrap_cat_query = (
        select(
            MESScrapRecord.defect_category,
            func.sum(MESScrapRecord.defect_qty).label("total_defect_qty"),
        )
        .where(func.date(MESScrapRecord.recorded_at) == today)
        .group_by(MESScrapRecord.defect_category)
    )
    scrap_cat_query = scrap_cat_query.where(valid_mes_line(MESScrapRecord))
    if effective_codes:
        scrap_cat_query = scrap_cat_query.where(MESScrapRecord.product_line_code.in_(effective_codes))
    if effective_factory_id:
        scrap_cat_query = scrap_cat_query.where(MESScrapRecord.factory_id == effective_factory_id)
    if accessible_factory_ids is not None:
        scrap_cat_query = scrap_cat_query.where(MESScrapRecord.factory_id.in_(accessible_factory_ids))
    scrap_cat_result = await db.execute(scrap_cat_query)
    scrap_by_category = {
        row.defect_category or "未分类": int(row.total_defect_qty)
        for row in scrap_cat_result.all()
    }

    # 7-day scrap trend
    seven_days_ago = today - timedelta(days=6)
    trend_query = (
        select(
            func.date(MESScrapRecord.recorded_at).label("day"),
            func.sum(MESScrapRecord.defect_qty).label("total_defect_qty"),
        )
        .where(func.date(MESScrapRecord.recorded_at).between(seven_days_ago, today))
        .group_by(func.date(MESScrapRecord.recorded_at))
        .order_by(func.date(MESScrapRecord.recorded_at))
    )
    trend_query = trend_query.where(valid_mes_line(MESScrapRecord))
    if effective_codes:
        trend_query = trend_query.where(MESScrapRecord.product_line_code.in_(effective_codes))
    if effective_factory_id:
        trend_query = trend_query.where(MESScrapRecord.factory_id == effective_factory_id)
    if accessible_factory_ids is not None:
        trend_query = trend_query.where(MESScrapRecord.factory_id.in_(accessible_factory_ids))
    trend_result = await db.execute(trend_query)
    scrap_trend_7d = [
        {"date": str(row.day), "defect_qty": int(row.total_defect_qty)}
        for row in trend_result.all()
    ]

    return schemas.MESDashboardResponse(
        equipment_summary=equipment_summary,
        running_count=running_count,
        down_count=down_count,
        total_planned=total_planned,
        total_actual=total_actual,
        scrap_by_category=scrap_by_category,
        scrap_trend_7d=scrap_trend_7d,
    )
