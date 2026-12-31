"""PostgreSQL regressions for customer, shipment, auditor and safety notification scopes."""
from copy import deepcopy
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan
from app.models.customer_quality import Customer, ShipmentRecord
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.role import RolePermission, UserProductLine
from app.models.special_characteristic import SpecialCharacteristic
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.fixture
async def access(db, admin_client, admin_user, default_factory):
    second, hidden = (Factory(code=uuid4().hex[:8], name=name) for name in ("second", "hidden"))
    db.add_all([second, hidden])
    await db.flush()
    lines = [
        ProductLine(code=uuid4().hex[:10], name="line", factory_id=factory.id)
        for factory in (default_factory, second, default_factory, hidden)
    ]
    db.add_all(lines)
    await db.flush()
    scope = RequestScope(
        FactoryScope([default_factory.id, second.id], default_factory.id), None,
        ProductLineScope("EXPLICIT", [lines[0].code, lines[1].code]), admin_user,
    )
    app.dependency_overrides[get_request_scope] = lambda: scope
    return scope, lines


async def permission(db, scope, module, level):
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == scope.user.role_id, RolePermission.module == module,
    ).values(permission_level=level))


@pytest.fixture
async def deliveries(db, access):
    _, lines = access
    customers = [
        Customer(factory_id=line.factory_id, name="scope-test", customer_code=uuid4().hex[:10])
        for line in (lines[0], lines[1], lines[3])
    ]
    db.add_all(customers)
    await db.flush()
    rows = [
        ShipmentRecord(
            customer_id=customers[0].customer_id, factory_id=line.factory_id,
            product_line_code=line.code, quantity=2, shipment_date=date.today(),
        ) for line in lines
    ]
    db.add_all(rows)
    await db.flush()
    return [f"/api/customers/{customer.customer_id}/shipments" for customer in customers], rows


async def test_customer_parent_and_shipment_page_totals_are_scoped(admin_client, access, deliveries):
    scope, lines = access
    paths, rows = deliveries
    customers = (await admin_client.get("/api/customers?q=scope-test&page_size=1")).json()
    assert customers["total"] == 2 and len(customers["items"]) == 1
    assert (await admin_client.get(paths[2])).status_code == 404
    shipments = (await admin_client.get(paths[0])).json()
    assert shipments["total"] == 1 and shipments["items"][0]["shipment_id"] == str(rows[0].shipment_id)
    scope.pl_scope = ProductLineScope("NONE", None)
    assert (await admin_client.get(paths[0])).json()["total"] == 0
    scope.effective_factory_id = lines[1].factory_id
    assert (await admin_client.get(paths[0])).status_code == 404
    scope.effective_factory_id = None
    scope.factory_scope = FactoryScope([], None)
    assert (await admin_client.get("/api/customers")).json()["total"] == 0


async def test_shipment_edit_delete_and_destination_require_authority(db, admin_client, access, deliveries):
    scope, lines = access
    paths, rows = deliveries
    path = paths[0]
    own = f"{path}/{rows[0].shipment_id}"
    data = {"quantity": 5, "shipment_date": "2026-11-01", "product_line_code": lines[0].code}
    for row in rows[1:]:
        other = f"{path}/{row.shipment_id}"
        assert (await admin_client.put(other, json=data)).status_code == 404
        assert (await admin_client.delete(other)).status_code == 404
    assert (await admin_client.post(paths[2], json=data)).status_code == 404
    assert (await admin_client.put(f"{paths[1]}/{rows[0].shipment_id}", json=data)).status_code == 404
    for denied in (lines[1].code, lines[2].code, lines[3].code, None):
        bad = data | {"product_line_code": denied}
        assert (await admin_client.post(path, json=bad)).status_code in (400, 403)
        assert (await admin_client.put(own, json=bad)).status_code in (400, 403)
    await permission(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.CREATE)
    assert (await admin_client.post(path, json=data)).status_code == 403
    assert (await admin_client.put(own, json=data)).status_code == 403
    assert (await admin_client.delete(own)).status_code == 403
    assert not await db.scalar(select(AuditLog).where(AuditLog.table_name == "shipment_records",
                                                     AuditLog.operated_by == scope.user.user_id))
    for row in rows:
        await db.refresh(row)
        assert row.quantity == 2
    await permission(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.EDIT)
    added = await admin_client.post(path, json=data)
    assert added.status_code == 201, added.text
    edited = await admin_client.put(own, json={"quantity": 3})
    assert edited.json()["quantity"] == 3 and edited.json()["product_line_code"] == lines[0].code
    assert (await admin_client.delete(own)).status_code == 403
    await permission(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.APPROVE)
    assert (await admin_client.delete(own)).status_code == 204
    assert await db.get(ShipmentRecord, UUID(added.json()["shipment_id"])) is not None
    assert (await admin_client.get(path)).json()["total"] == 1


async def test_auditor_directory_requires_shared_active_line_and_factory(db, admin_client, access):
    scope, lines = access
    candidates = []
    for index, line in enumerate([*lines, lines[0], lines[1], lines[0], lines[0]]):
        auditor = User(
            username=uuid4().hex, display_name="auditor", password_hash="unused", role_id=scope.user.role_id, legacy_role="viewer",
            factory_id=line.factory_id, auditor_info={"is_auditor": index != 6}, is_active=index != 7,
            factory_grants_registered=index > 0,
        )
        db.add(auditor)
        await db.flush()
        db.add(UserProductLine(user_id=auditor.user_id, product_line_code=line.code))
        if index in (1, 2, 3, 5, 6, 7):
            factory_id = lines[0].factory_id if index == 5 else line.factory_id
            db.add(UserFactory(user_id=auditor.user_id, factory_id=factory_id))
        candidates.append(str(auditor.user_id))
    await db.flush()

    async def visible():
        records = (await admin_client.get("/api/auditors")).json()
        return set(candidates).intersection(row["user_id"] for row in records)

    assert await visible() == set(candidates[:2])
    scope.effective_factory_id = lines[1].factory_id
    assert await visible() == {candidates[1]}
    scope.pl_scope = ProductLineScope("ALL", None)
    assert await visible() == {candidates[1]}
    scope.pl_scope = ProductLineScope("NONE", None)
    assert not await visible()


async def test_cp_status_requires_each_source_permission_and_scope(db, admin_client, access):
    scope, lines = access
    common = dict(factory_id=lines[0].factory_id, product_line_code=lines[0].code, title="Case")
    doc = FMEADocument(**common, document_no=uuid4().hex, graph_data={"nodes": [], "edges": []},
                       fmea_type="PFMEA", created_by=scope.user.user_id)
    db.add(doc)
    await db.flush()
    cp = ControlPlan(**common, document_no=uuid4().hex, fmea_ref_id=doc.fmea_id)
    db.add(cp)
    await db.flush()
    path = f"/api/special-characteristics/cp-sync-status/{cp.cp_id}"
    for module in (Module.SPECIAL_CHARACTERISTIC, Module.PLANNING, Module.FMEA):
        await permission(db, scope, module, PermissionLevel.NONE)
        assert (await admin_client.get(path)).status_code == 403
        await permission(db, scope, module, PermissionLevel.VIEW)
    assert (await admin_client.get(path)).status_code == 200
    doc.product_line_code = lines[2].code
    await db.flush()
    assert (await admin_client.get(path)).status_code == 404


async def test_safety_receipts_only_for_authorized_notifications_and_preserve_source(db, admin_client, access):
    scope, lines = access
    sc = SpecialCharacteristic(
        sc_code=uuid4().hex[:12], sc_name="target", sc_type="SC", factory_id=lines[0].factory_id,
        product_line_code=lines[0].code, source_node_id="", source_type="PFMEA",
    )
    db.add(sc)
    await db.flush()
    initial = {"notification_type": "safety_circular", "read_by_users": [], "detail": "original"}
    logs = [
        AuditLog(record_id=sc.sc_id, table_name=table, action=action, factory_id=factory_id,
                 changed_fields=deepcopy(initial), operated_by=scope.user.user_id)
        for table, action, factory_id in [
            ("special_characteristics", "SAFETY_SUBMIT", None),
            ("special_characteristics", "UPDATE", None),
            ("users", "SAFETY_SUBMIT", None),
            ("special_characteristics", "SAFETY_SUBMIT", lines[1].factory_id),
        ]
    ]
    db.add_all(logs)
    await db.flush()

    async def read(log):
        return await admin_client.post(f"/api/special-characteristics/audit-logs/{log.log_id}/read")

    for log in logs[1:]:
        assert (await read(log)).status_code == 404
    await permission(db, scope, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.NONE)
    assert (await read(logs[0])).status_code == 403
    await permission(db, scope, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.VIEW)
    scope.pl_scope = ProductLineScope("EXPLICIT", [lines[1].code])
    assert (await read(logs[0])).status_code == 404
    receipts = select(AuditLog).where(AuditLog.record_id == sc.sc_id, AuditLog.action == "SAFETY_READ")
    assert not await db.scalar(receipts)
    scope.pl_scope = ProductLineScope("EXPLICIT", [lines[0].code])
    for _ in range(2):
        assert (await read(logs[0])).status_code == 200
    receipt, = list(await db.scalars(receipts))
    assert receipt.operated_by == scope.user.user_id and receipt.changed_fields["source_log_id"] == str(logs[0].log_id)
    for log in logs:
        await db.refresh(log)
        assert log.changed_fields == initial


@pytest.fixture
async def integrations(db, access):
    from app.models.erp import ERPConnection

    scope, lines = access
    connections = [ERPConnection(
        name=line.code, connector_type="mock", config={}, product_line_code=line.code,
        factory_id=line.factory_id, created_by=scope.user.user_id,
    ) for line in lines]
    db.add_all(connections)
    await db.flush()
    return connections


async def test_dashboard_scopes_connections_jobs_links_and_costs(db, access, integrations, admin_client):
    from sqlalchemy import func

    from app.models.erp import ERPCostRecord, ERPCustomer, ERPSupplier, ERPSyncJob

    scope, lines = access
    categories = ["prevention", "appraisal", "internal_failure", "external_failure"]
    for i, conn in enumerate(integrations):
        base = dict(connection_id=conn.connection_id, factory_id=conn.factory_id)
        db.add(ERPSyncJob(**base, data_type=conn.name, status="completed" if i == 0 else "failed"))
        # Neither an unknown historical line nor a conflicting line inherits access.
        for suffix, code in [("local", conn.product_line_code), ("unknown", None),
                             ("outside", lines[(i + 1) % len(lines)].code)]:
            child = dict(**base, external_id=suffix, product_line_code=code)
            db.add(ERPCustomer(**child, name=suffix, customer_code=suffix, link_status="linked"))
            db.add(ERPSupplier(**child, name=suffix, supplier_code=suffix))
            db.add(ERPCostRecord(
                **child, cost_category=categories[i], amount=10 ** i, cost_type="test",
                record_type="detail", cost_date=func.current_date(),
            ))
    await db.flush()

    async def dashboard():
        resp = await admin_client.get("/api/erp/dashboard")
        assert resp.status_code == 200, resp.text
        return resp.json()

    result = await dashboard()
    assert {r["data_type"] for r in result["sync_health"]} == {lines[0].code, lines[1].code}
    assert result["coq_summary"] == {"prevention": 1, "appraisal": 10}
    assert [k["value"] for k in result["kpis"]] == ["2/2", "1 成功 / 1 失败", "0/2", "2/2", "¥11.00"]
    scope.effective_factory_id = lines[0].factory_id
    assert (await dashboard())["coq_summary"] == {"prevention": 1}
    scope.pl_scope = ProductLineScope("NONE", None)
    result = await dashboard()
    assert not result["kpis"] and not result["sync_health"] and not result["coq_summary"]
    scope.pl_scope = ProductLineScope("ALL", None)
    assert set((await dashboard())["coq_summary"]) == {"prevention", "internal_failure"}
    scope.effective_factory_id = None
    scope.factory_scope = FactoryScope([], None)
    assert not (await dashboard())["coq_summary"]


async def test_erp_customer_link_requires_matching_factory_and_customer_view(
    db, access, integrations, admin_client, deliveries,
):
    from app.models.erp import ERPCustomer
    from app.services.erp_service import ERPIngestionService

    scope, lines = access
    _, rows = deliveries
    conn = integrations[0]
    foreign = await db.scalar(select(Customer).where(Customer.factory_id == lines[1].factory_id))
    local = await db.get(Customer, rows[0].customer_id)
    item = {"external_id": "ext", "customer_code": foreign.customer_code, "name": "name"}
    await ERPIngestionService._ingest_customers(db, conn.connection_id, item, factory_id=conn.factory_id)
    cust = await db.scalar(select(ERPCustomer).where(ERPCustomer.connection_id == conn.connection_id))
    assert not cust.openqms_customer_id and cust.link_status == "pending"
    path = f"/api/erp/customers/{cust.erp_customer_id}/link"
    # Both factories are accessible, but their data cannot be cross-linked.
    assert (await admin_client.post(path, json={"customer_id": str(foreign.customer_id)})).status_code == 404
    payload = {"customer_id": str(local.customer_id)}
    await permission(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.NONE)
    assert (await admin_client.post(path, json=payload)).status_code == 403
    await permission(db, scope, Module.CUSTOMER_QUALITY, PermissionLevel.VIEW)
    scope.pl_scope = ProductLineScope("EXPLICIT", [lines[2].code])
    assert (await admin_client.post(path, json=payload)).status_code == 404
    scope.pl_scope = ProductLineScope("EXPLICIT", [lines[0].code])
    assert (await admin_client.post(path, json=payload)).status_code == 200
    await db.refresh(cust)
    assert cust.openqms_customer_id == local.customer_id


async def test_erp_shipment_rechecks_legacy_links_and_matches_only_same_factory_and_line(
    db, access, integrations, deliveries, monkeypatch,
):
    from app.models.erp import ERPCustomer, ERPShipment
    from app.services import erp_service

    scope, lines = access
    monkeypatch.setattr(erp_service, "SYSTEM_USER_ID", scope.user.user_id)
    conn = integrations[0]
    _, rows = deliveries
    for row in rows:
        row.batch_no = "common"
    foreign = await db.scalar(select(Customer).where(Customer.factory_id == lines[1].factory_id))
    cust = ERPCustomer(
        connection_id=conn.connection_id, factory_id=conn.factory_id, external_id="ext",
        customer_code="code", name="name", product_line_code=conn.product_line_code, openqms_customer_id=foreign.customer_id,
    )
    db.add(cust)
    await db.flush()
    ingest = erp_service.ERPIngestionService._ingest_shipments
    item = dict(external_id="line", customer_code="code", lot_no="common", shipment_number="DN",
                quantity=7, shipment_date=date.today().isoformat())
    await ingest(db, conn.connection_id, item, factory_id=conn.factory_id)
    erp_row = await db.scalar(select(ERPShipment).where(ERPShipment.connection_id == conn.connection_id))
    assert erp_row.openqms_shipment_id is None
    assert not await db.scalar(select(ShipmentRecord).where(ShipmentRecord.customer_id == foreign.customer_id))
    cust.openqms_customer_id = rows[0].customer_id
    await db.flush()
    await ingest(db, conn.connection_id, item, factory_id=conn.factory_id)
    await db.flush()
    for row in rows:
        await db.refresh(row)
    assert [row.quantity for row in rows] == [7, 2, 2, 2]
    assert erp_row.openqms_shipment_id == rows[0].shipment_id
    with pytest.raises(ValueError, match="connection scope"):
        await ingest(db, conn.connection_id, item, factory_id=lines[1].factory_id)
    await ingest(db, conn.connection_id, dict(item, lot_no="new", shipment_number="DN2"), factory_id=conn.factory_id)
    created = await db.scalar(select(ShipmentRecord).where(ShipmentRecord.batch_no == "new"))
    assert (created.factory_id, created.product_line_code) == (conn.factory_id, conn.product_line_code)


async def test_erp_supplier_scope_auto_manual_and_link_audits(db, access, integrations, admin_client):
    from sqlalchemy.exc import IntegrityError

    from app.models.audit import AuditLog
    from app.models.erp import ERPSupplier
    from app.models.supplier import Supplier
    from app.services.erp_service import ERPIngestionService

    scope, lines = access
    conn = integrations[0]
    code = uuid4().hex[:8]
    local, foreign, outside = [
        Supplier(factory_id=line.factory_id, product_scope=line.code, supplier_no=number,
                 short_name="test", name="test", created_by=scope.user.user_id)
        for line, number in zip(lines[:3], [code, code, code + "x"], strict=True)
    ]
    db.add_all([local, foreign, outside])
    await db.flush()

    async def ingest(number):
        await ERPIngestionService._ingest_suppliers(
            db, conn.connection_id, {
                "external_id": number, "supplier_code": number, "name": "name",
                "factory_id": str(foreign.factory_id), "product_line_code": outside.product_scope,
                "openqms_supplier_id": str(foreign.supplier_id),
            }, factory_id=conn.factory_id,
        )
        return await db.scalar(select(ERPSupplier).where(
            ERPSupplier.connection_id == conn.connection_id, ERPSupplier.supplier_code == number,
        ).execution_options(populate_existing=True))

    auto = await ingest(code)
    assert auto.openqms_supplier_id == local.supplier_id and auto.product_line_code == lines[0].code
    pending = await ingest(outside.supplier_no)
    assert pending.openqms_supplier_id is None and pending.link_status == "pending"
    with pytest.raises(ValueError, match="Invalid ERP connection scope"):
        await ERPIngestionService._ingest_suppliers(
            db, conn.connection_id, {"external_id": code, "supplier_code": code, "name": "name"},
            factory_id=foreign.factory_id,
        )
    path = f"/api/erp/suppliers/{pending.erp_supplier_id}"

    async def link(target):
        return await admin_client.post(path + "/link", json={"supplier_id": str(target.supplier_id)})

    assert (await link(foreign)).status_code == 404
    assert (await link(outside)).status_code == 403
    await permission(db, scope, Module.SUPPLIER, PermissionLevel.NONE)
    assert (await link(local)).status_code == 403
    await permission(db, scope, Module.SUPPLIER, PermissionLevel.VIEW)
    assert (await link(local)).status_code == 200
    assert (await ingest(outside.supplier_no)).openqms_supplier_id == local.supplier_id
    assert (await admin_client.post(path + "/unlink")).status_code == 200
    assert set(await db.scalars(select(AuditLog.action).where(
        AuditLog.table_name == "erp_suppliers", AuditLog.record_id == pending.erp_supplier_id,
        AuditLog.operated_by == scope.user.user_id, AuditLog.factory_id == conn.factory_id,
    ))) == {"ERP_SUPPLIER_LINK", "ERP_SUPPLIER_UNLINK"}
    with pytest.raises(IntegrityError, match="fk_erp_supplier_factory_target"):
        async with db.begin_nested():
            await db.execute(update(ERPSupplier).where(
                ERPSupplier.erp_supplier_id == pending.erp_supplier_id,
            ).values(openqms_supplier_id=foreign.supplier_id))


async def test_erp_legacy_links_do_not_contribute_to_risk_or_dashboard(db, access, integrations, admin_client):
    from app.models.erp import ERPPurchaseOrder, ERPSupplier
    from app.models.supplier import Supplier
    from app.services.supply_chain_risk_map.aggregator import aggregate_supply_chain_metrics

    scope, lines = access
    conn = integrations[0]
    target = Supplier(factory_id=conn.factory_id, product_scope=conn.product_line_code, supplier_no=uuid4().hex[:8],
                      short_name="test", name="test", created_by=scope.user.user_id)
    db.add(target)
    await db.flush()
    mapping = ERPSupplier(connection_id=conn.connection_id, factory_id=conn.factory_id,
                          external_id="mapping", supplier_code="mapping", name="mapping", link_status="linked",
                          product_line_code=conn.product_line_code,
                          openqms_supplier_id=target.supplier_id)
    db.add(mapping)
    for i, line in enumerate(lines[:3]):
        db.add(ERPPurchaseOrder(
            connection_id=conn.connection_id, factory_id=line.factory_id, product_line_code=line.code,
            external_id=str(i), po_number=str(i), line_number="1", supplier_code="mapping", quantity=100,
            unit_price=10, delivery_date=date(2026, 6, 1), actual_delivery_date=date(2026, 6, 1 + i),
        ))
    await db.flush()

    async def metrics():
        values = await aggregate_supply_chain_metrics(db, [target.supplier_id], None, "2026-06")
        return values[target.supplier_id]

    url = f"/api/erp/suppliers/{mapping.erp_supplier_id}"
    assert (await metrics())["erp_on_time_rate"] == 100
    assert (await admin_client.get(url)).status_code == 200
    target.product_scope = lines[2].code
    await db.flush()
    result = await metrics()
    assert result["erp_on_time_rate"] is None and result["purchase_amount_pct"] is None
    assert (await admin_client.get(url)).status_code == 404
    assert (await admin_client.get("/api/erp/suppliers")).json()["total"] == 0
    assert (await admin_client.get("/api/erp/dashboard")).json()["kpis"][2]["value"] == "0/0"
    assert (await admin_client.post(url + "/unlink")).status_code == 200
    assert (await admin_client.get(url)).json()["openqms_supplier_id"] is None


async def test_erp_facts_bind_to_line_and_block_reassignment(db, access, integrations, admin_client):
    from app.models.erp import ERPMaterial, ERPSyncJob
    from app.services.erp_service import ERPIngestionService

    scope, lines = access
    scope.pl_scope = ProductLineScope("ALL", None)
    conn = integrations[0]
    url = f"/api/erp/connections/{conn.connection_id}"
    item = dict(external_id="mat", material_code="mat", name="known", product_line_code=lines[2].code)
    await ERPIngestionService._ingest_materials(db, conn.connection_id, item, conn.factory_id)
    material = await db.scalar(select(ERPMaterial).where(ERPMaterial.connection_id == conn.connection_id))
    assert material.product_line_code == lines[0].code
    for dest in (lines[2].code, None):
        assert (await admin_client.put(url, json={"product_line_code": dest})).status_code == 409
    material.product_line_code = None
    await db.flush()
    with pytest.raises(ValueError, match="record scope"):
        await ERPIngestionService._ingest_materials(db, conn.connection_id, item, conn.factory_id)
    assert (await admin_client.get("/api/erp/materials")).json()["total"] == 0
    await db.delete(material)
    db.add(ERPSyncJob(connection_id=conn.connection_id, factory_id=conn.factory_id,
                      data_type="materials", status="running"))
    await db.flush()
    assert (await admin_client.put(url, json={"product_line_code": lines[2].code})).status_code == 409


async def test_group_audit_assignments_require_visible_parent(db, admin_client, access):
    from app.models.audit_program import AuditProgram, AuditProgramTargetFactory

    scope, lines = access
    await permission(db, scope, Module.GROUP, PermissionLevel.VIEW)
    programs = [AuditProgram(
        program_no=uuid4().hex, program_year=2026, audit_type="system", scope="sample",
        criteria="sample", created_by=scope.user.user_id, factory_id=line.factory_id,
        product_line_code=line.code,
    ) for line in lines]
    db.add_all(programs)
    await db.flush()
    for program in programs:
        for line in (lines[0], lines[3]):
            db.add(AuditProgramTargetFactory(program_id=program.program_id, factory_id=line.factory_id))
    await db.flush()

    def path(identity):
        return f"/api/group/audits/{identity}/factories"

    allowed = path(programs[0].program_id)
    visible = await admin_client.get(allowed)
    assert visible.status_code == 200
    assert visible.json()["factory_ids"] == [str(lines[0].factory_id)]
    missing = await admin_client.get(path(uuid4()))
    assert missing.status_code == 404
    for index in (2, 3):
        denied = await admin_client.get(path(programs[index].program_id))
        assert (denied.status_code, denied.json()) == (404, missing.json())

    scope.effective_factory_id = lines[1].factory_id
    assert (await admin_client.get(allowed)).status_code == 404
    scope.effective_factory_id = None
    assert (await admin_client.post(allowed, json={"factory_id": str(lines[1].factory_id)})).status_code == 403
    await permission(db, scope, Module.GROUP, PermissionLevel.ADMIN)
    scope.pl_scope = ProductLineScope("NONE", None)
    assert (await admin_client.get(allowed)).status_code == 404
    target = str(lines[1].factory_id)
    assert (await admin_client.post(allowed, json={"factory_id": target})).status_code == 404
    assert (await admin_client.delete(f"{allowed}/{lines[0].factory_id}")).status_code == 404
    scope.pl_scope = ProductLineScope("ALL", None)
    assert (await admin_client.get(allowed)).json()["factory_ids"] == [str(lines[0].factory_id)]
    assert (await admin_client.post(allowed, json={"factory_id": target})).status_code == 200
    assert (await admin_client.delete(f"{allowed}/{target}")).status_code == 200
