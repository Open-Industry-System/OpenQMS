"""HTTP and worker boundaries for factory-owned MES connections."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.deps import get_request_scope
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.factory import Factory
from app.models.mes import MESConnection, MESEquipmentStatus, MESProductionOrder, MESSyncJob
from app.models.product_line import ProductLine
from app.models.role import RolePermission
from app.services import mes_service
from tests.conftest import _scope_for

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest_asyncio.fixture
async def lines(db, admin_client, admin_user, default_factory):
    other = Factory(code=uuid4().hex[:12], name="Factory B")
    db.add(other)
    await db.flush()
    codes = [uuid4().hex[:16] for _ in range(3)]
    for factory, code in zip((default_factory, default_factory, other), codes, strict=True):
        db.add(ProductLine(code=code, name=code, factory_id=factory.id))
    await db.flush()
    conn = MESConnection(name="initial", factory_id=default_factory.id, product_line_code=codes[0],
                         connector_type="mock", created_by=admin_user.user_id)
    db.add(conn)
    await db.flush()
    scope = _scope_for(admin_user, default_factory, [default_factory.id, other.id], "EXPLICIT", codes)
    app.dependency_overrides[get_request_scope] = lambda: scope
    return conn, codes, scope, other


@pytest.mark.parametrize(("case", "status"), [
    ("foreign", 404), ("aggregate", 404), ("selected_other", 404), ("missing", 404),
    ("restricted", 403), ("denied", 403), ("same_factory", 200),
])
async def test_update_requires_authorized_same_factory_line(db, admin_client, admin_user, lines, case, status):
    conn, codes, scope, other = lines
    target = codes[2]
    if case == "aggregate":
        scope.effective_factory_id = None
    elif case == "selected_other":
        scope.effective_factory_id = other.id
    elif case == "missing":
        target = "unknown"
        scope.pl_scope.codes.append(target)
    elif case == "restricted":
        scope.pl_scope.codes = codes[:1]
        target = codes[1]
    elif case == "denied":
        await db.execute(update(RolePermission).where(
            RolePermission.module == Module.MES, RolePermission.role_id == admin_user.role_id,
        ).values(permission_level=PermissionLevel.EDIT))
    elif case == "same_factory":
        target = codes[1]

    response = await admin_client.put(f"/api/mes/connections/{conn.connection_id}",
                                      json={"name": "new", "product_line_code": target})
    assert response.status_code == status, response.text
    await db.refresh(conn)
    assert conn.factory_id == scope.factory_scope.default_factory_id
    assert (conn.product_line_code, conn.name) == ((target, "new") if status == 200 else (codes[0], "initial"))


async def test_db_rejects_direct_cross_factory_change(db, lines):
    conn, codes, *_ = lines
    async with db.begin_nested() as savepoint:
        with pytest.raises(IntegrityError, match="fk_mes_connections_factory_line"):
            await db.execute(update(MESConnection).where(
                MESConnection.connection_id == conn.connection_id,
            ).values(product_line_code=codes[2]))
        await savepoint.rollback()


@pytest.mark.parametrize("stage", ["mismatch", "changed_during_fetch"])
async def test_sync_refuses_mismatched_or_changed_connection(db, lines, monkeypatch, stage):
    conn, codes, *_ = lines
    job = MESSyncJob(connection_id=conn.connection_id, factory_id=conn.factory_id,
                     data_type="production_orders", status="pending", next_run_at=datetime.now(UTC))
    db.add(job)
    await db.flush()

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(mes_service, "get_tenant_aware_session", session)
    if stage == "mismatch":
        # Reproduce a legacy pair inside this rollback-only DB transaction.
        await db.execute(text("ALTER TABLE mes_connections DROP CONSTRAINT fk_mes_connections_factory_line"))
        conn.product_line_code = codes[2]
        await db.flush()
        await db.refresh(conn)
        assert not await mes_service.MESSyncService.claim_jobs(db, conn.connection_id)
        with pytest.raises(ValueError, match="Inactive MES"):
            await mes_service.MESIngestionService.ingest(
                db, {"data_type": "production_order"}, authenticated=conn,
            )
        monkeypatch.setattr(mes_service, "get_mes_connector_by_config", lambda *_: pytest.fail("invalid fetch"))
    else:
        assert await mes_service.MESSyncService.claim_jobs(db, conn.connection_id)

        class Feed:
            async def fetch_production_orders(self, checkpoint):
                conn.product_line_code = codes[1]
                await db.flush()
                return [{"order_no": "stale"}]

        monkeypatch.setattr(mes_service, "get_mes_connector_by_config", lambda *_: Feed())
    with pytest.raises(ValueError, match="MES connection"):
        await mes_service.MESSyncService._sync_single_job(db, job)
    assert job.checkpoint is None
    assert not await db.scalar(select(MESProductionOrder).where(MESProductionOrder.connection_id == conn.connection_id))


async def test_cleanup_preserves_mismatched_history(db, lines):
    conn, codes, *_ = lines
    await db.execute(text("ALTER TABLE mes_equipment_status DROP CONSTRAINT fk_mes_equipment_status_factory_line"))
    record = MESEquipmentStatus(
        connection_id=conn.connection_id, factory_id=conn.factory_id, product_line_code=codes[2],
        external_id="old", equipment_code="A", status="idle", recorded_at=datetime(2001, 1, 1, tzinfo=UTC),
    )
    db.add(record)
    await db.flush()
    await mes_service.MESLifecycleService.cleanup(db)
    assert await db.scalar(select(MESEquipmentStatus.record_id).where(
        MESEquipmentStatus.record_id == record.record_id,
    )) == record.record_id


async def test_ingestion_does_not_relabel_legacy_order(db, lines):
    conn, codes, *_ = lines
    await db.execute(text("ALTER TABLE mes_production_orders DROP CONSTRAINT fk_mes_production_orders_factory_line"))
    order = MESProductionOrder(connection_id=conn.connection_id, factory_id=conn.factory_id,
                               product_line_code=codes[2], order_no="review", planned_qty=3)
    db.add(MESProductionOrder(connection_id=conn.connection_id, factory_id=conn.factory_id,
                              product_line_code=codes[0], order_no="valid"))
    db.add(order)
    await db.flush()
    with pytest.raises(ValueError, match="requires factory review"):
        await mes_service.MESIngestionService.ingest(
            db, {"data_type": "production_order", "order_no": "review", "planned_qty": 10}, authenticated=conn,
        )
    await db.refresh(order)
    assert (order.planned_qty, order.product_line_code) == (3, codes[2])


async def test_line_change_cancels_queued_event_and_rejects_stale_source(db, lines, admin_client):
    conn, codes, *_ = lines
    event = await mes_service.MESPushService.push_event(
        db, "capa_status_change", conn.connection_id, {}, conn.factory_id, codes[0],
    )
    assert event.status == "pending"
    response = await admin_client.put(f"/api/mes/connections/{conn.connection_id}",
                                      json={"product_line_code": codes[1]})
    assert response.status_code == 200
    await db.refresh(event)
    assert event.status == "cancelled"
    assert await mes_service.MESPushService.push_event(
        db, "capa_status_change", conn.connection_id, {}, conn.factory_id, codes[0],
    ) is None
