"""PV-42 acceptance fixtures with real roles, product lines and PostgreSQL requests."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_utils import slug_to_schema_name
from app.database import TenantSession, _business_binding, get_db
from app.main import app
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.customer_quality import Customer
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.models.tenant import Tenant
from app.models.user import User
from app.services import capa_lateral_diffusion_service
from app.services.agent import provider_adapter
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token


@dataclass
class EightDCase:
    db: AsyncSession
    api: AsyncClient
    factory_id: str
    other_factory_id: str
    product_line_code: str
    other_line_code: str
    other_factory_line_code: str
    customer_id: str
    other_customer_id: str
    supplier_id: str
    engineer_id: UUID
    manager_id: UUID
    second_manager_id: UUID
    viewer_id: UUID
    engineer: dict[str, str]
    manager: dict[str, str]
    second_manager: dict[str, str]
    viewer: dict[str, str]
    other_line: dict[str, str]
    other_factory: dict[str, str]
    committed: bool = False

    async def add_report(self, **overrides):
        fields = {
            "document_no": f"8D-PV42-{uuid4().hex[:10]}", "title": "PV-42 密封圈外径超差",
            "factory_id": UUID(self.factory_id), "product_line_code": self.product_line_code,
            "created_by": self.engineer_id, "severity": "serious", "status": "D1_TEAM",
            "due_date": date(2026, 11, 25),
        }
        report = CAPAEightD(**(fields | overrides))
        self.db.add(report)
        await self.db.flush()
        return report


    async def add_verified_cause(self, report):
        self.db.add(CapaRootCauseVerification(
            capa_id=report.report_id, factory_id=report.factory_id,
            root_cause_text=report.d4_root_cause, method="observation", result="现场复验确认",
            is_verified=True, conclusion="passed", evidence_attachments=[],
            verified_by=self.engineer_id, verified_at=datetime.now(UTC),
        ))
        await self.db.flush()

    async def outcome_expectation(self, report, headers=None):
        if self.committed:
            response = await self.api.get(
                f"/api/capa/{report.report_id}/outcome-review", headers=headers or self.manager,
            )
            assert response.is_success, f"HTTP {response.status_code}: {response.text}"
            review = response.json()
            assert review["binding_status"] == "pending" and review["review_round_id"]
            return {
                "expected_outcome_revision": review["revision"],
                "expected_review_round_id": review["review_round_id"],
            }
        # The savepoint fixture cannot be observed by the API's independent read transaction.
        from tests.capa.outcome_review_support import review_expectation

        await self.db.refresh(report)
        return await review_expectation(self.db, report)


async def _add_actor(db, name, level, line):
    role_key = f"8d-{name}-{uuid4().hex[:8]}"
    role = RoleDefinition(role_key=role_key, name_en=name, name_zh=name)
    db.add(role)
    await db.flush()
    user = User(
        username=role_key, password_hash="fixture", display_name=name, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id, email=f"{role_key}@example.test",
    )
    db.add(user)
    db.add_all([
        RolePermission(role_id=role.id, module=module, permission_level=access)
        for module, access in {
            Module.CAPA: level, Module.SCAR: min(level, PermissionLevel.EDIT),
            Module.SUPPLIER_RISK: min(level, PermissionLevel.EDIT),
            Module.FMEA: min(level, PermissionLevel.EDIT), Module.PLANNING: min(level, PermissionLevel.EDIT),
            Module.IQC: PermissionLevel.VIEW, Module.AUDIT: min(level, PermissionLevel.EDIT),
            Module.CUSTOMER_QUALITY: min(level, PermissionLevel.EDIT), Module.SUPPLIER: PermissionLevel.VIEW,
            Module.CUSTOMER_AUDIT: min(level, PermissionLevel.EDIT),
            Module.DASHBOARD: PermissionLevel.VIEW,
        }.items()
    ])
    await db.flush()
    await seed_employee_session(db, user)
    db.add_all([
        UserFactory(user_id=user.user_id, factory_id=line.factory_id),
        UserProductLine(user_id=user.user_id, product_line_code=line.code),
    ])
    await db.flush()
    return user


def _auth(user, tenant):
    if tenant is None:
        return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}
    token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant.slug}


async def _seed_case(db, api, tenant=None):
    tag = uuid4().hex[:8]
    factory = Factory(code=f"8D-SZ-{tag}", name="苏州工厂")
    remote = Factory(code=f"8D-WX-{tag}", name="无锡工厂")
    db.add_all([factory, remote])
    await db.flush()
    line = ProductLine(code=f"8D-P-{tag}", name="泵阀线", factory_id=factory.id)
    other_line = ProductLine(code=f"8D-L-{tag}", name="同厂其他产品线", factory_id=factory.id)
    remote_line = ProductLine(code=f"8D-F-{tag}", name="其他工厂产品线", factory_id=remote.id)
    db.add_all([line, other_line, remote_line])
    await db.flush()
    actors = {}
    for name, level, actor_line in (
        ("engineer", PermissionLevel.EDIT, line), ("manager", PermissionLevel.APPROVE, line),
        ("second_manager", PermissionLevel.APPROVE, line), ("viewer", PermissionLevel.VIEW, line),
        ("other_line", PermissionLevel.APPROVE, other_line), ("other_factory", PermissionLevel.APPROVE, remote_line),
    ):
        actors[name] = await _add_actor(db, name, level, actor_line)

    engineer_id = actors["engineer"].user_id
    customers = [
        Customer(customer_code=f"8D-{key}-{tag}", name=f"客户 {key}", factory_id=factory.id, created_by=engineer_id)
        for key in ("A", "B")
    ]
    supplier = Supplier(
        supplier_no=f"8D-SUP-{tag}", name="密封圈供应商 A", short_name="密封圈 A", status="approved",
        factory_id=factory.id, product_scope=line.code, address="苏州制造点", created_by=engineer_id,
    )
    db.add_all([*customers, supplier])
    await db.flush()
    return EightDCase(
        db=db, api=api, factory_id=str(factory.id), other_factory_id=str(remote.id),
        product_line_code=line.code, other_line_code=other_line.code, other_factory_line_code=remote_line.code,
        customer_id=str(customers[0].customer_id), other_customer_id=str(customers[1].customer_id),
        supplier_id=str(supplier.supplier_id), engineer_id=engineer_id, manager_id=actors["manager"].user_id,
        second_manager_id=actors["second_manager"].user_id, viewer_id=actors["viewer"].user_id,
        committed=tenant is not None,
        **{name: _auth(user, tenant) for name, user in actors.items()},
    )


@pytest.fixture(autouse=True)
def no_external_model(monkeypatch):
    async def unavailable(db):
        raise provider_adapter.ProviderNotConfiguredError("isolated 8D acceptance fixture")

    monkeypatch.setattr(provider_adapter, "build_client", unavailable)
    monkeypatch.setattr(capa_lateral_diffusion_service, "build_client", unavailable)


@pytest.fixture
async def eightd_case(db, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as request_session:
            yield request_session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://8d-gate") as api:
        yield await _seed_case(db, api)


@pytest.fixture
async def create_eightd_tenant(sessionmaker, monkeypatch):
    """Register isolated tenants and run real business sessions on every connection."""
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    tenant_sessions = async_sessionmaker(
        sessionmaker.kw["bind"], class_=AsyncSession,
        sync_session_class=TenantSession, expire_on_commit=False,
    )
    monkeypatch.setattr(database, "tenant_async_session", tenant_sessions)
    tenants = []

    async def create():
        slug = f"eightd{uuid4().hex[:12]}"
        schema = slug_to_schema_name(slug)
        async with sessionmaker() as setup:
            await setup.execute(text(f'CREATE SCHEMA "{schema}"'))
            for table in database.TenantBase.metadata.tables:
                await setup.execute(text(f'CREATE TABLE "{schema}"."{table}" (LIKE public."{table}" INCLUDING ALL)'))
            tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
            setup.add(tenant)
            await setup.commit()
        tenants.append(tenant)
        return tenant_sessions(binding=_business_binding(tenant)), tenant

    try:
        yield create
    finally:
        if tenants:
            async with sessionmaker() as cleanup:
                for tenant in tenants:
                    await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
                    await cleanup.execute(text(f'DROP SCHEMA "{tenant.schema_name}" CASCADE'))
                await cleanup.commit()


@pytest.fixture
async def eightd_committed_case(create_eightd_tenant):
    """Give concurrent decisions independently committed review and write requests."""
    session, tenant = await create_eightd_tenant()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://8d-committed") as api, session:
        case = await _seed_case(session, api, tenant)
        await session.commit()
        yield case


@pytest.fixture
async def eightd_tenants(create_eightd_tenant):
    pairs = []
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://8d-tenant") as api:
        for _ in range(2):
            session, tenant = await create_eightd_tenant()
            async with session:
                case = await _seed_case(session, api, tenant)
                report = await case.add_report()
                await session.commit()
                pairs.append((case, report))
        yield pairs
