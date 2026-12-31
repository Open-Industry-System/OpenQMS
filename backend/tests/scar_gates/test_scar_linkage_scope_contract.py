"""SCAR-14, SCAR-15, SCAR-17 and SCAR-18, including committed request races."""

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
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.tenant import Tenant

SCARS = "/api/scars"
DENIED = {403, 404}
CONFLICT = {400, 409, 412}
CLOSE_REASON = "三个后续批次各抽验 80 件无外径超差，换模首件检查记录齐全。"
pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def body(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def scar_url(scar):
    return f"{SCARS}/{scar.scar_id}"


async def transition(case, scar, action, *, headers=None, **details):
    return await case.api.post(
        f"{scar_url(scar)}/transition",
        headers=headers if headers is not None else case.manager,
        json={"action": action} | details,
    )


async def bind(case, scar, capa, *, headers=None):
    return await case.api.post(
        f"{scar_url(scar)}/link-capa", headers=headers if headers is not None else case.engineer,
        json={"capa_ref_id": str(capa.report_id)},
    )


async def audit_for(case, record_id, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == record_id, AuditLog.action == action,
    )))


async def test_scar14_link_displays_and_synchronizes_scar_progress_in_existing_8d(scar_case):
    case = scar_case
    scar = await case.add_scar()
    capa = await case.add_capa()
    linked = body(await bind(case, scar, capa))
    assert linked["capa_ref_id"] == str(capa.report_id)
    for action, status, details in [
        (None, "open", {}),
        ("start", "in_progress", {}),
        ("respond", "responded", {"supplier_response": "更换定位销，三个后续批次已提交外径验证记录"}),
    ]:
        if action:
            assert body(await transition(case, scar, action, **details))["status"] == status
        detail = body(await case.api.get(f"/api/capa/{capa.report_id}", headers=case.viewer))
        assert detail["linked_scar"]["scar_id"] == str(scar.scar_id)
        assert detail["linked_scar"]["scar_no"] == scar.scar_no
        assert detail["linked_scar"]["status"] == status
        assert detail["status"] == "D3_INTERIM"
    audits = await audit_for(case, capa.report_id, "SCAR_STATUS_SYNCED")
    assert {entry.changed_fields["scar_status"] for entry in audits} == {"in_progress", "responded"}


async def test_scar14_retrying_same_link_does_not_create_a_second_link_decision(scar_case):
    scar = await scar_case.add_scar()
    capa = await scar_case.add_capa()
    response = await bind(scar_case, scar, capa)
    assert body(response)["capa_ref_id"] == str(capa.report_id)
    repeated = await bind(scar_case, scar, capa)
    assert repeated.is_success or repeated.status_code in CONFLICT, repeated.text
    await scar_case.db.refresh(capa)
    assert capa.scar_ref_id == scar.scar_id
    assert len(await audit_for(scar_case, scar.scar_id, "LINK_CAPA")) == 1


@pytest.mark.parametrize("foreign_scope", ["line", "factory", "supplier"])
async def test_scar14_link_requests_require_same_scope_and_supplier(scar_case, foreign_scope):
    case = scar_case
    scar = await case.add_scar()
    if foreign_scope == "supplier":
        other = Supplier(
            supplier_no=f"{case.supplier_no}-B", name="其他密封圈供应商", short_name="供应商 B",
            factory_id=UUID(case.factory_id), status="approved", created_by=case.manager_id,
        )
        case.db.add(other)
        await case.db.flush()
        capa_scope = {"supplier_id": other.supplier_id}
    else:
        capa_scope = {"product_line_code": case.other_line_code}
        if foreign_scope == "factory":
            capa_scope = {"product_line_code": case.other_factory_line_code, "factory_id": UUID(case.other_factory_id)}
    capa = await case.add_capa(**capa_scope)
    reply = await bind(case, scar, capa)
    await case.db.refresh(scar)
    await case.db.refresh(capa)
    assert (scar.capa_ref_id, capa.scar_ref_id) == (None, None)
    assert reply.status_code in DENIED | CONFLICT, reply.text
    assert not await audit_for(case, scar.scar_id, "LINK_CAPA")


async def test_scar14_existing_main_link_cannot_be_reassigned(scar_case):
    case = scar_case
    old = await case.add_scar()
    capa = await case.add_capa()
    assert (await bind(case, old, capa)).is_success
    new = await case.add_scar()
    refused = await bind(case, new, capa)
    assert refused.status_code in CONFLICT, refused.text
    await case.db.refresh(capa)
    await case.db.refresh(new)
    assert (capa.scar_ref_id, new.capa_ref_id) == (old.scar_id, None)


async def test_scar14_closing_scar_updates_linked_state_without_closing_8d(scar_case):
    case = scar_case
    scar = await case.add_scar(status="verified", supplier_response="整改数据已提供")
    capa = await case.add_capa(status="D7_PREVENTION")
    assert (await bind(case, scar, capa)).is_success
    closed = body(await transition(case, scar, "close", resolution_summary=CLOSE_REASON))
    view = body(await case.api.get(f"/api/capa/{capa.report_id}", headers=case.viewer))
    assert closed["status"] == view["linked_scar"]["status"] == "closed"
    assert view["status"] == "D7_PREVENTION"
    audits = await audit_for(case, capa.report_id, "SCAR_STATUS_SYNCED")
    assert len(audits) == 1 and audits[0].changed_fields["scar_status"] == "closed"


async def supplier_summary(case, **params):
    return body(await case.api.get(
        "/api/suppliers/quality/dashboard", headers=case.viewer,
        params={"start_date": "2026-11-01", "end_date": "2026-11-30", "product_line_code": case.product_line_code} | params,
    ))["kpi"]


@pytest.mark.parametrize("excluded", ["draft", "other-line", "other-factory"])
async def test_scar15_unissued_or_out_of_scope_scar_never_changes_dashboard_count(scar_case, excluded):
    case = scar_case
    before = await supplier_summary(case)
    await case.add_scar()
    after = await supplier_summary(case)
    assert after["open_scar_count"] == before["open_scar_count"] + 1
    for_exclusion = {
        "draft": {"status": "draft"},
        "other-line": {"product_line_code": case.other_line_code},
        "other-factory": {"factory_id": UUID(case.other_factory_id), "product_line_code": case.other_factory_line_code},
    }
    await case.add_scar(**for_exclusion[excluded])
    assert (await supplier_summary(case))["open_scar_count"] == after["open_scar_count"]


async def test_scar15_cross_period_open_record_and_in_period_issuance_are_separate(scar_case):
    case = scar_case
    await case.add_scar(issued_date=date(2026, 10, 28), due_date=date(2026, 11, 4))
    await case.add_scar(issued_date=date(2026, 11, 2), status="closed", closed_date=date(2026, 11, 10))
    await case.add_scar(issued_date=date(2026, 11, 20), due_date=date(2026, 12, 1))
    summary = await supplier_summary(case)
    assert summary["open_scar_count"] == 2
    assert (summary.get("issued_scar_count"), summary.get("overdue_scar_count")) == (2, 1), summary


async def test_scar15_closing_correction_leaves_linked_risk_for_authorized_review(scar_case):
    case = scar_case
    scar = await case.add_scar(status="verified")
    alert = SupplierRiskAlert(
        supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        risk_level="high", risk_score=75, quality_score=100, delivery_score=65, compliance_score=20,
        snapshot_date=date(2026, 11, 2), status="acknowledged", rule_results=[{"rule_id": "R04", "triggered": True}],
        linked_scar_id=scar.scar_id,
    )
    case.db.add(alert)
    await case.db.flush()
    assert body(await transition(case, scar, "close", resolution_summary=CLOSE_REASON))["status"] == "closed"
    await case.db.refresh(alert)
    assert alert.status not in {"closed", "resolved"}, alert.status
    detail = body(await case.api.get(f"/api/supplier-risk/alerts/{alert.alert_id}", headers=case.viewer))
    assert detail["linked_scar_id"] == str(scar.scar_id)
    assert detail.get("review_required") is True, detail


async def test_scar15_closing_correction_preserves_iqc_decision_and_supply_restriction(scar_case):
    case = scar_case
    supplier = await case.db.get(Supplier, UUID(case.supplier_id))
    supplier.status = "suspended"
    scar = await case.add_scar(status="verified")
    inspection = await case.add_inspection(linked_scar_id=scar.scar_id)
    assert body(await transition(case, scar, "close", resolution_summary=CLOSE_REASON))["status"] == "closed"
    await case.db.refresh(supplier)
    await case.db.refresh(inspection)
    assert supplier.status == "suspended"
    assert (inspection.status, inspection.inspection_result, inspection.lot_qty) == ("judged", "rejected", 500)


async def test_scar17_scoped_list_and_authorized_viewer_detail(scar_case):
    case = scar_case
    visible = await case.add_scar()
    await case.add_scar(product_line_code=case.other_line_code)
    await case.add_scar(factory_id=UUID(case.other_factory_id), product_line_code=case.other_factory_line_code)
    listing = body(await case.api.get(SCARS, headers=case.viewer))
    assert listing["total"] == 1
    assert [item["scar_id"] for item in listing["items"]] == [str(visible.scar_id)]
    assert body(await case.api.get(scar_url(visible), headers=case.viewer))["scar_no"] == visible.scar_no


@pytest.mark.parametrize("actor", ["other_line", "other_factory", "supplier_contact"])
@pytest.mark.parametrize("operation", ["detail", "edit", "close"])
async def test_scar17_direct_requests_enforce_record_scope(scar_case, actor, operation):
    case = scar_case
    scar = await case.add_scar(status="verified")
    previous = scar.description
    headers = getattr(case, actor)
    if operation == "detail":
        reply = await case.api.get(scar_url(scar), headers=headers)
    elif operation == "edit":
        reply = await case.api.put(scar_url(scar), headers=headers, json={"description": "范围外修改"})
    else:
        reply = await transition(case, scar, "close", headers=headers, resolution_summary=CLOSE_REASON)
    await case.db.refresh(scar)
    assert (scar.description, scar.status, scar.closed_date) == (previous, "verified", None)
    assert reply.status_code in DENIED, (reply.status_code, reply.text)


@pytest.mark.parametrize("operation", ["create", "edit", "respond", "close"])
async def test_scar17_viewer_cannot_change_records_or_approve(scar_case, operation):
    case = scar_case
    before = "in_progress" if operation == "respond" else "verified" if operation == "close" else "open"
    scar = await case.add_scar(status=before)
    listed = body(await case.api.get(SCARS, headers=case.viewer))["total"]
    if operation == "create":
        reply = await case.api.post(SCARS, headers=case.viewer, json=case.scar_payload())
    elif operation == "edit":
        reply = await case.api.put(scar_url(scar), headers=case.viewer, json={"description": "只读账号误操作"})
    else:
        reply = await transition(case, scar, operation, headers=case.viewer, supplier_response="反馈", resolution_summary=CLOSE_REASON)
    assert reply.status_code in DENIED, reply.text
    assert body(await case.api.get(SCARS, headers=case.viewer))["total"] == listed
    await case.db.refresh(scar)
    assert scar.status == before and scar.supplier_response is None
    assert len(await audit_for(case, scar.scar_id, "TRANSITION")) == 0


@pytest.fixture
async def scar_tenants(create_scar_schema, scar_case_factory, sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tenants, entries = [], []
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://scar-tenant") as api:
            for label in ("a", "b"):
                slug = f"scartest{label}{uuid4().hex[:10]}"
                schema = await create_scar_schema(slug)
                async with sessionmaker() as setup:
                    tenant = Tenant(slug=slug, subdomain=slug, schema_name=schema, name=slug, status="active")
                    tenants.append(tenant)
                    setup.add(tenant)
                    await setup.flush()
                    await setup.execute(text(set_search_path_sql(schema).replace("SET ", "SET LOCAL ", 1)))
                    case = await scar_case_factory(setup, api, tenant)
                    row = await case.add_scar(status="verified")
                    await setup.commit()
                    entries.append((case, row))
            yield entries
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_scar17_tenant_boundary_covers_list_details_and_close(scar_tenants):
    (owner, scar), (other, _) = scar_tenants
    for case, record in scar_tenants:
        response = body(await case.api.get(SCARS, headers=case.viewer))
        assert [item["scar_id"] for item in response["items"]] == [str(record.scar_id)]
    before = body(await owner.api.get(scar_url(scar), headers=owner.viewer))
    other_details = await other.api.get(scar_url(scar), headers=other.viewer)
    cross_tenant_close = await transition(other, scar, "close", resolution_summary=CLOSE_REASON)
    overridden_header = await owner.api.get(
        scar_url(scar), headers=owner.manager | {"X-Tenant-ID": other.manager["X-Tenant-ID"]},
    )
    assert [other_details.status_code, cross_tenant_close.status_code, overridden_header.status_code] == [404, 404, 403]
    assert body(await owner.api.get(scar_url(scar), headers=owner.viewer)) == before


@pytest.mark.parametrize("second_action", ["close", "reopen"])
async def test_scar18_concurrent_close_and_return_create_one_effective_decision(scar_committed_case, second_action):
    case = scar_committed_case
    scar = await case.add_scar(status="verified")
    await case.db.commit()
    responses = await asyncio.gather(
        transition(case, scar, "close", resolution_summary=CLOSE_REASON),
        transition(case, scar, second_action, headers=case.second_manager, resolution_summary=CLOSE_REASON),
    )
    await case.db.refresh(scar)
    audits = await audit_for(case, scar.scar_id, "TRANSITION")
    actual = [(reply.status_code, reply.text) for reply in responses]
    assert len(audits) == 1, (len(audits), scar.status, actual)
    accepted = [reply for reply in responses if reply.is_success]
    assert accepted and all(reply.json()["status"] == scar.status for reply in accepted)
    assert all(reply.is_success or reply.status_code in CONFLICT for reply in responses), actual
    assert audits[0].old_values["status"] == "verified" and audits[0].new_values["status"] == scar.status
    assert (scar.closed_date is not None) == (scar.status == "closed")


async def test_scar18_concurrent_reply_intake_keeps_one_version_and_one_decision(scar_committed_case):
    case = scar_committed_case
    scar = await case.add_scar(status="in_progress")
    await case.db.commit()
    replies = await asyncio.gather(*[
        transition(
            case, scar, "respond", headers=actor, supplier_response="来料全数分选后确认 2 件报废",
            supplier_responder="王婧", manufacturing_site="苏州制造点", channel="mail_record",
            received_at="2026-11-03T16:40:00+08:00", source_message_id="PV42-L1120.eml",
            evidence_refs=["PV42-L1120.eml"],
        )
        for actor in (case.engineer, case.manager)
    ])
    assert sum(reply.is_success for reply in replies) == 1
    assert all(reply.is_success or reply.status_code in CONFLICT for reply in replies)
    detail = body(await case.api.get(scar_url(scar), headers=case.viewer))
    assert len(detail["reply_versions"]) == 1
    audit, = await audit_for(case, scar.scar_id, "TRANSITION")
    revision, = detail["reply_versions"]
    assert revision["version"] == audit.changed_fields["reply_version"] == 1
    assert revision["recorded_by"] == str(audit.operated_by)


async def test_scar18_concurrent_issue_retries_reuse_the_same_formal_version(scar_committed_case):
    case = scar_committed_case
    incoming = await case.add_inspection()
    draft = await case.add_scar(
        status="draft", source_type="iqc", source_id=incoming.inspection_id,
        issuance_history={"draft": {"manufacturing_site": "苏州制造点", "part_revision": "B"}},
    )
    await case.db.commit()
    replies = await asyncio.gather(*[
        transition(
            case, draft, "issue",
            headers=actor | {"Idempotency-Key": f"issue-{draft.scar_id}"},
            channel="manual", recipient={"supplier_id": case.supplier_id, "email": "pv42-quality@example.test", "active": True},
            delivery_reference="HANDOFF-PV42-01", owner_id=str(case.engineer_id),
            handed_over_at="2026-11-02T15:00:00+08:00",
            deadlines={
                "containment": "2026-11-03T17:00:00+08:00", "corrective_plan": "2026-11-09T17:00:00+08:00",
                "effectiveness": "2026-11-23T17:00:00+08:00",
            },
        )
        for actor in (case.issuer, case.manager)
    ])
    successes = [reply for reply in replies if reply.is_success]
    assert successes, [(reply.status_code, reply.text) for reply in replies]
    assert all(reply.json()["scar_id"] == str(draft.scar_id) for reply in successes)
    assert all(reply.is_success or reply.status_code in CONFLICT for reply in replies)
    await case.db.refresh(draft)
    assert draft.issued_date is not None and draft.status in {"open", "issued"}
    detail = body(await case.api.get(scar_url(draft), headers=case.viewer))
    assert [(row["version"], row["reference"]) for row in detail["deliveries"]] == [(1, "HANDOFF-PV42-01")]
    assert len(await audit_for(case, draft.scar_id, "ISSUE")) == 1


async def test_scar18_failed_linked_audit_rolls_back_decision_and_retry_applies_once(scar_committed_case):
    case = scar_committed_case
    scar = await case.add_scar(status="verified")
    capa = await case.add_capa(status="D7_PREVENTION")
    await case.db.commit()
    assert (await bind(case, scar, capa)).is_success
    await case.db.execute(text(
        "ALTER TABLE audit_logs ADD CONSTRAINT test_block_scar_sync CHECK (action <> 'SCAR_STATUS_SYNCED')"
    ))
    await case.db.commit()

    failed = await transition(case, scar, "close", resolution_summary=CLOSE_REASON)
    assert not failed.is_success, failed.text
    await case.db.refresh(scar)
    assert scar.status == "verified" and scar.closed_date is None
    assert not await audit_for(case, scar.scar_id, "TRANSITION")
    assert not await audit_for(case, capa.report_id, "SCAR_STATUS_SYNCED")

    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT test_block_scar_sync"))
    await case.db.commit()
    closed = await transition(case, scar, "close", resolution_summary=CLOSE_REASON)
    assert body(closed)["status"] == "closed"
    assert len(await audit_for(case, scar.scar_id, "TRANSITION")) == 1
    assert len(await audit_for(case, capa.report_id, "SCAR_STATUS_SYNCED")) == 1


@pytest.mark.parametrize("missing_line", [False, True])
async def test_scar17_supplier_scope_required_for_creation_and_historical_responses(scar_case, missing_line):
    case = scar_case
    supplier = await case.db.get(Supplier, UUID(case.supplier_id))
    supplier.product_scope = None if missing_line else case.other_line_code
    await case.db.flush()
    historical = await case.add_scar()
    created = await case.api.post(SCARS, headers=case.engineer, json=case.scar_payload())
    assert created.status_code == 400, created.text
    assert (await case.db.scalars(select(SupplierSCAR.scar_id).where(
        SupplierSCAR.supplier_id == supplier.supplier_id))).all() == [historical.scar_id]
    for params in ({}, {"supplier_id": case.supplier_id}):
        listing = body(await case.api.get(SCARS, headers=case.viewer, params=params))
        assert listing["items"] == [] and listing["total"] == 0
    for suffix in ("", "/report"):
        response = await case.api.get(scar_url(historical) + suffix, headers=case.viewer)
        assert response.status_code == 404, response.status_code
        assert supplier.contact_email not in response.text
    update = await case.api.put(scar_url(historical), headers=case.engineer, json={"description": "changed"})
    assert update.status_code == 404
    await case.db.refresh(historical)
    assert historical.description != "changed"


async def test_scar17_supplier_line_change_hides_old_link_without_deleting_it(scar_case):
    case = scar_case
    scar = await case.add_scar()
    capa = await case.add_capa()
    assert (await bind(case, scar, capa)).is_success
    url = f"/api/capa/{capa.report_id}"
    before = body(await case.api.get(url, headers=case.viewer))
    assert before["linked_scar"]["supplier_id"] == case.supplier_id
    supplier = await case.db.get(Supplier, UUID(case.supplier_id))
    supplier.product_scope = case.other_line_code
    await case.db.flush()
    after = body(await case.api.get(url, headers=case.viewer))
    assert after["supplier_id"] is None and after["supplier_name"] is None
    assert after["linked_scar"] is None and after["scar_ref_id"] is None
    await case.db.refresh(capa)
    assert capa.scar_ref_id == scar.scar_id and capa.supplier_id == supplier.supplier_id
