"""Real authentication and isolated PostgreSQL for the PV-42 goal scenarios."""

from dataclasses import dataclass
from datetime import UTC, datetime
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
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


@dataclass
class GoalCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: UUID
    other_factory_id: UUID
    line: str
    other_line_code: str
    other_factory_line: str
    manager_id: UUID
    second_manager_id: UUID
    engineer_id: UUID
    viewer_id: UUID
    other_line_id: UUID
    other_factory_id_user: UUID
    no_module_id: UUID
    manager: dict[str, str]
    second_manager: dict[str, str]
    engineer: dict[str, str]
    viewer: dict[str, str]
    other_line: dict[str, str]
    other_factory: dict[str, str]
    no_module: dict[str, str]

    async def add_goal(self, **overrides):
        level = overrides.get("level", 2)
        factory = overrides.get("factory_id", self.factory_id)
        line = overrides.get("product_line_code", self.line if factory == self.factory_id else self.other_factory_line)
        if level > 1 and "parent_id" not in overrides:
            parent = await self.add_goal(level=level - 1, factory_id=factory, product_line_code=None if level == 2 else line)
            overrides["parent_id"] = parent.goal_id
        defaults = {
            "doc_no": f"QG-PV42-{uuid4().hex[:10]}", "level": level, "factory_id": factory,
            "product_line_code": None if level == 1 else line, "name": "来料批次合格率",
            "target_value": "≥98%", "unit": "%", "period": "月度", "status": "active",
            "owner_id": self.engineer_id, "data_source_formula": "iqc.first_pass_batches",
        }
        if overrides.get("status", defaults["status"]) in {"active", "archived"}:
            defaults.update(approved_by=self.manager_id, approved_at=datetime(2026, 10, 1, 8, tzinfo=UTC))
        goal = QualityGoal(**(defaults | overrides))
        self.db.add(goal)
        await self.db.flush()
        return goal


async def make_actor(db, label, level, lines, *, iqc=False):
    key = f"qg-{label}-{uuid4().hex[:8]}"
    role = RoleDefinition(role_key=key, name_zh=label, name_en=label)
    db.add(role)
    await db.flush()
    actor = User(username=key, display_name=label, email=f"{key}@example.test", password_hash="fixture",
                 legacy_role="viewer", role_id=role.id, factory_id=lines[0].factory_id)
    db.add(actor)
    levels = {Module.QUALITY_GOAL: level, Module.MANAGEMENT_REVIEW: level, Module.DASHBOARD: PermissionLevel.VIEW}
    if iqc:
        levels[Module.IQC] = PermissionLevel.VIEW
    db.add_all([RolePermission(role_id=role.id, module=module, permission_level=access) for module, access in levels.items()])
    await db.flush()
    await seed_employee_session(db, actor)
    db.add(UserFactory(user_id=actor.user_id, factory_id=lines[0].factory_id))
    db.add_all([UserProductLine(user_id=actor.user_id, product_line_code=line.code) for line in lines])
    await db.flush()
    return actor


def auth(actor, tenant):
    if tenant is None:
        return {"Authorization": f"Bearer {employee_token({'sub': str(actor.user_id)})}"}
    token = tenant_employee_token(str(actor.user_id), str(tenant.id), str(actor.role_id))
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    primary_factory = Factory(code=f"QG-SZ-{tag}", name="苏州工厂")
    remote_factory = Factory(code=f"QG-WX-{tag}", name="无锡工厂")
    db.add_all([primary_factory, remote_factory])
    await db.flush()
    primary = ProductLine(code=f"QG-P-{tag}", name="泵阀线", factory_id=primary_factory.id)
    parallel = ProductLine(code=f"QG-L-{tag}", name="同厂其他线", factory_id=primary_factory.id)
    remote = ProductLine(code=f"QG-F-{tag}", name="跨厂线", factory_id=remote_factory.id)
    db.add_all([primary, parallel, remote])
    await db.flush()
    actors = {}
    for role, level, lines, iqc in (
        ("manager", PermissionLevel.APPROVE, [primary, parallel], True),
        ("second_manager", PermissionLevel.APPROVE, [primary], True),
        ("engineer", PermissionLevel.EDIT, [primary], True),
        ("viewer", PermissionLevel.VIEW, [primary], False),
        ("other_line", PermissionLevel.APPROVE, [parallel], True),
        ("other_factory", PermissionLevel.APPROVE, [remote], True),
        ("no_module", PermissionLevel.NONE, [primary], False),
    ):
        actors[role] = await make_actor(db, role, level, lines, iqc=iqc)
    actor_ids = {f"{key}_id": actor.user_id for key, actor in actors.items() if key != "other_factory"}
    return GoalCase(
        db, api, primary_factory.id, remote_factory.id, primary.code, parallel.code, remote.code,
        other_factory_id_user=actors["other_factory"].user_id, **actor_ids,
        **{role: auth(actor, tenant) for role, actor in actors.items()},
    )


@pytest.fixture
async def qg(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://qg-gates") as api:
        yield await seed_case(db, api)


@pytest.fixture
async def qg_schema(sessionmaker):
    schemas = []
    models = Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine, QualityGoal, AuditLog

    async def create(slug):
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as db:
            await db.execute(text(f'CREATE SCHEMA "{schema}"'))
            for model in models:
                name = model.__tablename__
                await db.execute(text(f'CREATE TABLE "{schema}"."{name}" (LIKE public."{name}" INCLUDING ALL)'))
            await db.commit()
        schemas.append(schema)
        return schema

    try:
        yield create
    finally:
        async with sessionmaker() as db:
            for schema in schemas:
                await db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await db.commit()


@pytest.fixture
async def qg_committed(sessionmaker, qg_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await qg_schema(f"qggates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://qg-gates") as api:
        async for db in request_db():
            case = await seed_case(db, api)
            await db.commit()
            yield case


@pytest.fixture
async def qg_tenants(sessionmaker, qg_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenant_ids = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://qg-gates") as api:
            samples = []
            for _ in range(2):
                slug = f"qggates{uuid4().hex[:12]}"
                schema = await qg_schema(slug)
                async with sessionmaker() as db:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    db.add(tenant)
                    await db.commit()
                    tenant_ids.append(tenant.id)
                    await db.execute(text(set_search_path_sql(schema)))
                    case = await seed_case(db, api, tenant)
                    goal = await case.add_goal()
                    await db.commit()
                    samples.append((case, goal))
            yield samples
    finally:
        if tenant_ids:
            async with sessionmaker() as db:
                await db.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await db.commit()
