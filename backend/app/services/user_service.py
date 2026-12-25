"""用户管理服务：更新、停用、删除。

Service 负责校验与变更，抛 LookupError(不存在)/ValueError(校验/护栏)，不 commit；
API 层转换 HTTPException 并在单事务内 commit。
"""
import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.factory_scope import get_user_factory_ids
from app.core.permissions import Module, PermissionLevel
from app.core.security import DEMO_IDENTITIES, blocked_public_password, hash_password
from app.models.audit import AuditLog
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.schemas.auth import RegisterRequest, validate_password_complexity
from app.services.refresh_session_service import revoke_all_refresh_sessions

# 显式 null 视为非法的字段（不可"清空"）
_NON_NULLABLE_FIELDS = ("role_key", "password", "is_active", "factory_ids", "product_line_codes")


async def disable_legacy_demo_logins(db: AsyncSession) -> int:
    """Quarantine only known legacy seed identities before serving traffic."""
    # On a clean development install the API container starts before Alembic.
    if not await db.scalar(text("SELECT to_regclass('public.users') IS NOT NULL")):
        return 0
    users = await db.scalars(
        select(User).where(User.username.in_(DEMO_IDENTITIES), User.is_active.is_(True))
        .order_by(User.user_id).with_for_update(of=User)
    )
    count = 0
    for user in users:
        if user.role_definition.bypass_row_level_security:
            continue  # Protected by the private admin bootstrap and token checks.
        if not await blocked_public_password(user):
            continue
        await revoke_all_refresh_sessions(db, user.user_id)
        user.refresh_token = None
        user.refresh_token_expires = None
        user.is_active = False
        db.add(AuditLog(table_name="users", record_id=user.user_id,
                        action="DISABLE_PUBLIC_SEED_LOGIN", factory_id=user.factory_id,
                        changed_fields={"is_active": False}))
        count += 1
    return count


class StaleUserUpdate(ValueError):
    """The account changed after the submitted form was loaded."""


def _delegable_roles(query):
    tenant_perms = select(RolePermission.role_id).where(
        RolePermission.role_id == RoleDefinition.id,
        RolePermission.module.in_([Module.GROUP, Module.PERMISSION_MGMT]),
        RolePermission.permission_level >= PermissionLevel.ADMIN,
    ).exists()
    return query.where(RoleDefinition.bypass_row_level_security.is_(False), ~tenant_perms)


def account_roles_query(managed_factory_ids: list[uuid.UUID] | None):
    query = select(RoleDefinition)
    return _delegable_roles(query) if managed_factory_ids is not None else query


def managed_accounts_query(managed_factory_ids: list[uuid.UUID] | None):
    query = select(User)
    if managed_factory_ids is None:
        return query
    if not managed_factory_ids:
        return query.where(False)

    grants = select(UserFactory.factory_id).where(UserFactory.user_id == User.user_id)
    outside_grants = grants.where(UserFactory.factory_id.not_in(managed_factory_ids))
    delegable_roles = _delegable_roles(select(RoleDefinition.id).where(RoleDefinition.id == User.role_id))
    return query.where(
        ~outside_grants.exists(),
        or_(grants.exists(), User.factory_grants_registered.is_(False) & User.factory_id.in_(managed_factory_ids)),
        delegable_roles.exists(),
    )


async def account_for_grant(
    db: AsyncSession,
    user_id: uuid.UUID,
    managed_factory_ids: list[uuid.UUID] | None,
    *,
    lock: bool,
) -> tuple[User, list[uuid.UUID]]:
    if lock:
        user = await db.scalar(
            select(User).where(User.user_id == user_id).with_for_update(of=User)
            .execution_options(populate_existing=True)
        )
        if user is not None and managed_factory_ids is not None:
            # Read the grants after acquiring the account lock so concurrent changes are visible.
            managed_user = await db.scalar(managed_accounts_query(managed_factory_ids).where(User.user_id == user_id))
            if managed_user is None:
                raise PermissionError("账号不在可管理的工厂范围内")
    else:
        user = await db.scalar(managed_accounts_query(managed_factory_ids).where(User.user_id == user_id))
    if user is None:
        raise LookupError("账号不存在或不在可管理的工厂范围内")
    factory_ids = await get_user_factory_ids(user, db)
    if not factory_ids and user.factory_id is not None and not user.factory_grants_registered:
        factory_ids = [user.factory_id]
    return user, factory_ids


async def _role_for_grant(
    db: AsyncSession, role_key: str, managed_factory_ids: list[uuid.UUID] | None,
) -> RoleDefinition:
    role = await db.scalar(account_roles_query(managed_factory_ids).where(RoleDefinition.role_key == role_key))
    if role is None:
        if managed_factory_ids is not None and await db.scalar(
            select(RoleDefinition.id).where(RoleDefinition.role_key == role_key)
        ):
            raise PermissionError("只有集团管理员可以授予全局角色")
        raise ValueError(f"无效角色 '{role_key}'")
    return role


async def _validate_factory_grants(
    db: AsyncSession, factory_ids: list[uuid.UUID], managed_factory_ids: list[uuid.UUID] | None,
) -> None:
    if len(factory_ids) != len(set(factory_ids)):
        raise ValueError("factory_ids 中存在重复工厂")
    if managed_factory_ids is not None and not set(factory_ids).issubset(managed_factory_ids):
        raise PermissionError("不能授予管理范围外的工厂")
    if factory_ids:
        active_ids = set(await db.scalars(select(Factory.id).where(
            Factory.id.in_(factory_ids), Factory.is_active.is_(True),
        )))
        if active_ids != set(factory_ids):
            raise ValueError("存在无效或已停用的工厂")


async def register_user(
    db: AsyncSession,
    request: RegisterRequest,
    acting_user_id: uuid.UUID,
    *,
    managed_factory_ids: list[uuid.UUID] | None,
    preferred_factory_id: uuid.UUID | None,
) -> User:
    role = await _role_for_grant(db, request.role_key, managed_factory_ids)
    factory_ids = request.factory_ids
    if factory_ids is None:
        fallback = request.default_factory_id or (preferred_factory_id if managed_factory_ids is not None else None)
        factory_ids = [fallback] if fallback else []
    if managed_factory_ids is not None and not factory_ids:
        raise PermissionError("委派管理员必须为新账号分配获准工厂")
    await _validate_factory_grants(db, factory_ids, managed_factory_ids)
    if request.default_factory_id and request.default_factory_id not in factory_ids:
        raise ValueError("默认工厂必须在可访问工厂集合内")

    codes = request.product_line_codes
    if len(codes) != len(set(codes)):
        raise ValueError("产品线中存在重复授权")
    if codes:
        eligible = set(await db.scalars(select(ProductLine.code).where(
            ProductLine.code.in_(codes), ProductLine.factory_id.in_(factory_ids),
            ProductLine.is_active.is_(True),
        )))
        if eligible != set(codes):
            raise ValueError("只能授予账号可访问工厂中的有效产品线")

    user = User(
        user_id=uuid.uuid4(),
        username=request.username,
        password_hash=hash_password(request.password),
        display_name=request.display_name or request.username,
        email=request.email,
        role_id=role.id,
        legacy_role=role.role_key,
        is_active=request.is_active,
        factory_id=request.default_factory_id or (factory_ids[0] if factory_ids else None),
    )
    db.add(user)
    await db.flush()
    db.add_all(UserFactory(user_id=user.user_id, factory_id=factory_id) for factory_id in factory_ids)
    db.add_all(UserProductLine(user_id=user.user_id, product_line_code=code) for code in codes)
    db.add(AuditLog(
        table_name="users", record_id=user.user_id, action="CREATE", operated_by=acting_user_id,
        new_values={
            "role_key": role.role_key, "is_active": user.is_active,
            "factory_ids": sorted(map(str, factory_ids)), "product_line_codes": sorted(codes),
        },
    ))
    return user


async def _lock_admin_removals(db: AsyncSession) -> None:
    # Acquire the tenant's shared lock before locking the target account.
    await db.scalar(
        select(RoleDefinition.id).where(RoleDefinition.role_key == "admin").with_for_update(key_share=True)
    )


async def _require_another_active_admin(db: AsyncSession, user: User, error: str) -> None:
    other_admin = await db.scalar(select(User.user_id).where(
        User.role_id == user.role_id, User.is_active.is_(True), User.user_id != user.user_id,
    ).limit(1))
    if other_admin is None:
        raise ValueError(error)


async def update_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    updates: dict,
    acting_user_id: uuid.UUID,
    *,
    managed_factory_ids: list[uuid.UUID] | None = None,
) -> User:
    """校验并应用用户字段变更（含 factory 集合 + 默认工厂），不 commit。"""
    if managed_factory_ids is None and (updates.get("is_active") is False or "role_key" in updates):
        await _lock_admin_removals(db)
    user, current_factory_ids = await account_for_grant(db, user_id, managed_factory_ids, lock=True)
    expected_version = updates.get("expected_version")
    if expected_version is not None and expected_version != user.updated_at:
        raise StaleUserUpdate("账号授权已更新，请刷新表单后重试")

    # 1. 显式 null 拒绝（不可清空字段）
    for key in _NON_NULLABLE_FIELDS:
        if key in updates and updates[key] is None:
            raise ValueError(f"字段 '{key}' 不能为空")

    # 2. role_key 校验（暂存，guards 之后再写）
    new_role_key = None
    role_def = None
    if "role_key" in updates:
        new_role_key = updates["role_key"]
        role_def = await _role_for_grant(db, new_role_key, managed_factory_ids)

    # 3. password 校验（暂存；复杂度不合法在此抛错，先于任何变更）
    new_password = None
    if "password" in updates:
        new_password = updates["password"]
        validate_password_complexity(new_password)

    # 4. factory_ids 校验（暂存）
    new_factory_ids: list[uuid.UUID] | None = None
    if "factory_ids" in updates:
        new_factory_ids = list(updates["factory_ids"])
        await _validate_factory_grants(db, new_factory_ids, managed_factory_ids)

    # 5. 计算有效工厂集合
    if new_factory_ids is not None:
        effective = set(new_factory_ids)
    else:
        effective = set(current_factory_ids)

    # 6. default_factory_id 校验
    explicit_default = "default_factory_id" in updates
    if explicit_default:
        val = updates["default_factory_id"]
        if val is not None and val not in effective:
            raise ValueError("默认工厂必须在可访问工厂集合内")

    existing_grants = (await db.execute(
        select(UserProductLine.product_line_code, ProductLine.factory_id)
        .join(ProductLine, ProductLine.code == UserProductLine.product_line_code)
        .where(UserProductLine.user_id == user.user_id)
    )).all()
    existing_codes = {code for code, _ in existing_grants}
    if "product_line_codes" in updates:
        requested = updates["product_line_codes"]
        product_lines = set(requested)
        if len(requested) != len(product_lines):
            raise ValueError("产品线中存在重复授权")
        eligible = set(await db.scalars(select(ProductLine.code).where(
            ProductLine.code.in_(product_lines), ProductLine.factory_id.in_(effective), ProductLine.is_active.is_(True),
        )))
        if eligible != product_lines:
            raise ValueError("产品线须属于同次授权的有效工厂")
    elif new_factory_ids is not None:
        retained_factories = set(current_factory_ids).intersection(new_factory_ids)
        product_lines = {code for code, factory in existing_grants if factory in retained_factories}
    else:
        product_lines = existing_codes

    # 7. 护栏（基于当前状态）
    current_is_admin = user.role_definition.role_key == "admin" and user.is_active
    will_deactivate = "is_active" in updates and updates["is_active"] is False
    will_demote_admin = current_is_admin and new_role_key is not None and new_role_key != "admin"
    if will_deactivate and user.user_id == acting_user_id:
        raise ValueError("不能停用自己的账号")
    if (will_deactivate or will_demote_admin) and current_is_admin:
        await _require_another_active_admin(db, user, "不能停用或降级最后一个管理员")

    changes: dict = {}
    previous = {
        "display_name": user.display_name,
        "email": user.email,
        "is_active": user.is_active,
        "role_key": user.role_definition.role_key,
        "default_factory_id": str(user.factory_id) if user.factory_id else None,
    }

    # 8. 应用标量变更
    if "display_name" in updates:
        val = updates["display_name"]
        if isinstance(val, str):
            val = val.strip() or None
        if val != user.display_name:
            changes["display_name"] = val
            user.display_name = val
    if "email" in updates:
        val = updates["email"]
        if isinstance(val, str):
            val = val.strip() or None
        if val != user.email:
            changes["email"] = val
            user.email = val
    if "is_active" in updates and updates["is_active"] is not None:
        if updates["is_active"] != user.is_active:
            changes["is_active"] = updates["is_active"]
            user.is_active = updates["is_active"]
    if role_def is not None and role_def.id != user.role_id:
        changes["role_key"] = new_role_key
        user.role_id = role_def.id
        user.legacy_role = new_role_key
    if new_password is not None:
        user.password_hash = hash_password(new_password)
        changes["password"] = "[reset]"
    if new_password is not None or will_deactivate:
        await revoke_all_refresh_sessions(db, user.user_id)
        user.refresh_token = None
        user.refresh_token_expires = None

    # 9. 默认工厂 + 工厂集合
    if explicit_default:
        val = updates["default_factory_id"]
        if val != user.factory_id:
            changes["default_factory_id"] = str(val) if val else None
            user.factory_id = val
    elif new_factory_ids is not None:
        if not new_factory_ids:
            if user.factory_id is not None:
                changes["default_factory_id"] = None
                user.factory_id = None
        elif user.factory_id not in new_factory_ids:
            changes["default_factory_id"] = str(new_factory_ids[0])
            user.factory_id = new_factory_ids[0]

    if new_factory_ids is not None and set(new_factory_ids) != set(current_factory_ids):
        await db.execute(delete(UserFactory).where(UserFactory.user_id == user.user_id))
        for fid in new_factory_ids:
            db.add(UserFactory(user_id=user.user_id, factory_id=fid))
        user.factory_grants_registered = True
        changes["factory_ids"] = {
            "before": sorted(map(str, current_factory_ids)), "after": sorted(map(str, new_factory_ids)),
        }

    revoked = existing_codes - product_lines
    if revoked:
        await db.execute(delete(UserProductLine).where(
            UserProductLine.user_id == user.user_id, UserProductLine.product_line_code.in_(revoked),
        ))
    db.add_all(UserProductLine(user_id=user.user_id, product_line_code=code) for code in sorted(product_lines - existing_codes))
    if product_lines != existing_codes:
        changes["product_line_codes"] = {"before": sorted(existing_codes), "after": sorted(product_lines)}

    # 10. 审计日志
    if not changes:
        return user
    user.updated_at = datetime.now(UTC)
    old_values = {key: previous[key] for key in changes if key in previous}
    new_values = {key: value for key, value in changes.items() if key in previous}
    for key in ("factory_ids", "product_line_codes"):
        if key in changes:
            old_values[key] = changes[key]["before"]
            new_values[key] = changes[key]["after"]
    reason = (updates.get("reason") or "").strip()
    if reason:
        changes["reason"] = reason
    db.add(AuditLog(
        table_name="users",
        record_id=user.user_id,
        action="UPDATE",
        changed_fields=changes,
        old_values=old_values,
        new_values=new_values,
        operated_by=acting_user_id,
    ))
    return user


async def record_rejected_grant(db: AsyncSession, user_id: uuid.UUID, actor_id: uuid.UUID, reason: str) -> None:
    db.add(AuditLog(table_name="users", record_id=user_id, action="UPDATE_REJECTED",
                    changed_fields={"reason": reason.strip()}, operated_by=actor_id))


async def delete_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    acting_user_id: uuid.UUID,
    *,
    managed_factory_ids: list[uuid.UUID] | None = None,
) -> None:
    """校验并删除用户（不 commit；API 层 commit 并捕获 IntegrityError→409）。"""
    if managed_factory_ids is None:
        await _lock_admin_removals(db)
    user, _ = await account_for_grant(db, user_id, managed_factory_ids, lock=True)

    if user.user_id == acting_user_id:
        raise ValueError("不能删除自己的账号")

    if user.role_definition.role_key == "admin" and user.is_active:
        await _require_another_active_admin(db, user, "不能删除最后一个管理员")

    db.add(AuditLog(
        table_name="users",
        record_id=user.user_id,
        action="DELETE",
        changed_fields={"username": user.username, "role_key": user.role_definition.role_key},
        operated_by=acting_user_id,
    ))
    await db.delete(user)
