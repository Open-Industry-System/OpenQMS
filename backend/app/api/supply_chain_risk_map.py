from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import check_product_line_access, is_factory_visible
from app.core.permissions import Module, PermissionLevel, require_permission
from app.database import get_db
from app.models.product_line import ProductLine
from app.models.supplier import Supplier
from app.schemas.supply_chain_risk_map import (
    ComparisonResponse,
    HeatmapResponse,
    SnapshotGenerateResponse,
    SupplierCompareRequest,
    SupplierDetailResponse,
    TimelineResponse,
)
from app.services.supply_chain_risk_map.service import (
    RiskMapScope,
    current_period,
    export_heatmap,
    generate_snapshot,
    get_comparison,
    get_heatmap_data,
    get_supplier_detail,
)
from app.services.supply_chain_risk_map.service import (
    get_timeline as get_timeline_service,
)

router = APIRouter(prefix="/api/supply-chain-risk-map", tags=["supply-chain-risk-map"])


async def _map_scope(db: AsyncSession, scope: RequestScope, product_line_code: str | None) -> RiskMapScope:
    if product_line_code:
        check_product_line_access(product_line_code, scope)
        line = await db.get(ProductLine, product_line_code)
        if not line or not is_factory_visible(line.factory_id, scope):
            raise HTTPException(404, "产品线不存在")
    factories = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    lines = None if scope.pl_scope.mode == "ALL" else (scope.pl_scope.codes or [])
    return RiskMapScope(factories, lines)


async def _supplier_in_scope(db: AsyncSession, scope: RequestScope, supplier_id: UUID, line: str | None) -> None:
    supplier = await db.get(Supplier, supplier_id)
    if not supplier or not is_factory_visible(supplier.factory_id, scope):
        raise HTTPException(404, "供应商不存在")
    if supplier.product_scope:
        check_product_line_access(supplier.product_scope, scope)
    elif line is None:
        check_product_line_access(None, scope)
    if line and supplier.product_scope and supplier.product_scope != line:
        raise HTTPException(404, "供应商不在当前产品线")


@router.get("/heatmap", response_model=HeatmapResponse)
async def get_heatmap(
    product_line_code: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.VIEW)),
):
    filters = await _map_scope(db, scope, product_line_code)
    return await get_heatmap_data(db, product_line_code, period, scope=filters)


@router.get("/timeline", response_model=TimelineResponse)
async def get_timeline(
    product_line_code: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.VIEW)),
):
    filters = await _map_scope(db, scope, product_line_code)
    return await get_timeline_service(db, product_line_code, scope=filters)


@router.get("/suppliers/{supplier_id}", response_model=SupplierDetailResponse)
async def get_supplier_detail_route(
    supplier_id: UUID,
    product_line_code: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.VIEW)),
):
    filters = await _map_scope(db, scope, product_line_code)
    await _supplier_in_scope(db, scope, supplier_id, product_line_code)
    return await get_supplier_detail(db, supplier_id, product_line_code, period, scope=filters)


@router.post("/suppliers/compare", response_model=ComparisonResponse)
async def compare_suppliers(
    body: SupplierCompareRequest,
    product_line_code: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.VIEW)),
):
    filters = await _map_scope(db, scope, product_line_code)
    for supplier_id in body.supplier_ids:
        await _supplier_in_scope(db, scope, supplier_id, product_line_code)
    return await get_comparison(db, body.supplier_ids, product_line_code, period, scope=filters)


@router.post("/snapshots/generate", response_model=SnapshotGenerateResponse)
async def generate_snapshot_route(
    product_line_code: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.EDIT)),
):
    filters = await _map_scope(db, scope, product_line_code)
    if not product_line_code and filters.lines is not None:
        if len(filters.lines) != 1:
            raise HTTPException(422, "请选择一条可访问的产品线")
        product_line_code = filters.lines[0]
    count = await generate_snapshot(db, product_line_code, current_period(), scope=filters)
    return SnapshotGenerateResponse(snapshot_count=count, period=current_period())


@router.get("/export")
async def export_heatmap_route(
    format: str = Query("csv"),
    product_line_code: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.VIEW)),
):
    filters = await _map_scope(db, scope, product_line_code)
    return await export_heatmap(db, product_line_code, period, format, scope=filters)
