"""CQ-15–17 and CQ-19–20 through the customer quality API and PostgreSQL.

Receipts and reply history use provisional paths where no public operation exists.
"""

import asyncio
from datetime import date
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text, update

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.security import hash_password
from app.core.tenant_utils import set_search_path_sql
from app.main import app
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer
from app.models.document_embedding import EmbeddingSyncOutbox
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.models.supplier import SupplierSCAR
from app.models.tenant import Tenant
from app.models.user import User

COMPLAINTS = "/api/customer-complaints"
RETURNS = "/api/rma-records"
DENIED = {403, 404}
CONFLICT = {400, 409, 412, 422}
WINDOW = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
SERIALS = ["PV42-S01", "PV42-S02", "PV42-S03"]
pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def complaint_path(record):
    return f"{COMPLAINTS}/{record.complaint_id}"


def rma_path(record):
    return f"{RETURNS}/{record.rma_id}"


async def link_complaint(case, rma, complaint, **kwargs):
    return await case.api.post(
        f"{rma_path(rma)}/link-complaint", headers=case.engineer,
        params={"complaint_id": complaint.complaint_id}, **kwargs,
    )


async def audits(case, record_id, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == record_id, AuditLog.action == action,
    )))


async def test_cq15_independent_rmas_can_both_link_to_the_same_complaint(cq_case):
    case = cq_case
    complaint = await case.add_complaint()
    one = await case.add_rma(return_qty=2, received_date=date(2026, 11, 9))
    two = await case.add_rma(return_qty=1, received_date=date(2026, 11, 10))
    for record in (one, two):
        assert checked(await link_complaint(case, record, complaint))["complaint_id"] == str(complaint.complaint_id)
    detail = checked(await case.api.get(complaint_path(complaint), headers=case.viewer))
    linked = checked(await case.api.get(
        RETURNS, headers=case.viewer, params={"complaint_id": complaint.complaint_id},
    ))
    assert detail["has_rma"] and {item["rma_id"] for item in linked["items"]} == {str(one.rma_id), str(two.rma_id)}
    assert sum(item["return_qty"] for item in linked["items"]) == 3


async def test_cq15_moving_links_preserves_sibling_then_clears_original_flag_and_audits(cq_case):
    case = cq_case
    old = await case.add_complaint(has_rma=True)
    updated = await case.add_complaint()
    first = await case.add_rma(complaint_id=old.complaint_id)
    last = await case.add_rma(complaint_id=old.complaint_id)
    checked(await link_complaint(case, first, updated))
    await case.db.refresh(old)
    assert old.has_rma
    checked(await link_complaint(case, last, updated))
    await case.db.refresh(old)
    await case.db.refresh(updated)
    assert not old.has_rma and updated.has_rma
    for rma in (first, last):
        entries = await audits(case, rma.rma_id, "LINK_COMPLAINT")
        assert [entry.changed_fields["complaint_id"] for entry in entries] == [
            {"before": str(old.complaint_id), "after": str(updated.complaint_id)},
        ]


@pytest.mark.parametrize("mismatch", ["customer", "factory", "product_line", "serial", "part"])
async def test_cq15_incompatible_record_cannot_replace_existing_link(cq_case, mismatch):
    case = cq_case
    before = await case.add_complaint(has_rma=True, serial_number=SERIALS[0])
    rma = await case.add_rma(complaint_id=before.complaint_id, serial_number=SERIALS[0])
    fields = {
        "customer": {"customer_id": UUID(case.other_customer_id)},
        "factory": {"factory_id": UUID(case.other_factory_id)},
        "product_line": {"product_line_code": case.other_line_code},
        "serial": {"serial_number": "PV42-OTHER-SERIAL"},
        "part": {"product_id": "OTHER-PART"},
    }
    wrong = await case.add_complaint(**({"serial_number": SERIALS[0]} | fields[mismatch]))
    response = await link_complaint(case, rma, wrong)
    await case.db.refresh(rma)
    await case.db.refresh(wrong)
    assert rma.complaint_id == before.complaint_id and not wrong.has_rma, response.text
    assert response.status_code in DENIED | CONFLICT, response.text
    assert not await audits(case, rma.rma_id, "LINK_COMPLAINT")


async def test_cq15_editor_can_replace_then_clear_an_open_rma_link(cq_case):
    case = cq_case
    old = await case.add_complaint(has_rma=True)
    new = await case.add_complaint()
    rma = await case.add_rma(complaint_id=old.complaint_id)
    for target in (str(new.complaint_id), None):
        result = checked(await case.api.put(
            rma_path(rma), headers=case.engineer, json={"complaint_id": target},
        ))
        await case.db.refresh(old)
        await case.db.refresh(new)
        assert result["complaint_id"] == target
        assert not old.has_rma and new.has_rma == (target is not None)
    assert len(await audits(case, rma.rma_id, "UPDATE")) == 2


@pytest.mark.parametrize("status", ["closed", "cancelled"])
@pytest.mark.parametrize("operation", ["link", "replace", "clear"])
async def test_cq15_terminal_rma_preserves_complaint_evidence(cq_case, status, operation):
    case = cq_case
    old = await case.add_complaint(has_rma=True)
    new = await case.add_complaint()
    rma = await case.add_rma(status=status, complaint_id=old.complaint_id)
    if operation == "link":
        response = await link_complaint(case, rma, new)
    else:
        response = await case.api.put(
            rma_path(rma), headers=case.manager,
            json={"complaint_id": None if operation == "clear" else str(new.complaint_id)},
        )
    assert response.status_code in CONFLICT, response.text
    for row in (old, new, rma):
        await case.db.refresh(row)
    assert rma.complaint_id == old.complaint_id and old.has_rma and not new.has_rma
    assert not await audits(case, rma.rma_id, "LINK_COMPLAINT")
    assert not await audits(case, rma.rma_id, "UPDATE")


@pytest.mark.parametrize("operation", ["link", "put"])
@pytest.mark.parametrize("boundary", ["create_only", "before_commit"])
async def test_cq15_rma_link_requires_current_edit(cq_case, monkeypatch, operation, boundary):
    from app.services import customer_quality_service as service

    case = cq_case
    rma = await case.add_rma()
    complaint = await case.add_complaint()
    if boundary == "before_commit":
        write_audit = service._audit
        reached = []

        async def revoke(db, *args):
            await write_audit(db, *args)
            reached.append(True)
            await _set_source_permission(db, case.engineer_id, "customer_quality", PermissionLevel.CREATE)

        monkeypatch.setattr(service, "_audit", revoke)

    actor = case.warehouse if boundary == "create_only" else case.engineer
    target = {"complaint_id": str(complaint.complaint_id)}
    if operation == "link":
        response = await case.api.post(f"{rma_path(rma)}/link-complaint", headers=actor, params=target)
    else:
        response = await case.api.put(rma_path(rma), headers=actor, json=target)
    if boundary == "before_commit":
        assert reached
    assert response.status_code in DENIED, response.text
    await case.db.refresh(rma)
    await case.db.refresh(complaint)
    assert rma.complaint_id is None and not complaint.has_rma
    assert not await audits(case, rma.rma_id, "LINK_COMPLAINT")
    assert not await audits(case, rma.rma_id, "UPDATE")


async def test_cq15_link_reloads_rma_after_concurrent_close(cq_tenants, sessionmaker, monkeypatch):
    from app.core.tenant_utils import slug_to_schema_name
    from app.models.customer_quality import RMARecord
    from app.services import customer_quality_service as service

    (case, old, record), _ = cq_tenants
    schema = slug_to_schema_name(case.engineer["X-Tenant-ID"])
    path_sql = text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1))
    entered = asyncio.Event()
    original = service.link_rma_complaint

    async def after_route(*args):
        entered.set()
        return await original(*args)

    monkeypatch.setattr(service, "link_rma_complaint", after_route)
    async with sessionmaker() as owner:
        await owner.execute(path_sql)
        case.db = owner
        replacement = await case.add_complaint()
        await owner.commit()
        await owner.execute(path_sql)
        held = await owner.get(RMARecord, record.rma_id, with_for_update=True)
        request = asyncio.create_task(link_complaint(case, record, replacement))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            held.status = "closed"
            await owner.commit()
            denied = await asyncio.wait_for(request, timeout=5)
            assert denied.status_code in CONFLICT, denied.text
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        await owner.execute(path_sql)
        await owner.refresh(held)
        await owner.refresh(replacement)
        assert held.status == "closed" and held.complaint_id == old.complaint_id and not replacement.has_rma
        assert not await audits(case, record.rma_id, "LINK_COMPLAINT")


async def test_cq16_both_records_can_reuse_same_in_scope_8d(cq_case):
    case = cq_case
    complaint = await case.add_complaint()
    rma = await case.add_rma(complaint_id=complaint.complaint_id)
    capa = await case.add_capa()
    for source in (complaint_path(complaint), rma_path(rma)):
        result = checked(await case.api.post(
            f"{source}/link-capa", headers=case.engineer, params={"capa_ref_id": capa.report_id},
        ))
        assert result["capa_ref_id"] == str(capa.report_id)
    assert (await case.api.get(f"/api/capa/{capa.report_id}", headers=case.viewer)).is_success


async def _set_capa_access(db, actor, level):
    role = select(User.role_id).where(User.user_id == actor).scalar_subquery()
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == role, RolePermission.module == Module.CAPA,
    ).values(permission_level=level))


@pytest.mark.parametrize("boundary", ["none", "view", "before_commit"])
async def test_cq16_creation_requires_live_capa_grant_without_side_effects(cq_case, monkeypatch, boundary):
    from app.services import customer_quality_service as service

    case = cq_case
    complaint = await case.add_complaint()
    document = f"8D-DENY-{uuid4().hex[:8]}"
    outbox_count = select(func.count()).select_from(EmbeddingSyncOutbox)
    before = await case.db.scalar(outbox_count)
    reached = []
    if boundary in {"none", "view"}:
        level = PermissionLevel.NONE if boundary == "none" else PermissionLevel.VIEW
        await _set_capa_access(case.db, case.engineer_id, level)
    else:
        # Change a real grant after the route check, at the selected transaction
        # boundary, leaving all authorization and persistence logic intact.
        original = service.enqueue_embedding

        async def revoke(db, *args):
            reached.append(True)
            await _set_capa_access(db, case.engineer_id, PermissionLevel.NONE)
            return await original(db, *args)

        monkeypatch.setattr(service, "enqueue_embedding", revoke)
    response = await case.api.post(
        f"{complaint_path(complaint)}/create-capa", headers=case.engineer, params={"document_no": document},
    )
    assert response.status_code == 403, response.text
    if boundary == "before_commit":
        assert reached == [True]
    await case.db.refresh(complaint)
    assert complaint.status == "open" and complaint.capa_ref_id is None
    assert not await case.db.scalar(select(CAPAEightD).where(CAPAEightD.document_no == document))
    assert not await audits(case, complaint.complaint_id, "CREATE_CAPA")
    assert not await case.db.scalar(select(AuditLog).where(
        AuditLog.table_name == "capa_eightd", AuditLog.changed_fields["document_no"].astext == document,
    ))
    assert await case.db.scalar(outbox_count) == before


async def test_cq16_creating_8d_from_complaint_reuses_existing_investigation_on_retry(cq_case):
    case = cq_case
    complaint = await case.add_complaint(status="investigating")
    path = f"{complaint_path(complaint)}/create-capa"
    suffix = uuid4().hex[:8]
    document = f"8D-CQ-PV42-{suffix}"
    headers = case.engineer | {"Idempotency-Key": f"investigate-{complaint.complaint_id}"}
    first = await case.api.post(path, headers=headers, params={"document_no": document})
    replay = await case.api.post(path, headers=headers, params={"document_no": document})
    rows = list(await case.db.scalars(select(CAPAEightD).where(CAPAEightD.document_no == document)))
    assert len(rows) == 1, ([reply.status_code for reply in (first, replay)], len(rows))
    assert first.is_success, first.text
    assert replay.is_success or replay.status_code in CONFLICT, replay.text
    assert rows[0].factory_id == UUID(case.factory_id) and rows[0].product_line_code == case.product_line_code
    await case.db.refresh(complaint)
    assert complaint.capa_ref_id == rows[0].report_id
    audit, = await audits(case, rows[0].report_id, "CREATE")
    assert audit.changed_fields["source_complaint_id"] == str(complaint.complaint_id)
    assert audit.factory_id == rows[0].factory_id and audit.operated_by == case.engineer_id
    assert len(await audits(case, complaint.complaint_id, "CREATE_CAPA")) == 1
    assert await case.db.scalar(select(func.count()).select_from(EmbeddingSyncOutbox).where(
        EmbeddingSyncOutbox.entity_type == "capa", EmbeddingSyncOutbox.entity_id == rows[0].report_id,
    )) == 1
    await _set_capa_access(case.db, case.engineer_id, PermissionLevel.NONE)
    denied = await case.api.post(path, headers=headers, params={"document_no": document})
    assert denied.status_code == 403, denied.text



@pytest.mark.parametrize("source", ["complaint", "rma"])
@pytest.mark.parametrize("kind", ["capa", "fmea"])
async def test_cq16_corrective_documents_outside_scope_cannot_be_linked(cq_case, source, kind):
    case = cq_case
    record = await (case.add_complaint() if source == "complaint" else case.add_rma())
    path = complaint_path(record) if source == "complaint" else rma_path(record)
    other_scope = {"factory_id": UUID(case.other_factory_id), "product_line_code": case.other_factory_line_code}
    if kind == "capa":
        use_id = (await case.add_capa(**other_scope)).report_id
    else:
        fmea = FMEADocument(
            document_no=f"FMEA-CQ-{uuid4().hex[:8]}", title="其他工厂的过程失效模式", status="approved",
            version=3, created_by=case.manager_id, **other_scope,
        )
        case.db.add(fmea)
        await case.db.flush()
        use_id = fmea.fmea_id
    field = f"{kind}_ref_id"
    response = await case.api.post(f"{path}/link-{kind}", headers=case.engineer, params={field: use_id})
    await case.db.refresh(record)
    assert getattr(record, field) is None
    assert response.status_code in DENIED | CONFLICT, response.text


async def _set_source_permission(db, user_id, kind, level):
    role = select(User.role_id).where(User.user_id == user_id).scalar_subquery()
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == role, RolePermission.module == kind,
    ).values(permission_level=level))


@pytest.mark.parametrize("target", ["complaint", "rma"])
@pytest.mark.parametrize("kind", ["capa", "fmea"])
@pytest.mark.parametrize("boundary", ["denied", "wrong_line", "before_commit", "permitted"])
async def test_cq16_link_requires_current_source_view(cq_case, monkeypatch, target, kind, boundary):
    from app.services import customer_quality_service as service

    case = cq_case
    if target == "complaint":
        record = await case.add_complaint()
        path, record_id = complaint_path(record), record.complaint_id
    else:
        record = await case.add_rma()
        path, record_id = rma_path(record), record.rma_id
    line = case.other_line_code if boundary == "wrong_line" else case.product_line_code
    if kind == "capa":
        source = await case.add_capa(product_line_code=line)
        key = source.report_id
    else:
        source = FMEADocument(
            document_no=f"CQ-FMEA-{uuid4().hex}", title="Approved", status="approved", version=7,
            factory_id=UUID(case.factory_id), product_line_code=line, created_by=case.manager_id,
        )
        case.db.add(source)
        await case.db.flush()
        key = source.fmea_id

    # A custom role with only CREATE on customer quality and an independent source grant.
    level = PermissionLevel.NONE if boundary == "denied" else PermissionLevel.VIEW
    await _set_source_permission(case.db, case.warehouse_id, kind, level)
    reached = []
    if boundary == "before_commit":
        audit = service._audit

        async def revoke(db, *args):
            await audit(db, *args)
            await _set_source_permission(db, case.warehouse_id, kind, PermissionLevel.NONE)
            reached.append(True)

        monkeypatch.setattr(service, "_audit", revoke)
    field = f"{kind}_ref_id"
    action = f"LINK_{kind.upper()}"
    endpoint = f"{path}/link-{kind}"
    missing = await case.api.post(endpoint, headers=case.warehouse, params={field: uuid4()})
    response = await case.api.post(endpoint, headers=case.warehouse, params={field: key})
    await case.db.refresh(record)
    if boundary == "permitted":
        result = checked(response)
        assert result[field] == str(key)
        if kind == "fmea":
            assert result["fmea_reference"]["approved_version"] == 7
        assert len(await audits(case, record_id, action)) == 1
        await _set_source_permission(case.db, case.warehouse_id, kind, PermissionLevel.NONE)
        replay = await case.api.post(endpoint, headers=case.warehouse, params={field: key})
        assert replay.status_code == 404 and replay.json() == missing.json()
        detail = checked(await case.api.get(path, headers=case.warehouse))
        assert detail[field] is None and detail.get("fmea_reference") is None
        listing = checked(await case.api.get(path.rsplit("/", 1)[0], headers=case.warehouse))
        assert listing["items"][0][field] is None
        # CREATE cannot edit an existing object through PUT. Grant EDIT
        # separately to exercise source redaction even for an authorized editor.
        denied = await case.api.put(path, headers=case.warehouse, json={field: None})
        assert denied.status_code == 403
        await _set_source_permission(case.db, case.warehouse_id, "customer_quality", PermissionLevel.EDIT)
        clear = await case.api.put(path, headers=case.warehouse, json={field: None})
        assert clear.status_code == 404
        # Redaction never changes the reference saved by the authorized caller.
        await case.db.refresh(record)
        assert getattr(record, field) == key
        assert len(await audits(case, record_id, action)) == 1
        return
    assert response.status_code == missing.status_code == 404, response.text
    assert response.json() == missing.json() and source.document_no not in response.text
    assert bool(reached) == (boundary == "before_commit")
    assert getattr(record, field) is None
    assert not (record.workflow_evidence or {}).get("fmea_reference")
    assert not await audits(case, record_id, action)
    if boundary == "denied":
        # Generic creation and update support the same reference fields.
        await _set_source_permission(case.db, case.engineer_id, kind, PermissionLevel.NONE)
        if target == "complaint":
            from tests.complaint_rma_gates.test_complaint_contract import create
        else:
            from tests.complaint_rma_gates.test_rma_contract import create
        for reply in (
            await create(case, **{field: str(key)}),
            await case.api.put(path, headers=case.engineer, json={field: str(key)}),
        ):
            assert reply.status_code == 404, reply.text
            assert reply.json() == missing.json()
        await case.db.refresh(record)
        assert getattr(record, field) is None
        assert not await audits(case, record_id, "UPDATE")


async def test_cq16_formal_fmea_link_keeps_original_approved_revision(cq_case):
    case = cq_case
    complaint = await case.add_complaint()
    fmea = FMEADocument(
        document_no=f"FMEA-CQ-{uuid4().hex[:8]}", title="PV-42 泵阀 PFMEA", status="approved",
        version=3, factory_id=UUID(case.factory_id), product_line_code=case.product_line_code, created_by=case.manager_id,
    )
    case.db.add(fmea)
    await case.db.flush()
    reply = checked(await case.api.post(
        f"{complaint_path(complaint)}/link-fmea", headers=case.engineer, params={"fmea_ref_id": fmea.fmea_id},
    ))
    assert reply["fmea_ref_id"] == str(fmea.fmea_id)
    assert reply.get("fmea_reference", {}).get("approved_version") == 3, reply


@pytest.mark.parametrize("source", ["complaint", "rma"])
async def test_cq16_supplier_responsibility_pending_cannot_trigger_scar(cq_case, source):
    case = cq_case
    if source == "complaint":
        record = await case.add_complaint(supplier_id=UUID(case.supplier_id), supplier_responsibility=False)
        path = complaint_path(record)
    else:
        record = await case.add_rma(responsibility="unknown")
        path = rma_path(record)
    response = await case.api.post(f"{path}/create-scar", headers=case.engineer, json={"supplier_id": case.supplier_id})
    assert response.status_code in CONFLICT, response.text
    await case.db.refresh(record)
    assert record.scar_ref_id is None


async def test_cq16_complaint_and_rma_share_one_scar_for_confirmed_supplier_issue(cq_case):
    case = cq_case
    complaint = await case.add_complaint(supplier_id=UUID(case.supplier_id), supplier_responsibility=True, has_rma=True)
    rma = await case.add_rma(complaint_id=complaint.complaint_id, responsibility="supplier", analysis_result="同一批成品渗漏")
    request = {"supplier_id": case.supplier_id, "description": "PV42-P1102 渗漏，供应商制造责任确认"}
    replies = []
    for path in (complaint_path(complaint), rma_path(rma), complaint_path(complaint)):
        replies.append(await case.api.post(
            f"{path}/create-scar", json=request,
            headers=case.engineer | {"Idempotency-Key": f"cq-share-scar-{complaint.complaint_id}"},
        ))
    await case.db.refresh(complaint)
    await case.db.refresh(rma)
    scars = list(await case.db.scalars(select(SupplierSCAR).where(SupplierSCAR.supplier_id == UUID(case.supplier_id))))
    assert len(scars) == 1, ([(reply.status_code, reply.text) for reply in replies], len(scars))
    assert complaint.scar_ref_id == rma.scar_ref_id == scars[0].scar_id
    assert scars[0].status == "draft" and scars[0].issued_date is None


async def customer_summary(case, **params):
    return checked(await case.api.get(
        f"/api/customers/{case.customer_id}/summary", headers=case.viewer,
        params=WINDOW | {"product_line": case.product_line_code} | params,
    ))


async def test_cq17_linked_returns_are_counted_once_against_actual_shipments(cq_case):
    case = cq_case
    await case.add_shipment()
    complaint = await case.add_complaint(status="closed", impact_qty=4, has_rma=True)
    await case.add_rma(
        complaint_id=complaint.complaint_id, return_qty=3, status="closed", responsibility="internal",
        received_date=date(2026, 11, 10), analysis_result="实收 3 件，均复现渗漏",
    )
    await case.add_rma(
        serial_number="PV42-OTHER-CONFIRMED", return_qty=1, status="closed", responsibility="internal",
        received_date=date(2026, 11, 12), analysis_result="客户进货检验确认渗漏 1 件",
    )
    report = await customer_summary(case)
    assert (report["impact_qty"], report["independent_rma_qty"], report["ppm"]) == (4, 1, 5_000)
    dashboard = checked(await case.api.get(
        "/api/customer-quality/dashboard", headers=case.viewer,
        params=WINDOW | {"product_line": case.product_line_code, "customer_id": case.customer_id},
    ))
    assert dashboard["kpi"]["return_qty"] == 4
    assert dashboard["customers"][0]["ppm"] == 5_000


@pytest.mark.parametrize("unconfirmed", ["reported-only", "inspection-pending", "field-only", "unlinked-duplicate-serial"])
async def test_cq17_only_confirmed_unique_incoming_failures_contribute_to_zero_km_ppm(cq_case, unconfirmed):
    case = cq_case
    await case.add_shipment()
    await case.add_complaint(status="closed", impact_qty=1, serial_number=SERIALS[0])
    if unconfirmed == "reported-only":
        await case.add_complaint(
            status="open", impact_qty=6, attachments=[{"kind": "customer_report", "reported_qty": 6, "confirmed_qty": None}],
        )
    elif unconfirmed == "inspection-pending":
        await case.add_rma(status="analysis", received_date=date(2026, 11, 12), responsibility="unknown")
    elif unconfirmed == "field-only":
        await case.add_rma(
            return_qty=1, status="closed", received_date=date(2026, 11, 12), responsibility="internal",
            analysis_result="运行 2,000 公里后复现", attachments=[{"kind": "analysis_record", "origin": "field"}],
        )
    else:
        await case.add_rma(
            return_qty=1, status="closed", serial_number=SERIALS[0], received_date=date(2026, 11, 12),
            responsibility="internal", analysis_result="同一序列号已在客诉中确认",
        )
    report = await customer_summary(case)
    assert report["ppm"] == 1_000, report


@pytest.mark.parametrize("shipment_state", ["actual-zero-defects", "missing-shipment", "only-annual-forecast"])
async def test_cq17_missing_shipment_is_distinct_from_true_zero_ppm(cq_case, shipment_state):
    case = cq_case
    if shipment_state == "actual-zero-defects":
        await case.add_shipment()
    elif shipment_state == "only-annual-forecast":
        customer = await case.db.get(Customer, UUID(case.customer_id))
        customer.annual_shipment_qty = 12_000
        await case.db.flush()
        await case.add_complaint(status="closed", impact_qty=1)
    report = await customer_summary(case)
    assert report["ppm"] == (0 if shipment_state == "actual-zero-defects" else None), report
    if shipment_state == "missing-shipment":
        assert report.get("ppm_unavailable_reason"), report


async def test_cq17_other_customer_line_and_period_shipments_do_not_change_denominator(cq_case):
    case = cq_case
    await case.add_shipment()
    await case.add_shipment(quantity=900, customer_id=UUID(case.other_customer_id))
    await case.add_shipment(quantity=800, product_line_code=case.other_line_code)
    await case.add_shipment(quantity=700, shipment_date=date(2026, 10, 31))
    await case.add_complaint(status="closed", impact_qty=4)
    assert (await customer_summary(case))["ppm"] == 4_000


@pytest.mark.parametrize("kind", ["complaint", "rma"])
async def test_cq19_lists_apply_product_line_and_factory(cq_case, kind):
    case = cq_case
    add = case.add_complaint if kind == "complaint" else case.add_rma
    path = COMPLAINTS if kind == "complaint" else RETURNS
    key = "complaint_id" if kind == "complaint" else "rma_id"
    visible = await add()
    await add(product_line_code=case.other_line_code)
    await add(product_line_code=case.other_factory_line_code, factory_id=UUID(case.other_factory_id))
    reply = checked(await case.api.get(path, headers=case.viewer))
    assert reply["total"] == 1
    assert [row[key] for row in reply["items"]] == [str(getattr(visible, key))]


@pytest.mark.parametrize("kind", ["complaint", "rma"])
async def test_cq19_line_filter_can_only_narrow_access(cq_case, kind):
    case = cq_case
    add = case.add_complaint if kind == "complaint" else case.add_rma
    path = COMPLAINTS if kind == "complaint" else RETURNS
    await add()
    await add(product_line_code=case.other_line_code)
    for line, count in [(case.product_line_code, 1), (case.other_line_code, 0)]:
        reply = checked(await case.api.get(path, headers=case.viewer, params={"product_line": line}))
        assert reply["total"] == count
        assert [row["product_line_code"] for row in reply["items"]] == [line] * count


@pytest.mark.parametrize("path", [COMPLAINTS, RETURNS, "/api/customers"])
async def test_cq19_all_lines_still_obeys_factory_grants_and_revocation(cq_case, path):
    case = cq_case
    user = await case.db.get(User, case.engineer_id)
    user.role_definition.bypass_row_level_security = True
    user.password_hash = hash_password(uuid4().hex)
    user.factory_grants_registered = True
    extra = Factory(code=f"CQ-{uuid4().hex[:8]}", name="另一个获准工厂")
    case.db.add(extra)
    await case.db.flush()
    case.db.add(UserFactory(user_id=user.user_id, factory_id=extra.id))
    remote = Customer(customer_code=f"CQ-{uuid4().hex[:8]}", name="范围外客户", factory_id=UUID(case.other_factory_id))
    case.db.add(remote)
    await case.db.flush()
    if path == "/api/customers":
        expected = 2
    else:
        add = case.add_complaint if path == COMPLAINTS else case.add_rma
        await add()
        await add(factory_id=remote.factory_id, customer_id=remote.customer_id, product_line_code=case.other_factory_line_code)
        expected = 1

    async def listing(**params):
        return checked(await case.api.get(path, headers=case.engineer, params={"page_size": 1, **params}))

    reply = await listing()
    assert reply["total"] == expected and len(reply["items"]) == 1
    assert (await listing(factory_id=str(extra.id)))["total"] == 0
    await case.db.execute(delete(UserFactory).where(UserFactory.user_id == user.user_id))
    reply = await listing()
    assert reply["total"] == 0 and reply["items"] == []


@pytest.mark.parametrize("kind", ["complaint", "rma"])
@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize("action", ["read", "edit", "close"])
async def test_cq19_direct_requests_enforce_scope(cq_case, kind, actor, action):
    case = cq_case
    if kind == "complaint":
        initial = "responded"
        row = await case.add_complaint(status=initial)
        path = complaint_path(row)
        field = "defect_desc"
    else:
        initial = "action_pending"
        row = await case.add_rma(status=initial)
        path = rma_path(row)
        field = "analysis_result"
    headers = getattr(case, actor)
    previous = getattr(row, field)
    if action == "read":
        reply = await case.api.get(path, headers=headers)
    elif action == "edit":
        reply = await case.api.put(path, headers=headers, json={field: "范围外写入"})
    else:
        reply = await case.api.post(f"{path}/close", headers=headers)
    await case.db.refresh(row)
    assert (row.status, row.closed_at, getattr(row, field)) == (initial, None, previous)
    assert reply.status_code in DENIED, (reply.status_code, reply.text)


@pytest.mark.parametrize("kind", ["complaint", "rma"])
@pytest.mark.parametrize("actor", ["viewer", "warehouse", "engineer"])
async def test_cq19_only_quality_approvers_can_close(cq_case, kind, actor):
    case = cq_case
    if kind == "complaint":
        row = await case.add_complaint(status="responded")
        path = complaint_path(row)
    else:
        row = await case.add_rma(status="action_pending")
        path = rma_path(row)
    reply = await case.api.post(f"{path}/close", headers=getattr(case, actor))
    assert reply.status_code == 403, reply.text
    await case.db.refresh(row)
    assert row.closed_at is None and row.status in {"responded", "action_pending"}


@pytest.mark.parametrize("report_type", ["dashboard", "customer-summary"])
async def test_cq19_dashboard_and_customer_summary_respect_line_scope(cq_case, report_type):
    case = cq_case
    visible = await case.add_complaint(impact_qty=1)
    await case.add_complaint(product_line_code=case.other_line_code, impact_qty=900)
    if report_type == "dashboard":
        report = checked(await case.api.get(
            "/api/customer-quality/dashboard", headers=case.viewer, params=WINDOW | {"customer_id": case.customer_id},
        ))["kpi"]
    else:
        report = checked(await case.api.get(
            f"/api/customers/{case.customer_id}/summary", headers=case.viewer, params=WINDOW,
        ))
    assert (report["complaint_count"], report["impact_qty"]) == (1, visible.impact_qty)


@pytest.fixture
async def cq_tenants(create_cq_schema, cq_case_factory, sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenants, records = [], []
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://cq-tenant") as api:
            for suffix in ("a", "b"):
                slug = f"cqtest{suffix}{uuid4().hex[:10]}"
                schema = await create_cq_schema(slug)
                async with sessionmaker() as setup:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    tenants.append(tenant)
                    setup.add(tenant)
                    await setup.flush()
                    await setup.execute(text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1)))
                    case = await cq_case_factory(setup, api, tenant)
                    complaint = await case.add_complaint(status="responded", has_rma=True)
                    rma = await case.add_rma(status="action_pending", complaint_id=complaint.complaint_id)
                    await setup.commit()
                    records.append((case, complaint, rma))
            yield records
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


@pytest.mark.parametrize("operation", ["create-capa", "link-capa"])
async def test_cq16_revoke_while_waiting_for_complaint_lock(cq_tenants, sessionmaker, monkeypatch, operation):
    from app.core.tenant_utils import slug_to_schema_name
    from app.models.customer_quality import CustomerComplaint
    from app.services import customer_quality_service as service

    (case, row, _), _other = cq_tenants
    schema = slug_to_schema_name(case.engineer["X-Tenant-ID"])
    path = f"{complaint_path(row)}/{operation}"
    params = {"document_no": f"8D-REVOKE-{uuid4().hex[:8]}"}
    entered = asyncio.Event()
    method = "create_capa_from_complaint" if operation == "create-capa" else "link_complaint_capa"
    create = getattr(service, method)

    async def after_route(*args):
        entered.set()
        return await create(*args)

    monkeypatch.setattr(service, method, after_route)
    async with sessionmaker() as owner:
        path_sql = text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1))
        await owner.execute(path_sql)
        if operation == "link-capa":
            source = CAPAEightD(
                document_no=params["document_no"], title="Approved", status="D3_INTERIM", severity="serious",
                created_by=case.engineer_id, factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
            )
            owner.add(source)
            await owner.commit()
            params = {"capa_ref_id": source.report_id}
            await owner.execute(path_sql)
        await owner.get(CustomerComplaint, row.complaint_id, with_for_update=True)
        request = asyncio.create_task(case.api.post(path, headers=case.engineer, params=params))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await _set_capa_access(owner, case.engineer_id, PermissionLevel.NONE)
            await owner.commit()
            denied = await asyncio.wait_for(request, 5)
            assert denied.status_code == (403 if operation == "create-capa" else 404), denied.text
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await owner.execute(path_sql)
        unchanged = await owner.get(CustomerComplaint, row.complaint_id, populate_existing=True)
        assert unchanged.status == "responded" and unchanged.capa_ref_id is None
        if operation == "create-capa":
            assert not await owner.scalar(select(CAPAEightD).where(CAPAEightD.document_no == params["document_no"]))
        await _set_capa_access(owner, case.engineer_id, PermissionLevel.CREATE)
        await owner.commit()
    assert checked(await case.api.post(path, headers=case.engineer, params=params))["capa_ref_id"]


async def test_cq19_tenant_boundary_covers_both_records_and_formal_decisions(cq_tenants):
    (owner, complaint, rma), (other, _, _) = cq_tenants
    for path, expected_status in ((complaint_path(complaint), "responded"), (rma_path(rma), "action_pending")):
        before = checked(await owner.api.get(path, headers=owner.viewer))
        details = await other.api.get(path, headers=other.viewer)
        decision = await other.api.post(f"{path}/close", headers=other.manager)
        fake_header = await owner.api.get(path, headers=owner.manager | {"X-Tenant-ID": other.manager["X-Tenant-ID"]})
        assert (details.status_code, decision.status_code, fake_header.status_code) == (404, 404, 403)
        assert checked(await owner.api.get(path, headers=owner.viewer)) == before and before["status"] == expected_status


@pytest.mark.parametrize("second_action", ["close", "start-investigation"])
async def test_cq20_concurrent_closure_and_return_to_investigation_persist_one_decision(cq_committed_case, second_action):
    from tests.complaint_rma_gates.test_complaint_contract import closure_packet, record_closure_packet

    case = cq_committed_case
    row = await case.add_complaint(
        status="responded", preliminary_response="终稿已交付",
        root_cause="密封圈装配偏位", corrective_action="工装修订及验证通过",
    )
    await case.db.commit()
    path = complaint_path(row)
    evidence = closure_packet(customer_confirmation={"status": "not_required"})
    await record_closure_packet(case, row, evidence)
    responses = await asyncio.gather(
        case.api.post(f"{path}/close", headers=case.manager, json=evidence),
        case.api.post(f"{path}/{second_action}", headers=case.second_manager, json=evidence),
    )
    await case.db.refresh(row)
    writes = await audits(case, row.complaint_id, "TRANSITION")
    observed = [(reply.status_code, reply.text) for reply in responses]
    assert len(writes) == 1, (len(writes), row.status, observed)
    winners = [reply for reply in responses if reply.is_success]
    assert winners and all(reply.json()["status"] == row.status for reply in winners), observed
    assert all(reply.is_success or reply.status_code in CONFLICT for reply in responses), observed
    assert writes[0].changed_fields["status"] == {"before": "responded", "after": row.status}
    assert (row.closed_at is not None) == (row.status == "closed")


async def test_cq20_concurrent_warehouse_receipts_count_the_same_serial_once(cq_committed_case):
    case = cq_committed_case
    row = await case.add_rma()
    await case.db.commit()
    path = rma_path(row)
    authorization = {
        "authorized_qty": 3, "serial_numbers": SERIALS, "receiving_address": "苏州工厂退货隔离区",
        "valid_from": "2026-11-01", "valid_until": "2026-11-30", "reason": "客户退货分析", "method": "客户退回",
    }
    checked(await case.api.post(f"{path}/authorizations", headers=case.manager, json=authorization))
    receipts = await asyncio.gather(*(
        case.api.post(f"{path}/receipts", headers=case.warehouse, json={
            "receipt_reference": f"GR-PV42-{index}", "tracking_number": "TRACK-PV42",
            "received_at": "2026-11-12T10:00:00+08:00", "quantity": 1,
            "serial_numbers": [SERIALS[0]], "warehouse_location": "隔离区 A",
            "receiving_address": "苏州工厂退货隔离区",
        })
        for index in (1, 2)
    ))
    assert any(reply.is_success for reply in receipts)
    assert all(reply.is_success or reply.status_code in CONFLICT for reply in receipts)
    detail = checked(await case.api.get(path, headers=case.viewer))
    assert detail["received_qty"] == detail["accepted_received_qty"] == 1


async def test_cq20_repeat_after_response_timeout_reuses_same_reply_and_delivery(cq_case):
    case = cq_case
    complaint = await case.add_complaint(status="investigating")
    path = complaint_path(complaint)
    headers = case.manager | {"Idempotency-Key": f"cq-final-{complaint.complaint_id}"}
    payload = {
        "stage": "final", "version": 2, "text": "PV-42 分析和处置证据已核对",
        "channel": "manual_record", "recipient_customer_id": case.customer_id,
        "delivery_status": "delivered", "delivery_reference": "FINAL-PV42-V2",
    }
    first = checked(await case.api.post(f"{path}/replies", headers=headers, json=payload))
    replay = await case.api.post(f"{path}/replies", headers=headers, json=payload)
    if replay.is_success:
        assert replay.json()["reply_id"] == first["reply_id"]
    else:
        assert replay.status_code in CONFLICT, replay.text
    detail = checked(await case.api.get(path, headers=case.viewer))
    assert [item["delivery_reference"] for item in detail["reply_history"]] == ["FINAL-PV42-V2"]


async def test_cq20_failed_relationship_audit_rolls_back_both_sides_then_retries(cq_tenants, sessionmaker):
    from app.core.tenant_utils import slug_to_schema_name

    # A real tenant binding keeps live permission checks and audit writes in the same schema.
    (case, _, _), _ = cq_tenants
    schema = slug_to_schema_name(case.engineer["X-Tenant-ID"])
    path_sql = text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1))
    async with sessionmaker() as owner:
        await owner.execute(path_sql)
        case.db = owner
        complaint = await case.add_complaint()
        rma = await case.add_rma()
        await owner.execute(text(
            "ALTER TABLE audit_logs ADD CONSTRAINT test_block_rma_link CHECK (action <> 'LINK_COMPLAINT')"
        ))
        await owner.commit()
        failed = await link_complaint(case, rma, complaint)
        assert not failed.is_success and failed.status_code not in DENIED, failed.text
        await owner.execute(path_sql)
        await owner.refresh(rma)
        await owner.refresh(complaint)
        assert rma.complaint_id is None and not complaint.has_rma
        assert not await audits(case, rma.rma_id, "LINK_COMPLAINT")
        await owner.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT test_block_rma_link"))
        await owner.commit()
        assert checked(await link_complaint(case, rma, complaint))["complaint_id"] == str(complaint.complaint_id)
        await owner.execute(path_sql)
        await owner.refresh(complaint)
        assert complaint.has_rma
        assert len(await audits(case, rma.rma_id, "LINK_COMPLAINT")) == 1


@pytest.mark.parametrize("source", ["complaint", "rma", "linked_rma"])
@pytest.mark.parametrize("level", [0, 1, 2])
async def test_cq16_scar_target_permission_checked_even_when_reusing(cq_case, source, level):
    case = cq_case
    complaint = await case.add_complaint(supplier_id=UUID(case.supplier_id), supplier_responsibility=True, has_rma=True)
    request = {"supplier_id": case.supplier_id}
    if source == "linked_rma":
        record = await case.add_rma(complaint_id=complaint.complaint_id, responsibility="supplier")
        path = rma_path(record)
        checked(await case.api.post(f"{complaint_path(complaint)}/create-scar", headers=case.engineer, json=request))
    elif source == "rma":
        record = await case.add_rma(responsibility="supplier")
        path = rma_path(record)
    else:
        record, path = complaint, complaint_path(complaint)
    role = await case.db.scalar(select(User.role_id).where(User.user_id == case.engineer_id))
    await case.db.execute(update(RolePermission).where(
        RolePermission.role_id == role, RolePermission.module == Module.SCAR,
    ).values(permission_level=level))
    response = await case.api.post(f"{path}/create-scar", headers=case.engineer, json=request)
    await case.db.refresh(record)
    if level == 2:
        assert checked(response)["scar_id"] == str(record.scar_ref_id)
    else:
        assert response.status_code == 403
        assert record.scar_ref_id is None
        assert await case.db.scalar(select(func.count()).select_from(SupplierSCAR).where(
            SupplierSCAR.supplier_id == UUID(case.supplier_id))) == int(source == "linked_rma")
