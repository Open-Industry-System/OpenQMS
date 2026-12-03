import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.factory import UserFactory
from app.models.role import RoleDefinition, UserProductLine
from app.models.user import User


async def list_active_participants(db: AsyncSession, factory_id: uuid.UUID, product_line_code: str) -> list[User]:
    factory_grant = select(UserFactory.id).where(
        UserFactory.user_id == User.user_id, UserFactory.factory_id == factory_id,
    ).exists()
    registered_grant = select(UserFactory.id).where(UserFactory.user_id == User.user_id).exists()
    line_grant = select(UserProductLine.id).where(
        UserProductLine.user_id == User.user_id, UserProductLine.product_line_code == product_line_code,
    ).exists()
    result = await db.scalars(
        select(User).join(RoleDefinition, RoleDefinition.id == User.role_id).where(
            User.is_active.is_(True),
            or_(factory_grant, (User.factory_grants_registered.is_not(True) & ~registered_grant & (User.factory_id == factory_id))),
            or_(RoleDefinition.bypass_row_level_security.is_(True), line_grant),
        ).order_by(User.display_name, User.username)
    )
    return list(result)


async def active_participant(
    db: AsyncSession, user_id: uuid.UUID, factory_id: uuid.UUID, product_line_code: str,
) -> User | None:
    user = await db.get(User, user_id, options=[selectinload(User.role_definition)])
    if not user or not user.is_active:
        return None
    memberships = set(await db.scalars(select(UserFactory.factory_id).where(UserFactory.user_id == user_id)))
    if factory_id not in (memberships or (set() if user.factory_grants_registered else {user.factory_id})):
        return None
    if not user.role_definition.bypass_row_level_security:
        assignments = set(await db.scalars(select(UserProductLine.product_line_code).where(UserProductLine.user_id == user_id)))
        if product_line_code not in assignments:
            return None
    return user
