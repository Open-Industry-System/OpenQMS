import uuid
from collections.abc import Iterable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product_line import ProductLine

# Sentinel for "field not provided" (distinct from None = "clear to null").
UNSET = object()


async def lock_candidate_scopes(
    db: AsyncSession,
    scopes: Iterable[tuple[uuid.UUID | str, str]],
) -> None:
    """Serialize candidate-set readers/writers on existing ProductLine rows."""
    try:
        identities = {
            (uuid.UUID(str(factory_id)), str(product_line_code).strip())
            for factory_id, product_line_code in scopes
        }
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Invalid candidate scope") from exc
    if not identities or any(not code for _, code in identities):
        raise ValueError("Invalid candidate scope")

    for factory_id, product_line_code in sorted(
        identities, key=lambda scope: (str(scope[0]), scope[1])
    ):
        product_line = await db.scalar(
            select(ProductLine)
            .where(
                ProductLine.factory_id == factory_id,
                ProductLine.code == product_line_code,
            )
            .with_for_update()
        )
        if product_line is None:
            raise ValueError(
                f"Candidate scope not found: {factory_id}/{product_line_code}"
            )


async def _validate_product_type_code(db: AsyncSession, product_type_code: str | None) -> str | None:
    """Validate the type exists and is active when set; raise ValueError otherwise.

    None means clear-to-null. Rejecting inactive types preserves soft-delete
    semantics: a deactivated product type cannot be re-assigned to a product line.
    """
    if product_type_code is None:
        return None
    from app.models.product_type import ProductType
    existing = await db.execute(select(ProductType).where(ProductType.code == product_type_code))
    pt = existing.scalar_one_or_none()
    if pt is None:
        raise ValueError(f"Product type '{product_type_code}' does not exist")
    if not pt.is_active:
        raise ValueError(f"Product type '{product_type_code}' is deactivated and cannot be assigned")
    return product_type_code


async def list_product_lines(
    db: AsyncSession,
    is_active: bool | None = None,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> list[ProductLine]:
    query = select(ProductLine).order_by(ProductLine.code)
    if is_active is not None:
        query = query.where(ProductLine.is_active == is_active)
    if accessible_factory_ids is not None:
        query = query.where(ProductLine.factory_id.in_(accessible_factory_ids))
    result = await db.execute(query)
    return list(result.scalars().all())


async def get_product_line(db: AsyncSession, code: str) -> ProductLine | None:
    result = await db.execute(select(ProductLine).where(ProductLine.code == code))
    return result.scalar_one_or_none()


async def create_product_line(
    db: AsyncSession, code: str, name: str, factory_id: uuid.UUID | None = None, product_type_code: str | None = None
) -> ProductLine:
    existing = await get_product_line(db, code)
    if existing:
        raise ValueError(f"Product line '{code}' already exists")
    product_type_code = await _validate_product_type_code(db, product_type_code)
    pl = ProductLine(code=code, name=name, factory_id=factory_id, product_type_code=product_type_code)
    db.add(pl)
    await db.commit()
    await db.refresh(pl)
    return pl


async def update_product_line(
    db: AsyncSession,
    pl: ProductLine,
    name: str | None,
    is_active: bool | None,
    product_type_code=UNSET,
) -> ProductLine:
    """product_type_code: UNSET = leave unchanged; None = clear to null; str = set."""
    if name is not None:
        pl.name = name
    if is_active is not None:
        pl.is_active = is_active
    if product_type_code is not UNSET:
        pl.product_type_code = await _validate_product_type_code(db, product_type_code)
    await db.commit()
    await db.refresh(pl)
    return pl


async def delete_product_line(db: AsyncSession, pl: ProductLine) -> None:
    # Check downstream references before soft-deleting
    references = {}
    tables_to_check = [
        ('fmea_documents', 'product_line_code', "status != 'archived'"),
        ('capa_eightd', 'product_line_code', "status != 'closed'"),
        ('control_plans', 'product_line_code', "status != 'archived'"),
        ('inspection_characteristics', 'product_line', '1 = 1'),
        ('special_characteristics', 'product_line_code', "status = 'active'"),
        ('quality_goals', 'product_line_code', "status = 'active'"),
        ('audit_programs', 'product_line_code', "status != 'completed'"),
        ('management_reviews', 'product_line_code', "status NOT IN ('closed', 'cancelled')"),
        ('gauges', 'product_line_code', "status = 'active'"),
    ]
    # SECURITY: {table}, {col}, {active_filter} are interpolated from the
    # hardcoded tables_to_check constant above — never user input.
    for table, col, active_filter in tables_to_check:
        result = await db.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE {col} = :code AND {active_filter}"),
            {'code': pl.code}
        )
        count = result.scalar()
        if count > 0:
            references[table] = count

    if references:
        ref_list = ', '.join(f'{t}({c})' for t, c in references.items())
        raise ValueError(f"Product line {pl.code} is still referenced by these modules and cannot be deactivated: {ref_list}")

    pl.is_active = False
    await db.commit()


async def validate_product_line(db: AsyncSession, code: str) -> None:
    """Raise ValueError if product_line code doesn't exist or is inactive."""
    pl = await get_product_line(db, code)
    if pl is None:
        raise ValueError(f"Product line '{code}' does not exist")
    if not pl.is_active:
        raise ValueError(f"Product line '{code}' is deactivated")
