"""PV-42 fixtures. Public API requests use real roles and PostgreSQL."""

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
from app.models.capa import CAPAEightD
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


async def add_actor(db, name, level, line):
    key = f"scar-{name}-{uuid4().hex[:7]}"
    role = RoleDefinition(role_key=key, name_zh=name, name_en=name)
    db.add(role)
    await db.flush()
    user = User(
        username=key, display_name=name, role_id=role.id, legacy_role="viewer", factory_id=line.factory_id,
        password_hash="fixture", email=f"{key}@example.test",
    )
    db.add(user)
    permissions = {Module.SCAR: level}
    if level != PermissionLevel.NONE:
        edit_level = min(level, PermissionLevel.EDIT)
        permissions.update({
            Module.SUPPLIER: PermissionLevel.VIEW,
            Module.SUPPLIER_RISK: edit_level,
            Module.CAPA: edit_level,
            Module.IQC: edit_level,
            Module.AUDIT: PermissionLevel.VIEW,
            Module.CUSTOMER_AUDIT: PermissionLevel.VIEW,
            Module.DASHBOARD: PermissionLevel.VIEW,
            Module.ERP: PermissionLevel.VIEW,
        })
    db.add_all([
        RolePermission(role_id=role.id, module=module, permission_level=value)
        for module, value in permissions.items()
    ])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=line.factory_id))
    db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
    await db.flush()
    return user


def auth(user, tenant):
    if tenant:
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}
    token = employee_token({"sub": str(user.user_id)})
    return {"Authorization": f"Bearer {token}"}


@dataclass
class ScarCase:
    api: AsyncClient
    db: AsyncSession
    supplier_id: str
    supplier_no: str
    part_no: str
    factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_id: str
    other_factory_line_code: str
    engineer_id: UUID
    manager_id: UUID
    issuer_id: UUID
    supplier_contact_id: UUID
    engineer: dict
    manager: dict
    second_manager: dict
    issuer: dict
    supplier_contact: dict
    viewer: dict
    other_line: dict
    other_factory: dict

    def scar_payload(self, **overrides):
        return {
            "supplier_id": self.supplier_id, "source_type": "manual",
            "description": "L1120 密封圈外径超差，来料拒收",
            "product_line_code": self.product_line_code,
            "requested_action": "提交批次遏制结果、根因和纠正措施及效果验证",
            "due_date": "2026-11-23",
        } | overrides

    async def add_scar(self, **overrides):
        drafted = overrides.get("status") == "draft"
        row = SupplierSCAR(**({
            "scar_no": f"SCAR-PV42-{uuid4().hex[:10]}", "supplier_id": UUID(self.supplier_id),
            "factory_id": UUID(self.factory_id), "product_line_code": self.product_line_code,
            "description": "L1120 密封圈外径超差，来料拒收",
            "source_type": "manual", "status": "open",
            "requested_action": "提交批次遏制结果、根因、措施和效果验证",
            "issued_by": None if drafted else self.issuer_id,
            "issued_date": None if drafted else date(2026, 11, 2), "due_date": date(2026, 11, 23),
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_inspection(self, **overrides):
        row = IqcInspection(**({
            "inspection_no": f"IQC-PV42-{uuid4().hex[:10]}", "supplier_id": UUID(self.supplier_id),
            "factory_id": UUID(self.factory_id), "product_line_code": self.product_line_code,
            "lot_no": "L1120", "part_no": self.part_no, "part_name": "PV-42 密封圈 B 版", "part_revision": "B",
            "lot_qty": 500, "sample_qty": 80, "defect_qty": 2, "inspection_result": "rejected",
            "status": "judged", "inspection_date": date(2026, 10, 31),
            "defect_description": "样本发现两件外径超差",
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_capa(self, **overrides):
        record = CAPAEightD(**({
            "document_no": f"8D-PV42-{uuid4().hex[:10]}", "supplier_id": UUID(self.supplier_id),
            "title": "PV-42 密封圈外径超差调查",
            "factory_id": UUID(self.factory_id), "product_line_code": self.product_line_code,
            "status": "D3_INTERIM", "severity": "serious", "created_by": self.engineer_id,
            "d2_description": "L1120 外径超差，500 件待处置", "d3_interim": "已隔离供应商库存及在途物料",
        } | overrides))
        self.db.add(record)
        await self.db.flush()
        return record


async def seed_case(db, client, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"SCAR-SZ-{tag}", name="苏州接收工厂")
    remote = Factory(code=f"SCAR-WX-{tag}", name="无锡接收工厂")
    db.add_all([factory, remote])
    await db.flush()
    line = ProductLine(code=f"SCAR-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"SCAR-L-{tag}", name="同厂其他产品线", factory_id=factory.id)
    remote_line = ProductLine(code=f"SCAR-F-{tag}", name="其他工厂产品线", factory_id=remote.id)
    db.add_all([line, other_line, remote_line])
    await db.flush()
    actors = {}
    for name, level, scope in (
        ("engineer", PermissionLevel.EDIT, line), ("manager", PermissionLevel.APPROVE, line),
        ("reviewer", PermissionLevel.APPROVE, line), ("issuer", PermissionLevel.APPROVE, line),
        ("viewer", PermissionLevel.VIEW, line), ("supplier-contact", PermissionLevel.NONE, line),
        ("other-line", PermissionLevel.APPROVE, other_line), ("other-factory", PermissionLevel.APPROVE, remote_line),
    ):
        actors[name] = await add_actor(db, name, level, scope)
    supplier = Supplier(
        supplier_no=f"SCAR-PV42-{tag}", name="密封圈供应商 A", short_name=f"PV42-{tag}",
        address="苏州制造点", factory_id=factory.id, product_scope=line.code,
        contact_name="供应商质量联系人", contact_email="pv42-quality@example.test",
        status="approved", created_by=actors["manager"].user_id,
    )
    db.add(supplier)
    await db.flush()
    headers = {name: auth(actor, tenant) for name, actor in actors.items()}
    return ScarCase(
        api=client, db=db, supplier_id=str(supplier.supplier_id), supplier_no=supplier.supplier_no,
        part_no=f"OR-PV42-{tag}", factory_id=str(factory.id), product_line_code=line.code,
        other_line_code=other_line.code, other_factory_id=str(remote.id), other_factory_line_code=remote_line.code,
        engineer_id=actors["engineer"].user_id, manager_id=actors["manager"].user_id, issuer_id=actors["issuer"].user_id,
        supplier_contact_id=actors["supplier-contact"].user_id, supplier_contact=headers["supplier-contact"],
        engineer=headers["engineer"], manager=headers["manager"], second_manager=headers["reviewer"],
        issuer=headers["issuer"], viewer=headers["viewer"],
        other_line=headers["other-line"], other_factory=headers["other-factory"],
    )


@pytest.fixture
async def scar_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://scar-gate") as client:
        yield await seed_case(db, client)


@pytest.fixture
async def create_scar_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine, AuditLog,
        Supplier, SupplierSCAR, SupplierRiskAlert, CAPAEightD, EmbeddingSyncOutbox,
        IqcInspection, IqcInspectionItem, IqcItemMeasurement,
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
def scar_case_factory():
    return seed_case


@pytest.fixture
async def scar_committed_case(sessionmaker, create_scar_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await create_scar_schema(f"scargates{uuid4().hex[:12]}")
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
        AsyncClient(transport=transport, base_url="http://scar-committed") as client,
        engine.connect() as connection,
    ):
        await connection.execute(text(set_search_path_sql(schema)))
        await connection.commit()
        async with AsyncSession(bind=connection, expire_on_commit=False) as db:
            case = await seed_case(db, client)
            await db.commit()
            yield case
