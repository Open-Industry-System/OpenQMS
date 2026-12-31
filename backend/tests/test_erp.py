"""Tests for ERP integration -- mock connector, ingestion, traceability, masking,
date coercion, and DAG gating.

Uses per-test isolated engine + session fixtures to avoid asyncpg event-loop
contention (``Future attached to a different loop`` / ``another operation is in
progress``) that occurs when sharing the conftest.py fixtures.

Database-dependent tests require a running PostgreSQL and DATABASE_URL set.

Run:  DATABASE_URL="postgresql+asyncpg://qms:qms_dev_2026@localhost:5432/qms" \
      SECRET_KEY=test-secret-key-not-default \
      pytest backend/tests/test_erp.py -v
"""
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.config import settings
from app.models.customer_quality import Customer, ShipmentRecord
from app.models.erp import (
    ERPConnection,
    ERPPurchaseOrder,
    ERPShipment,
    ERPSupplier,
    ERPSyncJob,
)
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition
from app.models.supplier import Supplier
from app.models.user import User
from app.services.erp_connector import MockERPConnector
from app.services.erp_service import (
    ERPIngestionService,
    ERPSyncService,
    ERPTraceabilityService,
)


# ---------------------------------------------------------------------------
# Isolated db fixtures — per-test engine + session.
#
# Creating a fresh engine inside each test's event loop avoids asyncpg
# loop-migration errors.  The session is wrapped in a real transaction
# that is always rolled back, giving each test a clean slate.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def erp_db() -> AsyncSession:
    """Yield a fresh async session inside a transaction that is always rolled back."""
    from tests.conftest import _check_db_available
    if not await _check_db_available():
        pytest.skip("Database not available")
    from sqlalchemy.pool import NullPool
    engine = create_async_engine(
        os.environ.get("TEST_DATABASE_URL", settings.DATABASE_URL),
        echo=False, poolclass=NullPool,
    )
    async with engine.connect() as conn:
        async with conn.begin() as tx:
            _sf = async_sessionmaker(
                bind=conn, class_=AsyncSession, expire_on_commit=False
            )
            session = _sf()
            try:
                yield session
            finally:
                await session.close()
                await tx.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def erp_admin(erp_db: AsyncSession) -> User:
    """Create and return a test admin user with a random UUID."""
    from tests.conftest import DEFAULT_FACTORY_ID
    from app.models.factory import Factory
    # Ensure factory exists
    result = await erp_db.execute(
        select(Factory).where(Factory.id == DEFAULT_FACTORY_ID)
    )
    if result.scalar_one_or_none() is None:
        erp_db.add(Factory(id=DEFAULT_FACTORY_ID, code="TEST", name="Test Factory"))
        await erp_db.flush()

    result = await erp_db.execute(
        select(ProductLine).where(ProductLine.code == "DC-DC-100")
    )
    if result.scalar_one_or_none() is None:
        erp_db.add(ProductLine(code="DC-DC-100", name="DC-DC-100", factory_id=DEFAULT_FACTORY_ID))
        await erp_db.flush()

    result = await erp_db.execute(
        select(RoleDefinition).where(RoleDefinition.role_key == "admin")
    )
    role = result.scalar_one_or_none()
    if role is None:
        role = RoleDefinition(
            role_key="admin",
            name_zh="管理员",
            name_en="Admin",
            is_system=True,
            is_active=True,
        )
        erp_db.add(role)
        await erp_db.flush()

    # Ensure the system user exists (FK requirement for created_by on auto-imports)
    from app.config import SYSTEM_USER_ID
    sys_user = await erp_db.get(User, SYSTEM_USER_ID)
    if sys_user is None:
        sys_user = User(
            user_id=SYSTEM_USER_ID,
            username="system",
            display_name="System",
            password_hash="system",
            role_id=role.id,
            legacy_role="admin",
            is_active=True,
            factory_id=DEFAULT_FACTORY_ID,
        )
        erp_db.add(sys_user)
        await erp_db.flush()

    user = User(
        user_id=uuid.uuid4(),
        username=f"test_admin_{uuid.uuid4().hex[:8]}",
        display_name="Test Admin",
        password_hash="hashed",
        role_id=role.id,
        legacy_role="admin",
        is_active=True,
        factory_id=DEFAULT_FACTORY_ID,
    )
    erp_db.add(user)
    await erp_db.flush()
    await erp_db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_connection(
    session: AsyncSession, user: User, name: str = "test"
) -> ERPConnection:
    """Create a mock ERP connection and return it (flushed, not committed)."""
    from tests.conftest import DEFAULT_FACTORY_ID
    conn = ERPConnection(
        name=name,
        connector_type="mock",
        config={},
        created_by=user.user_id,
        product_line_code="DC-DC-100",
        factory_id=DEFAULT_FACTORY_ID,
    )
    session.add(conn)
    await session.flush()
    return conn


# ===========================================================================
# TestMockConnector
# ===========================================================================


class TestMockConnector:
    """MockERPConnector returns valid data for all 9 data types."""

    DATA_TYPES = [
        "suppliers",
        "customers",
        "materials",
        "locations",
        "purchase_orders",
        "sales_orders",
        "inventory_balances",
        "shipments",
        "cost_records",
    ]

    @pytest.mark.parametrize("data_type", DATA_TYPES)
    async def test_mock_returns_list(self, data_type):
        """Each fetch_<data_type> should return a non-empty list of dicts."""
        connector = MockERPConnector({})
        method = getattr(connector, f"fetch_{data_type}")
        since = datetime(2000, 1, 1, tzinfo=timezone.utc)
        items = await method(since)
        assert isinstance(items, list), f"{data_type} did not return a list"
        assert len(items) > 0, f"{data_type} returned empty list"

    @pytest.mark.parametrize("data_type", DATA_TYPES)
    async def test_mock_items_have_external_id(self, data_type):
        """Each returned item must contain 'external_id'."""
        connector = MockERPConnector({})
        method = getattr(connector, f"fetch_{data_type}")
        since = datetime(2000, 1, 1, tzinfo=timezone.utc)
        items = await method(since)
        for item in items:
            assert "external_id" in item, f"{data_type} item missing external_id"


# ===========================================================================
# TestIngestion
# ===========================================================================


class TestIngestion:
    """Supplier auto-link, PO reference error, shipment creates ShipmentRecord."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("line", ["DC-DC-100", None])
    async def test_supplier_auto_link(self, erp_db: AsyncSession, erp_admin: User, line):
        """A matching number alone never overrides missing product scope."""
        suffix = uuid.uuid4().hex[:8]
        supplier_no = f"SUP-{suffix}"

        # Create an OpenQMS supplier
        supplier = Supplier(
            supplier_no=supplier_no,
            product_scope=line,
            name="Test Supplier",
            short_name="TS",
            status="approved",
            created_by=erp_admin.user_id,
            factory_id=erp_admin.factory_id,
        )
        erp_db.add(supplier)
        await erp_db.flush()

        conn = await _create_connection(erp_db, erp_admin, name="auto-link-test")

        await ERPIngestionService._ingest_suppliers(
            erp_db,
            conn.connection_id,
            {
                "external_id": "SUP-EXT",
                "supplier_code": supplier_no,
                "name": "Test Supplier",
            },
            factory_id=erp_admin.factory_id,
        )

        result = await erp_db.execute(
            select(ERPSupplier).where(
                ERPSupplier.connection_id == conn.connection_id,
                ERPSupplier.supplier_code == supplier_no,
            )
        )
        erp_sup = result.scalar_one()
        if line is None:
            assert erp_sup.link_status == "pending" and erp_sup.openqms_supplier_id is None
        else:
            assert erp_sup.link_status == "linked" and erp_sup.openqms_supplier_id == supplier.supplier_id

    @pytest.mark.asyncio
    async def test_po_reference_error_when_supplier_not_found(
        self, erp_db: AsyncSession, erp_admin: User
    ):
        """PO ingestion with unknown supplier_code sets _reference_errors."""
        conn = await _create_connection(erp_db, erp_admin, name="po-ref-test")

        await ERPIngestionService._ingest_purchase_orders(
            erp_db,
            conn.connection_id,
            {
                "external_id": "PO-1",
                "po_number": "PO-001",
                "line_number": "1",
                "supplier_code": "UNKNOWN-SUP",
                "quantity": 100,
            },
            factory_id=erp_admin.factory_id,
        )

        result = await erp_db.execute(
            select(ERPPurchaseOrder).where(ERPPurchaseOrder.po_number == "PO-001")
        )
        po = result.scalar_one()
        assert po.erp_raw_data is not None
        assert po.erp_raw_data.get("_reference_errors") is not None

    @pytest.mark.asyncio
    async def test_ingest_shipment_creates_shipment_record(
        self, erp_db: AsyncSession, erp_admin: User
    ):
        """Shipment ingestion should create ShipmentRecord and link erp_shipment."""
        # Create customer
        customer = Customer(customer_code="CUST-TEST", name="Test Customer", factory_id=erp_admin.factory_id)
        erp_db.add(customer)
        await erp_db.flush()

        conn = await _create_connection(erp_db, erp_admin, name="shipment-test")

        # Ingest customer first so openqms_customer_id gets linked
        await ERPIngestionService._ingest_customers(
            erp_db,
            conn.connection_id,
            {
                "external_id": "CUST-EXT",
                "customer_code": "CUST-TEST",
                "name": "Test Customer",
            },
            factory_id=erp_admin.factory_id,
        )

        # Ingest shipment
        await ERPIngestionService._ingest_shipments(
            erp_db,
            conn.connection_id,
            {
                "external_id": "SHIP-1",
                "shipment_number": "DN-001",
                "line_number": "1",
                "customer_code": "CUST-TEST",
                "lot_no": "LOT-001",
                "quantity": 50,
                "shipment_date": "2026-06-01",
            },
            factory_id=erp_admin.factory_id,
        )

        # Verify ShipmentRecord created
        result = await erp_db.execute(
            select(ShipmentRecord).where(ShipmentRecord.batch_no == "LOT-001")
        )
        record = result.scalar_one()
        assert record.quantity == 50
        assert record.customer_id == customer.customer_id

        # Verify erp_shipment linked
        ship_result = await erp_db.execute(
            select(ERPShipment).where(ERPShipment.shipment_number == "DN-001")
        )
        ship = ship_result.scalar_one()
        assert ship.link_status == "linked"
        assert ship.openqms_shipment_id == record.shipment_id


# ===========================================================================
# TestTraceability
# ===========================================================================


class TestTraceability:
    @pytest.mark.asyncio
    async def test_traceability_forward(self, erp_db: AsyncSession, erp_admin: User):
        """Forward traceability returns nodes, edges, and gaps."""
        conn = await _create_connection(erp_db, erp_admin, name="trace-test")

        # Create supplier
        await ERPIngestionService._ingest_suppliers(
            erp_db,
            conn.connection_id,
            {
                "external_id": "SUP-EXT",
                "supplier_code": "SUP-001",
                "name": "Supplier A",
            },
            factory_id=erp_admin.factory_id,
        )
        # Create PO
        await ERPIngestionService._ingest_purchase_orders(
            erp_db,
            conn.connection_id,
            {
                "external_id": "PO-EXT",
                "po_number": "PO-001",
                "line_number": "1",
                "supplier_code": "SUP-001",
                "lot_no": "LOT-001",
                "quantity": 100,
            },
            factory_id=erp_admin.factory_id,
        )

        result = await ERPTraceabilityService.query(
            erp_db, "LOT-001", "forward"
        )
        assert len(result["nodes"]) >= 2
        # MES gap is expected since there is no MES data
        assert len(result["gaps"]) >= 1


# ===========================================================================
# TestMasking
# ===========================================================================


class TestMasking:
    # -- helper: plain object with bank_info and tax_id attrs ----------
    @staticmethod
    def _make_supplier(bank_info=None, tax_id=None):
        """Build a lightweight object that _mask_entity recognises as a supplier."""
        sup = type("_FauxSupplier", (), {})()
        sup.bank_info = bank_info
        sup.tax_id = tax_id
        return sup

    def test_supplier_masking_for_viewer(self):
        """Viewer (permission_level=1) sees bank_info='***' and tax_id partially masked."""
        from app.api.erp import _mask_entity

        sup = self._make_supplier(
            bank_info={"account": "1234567890"},
            tax_id="91310000MA1FL2XX3X",
        )
        masked = _mask_entity(sup, 1)  # VIEW level
        assert masked.bank_info == "***"
        assert masked.tax_id == "913100****"

    def test_supplier_no_masking_for_manager(self):
        """Manager (permission_level=4) sees full bank_info and tax_id."""
        from app.api.erp import _mask_entity

        sup = self._make_supplier(
            bank_info={"account": "1234567890"},
            tax_id="91310000MA1FL2XX3X",
        )
        masked = _mask_entity(sup, 4)  # APPROVE level
        assert masked.bank_info == {"account": "1234567890"}
        assert masked.tax_id == "91310000MA1FL2XX3X"

    def test_supplier_masking_for_field_qe(self):
        """field_qe (permission_level=2) also sees masked bank_info and tax_id."""
        from app.api.erp import _mask_entity

        sup = self._make_supplier(
            bank_info={"account": "1234567890"},
            tax_id="91310000MA1FL2XX3X",
        )
        masked = _mask_entity(sup, 2)  # CREATE level
        assert masked.bank_info == "***"
        assert masked.tax_id == "913100****"


# ===========================================================================
# TestDateCoercion
# ===========================================================================


class TestDateCoercion:
    def test_coerce_date_from_string(self):
        result = ERPIngestionService._coerce_date("2026-06-01")
        assert result == date(2026, 6, 1)

    def test_coerce_date_from_date(self):
        d = date(2026, 6, 1)
        assert ERPIngestionService._coerce_date(d) == d

    def test_coerce_date_none(self):
        assert ERPIngestionService._coerce_date(None) is None


# ===========================================================================
# TestDAGGating
# ===========================================================================


class TestDAGGating:
    @pytest.mark.asyncio
    async def test_dag_defers_when_upstream_pending(
        self, erp_db: AsyncSession, erp_admin: User
    ):
        """Phase 2 job should be deferred if Phase 1 jobs are not completed."""
        conn = await _create_connection(erp_db, erp_admin, name="dag-defer-test")

        past = datetime.now(timezone.utc) - timedelta(minutes=5)

        # Create a pending Phase 1 job
        job = ERPSyncJob(
            connection_id=conn.connection_id,
            data_type="suppliers",
            status="pending",
            next_run_at=past,
            factory_id=conn.factory_id,
        )
        erp_db.add(job)

        # Create a pending Phase 2 job that targets the same connection
        job2 = ERPSyncJob(
            connection_id=conn.connection_id,
            data_type="purchase_orders",
            status="pending",
            next_run_at=past,
            factory_id=conn.factory_id,
        )
        erp_db.add(job2)
        await erp_db.flush()

        # Try to run a Phase 2 job (purchase_orders) -- should be deferred
        # because Phase 1 (suppliers) is still pending
        result = await ERPSyncService._run_single_sync_job(
            erp_db, "purchase_orders"
        )
        assert result["status"] == "deferred"

    @pytest.mark.asyncio
    async def test_dag_runs_when_upstream_completed(
        self, erp_db: AsyncSession, erp_admin: User
    ):
        """Phase 2 job should proceed if all Phase 1 jobs are completed."""
        conn = await _create_connection(erp_db, erp_admin, name="dag-proceed-test")

        # Create completed Phase 1 jobs
        for dt in ("suppliers", "customers", "materials", "locations"):
            job = ERPSyncJob(
                connection_id=conn.connection_id,
                data_type=dt,
                status="completed",
                next_run_at=datetime.now(timezone.utc),
                factory_id=conn.factory_id,
            )
            erp_db.add(job)

        # Create a pending Phase 2 job
        job = ERPSyncJob(
            connection_id=conn.connection_id,
            data_type="purchase_orders",
            status="pending",
            next_run_at=datetime.now(timezone.utc),
            factory_id=conn.factory_id,
        )
        erp_db.add(job)
        await erp_db.flush()

        # Run the Phase 2 job -- should NOT be deferred
        result = await ERPSyncService._run_single_sync_job(
            erp_db, "purchase_orders"
        )
        assert result["status"] != "deferred"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["timed out", "byte limit"])
async def test_erp_deadline_yields_to_next_connection(erp_db, erp_admin, monkeypatch, error):
    import asyncio
    from datetime import UTC

    from app.services import connector_retry, erp_service

    monkeypatch.setattr(connector_retry, "SYNC_SECONDS", 0.05)
    slow = await _create_connection(erp_db, erp_admin, "slow")
    normal = await _create_connection(erp_db, erp_admin, "normal")
    checkpoint = datetime(2026, 1, 1, tzinfo=UTC)
    jobs = [
        ERPSyncJob(connection_id=c.connection_id, data_type="suppliers", status="pending",
                   checkpoint=checkpoint, next_run_at=checkpoint + timedelta(seconds=i), factory_id=c.factory_id)
        for i, c in enumerate((slow, normal))
    ]
    erp_db.add_all(jobs)
    await erp_db.flush()
    closed = []

    class TestConnector:
        def __init__(self, connection):
            self.name = connection.name

        async def fetch_suppliers(self, since):
            if self.name == "slow":
                if error == "byte limit":
                    import httpx

                    def respond(request):
                        return httpx.Response(200, headers={"Content-Length": str(connector_retry.MAX_PAGE_BYTES + 1)})

                    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                        return await connector_retry.request_json(client, None, "GET", "https://erp.example")
                await asyncio.Event().wait()
            return []

        async def close(self):
            closed.append(self.name)

    monkeypatch.setattr(erp_service, "get_erp_connector", TestConnector)
    async with AsyncSession(bind=erp_db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint") as db:
        failed = await asyncio.wait_for(ERPSyncService._run_single_sync_job(db, "suppliers"), 3)
        assert failed["status"] == "failed" and error in failed["error"]
        saved = await db.get(ERPSyncJob, jobs[0].job_id)
        assert saved.checkpoint == checkpoint
        assert saved.consecutive_failures == 1 and saved.next_run_at > datetime.now(UTC)
        ok = await ERPSyncService._run_single_sync_job(db, "suppliers")
        assert ok["status"] == "completed" and closed == ["slow", "normal"]


@pytest.mark.asyncio
async def test_connection_probes_share_user_and_tenant_quota(erp_db):
    from types import SimpleNamespace

    from app.services.connector_retry import allow_probe

    user = uuid.uuid4()
    async with AsyncSession(bind=erp_db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint") as db:
        db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
        for _ in range(5):
            assert await allow_probe(db, user)
        assert not await allow_probe(db, user)
        for _ in range(15):
            assert await allow_probe(db, uuid.uuid4())
        assert not await allow_probe(db, uuid.uuid4())
        db.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
        assert await allow_probe(db, user)


@pytest.mark.asyncio
async def test_erp_type_only_update_cannot_activate_mock_http_config(admin_client, db, default_factory, admin_user):
    connection = ERPConnection(
        name="Legacy mock", connector_type="mock", config={"base_url": "http://gateway.example/api"},
        factory_id=default_factory.id, created_by=admin_user.user_id,
    )
    db.add(connection)
    await db.flush()
    url = f"/api/erp/connections/{connection.connection_id}"
    refused = await admin_client.put(url, json={"connector_type": "rest"})
    assert refused.status_code == 400 and "https" in refused.text.lower()
    await db.refresh(connection)
    assert connection.connector_type == "mock"
    repaired = await admin_client.put(url, json={
        "connector_type": "rest", "config": {"base_url": "https://gateway.example/api"},
    })
    assert repaired.status_code == 200
    await db.refresh(connection)
    assert connection.connector_type == "rest" and connection.config["base_url"] == "https://gateway.example/api"


@pytest.mark.asyncio
async def test_erp_changed_connection_discards_inflight_pull(erp_db, erp_admin, monkeypatch):
    from sqlalchemy import update

    from app.services import erp_service

    conn = await _create_connection(erp_db, erp_admin, "changed")
    checkpoint = datetime(2026, 1, 1, tzinfo=timezone.utc)
    job = ERPSyncJob(connection_id=conn.connection_id, data_type="suppliers", status="pending",
                     checkpoint=checkpoint, next_run_at=checkpoint, factory_id=conn.factory_id)
    erp_db.add(job)
    await erp_db.flush()
    async with AsyncSession(bind=erp_db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint") as db:
        class Connector:
            async def fetch_suppliers(self, since):
                await db.execute(update(ERPConnection).where(ERPConnection.connection_id == conn.connection_id)
                                 .values(updated_at=conn.updated_at + timedelta(seconds=1)))
                await db.commit()
                return [dict(external_id="stale", supplier_code="stale", name="stale")]

        monkeypatch.setattr(erp_service, "get_erp_connector", lambda _: Connector())
        result = await ERPSyncService._run_single_sync_job(db, "suppliers")
        assert result["status"] == "failed" and "changed" in result["error"]
        assert (await db.get(ERPSyncJob, job.job_id)).checkpoint == checkpoint
        assert not await db.scalar(select(ERPSupplier).where(ERPSupplier.connection_id == conn.connection_id))
