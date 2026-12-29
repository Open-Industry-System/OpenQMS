"""Raw product line assignments used by CAPA drafts and lessons learned."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.role import UserProductLine
from app.models.user import User


async def get_user_product_line_codes(user: User, db: AsyncSession) -> list[str]:
    result = await db.execute(
        select(UserProductLine.product_line_code)
        .where(UserProductLine.user_id == user.user_id)
    )
    return [row[0] for row in result.all()]


async def enforce_product_line_access(
    user: User,
    entity_product_line_code: str | None,
    db: AsyncSession,
) -> None:
    """Raise 403 if user has no access to the entity's product line.
       Admin bypasses. Empty product_line_code allows all (no isolation)."""
    if user.role_definition.bypass_row_level_security:
        return
    if entity_product_line_code is None:
        return
    user_codes = await get_user_product_line_codes(user, db)
    if entity_product_line_code not in user_codes:
        raise HTTPException(
            status_code=403,
            detail=f"无权访问产品线 '{entity_product_line_code}'",
        )
