"""Permission management service."""
import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.services.user_service import account_for_grant


async def list_roles(db: AsyncSession) -> list[RoleDefinition]:
    result = await db.execute(
        select(RoleDefinition).order_by(RoleDefinition.sort_order)
    )
    return result.scalars().all()


async def get_role_by_key(
    db: AsyncSession, role_key: str, *, for_update: bool = False,
) -> RoleDefinition | None:
    query = select(RoleDefinition).where(RoleDefinition.role_key == role_key)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def get_role_permissions(
    db: AsyncSession, role_id: uuid.UUID
) -> dict[str, int]:
    result = await db.execute(
        select(RolePermission.module, RolePermission.permission_level)
        .where(RolePermission.role_id == role_id)
    )
    return {module: level for module, level in result.all()}


async def update_role_permissions(
    db: AsyncSession,
    role_key: str,
    permissions: list[dict],
    *,
    acting_role_id: uuid.UUID | None = None,
    scoped_manager: bool = False,
) -> None:
    # Lock the parent before replacing permission rows, matching import authority.
    role = await get_role_by_key(db, role_key, for_update=True)
    if not role:
        raise ValueError(f"角色 '{role_key}' 不存在")
    task_start_only = len(permissions) == 1 and permissions[0]["module"] == Module.AGENT_TASK
    if not role.is_editable and not (task_start_only and role.role_key == "admin"):
        raise ValueError(f"角色 '{role_key}' 权限不可修改")

    proposed = {entry["module"]: entry["level"] for entry in permissions}
    if len(proposed) != len(permissions):
        raise ValueError("权限列表中存在重复模块")
    unknown_modules = set(proposed) - set(Module)
    if unknown_modules:
        raise ValueError(f"无效模块 '{min(unknown_modules)}'")

    if scoped_manager:
        if acting_role_id is None or role.id == acting_role_id or role.bypass_row_level_security:
            raise PermissionError("委派管理员不能修改自身角色或全域角色")
        current = await get_role_permissions(db, role.id)
        admin_modules = (Module.GROUP, Module.USER_MGMT, Module.PERMISSION_MGMT)
        if any(current.get(module, 0) >= PermissionLevel.ADMIN for module in admin_modules):
            raise PermissionError("委派管理员不能修改受保护的管理角色")
        if any(proposed.get(module, 0) >= PermissionLevel.ADMIN for module in admin_modules):
            raise PermissionError("委派管理员不能授予租户管理权限")

    if task_start_only:
        start_level = proposed[Module.AGENT_TASK]
        agent_permission = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == role.id, RolePermission.module == Module.AGENT_TASK,
        ))
        if agent_permission is None:
            db.add(RolePermission(role_id=role.id, module=Module.AGENT_TASK, permission_level=start_level))
        else:
            agent_permission.permission_level = start_level
        return

    await db.execute(
        delete(RolePermission).where(RolePermission.role_id == role.id)
    )
    for module, level in proposed.items():
        db.add(RolePermission(
            role_id=role.id,
            module=module,
            permission_level=level,
        ))


async def assign_product_line(
    db: AsyncSession,
    user_id: uuid.UUID,
    product_line_code: str,
    acting_user_id: uuid.UUID,
    managed_factory_ids: list[uuid.UUID] | None,
    *,
    reason: str | None = None,
) -> UserProductLine:
    user, factory_ids = await account_for_grant(db, user_id, managed_factory_ids, lock=True)
    product_line = await db.scalar(
        select(ProductLine).join(Factory, Factory.id == ProductLine.factory_id).where(
            ProductLine.code == product_line_code,
            ProductLine.is_active.is_(True),
            Factory.is_active.is_(True),
        )
    )
    if product_line is None:
        raise ValueError("产品线不存在或已停用")
    if product_line.factory_id not in factory_ids:
        raise ValueError("只能授予账号可访问工厂中的产品线")

    before = [grant.product_line_code for grant in await get_user_product_lines(db, user_id)]
    if product_line_code in before:
        raise ValueError(f"用户已分配产品线 '{product_line_code}'")

    upl = UserProductLine(user_id=user_id, product_line_code=product_line_code)
    db.add(upl)
    user.updated_at = datetime.now(UTC)
    _audit_line_grant(db, user_id, acting_user_id, before, [*before, product_line_code], reason)
    return upl


async def remove_product_line(
    db: AsyncSession,
    user_id: uuid.UUID,
    product_line_code: str,
    acting_user_id: uuid.UUID,
    managed_factory_ids: list[uuid.UUID] | None,
) -> None:
    user, _ = await account_for_grant(db, user_id, managed_factory_ids, lock=True)
    before = [grant.product_line_code for grant in await get_user_product_lines(db, user_id)]
    if product_line_code not in before:
        return
    await db.execute(
        delete(UserProductLine)
        .where(UserProductLine.user_id == user_id)
        .where(UserProductLine.product_line_code == product_line_code)
    )
    user.updated_at = datetime.now(UTC)
    _audit_line_grant(db, user_id, acting_user_id, before, [code for code in before if code != product_line_code])


def _audit_line_grant(
    db: AsyncSession, user_id: uuid.UUID, acting_user_id: uuid.UUID,
    before: list[str], after: list[str],
    reason: str | None = None,
) -> None:
    changes = {"product_line_codes": {"before": sorted(before), "after": sorted(after)}}
    if reason and reason.strip():
        changes["reason"] = reason.strip()
    db.add(AuditLog(
        table_name="users",
        record_id=user_id,
        action="UPDATE",
        changed_fields=changes,
        old_values={"product_line_codes": sorted(before)},
        new_values={"product_line_codes": sorted(after)},
        operated_by=acting_user_id,
    ))


async def get_user_product_lines(
    db: AsyncSession, user_id: uuid.UUID
) -> list[UserProductLine]:
    result = await db.execute(
        select(UserProductLine).where(UserProductLine.user_id == user_id)
    )
    return result.scalars().all()
