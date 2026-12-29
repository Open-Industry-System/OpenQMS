"""Multi-factory scope resolution and data filtering.

Three-layer scope model:
- FactoryScope: which factories the user can access
- ProductLineScope: which product lines the user can access
- PermissionScope: what operations the user can perform (handled by existing permissions.py)

Key design: bypass_row_level_security ONLY bypasses product-line filtering, NOT factory scope.
Only Module.GROUP ADMIN grants cross-factory visibility.
"""
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.role import UserProductLine
from app.models.product_line import ProductLine
from app.models.user import User

if TYPE_CHECKING:
    from app.core.deps import RequestScope
from app.models.factory import UserFactory


@dataclass
class FactoryScope:
    """Resolved factory scope, immutable, for the entire request lifetime."""
    accessible_factory_ids: list[UUID] | None  # None = all factories (GROUP ADMIN only)
    default_factory_id: UUID | None            # default factory for creating records


@dataclass
class ProductLineScope:
    """Resolved product line scope."""
    mode: str               # "ALL" | "EXPLICIT" | "NONE"
    codes: list[str] | None # product line codes for EXPLICIT mode

    @property
    def allowed_codes(self) -> list[str] | None:
        """Product line filter for services. None leaves factory limits in force, [] grants no lines."""
        if self.mode == "NONE":
            return []
        if self.mode == "EXPLICIT":
            return self.codes
        return None


def resolve_factory_scope(
    user: User,
    user_factory_ids: list[UUID],
    has_group_admin: bool,
) -> FactoryScope:
    # 1. GROUP ADMIN → all factories visible
    if has_group_admin:
        return FactoryScope(accessible_factory_ids=None, default_factory_id=user.factory_id)

    # 2. Has user_factories records → limited to those factories
    if user_factory_ids:
        preferred = user.factory_id
        if user.factory_grants_registered is True and preferred not in user_factory_ids:
            preferred = None
        return FactoryScope(
            accessible_factory_ids=user_factory_ids,
            default_factory_id=preferred or user_factory_ids[0],
        )

    # 3. Factory user (no user_factories but has factory_id) → fallback to own factory
    if user.factory_id and user.factory_grants_registered is not True:
        return FactoryScope(
            accessible_factory_ids=[user.factory_id],
            default_factory_id=user.factory_id,
        )

    # 4. No factory association → no data access
    return FactoryScope(accessible_factory_ids=[], default_factory_id=None)


def resolve_product_line_scope(
    user: User,
    user_product_line_codes: list[str],
    factory_scope: FactoryScope,
) -> ProductLineScope:
    # 1. bypass_row_level_security → product line not filtered (but factory still is!)
    if user.role_definition.bypass_row_level_security:
        return ProductLineScope(mode="ALL", codes=None)

    # 2. No product line assignment → no data access
    if not user_product_line_codes:
        return ProductLineScope(mode="NONE", codes=None)

    # 3. Has explicit product line assignments
    return ProductLineScope(mode="EXPLICIT", codes=user_product_line_codes)


def resolve_effective_factory_id(
    scope: FactoryScope,
    requested_factory_id: UUID | None,
) -> UUID | None:
    """Resolve the effective factory ID for this request.
    Returns None meaning 'do not filter by factory' (GROUP ADMIN without specific factory).
    """
    if scope.accessible_factory_ids is None:
        return requested_factory_id  # GROUP ADMIN: allow any or no filter

    if requested_factory_id is None:
        if len(scope.accessible_factory_ids) == 1:
            return scope.accessible_factory_ids[0]  # Single-factory user locked
        return None  # Multi-factory user without selection → see all accessible

    if requested_factory_id not in scope.accessible_factory_ids:
        raise HTTPException(status_code=403, detail=f"无权访问工厂 '{requested_factory_id}'")
    return requested_factory_id


def apply_scope_filter(
    query,
    model: type,
    module: str,
    factory_scope: FactoryScope,
    effective_factory_id: UUID | None,
    pl_scope: ProductLineScope,
    user: User,
    db: AsyncSession,
):
    """Apply factory + product line scope filtering to a query.

    1. Factory filter: model.factory_id == effective_factory_id (or IN accessible_factory_ids)
    2. Product line filter: based on ProductLineScope mode
    """
    # Layer 1: Factory filtering
    if hasattr(model, "factory_id"):
        if effective_factory_id is not None:
            query = query.where(model.factory_id == effective_factory_id)
        elif factory_scope.accessible_factory_ids is not None:
            if factory_scope.accessible_factory_ids:
                query = query.where(model.factory_id.in_(factory_scope.accessible_factory_ids))
            else:
                query = query.where(False)  # No accessible factories
        # else: GROUP ADMIN without specific factory → no factory filter

    # Layer 2: Product line filtering
    if pl_scope.mode == "NONE":
        # No product line access at all — but only filter if model has product_line field
        pl_field = _get_product_line_field(model, module)
        if pl_field:
            query = query.where(False)
    elif pl_scope.mode == "EXPLICIT":
        pl_field = _get_product_line_field(model, module)
        if pl_field:
            query = query.where(pl_field.in_(pl_scope.codes or []))
    # ALL mode: no product line filter

    return query


# Module → product line field name mapping
_PRODUCT_LINE_FIELD_MAP: dict[str, str] = {
    "fmea": "product_line_code",
    "capa": "product_line_code",
    "audit": "product_line_code",
    "customer_quality": "product_line_code",
    "customer_audit": "product_line_code",
    "iqc": "product_line_code",
    "ppap": "product_line_code",
    "spc": "product_line",
    "msa": "product_line_code",
    "planning": "product_line_code",
    "management_review": "product_line_code",
    "special_characteristic": "product_line_code",
    "quality_goal": "product_line_code",
    "scar": "product_line_code",
    "mes": "product_line_code",
    "plm": "product_line_code",
    "erp": "product_line_code",
    "supplier_risk": "product_line_code",
    "control_plan": "product_line_code",
    "cp_validation": "product_line_code",
    "knowledge_graph": "product_line_code",
}


def _get_product_line_field(model: type, module: str):
    """Get the product line field attribute for the model, or None."""
    field_name = _PRODUCT_LINE_FIELD_MAP.get(module)
    if field_name and hasattr(model, field_name):
        return getattr(model, field_name)
    return None


async def get_user_factory_ids(user: User, db: AsyncSession) -> list[UUID]:
    """Fetch the list of factory IDs the user has access to via user_factories."""
    result = await db.execute(
        select(UserFactory.factory_id).where(UserFactory.user_id == user.user_id)
    )
    return [row[0] for row in result.all()]


async def get_user_product_line_codes(
    user: User, db: AsyncSession, allowed_factory_ids: list[UUID] | None = None,
) -> list[str]:
    """Fetch the list of product line codes the user has access to."""
    query = (
        select(UserProductLine.product_line_code)
        .join(ProductLine, ProductLine.code == UserProductLine.product_line_code)
        .where(UserProductLine.user_id == user.user_id, ProductLine.is_active.is_(True))
        .order_by(UserProductLine.product_line_code)
    )
    if allowed_factory_ids is not None:
        query = query.where(ProductLine.factory_id.in_(allowed_factory_ids))
    return list(await db.scalars(query))


async def populate_factory_id(
    record,
    model: type,
    db: AsyncSession,
    scope: "RequestScope" = None,
    default_factory_id: UUID | None = None,
):
    """Populate factory_id on a record based on its derivation category.

    Derivation rules (from spec §3.5):
    - product_line_derived: factory_id from ProductLine[record.product_line_code].factory_id
    - parent_derived: factory_id from parent record
    - supplier_derived: factory_id from Supplier[record.supplier_id].factory_id
    - connection_derived: factory_id from Connection[record.connection_id].factory_id
    - explicit_scope: factory_id from scope.default_factory_id
    """
    if not hasattr(record, "factory_id") or record.factory_id is not None:
        return  # Already set or model doesn't have factory_id

    # Product-line-derived: if record has product_line_code, look up factory_id
    if hasattr(record, "product_line_code") and record.product_line_code:
        from app.models.product_line import ProductLine
        result = await db.execute(
            select(ProductLine.factory_id).where(ProductLine.code == record.product_line_code)
        )
        factory_id = result.scalar_one_or_none()
        if factory_id:
            record.factory_id = factory_id
            return

    # SPC uses 'product_line' instead of 'product_line_code'
    if hasattr(record, "product_line") and record.product_line:
        from app.models.product_line import ProductLine
        result = await db.execute(
            select(ProductLine.factory_id).where(ProductLine.code == record.product_line)
        )
        factory_id = result.scalar_one_or_none()
        if factory_id:
            record.factory_id = factory_id
            return

    # Parent-derived: check common parent FKs
    parent_derived = _get_parent_factory_id(record, db)
    if parent_derived is not None:
        # This is an awaitable
        fid = await parent_derived
        if fid:
            record.factory_id = fid
            return

    # Explicit scope: use default_factory_id from scope
    factory_id = default_factory_id
    if scope and hasattr(scope, "effective_factory_id") and factory_id is None:
        factory_id = scope.effective_factory_id
    if scope and hasattr(scope, "factory_scope") and factory_id is None:
        factory_id = scope.factory_scope.default_factory_id

    if factory_id:
        record.factory_id = factory_id
    else:
        raise ValueError(
            f"无法确定 {record.__class__.__name__} 的 factory_id："
            "缺少 product_line_code、父对象关联或默认工厂"
        )


async def _get_parent_factory_id(record, db: AsyncSession) -> UUID | None:
    """Try to derive factory_id from parent record via common FK patterns."""
    # FMEA version → FMEADocument
    if hasattr(record, "fmea_id") and record.fmea_id:
        from app.models.fmea import FMEADocument
        result = await db.execute(
            select(FMEADocument.factory_id).where(FMEADocument.id == record.fmea_id)
        )
        return result.scalar_one_or_none()

    # Control plan version → ControlPlan
    if hasattr(record, "cp_id") and record.cp_id:
        from app.models.control_plan import ControlPlan
        result = await db.execute(
            select(ControlPlan.factory_id).where(ControlPlan.id == record.cp_id)
        )
        return result.scalar_one_or_none()

    # Supplier sub-tables → Supplier
    if hasattr(record, "supplier_id") and record.supplier_id:
        from app.models.supplier import Supplier
        result = await db.execute(
            select(Supplier.factory_id).where(Supplier.supplier_id == record.supplier_id)
        )
        return result.scalar_one_or_none()

    # Audit sub-tables → AuditProgram
    if hasattr(record, "program_id") and record.program_id:
        from app.models.audit_program import AuditProgram
        result = await db.execute(
            select(AuditProgram.factory_id).where(AuditProgram.program_id == record.program_id)
        )
        return result.scalar_one_or_none()

    # MES/PLM/ERP connection sub-tables
    if hasattr(record, "connection_id") and record.connection_id:
        conn_factory_id = await _get_connection_factory_id(record, db)
        if conn_factory_id:
            return conn_factory_id

    return None


async def _get_connection_factory_id(record, db: AsyncSession) -> UUID | None:
    """Derive factory_id from a connection record (MES/PLM/ERP)."""
    table_name = record.__tablename__ if hasattr(record, "__tablename__") else ""

    if table_name.startswith("mes_") or "mes_" in table_name:
        from app.models.mes import MESConnection
        result = await db.execute(
            select(MESConnection.factory_id).where(MESConnection.id == record.connection_id)
        )
        return result.scalar_one_or_none()

    if table_name.startswith("plm_") or "plm_" in table_name:
        from app.models.plm import PLMConnection
        result = await db.execute(
            select(PLMConnection.factory_id).where(PLMConnection.id == record.connection_id)
        )
        return result.scalar_one_or_none()

    if table_name.startswith("erp_") or "erp_" in table_name:
        from app.models.erp import ERPConnection
        result = await db.execute(
            select(ERPConnection.factory_id).where(ERPConnection.id == record.connection_id)
        )
        return result.scalar_one_or_none()

    return None


async def validate_factory_invariant(
    record,
    db: AsyncSession,
):
    """Validate that factory_id is consistent with the record's derivation path.

    Raises ValueError if inconsistent.
    """
    if not hasattr(record, "factory_id") or record.factory_id is None:
        return  # Nothing to validate

    # Product-line-derived: factory_id must match product_lines.factory_id
    if hasattr(record, "product_line_code") and record.product_line_code:
        from app.models.product_line import ProductLine
        result = await db.execute(
            select(ProductLine.factory_id).where(ProductLine.code == record.product_line_code)
        )
        expected = result.scalar_one_or_none()
        if expected and record.factory_id != expected:
            raise ValueError(
                f"factory_id 不一致：产品线 '{record.product_line_code}' 属于工厂 {expected}，"
                f"但记录的 factory_id 为 {record.factory_id}"
            )

    # SPC uses 'product_line' instead of 'product_line_code'
    if hasattr(record, "product_line") and record.product_line:
        from app.models.product_line import ProductLine
        result = await db.execute(
            select(ProductLine.factory_id).where(ProductLine.code == record.product_line)
        )
        expected = result.scalar_one_or_none()
        if expected and record.factory_id != expected:
            raise ValueError(
                f"factory_id 不一致：产品线 '{record.product_line}' 属于工厂 {expected}，"
                f"但记录的 factory_id 为 {record.factory_id}"
            )

    # Supplier-derived: factory_id must match Supplier.factory_id
    if hasattr(record, "supplier_id") and record.supplier_id:
        from app.models.supplier import Supplier
        result = await db.execute(
            select(Supplier.factory_id).where(Supplier.supplier_id == record.supplier_id)
        )
        expected = result.scalar_one_or_none()
        if expected and record.factory_id != expected:
            raise ValueError(
                f"factory_id 不一致：供应商属于工厂 {expected}，"
                f"但记录的 factory_id 为 {record.factory_id}"
            )


async def resolve_create_factory_id(
    db: AsyncSession,
    scope: "RequestScope",
    product_line_code: str | None = None,
) -> UUID:
    """Pre-derive factory_id for a new record BEFORE calling the service.

    This avoids the commit-order bug where services commit internally before
    populate_factory_id runs.  Call this in the API layer, pass the result
    to the service's ``factory_id`` parameter.

    Priority:
    1. product_line_code -> ProductLine.factory_id
    2. scope.effective_factory_id
    3. scope.factory_scope.default_factory_id

    Raises ValueError if none can be determined.
    """
    if product_line_code is not None:
        check_product_line_access(product_line_code, scope)
    # 1. Product-line-derived (covers most record types)
    if product_line_code:
        from app.models.product_line import ProductLine
        result = await db.execute(
            select(ProductLine.factory_id).where(ProductLine.code == product_line_code)
        )
        fid = result.scalar_one_or_none()
        if fid:
            return fid

    # 2. Scope-based fallback
    if scope.effective_factory_id:
        return scope.effective_factory_id
    if scope.factory_scope.default_factory_id:
        return scope.factory_scope.default_factory_id

    raise ValueError(
        "无法确定 factory_id：缺少 product_line_code 或默认工厂"
    )


def check_factory_access(factory_id: UUID, scope: "RequestScope"):
    """Verify the given factory_id is accessible to the current user.

    Raises HTTPException(403) if not accessible.
    Must be called AFTER factory_id is resolved.
    """
    # GROUP ADMIN (accessible_factory_ids=None) can access any factory
    if scope.factory_scope.accessible_factory_ids is None:
        return

    if factory_id not in scope.factory_scope.accessible_factory_ids:
        raise HTTPException(
            status_code=403,
            detail=f"无权在工厂 '{factory_id}' 下创建记录",
        )


def is_factory_visible(factory_id: UUID | None, scope: "RequestScope") -> bool:
    """Effective-factory-aware visibility for a single row.

    Returns True if the row's factory is within the caller's view: effective
    factory (when set) wins, else any accessible factory (GROUP ADMIN sees all).
    Use this for row-level reads where invisible → 404 (per design), as opposed
    to ``check_factory_access`` which is a 403 mutation guard on accessible set.
    """
    if factory_id is None:
        return False
    eff = scope.effective_factory_id
    if eff is not None:
        return factory_id == eff
    accessible = scope.factory_scope.accessible_factory_ids
    if accessible is None:
        return True  # group admin
    return factory_id in accessible


def check_product_line_access(product_line_code: str | None, scope: "RequestScope"):
    """Verify the given product_line_code is within the user's product-line scope.

    Raises HTTPException(403) if not accessible (NONE scope, or EXPLICIT scope
    that doesn't include the code). Mutations/reads of a specific CAPA/FMEA row
    must call this AFTER check_factory_access to enforce per-row product-line
    isolation (LIST endpoints already filter via apply_scope_filter).
    """
    pl = scope.pl_scope
    if pl.mode == "ALL":
        return
    if pl.mode == "NONE" or product_line_code is None or pl.codes is None or product_line_code not in pl.codes:
        raise HTTPException(status_code=403, detail="目标对象不在可访问产品线内")

async def authorize_object(db, scope, model, identity, module, level=None, *, lock=False):
    """Resolve live objects within the request scope before reading or mutating."""
    from app.core.permissions import PermissionLevel, get_user_permission
    required = PermissionLevel.VIEW if level is None else level
    if await get_user_permission(scope.user, module, db) < required:
        raise HTTPException(status_code=403, detail="权限不足")
    query = select(model).where(list(model.__table__.primary_key.columns)[0] == identity)
    query = apply_scope_filter(query, model, module, scope.factory_scope,
                               scope.effective_factory_id, scope.pl_scope, scope.user, db)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    obj = (await db.execute(query)).scalar_one_or_none()
    if obj is None:
        raise HTTPException(status_code=404, detail="对象不存在")
    return obj


def apply_integration_scope(query, model, parent, scope):
    """ERP facts must independently match the parent, including factory-wide NULLs."""
    from sqlalchemy import func
    query = apply_scope_filter(query, parent, "erp" if parent.__tablename__.startswith("erp") else "plm",
                               scope.factory_scope, scope.effective_factory_id, scope.pl_scope, scope.user, None)
    if model is parent:
        return query
    query = query.join(parent, model.connection_id == parent.connection_id)
    if scope.effective_factory_id is not None:
        query = query.where(model.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        query = query.where(model.factory_id.in_(scope.factory_scope.accessible_factory_ids))
    if parent.__tablename__ == "erp_connections":
        query = query.where(model.factory_id == parent.factory_id)
        if hasattr(model, "product_line_code"):
            query = query.where(model.product_line_code.is_not_distinct_from(parent.product_line_code))
        return query
    # Sync jobs have no line column. Their parent has already been scoped above.
    if scope.pl_scope.mode == "EXPLICIT" and hasattr(model, "product_line_code"):
        query = query.where(func.coalesce(model.product_line_code, parent.product_line_code).in_(scope.pl_scope.codes or []))
    return query
