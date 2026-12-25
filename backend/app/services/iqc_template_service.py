import uuid

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.deps import RequestScope
from app.core.factory_scope import apply_scope_filter, authorize_object
from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.iqc_material import IqcMaterial
from app.models.iqc_inspection_template import IqcInspectionTemplate, IqcTemplateItem


def _templates_with_parent():
    return select(IqcInspectionTemplate).join(IqcMaterial, and_(
        IqcMaterial.material_id == IqcInspectionTemplate.material_id,
        IqcMaterial.factory_id == IqcInspectionTemplate.factory_id,
    ))


async def template_for_inspection(db, *, material_id, factory_id, product_line_code, template_id, active):
    """Resolve only the authorized inspection's exact parent, including historical versions."""
    query = _templates_with_parent().where(
        IqcMaterial.material_id == material_id, IqcMaterial.factory_id == factory_id,
        IqcMaterial.product_line_code == product_line_code,
    )
    if active:
        query = query.where(IqcInspectionTemplate.is_active.is_(True))
    if template_id is not None:
        query = query.where(IqcInspectionTemplate.template_id == template_id)
    elif not active:
        return None
    return await db.scalar(query.order_by(IqcInspectionTemplate.version.desc(),
                                         IqcInspectionTemplate.template_id).limit(1))


def _visible_templates(db, scope):
    return apply_scope_filter(_templates_with_parent(), IqcMaterial, "iqc", scope.factory_scope,
                              scope.effective_factory_id, scope.pl_scope, scope.user, db)


async def list_templates(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    material_id: uuid.UUID | None = None,
    *,
    scope: RequestScope,
) -> tuple[list[IqcInspectionTemplate], int]:
    query = _visible_templates(db, scope)
    if material_id:
        query = query.where(IqcInspectionTemplate.material_id == material_id)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    items = await db.scalars(query.options(selectinload(IqcInspectionTemplate.items))
        .order_by(IqcInspectionTemplate.template_name, IqcInspectionTemplate.template_id)
        .offset((page - 1) * page_size).limit(page_size))
    return list(items), total


async def get_template(db: AsyncSession, template_id: uuid.UUID, *, scope: RequestScope,
                       lock: bool = False) -> IqcInspectionTemplate:
    query = _visible_templates(db, scope).where(IqcInspectionTemplate.template_id == template_id)
    if lock:
        # Keep the material scope and the selected version stable through the write.
        query = query.with_for_update().execution_options(populate_existing=True)
    template = await db.scalar(query.options(selectinload(IqcInspectionTemplate.items)))
    if not template:
        raise HTTPException(404, "模板不存在")
    return template


async def get_active_template_for_material(
    db: AsyncSession, material_id: uuid.UUID, *, scope: RequestScope
) -> IqcInspectionTemplate | None:
    return await db.scalar(_visible_templates(db, scope).where(
        IqcInspectionTemplate.material_id == material_id, IqcInspectionTemplate.is_active.is_(True),
    ).order_by(IqcInspectionTemplate.version.desc(), IqcInspectionTemplate.template_id).limit(1))


async def create_template(
    db: AsyncSession,
    template_name: str,
    material_id: uuid.UUID,
    items: list[dict],
    user_id: uuid.UUID,
    *,
    scope: RequestScope,
) -> IqcInspectionTemplate:
    material = await authorize_object(db, scope, IqcMaterial, material_id, Module.IQC, PermissionLevel.CREATE, lock=True)
    factory_id = material.factory_id
    template = IqcInspectionTemplate(
        template_name=template_name,
        material_id=material_id,
        factory_id=factory_id,
        version=1,
        is_active=True,
        created_by=user_id,
    )
    db.add(template)
    await db.flush()

    for i, item_data in enumerate(items):
        db.add(IqcTemplateItem(
            template_id=template.template_id,
            factory_id=factory_id,
            sort_order=item_data.get("sort_order", i),
            category=item_data["category"],
            item_name=item_data["item_name"],
            inspection_method=item_data.get("inspection_method"),
            inspect_type=item_data.get("inspect_type", "attribute"),
            spec_upper=item_data.get("spec_upper"),
            spec_lower=item_data.get("spec_lower"),
            target_value=item_data.get("target_value"),
            unit=item_data.get("unit"),
            sample_size=item_data.get("sample_size"),
            aql_level=item_data.get("aql_level"),
        ))

    audit_log = AuditLog(
        table_name="iqc_inspection_templates",
        record_id=template.template_id,
        action="CREATE",
        changed_fields={
            "template_name": template_name,
            "version": 1,
            "material_id": str(material_id),
            "items_count": len(items),
        },
        operated_by=user_id,
        factory_id=factory_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"创建检验模板失败: {e}")
    return await get_template(db, template.template_id, scope=scope)


async def update_template(
    db: AsyncSession,
    template_id: uuid.UUID,
    template_name: str,
    items: list[dict],
    user_id: uuid.UUID,
    *,
    scope: RequestScope,
    material_id: uuid.UUID,
) -> IqcInspectionTemplate:
    """Creates a new version — deactivates old, creates new with version+1."""
    old = await get_template(db, template_id, scope=scope, lock=True)
    if material_id != old.material_id:
        raise ValueError("模板版本不能更换所属物料")

    old.is_active = False
    new_version = old.version + 1

    new_template = IqcInspectionTemplate(
        template_name=template_name,
        material_id=old.material_id,
        factory_id=old.factory_id,
        version=new_version,
        is_active=True,
        created_by=user_id,
    )
    db.add(new_template)
    await db.flush()

    for i, item_data in enumerate(items):
        db.add(IqcTemplateItem(
            template_id=new_template.template_id,
            factory_id=old.factory_id,
            sort_order=item_data.get("sort_order", i),
            category=item_data["category"],
            item_name=item_data["item_name"],
            inspection_method=item_data.get("inspection_method"),
            inspect_type=item_data.get("inspect_type", "attribute"),
            spec_upper=item_data.get("spec_upper"),
            spec_lower=item_data.get("spec_lower"),
            target_value=item_data.get("target_value"),
            unit=item_data.get("unit"),
            sample_size=item_data.get("sample_size"),
            aql_level=item_data.get("aql_level"),
        ))

    audit_log = AuditLog(
        table_name="iqc_inspection_templates",
        record_id=template_id,
        action="UPDATE",
        factory_id=old.factory_id,
        changed_fields={
            "version": {"before": old.version, "after": new_version},
            "template_name": {"before": old.template_name, "after": template_name},
            "items_count": len(items),
        },
        operated_by=user_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"更新检验模板失败: {e}")
    return await get_template(db, new_template.template_id, scope=scope)


async def delete_template(
    db: AsyncSession,
    template_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    scope: RequestScope,
) -> None:
    template = await get_template(db, template_id, scope=scope, lock=True)

    audit_log = AuditLog(
        table_name="iqc_inspection_templates",
        record_id=template.template_id,
        action="DELETE",
        factory_id=template.factory_id,
        changed_fields={
            "template_name": template.template_name,
            "version": template.version,
        },
        operated_by=user_id,
    )
    db.add(audit_log)
    await db.delete(template)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"删除检验模板失败: {e}")
