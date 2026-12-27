"""PV-42 incoming inspection fixtures with real authorization and PostgreSQL."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.erp import (
    ERPConnection,
    ERPInventoryBalance,
    ERPPurchaseOrder,
    ERPPushOutbox,
    ERPShipment,
    ERPSupplier,
    ERPSyncJob,
)
from app.models.factory import Factory, UserFactory
from app.models.iqc_aql_config import IqcAqlConfig
from app.models.iqc_aql_profile import IqcAqlProfile
from app.models.iqc_aql_quality_snapshot import IqcAqlQualitySnapshot
from app.models.iqc_aql_recommendation import IqcAqlRecommendation
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inspection_template import IqcInspectionTemplate, IqcTemplateItem
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.iqc_material import IqcMaterial
from app.models.mes import MESConnection, MESProductionOrder
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert, SupplierRiskConfig
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

INSPECTIONS = "/api/iqc/inspections"


async def add_actor(db, role_label, level, line):
    key = f"iqc-gate-{role_label}-{uuid4().hex[:6]}"
    role = RoleDefinition(role_key=key, name_zh=role_label, name_en=role_label)
    db.add(role)
    await db.flush()
    user = User(
        username=key, display_name=role_label, role_id=role.id, legacy_role="viewer",
        factory_id=line.factory_id, password_hash="fixture",
    )
    link_level = max(PermissionLevel.VIEW, level)
    modules = {
        Module.IQC: level,
        Module.DASHBOARD: PermissionLevel.VIEW,
        Module.ERP: PermissionLevel.EDIT if role_label == "warehouse" else PermissionLevel.VIEW,
        Module.MES: PermissionLevel.VIEW,
        Module.SUPPLIER: PermissionLevel.VIEW,
        Module.SUPPLIER_RISK: min(link_level, PermissionLevel.EDIT),
        Module.SCAR: link_level,
        Module.CAPA: link_level,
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


def token_headers(user, tenant=None):
    if tenant:
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}
    return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}


@dataclass
class IqcCase:
    db: AsyncSession
    api: AsyncClient
    supplier_id: str
    supplier_no: str
    factory_id: str
    product_line_code: str
    material_id: str
    part_no: str
    other_line_code: str
    other_factory_id: str
    other_factory_line_code: str
    manager_id: UUID
    engineer_id: UUID
    inspector_id: UUID
    warehouse_id: UUID
    inspector: dict
    engineer: dict
    manager: dict
    second_manager: dict
    viewer: dict
    warehouse: dict
    other_line: dict
    other_factory: dict

    async def add_inspection(self, **overrides):
        suffix = uuid4().hex[:10]
        inspection = IqcInspection(**({
            "inspection_no": f"IQC-PV42-{suffix}", "lot_no": "L1120",
            "supplier_id": UUID(self.supplier_id), "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "part_no": self.part_no,
            "part_name": "PV-42 外购密封圈", "material_id": UUID(self.material_id),
            "lot_qty": 500, "sample_qty": 80, "defect_qty": 0, "accept_number": 0, "reject_number": 1,
            "inspection_mode": "quick", "inspection_date": date.today(), "inspected_by": self.inspector_id,
            "status": "inspecting", "inspection_result": "pending",
        } | overrides))
        self.db.add(inspection)
        await self.db.flush()
        return inspection

    def create_payload(self, **overrides):
        return {
            "supplier_id": self.supplier_id, "material_id": self.material_id, "part_no": self.part_no,
            "product_line_code": self.product_line_code, "inspection_mode": "quick",
            "lot_no": "L1120", "lot_qty": 500, "inspection_date": "2026-10-31",
        } | overrides


async def seed_case(db, client, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"IQC-SZ-{tag}", name="苏州接收工厂")
    other_factory = Factory(code=f"IQC-WX-{tag}", name="无锡接收工厂")
    db.add_all([factory, other_factory])
    await db.flush()
    pump = ProductLine(code=f"IQC-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"IQC-L-{tag}", name="同厂另一产品线", factory_id=factory.id)
    remote = ProductLine(code=f"IQC-F-{tag}", name="跨厂产品线", factory_id=other_factory.id)
    db.add_all([pump, other_line, remote])
    await db.flush()
    actors = {}
    for name, level, line in (
        ("inspector", PermissionLevel.EDIT, pump),
        ("engineer", PermissionLevel.EDIT, pump),
        ("manager", PermissionLevel.APPROVE, pump),
        ("reviewer", PermissionLevel.APPROVE, pump),
        ("viewer", PermissionLevel.VIEW, pump),
        ("warehouse", PermissionLevel.VIEW, pump),
        ("other-line", PermissionLevel.APPROVE, other_line),
        ("other-factory", PermissionLevel.APPROVE, remote),
    ):
        actors[name] = await add_actor(db, name, level, line)
    supplier = Supplier(
        supplier_no=f"IQC-PV42-{tag}", name="密封圈供应商 A", short_name=f"PV42-{tag}",
        address="苏州制造点", factory_id=factory.id, product_scope=pump.code,
        status="approved", created_by=actors["manager"].user_id,
    )
    material = IqcMaterial(
        part_no=f"OR-PV42-{tag}", part_name="PV-42 外购密封圈", part_spec="B 版，19.90–20.10 mm",
        default_aql=1.0, default_inspection_level="II", unit="件", product_line_code=pump.code,
        factory_id=factory.id, created_by=actors["manager"].user_id,
    )
    db.add_all([supplier, material])
    await db.flush()
    headers = {name: token_headers(user, tenant) for name, user in actors.items()}
    return IqcCase(
        db=db, api=client, supplier_id=str(supplier.supplier_id), supplier_no=supplier.supplier_no,
        factory_id=str(factory.id), product_line_code=pump.code, material_id=str(material.material_id),
        part_no=material.part_no, other_line_code=other_line.code, other_factory_id=str(other_factory.id),
        other_factory_line_code=remote.code, manager_id=actors["manager"].user_id,
        engineer_id=actors["engineer"].user_id, inspector_id=actors["inspector"].user_id,
        warehouse_id=actors["warehouse"].user_id, inspector=headers["inspector"], engineer=headers["engineer"],
        manager=headers["manager"], second_manager=headers["reviewer"], viewer=headers["viewer"],
        warehouse=headers["warehouse"], other_line=headers["other-line"], other_factory=headers["other-factory"],
    )


@pytest.fixture
async def iqc_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://iqc-gate") as client:
        yield await seed_case(db, client)


@pytest.fixture
async def create_iqc_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine, AuditLog,
        Supplier, SupplierSCAR, SupplierRiskAlert, SupplierRiskConfig,
        IqcMaterial, IqcInspection, IqcInspectionItem, IqcItemMeasurement, IqcInspectionTemplate, IqcTemplateItem,
        IqcInventoryEvent, MESConnection, MESProductionOrder,
        IqcAqlProfile, IqcAqlConfig, IqcAqlRecommendation, IqcAqlQualitySnapshot,
        ERPConnection, ERPSupplier, ERPPurchaseOrder, ERPInventoryBalance, ERPShipment, ERPPushOutbox, ERPSyncJob,
    )

    async def create(slug):
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as setup:
            await setup.execute(text(f'CREATE SCHEMA "{schema}"'))
            for model in models:
                table = model.__tablename__
                await setup.execute(text(f'CREATE TABLE "{schema}"."{table}" (LIKE public."{table}" INCLUDING ALL)'))
            await setup.commit()
        schemas.append(schema)
        return schema

    try:
        yield create
    finally:
        async with sessionmaker() as cleanup:
            for schema in schemas:
                await cleanup.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await cleanup.commit()


@pytest.fixture
def iqc_case_factory():
    return seed_case


@pytest.fixture
async def iqc_committed_case(sessionmaker, create_iqc_schema, monkeypatch):
    """Use a separate connection for each request, including between actual commits."""
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await create_iqc_schema(f"iqcgates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://iqc-committed") as client,
        engine.connect() as connection,
    ):
        await connection.execute(text(set_search_path_sql(schema)))
        await connection.commit()
        async with AsyncSession(bind=connection, expire_on_commit=False) as db:
            case = await seed_case(db, client)
            await db.commit()
            yield case
