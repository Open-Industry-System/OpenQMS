"""PV-42 customer audit fixtures with real user, factory and product-line scopes."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


@dataclass
class CustomerAuditCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: str
    other_factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_line_code: str
    customer_id: str
    other_customer_id: str
    engineer_id: UUID
    manager_id: UUID
    engineer: dict[str, str]
    manager: dict[str, str]
    second_manager: dict[str, str]
    viewer: dict[str, str]
    other_line: dict[str, str]
    other_factory: dict[str, str]

    async def add_plan(self, **overrides):
        factory_id = overrides.get("factory_id", UUID(self.factory_id))
        line = overrides.get("product_line_code", self.product_line_code)
        if "program_id" not in overrides:
            audit_type = "customer" if overrides.get("audit_category", "customer") == "customer" else "process"
            program = AuditProgram(
                program_no=f"PG-PV42-{uuid4().hex[:10]}", program_year=2026,
                audit_type=audit_type, scope="OP20 换模首件检查",
                criteria="A-PV-2026 第 2 版", status="active", created_by=self.engineer_id,
                factory_id=factory_id, product_line_code=line,
            )
            self.db.add(program)
            await self.db.flush()
            overrides["program_id"] = program.program_id
        values = {
            "plan_no": f"CA-PV42-{uuid4().hex[:10]}", "factory_id": factory_id,
            "product_line_code": line, "audit_category": "customer", "customer_name": "客户 A",
            "customer_type": "OEM", "audit_mode": "on_site", "status": "in_progress",
            "audit_scope": "PV-42 B / OP20 换模首件检查和成品放行", "audit_criteria": "A-PV-2026 第 2 版",
            "planned_date": date(2026, 11, 16), "actual_date": date(2026, 11, 16),
            "created_by": self.engineer_id, "lead_auditor": self.engineer_id,
        }
        row = AuditPlan(**(values | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_finding(self, plan, **overrides):
        values = {
            "audit_id": plan.audit_id, "factory_id": plan.factory_id, "clause_ref": "OP20-01",
            "finding_type": "major_nc", "description": "F01 抽查 5 次换模，2 次缺首件记录",
            "status": "open", "due_date": date(2026, 11, 25), "created_by": self.engineer_id,
        }
        row = AuditFinding(**(values | overrides))
        self.db.add(row)
        await self.db.flush()
        return row

    async def add_capa(self, **overrides):
        values = {
            "document_no": f"8D-CA-{uuid4().hex[:10]}", "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "title": "PV-42 换模首件记录缺失",
            "d2_description": "OP20 换模首件检查缺记录", "severity": "serious",
            "status": "D3_INTERIM", "created_by": self.engineer_id,
        }
        row = CAPAEightD(**(values | overrides))
        self.db.add(row)
        await self.db.flush()
        return row


async def add_actor(db, label, level, line):
    key = f"ca-{label}-{uuid4().hex[:8]}"
    role = RoleDefinition(role_key=key, name_en=label, name_zh=label)
    db.add(role)
    await db.flush()
    actor = User(
        username=key, password_hash="fixture", display_name=label, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id, email=f"{key}@example.test",
    )
    db.add(actor)
    permissions = {
        Module.AUDIT: level, Module.CUSTOMER_AUDIT: level,
        Module.CAPA: min(level, PermissionLevel.EDIT), Module.DASHBOARD: PermissionLevel.VIEW,
        Module.FMEA: PermissionLevel.VIEW, Module.PLANNING: PermissionLevel.VIEW,
    }
    db.add_all([
        RolePermission(role_id=role.id, module=module, permission_level=access)
        for module, access in permissions.items()
    ])
    await db.flush()
    await seed_employee_session(db, actor)
    db.add_all([
        UserFactory(user_id=actor.user_id, factory_id=line.factory_id),
        UserProductLine(user_id=actor.user_id, product_line_code=line.code),
    ])
    await db.flush()
    return actor


def auth(actor, tenant):
    if tenant:
        token = tenant_employee_token(str(actor.user_id), str(tenant.id), str(actor.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}
    return {"Authorization": f"Bearer {employee_token({'sub': str(actor.user_id)})}"}


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"CA-SZ-{tag}", name="苏州工厂")
    remote = Factory(code=f"CA-WX-{tag}", name="苏州工厂")
    db.add_all([factory, remote])
    await db.flush()
    line = ProductLine(code=f"CA-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"CA-L-{tag}", name="同厂其他产品线", factory_id=factory.id)
    remote_line = ProductLine(code=f"CA-F-{tag}", name="其他工厂产品线", factory_id=remote.id)
    db.add_all([line, other_line, remote_line])
    await db.flush()
    actors = {}
    for label, level, actor_line in (
        ("engineer", PermissionLevel.EDIT, line), ("manager", PermissionLevel.APPROVE, line),
        ("second_manager", PermissionLevel.APPROVE, line), ("viewer", PermissionLevel.VIEW, line),
        ("other_line", PermissionLevel.APPROVE, other_line),
        ("other_factory", PermissionLevel.APPROVE, remote_line),
    ):
        actors[label] = await add_actor(db, label, level, actor_line)

    customers = [
        Customer(customer_code=f"CA-{key}-{tag}", name=f"客户 {key}",
                 factory_id=factory.id, created_by=actors["engineer"].user_id)
        for key in ("A", "B")
    ]
    db.add_all(customers)
    await db.flush()
    return CustomerAuditCase(
        db=db, api=api, factory_id=str(factory.id), other_factory_id=str(remote.id),
        product_line_code=line.code, other_line_code=other_line.code, other_factory_line_code=remote_line.code,
        customer_id=str(customers[0].customer_id), other_customer_id=str(customers[1].customer_id),
        engineer_id=actors["engineer"].user_id, manager_id=actors["manager"].user_id,
        **{label: auth(actor, tenant) for label, actor in actors.items()},
    )


@pytest.fixture
async def ca_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as request_session:
            yield request_session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://ca-gate") as api:
        yield await seed_case(db, api)


@pytest.fixture
async def create_ca_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        Customer, AuditProgram, AuditPlan, AuditFinding, AuditLog, CAPAEightD, EmbeddingSyncOutbox,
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
async def ca_committed_case(sessionmaker, create_ca_schema, monkeypatch):
    """Each request uses a separate connection to exercise real concurrent commits."""
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await create_ca_schema(f"cagates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://ca-committed") as api, engine.connect() as connection:
        await connection.execute(text(set_search_path_sql(schema)))
        await connection.commit()
        async with AsyncSession(bind=connection, expire_on_commit=False) as session:
            case = await seed_case(session, api)
            await session.commit()
            yield case


@pytest.fixture
async def ca_tenant_records(create_ca_schema, sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenants = []
    records = []
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://ca-tenant") as api:
            for _ in range(2):
                slug = f"cagates{uuid4().hex[:12]}"
                schema = await create_ca_schema(slug)
                async with sessionmaker() as setup:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    setup.add(tenant)
                    await setup.commit()
                    tenants.append(tenant.id)
                    await setup.execute(text(set_search_path_sql(schema)))
                    case = await seed_case(setup, api, tenant)
                    plan = await case.add_plan()
                    finding = await case.add_finding(plan, status="in_progress")
                    await setup.commit()
                    records.append((case, plan, finding))
            yield records
    finally:
        if tenants:
            async with sessionmaker() as cleanup:
                await cleanup.execute(delete(Tenant).where(Tenant.id.in_(tenants)))
                await cleanup.commit()
