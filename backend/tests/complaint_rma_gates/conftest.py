"""PV-42 fixtures using PostgreSQL and real request authorization."""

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
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord, ShipmentRecord
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


async def add_actor(db, name, level, line):
    key = f"cq-{name}-{uuid4().hex[:7]}"
    role = RoleDefinition(role_key=key, name_en=name, name_zh=name)
    db.add(role)
    await db.flush()
    actor = User(
        username=key, password_hash="fixture", display_name=name, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id, email=f"{key}@example.test",
    )
    adjacent_level = min(level, PermissionLevel.EDIT)
    permissions = {
        Module.CUSTOMER_QUALITY: level,
        Module.CAPA: adjacent_level,
        Module.SCAR: adjacent_level,
        Module.FMEA: PermissionLevel.VIEW,
        Module.IQC: PermissionLevel.VIEW,
        Module.SUPPLIER: PermissionLevel.VIEW,
        Module.DASHBOARD: PermissionLevel.VIEW,
        Module.ERP: PermissionLevel.EDIT if name == "warehouse" else PermissionLevel.VIEW,
        Module.MES: PermissionLevel.VIEW,
    }
    db.add(actor)
    db.add_all([
        RolePermission(role_id=role.id, module=module, permission_level=access)
        for module, access in permissions.items()
    ])
    await db.flush()
    await seed_employee_session(db, actor)
    db.add(UserFactory(user_id=actor.user_id, factory_id=line.factory_id))
    db.add(UserProductLine(user_id=actor.user_id, product_line_code=line.code))
    await db.flush()
    return actor


def auth(actor, tenant):
    if tenant:
        token = tenant_employee_token(str(actor.user_id), str(tenant.id), str(actor.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}
    return {"Authorization": f"Bearer {employee_token({'sub': str(actor.user_id)})}"}


@dataclass
class CustomerQualityCase:
    db: AsyncSession
    api: AsyncClient
    customer_id: str
    other_customer_id: str
    factory_id: str
    other_factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_line_code: str
    supplier_id: str
    part_no: str
    engineer_id: UUID
    manager_id: UUID
    warehouse_id: UUID
    engineer: dict
    manager: dict
    second_manager: dict
    viewer: dict
    warehouse: dict
    other_line: dict
    other_factory: dict

    async def add_complaint(self, **overrides):
        row = CustomerComplaint(**({
            "complaint_no": f"CQ-PV42-{uuid4().hex[:10]}", "factory_id": UUID(self.factory_id),
            "customer_id": UUID(self.customer_id), "product_line_code": self.product_line_code,
            "product_id": self.part_no, "batch_no": "PV42-P1102",
            "category": "function", "severity": "严重", "defect_desc": "PV-42 进货检验发现泵体渗漏",
            "received_date": date(2026, 11, 6), "due_date": date(2026, 11, 23), "impact_qty": 6,
            "status": "open", "assignee_id": self.engineer_id, "created_by": self.engineer_id,
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_rma(self, **overrides):
        row = RMARecord(**({
            "rma_no": f"RMA-PV42-{uuid4().hex[:10]}", "factory_id": UUID(self.factory_id),
            "customer_id": UUID(self.customer_id), "product_line_code": self.product_line_code,
            "product_id": self.part_no, "batch_no": "PV42-P1102", "return_qty": 3,
            "defect_type": "PV-42 泵体渗漏", "responsibility": "unknown", "status": "open",
            "assignee_id": self.engineer_id, "created_by": self.engineer_id,
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_shipment(self, **overrides):
        row = ShipmentRecord(**({
            "factory_id": UUID(self.factory_id), "customer_id": UUID(self.customer_id),
            "product_line_code": self.product_line_code, "shipment_date": date(2026, 11, 3),
            "quantity": 1_000, "batch_no": "PV42-P1102", "destination": "客户 A 收货点",
            "notes": "SH-PV42-A-01", "created_by": self.engineer_id,
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_capa(self, **overrides):
        row = CAPAEightD(**({
            "document_no": f"8D-CQ-{uuid4().hex[:10]}", "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "title": "PV-42 渗漏分析",
            "d2_description": "PV42-P1102 客户进货检验复现渗漏", "severity": "serious",
            "status": "D3_INTERIM", "created_by": self.engineer_id,
        } | overrides))
        self.db.add(row)
        await self.db.flush()
        return row


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"CQ-SZ-{tag}", name="苏州工厂")
    remote = Factory(code=f"CQ-WX-{tag}", name="其他工厂")
    db.add_all([factory, remote])
    await db.flush()
    line = ProductLine(code=f"CQ-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"CQ-L-{tag}", name="同厂其他产品线", factory_id=factory.id)
    remote_line = ProductLine(code=f"CQ-F-{tag}", name="其他工厂产品线", factory_id=remote.id)
    db.add_all([line, other_line, remote_line])
    await db.flush()
    actors = {}
    for name, level, scope in (
        ("engineer", PermissionLevel.EDIT, line), ("manager", PermissionLevel.APPROVE, line),
        ("reviewer", PermissionLevel.APPROVE, line), ("viewer", PermissionLevel.VIEW, line),
        ("warehouse", PermissionLevel.CREATE, line),
        ("other-line", PermissionLevel.APPROVE, other_line), ("other-factory", PermissionLevel.APPROVE, remote_line),
    ):
        actors[name] = await add_actor(db, name, level, scope)
    customer = Customer(
        customer_code=f"CQ-A-{tag}", name="客户 A", factory_id=factory.id,
        contact_email="quality-pv42@example.test", created_by=actors["engineer"].user_id,
    )
    other_customer = Customer(
        customer_code=f"CQ-B-{tag}", name="客户 B", factory_id=factory.id, created_by=actors["engineer"].user_id,
    )
    supplier = Supplier(
        supplier_no=f"CQ-PV42-{tag}", name="密封圈供应商 A", short_name=f"PV42-{tag}",
        factory_id=factory.id, status="approved", product_scope=line.code, created_by=actors["manager"].user_id,
    )
    db.add_all([customer, other_customer, supplier])
    await db.flush()
    headers = {name: auth(actor, tenant) for name, actor in actors.items()}
    return CustomerQualityCase(
        api=api, db=db, customer_id=str(customer.customer_id), other_customer_id=str(other_customer.customer_id),
        factory_id=str(factory.id), other_factory_id=str(remote.id), product_line_code=line.code,
        other_line_code=other_line.code, other_factory_line_code=remote_line.code,
        supplier_id=str(supplier.supplier_id), part_no=f"PV-42-B-{tag}",
        engineer_id=actors["engineer"].user_id, manager_id=actors["manager"].user_id, warehouse_id=actors["warehouse"].user_id,
        engineer=headers["engineer"], manager=headers["manager"], viewer=headers["viewer"], warehouse=headers["warehouse"],
        second_manager=headers["reviewer"], other_line=headers["other-line"], other_factory=headers["other-factory"],
    )


@pytest.fixture
async def cq_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://cq-gate") as api:
        yield await seed_case(db, api)


@pytest.fixture
async def create_cq_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        Customer, CustomerComplaint, RMARecord, ShipmentRecord, AuditLog,
        Supplier, SupplierSCAR, CAPAEightD, EmbeddingSyncOutbox,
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
def cq_case_factory():
    return seed_case


@pytest.fixture
async def cq_committed_case(sessionmaker, create_cq_schema, monkeypatch):
    """Use separate request sessions and PostgreSQL commits for concurrent actions."""
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await create_cq_schema(f"cqgates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://cq-committed") as api,
        engine.connect() as connection,
    ):
        await connection.execute(text(set_search_path_sql(schema)))
        await connection.commit()
        async with AsyncSession(bind=connection, expire_on_commit=False) as db:
            case = await seed_case(db, api)
            await db.commit()
            yield case
