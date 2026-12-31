"""Real PostgreSQL admission across workers and tenants."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.agent_runtime import attachment_scan_queue as queue
from app.services.agent_runtime.clamav_scan import ScannerBusy

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def _tenant(engine, tenant_id):
    return AsyncSession(engine, info={"tenant_binding": SimpleNamespace(tenant_id=tenant_id)})


async def test_one_position_per_tenant_and_bounded_cross_worker_turns(db, monkeypatch):
    monkeypatch.setattr(queue, "MAX_TENANTS", 2)
    monkeypatch.setattr(queue, "WAIT_SECONDS", 4)
    first, second, third = uuid4(), uuid4(), uuid4()
    waiting, started, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def watch_wait(conn, cursor, statement, *args):
        if "pg_advisory_xact_lock(" in statement and "agent-scan/turn" in statement:
            waiting.set()

    async def next_tenant():
        async with _tenant(db.bind, second) as worker, queue.scan_turn(worker):
            started.set()
            await asyncio.wait_for(done.wait(), 5)

    async with _tenant(db.bind, first) as a, _tenant(db.bind, first) as another, _tenant(db.bind, third) as c:
        async with queue.scan_turn(a):
            with pytest.raises(ScannerBusy):
                async with queue.scan_turn(another):
                    pytest.fail("a tenant queued behind itself")
            event.listen(db.bind.sync_engine, "before_cursor_execute", watch_wait)
            try:
                job = asyncio.create_task(next_tenant())
                await asyncio.wait_for(waiting.wait(), 3)
            finally:
                event.remove(db.bind.sync_engine, "before_cursor_execute", watch_wait)
            assert not started.is_set()
            with pytest.raises(ScannerBusy):
                async with queue.scan_turn(c):
                    pytest.fail("exceeded the deployment queue limit")
        await asyncio.wait_for(started.wait(), 3)
        done.set()
        await job
        async with queue.scan_turn(c):
            pass


async def test_scanner_seconds_accumulate_across_workers_without_charging_other_tenants(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS", 60)
    clock = iter([0, 60, 60, 120, 120, 121])
    monkeypatch.setattr(queue, "monotonic", lambda: next(clock))
    owner = uuid4()
    for _ in range(2):
        async with _tenant(db.bind, owner) as worker, queue.scan_turn(worker):
            pass
    async with _tenant(db.bind, owner) as worker:
        with pytest.raises(ScannerBusy):
            async with queue.scan_turn(worker):
                pytest.fail("scanner budget exhausted")
    async with _tenant(db.bind, uuid4()) as other, queue.scan_turn(other):
        pass


async def test_cancelled_scan_keeps_precharge_but_releases_turn(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(queue, "TENANT_SECONDS", 60)
    owner = uuid4()
    with pytest.raises(asyncio.CancelledError):
        async with _tenant(db.bind, owner) as a, queue.scan_turn(a):
            raise asyncio.CancelledError
    async with _tenant(db.bind, owner) as same:
        with pytest.raises(ScannerBusy):
            async with queue.scan_turn(same):
                pytest.fail("cancellation refunded time")
    async with _tenant(db.bind, uuid4()) as b, queue.scan_turn(b):
        pass


async def test_queue_timeout_frees_waiter_position(db, monkeypatch):
    monkeypatch.setattr(queue, "WAIT_SECONDS", 0.08)
    async with _tenant(db.bind, uuid4()) as a, _tenant(db.bind, uuid4()) as b:
        async with queue.scan_turn(a):
            with pytest.raises(ScannerBusy):
                async with queue.scan_turn(b):
                    pytest.fail("a timed-out waiter must never start")
        async with queue.scan_turn(b):
            pass
