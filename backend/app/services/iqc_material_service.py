import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.iqc_material import IqcMaterial


async def list_materials(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    product_line_code: str | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
) -> tuple[list[IqcMaterial], int]:
    query = select(IqcMaterial)
    count_q = select(func.count(IqcMaterial.material_id))

    if search:
        filt = or_(
            IqcMaterial.part_no.ilike(f"%{search}%"),
            IqcMaterial.part_name.ilike(f"%{search}%"),
        )
        query = query.where(filt)
        count_q = count_q.where(filt)
    if product_line_code:
        query = query.where(IqcMaterial.product_line_code == product_line_code)
        count_q = count_q.where(IqcMaterial.product_line_code == product_line_code)
    if factory_id:
        query = query.where(IqcMaterial.factory_id == factory_id)
        count_q = count_q.where(IqcMaterial.factory_id == factory_id)
    if allowed_product_line_codes is not None:
        query = query.where(IqcMaterial.product_line_code.in_(allowed_product_line_codes))
        count_q = count_q.where(IqcMaterial.product_line_code.in_(allowed_product_line_codes))

    total = (await db.execute(count_q)).scalar() or 0
    items = (await db.execute(
        query.order_by(IqcMaterial.part_no).offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return list(items), total


async def get_material(db: AsyncSession, material_id: uuid.UUID) -> IqcMaterial | None:
    result = await db.execute(
        select(IqcMaterial).where(IqcMaterial.material_id == material_id)
    )
    return result.scalar_one_or_none()


async def _create_material_inner(
    db: AsyncSession,
    part_no: str,
    part_name: str,
    part_spec: str | None = None,
    material_type: str = "raw",
    default_aql: float | None = None,
    default_inspection_level: str | None = None,
    unit: str | None = None,
    product_line_code: str = "DC-DC-100",
    user_id: uuid.UUID | None = None,
) -> IqcMaterial:
    """Create IqcMaterial + AuditLog, flush without commit."""
    material = IqcMaterial(
        part_no=part_no,
        part_name=part_name,
        part_spec=part_spec,
        material_type=material_type,
        default_aql=default_aql,
        default_inspection_level=default_inspection_level,
        unit=unit,
        product_line_code=product_line_code,
        created_by=user_id,
    )
    db.add(material)
    await db.flush()  # flush first to get material_id

    if user_id:
        db.add(AuditLog(
            table_name="iqc_materials",
            record_id=material.material_id,
            action="CREATE",
            changed_fields={"part_no": part_no, "part_name": part_name},
            operated_by=user_id,
        ))

    return material


async def bulk_import_materials(
    db: AsyncSession,
    rows: list[dict],
    product_line_code: str,
    user_id: uuid.UUID,
) -> "ImportResult":  # noqa: F821
    from app.utils.excel import MAX_IMPORT_ROWS, ImportResult
    from app.utils.excel import ImportError as ExcelImportError

    if len(rows) > MAX_IMPORT_ROWS:
        return ImportResult(0, [ExcelImportError(0, "", f"Import row count exceeds the limit {MAX_IMPORT_ROWS}")])

    if not rows:
        return ImportResult(0, [ExcelImportError(0, "", "No data rows to import")])

    # pre-check existing part_no
    existing: set[str] = set()
    for row in rows:
        pn = row.get("part_no")
        if pn:
            r = await db.execute(select(IqcMaterial.material_id).where(IqcMaterial.part_no == pn))
            if r.scalar_one_or_none():
                existing.add(pn)

    errors = []
    seen = set()
    validated = []
    for row in rows:
        row_no = row["_row"]
        errs = []
        if not row.get("part_no"):
            errs.append(ExcelImportError(row_no, "part_no", "Part number is required"))
        if not row.get("part_name"):
            errs.append(ExcelImportError(row_no, "part_name", "Name is required"))
        pn = row.get("part_no")
        if pn:
            if pn in seen:
                errs.append(ExcelImportError(row_no, "part_no", f"Duplicate within batch: {pn}"))
            if pn in existing:
                errs.append(ExcelImportError(row_no, "part_no", f"Already exists in database: {pn}"))
            seen.add(pn)
        # default_aql type check (during validation, avoiding ValueError at creation)
        if row.get("default_aql") is not None:
            try:
                float(row["default_aql"])
            except (ValueError, TypeError):
                errs.append(ExcelImportError(row_no, "default_aql", "Default AQL must be a number"))
        if errs:
            errors.extend(errs)
        else:
            validated.append((row_no, row))

    if errors:
        return ImportResult(0, errors)

    created = []
    try:
        for _row_no, row in validated:
            material = await _create_material_inner(
                db,
                part_no=row["part_no"],
                part_name=row["part_name"],
                part_spec=row.get("part_spec"),
                material_type=row.get("material_type", "raw"),
                default_aql=float(row["default_aql"]) if row.get("default_aql") is not None else None,
                default_inspection_level=row.get("default_inspection_level"),
                unit=row.get("unit"),
                product_line_code=row.get("product_line_code", product_line_code),
                user_id=user_id,
            )
            created.append(material)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return ImportResult(0, [ExcelImportError(0, "", "Database write conflict, please retry")])
    return ImportResult(len(created), [])


async def create_material(
    db: AsyncSession,
    part_no: str,
    part_name: str,
    part_spec: str | None = None,
    material_type: str = "raw",
    default_aql: float | None = None,
    default_inspection_level: str | None = None,
    unit: str | None = None,
    product_line_code: str = "DC-DC-100",
    user_id: uuid.UUID | None = None,
) -> IqcMaterial:
    material = await _create_material_inner(
        db, part_no, part_name, part_spec, material_type,
        default_aql, default_inspection_level, unit, product_line_code, user_id,
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError(f"Material number '{part_no}' already exists")
    return material


async def update_material(
    db: AsyncSession,
    material_id: uuid.UUID,
    user_id: uuid.UUID,
    **kwargs,
) -> IqcMaterial:
    material = await get_material(db, material_id)
    if not material:
        raise ValueError("Material does not exist")

    changed = {}
    for key, new_val in kwargs.items():
        if new_val is not None and hasattr(material, key):
            old_val = getattr(material, key)
            if new_val != old_val:
                changed[key] = {"before": old_val, "after": new_val}
                setattr(material, key, new_val)

    if not changed:
        return material

    db.add(AuditLog(
        table_name="iqc_materials",
        record_id=material_id,
        action="UPDATE",
        changed_fields=changed,
        operated_by=user_id,
    ))
    await db.commit()
    return material


async def delete_material(db: AsyncSession, material_id: uuid.UUID, user_id: uuid.UUID) -> None:
    material = await get_material(db, material_id)
    if not material:
        raise ValueError("Material does not exist")

    db.add(AuditLog(
        table_name="iqc_materials",
        record_id=material.material_id,
        action="DELETE",
        changed_fields={"part_no": material.part_no, "part_name": material.part_name},
        operated_by=user_id,
    ))
    await db.delete(material)
    await db.commit()
