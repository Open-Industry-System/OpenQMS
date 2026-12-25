"""Deletion rules shared by all five MSA study types."""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attribute import AttributeStudy
from app.models.audit import AuditLog
from app.models.bias import BiasStudy
from app.models.grr import GrrStudy
from app.models.linearity import LinearityStudy
from app.models.stability import StabilityStudy


async def delete_study(
    db: AsyncSession,
    study: AttributeStudy | BiasStudy | GrrStudy | LinearityStudy | StabilityStudy,
    user_id: uuid.UUID,
) -> None:
    # Recheck the state after acquiring the lock, including the scope authorized by the route.
    scope = (study.factory_id, getattr(study, "product_line_code", None))
    current = await db.get(type(study), study.study_id, with_for_update=True, populate_existing=True)
    if current is None or (current.factory_id, getattr(current, "product_line_code", None)) != scope:
        raise ValueError("研究记录已变更，请刷新后重试")
    if current.status not in {"draft", "ongoing"}:
        raise ValueError("仅草稿或进行中的研究可以删除，待复核和已完成的研究须保留。")

    db.add(AuditLog(
        table_name=current.__tablename__,
        record_id=current.study_id,
        action="DELETE",
        changed_fields={"study_no": current.study_no, "title": current.title},
        operated_by=user_id,
        factory_id=current.factory_id,
    ))
    await db.delete(current)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ValueError("研究仍有关联记录，无法删除") from exc
