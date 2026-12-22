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
