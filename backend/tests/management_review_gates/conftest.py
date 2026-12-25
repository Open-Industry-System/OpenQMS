"""PV-42 review fixtures with real authentication and PostgreSQL transactions."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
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
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

MEETING_DAY = date(2026, 12, 8)


@dataclass
class ReviewCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: UUID
    other_factory_id: UUID
    line: str
    other_line_code: str
    other_factory_line: str
    chair_id: UUID
    manager_id: UUID
    engineer_id: UUID
    editor_id: UUID
    viewer_id: UUID
    other_line_id: UUID
    other_factory_actor_id: UUID
    chair: dict[str, str]
    manager: dict[str, str]
    engineer: dict[str, str]
    editor: dict[str, str]
    viewer: dict[str, str]
    other_line: dict[str, str]
    other_factory: dict[str, str]

    async def add_review(self, **overrides):
        factory = overrides.get("factory_id", self.factory_id)
        defaults = {
            "doc_no": f"MR-PV42-{uuid4().hex[:10]}", "title": "PV-42 体系与来料绩效评审",
            "review_date": MEETING_DAY, "status": "draft", "report_status": "none", "factory_id": factory,
            "product_line_code": self.line if factory == self.factory_id else self.other_factory_line,
            "chair_person_id": self.chair_id, "created_by": self.manager_id, "participants": [],
            "manual_inputs": {}, "data_package": None, "generated_report": None, "attachments": [],
        }
        review = ManagementReview(**(defaults | overrides))
        self.db.add(review)
        await self.db.flush()
        return review

    async def add_output(self, review, **overrides):
        defaults = {
            "review_id": review.review_id, "factory_id": review.factory_id, "status": "pending",
            "category": "improvement_opportunity", "description": "跟进 L1120 初检和供应商整改",
            "responsible_id": self.engineer_id, "due_date": date(2026, 12, 18),
        }
        output = ReviewOutput(**(defaults | overrides))
        self.db.add(output)
        await self.db.flush()
        return output

    async def add_goal(self, **overrides):
        factory = overrides.get("factory_id", self.factory_id)
        defaults = {
            "doc_no": f"QG-MR-{uuid4().hex[:10]}", "factory_id": factory, "level": 2,
            "product_line_code": self.line if factory == self.factory_id else self.other_factory_line,
            "name": "来料批次合格率", "target_value": "≥98%", "actual_value": "96%", "unit": "%",
            "period": "月度", "owner_id": self.engineer_id, "status": "active",
            "data_source_formula": "iqc.first_pass_batches",
        }
        goal = QualityGoal(**(defaults | overrides))
        self.db.add(goal)
        await self.db.flush()
        return goal

    async def add_report(self, review, content, **overrides):
        defaults = {
            "review_id": review.review_id, "version_no": 1, "content": content, "created_by": self.manager_id,
            "finalized_by": self.chair_id, "finalized_at": datetime(2026, 12, 8, 10, tzinfo=UTC),
        }
        report = ReviewReport(**(defaults | overrides))
        self.db.add(report)
        await self.db.flush()
        return report


async def make_actor(db, name, level, lines, *, source_view):
    key = f"mr-{name}-{uuid4().hex[:8]}"
    role = RoleDefinition(role_key=key, name_zh=name, name_en=name)
    db.add(role)
    await db.flush()
    user = User(username=key, display_name=name, email=f"{key}@example.test", password_hash="fixture",
                legacy_role="viewer", role_id=role.id, factory_id=lines[0].factory_id)
    db.add(user)
    levels = {Module.MANAGEMENT_REVIEW: level, Module.DASHBOARD: PermissionLevel.VIEW}
    if source_view:
        levels |= dict.fromkeys((Module.AUDIT, Module.QUALITY_GOAL, Module.IQC, Module.CAPA), PermissionLevel.VIEW)
    db.add_all([RolePermission(role_id=role.id, module=module, permission_level=level) for module, level in levels.items()])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=lines[0].factory_id))
    db.add_all([UserProductLine(user_id=user.user_id, product_line_code=line.code) for line in lines])
    await db.flush()
    return user


def auth(user, tenant):
    if tenant is None:
        return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}
    token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    main = Factory(code=f"MR-SZ-{tag}", name="苏州工厂")
    remote = Factory(code=f"MR-WX-{tag}", name="无锡工厂")
    db.add_all([main, remote])
    await db.flush()
    primary = ProductLine(code=f"MR-P-{tag}", factory_id=main.id, name="泵阀线")
    parallel = ProductLine(code=f"MR-L-{tag}", factory_id=main.id, name="同厂其他线")
    foreign = ProductLine(code=f"MR-F-{tag}", factory_id=remote.id, name="跨厂线")
    db.add_all([primary, parallel, foreign])
    await db.flush()

    actors = {}
    for name, level, lines, source_view in (
        ("chair", PermissionLevel.APPROVE, [primary], True),
        ("manager", PermissionLevel.APPROVE, [primary, parallel], True),
        ("editor", PermissionLevel.EDIT, [primary], True),
        ("engineer", PermissionLevel.VIEW, [primary], True),
        ("viewer", PermissionLevel.VIEW, [primary], False),
        ("other_line", PermissionLevel.APPROVE, [parallel], True),
        ("other_factory", PermissionLevel.APPROVE, [foreign], True),
    ):
        actors[name] = await make_actor(db, name, level, lines, source_view=source_view)
    user_ids = {f"{name}_id": user.user_id for name, user in actors.items() if name != "other_factory"}
    return ReviewCase(
        db, api, main.id, remote.id, primary.code, parallel.code, foreign.code,
        other_factory_actor_id=actors["other_factory"].user_id, **user_ids,
        **{name: auth(user, tenant) for name, user in actors.items()},
    )


@pytest.fixture
async def mr(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://mr-gates") as api:
        yield await seed_case(db, api)


@pytest.fixture
async def mr_schema(sessionmaker):
    schemas = []
    test_models = (Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
                   ManagementReview, ReviewOutput, ReviewReport, QualityGoal, AuditLog)

    async def create(slug):
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as db:
            await db.execute(text(f'CREATE SCHEMA "{schema}"'))
            for model in test_models:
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
async def mr_committed(sessionmaker, mr_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await mr_schema(f"mrgates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://mr-gates") as api:
        async for db in request_db():
            case = await seed_case(db, api)
            await db.commit()
            yield case


@pytest.fixture
async def mr_tenants(sessionmaker, mr_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenant_ids = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://mr-gates") as api:
            samples = []
            for _ in range(2):
                slug = f"mrgates{uuid4().hex[:12]}"
                schema = await mr_schema(slug)
                async with sessionmaker() as db:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    db.add(tenant)
                    await db.commit()
                    tenant_ids.append(tenant.id)
                    await db.execute(text(set_search_path_sql(schema)))
                    case = await seed_case(db, api, tenant)
                    review = await case.add_review(status="in_review")
                    await case.add_output(review)
                    await db.commit()
                    samples.append((case, review))
            yield samples
    finally:
        if tenant_ids:
            async with sessionmaker() as db:
                await db.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await db.commit()
