"""SR-16 through distinct PostgreSQL schemas and independently committed requests."""

import asyncio
from datetime import date
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.models.supplier_risk import SupplierRiskAlert
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import tenant_employee_token

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def scope_sql(tenant):
    return text(set_search_path_sql(tenant.schema_name).replace("SET ", "SET LOCAL ", 1))


@pytest.fixture
async def review_tenants(sessionmaker, monkeypatch, scoped_actor):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        Supplier, SupplierRiskAlert, AuditLog,
    )
    tenants = []
    seed_rows = []
    factory_id = uuid4()
    try:
        async with sessionmaker() as setup:
            for suffix in ("a", "b"):
                slug = f"riskgate{suffix}{uuid4().hex[:7]}"
                tenant = Tenant(slug=slug, schema_name=slug_to_schema_name(slug), subdomain=slug, name=slug, status="active")
                tenants.append(tenant)
                setup.add(tenant)
                await setup.flush()
                await setup.execute(text(f'CREATE SCHEMA "{tenant.schema_name}"'))
                for model in models:
                    table = model.__tablename__
                    await setup.execute(text(
                        f'CREATE TABLE "{tenant.schema_name}"."{table}" (LIKE public."{table}" INCLUDING ALL)'
                    ))
                await setup.execute(scope_sql(tenant))
                setup.add(Factory(id=factory_id, code="SR-PV42", name="苏州接收工厂"))
                line = ProductLine(factory_id=factory_id, code="SR-PV42", name="泵阀线")
                setup.add(line)
                await setup.flush()
                actor = await scoped_actor(setup, f"reviewer-{suffix}", PermissionLevel.APPROVE, line)
                second = await scoped_actor(setup, f"second-{suffix}", PermissionLevel.APPROVE, line)
                supplier = Supplier(
                    supplier_no=f"SR-PV42-{suffix.upper()}", name="密封圈供应商 A", short_name=f"PV42-{suffix}",
                    status="approved", factory_id=factory_id, product_scope=line.code, created_by=actor.user_id,
                )
                setup.add(supplier)
                await setup.flush()
                alert = SupplierRiskAlert(
                    supplier_id=supplier.supplier_id, factory_id=factory_id, product_line_code=line.code,
                    risk_level="high", risk_score=75, quality_score=100, delivery_score=70, compliance_score=20,
                    rule_results=[{"rule_id": "R01", "triggered": True}], alert_type="initial",
                    status="acknowledged", handled_by=actor.user_id, snapshot_date=date(2026, 10, 31),
                )
                setup.add(alert)
                await setup.flush()
                seed_rows.append((tenant, actor, second, alert.alert_id))
                await setup.execute(text("SET LOCAL search_path TO public"))
            await setup.commit()
        yield seed_rows
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


def tenant_auth(tenant, actor, requested=None):
    token = tenant_employee_token(str(actor.user_id), str(tenant.id), str(actor.role_id))
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": (requested or tenant).slug}


async def test_sr16_tenant_boundary_preserves_alerts_and_aggregate(review_tenants):
    (tenant_a, reviewer_a, _, alert_a), (tenant_b, reviewer_b, _, alert_b) = review_tenants
    list_path = "/api/supplier-risk/alerts"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://risk-tenant") as api:
        for tenant, reviewer, alert_id in ((tenant_a, reviewer_a, alert_a), (tenant_b, reviewer_b, alert_b)):
            headers = tenant_auth(tenant, reviewer)
            found = await api.get(list_path, headers=headers)
            assert found.is_success, (found.status_code, found.text)
            assert found.json()["total"] == 1
            assert [item["alert_id"] for item in found.json()["items"]] == [str(alert_id)]
            dashboard = await api.get("/api/supplier-risk/dashboard", headers=headers)
            assert dashboard.is_success and dashboard.json()["high_risk_count"] == 1, dashboard.text
        forbidden = await api.get(f"{list_path}/{alert_a}", headers=tenant_auth(tenant_b, reviewer_b))
        assert forbidden.status_code in {403, 404}, forbidden.text
        spoof = await api.get(list_path, headers=tenant_auth(tenant_a, reviewer_a, requested=tenant_b))
        assert spoof.status_code == 403, spoof.text
        rejected = await api.post(
            f"{list_path}/{alert_a}/handle", headers=tenant_auth(tenant_b, reviewer_b), json={"action": "close"},
        )
        assert rejected.status_code in {403, 404}, rejected.text
        original = await api.get(f"{list_path}/{alert_a}", headers=tenant_auth(tenant_a, reviewer_a))
        assert original.is_success and original.json()["status"] == "acknowledged", original.text


async def test_sr16_concurrent_review_records_one_effective_closure_and_audit(review_tenants, sessionmaker, monkeypatch):
    tenant, reviewer, second, alert_id = review_tenants[0]
    path = f"/api/supplier-risk/alerts/{alert_id}/handle"
    evidence = {
        "action": "close", "note": "三批复验合格，受影响批次已处置，后续加严检验正常",
        "closure_evidence": {
            "containment": "隔离同批在途及库存",
            "affected_lots": ["PV42-20261031"],
            "verification": "IQC-PV42-RECHECK，三批复验合格",
            "follow_up": "下月复查来料 PPM",
        },
    }

    async def independent_session():
        # Keep the tenant search path on its own connection across commit and refresh.
        async with sessionmaker.kw["bind"].connect() as connection:
            await connection.execute(text(set_search_path_sql(tenant.schema_name)))
            await connection.commit()
            async with AsyncSession(bind=connection, expire_on_commit=False) as transaction:
                yield transaction

    monkeypatch.setitem(app.dependency_overrides, get_db, independent_session)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://risk-tenant") as api:
        responses = await asyncio.gather(*(
            api.post(path, headers=tenant_auth(tenant, actor), json=evidence)
            for actor in (reviewer, second)
        ))
    succeeded = [response for response in responses if response.is_success]
    rejected = [response for response in responses if response.status_code in {400, 409, 412}]
    assert (len(succeeded), len(rejected)) == (1, 1), [(r.status_code, r.text) for r in responses]
    async with sessionmaker() as read:
        await read.execute(scope_sql(tenant))
        alert = await read.get(SupplierRiskAlert, alert_id)
        logs = list(await read.scalars(select(AuditLog).where(
            AuditLog.table_name == SupplierRiskAlert.__tablename__, AuditLog.record_id == alert_id,
        )))
    assert alert.status == "closed"
    assert succeeded[0].json()["handled_by"] == str(alert.handled_by)
    assert len(logs) == 1 and logs[0].operated_by == alert.handled_by
