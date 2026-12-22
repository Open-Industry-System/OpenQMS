"""Real account guards and isolated tenant data for the account access gates."""

from collections import defaultdict
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import database
from app.api import auth as auth_routes
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.security import hash_password
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import TenantSession, get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.login_audit_log import LoginAuditLog
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

FIXTURE_PASSWORD = "Gate-demo-Qms8!"


@pytest.fixture
def iqc_concession_payload():
    return {
        "reason": "已签发的客户让步凭证 C-001", "risk_assessment": "仅用于已确认的装配",
        "purpose": "指定客户订单", "part_revision": "B", "lot_no": "L1120", "approved_quantity": 25,
        "valid_until": (date.today() + timedelta(days=1)).isoformat(), "marking_reference": "LOT-TAG-C001",
        "customer_approval_required": True, "customer_approval_status": "approved",
        "customer_reference": "CUSTOMER-A", "customer_approval_reference": "C-001",
    }


@dataclass
class AccessCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: UUID
    other_factory_id: UUID
    line: str
    other_line_code: str
    other_factory_line: str
    inactive_line: str
    users: dict[str, User] = field(repr=False)
    headers: dict[str, dict[str, str]] = field(repr=False)
    password: str = field(repr=False)

    def __getattr__(self, attribute):
        for suffix, field_name in (("_role_key", "legacy_role"), ("_username", "username"), ("_id", "user_id")):
            name = attribute.removesuffix(suffix)
            if name != attribute and name in self.users:
                return getattr(self.users[name], field_name)
        if attribute in self.headers:
            return self.headers[attribute]
        raise AttributeError(attribute)


@lru_cache(maxsize=1)
def fixture_password_hash():
    return hash_password(FIXTURE_PASSWORD)


async def seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    suzhou = Factory(code=f"AUTH-SZ-{tag}", name="苏州工厂")
    ningbo = Factory(code=f"AUTH-NB-{tag}", name="宁波工厂")
    db.add_all([suzhou, ningbo])
    await db.flush()
    lines = [
        ProductLine(code=f"AUTH-PV-{tag}", factory_id=suzhou.id, name="泵阀线"),
        ProductLine(code=f"AUTH-C-{tag}", factory_id=suzhou.id, name="控制组件线"),
        ProductLine(code=f"AUTH-N-{tag}", factory_id=ningbo.id, name="密封件线"),
        ProductLine(code=f"AUTH-X-{tag}", factory_id=suzhou.id, name="停用产线", is_active=False),
    ]
    db.add_all(lines)
    await db.flush()
    pv, ctrl, seal, inactive = lines

    none = PermissionLevel.NONE
    view = PermissionLevel.VIEW
    edit = PermissionLevel.EDIT
    approve = PermissionLevel.APPROVE
    admin = PermissionLevel.ADMIN
    users = {}
    headers = {}
    for name, role_name, business, group, account, role_admin, factories, grants in (
        ("admin", "admin", admin, admin, admin, admin, [suzhou, ningbo], []),
        ("second_admin", "admin", admin, admin, admin, admin, [suzhou, ningbo], []),
        ("viewer", "viewer", view, none, none, none, [suzhou], [ctrl]),
        ("engineer", "engineer", edit, none, none, none, [suzhou], [pv]),
        ("manager", "manager", approve, approve, none, none, [suzhou, ningbo], [pv, seal]),
        ("other_factory", "other", edit, none, none, none, [ningbo], [seal]),
        ("no_scope", "empty", view, none, none, none, [], []),
        ("account_admin", "acct", view, none, admin, none, [suzhou], []),
        ("role_admin", "roles", view, none, none, admin, [suzhou], []),
    ):
        key = "admin" if role_name == "admin" else f"ac-{role_name}-{tag}"
        role = await db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == key))
        if role is None:
            role = RoleDefinition(
                role_key=key, name_zh=name, name_en=name,
                is_system=key == "admin", is_editable=key != "admin",
                bypass_row_level_security=key == "admin",
            )
            db.add(role)
            await db.flush()
            levels = {
                Module.GROUP: group,
                Module.USER_MGMT: account,
                Module.PERMISSION_MGMT: role_admin,
            }
            for module in (
                Module.DASHBOARD, Module.CAPA, Module.IQC, Module.SCAR, Module.SUPPLIER,
                Module.AUDIT, Module.FMEA, Module.QUALITY_GOAL, Module.MANAGEMENT_REVIEW, Module.KNOWLEDGE_GRAPH,
            ):
                levels[module] = business
            db.add_all(
                RolePermission(role_id=role.id, module=module.value, permission_level=level)
                for module, level in levels.items()
            )
        elif name == "admin":
            # The approved Admin sample is tenant-wide even if migrated seed roles vary.
            role.bypass_row_level_security = True
            permissions = {
                permission.module: permission
                for permission in (await db.scalars(
                    select(RolePermission).where(RolePermission.role_id == role.id),
                )).all()
            }
            for module in (Module.GROUP, Module.USER_MGMT, Module.PERMISSION_MGMT):
                if module.value in permissions:
                    permissions[module.value].permission_level = admin
                else:
                    db.add(RolePermission(role_id=role.id, module=module.value, permission_level=admin))
        username = f"auth-{name}" if tenant else f"auth-{name}-{tag}"
        user = User(
            username=username, display_name=name, email=f"{name}-{tag}@example.test",
            password_hash=fixture_password_hash(), legacy_role=key, role_id=role.id,
            factory_id=factories[0].id if factories else None,
        )
        db.add(user)
        await db.flush()
        await seed_employee_session(db, user)
        db.add_all(UserFactory(user_id=user.user_id, factory_id=factory.id) for factory in factories)
        db.add_all(UserProductLine(user_id=user.user_id, product_line_code=line.code) for line in grants)
        users[name] = user
        if tenant is None:
            token = employee_token({"sub": str(user.user_id)})
            headers[name] = {"Authorization": f"Bearer {token}"}
        else:
            token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
            headers[name] = {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}
    await db.flush()
    return AccessCase(
        db, api, suzhou.id, ningbo.id, pv.code, ctrl.code, seal.code, inactive.code,
        users, headers, FIXTURE_PASSWORD,
    )


@pytest.fixture
async def auth_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    monkeypatch.setattr(auth_routes, "_login_attempts", defaultdict(list))
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://auth-gates",
    ) as api:
        yield await seed_case(db, api)


@pytest.fixture
async def auth_schema(sessionmaker):
    schemas = []
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory,
        UserProductLine, AuditLog, LoginAuditLog, Supplier, IqcInspection, IqcInspectionItem, IqcInventoryEvent,
    )

    async def create(slug):
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as db:
            await db.execute(text(f'CREATE SCHEMA "{schema}"'))
            for model in models:
                table = model.__tablename__
                await db.execute(text(f'CREATE TABLE "{schema}"."{table}" (LIKE public."{table}" INCLUDING ALL)'))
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
async def auth_committed(sessionmaker, auth_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await auth_schema(f"authgate{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://auth-gates",
    ) as api:
        async for db in request_db():
            case = await seed_case(db, api)
            await db.commit()
            yield case


@pytest.fixture
async def auth_tenants(sessionmaker, auth_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenant_sessions = async_sessionmaker(
        sessionmaker.kw["bind"], class_=AsyncSession,
        sync_session_class=TenantSession, expire_on_commit=False,
    )
    monkeypatch.setattr(database, "tenant_async_session", tenant_sessions)
    tenant_ids = []
    try:
        async with AsyncExitStack() as sessions, AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://auth-gates",
        ) as api:
            cases = []
            for _ in range(2):
                slug = f"authgate{uuid4().hex[:12]}"
                schema = await auth_schema(slug)
                connection = await sessions.enter_async_context(sessionmaker.kw["bind"].connect())
                db = await sessions.enter_async_context(AsyncSession(bind=connection, expire_on_commit=False))
                tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                db.add(tenant)
                await db.commit()
                tenant_ids.append(tenant.id)
                await db.execute(text(set_search_path_sql(schema)))
                case = await seed_case(db, api, tenant)
                await db.commit()
                cases.append(case)
            yield cases
    finally:
        if tenant_ids:
            async with sessionmaker() as db:
                await db.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await db.commit()
