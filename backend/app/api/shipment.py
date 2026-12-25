import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import authorize_object
from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.models.customer_quality import Customer
from app.schemas.customer_quality import (
    ShipmentRecordCreate,
    ShipmentRecordListResponse,
    ShipmentRecordResponse,
    ShipmentRecordUpdate,
)
from app.services import customer_quality_service

router = APIRouter(prefix="/api/customers", tags=["shipments"])


@router.get("/{customer_id}/shipments", response_model=ShipmentRecordListResponse)
async def list_shipments(
    customer_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    customer = await authorize_object(db, scope, Customer, customer_id, Module.CUSTOMER_QUALITY)
    items, total = await customer_quality_service.list_shipments(db, customer, page, page_size, scope=scope)
    return ShipmentRecordListResponse(
        items=[ShipmentRecordResponse.model_validate(s) for s in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/{customer_id}/shipments", response_model=ShipmentRecordResponse, status_code=201)
async def create_shipment(
    customer_id: uuid.UUID,
    req: ShipmentRecordCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    customer = await authorize_object(
        db, scope, Customer, customer_id, Module.CUSTOMER_QUALITY, PermissionLevel.EDIT, lock=True,
    )
    return await customer_quality_service.create_shipment(db, customer, req, scope=scope)


@router.put("/{customer_id}/shipments/{shipment_id}", response_model=ShipmentRecordResponse)
async def update_shipment(
    customer_id: uuid.UUID,
    shipment_id: uuid.UUID,
    req: ShipmentRecordUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    customer = await authorize_object(
        db, scope, Customer, customer_id, Module.CUSTOMER_QUALITY, PermissionLevel.EDIT, lock=True,
    )
    return await customer_quality_service.update_shipment(db, customer, shipment_id, req, scope=scope)


@router.delete("/{customer_id}/shipments/{shipment_id}", status_code=204)
async def delete_shipment(
    customer_id: uuid.UUID,
    shipment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    customer = await authorize_object(
        db, scope, Customer, customer_id, Module.CUSTOMER_QUALITY, PermissionLevel.APPROVE, lock=True,
    )
    await customer_quality_service.delete_shipment(db, customer, shipment_id, scope=scope)
