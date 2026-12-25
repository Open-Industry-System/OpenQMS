"""Suzhou/Ningbo workbench fixtures with real authentication and database isolation."""

from dataclasses import dataclass, field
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
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.capa import CAPAEightD
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import InspectionCharacteristic, SPCAlarm
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


@dataclass
class WorkbenchCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: UUID
    other_factory_id: UUID
    line: str
    other_line_code: str
    other_factory_line: str
    viewer_id: UUID
    engineer_id: UUID
    manager_id: UUID
    admin_id: UUID
    outsider_id: UUID
    single_factory_manager_id: UUID
    viewer: dict[str, str] = field(repr=False)
    engineer: dict[str, str] = field(repr=False)
    manager: dict[str, str] = field(repr=False)
    admin: dict[str, str] = field(repr=False)
    outsider: dict[str, str] = field(repr=False)
    single_factory_manager: dict[str, str] = field(repr=False)

    async def add_capa(self, **overrides):
        factory = overrides.get("factory_id", self.factory_id)
        defaults = {
            "factory_id": factory, "product_line_code": self.line if factory == self.factory_id else self.other_factory_line,
            "document_no": f"8D-WB-{uuid4().hex[:10]}", "title": "PV-42 密封圈装配后泄漏", "status": "D4_ROOT_CAUSE",
            "severity": "serious", "created_by": self.engineer_id, "d2_description": "核对 L1120 来料尺寸",
            "created_at": datetime(2026, 11, 20, 8, tzinfo=UTC), "updated_at": datetime(2026, 11, 21, 8, tzinfo=UTC),
        }
        record = CAPAEightD(**(defaults | overrides))
        self.db.add(record)
        await self.db.flush()
        return record


async def make_actor(db, name, legacy_role, group_level, level, factories, lines):
    key = f"wb-{name[:16]}-{uuid4().hex[:8]}"
    role = RoleDefinition(role_key=key, name_zh=name, name_en=name)
    db.add(role)
    await db.flush()
    user = User(username=key, display_name=name, email=f"{key}@example.test", password_hash="fixture",
                legacy_role=legacy_role, role_id=role.id, factory_id=factories[0].id)
    db.add(user)
    levels = dict.fromkeys((Module.DASHBOARD, Module.CAPA, Module.IQC, Module.SCAR, Module.SUPPLIER,
                            Module.AUDIT, Module.QUALITY_GOAL, Module.MANAGEMENT_REVIEW), level)
    levels[Module.GROUP] = group_level
    db.add_all([RolePermission(role_id=role.id, module=module, permission_level=permission) for module, permission in levels.items()])
    await db.flush()
    await seed_employee_session(db, user)
    db.add_all([UserFactory(user_id=user.user_id, factory_id=factory.id) for factory in factories])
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
    suzhou = Factory(code=f"WB-SZ-{tag}", name="苏州工厂")
    ningbo = Factory(code=f"WB-NB-{tag}", name="宁波工厂")
    db.add_all([suzhou, ningbo])
    await db.flush()
    pv = ProductLine(code=f"WB-P-{tag}", factory_id=suzhou.id, name="泵阀产品线")
    ctrl = ProductLine(code=f"WB-C-{tag}", factory_id=suzhou.id, name="控制组件产品线")
    seal = ProductLine(code=f"WB-N-{tag}", factory_id=ningbo.id, name="密封件产品线")
    db.add_all([pv, ctrl, seal])
    await db.flush()
    none, view, edit, approve, admin = (PermissionLevel.NONE, PermissionLevel.VIEW, PermissionLevel.EDIT,
                                        PermissionLevel.APPROVE, PermissionLevel.ADMIN)
    actors = {}
    for name, role, group, level, factories, lines in (
        ("viewer", "viewer", none, view, [suzhou], [ctrl]),
        ("engineer", "engineer", none, edit, [suzhou], [pv]),
        ("manager", "manager", approve, approve, [suzhou, ningbo], [pv, seal]),
        ("admin", "admin", admin, admin, [suzhou, ningbo], [pv, ctrl, seal]),
        ("outsider", "engineer", none, edit, [ningbo], [seal]),
        ("single_factory_manager", "manager", approve, approve, [suzhou], [pv]),
    ):
        actors[name] = await make_actor(db, name, role, group, level, factories, lines)
    return WorkbenchCase(
        db, api, suzhou.id, ningbo.id, pv.code, ctrl.code, seal.code,
        **{f"{name}_id": user.user_id for name, user in actors.items()},
        **{name: auth(user, tenant) for name, user in actors.items()},
    )


@pytest.fixture
async def wb(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint") as request_session:
            yield request_session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://wb-gates") as api:
        yield await seed_case(db, api)


@pytest.fixture
async def wb_schema(sessionmaker):
    schemas = []
    models = (Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
              CAPAEightD, IqcInspection, IqcInspectionItem, IqcInventoryEvent, Supplier, SupplierSCAR,
              ManagementReview, ReviewOutput, AuditLog, EmbeddingSyncOutbox,
              FMEADocument, InspectionCharacteristic, SPCAlarm, SupplierRiskAlert, AuditPlan, AuditFinding)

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
async def wb_committed(sessionmaker, wb_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    schema = await wb_schema(f"wbgates{uuid4().hex[:12]}")
    engine = sessionmaker.kw["bind"]

    async def request_db():
        async with engine.connect() as connection:
            await connection.execute(text(set_search_path_sql(schema)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://wb-gates") as api:
        async for db in request_db():
            case = await seed_case(db, api)
            await db.commit()
            yield case


@pytest.fixture
async def wb_tenants(sessionmaker, wb_schema, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenant_ids = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://wb-gates") as api:
            samples = []
            for _ in range(2):
                slug = f"wbgates{uuid4().hex[:12]}"
                schema = await wb_schema(slug)
                async with sessionmaker() as db:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    db.add(tenant)
                    await db.commit()
                    tenant_ids.append(tenant.id)
                    await db.execute(text(set_search_path_sql(schema)))
                    case = await seed_case(db, api, tenant)
                    await case.add_capa()
                    await db.commit()
                    samples.append(case)
            yield samples
    finally:
        if tenant_ids:
            async with sessionmaker() as db:
                await db.execute(delete(Tenant).where(Tenant.id.in_(tenant_ids)))
                await db.commit()
