"""IQC-01 and IQC-18 through receipt, inspection and authorization entry points."""

import asyncio
from datetime import date
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.tenant_utils import set_search_path_sql
from app.main import app
from app.models.audit import AuditLog
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier
from app.models.iqc_inspection import IqcInspection
from app.models.tenant import Tenant

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

INSPECTIONS = "/api/iqc/inspections"
DENIED = {403, 404}
REJECTED = {400, 409, 412, 422}


def result(reply):
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


def inspection_path(inspection):
    return f"{INSPECTIONS}/{inspection.inspection_id}"


async def seed_purchase(case, *, received_at=date(2026, 10, 31)):
    connection = ERPConnection(
        name="PV-42 ERP", connector_type="rest", is_active=True,
        product_line_code=case.product_line_code, factory_id=UUID(case.factory_id), created_by=case.manager_id,
    )
    case.db.add(connection)
    await case.db.flush()
    case.db.add(ERPSupplier(
        connection_id=connection.connection_id, external_id=case.supplier_no, supplier_code=case.supplier_no,
        name="密封圈供应商 A", openqms_supplier_id=UUID(case.supplier_id), link_status="linked",
        product_line_code=case.product_line_code, factory_id=UUID(case.factory_id),
    ))
    purchase = ERPPurchaseOrder(
        connection_id=connection.connection_id, external_id="PO-PV42-20/10",
        po_number="PO-PV42-20", line_number="10", supplier_code=case.supplier_no, material_code=case.part_no,
        quantity=500, received_quantity=500, delivery_date=date(2026, 10, 31), actual_delivery_date=received_at,
        status="completed", lot_no="L1120", product_line_code=case.product_line_code, factory_id=UUID(case.factory_id),
        erp_raw_data={
            "approved_supply_scope": {
                "reference": "ASL-PV42-SZ-B", "manufacturing_site": "苏州制造点",
                "factory_id": case.factory_id, "product_line_code": case.product_line_code,
                "part_revision": "B", "effective_from": "2026-10-01", "effective_to": "2026-10-31",
            },
        },
    )
    case.db.add(purchase)
    await case.db.flush()
    return purchase


async def receive(case, purchase, *, receipt="GR-PV42-01", actor="inspector", **overrides):
    # The existing create route is also the intake boundary. Receipt/source fields
    # below describe traceability that this gate expects the contract to expose.
    payload = case.create_payload(
        supplier_site="苏州制造点", part_revision="B", erp_purchase_order_id=str(purchase.po_id),
        purchase_order_no=purchase.po_number, purchase_order_line=purchase.line_number,
        receipt_no=receipt, receipt_line="10",
    ) | overrides
    return await case.api.post(
        INSPECTIONS, json=payload,
        headers=getattr(case, actor) | {"Idempotency-Key": f"{case.supplier_no}-{receipt}-10"},
    )


async def test_iqc01_receipt_creates_one_traceable_waiting_inspection(iqc_case):
    case = iqc_case
    purchase = await seed_purchase(case)
    first = result(await receive(case, purchase))
    replay = result(await receive(case, purchase))
    assert replay["inspection_id"] == first["inspection_id"]
    record = result(await case.api.get(f"{INSPECTIONS}/{first['inspection_id']}", headers=case.viewer))
    assert (record["status"], record["lot_no"], record["lot_qty"]) == ("pending", "L1120", 500)
    assert (record["supplier_id"], record["product_line_code"], record["part_no"]) == (
        case.supplier_id, case.product_line_code, case.part_no,
    )
    source = record.get("receipt_source")
    assert isinstance(source, dict), record
    assert (source["purchase_order_no"], source["purchase_order_line"], source["receipt_no"]) == (
        purchase.po_number, purchase.line_number, "GR-PV42-01",
    )
    assert (source["supplier_site"], source["part_revision"], source["factory_id"]) == (
        "苏州制造点", "B", case.factory_id,
    )
    rows = result(await case.api.get(INSPECTIONS, headers=case.viewer, params={"keyword": "L1120"}))
    assert [item["inspection_id"] for item in rows["items"]] == [first["inspection_id"]]


async def test_iqc01_two_receipts_for_one_manufacturing_lot_remain_separate(iqc_case):
    purchase = await seed_purchase(iqc_case)
    first = result(await receive(iqc_case, purchase, lot_qty=300))
    second = result(await receive(iqc_case, purchase, receipt="GR-PV42-02", lot_qty=200))
    assert first["inspection_id"] != second["inspection_id"]
    rows = result(await iqc_case.api.get(INSPECTIONS, headers=iqc_case.viewer, params={"keyword": "L1120"}))
    assert rows["total"] == 2
    assert {item["receipt_source"]["receipt_no"] for item in rows["items"]} == {"GR-PV42-01", "GR-PV42-02"}
    assert sum(item["lot_qty"] for item in rows["items"]) == 500


@pytest.mark.parametrize("mismatch", [
    {"supplier_site": "无锡制造点"},
    {"part_revision": "A"},
    {"inspection_date": "2026-11-01"},
    {"lot_no": None},
])
async def test_iqc01_mismatched_or_unidentified_receipt_stays_under_hold(iqc_case, mismatch):
    receipt_day = date.fromisoformat(mismatch.get("inspection_date", "2026-10-31"))
    purchase = await seed_purchase(iqc_case, received_at=receipt_day)
    created = result(await receive(iqc_case, purchase, **mismatch))
    record = result(await iqc_case.api.get(f"{INSPECTIONS}/{created['inspection_id']}", headers=iqc_case.viewer))
    assert record["receipt_source"]["verification_status"] == "pending_verification"
    assert record["inventory_disposition"]["available_qty"] == 0
    assert not record["judged_by"]


async def test_iqc01_identification_correction_keeps_original_receipt_and_actor(iqc_case):
    purchase = await seed_purchase(iqc_case)
    pending = result(await receive(iqc_case, purchase, lot_no=None))
    path = f"{INSPECTIONS}/{pending['inspection_id']}"
    corrected = result(await iqc_case.api.put(path, headers=iqc_case.engineer, json={
        "lot_no": "L1120", "receipt_verification_evidence": "GR-PV42-01-PACKING-LABEL",
        "reason": "仓库补充供应商外箱批号和收货签单",
    }))
    assert corrected["lot_no"] == "L1120"
    assert corrected["receipt_source"]["receipt_no"] == "GR-PV42-01"
    history = list(await iqc_case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == IqcInspection.__tablename__, AuditLog.record_id == UUID(pending["inspection_id"]),
    )))
    assert any(
        row.operated_by == iqc_case.engineer_id and "GR-PV42-01-PACKING-LABEL" in str(row.changed_fields)
        for row in history
    )


async def test_iqc18_list_restricts_scope_and_the_owned_inspection_is_readable(iqc_case):
    case = iqc_case
    owned = await case.add_inspection()
    await case.add_inspection(product_line_code=case.other_line_code)
    await case.add_inspection(product_line_code=case.other_factory_line_code, factory_id=UUID(case.other_factory_id))
    listing = result(await case.api.get(INSPECTIONS, headers=case.viewer))
    assert listing["total"] == 1 and listing["items"][0]["inspection_id"] == str(owned.inspection_id)
    detail = result(await case.api.get(inspection_path(owned), headers=case.viewer))
    assert detail["lot_no"] == owned.lot_no and detail["product_line_code"] == case.product_line_code
    for actor, params in (
        (case.viewer, {"product_line_code": case.other_line_code}),
        (case.viewer, {"factory_id": case.other_factory_id}),
    ):
        denied = await case.api.get(INSPECTIONS, headers=actor, params=params)
        assert denied.status_code in DENIED, denied.text


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize(("action", "initial_state", "initial_result", "body"), [
    ("detail", "pending", "pending", None),
    ("start", "pending", "pending", None),
    ("judge", "inspecting", "pending", {"inspection_result": "rejected", "defect_qty": 2, "sample_qty": 80}),
    ("concession", "judged", "rejected", {"reason": "来料授权使用记录"}),
    ("request-reinspect", "judged", "rejected", None),
    ("trigger-scar", "judged", "rejected", None),
])
async def test_iqc18_known_direct_requests_recheck_product_line_and_factory(
    iqc_case, actor, action, initial_state, initial_result, body,
):
    case = iqc_case
    row = await case.add_inspection(status=initial_state, inspection_result=initial_result)
    path = inspection_path(row)
    headers = getattr(case, actor)
    if action == "detail":
        denied = await case.api.get(path, headers=headers)
    else:
        denied = await case.api.post(f"{path}/{action}", headers=headers, json=body)
    await case.db.refresh(row)
    assert (row.status, row.inspection_result, row.linked_scar_id) == (initial_state, initial_result, None)
    assert denied.status_code in DENIED, f"{action} returned {denied.status_code}: {denied.text}"
    children = list(await case.db.scalars(select(IqcInspection).where(IqcInspection.parent_inspection_id == row.inspection_id)))
    assert children == []


@pytest.mark.parametrize("actor", ["inspector", "engineer", "viewer", "warehouse"])
async def test_iqc18_only_quality_approvers_may_judge_after_data_entry(iqc_case, actor):
    row = await iqc_case.add_inspection(material_id=None)
    denied = await iqc_case.api.post(
        f"{inspection_path(row)}/judge", headers=getattr(iqc_case, actor),
        json={"inspection_result": "rejected", "defect_qty": 2, "sample_qty": 80},
    )
    await iqc_case.db.refresh(row)
    assert (denied.status_code, row.status, row.judged_by) == (403, "inspecting", None), denied.text
    audit = await iqc_case.db.scalar(select(AuditLog).where(AuditLog.record_id == row.inspection_id))
    assert audit is None


async def test_iqc18_concurrent_quality_decisions_leave_one_verdict_and_audit(iqc_committed_case):
    case = iqc_committed_case
    row = await case.add_inspection(material_id=None, defect_qty=2)
    await case.db.commit()
    decision = {"inspection_result": "rejected", "defect_qty": 2, "sample_qty": 80, "reason": "抽样发现 2 件不合格"}
    responses = await asyncio.gather(*(
        case.api.post(f"{inspection_path(row)}/judge", json=decision, headers=actor)
        for actor in (case.manager, case.second_manager)
    ))
    await case.db.refresh(row)
    audits = list(await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == IqcInspection.__tablename__, AuditLog.record_id == row.inspection_id,
    )))
    accepted = [reply for reply in responses if reply.is_success]
    rejected = [reply for reply in responses if reply.status_code in REJECTED]
    assert (len(accepted), len(rejected), len(audits)) == (1, 1, 1), {
        "http": [(reply.status_code, reply.text) for reply in responses],
        "persisted_status": row.status, "audit_count": len(audits),
    }
    assert (row.status, row.inspection_result) == ("judged", "rejected")
    assert accepted[0].json()["judged_by"] == str(row.judged_by) == str(audits[0].operated_by)


@pytest.fixture
async def tenant_cases(create_iqc_schema, iqc_case_factory, sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenants, entries = [], []
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://iqc-tenant") as api:
            for label in ("a", "b"):
                slug = f"iqcgate{label}{uuid4().hex[:12]}"
                schema = await create_iqc_schema(slug)
                async with sessionmaker() as setup:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    tenants.append(tenant)
                    setup.add(tenant)
                    await setup.flush()
                    await setup.execute(text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1)))
                    case = await iqc_case_factory(setup, api, tenant)
                    row = await case.add_inspection(material_id=None)
                    await setup.commit()
                    entries.append((case, row))
            yield entries
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_iqc18_tenant_cannot_read_or_decide_other_tenants_inspection(tenant_cases):
    (owner, inspection), (other, _) = tenant_cases
    path = inspection_path(inspection)
    owned = result(await owner.api.get(path, headers=owner.viewer))
    assert owned["lot_no"] == "L1120" and owned["product_line_code"] == owner.product_line_code
    for case, row in tenant_cases:
        listing = result(await case.api.get(INSPECTIONS, headers=case.viewer))
        assert [item["inspection_id"] for item in listing["items"]] == [str(row.inspection_id)]
    foreign = await other.api.get(path, headers=other.manager)
    overridden_tenant = await owner.api.get(path, headers=owner.manager | {"X-Tenant-ID": other.manager["X-Tenant-ID"]})
    unauthorized_judgment = await other.api.post(
        f"{path}/judge", headers=other.manager, json={"inspection_result": "accepted", "sample_qty": 80, "defect_qty": 0},
    )
    assert [foreign.status_code, overridden_tenant.status_code, unauthorized_judgment.status_code] == [404, 403, 404]
    assert result(await owner.api.get(path, headers=owner.manager)) == owned
