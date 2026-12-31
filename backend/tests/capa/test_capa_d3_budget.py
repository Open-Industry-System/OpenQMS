"""D3 admission must withstand multiple workers, retries and historical rows."""
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.models.audit import AuditLog
from app.models.capa_d3 import CapaD3ContainmentSnapshot, CapaD3ImportRun
from app.services import capa_d3_budget as budget
from app.services import ingest_budget
from app.services.capa_d3_containment_service import import_containment_data

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


async def test_slots_are_nonblocking_cross_connection_and_per_tenant(sessionmaker):
    tenant = SimpleNamespace(tenant_id=uuid.uuid4())
    user = uuid.uuid4()
    async with sessionmaker() as first, sessionmaker() as second, sessionmaker() as third:
        for session in (first, second, third):
            session.info["tenant_binding"] = tenant
        await budget.reserve_import(first, uuid.uuid4(), user)
        with pytest.raises(HTTPException) as busy:
            await budget.reserve_import(second, uuid.uuid4(), user)
        assert (busy.value.status_code, busy.value.detail) == (429, "D3_IMPORT_BUSY")
        await second.rollback()

        await budget.reserve_import(second, uuid.uuid4(), uuid.uuid4())
        with pytest.raises(HTTPException, match="D3_IMPORT_BUSY"):
            await budget.reserve_import(third, uuid.uuid4(), uuid.uuid4())
        await third.rollback()
        third.info["tenant_binding"] = SimpleNamespace(tenant_id=uuid.uuid4())
        await budget.reserve_import(third, uuid.uuid4(), user)
        await third.commit()

        await first.rollback()
        third.info["tenant_binding"] = tenant
        await budget.reserve_import(third, uuid.uuid4(), user)


async def test_rate_counts_rollbacks_without_charging_rejected_user_to_tenant(
    sessionmaker, monkeypatch, isolated_counters,
):
    monkeypatch.setattr(budget, "USER_LIMIT", 2)
    monkeypatch.setattr(budget, "TENANT_LIMIT", 3)
    tenant = SimpleNamespace(tenant_id=uuid.uuid4())
    user = uuid.uuid4()
    async with sessionmaker() as session:
        session.info["tenant_binding"] = tenant
        for _ in range(2):
            await budget.reserve_import(session, uuid.uuid4(), user)
            await session.rollback()
        with pytest.raises(HTTPException) as limited:
            await budget.reserve_import(session, uuid.uuid4(), user)
        assert (limited.value.status_code, limited.value.detail) == (429, "D3_IMPORT_RATE_LIMIT")
        assert limited.value.headers == {"Retry-After": "60"}
        await session.rollback()
        await budget.reserve_import(session, uuid.uuid4(), uuid.uuid4())
        await session.commit()
        with pytest.raises(HTTPException, match="D3_IMPORT_RATE_LIMIT"):
            await budget.reserve_import(session, uuid.uuid4(), uuid.uuid4())

        await session.rollback()
        await session.execute(text("""
            UPDATE public.platform_login_attempts SET expires_at = now() - interval '1 second'
            WHERE key_kind='d3-import' AND key_hash=ANY(:keys)
        """), {"keys": list(isolated_counters)})
        await session.commit()
        await budget.reserve_import(session, uuid.uuid4(), user)


async def test_history_counts_superseded_generations_and_preserves_current(db, capa_d3_setup, monkeypatch):
    capa, user = capa_d3_setup
    monkeypatch.setattr(budget, "MAX_RUNS_PER_CAPA", 2)
    for current in (False, True):
        await budget.reserve_import(db, capa.report_id, user.user_id)
        db.add(CapaD3ImportRun(
            capa_id=capa.report_id, factory_id=capa.factory_id, imported_by=user.user_id,
            analysis_context={}, is_current=current, status="completed", completed_at=datetime.now(timezone.utc),
        ))
        await db.flush()

    with pytest.raises(HTTPException, match="D3_HISTORY_LIMIT") as full:
        await budget.reserve_import(db, capa.report_id, user.user_id)
    assert full.value.status_code == 409 and not full.value.headers
    flags = await db.scalars(select(CapaD3ImportRun.is_current).where(CapaD3ImportRun.capa_id == capa.report_id))
    assert sorted(flags) == [False, True]


@pytest.mark.parametrize("table", ["capa_d3_import_run", "capa_d3_containment_snapshot"])
async def test_post_flush_storage_counts_toast_in_both_d3_and_ingest_limits(db, monkeypatch, table):
    schema = "budget_" + uuid.uuid4().hex
    await db.execute(text(f'CREATE SCHEMA "{schema}"'))
    await db.execute(text(f'SET LOCAL search_path TO "{schema}"'))
    await db.execute(text("CREATE TABLE capa_d3_import_run (context jsonb)"))
    await db.execute(text("CREATE TABLE capa_d3_containment_snapshot (raw jsonb)"))
    initial = await db.scalar(budget._STORAGE)
    monkeypatch.setattr(budget, "MAX_STORAGE_BYTES", initial + 64 * 1024)
    await budget.require_storage(db)
    await db.execute(text(f"""
        INSERT INTO {table}
        SELECT to_jsonb(string_agg(md5(i::text), '')) FROM generate_series(1, 4000) AS i
    """))
    assert await db.scalar(text(f"SELECT pg_relation_size('{table}')")) < 64 * 1024
    with pytest.raises(HTTPException, match="D3_STORAGE_LIMIT") as full:
        await budget.require_storage(db)
    assert full.value.status_code == 409 and not full.value.headers

    monkeypatch.setattr(budget, "MAX_STORAGE_BYTES", initial + 1024**2)
    monkeypatch.setattr(ingest_budget.settings, "INGEST_MAX_STORAGE_BYTES", initial + 64 * 1024)
    with pytest.raises(HTTPException, match="D3_STORAGE_LIMIT"):
        await budget.require_storage(db)
    with pytest.raises(HTTPException, match="INGEST_STORAGE_LIMIT"):
        await ingest_budget.require_storage(db)


async def test_unavailable_counters_fail_closed(db, monkeypatch):
    async def unavailable(*args):
        raise SQLAlchemyError("private error")

    monkeypatch.setattr(budget, "reserve_window", unavailable)
    with pytest.raises(HTTPException) as failure:
        await budget.reserve_import(db, uuid.uuid4(), uuid.uuid4())
    assert (failure.value.status_code, failure.value.detail) == (503, "D3_ADMISSION_UNAVAILABLE")


async def test_storage_rejection_after_promotion_preserves_run_snapshots_and_audit(
    db, capa_d3_imported, monkeypatch,
):
    capa, run, user = capa_d3_imported
    capa_id = capa.report_id
    runs = select(CapaD3ImportRun.run_id, CapaD3ImportRun.is_current).where(CapaD3ImportRun.capa_id == capa_id)
    snapshots = select(CapaD3ContainmentSnapshot.snapshot_id).where(
        CapaD3ContainmentSnapshot.run_id.in_(select(CapaD3ImportRun.run_id).where(CapaD3ImportRun.capa_id == capa_id))
    )
    audits = select(AuditLog.log_id).where(AuditLog.record_id == capa_id, AuditLog.action == "D3_DATA_IMPORTED")
    original = [(run.run_id, True)]
    snapshot_ids = set(await db.scalars(snapshots))
    audit_ids = set(await db.scalars(audits))
    assert len(snapshot_ids) == 4 and len(audit_ids) == 1
    check = budget.require_storage

    async def fill_storage_after_flush(session):
        if len(set(await session.scalars(audits))) == 2:
            assert len(set(await session.scalars(snapshots))) == 8
            monkeypatch.setattr(budget, "MAX_STORAGE_BYTES", 1)
        await check(session)

    monkeypatch.setattr(budget, "require_storage", fill_storage_after_flush)
    with pytest.raises(HTTPException, match="D3_STORAGE_LIMIT"):
        await import_containment_data(db, capa_id, user)
    assert (await db.execute(runs)).all() == original
    assert set(await db.scalars(snapshots)) == snapshot_ids
    assert set(await db.scalars(audits)) == audit_ids
