"""Tenant defaults and factory/product-line AQL overrides."""
import math
import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.factory_scope import apply_scope_filter, check_product_line_access, is_factory_visible
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.iqc_aql_config import IqcAqlConfig
from app.models.product_line import ProductLine
from app.services.aql_engine import AQL_VALUES, _LEVELS


# Default config values — used when no DB row exists and for reset
DEFAULT_CONFIGS = [
    {"config_key": "consecutive_accepted_for_reduce_1", "config_value": "5", "value_type": "int", "description": "放宽一级所需连续合格批次"},
    {"config_key": "consecutive_accepted_for_reduce_2", "config_value": "10", "value_type": "int", "description": "放宽两级所需连续合格批次"},
    {"config_key": "consecutive_rejected_for_tighten_1", "config_value": "1", "value_type": "int", "description": "加严一级所需连续不合格批次"},
    {"config_key": "consecutive_rejected_for_tighten_2", "config_value": "2", "value_type": "int", "description": "加严两级所需连续不合格批次"},
    {"config_key": "ppm_threshold_high", "config_value": "5000", "value_type": "float", "description": "PPM加严阈值 (parts per million)"},
    {"config_key": "ppm_threshold_low", "config_value": "1000", "value_type": "float", "description": "PPM放宽阈值 (parts per million)"},
    {"config_key": "recommendation_expiry_days", "config_value": "7", "value_type": "int", "description": "建议过期天数"},
    {"config_key": "max_aql_default", "config_value": "2.5", "value_type": "float", "description": "默认最大AQL"},
    {"config_key": "min_aql_default", "config_value": "0.40", "value_type": "float", "description": "默认最小AQL"},
    {"config_key": "safety_defect_freeze_days", "config_value": "90", "value_type": "int", "description": "安全缺陷冻结天数"},
    {"config_key": "default_inspection_level", "config_value": "II", "value_type": "string", "description": "默认检验水平"},
    {"config_key": "default_aql_fallback", "config_value": "1.0", "value_type": "float", "description": "物料默认 AQL 为 NULL 时的回退值"},
]


_DEFINITIONS = {entry["config_key"]: entry for entry in DEFAULT_CONFIGS}
_GLOBAL = and_(IqcAqlConfig.product_line_code.is_(None), IqcAqlConfig.factory_id.is_(None))


def _validate(key: str, value: str) -> None:
    definition = _DEFINITIONS.get(key)
    if not definition:
        raise ValueError("未知的 AQL 配置项")
    if definition["value_type"] == "int":
        maximum = 3650 if key.endswith("_days") else 10000
        valid = bool(re.fullmatch("[0-9]{1,5}", value)) and 1 <= int(value) <= maximum
    elif definition["value_type"] == "float":
        try:
            number = float(value)
        except ValueError:
            raise ValueError("配置值必须是有效数值") from None
        valid = math.isfinite(number) and (
            0 <= number <= 1_000_000 if key.startswith("ppm_") else number in AQL_VALUES
        )
    else:
        valid = value in _LEVELS
    if not valid:
        raise ValueError("AQL 配置值不在允许范围内")


async def _group_admin(db, scope):
    return (scope.factory_scope.accessible_factory_ids is None
            and await get_user_permission(scope.user, Module.GROUP, db) >= PermissionLevel.ADMIN)


async def _authorize_write(db, scope, code):
    if await get_user_permission(scope.user, Module.IQC, db) < PermissionLevel.ADMIN:
        raise HTTPException(403, "需要 IQC 模块的 ADMIN 权限")
    if code is None:
        if scope.effective_factory_id is not None or not await _group_admin(db, scope):
            raise HTTPException(403, "租户全局配置需要集团 ADMIN 权限且不可指定工厂")
        return None
    check_product_line_access(code, scope)
    factory_id = await db.scalar(select(ProductLine.factory_id).where(
        ProductLine.code == code, ProductLine.is_active.is_(True)).with_for_update())
    if not is_factory_visible(factory_id, scope):
        raise HTTPException(404, "产品线不存在")
    return factory_id


def _line(factory_id, code):
    return and_(IqcAqlConfig.factory_id == factory_id, IqcAqlConfig.product_line_code == code)


class AqlConfigManager:
    @staticmethod
    async def get(db: AsyncSession, key: str, product_line_code: str | None, *, factory_id: UUID | None) -> str:
        """Runtime reads always use the inspection/profile owner, then tenant defaults."""
        if factory_id is not None and product_line_code:
            value = await db.scalar(select(IqcAqlConfig.config_value).where(
                IqcAqlConfig.config_key == key, _line(factory_id, product_line_code)))
            if value is not None:
                _validate(key, value)
                return value
        value = await db.scalar(select(IqcAqlConfig.config_value).where(IqcAqlConfig.config_key == key, _GLOBAL))
        if value is None:
            return _DEFINITIONS[key]["config_value"]
        _validate(key, value)
        return value

    @staticmethod
    async def get_int(db, key, product_line_code, *, factory_id) -> int:
        return int(await AqlConfigManager.get(db, key, product_line_code, factory_id=factory_id))

    @staticmethod
    async def get_float(db, key, product_line_code, *, factory_id) -> float:
        return float(await AqlConfigManager.get(db, key, product_line_code, factory_id=factory_id))

    @staticmethod
    async def set(db: AsyncSession, key: str, value: str, product_line_code: str | None,
                  *, scope: RequestScope) -> IqcAqlConfig:
        factory_id = await _authorize_write(db, scope, product_line_code)
        _validate(key, value)
        row = await db.scalar(select(IqcAqlConfig).where(
            IqcAqlConfig.config_key == key, _line(factory_id, product_line_code)
        ).with_for_update().execution_options(populate_existing=True))
        if row is None:
            row = IqcAqlConfig(**_DEFINITIONS[key], product_line_code=product_line_code, factory_id=factory_id)
            db.add(row)
        elif not row.is_editable:
            raise HTTPException(403, "配置不可编辑")
        row.config_value = value
        await db.flush()
        return row

    @staticmethod
    async def list_all(db: AsyncSession, product_line_code: str | None,
                       *, scope: RequestScope) -> list[IqcAqlConfig]:
        lines = select(IqcAqlConfig.config_id).join(ProductLine, and_(
            ProductLine.code == IqcAqlConfig.product_line_code,
            ProductLine.factory_id == IqcAqlConfig.factory_id,
        ))
        lines = apply_scope_filter(lines, IqcAqlConfig, "iqc", scope.factory_scope,
                                   scope.effective_factory_id, scope.pl_scope, scope.user, db)
        if product_line_code is not None:
            check_product_line_access(product_line_code, scope)
            lines = lines.where(IqcAqlConfig.product_line_code == product_line_code)
        visible = IqcAqlConfig.config_id.in_(lines)
        if await _group_admin(db, scope):
            visible = or_(visible, _GLOBAL)
        return list(await db.scalars(select(IqcAqlConfig).where(visible).order_by(
            IqcAqlConfig.config_key, IqcAqlConfig.product_line_code)))

    @staticmethod
    async def reset_defaults(db: AsyncSession, *, scope: RequestScope) -> list[IqcAqlConfig]:
        """Reset only editable tenant defaults. Preserve all line overrides."""
        await _authorize_write(db, scope, None)
        current = {row.config_key: row for row in await db.scalars(
            select(IqcAqlConfig).where(_GLOBAL).order_by(IqcAqlConfig.config_key)
            .with_for_update().execution_options(populate_existing=True))}
        rows = []
        for definition in DEFAULT_CONFIGS:
            row = current.get(definition["config_key"])
            if row is None:
                row = IqcAqlConfig(**definition, factory_id=None, product_line_code=None)
                db.add(row)
            elif row.is_editable:
                row.config_value = definition["config_value"]
            rows.append(row)
        await db.flush()
        return rows
