"""Supplier references on CAPA and SCAR records inherit the record's factory and line."""
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.factory_scope import (
    get_user_factory_ids, get_user_product_line_codes, resolve_factory_scope, resolve_product_line_scope,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User


def _line_matches(line, *, allow_unscoped: bool):
    # A legacy supplier without a line is visible only to an ALL actor.
    scoped = Supplier.product_scope == line if line is not None else False
    return or_(scoped, Supplier.product_scope.is_(None)) if allow_unscoped else scoped


def scar_supplier_join(allowed_codes: list[str] | None):
    """Scope the referenced supplier before counting, paginating or exporting."""
    return (
        (Supplier.supplier_id == SupplierSCAR.supplier_id)
        & (Supplier.factory_id == SupplierSCAR.factory_id)
        & _line_matches(SupplierSCAR.product_line_code, allow_unscoped=allowed_codes is None)
    )


async def visible_supplier(
    db: AsyncSession, supplier_id: UUID, factory_id: UUID, product_line_code: str | None,
    actor_id: UUID, *, lock: bool = False,
) -> Supplier | None:
    """Re-evaluate the actor's row scope without requiring access to the supplier module."""
    if not supplier_id or not actor_id or not factory_id:
        return None
    user = await db.get(User, actor_id, populate_existing=True)
    if not user or not user.is_active or not user.role_definition.is_active:
        return None
    group = await get_user_permission(user, Module.GROUP, db)
    factories = resolve_factory_scope(user, await get_user_factory_ids(user, db), group >= PermissionLevel.ADMIN)
    if factories.accessible_factory_ids is not None and factory_id not in factories.accessible_factory_ids:
        return None
    codes = await get_user_product_line_codes(user, db, [factory_id])
    lines = resolve_product_line_scope(user, codes, factories)
    if lines.mode != "ALL" and product_line_code not in codes:
        return None
    query = select(Supplier).where(
        Supplier.supplier_id == supplier_id,
        Supplier.factory_id == factory_id,
        _line_matches(product_line_code, allow_unscoped=lines.mode == "ALL"),
    ).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True)
    return await db.scalar(query)


async def require_supplier(
    db: AsyncSession, supplier_id: UUID, factory_id: UUID, product_line_code: str | None, actor_id: UUID,
) -> Supplier:
    supplier = await visible_supplier(db, supplier_id, factory_id, product_line_code, actor_id, lock=True)
    if supplier is None:
        raise ValueError("供应商不存在或不满足同厂要求，请核对是否属于同一工厂且产品线在授权范围内")
    return supplier
