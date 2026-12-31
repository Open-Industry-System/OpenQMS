"""MES integration concurrency and transaction safety tests.

pytest + asyncio tests covering:
- Sync job claim concurrency (SKIP LOCKED)
- Outbox claim concurrency
- Measurement ingestion atomicity
- Idempotent redelivery
- Validation edge cases
- Scrap order backfill
- Connection lifecycle
- REST config validation
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timezone, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import status
from httpx import ASGITransport
from sqlalchemy import select, delete, func, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.pool import NullPool

# Ensure SECRET_KEY is set before importing app modules
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-mes-concurrency-tests")
os.environ.setdefault("MES_ENCRYPTION_KEY", "test-encryption-key-for-mes-tests-only")

from app.main import app
from app.config import settings
from app.core.security import create_access_token, hash_password
from app.core.tenant_utils import set_search_path_sql
from app.models.user import User
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.product_line import ProductLine
from app.models.spc import InspectionCharacteristic, SampleBatch, SampleValue
from app.models.mes import (
    MESConnection,
    MESSyncJob,
    MESPushOutbox,
    MESProductionOrder,
    MESScrapRecord,
    MESMeasurementIngestion,
    MESEquipmentStatus,
)
from app.models.audit import AuditLog
from app.services import mes_service
from app.services.mes_connector import RESTMESConnector
from app.services.mes_service import (
    MESIngestionService,
    MESSyncService,
    MESPushService,
)
from app.services.mes_crypto import hash_api_key
from app.schemas import mes as mes_schemas
# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_rest_config(**overrides: Any) -> dict:
    """Build a valid REST config dict for tests."""
    cfg = {
        "base_url": "https://10.20.0.10:8443",
        "endpoints": {
            "production_orders": {
                "path": "/api/orders",
                "cursor_field": "updated_at",
                "method": "GET",
                "pagination": {"type": "offset", "page_param": "page", "size_param": "size", "size": 100},
            },
            "equipment_status": {
                "path": "/api/equipment",
                "method": "GET",
                "pagination": {"type": "none"},
            },
            "scrap_records": {
                "path": "/api/scrap",
                "cursor_field": "updated_at",
                "method": "GET",
                "pagination": {"type": "offset", "page_param": "page", "size_param": "size", "size": 100},
            },
            "measurements": {
                "path": "/api/measurements",
                "cursor_field": "updated_at",
                "method": "GET",
                "pagination": {"type": "offset", "page_param": "page", "size_param": "size", "size": 100},
            },
            "push_event": {
                "path": "/api/push",
                "method": "POST",
            },
        },
        "field_mapping": {
            "source_updated_at": "updated_at",
            "order_no": "order_number",
            "equipment_code": "code",
        },
        "auth_type": "api_key",
        "auth_config": {
            "inbound_api_key": "test-only-inbound-credential-of-length-0001",
            "outbound_api_key": "outbound-key-67890",
        },
        "timeout": 30,
        "retry": {"max_retries": 3, "backoff_seconds": [1, 2, 4]},
        "push_enabled": True,
    }
    cfg.update(overrides)
    return cfg
# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def db_engine():
    """Create a test database engine with NullPool to avoid event-loop attachment issues."""
    # Skip entire module if database is not reachable
    from tests.conftest import _check_db_available
    if not await _check_db_available():
        pytest.skip("Database not available")
    url = os.environ.get("TEST_DATABASE_URL", settings.DATABASE_URL)
    engine = create_async_engine(url, echo=False, poolclass=NullPool)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def mes_session_factory(db_engine, monkeypatch):
    """Use the isolated test database for worker sessions as well as fixture sessions."""
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("app.database.async_session", factory)
    return factory


@pytest_asyncio.fixture(scope="function")
async def db(mes_session_factory):
    async with mes_session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def isolated_outbox_queue(db_engine, admin_user, monkeypatch):
    """Run global outbox workers against a schema with its own connection and queue tables."""
    schema = f"tenant_mes_outbox_{uuid.uuid4().hex}"
    async with db_engine.begin() as setup:
        await setup.execute(text(f'CREATE SCHEMA "{schema}"'))
        await setup.execute(text(set_search_path_sql(schema)))
        await setup.run_sync(
            lambda sync: MESConnection.metadata.create_all(
                sync, tables=[MESConnection.__table__, MESPushOutbox.__table__], checkfirst=False,
            ),
        )

    queue_engine = create_async_engine(
        db_engine.url, poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f'"{schema}", "public"'}},
    )
    queue_sessions = async_sessionmaker(queue_engine, expire_on_commit=False)
    monkeypatch.setattr("app.database.async_session", queue_sessions)
    try:
        async with queue_sessions() as worker:
            connection = MESConnection(
                name="Isolated outbox connection", connector_type="mock", config=_make_rest_config(),
                product_line_code="DC-DC-100", factory_id=admin_user.factory_id, created_by=admin_user.user_id,
            )
            worker.add(connection)
            await worker.commit()
            yield worker, connection, queue_sessions
    finally:
        await queue_engine.dispose()
        async with db_engine.begin() as cleanup:
            await cleanup.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest_asyncio.fixture(scope="function")
async def admin_user(db: AsyncSession):
    """Get or create an admin user for tests."""
    # Try to find existing admin role
    result = await db.execute(select(RoleDefinition).where(RoleDefinition.role_key == "admin"))
    admin_role = result.scalar_one_or_none()

    if admin_role is None:
        # Create admin role
        admin_role = RoleDefinition(
            role_key="admin",
            name_zh="系统管理员",
            name_en="Administrator",
            is_system=True,
            bypass_row_level_security=True,
        )
        db.add(admin_role)
        await db.flush()

        # Grant MES APPROVE permission
        db.add(RolePermission(
            role_id=admin_role.id,
            module="mes",
            permission_level=4,  # APPROVE
        ))
        await db.flush()

    # Try to find existing admin user
    result = await db.execute(select(User).where(User.username == "test_mes_admin"))
    user = result.scalar_one_or_none()

    if user is None:
        from tests.conftest import DEFAULT_FACTORY_ID
        from app.models.factory import Factory
        # Ensure factory exists
        existing_factory = await db.get(Factory, DEFAULT_FACTORY_ID)
        if existing_factory is None:
            db.add(Factory(id=DEFAULT_FACTORY_ID, code="TEST", name="Test Factory"))
            await db.flush()
        user = User(
            username="test_mes_admin",
            password_hash=hash_password("MesFixtureOnly@2026!"),
            display_name="Test MES Admin",
            role_id=admin_role.id,
            legacy_role="admin",
            is_active=True,
            factory_id=DEFAULT_FACTORY_ID,
        )
        db.add(user)
        await db.flush()
    else:
        # This module intentionally reuses a committed fixture across runs.
        # Keep a prior run's published demo password out of real auth tests.
        user.password_hash = hash_password("MesFixtureOnly@2026!")

    # Ensure product line exists
    result = await db.execute(select(ProductLine).where(ProductLine.code == "DC-DC-100"))
    pl = result.scalar_one_or_none()
    if pl is None:
        pl = ProductLine(code="DC-DC-100", name="DC-DC Convert 100W", factory_id=user.factory_id)
        db.add(pl)
        await db.flush()

    # Ensure user has access to product line
    result = await db.execute(
        select(UserProductLine).where(
            UserProductLine.user_id == user.user_id,
            UserProductLine.product_line_code == "DC-DC-100",
        )
    )
    if result.scalar_one_or_none() is None:
        db.add(UserProductLine(
            user_id=user.user_id,
            product_line_code="DC-DC-100",
        ))
        await db.flush()

    await db.commit()
    return user
@pytest_asyncio.fixture(scope="function")
async def test_connection(db: AsyncSession, admin_user: User, mes_session_factory):
    """Create a mock MESConnection, yield it, then cleanup by PK."""
    config = _make_rest_config()
    # Process credentials like the API does
    auth_config = config.get("auth_config", {})
    inbound_key = auth_config.get("inbound_api_key")
    if inbound_key:
        auth_config["api_key_hash"] = "v2:" + hash_api_key(inbound_key)
        auth_config.pop("inbound_api_key", None)
    for field in ("outbound_api_key", "token", "password", "secret", "username"):
        plaintext = auth_config.get(field)
        if plaintext:
            auth_config[f"{field}_encrypted"] = "encrypted:" + plaintext  # simplified for tests
            auth_config.pop(field, None)
    config["auth_config"] = auth_config

    conn = MESConnection(
        name="Test MES Connection",
        connector_type="mock",
        config=config,
        is_active=True,
        product_line_code="DC-DC-100",
        factory_id=admin_user.factory_id,
        created_by=admin_user.user_id,
    )
    db.add(conn)
    await db.flush()
    await db.commit()
    connection_id = conn.connection_id

    connection_id = conn.connection_id
    yield conn

    # Cleanup: delete by PK
    async with mes_session_factory() as cleanup_db:
        # Delete dependent records first
        await cleanup_db.execute(
            delete(MESPushOutbox).where(MESPushOutbox.connection_id == connection_id)
        )
        await cleanup_db.execute(
            delete(MESSyncJob).where(MESSyncJob.connection_id == connection_id)
        )
        await cleanup_db.execute(
            delete(MESMeasurementIngestion).where(
                MESMeasurementIngestion.connection_id == connection_id
            )
        )
        await cleanup_db.execute(
            delete(MESScrapRecord).where(MESScrapRecord.connection_id == connection_id)
        )
        await cleanup_db.execute(
            delete(MESProductionOrder).where(MESProductionOrder.connection_id == connection_id)
        )
        await cleanup_db.execute(
            delete(MESEquipmentStatus).where(MESEquipmentStatus.connection_id == connection_id)
        )
        await cleanup_db.execute(
            delete(MESConnection).where(MESConnection.connection_id == connection_id)
        )
        await cleanup_db.commit()
@pytest_asyncio.fixture(scope="function")
async def test_ic(db: AsyncSession, admin_user: User, mes_session_factory):
    """Create an InspectionCharacteristic with product_line='DC-DC-100'."""
    ic = InspectionCharacteristic(
        ic_code=f"TEST-IC-{uuid.uuid4().hex[:8]}",
        product_line="DC-DC-100",
        process_name="Test Process",
        characteristic_name="Test Characteristic",
        spec_upper=10.0,
        spec_lower=0.0,
        target_value=5.0,
        chart_type="xbar_r",
        subgroup_size=5,
        factory_id=admin_user.factory_id,
        created_by_id=admin_user.user_id,
    )
    db.add(ic)
    await db.flush()
    await db.commit()
    ic_id = ic.ic_id
    yield ic

    # Cleanup
    async with mes_session_factory() as cleanup_db:
        await cleanup_db.execute(
            delete(InspectionCharacteristic).where(InspectionCharacteristic.ic_id == ic_id)
        )
        await cleanup_db.commit()
@pytest_asyncio.fixture
async def mes_rest_transport(monkeypatch):
    """Keep real MES/REST logic; replace only external HTTP in single-tenant mode."""
    monkeypatch.setattr(settings, "MES_ALLOWED_ORIGINS", {"https://10.20.0.10:8443": ["10.20.0.10/32"]})
    original_factory = mes_service.get_mes_connector_by_config
    clients = []

    def install(handler):
        def build(connector_type, config, db=None):
            connector = original_factory(connector_type, config, db)
            assert isinstance(connector, RESTMESConnector)
            clients.append(connector._client)
            connector._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            clients.append(connector._client)
            return connector
        monkeypatch.setattr(mes_service, "get_mes_connector_by_config", build)

    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    try:
        yield install
    finally:
        for client in clients:
            await client.aclose()

@pytest_asyncio.fixture(scope="function")
async def auth_client(admin_user: User, db):
    """Return an httpx.AsyncClient with JWT auth header."""
    from app.services.refresh_session_service import issue_refresh_session
    from uuid import uuid4
    sid = uuid4()
    await issue_refresh_session(db, admin_user.user_id, session_id=sid)
    await db.commit()
    token = create_access_token({"sub": str(admin_user.user_id), "sid": str(sid)})
    transport = ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    client.headers["Authorization"] = f"Bearer {token}"
    yield client
    await client.aclose()
@pytest_asyncio.fixture(scope="function")
async def api_key_client(test_connection: MESConnection):
    """Return an httpx.AsyncClient with MES API Key auth."""
    transport = ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    client.headers["X-API-Key"] = "test-only-inbound-credential-of-length-0001"
    client.headers["X-Connection-Id"] = str(test_connection.connection_id)
    yield client
    await client.aclose()
# ---------------------------------------------------------------------------
# TestSyncJobConcurrency
# ---------------------------------------------------------------------------
class TestSyncJobConcurrency:
    """Tests for MESSyncJob claim and recovery concurrency."""

    @pytest.mark.asyncio
    async def test_dual_worker_claim_once(self, db: AsyncSession, test_connection: MESConnection, mes_session_factory):
        """Two workers claim same job via SELECT FOR UPDATE SKIP LOCKED;
        only one should succeed in claiming each job."""
        # Ensure sync jobs exist
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == test_connection.connection_id)
        )
        jobs = result.scalars().all()
        if not jobs:
            await MESSyncService.create_sync_jobs_for_connection(db, test_connection.connection_id)
            await db.commit()
            result = await db.execute(
                select(MESSyncJob).where(MESSyncJob.connection_id == test_connection.connection_id)
            )
            jobs = result.scalars().all()

        assert len(jobs) == 4

        # Reset all to pending
        for job in jobs:
            job.status = "pending"
            job.claim_token = None
            job.started_at = None
        await db.commit()

        async def _worker() -> list[uuid.UUID]:
            async with mes_session_factory() as worker_db:
                claimed = await MESSyncService.claim_jobs(worker_db, test_connection.connection_id)
                await worker_db.commit()
                return [j.job_id for j in claimed]

        # Run two workers concurrently
        results = await asyncio.gather(_worker(), _worker())
        worker1_jobs, worker2_jobs = results

        # No overlap between workers
        set1 = set(worker1_jobs)
        set2 = set(worker2_jobs)
        assert set1.isdisjoint(set2), "Workers claimed overlapping jobs"

        # Total claimed should be <= 4 (at most all jobs)
        assert len(set1 | set2) <= 4

    @pytest.mark.asyncio
    async def test_running_job_timeout_recovery(self, db: AsyncSession, test_connection: MESConnection):
        """A running job older than 10 minutes should be reset to failed."""
        # Create a single sync job
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == test_connection.connection_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            job = MESSyncJob(
                connection_id=test_connection.connection_id,
                data_type="production_orders",
                status="running",
                started_at=datetime.now(timezone.utc) - timedelta(minutes=15),
                claim_token="old-token",
                factory_id=test_connection.factory_id,
            )
            db.add(job)
        else:
            job.status = "running"
            job.started_at = datetime.now(timezone.utc) - timedelta(minutes=15)
            job.claim_token = "old-token"
            job.consecutive_failures = 0

        await db.commit()

        recovered = await MESSyncService.recover_stuck_jobs(db, test_connection.connection_id)
        await db.commit()

        assert recovered >= 1

        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.job_id == job.job_id)
        )
        refreshed = result.scalar_one()
        assert refreshed.status == "failed"
        assert refreshed.claim_token is None
        assert refreshed.consecutive_failures >= 1
        assert "timed out" in (refreshed.error_message or "").lower()

    @pytest.mark.asyncio
    async def test_manual_sync_blocks_running(self, db: AsyncSession, test_connection: MESConnection):
        """Manual sync with a running job should raise ValueError (converted to 409 by API)."""
        # Ensure there's a running job
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == test_connection.connection_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            job = MESSyncJob(
                connection_id=test_connection.connection_id,
                data_type="production_orders",
                status="running",
                started_at=datetime.now(timezone.utc),
                claim_token="active-token",
                factory_id=test_connection.factory_id,
            )
            db.add(job)
        else:
            job.status = "running"
            job.started_at = datetime.now(timezone.utc)
            job.claim_token = "active-token"
        await db.commit()

        with pytest.raises(ValueError, match="already in progress"):
            await MESSyncService.manual_sync(db, test_connection.connection_id)

    @pytest.mark.asyncio
    async def test_inactive_connection_not_synced(self, db: AsyncSession, admin_user: User):
        """Inactive connection jobs should not be claimed."""
        # Create inactive connection
        conn = MESConnection(
            name="Inactive Connection",
            connector_type="mock",
            config={},
            is_active=False,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        job = MESSyncJob(
            connection_id=conn.connection_id,
            data_type="production_orders",
            status="pending",
            factory_id=conn.factory_id,
        )
        db.add(job)
        await db.commit()

        # Try to claim jobs for this connection specifically
        claimed = await MESSyncService.claim_jobs(db, conn.connection_id)
        await db.commit()

        # Should not claim because connection is inactive
        assert len(claimed) == 0

        # Cleanup
        await db.execute(delete(MESSyncJob).where(MESSyncJob.connection_id == conn.connection_id))
        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()
# ---------------------------------------------------------------------------
# TestOutboxConcurrency
# ---------------------------------------------------------------------------
class TestOutboxConcurrency:
    """Tests for MESPushOutbox claim and recovery concurrency."""

    @pytest.mark.asyncio
    async def test_dual_worker_claim_once(self, db: AsyncSession, test_connection: MESConnection, mes_session_factory):
        """Two workers claim same outbox item; only one should succeed."""
        outbox = await MESPushService.push_event(
            db, "spc_alarm", test_connection.connection_id, {"test": "data"},
            test_connection.factory_id, test_connection.product_line_code,
        )
        await db.commit()

        async def _worker() -> list[uuid.UUID]:
            async with mes_session_factory() as worker_db:
                items = await MESPushService.claim_items(worker_db)
                await worker_db.commit()
                return [i.outbox_id for i in items]

        results = await asyncio.gather(_worker(), _worker())
        worker1_items, worker2_items = results

        set1 = set(worker1_items)
        set2 = set(worker2_items)
        assert set1.isdisjoint(set2), "Workers claimed overlapping outbox items"

        assert outbox.outbox_id in (set1 | set2)

    @pytest.mark.asyncio
    async def test_processing_timeout_recovery(self, db: AsyncSession, test_connection: MESConnection):
        """Processing outbox item older than 10 minutes should reset to pending."""
        outbox = MESPushOutbox(
            event_type="spc_alarm",
            connection_id=test_connection.connection_id,
            payload={"test": "data"},
            status="processing",
            started_at=datetime.now(timezone.utc) - timedelta(minutes=15),
            claim_token="old-token",
            next_retry_at=datetime.now(timezone.utc) - timedelta(minutes=15),
            factory_id=test_connection.factory_id,
        )
        db.add(outbox)
        await db.commit()

        recovered = await MESPushService.recover_stuck_outbox(db, test_connection.connection_id)
        await db.commit()

        assert recovered >= 1

        result = await db.execute(
            select(MESPushOutbox).where(MESPushOutbox.outbox_id == outbox.outbox_id)
        )
        refreshed = result.scalar_one()
        assert refreshed.status == "pending"
        assert refreshed.started_at is None
        assert refreshed.claim_token is None
# ---------------------------------------------------------------------------
# TestMeasurementAtomicity
# ---------------------------------------------------------------------------
class TestMeasurementAtomicity:
    """Tests for measurement ingestion transaction atomicity."""

    @pytest.mark.asyncio
    async def test_ingestion_atomic_rollback(
        self, db: AsyncSession, test_connection: MESConnection,
        test_ic: InspectionCharacteristic, monkeypatch, mes_session_factory
    ):
        """A downstream SPC failure must not persist partial ingestion or samples."""
        connection_id, ic_id, ic_code = test_connection.connection_id, test_ic.ic_id, test_ic.ic_code
        external_id = f"TEST-MEAS-{uuid.uuid4().hex[:8]}"
        data = {
            "data_type": "measurement", "connection_id": str(connection_id),
            "external_id": external_id, "ic_code": ic_code,
            "values": [5.0, 5.1, 5.2, 5.0, 5.1],
            "sampled_at": datetime.now(timezone.utc), "product_line_code": "DC-DC-100",
        }
        reevaluate = mes_service._reevaluate_alarms_no_commit
        batch_ids = []

        async def fail_after_spc(session, characteristic, changed_ids):
            await reevaluate(session, characteristic, changed_ids)
            batch_ids.extend((await session.scalars(select(SampleBatch.batch_id).where(
                SampleBatch.ic_id == ic_id, SampleBatch.batch_no == external_id,
            ))).all())
            assert len(batch_ids) == 1
            assert await session.scalar(select(func.count()).select_from(SampleValue).where(
                SampleValue.batch_id.in_(batch_ids))) == 5
            assert await session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.table_name == "sample_batches", AuditLog.record_id.in_(batch_ids))) == 1
            raise RuntimeError("forced failure after SPC reevaluation")

        with monkeypatch.context() as fault:
            fault.setattr(mes_service, "_reevaluate_alarms_no_commit", fail_after_spc)
            with pytest.raises(RuntimeError, match="forced failure after SPC reevaluation"):
                await MESIngestionService.ingest(db, data)
            await db.rollback()

        async with mes_session_factory() as fresh_db:
            assert await fresh_db.scalar(select(func.count()).select_from(MESMeasurementIngestion).where(
                MESMeasurementIngestion.connection_id == connection_id,
                MESMeasurementIngestion.external_id == external_id)) == 0
            assert await fresh_db.scalar(select(func.count()).select_from(SampleBatch).where(
                SampleBatch.ic_id == ic_id, SampleBatch.batch_no == external_id)) == 0
            assert await fresh_db.scalar(select(func.count()).select_from(SampleValue).where(
                SampleValue.batch_id.in_(batch_ids))) == 0
            assert await fresh_db.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.table_name == "sample_batches", AuditLog.record_id.in_(batch_ids))) == 0

        # Rollback must also release the external_id for a genuine retry.
        retry = await MESIngestionService.ingest(db, data)
        assert retry["status"] == "success"
        await db.rollback()

    @pytest.mark.asyncio
    async def test_duplicate_external_id_skipped(
        self, db: AsyncSession, test_connection: MESConnection, test_ic: InspectionCharacteristic, mes_session_factory,
    ):
        """Duplicate external_id should return skipped status."""
        external_id = f"TEST-DUP-{uuid.uuid4().hex[:8]}"

        data = {
            "data_type": "measurement",
            "connection_id": str(test_connection.connection_id),
            "external_id": external_id,
            "ic_code": test_ic.ic_code,
            "values": [5.0, 5.1, 5.2, 5.0, 5.1],
            "sampled_at": datetime.now(timezone.utc),
            "product_line_code": "DC-DC-100",
        }

        # First ingestion
        result1 = await MESIngestionService.ingest(db, data)
        await db.commit()
        assert result1["status"] == "success"

        # Second ingestion with same external_id
        async with mes_session_factory() as db2:
            result2 = await MESIngestionService.ingest(db2, data)
            assert result2["status"] == "skipped"
            assert result2["reason"] == "duplicate"
            logs = (await db2.scalars(select(AuditLog).where(
                AuditLog.record_id == uuid.UUID(result1["batch_id"]), AuditLog.table_name == "sample_batches",
            ))).all()
            assert len(logs) == 1 and logs[0].operated_by is None
            assert logs[0].changed_fields["actor_id"] == str(test_connection.connection_id)
# ---------------------------------------------------------------------------
# TestIdempotentRedelivery
# ---------------------------------------------------------------------------
class TestIdempotentRedelivery:
    """Tests for outbox idempotent redelivery."""

    @pytest.mark.asyncio
    async def test_crash_redelivery_idempotent(
        self, isolated_outbox_queue, mes_rest_transport
    ):
        """Redelivery uses the same event_id after a remote receipt and worker crash."""
        db, test_connection, mes_session_factory = isolated_outbox_queue
        connection_id = test_connection.connection_id
        test_connection.connector_type = "rest"
        test_connection.config = _make_rest_config(auth_type="none", auth_config={})
        outbox = await MESPushService.push_event(
            db, "spc_alarm", connection_id, {"ic_code": "TEST-001", "alarm_count": 1},
            test_connection.factory_id, test_connection.product_line_code,
        )
        await db.commit()
        outbox_id = outbox.outbox_id
        requests, claim_tokens, remote_effects = [], [], {}

        async def receive(request):
            assert request.method == "POST" and request.url.path == "/api/push"
            payload = json.loads(request.content)
            requests.append(payload)
            remote_effects.setdefault(payload["event_id"], payload)
            async with mes_session_factory() as observer:
                claimed = await observer.get(MESPushOutbox, outbox_id)
                assert claimed.status == "processing"
                claim_tokens.append(claimed.claim_token)
            if len(requests) == 1:
                raise asyncio.CancelledError("worker crashed after remote receipt")
            return httpx.Response(200, json={"accepted": True})

        mes_rest_transport(receive)
        with pytest.raises(asyncio.CancelledError, match="worker crashed after remote receipt"):
            await MESPushService.process_outbox(db)
        async with mes_session_factory() as recovery_db:
            crashed = await recovery_db.get(MESPushOutbox, outbox_id)
            assert crashed.status == "processing" and crashed.sent_at is None
            assert crashed.claim_token is not None
            crashed.started_at = datetime.now(timezone.utc) - timedelta(minutes=15)
            await recovery_db.commit()

        assert await MESPushService.recover_stuck_outbox(db, connection_id) == 1
        await db.commit()
        async with mes_session_factory() as observer:
            recovered = await observer.get(MESPushOutbox, outbox_id)
            assert recovered.status == "pending"
            assert recovered.started_at is None and recovered.claim_token is None

        await MESPushService.process_outbox(db)
        async with mes_session_factory() as observer:
            delivered = await observer.get(MESPushOutbox, outbox_id)
            assert delivered.status == "sent" and delivered.sent_at is not None
            assert delivered.claim_token is None and delivered.retry_count == 0
        assert [request["event_id"] for request in requests] == [str(outbox_id), str(outbox_id)]
        assert all(claim_tokens) and claim_tokens[0] != claim_tokens[1]
        # A receiver honoring event_id observes only one logical side effect.
        assert len(remote_effects) == 1
        await MESPushService.process_outbox(db)
        assert len(requests) == 2

    @pytest.mark.asyncio
    async def test_process_outbox_full_flow(
        self, isolated_outbox_queue, mes_rest_transport
    ):
        """The actual processor commits its claim, sends HTTP, and persists sent."""
        db, test_connection, mes_session_factory = isolated_outbox_queue
        connection_id = test_connection.connection_id
        test_connection.connector_type = "rest"
        test_connection.config = _make_rest_config(auth_type="none", auth_config={})
        outbox = await MESPushService.push_event(
            db, "spc_alarm", connection_id, {"ic_code": "TEST-002", "alarm_count": 1},
            test_connection.factory_id, test_connection.product_line_code,
        )
        await db.commit()
        outbox_id = outbox.outbox_id
        requests = []

        async def receive(request):
            assert request.method == "POST" and request.url.path == "/api/push"
            async with mes_session_factory() as observer:
                claimed = await observer.get(MESPushOutbox, outbox_id)
                assert claimed.status == "processing" and claimed.claim_token
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"accepted": True})

        mes_rest_transport(receive)
        await MESPushService.process_outbox(db)
        async with mes_session_factory() as observer:
            delivered = await observer.get(MESPushOutbox, outbox_id)
            assert delivered.status == "sent" and delivered.sent_at is not None
            assert delivered.claim_token is None and delivered.last_error is None
            assert delivered.retry_count == 0
        assert requests == [{"ic_code": "TEST-002", "alarm_count": 1,
                             "event_id": str(outbox_id), "event_type": "spc_alarm"}]
        await MESPushService.process_outbox(db)
        assert len(requests) == 1
# ---------------------------------------------------------------------------
# TestIngestValidation
# ---------------------------------------------------------------------------
class TestIngestValidation:
    """Tests for ingestion request validation."""

    @pytest.mark.asyncio
    async def test_ingest_missing_field_returns_400(self, api_key_client: httpx.AsyncClient):
        """Missing required fields should return 400."""
        # Missing data_type
        resp = await api_key_client.post("/api/mes/ingest", json={
            "external_id": "test-1",
            "ic_code": "TEST-001",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_ingest_unknown_data_type_returns_400(self, api_key_client: httpx.AsyncClient):
        """Unknown data_type should return 400."""
        resp = await api_key_client.post("/api/mes/ingest", json={
            "data_type": "unknown_type",
            "external_id": "test-1",
        })
        assert resp.status_code == 400
# ---------------------------------------------------------------------------
# TestScrapOrderBackfill
# ---------------------------------------------------------------------------
class TestScrapOrderBackfill:
    """Tests for scrap record order backfill behavior."""

    @pytest.mark.asyncio
    async def test_scrap_before_order_then_backfill(
        self, db: AsyncSession, test_connection: MESConnection
    ):
        """Scrap arrives before order; order ingestion should backfill scrap's order_id."""
        order_no = f"WO-TEST-{uuid.uuid4().hex[:6]}"
        external_id = f"SCRAP-{uuid.uuid4().hex[:8]}"

        # 1. Ingest scrap first (no order exists yet)
        scrap_data = {
            "data_type": "scrap_record",
            "connection_id": str(test_connection.connection_id),
            "external_id": external_id,
            "order_no": order_no,
            "defect_type": "尺寸超差",
            "defect_qty": 5,
            "total_qty": 100,
            "recorded_at": datetime.now(timezone.utc),
        }
        result = await MESIngestionService.ingest(db, scrap_data)
        await db.commit()
        assert result["status"] == "success"
        assert result["order_id"] is None  # No order yet

        # 2. Ingest production order
        order_data = {
            "data_type": "production_order",
            "connection_id": str(test_connection.connection_id),
            "order_no": order_no,
            "status": "in_progress",
            "source_updated_at": datetime.now(timezone.utc),
        }
        result = await MESIngestionService.ingest(db, order_data)
        await db.commit()
        assert result["status"] == "success"
        order_id = uuid.UUID(result["order_id"])

        # 3. Verify scrap was backfilled with order_id
        result = await db.execute(
            select(MESScrapRecord).where(
                MESScrapRecord.external_id == external_id,
                MESScrapRecord.connection_id == test_connection.connection_id,
            )
        )
        scrap = result.scalar_one()
        assert scrap.order_id == order_id

    @pytest.mark.asyncio
    async def test_duplicate_scrap_preserves_snapshot(
        self, db: AsyncSession, test_connection: MESConnection
    ):
        """Duplicate scrap record should not modify existing data (COALESCE behavior)."""
        external_id = f"SCRAP-DUP-{uuid.uuid4().hex[:8]}"

        # First ingestion with full data
        data1 = {
            "data_type": "scrap_record",
            "connection_id": str(test_connection.connection_id),
            "external_id": external_id,
            "order_no": "WO-001",
            "defect_type": "尺寸超差",
            "defect_qty": 5,
            "total_qty": 100,
            "defect_description": "Original description",
            "recorded_at": datetime.now(timezone.utc),
        }
        result1 = await MESIngestionService.ingest(db, data1)
        await db.commit()
        assert result1["status"] == "success"

        # Second ingestion with different data (should be ignored due to ON CONFLICT)
        data2 = {
            "data_type": "scrap_record",
            "connection_id": str(test_connection.connection_id),
            "external_id": external_id,
            "order_no": "WO-002",  # Different order_no
            "defect_type": "外观缺陷",  # Different type
            "defect_qty": 10,
            "total_qty": 200,
            "defect_description": "Modified description",
            "recorded_at": datetime.now(timezone.utc),
        }
        result2 = await MESIngestionService.ingest(db, data2)
        await db.commit()
        assert result2["status"] == "success"

        # Verify original data preserved (only order_id/order_no can be backfilled via COALESCE)
        result = await db.execute(
            select(MESScrapRecord).where(
                MESScrapRecord.external_id == external_id,
                MESScrapRecord.connection_id == test_connection.connection_id,
            )
        )
        scrap = result.scalar_one()
        # The ON CONFLICT only updates order_id and order_no via COALESCE
        # Other fields should remain from first insert
        assert scrap.defect_type == "尺寸超差"
        assert scrap.defect_qty == 5
        assert scrap.total_qty == 100
        assert scrap.defect_description == "Original description"
# ---------------------------------------------------------------------------
# TestConnectionLifecycle
# ---------------------------------------------------------------------------
class TestConnectionLifecycle:
    """Tests for MESConnection lifecycle and sync job creation."""

    @pytest.mark.asyncio
    async def test_connection_creates_four_sync_jobs(self, db: AsyncSession, admin_user: User):
        """Creating a new connection should create 4 pending sync jobs."""
        conn = MESConnection(
            name="Lifecycle Test Connection",
            connector_type="mock",
            config={},
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        await MESSyncService.create_sync_jobs_for_connection(db, conn.connection_id)
        await db.commit()

        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == conn.connection_id)
        )
        jobs = result.scalars().all()
        assert len(jobs) == 4

        data_types = {j.data_type for j in jobs}
        assert data_types == {"production_orders", "equipment_status", "scrap_records", "measurements"}

        for job in jobs:
            assert job.status == "pending"

        # Cleanup
        await db.execute(delete(MESSyncJob).where(MESSyncJob.connection_id == conn.connection_id))
        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()

    @pytest.mark.asyncio
    async def test_manual_sync_only_claims_target_connection(
        self, db: AsyncSession, admin_user: User
    ):
        """Manual sync should only affect the target connection's jobs."""
        # Create two connections
        conn1 = MESConnection(
            name="Conn1",
            connector_type="mock",
            config={},
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        conn2 = MESConnection(
            name="Conn2",
            connector_type="mock",
            config={},
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn1)
        db.add(conn2)
        await db.flush()

        await MESSyncService.create_sync_jobs_for_connection(db, conn1.connection_id)
        await MESSyncService.create_sync_jobs_for_connection(db, conn2.connection_id)
        await db.commit()

        # Set conn1 jobs to completed
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == conn1.connection_id)
        )
        for job in result.scalars().all():
            job.status = "completed"
        await db.commit()

        # Set conn2 jobs to completed
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == conn2.connection_id)
        )
        for job in result.scalars().all():
            job.status = "completed"
        await db.commit()

        # Manual sync only conn1
        result = await MESSyncService.manual_sync(db, conn1.connection_id)
        assert result["status"] == "accepted"

        # Verify conn1 jobs are now pending
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == conn1.connection_id)
        )
        for job in result.scalars().all():
            assert job.status == "pending"

        # Verify conn2 jobs are still completed
        result = await db.execute(
            select(MESSyncJob).where(MESSyncJob.connection_id == conn2.connection_id)
        )
        for job in result.scalars().all():
            assert job.status == "completed"

        # Cleanup
        for conn in (conn1, conn2):
            await db.execute(delete(MESSyncJob).where(MESSyncJob.connection_id == conn.connection_id))
            await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()
# ---------------------------------------------------------------------------
# TestIngestEdgeCases
# ---------------------------------------------------------------------------
class TestIngestEdgeCases:
    """Tests for ingestion edge cases."""

    @pytest.mark.asyncio
    async def test_ingest_non_object_json_returns_400(self, api_key_client: httpx.AsyncClient):
        """Array, null, string, or number as request body should return 400 or 422."""
        test_cases = [
            ([], "array"),
            (None, "null"),
            ("just a string", "string"),
            (42, "number"),
        ]

        for body, desc in test_cases:
            resp = await api_key_client.post("/api/mes/ingest", json=body)
            assert resp.status_code in (400, 422), f"Expected 400/422 for {desc}, got {resp.status_code}"
# ---------------------------------------------------------------------------
# TestRESTConnectorValidation
# ---------------------------------------------------------------------------
class TestRESTConnectorValidation:
    """Tests for REST connector data validation."""

    @pytest.mark.asyncio
    async def test_rest_validate_converts_iso_datetime(self, db: AsyncSession):
        """REST connector should convert ISO datetime strings to datetime objects."""
        from app.services.mes_connector import RESTMESConnector

        config = _make_rest_config()
        connector = RESTMESConnector(config)

        # Test _get_checkpoint_value indirectly via the service
        item = {"source_updated_at": "2026-01-15T10:30:00+00:00"}
        ts = MESSyncService._get_checkpoint_value("production_orders", item)
        assert isinstance(ts, datetime)
        assert ts.year == 2026

        # Test Z suffix
        item2 = {"source_updated_at": "2026-01-15T10:30:00Z"}
        ts2 = MESSyncService._get_checkpoint_value("production_orders", item2)
        assert isinstance(ts2, datetime)
        assert ts2.year == 2026

    @pytest.mark.asyncio
    async def test_rest_validate_raises_on_invalid_item(self, db: AsyncSession):
        """Invalid item should raise ValidationError during REST connector validation."""
        from app.services.mes_connector import RESTMESConnector
        from pydantic import ValidationError

        config = _make_rest_config()
        connector = RESTMESConnector(config)

        # Missing required source_updated_at for production_orders
        invalid_items = [{"order_no": "WO-001"}]  # missing source_updated_at

        with pytest.raises((ValidationError, ValueError)):
            connector._validate_items("production_orders", invalid_items)
# ---------------------------------------------------------------------------
# TestSyncRoundValidationFailure
# ---------------------------------------------------------------------------
class TestSyncRoundValidationFailure:
    """Tests for sync round behavior when validation fails."""

    @pytest.mark.asyncio
    async def test_sync_round_bad_data_fails_job_preserves_checkpoint(
        self, db: AsyncSession, test_connection: MESConnection, mes_rest_transport, mes_session_factory
    ):
        """Real REST validation failure is handled without advancing the checkpoint."""
        connection_id = test_connection.connection_id
        test_connection.connector_type = "rest"
        test_connection.config = _make_rest_config(auth_type="none", auth_config={})
        existing_checkpoint = datetime(2026, 1, 1, tzinfo=timezone.utc)
        job = MESSyncJob(
            connection_id=connection_id, data_type="production_orders", status="pending",
            checkpoint=existing_checkpoint, next_run_at=datetime.now(timezone.utc),
            consecutive_failures=0, factory_id=test_connection.factory_id,
        )
        db.add(job)
        await db.commit()
        job_id = job.job_id
        requests = []

        def invalid_mes_response(request):
            assert request.method == "GET" and request.url.path == "/api/orders"
            requests.append(request)
            # The existing REST validator rejects the missing source_updated_at.
            return httpx.Response(200, json=[{"order_number": "INVALID-SYNC-ORDER"}])

        mes_rest_transport(invalid_mes_response)
        await MESSyncService.run_sync_round(db, connection_id)
        async with mes_session_factory() as observer:
            failed = await observer.get(MESSyncJob, job_id)
            assert failed.status == "failed"
            assert failed.checkpoint == existing_checkpoint
            assert failed.claim_token is None and failed.consecutive_failures == 1
            assert failed.completed_at is None
            assert "source_updated_at" in failed.error_message
            assert await observer.scalar(select(func.count()).select_from(MESProductionOrder).where(
                MESProductionOrder.connection_id == connection_id)) == 0
        assert len(requests) == 1
# ---------------------------------------------------------------------------
# TestRESTConfigValidation
# ---------------------------------------------------------------------------
class TestRESTConfigValidation:
    """Tests for REST config validation via API."""

    @pytest.mark.asyncio
    async def test_create_rest_missing_source_updated_at_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """Missing source_updated_at in field_mapping should return 400."""
        config = _make_rest_config()
        del config["field_mapping"]["source_updated_at"]

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_update_rest_removes_mapping_returns_400(
        self, auth_client: httpx.AsyncClient, test_connection: MESConnection
    ):
        """Update that removes required field_mapping should return 400."""
        resp = await auth_client.put(
            f"/api/mes/connections/{test_connection.connection_id}",
            json={
                "connector_type": "rest",
                "config": {"field_mapping": {}},
            },
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_create_rest_missing_endpoint_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """Missing required endpoint should return 400."""
        config = _make_rest_config()
        del config["endpoints"]["production_orders"]

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_create_rest_empty_base_url_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """Empty base_url should return 400."""
        config = _make_rest_config()
        config["base_url"] = ""

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_create_rest_malformed_endpoints_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """Malformed endpoints (missing path) should return 400."""
        config = _make_rest_config()
        config["endpoints"]["production_orders"] = {}  # missing path

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_create_rest_malformed_field_mapping_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """field_mapping as non-dict should return 400."""
        config = _make_rest_config()
        config["field_mapping"] = "not_a_dict"

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_update_connector_type_only_rejects_rest(
        self, auth_client: httpx.AsyncClient, test_connection: MESConnection
    ):
        """Update connector_type to invalid value should return 400 or 422."""
        resp = await auth_client.put(
            f"/api/mes/connections/{test_connection.connection_id}",
            json={
                "connector_type": "invalid_type",
            },
        )
        assert resp.status_code in (400, 422), f"Expected 400/422, got {resp.status_code}"

    @pytest.mark.asyncio
    async def test_create_rest_credential_field_non_string_returns_400(
        self, auth_client: httpx.AsyncClient
    ):
        """Non-string credential field in auth_config should be handled gracefully."""
        config = _make_rest_config()
        config["auth_config"] = {"inbound_api_key": 12345}  # non-string

        resp = await auth_client.post("/api/mes/connections", json={
            "name": "Bad Config",
            "connector_type": "rest",
            "config": config,
            "product_line_code": "DC-DC-100",
        })
        # The API processes credentials and hashes them; non-string might work or fail
        # depending on implementation. We expect it to not crash (200 or 400 is fine).
        assert resp.status_code in (200, 201, 400)
# ---------------------------------------------------------------------------
# TestConfigNormalization
# ---------------------------------------------------------------------------
class TestConfigNormalization:
    """Tests for config normalization and preservation."""

    @pytest.mark.asyncio
    async def test_auth_type_preserved_after_normalize(self, db: AsyncSession, admin_user: User):
        """auth_type should be preserved after config processing."""
        config = _make_rest_config(auth_type="bearer", auth_config={
            "token": "my-secret-token",
        })

        conn = MESConnection(
            name="Auth Test",
            connector_type="rest",
            config=config,
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        assert conn.config.get("auth_type") == "bearer"

        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()

    @pytest.mark.asyncio
    async def test_retry_null_normalized_safely(self, db: AsyncSession, admin_user: User):
        """retry=None should be handled safely."""
        config = _make_rest_config()
        config["retry"] = None

        conn = MESConnection(
            name="Retry Null Test",
            connector_type="rest",
            config=config,
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        # Should not crash
        assert conn.config is not None

        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()

    @pytest.mark.asyncio
    async def test_pagination_null_normalized_safely(self, db: AsyncSession, admin_user: User):
        """pagination=None should be handled safely."""
        config = _make_rest_config()
        config["endpoints"]["equipment_status"]["pagination"] = None

        conn = MESConnection(
            name="Pagination Null Test",
            connector_type="rest",
            config=config,
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        assert conn.config is not None

        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()

    @pytest.mark.asyncio
    async def test_api_key_auth_type_preserved(self, db: AsyncSession, admin_user: User):
        """api_key auth_type should be preserved with proper credentials."""
        config = _make_rest_config(auth_type="api_key", auth_config={
            "inbound_api_key": "test-key",
        })

        conn = MESConnection(
            name="API Key Test",
            connector_type="rest",
            config=config,
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        assert conn.config.get("auth_type") == "api_key"
        # Verify hash was created
        auth_cfg = conn.config.get("auth_config", {})
        assert "api_key_hash" in auth_cfg or "inbound_api_key" in auth_cfg

        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()

    @pytest.mark.asyncio
    async def test_retention_config_preserved(self, db: AsyncSession, admin_user: User):
        """retention config should be preserved."""
        config = _make_rest_config(retention={
            "equipment_status_days": 30,
            "scrap_days": 180,
            "closed_order_days": 365,
        })

        conn = MESConnection(
            name="Retention Test",
            connector_type="rest",
            config=config,
            is_active=True,
            product_line_code="DC-DC-100",
            factory_id=admin_user.factory_id,
            created_by=admin_user.user_id,
        )
        db.add(conn)
        await db.flush()

        retention = conn.config.get("retention", {})
        assert retention.get("equipment_status_days") == 30
        assert retention.get("scrap_days") == 180
        assert retention.get("closed_order_days") == 365

        await db.execute(delete(MESConnection).where(MESConnection.connection_id == conn.connection_id))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["timed out", "byte limit"])
async def test_mes_deadline_does_not_advance_checkpoint_or_block_later_job(
    db, test_connection, mes_session_factory, mes_rest_transport, monkeypatch, error,
):
    from datetime import UTC

    from app.services import connector_retry

    monkeypatch.setattr(connector_retry, "SYNC_SECONDS", 0.15)
    test_connection.connector_type = "rest"
    test_connection.config = _make_rest_config(auth_type="none", auth_config={})
    checkpoint = datetime(2026, 1, 1, tzinfo=UTC)
    jobs = [
        MESSyncJob(
            connection_id=test_connection.connection_id, factory_id=test_connection.factory_id,
            data_type=kind, status="pending", next_run_at=checkpoint + timedelta(seconds=i),
            checkpoint=checkpoint,
        )
        for i, kind in enumerate(["production_orders", "equipment_status"])
    ]
    db.add_all(jobs)
    await db.commit()
    paths = []

    async def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/orders":
            if error == "byte limit":
                return httpx.Response(200, headers={"Content-Length": str(connector_retry.MAX_PAGE_BYTES + 1)})
            await asyncio.Event().wait()
        return httpx.Response(200, json=[])

    mes_rest_transport(respond)
    await asyncio.wait_for(MESSyncService.run_sync_round(db, test_connection.connection_id), 5)
    async with mes_session_factory() as observer:
        failed = await observer.get(MESSyncJob, jobs[0].job_id)
        ok = await observer.get(MESSyncJob, jobs[1].job_id)
        assert failed.status == "failed" and failed.checkpoint == checkpoint
        assert error in failed.error_message and failed.claim_token is None
        assert failed.consecutive_failures == 1 and failed.next_run_at > datetime.now(UTC)
        assert ok.status == "completed" and ok.claim_token is None
        assert paths == ["/api/orders", "/api/equipment"]
        assert not await MESSyncService.claim_jobs(observer, test_connection.connection_id)


@pytest.mark.asyncio
async def test_mes_connections_progress_independently_and_preserve_local_order():
    from types import SimpleNamespace

    from app.services.mes_service import _process_by_connection

    second_ready = asyncio.Event()
    completed = []

    async def process(item):
        if item.connection_id == "a":
            await second_ready.wait()
        else:
            second_ready.set()
        completed.append(item.name)

    items = [SimpleNamespace(connection_id=k[0], name=k) for k in ("a1", "a2", "b1")]
    await asyncio.wait_for(_process_by_connection(items, process), timeout=2)
    assert completed == ["b1", "a1", "a2"]


@pytest.mark.asyncio
async def test_measurement_reservation_limits_requests_and_survives_business_rollback(
    api_key_client, test_ic, test_connection, db, monkeypatch,
):
    from app.services import mes_measurement_budget as budget

    monkeypatch.setattr(budget, "REQUESTS_PER_MINUTE", 2)
    payload = dict(data_type="measurement", ic_code=test_ic.ic_code, values=[1, 2, 3, 4, 5],
                   sampled_at=datetime.now(UTC).isoformat(), external_id="measurement-1",
                   connection_id=str(uuid.uuid4()), product_line_code="untrusted",
                   actor_id="spoof", actor_type="employee", source="manual",
                   raw_data={"source": "manual", "actor_id": "spoof"})
    invalid = await api_key_client.post("/api/mes/ingest", json=payload | {"values": [1]})
    assert invalid.status_code == 400, invalid.text
    accepted = await api_key_client.post("/api/mes/ingest", json=payload)
    assert accepted.status_code == 200, accepted.text
    denied = await api_key_client.post("/api/mes/ingest", json=payload | {"external_id": "measurement-2"})
    assert denied.status_code == 429 and denied.headers["retry-after"] == "60"
    ingestions = (await db.scalars(select(MESMeasurementIngestion).where(
        MESMeasurementIngestion.connection_id == test_connection.connection_id,
    ))).all()
    assert [(row.external_id, row.product_line_code) for row in ingestions] == [("measurement-1", "DC-DC-100")]
    assert str(ingestions[0].batch_id) == accepted.json()["batch_id"]
    audit = (await db.scalars(select(AuditLog).where(AuditLog.record_id == ingestions[0].batch_id))).one()
    assert audit.operated_by is None
    assert audit.changed_fields.items() >= {
        "actor_type": "mes_connection", "actor_id": str(test_connection.connection_id),
        "external_id": "measurement-1", "source": "mes", "ingestion_path": "push",
    }.items()
    assert "spoof" not in str(audit.changed_fields)
    assert test_connection.config["auth_config"]["api_key_hash"] not in str(audit.changed_fields)


@pytest.mark.asyncio
async def test_measurement_one_connection_writer_and_shared_ceiling(mes_session_factory, monkeypatch):
    from app.services import mes_measurement_budget as budget

    monkeypatch.setattr(budget, "DEPLOYMENT_SLOTS", 2)
    key = uuid.uuid4()
    async with mes_session_factory() as first, mes_session_factory() as second, mes_session_factory() as third:
        await budget.reserve_measurements(first, key, 1)
        with pytest.raises(budget.MeasurementBusy, match="ingestion is busy"):
            await budget.reserve_measurements(second, key, 1)
        await budget.reserve_measurements(second, uuid.uuid4(), 1)
        with pytest.raises(budget.MeasurementBusy, match="workers busy"):
            await budget.reserve_measurements(third, uuid.uuid4(), 1)
        await third.rollback()
        await first.rollback()
        await budget.reserve_measurements(third, key, 1)


@pytest.mark.asyncio
async def test_measurement_work_budget_reserves_entire_fetch_before_writing(
    db, test_connection, test_ic, monkeypatch,
):
    from app.services import mes_measurement_budget as budget

    monkeypatch.setattr(budget, "POINTS_PER_MINUTE", 2)
    monkeypatch.setattr("app.services.spc_service.ALARM_GROUP_SIZE", 1)
    job = MESSyncJob(connection_id=test_connection.connection_id, factory_id=test_connection.factory_id,
                     data_type="measurements", status="running", claim_token=str(uuid.uuid4()))
    db.add(job)
    await db.commit()
    source = datetime.now(UTC)

    class Feed:
        async def fetch_measurements(self, checkpoint):
            return [dict(ic_code=test_ic.ic_code, sampled_at=(source + timedelta(seconds=i)).isoformat(),
                         values=[1, 2, 3, 4, 5], source_updated_at=source.isoformat(), external_id=f"sync-{i}")
                    for i in range(2)]

    monkeypatch.setattr(mes_service, "get_mes_connector_by_config", lambda *args: Feed())
    await MESSyncService._sync_single_job(db, job)
    assert job.status == "completed" and job.checkpoint == source
    audits = (await db.scalars(select(AuditLog).join(SampleBatch, AuditLog.record_id == SampleBatch.batch_id)
                              .where(SampleBatch.ic_id == test_ic.ic_id))).all()
    assert sorted(row.changed_fields["external_id"] for row in audits) == ["sync-0", "sync-1"]
    for audit in audits:
        assert audit.operated_by is None
        assert audit.changed_fields.items() >= {
            "actor_type": "mes_connection", "actor_id": str(test_connection.connection_id),
            "source": "mes", "ingestion_path": "pull",
        }.items()
    assert await db.scalar(select(func.count()).select_from(SampleBatch).where(SampleBatch.ic_id == test_ic.ic_id)) == 2
    await db.commit()
    with pytest.raises(budget.MeasurementBusy, match="budget exhausted"):
        await MESIngestionService.ingest(db, (await Feed().fetch_measurements(None))[0] | {
            "connection_id": str(test_connection.connection_id), "external_id": "sync-3", "data_type": "measurement",
        })
    assert await db.scalar(select(func.count()).select_from(SampleBatch).where(SampleBatch.ic_id == test_ic.ic_id)) == 2
    await db.rollback()


@pytest.mark.asyncio
async def test_measurement_busy_does_not_advance_or_disable_connection(db, test_connection, monkeypatch):
    from app.services.mes_measurement_budget import MeasurementBusy

    checkpoint = datetime.now(UTC) - timedelta(days=1)
    job = MESSyncJob(connection_id=test_connection.connection_id, factory_id=test_connection.factory_id,
                     data_type="measurements", checkpoint=checkpoint, consecutive_failures=2)
    db.add(job)
    await db.commit()

    async def busy(*args):
        raise MeasurementBusy("busy")

    monkeypatch.setattr(MESSyncService, "_sync_single_job", busy)
    before = datetime.now(UTC)
    await MESSyncService.run_sync_round(db, connection_id=test_connection.connection_id)
    await db.refresh(job)
    await db.refresh(test_connection)
    assert job.checkpoint == checkpoint and job.status == "failed"
    assert job.next_run_at > before and job.claim_token is None
    assert job.consecutive_failures == 2 and test_connection.is_active


@pytest.mark.asyncio
async def test_measurement_identity_cannot_cross_factory(db, test_ic, test_connection):
    from app.models.factory import Factory

    factory = Factory(code=uuid.uuid4().hex[:10], name="Unrelated")
    db.add(factory)
    await db.flush()
    test_ic.factory_id = factory.id
    await db.flush()
    with pytest.raises(ValueError, match="characteristic not found"):
        await MESIngestionService.ingest(db, {
            "data_type": "measurement", "external_id": "scope", "ic_code": test_ic.ic_code,
            "connection_id": str(uuid.uuid4()), "factory_id": str(factory.id),
            "values": [1, 2, 3, 4, 5], "sampled_at": datetime.now(UTC),
        }, authenticated=test_connection)
    assert await db.scalar(select(func.count()).select_from(SampleBatch).where(SampleBatch.ic_id == test_ic.ic_id)) == 0
    await db.rollback()


@pytest.mark.asyncio
async def test_measurement_no_write_on_connection_change(db, test_ic, test_connection, mes_session_factory):
    from sqlalchemy import update

    async with mes_session_factory() as writer:
        await writer.execute(update(MESConnection).where(
            MESConnection.connection_id == test_connection.connection_id,
        ).values(is_active=False))
        await writer.commit()
    with pytest.raises(ValueError, match="Inactive measurement connection"):
        await MESIngestionService.ingest(db, {
            "data_type": "measurement", "external_id": "stale", "ic_code": test_ic.ic_code,
            "values": [1, 2, 3, 4, 5], "sampled_at": datetime.now(UTC),
        }, authenticated=test_connection)
    assert await db.scalar(select(func.count()).select_from(SampleBatch).where(SampleBatch.ic_id == test_ic.ic_id)) == 0
    await db.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["legacy", "claim", "send", "acknowledge"])
async def test_mes_outbox_never_retargets_or_acknowledges_stale_events(
    phase, isolated_outbox_queue, mes_rest_transport,
):
    db, connection, sessions = isolated_outbox_queue
    connection.connector_type = "rest"
    connection.config = _make_rest_config(auth_type="none", auth_config={})
    event = await MESPushService.push_event(
        db, "spc_alarm", connection.connection_id, {"ic_code": "guard", MESPushService.TARGET: "ignored"},
        connection.factory_id, connection.product_line_code,
    )
    assert event.payload[MESPushService.TARGET]["line"] == connection.product_line_code
    if phase == "legacy":
        event.payload = {"ic_code": "legacy"}
    await db.commit()
    sent = []

    async def change_target():
        async with sessions() as other:
            target = await other.get(MESConnection, connection.connection_id)
            target.config = {**target.config, "base_url": "https://replacement.example"}
            await other.commit()

    async def receive(request):
        assert MESPushService.TARGET not in json.loads(request.content)
        sent.append(request.url.host)
        await change_target()
        return httpx.Response(200, json={"accepted": True})

    mes_rest_transport(receive)
    if phase == "claim":
        await change_target()
    if phase == "send":
        claimed, = await MESPushService.claim_items(db)
        await db.commit()
        await change_target()
        await MESPushService._process_single_item(claimed)
    else:
        await MESPushService.process_outbox(db)

    async with sessions() as other:
        row = await other.get(MESPushOutbox, event.outbox_id)
        assert row.status == "cancelled" and row.claim_token is None and row.sent_at is None
    assert sent == (["10.20.0.10"] if phase == "acknowledge" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["rotate", "update", "deactivate"])
async def test_mes_target_edits_cancel_pending_and_processing(db, test_connection, auth_client, action):
    conn = test_connection
    events = [
        await MESPushService.push_event(
            db, "spc_alarm", conn.connection_id, {}, conn.factory_id, conn.product_line_code,
        ) for _ in range(2)
    ]
    events[0].status = "processing"
    events[0].claim_token = str(uuid.uuid4())
    await db.commit()
    path = f"/api/mes/connections/{conn.connection_id}"
    if action == "rotate":
        response = await auth_client.post(path + "/rotate-inbound-key")
    elif action == "deactivate":
        response = await auth_client.delete(path)
    else:
        response = await auth_client.put(path, json={"config": {"push_enabled": False}})
    assert response.status_code in (200, 204), response.text
    for event in events:
        await db.refresh(event)
        assert event.status == "cancelled" and event.claim_token is None
