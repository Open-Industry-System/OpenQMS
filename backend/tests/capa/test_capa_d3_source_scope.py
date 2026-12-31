"""D3 must never persist unscoped source records, even if a parent disagrees."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_current_user, get_db, get_request_scope
from app.main import app
from app.models.capa_d3 import CapaD3ContainmentSnapshot, CapaD3ImportRun
from app.models.erp import ERPConnection, ERPInventoryBalance, ERPShipment, ERPSyncJob
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.spc import InspectionCharacteristic, SPCAlarm
from app.models.supplier import Supplier
from app.services import capa_d3_containment_service as d3
from tests.conftest import _scope_for

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def line_editor(db, capa_d3_setup, monkeypatch):
    capa, user = capa_d3_setup
    owner = await db.get(Factory, capa.factory_id)
    scope = _scope_for(user, owner, [owner.id], pl_mode="EXPLICIT", pl_codes=[capa.product_line_code])
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_request_scope, lambda: scope)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    factory = Factory(code="FAC-D3-OTHER", name="Other factory")
    db.add_all([factory, ProductLine(code="D3-B", name="Other line", factory_id=capa.factory_id)])
    await db.flush()
    # Keep both HTTP routes and the database real. Only skip the subsequent LLM phase.
    monkeypatch.setattr(d3, "generate_impact_report", AsyncMock(return_value={"status": "blocked"}))
    return capa, user, factory.id


async def _import(db, capa, kind, expected_ids):
    await db.flush()
    path = f"/api/capa/{capa.report_id}/d3"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(f"{path}/import", json={})
        assert result.status_code == 200, result.text
        run_id = UUID(result.json()["run_id"])
        current = await client.get(f"{path}/snapshots")
        explicit = await client.get(f"{path}/snapshots", params={"run_id": run_id})
        assert current.status_code == explicit.status_code == 200
    snap = CapaD3ContainmentSnapshot
    payload, count = (await db.execute(
        select(snap.payload, snap.record_count).where(snap.run_id == run_id, snap.snapshot_type == kind)
    )).one()
    assert [row["source_id"] for row in payload] == [str(source_id) for source_id in expected_ids]
    assert count == len(expected_ids)
    for response in (current, explicit):
        matching = [row for row in response.json() if row["snapshot_type"] == kind]
        assert len(matching) == 1
        assert matching[0]["run_id"] == str(run_id)
        assert matching[0]["payload"] == payload
        assert matching[0]["record_count"] == count
    return run_id


@pytest.mark.parametrize("kind", ["inventory", "shipment"])
async def test_erp_import_requires_both_parent_and_fact_in_scope(db, line_editor, kind):
    capa, user, other_factory = line_editor
    local, line = capa.factory_id, capa.product_line_code
    for i, (parent_factory, parent_line, fact_factory, fact_line) in enumerate([
        (local, line, local, line),
        (local, "D3-B", local, "D3-B"),
        (local, "D3-B", local, line),
        (local, line, local, "D3-B"),
        (local, None, local, line),
        (local, line, local, None),
        (other_factory, line, local, line),
        (local, line, other_factory, line),
    ]):
        parent = ERPConnection(
            name=f"ERP-{i}", connector_type="mock", created_by=user.user_id,
            factory_id=parent_factory, product_line_code=parent_line,
        )
        db.add(parent)
        await db.flush()
        scope = dict(connection_id=parent.connection_id, factory_id=fact_factory, product_line_code=fact_line)
        if kind == "inventory":
            fact = ERPInventoryBalance(**scope, material_code="M", lot_no="L", location_code="LOC", quantity=1)
        else:
            fact = ERPShipment(**scope, external_id="S", shipment_number="S", quantity=1)
        db.add(fact)
        if i == 0:
            allowed = fact

    source_id = allowed.balance_id if kind == "inventory" else allowed.erp_shipment_id
    await _import(db, capa, kind, [source_id])


async def test_foreign_or_unassigned_sync_jobs_do_not_shape_shipment_status(db, line_editor):
    capa, user, _ = line_editor
    now = datetime.now(timezone.utc)
    for i, line in enumerate((capa.product_line_code, "D3-B", None)):
        parent = ERPConnection(
            name=f"ERP-{i}", connector_type="mock", created_by=user.user_id,
            factory_id=capa.factory_id, product_line_code=line,
        )
        db.add(parent)
        await db.flush()
        db.add(ERPSyncJob(
            connection_id=parent.connection_id, factory_id=capa.factory_id, data_type="shipments",
            status="completed" if i == 0 else "failed",
            checkpoint=now if i == 0 else None, completed_at=now if i == 0 else None,
        ))
    run_id = await _import(db, capa, "shipment", [])
    run = await db.get(CapaD3ImportRun, run_id)
    assert run.analysis_context["shipment_source_status"] == "verified_zero"


async def test_spc_import_checks_alarm_and_characteristic_scope_and_window(db, line_editor):
    capa, user, other_factory = line_editor
    local, line = capa.factory_id, capa.product_line_code
    now = datetime.now(timezone.utc)
    for i, (ic_factory, ic_line, alarm_factory, age) in enumerate([
        (local, line, local, 0),
        (local, "D3-B", local, 0),
        (other_factory, line, local, 0),
        (local, line, other_factory, 0),
        (local, line, local, 31),
    ]):
        characteristic = InspectionCharacteristic(
            ic_code=f"IC-{i}", product_line=ic_line, factory_id=ic_factory, created_by_id=user.user_id,
            process_name="Assembly", characteristic_name="Width", chart_type="xbar",
        )
        db.add(characteristic)
        await db.flush()
        alarm = SPCAlarm(
            ic_id=characteristic.ic_id, factory_id=alarm_factory, rule_no=1,
            severity="high", triggered_at=now - timedelta(days=age),
        )
        db.add(alarm)
        if i == 0:
            allowed = alarm
    await _import(db, capa, "spc", [allowed.alarm_id])


async def test_iqc_import_keeps_only_unlinked_same_line_inspections(db, line_editor):
    capa, user, other_factory = line_editor
    local, line = capa.factory_id, capa.product_line_code
    for i, (factory, product_line, linked) in enumerate([
        (local, line, None), (local, "D3-B", None), (local, None, None),
        (other_factory, line, None), (local, line, capa.report_id),
    ]):
        supplier = Supplier(
            supplier_no=f"SUP-{i}", factory_id=factory, name="Supplier",
            short_name="SUP", created_by=user.user_id,
        )
        db.add(supplier)
        await db.flush()
        inspection = IqcInspection(
            inspection_no=f"IQC-{i}", factory_id=factory, product_line_code=product_line,
            linked_capa_id=linked, supplier_id=supplier.supplier_id, inspection_result="pass",
        )
        db.add(inspection)
        if i == 0:
            allowed = inspection
    await _import(db, capa, "iqc", [allowed.inspection_id])
