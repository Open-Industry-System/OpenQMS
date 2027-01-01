from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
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
from app.services.report_budget import report_slot
from app.services.supply_chain_risk_map.service import (
    RiskMapScope,
    current_period,
    export_heatmap,
    generate_snapshot,
    get_comparison,
    get_heatmap_data,
    get_supplier_detail,
    validate_period,
)
from app.services.supply_chain_risk_map.service import (
    get_timeline as get_timeline_service,
)

router = APIRouter(prefix="/api/supply-chain-risk-map", tags=["supply-chain-risk-map"])


def _period_or_422(period: Optional[str]) -> Optional[str]:
    if period is None:
        return None
    try:
        return validate_period(period)
    except ValueError as exc:
        raise HTTPException(422, "period must use YYYY-MM format") from exc


async def _map_scope(db: AsyncSession, scope: RequestScope, product_line_code: str | None) -> RiskMapScope:
    filters = RiskMapScope.from_request(scope)
    if product_line_code is not None:
        check_product_line_access(product_line_code, scope)
        line = await db.get(ProductLine, product_line_code)
        if not line or not is_factory_visible(line.factory_id, scope):
            raise HTTPException(404, "产品线不存在")
        return RiskMapScope([line.factory_id], filters.lines)
    return filters


async def _authorize_suppliers(
    db: AsyncSession, scope: RequestScope, supplier_ids: list[UUID], line: str | None = None,
) -> None:
    rows = (await db.execute(
        select(Supplier).where(Supplier.supplier_id.in_(supplier_ids)),
    )).scalars().all()
    if len(rows) != len(set(supplier_ids)) or any(not is_factory_visible(row.factory_id, scope) for row in rows):
        raise HTTPException(404, "供应商不存在")
    for supplier in rows:
        check_product_line_access(supplier.product_scope or line, scope)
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
    period = _period_or_422(period)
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
    period = _period_or_422(period)
    filters = await _map_scope(db, scope, product_line_code)
    await _authorize_suppliers(db, scope, [supplier_id], product_line_code)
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
    period = _period_or_422(period)
    filters = await _map_scope(db, scope, product_line_code)
    await _authorize_suppliers(db, scope, body.supplier_ids, product_line_code)
    return await get_comparison(db, body.supplier_ids, product_line_code, period, scope=filters)


@router.post("/snapshots/generate", response_model=SnapshotGenerateResponse)
async def generate_snapshot_route(
    product_line_code: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
    _=Depends(require_permission(Module.SUPPLY_CHAIN_RISK_MAP, PermissionLevel.EDIT)),
):
    filters = await _map_scope(db, scope, product_line_code)
    if product_line_code is None and filters.lines is not None:
        if not filters.lines:
            check_product_line_access(None, scope)
        if len(filters.lines) != 1:
            raise HTTPException(422, "请选择一条可访问的产品线")
        product_line_code = filters.lines[0]
        filters = await _map_scope(db, scope, product_line_code)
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
    period = _period_or_422(period)
    async with report_slot(scope.user.user_id):
        filters = await _map_scope(db, scope, product_line_code)
        return await export_heatmap(db, product_line_code, period, format, scope=filters)
