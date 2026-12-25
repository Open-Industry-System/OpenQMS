"""PV-42 data and real request authorization for supplier-risk gates."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.models.supplier_risk import SupplierRiskConfig
from app.models.user import User
from tests.session_tokens import employee_token, seed_employee_session

RISK = "/api/supplier-risk"


async def add_actor(db, name, level, line):
    key = f"sr-{name}-{uuid4().hex[:7]}"
    role = RoleDefinition(role_key=key, name_zh=name, name_en=name)
    db.add(role)
    await db.flush()
    user = User(
        username=key, display_name=name, role_id=role.id, legacy_role="viewer",
        factory_id=line.factory_id, password_hash="fixture",
    )
    other_level = PermissionLevel.VIEW if name == "config-admin" else level
    modules = {
        Module.SUPPLIER_RISK: level,
        Module.SUPPLY_CHAIN_RISK_MAP: other_level,
        Module.SUPPLIER: other_level,
        Module.DASHBOARD: PermissionLevel.VIEW,
        Module.IQC: other_level,
        Module.SCAR: other_level,
        Module.CAPA: other_level,
    }
    db.add(user)
    db.add_all([
        RolePermission(role_id=role.id, module=module, permission_level=permission)
        for module, permission in modules.items()
    ])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=line.factory_id))
    db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
    await db.flush()
    return user


def auth(user):
    return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}


@pytest.fixture
def scoped_actor():
    return add_actor


@dataclass
class RiskCase:
    db: AsyncSession
    api: AsyncClient
    supplier_id: str
    supplier_no: str
    factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_id: str
    other_factory_line_code: str
    engineer_id: UUID
    manager_id: UUID
    engineer: dict
    manager: dict
    viewer: dict
    config_admin: dict
    other_line: dict
    other_factory: dict

    async def add_inspection(self, **overrides):
        lot = uuid4().hex[:12]
        record = IqcInspection(**({
            "inspection_no": f"IQC-SR-{lot}", "lot_no": f"PV42-{lot}",
            "supplier_id": UUID(self.supplier_id), "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "part_no": "OR-PV42",
            "lot_qty": 1_000, "sample_qty": 1_000, "defect_qty": 3,
            "inspection_date": date.today(), "status": "judged", "inspection_result": "rejected",
        } | overrides))
        self.db.add(record)
        await self.db.flush()
        return record

    async def evaluate(self, **parameters):
        return await self.api.post(
            f"{RISK}/evaluate/{self.supplier_id}", headers=self.engineer,
            params={"product_line_code": self.product_line_code} | parameters,
        )

    async def add_rule(self, rule_id, thresholds, *, category="quality", enabled=True, weight=1, **overrides):
        config = SupplierRiskConfig(**({
            "rule_id": rule_id, "category": category, "weight": weight, "enabled": enabled,
            "thresholds": thresholds, "factory_id": UUID(self.factory_id), "updated_by": self.manager_id,
            "product_line_code": self.product_line_code, "supplier_id": UUID(self.supplier_id),
        } | overrides))
        self.db.add(config)
        await self.db.flush()
        return config


@pytest.fixture
async def risk_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    tag = uuid4().hex[:8]
    factory = Factory(code=f"SR-SZ-{tag}", name="苏州接收工厂")
    other_factory = Factory(code=f"SR-WX-{tag}", name="无锡接收工厂")
    db.add_all([factory, other_factory])
    await db.flush()
    pump = ProductLine(code=f"SR-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"SR-L-{tag}", name="同厂另一产品线", factory_id=factory.id)
    remote = ProductLine(code=f"SR-F-{tag}", name="跨厂产品线", factory_id=other_factory.id)
    db.add_all([pump, other_line, remote])
    await db.flush()
    actors = {}
    for name, level, line in (
        ("engineer", PermissionLevel.EDIT, pump),
        ("manager", PermissionLevel.APPROVE, pump),
        ("viewer", PermissionLevel.VIEW, pump),
        ("config-admin", PermissionLevel.ADMIN, pump),
        ("other-line", PermissionLevel.APPROVE, other_line),
        ("other-factory", PermissionLevel.APPROVE, remote),
    ):
        actors[name] = await add_actor(db, name, level, line)
    supplier = Supplier(
        supplier_no=f"SR-PV42-{tag}", name="PV-42 密封圈供应商 A", short_name=f"PV42-{tag}",
        factory_id=factory.id, product_scope=pump.code, status="approved", manufacturing_site="苏州制造点",
        created_by=actors["manager"].user_id,
    )
    db.add(supplier)
    await db.flush()
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://risk-gate") as client:
        yield RiskCase(
            db=db, api=client, supplier_id=str(supplier.supplier_id), supplier_no=supplier.supplier_no,
            factory_id=str(factory.id), product_line_code=pump.code, other_line_code=other_line.code,
            other_factory_id=str(other_factory.id), other_factory_line_code=remote.code,
            engineer_id=actors["engineer"].user_id, manager_id=actors["manager"].user_id,
            engineer=auth(actors["engineer"]), manager=auth(actors["manager"]),
            viewer=auth(actors["viewer"]), config_admin=auth(actors["config-admin"]),
            other_line=auth(actors["other-line"]), other_factory=auth(actors["other-factory"]),
        )
