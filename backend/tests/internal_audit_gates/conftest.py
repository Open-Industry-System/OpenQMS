"""PV-42 internal audit fixtures using PostgreSQL and authenticated requests."""

from dataclasses import dataclass
from datetime import date, timedelta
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
from app.models.audit_program import AuditChecklistTemplate, AuditProgram, AuditProgramTargetFactory
from app.models.capa import CAPAEightD
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

AUDIT_DAY = date(2026, 11, 30)
SCOPE = "PV-42 B / OP20 换模首件与放行"
CRITERIA = "CP-PV42 V2 / WI-OP20 V2"


@dataclass
class InternalAuditCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: str
    other_factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_line_code: str
    engineer_id: UUID
    manager_id: UUID
    second_manager_id: UUID
    rectifier_id: UUID
    viewer_id: UUID
    other_line_id: UUID
    other_factory_actor_id: UUID
    engineer: dict[str, str]
    manager: dict[str, str]
    second_manager: dict[str, str]
    rectifier: dict[str, str]
    viewer: dict[str, str]
    other_line: dict[str, str]
    other_factory: dict[str, str]

    async def add_program(self, **overrides):
        defaults = {
            "program_no": f"AP-PV42-{uuid4().hex[:10]}", "program_year": 2026, "audit_type": "process",
            "scope": SCOPE, "criteria": CRITERIA, "status": "active", "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "created_by": self.manager_id,
        }
        program = AuditProgram(**(defaults | overrides))
        self.db.add(program)
        await self.db.flush()
        return program

    async def add_plan(self, program=None, **overrides):
        if program is None:
            program = await self.add_program(**{
                key: overrides[key] for key in ("factory_id", "product_line_code") if key in overrides
            })
        status = overrides.get("status", "in_progress")
        defaults = {
            "plan_no": f"IA-PV42-{uuid4().hex[:10]}", "program_id": program.program_id,
            "factory_id": program.factory_id, "product_line_code": program.product_line_code,
            "audit_category": "internal", "audit_scope": SCOPE, "audit_criteria": CRITERIA, "status": status,
            "planned_date": AUDIT_DAY, "actual_date": AUDIT_DAY if status in {"in_progress", "completed"} else None,
            "lead_auditor": self.engineer_id, "created_by": self.engineer_id,
        }
        plan = AuditPlan(**(defaults | overrides))
        self.db.add(plan)
        await self.db.flush()
        return plan

    async def add_finding(self, plan, **overrides):
        defaults = {
            "audit_id": plan.audit_id, "factory_id": plan.factory_id, "clause_ref": "CP-PV42 V2 OP20",
            "finding_type": "major_nc", "description": "IA-F01 夜班 5 次换模中 2 次缺首件记录",
            "status": "in_progress", "due_date": date(2026, 12, 5), "created_by": self.engineer_id,
        }
        finding = AuditFinding(**(defaults | overrides))
        self.db.add(finding)
        await self.db.flush()
        return finding

    async def add_capa(self, **overrides):
        defaults = {
            "document_no": f"8D-IA-{uuid4().hex[:10]}", "factory_id": UUID(self.factory_id),
            "product_line_code": self.product_line_code, "title": "PV-42 夜班换模首件检查",
            "d2_description": "夜班首件记录缺失，部分产品提前放行", "severity": "serious",
            "status": "D3_INTERIM", "created_by": self.rectifier_id,
        }
        capa = CAPAEightD(**(defaults | overrides))
        self.db.add(capa)
        await self.db.flush()
        return capa


async def make_actor(db, label, level, line, auditor_info):
    key = f"ia-{label}-{uuid4().hex[:7]}"
    role = RoleDefinition(role_key=key, name_zh=label, name_en=label)
    db.add(role)
    await db.flush()
    actor = User(
        username=key, display_name=label, email=f"{key}@example.test", password_hash="fixture",
        role_id=role.id, legacy_role="viewer", factory_id=line.factory_id, auditor_info=auditor_info,
    )
    db.add(actor)
    levels = {
        Module.AUDIT: level, Module.MANAGEMENT_REVIEW: level,
        Module.CAPA: min(level, PermissionLevel.EDIT), Module.DASHBOARD: PermissionLevel.VIEW,
    }
    db.add_all([RolePermission(role_id=role.id, module=module, permission_level=access) for module, access in levels.items()])
    await db.flush()
    await seed_employee_session(db, actor)
    db.add_all([
        UserFactory(user_id=actor.user_id, factory_id=line.factory_id),
        UserProductLine(user_id=actor.user_id, product_line_code=line.code),
    ])
    await db.flush()
    return actor


def headers_for(actor, tenant):
    if tenant is None:
        return {"Authorization": f"Bearer {employee_token({'sub': str(actor.user_id)})}"}
    token = tenant_employee_token(str(actor.user_id), str(tenant.id), str(actor.role_id))
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"IA-SZ-{tag}", name="苏州工厂")
    outside = Factory(code=f"IA-WX-{tag}", name="无锡工厂")
    db.add_all([factory, outside])
    await db.flush()
    primary = ProductLine(code=f"IA-P-{tag}", name="泵阀线", factory_id=factory.id)
    parallel = ProductLine(code=f"IA-L-{tag}", name="同厂其他产品线", factory_id=factory.id)
    remote = ProductLine(code=f"IA-F-{tag}", name="跨厂产品线", factory_id=outside.id)
    db.add_all([primary, parallel, remote])
    await db.flush()
    qualifications = {
        "is_auditor": True, "qualifications": ["process"],
        "last_qualification_date": (date.today() - timedelta(days=20)).isoformat(), "annual_audit_count": 2,
    }
    actors = {}
    for name, level, line, details in (
        ("engineer", PermissionLevel.EDIT, primary, qualifications),
        ("manager", PermissionLevel.APPROVE, primary, qualifications | {"qualifications": ["system", "process", "product"]}),
        ("second_manager", PermissionLevel.APPROVE, primary, qualifications),
        ("rectifier", PermissionLevel.EDIT, primary, qualifications | {"responsible_processes": ["OP20"]}),
        ("viewer", PermissionLevel.VIEW, primary, None),
        ("other_line", PermissionLevel.APPROVE, parallel, qualifications),
        ("other_factory", PermissionLevel.APPROVE, remote, qualifications),
    ):
        actors[name] = await make_actor(db, name, level, line, details)
    return InternalAuditCase(
        db=db, api=api, factory_id=str(factory.id), other_factory_id=str(outside.id),
        product_line_code=primary.code, other_line_code=parallel.code, other_factory_line_code=remote.code,
        engineer_id=actors["engineer"].user_id, manager_id=actors["manager"].user_id,
        second_manager_id=actors["second_manager"].user_id, rectifier_id=actors["rectifier"].user_id,
        viewer_id=actors["viewer"].user_id, other_line_id=actors["other_line"].user_id,
        other_factory_actor_id=actors["other_factory"].user_id,
        **{name: headers_for(actor, tenant) for name, actor in actors.items()},
    )


@pytest.fixture
async def ia_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://ia-gate") as client:
        yield await seed_case(db, client)


@pytest.fixture
async def create_ia_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        AuditProgram, AuditPlan, AuditFinding, AuditChecklistTemplate, AuditProgramTargetFactory,
        AuditLog, CAPAEightD, EmbeddingSyncOutbox,
    )

    async def create(slug):
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as session:
            await session.execute(text(f'CREATE SCHEMA "{schema}"'))
            for model in models:
                table = model.__tablename__
                await session.execute(text(f'CREATE TABLE "{schema}"."{table}" (LIKE public."{table}" INCLUDING ALL)'))
            await session.commit()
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
async def ia_committed_case(sessionmaker, create_ia_schema, monkeypatch):
    """Use a separate database connection and real commits for each competing request."""
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await create_ia_schema(f"iagates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://ia-committed") as client, engine.connect() as connection:
        await connection.execute(text(set_search_path_sql(schema)))
        await connection.commit()
        async with AsyncSession(bind=connection, expire_on_commit=False) as session:
            case = await seed_case(session, client)
            await session.commit()
            yield case


@pytest.fixture
async def ia_tenants(sessionmaker, create_ia_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenant_ids = []
    samples = []
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://ia-tenant") as client:
            for _ in range(2):
                slug = f"iagates{uuid4().hex[:12]}"
                schema = await create_ia_schema(slug)
                async with sessionmaker() as setup:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    setup.add(tenant)
                    await setup.commit()
                    tenant_ids.append(tenant.id)
                    await setup.execute(text(set_search_path_sql(schema)))
                    case = await seed_case(setup, client, tenant)
                    plan = await case.add_plan()
                    finding = await case.add_finding(plan)
                    await setup.commit()
                    samples.append((case, plan, finding))
            yield samples
    finally:
        if tenant_ids:
            async with sessionmaker() as cleanup:
                await cleanup.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await cleanup.commit()
