"""SCAR-01–07: source evidence, issuance, deadline and supplier feedback gates.

Source launches and the SCAR and dashboard routes are existing public operations.
Structured response fields and issue, delivery and deadline payloads for missing
capabilities express the target contract. Their wire representation may change.
Delivery examples use manual transfer or recorded channel results without sending
messages to a real supplier.
"""

import asyncio
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.iqc_inspection import IqcInspection
from app.models.role import RolePermission
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

SCARS = "/api/scars"
WORKBENCH = "/api/dashboard/summary"
LOT = "L1120"
MANUFACTURING_SITE = "苏州制造点"
CONTACT = "pv42-quality@example.test"
HANDOVER_AT = "2026-11-02T15:00:00+08:00"
CONTAINMENT_DUE = "2026-11-03T17:00:00+08:00"
CORRECTION_DUE = "2026-11-09T17:00:00+08:00"
VERIFICATION_DUE = "2026-11-23T17:00:00+08:00"
DEADLINES = {
    "containment": CONTAINMENT_DUE,
    "corrective_plan": CORRECTION_DUE,
    "effectiveness": VERIFICATION_DUE,
}
REJECTED = {400, 403, 404, 409, 422}


def ok(reply):
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


def detail_url(scar):
    return f"{SCARS}/{scar.scar_id}"


async def draft(case, **changes):
    if "evidence_refs" not in changes:
        source = await case.add_inspection()
        changes["evidence_refs"] = [str(source.inspection_id)]
    payload = case.scar_payload(
        manufacturing_site=MANUFACTURING_SITE, part_no=case.part_no, part_revision="B",
        lot_numbers=[LOT],
    ) | changes
    return await case.api.post(SCARS, headers=case.engineer, json=payload)


async def read_scar(case, scar):
    return ok(await case.api.get(detail_url(scar), headers=case.viewer))


async def issue(case, scar, *, actor=None, request_key="publish-v1", **changes):
    return await case.api.post(
        f"{detail_url(scar)}/transition",
        headers=(actor or case.issuer) | {"Idempotency-Key": f"{scar.scar_id}:{request_key}"},
        json={
            "action": "issue",
            "recipient": {"supplier_id": case.supplier_id, "email": CONTACT, "active": True},
            "deadlines": DEADLINES,
            "owner_id": str(case.engineer_id),
            "channel": "manual",
            "delivery_reference": "SIGNED-HANDOVER-PV42",
            "handed_over_at": HANDOVER_AT,
        } | changes,
    )


async def record_reply(case, scar, *, request_key="message-1", **changes):
    return await case.api.post(
        f"{detail_url(scar)}/transition",
        headers=case.engineer | {"Idempotency-Key": f"{scar.scar_id}:{request_key}"},
        json={
            "action": "respond",
            "supplier_response": "已完成遏制，全数分选后 498 件合规、2 件报废",
            "manufacturing_site": MANUFACTURING_SITE,
            "received_at": "2026-11-03T16:40:00+08:00",
            "supplier_responder": "供应商质量联系人王婧",
            "channel": "mail_record",
            "source_message_id": request_key,
            "evidence_refs": ["PV42-L1120-reply.eml", "PV42-L1120-sort.pdf"],
        } | changes,
    )


async def seed_capa(case, *, status="D3_INTERIM"):
    return await case.add_capa(
        status=status, d2_description="来料抽检 80 件中有 2 件外径超差",
        d4_root_cause="模具定位销磨损导致错模",
    )


async def seed_other_manufacturing_site(case):
    row = Supplier(
        supplier_no=f"SCAR-WX-{uuid4().hex[:8]}", factory_id=UUID(case.factory_id),
        name="密封圈供应商 A 无锡制造点", short_name="密封圈 A 无锡", address="无锡制造点", status="approved",
        created_by=case.engineer_id, product_scope=case.product_line_code,
    )
    case.db.add(row)
    await case.db.flush()
    return row


async def seed_risk(case, inspection, *, confirmed=True):
    source_ref = {"inspection_id": str(inspection.inspection_id), "lot_no": LOT}
    alert = SupplierRiskAlert(
        supplier_id=UUID(case.supplier_id),
        factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code,
        snapshot_date=date(2026, 11, 2),
        risk_level="high",
        risk_score=80,
        quality_score=90,
        delivery_score=10,
        compliance_score=10,
        rule_results=[{
            "rule_id": "R01", "detail": f"{LOT} 拒收", "triggered": True,
            "attribution": "confirmed" if confirmed else "pending",
            "source_refs": [source_ref],
        }],
        status="acknowledged" if confirmed else "open",
    )
    case.db.add(alert)
    await case.db.flush()
    return alert


@pytest.fixture
async def source_finding(scar_case):
    case = scar_case
    program = AuditProgram(
        program_no=f"PROGRAM-SCAR-{uuid4().hex[:8]}", program_year=2026, audit_type="supplier",
        scope="密封圈供应商二方审核", criteria="供应商成型过程控制要求",
        factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        created_by=case.engineer_id,
    )
    case.db.add(program)
    await case.db.flush()
    plan = AuditPlan(
        plan_no=f"PLAN-SCAR-{uuid4().hex[:8]}", program_id=program.program_id,
        audit_scope="苏州制造点的成型与换模首件检查", audit_criteria="首件检验控制",
        planned_date=date(2026, 11, 2), actual_date=date(2026, 11, 2),
        created_by=case.engineer_id, audit_category="supplier",
        factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
    )
    case.db.add(plan)
    await case.db.flush()
    finding = AuditFinding(
        audit_id=plan.audit_id, factory_id=UUID(case.factory_id), finding_type="major_nc",
        description="供应商未保留换模首件检查记录", created_by=case.engineer_id,
    )
    case.db.add(finding)
    await case.db.flush()
    return finding


async def case_scars(case):
    return list((await case.db.scalars(
        select(SupplierSCAR).where(SupplierSCAR.supplier_id == UUID(case.supplier_id)),
    )).all())


@pytest.mark.parametrize("status", ["D3_INTERIM", "D4_ROOT_CAUSE"])
async def test_scar01_capa_d3_d4_carries_known_supplier_problem_and_batch(scar_case, status):
    case = scar_case
    capa = await seed_capa(case, status=status)
    response = ok(await case.api.post(
        f"/api/capa/{capa.report_id}/trigger-scar", headers=case.engineer,
        json={"supplier_id": case.supplier_id, "affected_batches": [LOT]},
    ))
    assert response["supplier_id"] == case.supplier_id
    assert response["product_line_code"] == case.product_line_code
    assert response["source_id"] == str(capa.report_id)
    assert f"受影响批次: {LOT}" in response["description"]
    assert "来料抽检 80 件中有 2 件外径超差" in response["description"]


@pytest.mark.parametrize("source", ["iqc", "risk_alert", "capa"])
async def test_scar01_source_launch_saves_draft_without_falsely_issuing(scar_case, source):
    case = scar_case
    inspection = await case.add_inspection(lot_no=LOT)
    if source == "iqc":
        original_id = inspection.inspection_id
        response = ok(await case.api.post(f"/api/iqc/inspections/{original_id}/trigger-scar", headers=case.engineer))
        scar_id = response["linked_scar_id"]
    elif source == "risk_alert":
        alert = await seed_risk(case, inspection)
        original_id = alert.alert_id
        response = ok(await case.api.post(f"/api/supplier-risk/alerts/{original_id}/scar", headers=case.engineer))
        scar_id = response["scar_id"]
    else:
        capa = await seed_capa(case)
        original_id = capa.report_id
        response = ok(await case.api.post(
            f"/api/capa/{original_id}/trigger-scar", headers=case.engineer,
            json={"supplier_id": case.supplier_id, "affected_batches": [LOT]},
        ))
        scar_id = response["scar_id"]
    stored = ok(await case.api.get(f"{SCARS}/{scar_id}", headers=case.viewer))
    assert (stored["source_type"], stored["source_id"]) == (source, str(original_id))
    assert (stored["status"], stored["issued_by"], stored["issued_date"]) == ("draft", None, None), stored
    assert stored["manufacturing_site"] == MANUFACTURING_SITE
    assert stored["part_revision"] == "B"
    assert LOT in stored["lot_numbers"]


async def test_scar01_recorded_audit_finding_preserves_process_without_fabricated_lot(scar_case, source_finding):
    case = scar_case
    response = ok(await draft(
        case, source_type="audit_finding", source_id=str(source_finding.finding_id),
        process_scope="成型换模首件检查", lot_numbers=[], evidence_refs=[],
    ))
    assert response["status"] == "draft"
    assert response["source_id"] == str(source_finding.finding_id)
    assert response["process_scope"] == "成型换模首件检查"
    assert response["lot_numbers"] == []


async def test_scar01_manual_source_requires_evidence_before_ready_to_issue(scar_case):
    case = scar_case
    response = await draft(case, evidence_refs=[])
    if response.status_code in REJECTED:
        assert await case_scars(case) == []
    else:
        data = ok(response)
        assert (data["status"], data["issued_date"]) == ("draft", None)
        assert "source_evidence" in data.get("pending_checks", [])


@pytest.mark.parametrize("source", ["iqc_pending", "risk_pending", "wrong_supplier"])
async def test_scar01_unconfirmed_or_mismatched_source_is_not_formally_issued(scar_case, source):
    case = scar_case
    if source == "iqc_pending":
        inspection = await case.add_inspection(lot_no=LOT, status="pending", inspection_result="pending")
        response = await case.api.post(f"/api/iqc/inspections/{inspection.inspection_id}/trigger-scar", headers=case.engineer)
    elif source == "risk_pending":
        inspection = await case.add_inspection(lot_no=LOT)
        alert = await seed_risk(case, inspection, confirmed=False)
        response = await case.api.post(f"/api/supplier-risk/alerts/{alert.alert_id}/scar", headers=case.engineer)
    else:
        other = await seed_other_manufacturing_site(case)
        capa = await seed_capa(case)
        response = await case.api.post(
            f"/api/capa/{capa.report_id}/trigger-scar", headers=case.engineer,
            json={"supplier_id": str(other.supplier_id), "affected_batches": [LOT]},
        )
    if response.is_success:
        body = response.json()
        scar_id = body.get("scar_id") or body["linked_scar_id"]
        state = ok(await case.api.get(f"{SCARS}/{scar_id}", headers=case.viewer))
        assert state["status"] == "draft" and state["issued_date"] is None, state
        assert state.get("pending_checks"), state
    else:
        assert response.status_code in REJECTED, response.text
        assert await case_scars(case) == []
        if source == "wrong_supplier":
            conflict = await case.db.scalar(select(SupplierSCAR.scar_id).where(SupplierSCAR.source_id == capa.report_id))
            assert conflict is None


async def test_scar02_same_risk_launch_reuses_existing_scar(scar_case):
    case = scar_case
    alert = await seed_risk(case, await case.add_inspection(lot_no=LOT))
    url = f"/api/supplier-risk/alerts/{alert.alert_id}/scar"
    first = ok(await case.api.post(url, headers=case.engineer))
    retry = await case.api.post(url, headers=case.engineer)
    if retry.is_success:
        assert retry.json()["scar_id"] == first["scar_id"]
    else:
        assert retry.status_code in {400, 409}, retry.text
    rows = await case_scars(case)
    assert [str(row.scar_id) for row in rows] == [first["scar_id"]]


async def test_scar02_concurrent_same_risk_launch_creates_one_record(scar_committed_case):
    case = scar_committed_case
    alert = await seed_risk(case, await case.add_inspection(lot_no=LOT))
    await case.db.commit()
    url = f"/api/supplier-risk/alerts/{alert.alert_id}/scar"
    first, second = await asyncio.gather(
        case.api.post(url, headers=case.engineer),
        case.api.post(url, headers=case.manager),
    )
    reports = [(reply.status_code, reply.text) for reply in (first, second)]
    assert any(reply.is_success for reply in (first, second)), reports
    assert all(reply.is_success or reply.status_code in {400, 409} for reply in (first, second)), reports
    rows = await case_scars(case)
    assert len(rows) == 1, reports
    assert {reply.json()["scar_id"] for reply in (first, second) if reply.is_success} == {str(rows[0].scar_id)}


async def test_scar02_confirmed_same_incident_resolves_iqc_risk_and_8d_sources_to_one_record(scar_case):
    case = scar_case
    iqc = await case.add_inspection(lot_no=LOT)
    capa = await seed_capa(case)
    alert = await seed_risk(case, iqc)
    same_incident = await case.add_scar(
        status="draft", source_type="iqc", source_id=iqc.inspection_id, issued_date=None, issued_by=None,
    )
    iqc.linked_scar_id = same_incident.scar_id
    await case.db.flush()
    risk = await case.api.post(f"/api/supplier-risk/alerts/{alert.alert_id}/scar", headers=case.engineer)
    from_capa = await case.api.post(
        f"/api/capa/{capa.report_id}/trigger-scar", headers=case.engineer,
        json={"supplier_id": case.supplier_id, "affected_batches": [LOT], "existing_scar_id": str(same_incident.scar_id)},
    )
    for response in (risk, from_capa):
        if response.is_success:
            assert response.json()["scar_id"] == str(same_incident.scar_id), response.text
        else:
            assert response.status_code in {400, 409}, response.text
    listing = ok(await case.api.get(SCARS, headers=case.viewer, params={"supplier_id": case.supplier_id}))
    assert [row["scar_id"] for row in listing["items"]] == [str(same_incident.scar_id)]
    sources = (await read_scar(case, same_incident))["sources"]
    assert {(record["type"], record["id"]) for record in sources} == {
        ("iqc", str(iqc.inspection_id)), ("risk_alert", str(alert.alert_id)), ("capa", str(capa.report_id)),
    }


async def test_scar02_distinct_defects_in_same_batch_are_separately_traceable(scar_case):
    case = scar_case
    first_source = await case.add_inspection(defect_description="两件密封圈外径超差")
    second_source = await case.add_inspection(defect_description="包装材料标识不符合交货要求")
    first = ok(await draft(case, description="两件密封圈外径超差", evidence_refs=[str(first_source.inspection_id)]))
    second = ok(await draft(
        case, description="包装材料标识不符合交货要求", evidence_refs=[str(second_source.inspection_id)],
    ))
    assert first["scar_id"] != second["scar_id"]
    rows = await case_scars(case)
    assert {row.description for row in rows} == {"两件密封圈外径超差", "包装材料标识不符合交货要求"}


async def test_scar02_independent_manufacturing_sites_with_same_lot_are_separately_traceable(scar_case):
    case = scar_case
    other = await seed_other_manufacturing_site(case)
    first = ok(await draft(case))
    other_source = await case.add_inspection(supplier_id=other.supplier_id)
    second = ok(await draft(
        case, supplier_id=str(other.supplier_id), manufacturing_site="无锡制造点",
        evidence_refs=[str(other_source.inspection_id)],
    ))
    assert first["scar_id"] != second["scar_id"]
    assert (first["supplier_id"], second["supplier_id"]) == (case.supplier_id, str(other.supplier_id))
    assert [record["manufacturing_site"] for record in (first, second)] == [MANUFACTURING_SITE, "无锡制造点"]


async def test_scar03_saving_draft_does_not_set_issuer_or_publish(scar_case):
    case = scar_case
    response = ok(await draft(case))
    assert (response["status"], response["issued_date"], response["issued_by"]) == ("draft", None, None), response
    assert response.get("deliveries") == []


async def test_scar03_supplier_dashboard_excludes_draft_even_when_same_scope(scar_case):
    case = scar_case
    await case.add_scar(status="open", issued_date=date(2026, 11, 2))
    await case.add_scar(status="draft", issued_date=None, issued_by=None)
    summary = ok(await case.api.get(
        "/api/suppliers/quality/dashboard", headers=case.engineer,
        params={"product_line_code": case.product_line_code},
    ))
    assert summary["kpi"]["open_scar_count"] == 1, summary["kpi"]


@pytest.fixture
async def issueable_scar(scar_case):
    case = scar_case
    supplier = await case.db.get(Supplier, UUID(case.supplier_id))
    supplier.contact_name = "供应商质量联系人王婧"
    supplier.contact_email = CONTACT
    source = await case.add_inspection()
    return await case.add_scar(
        status="draft", source_type="iqc", source_id=source.inspection_id,
        issuance_history={"draft": {"manufacturing_site": MANUFACTURING_SITE, "part_revision": "B"}},
    )


@pytest.fixture
async def issued_scar(scar_case, issueable_scar):
    ok(await issue(scar_case, issueable_scar))
    ok(await scar_case.api.post(
        f"{detail_url(issueable_scar)}/transition", headers=scar_case.engineer, json={"action": "start"},
    ))
    return issueable_scar


async def test_scar03_only_issuer_can_publish_and_same_request_has_one_delivery(scar_case, issueable_scar):
    case = scar_case
    pending = issueable_scar
    blocked = await issue(case, pending, actor=case.engineer)
    assert blocked.status_code == 403, blocked.text
    assert (await read_scar(case, pending))["status"] == "draft"
    sent = ok(await issue(case, pending))
    assert (sent["status"], sent["issued_by"]) == ("open", str(case.issuer_id))
    assert sent["scar_no"] and sent["issued_date"]
    repeated = await issue(case, pending)
    if repeated.is_success:
        assert repeated.json()["scar_id"] == sent["scar_id"]
    else:
        assert repeated.status_code in {400, 409}, repeated.text
    deliveries = (await read_scar(case, pending))["deliveries"]
    assert [(item["version"], item["reference"]) for item in deliveries] == [(1, "SIGNED-HANDOVER-PV42")]
    formal, = sent["issued_versions"]
    assert formal["recipient"]["email"] == CONTACT and formal["scope"]["part_no"] == case.part_no
    stale = await issue(case, pending, delivery_reference="ANOTHER-HANDOVER")
    assert stale.status_code in {400, 409}


@pytest.mark.parametrize("invalid", ["missing_recipient", "inactive_recipient", "different_supplier", "due_dates_out_of_order"])
async def test_scar03_invalid_formal_issue_preserves_draft(scar_case, issueable_scar, invalid):
    case = scar_case
    pending = issueable_scar
    recipient = {"supplier_id": case.supplier_id, "email": CONTACT, "active": True}
    if invalid == "missing_recipient":
        changes = {"recipient": None}
    elif invalid == "inactive_recipient":
        changes = {"recipient": recipient | {"active": False}}
    elif invalid == "different_supplier":
        changes = {"recipient": recipient | {"supplier_id": str(uuid4())}}
    else:
        changes = {"deadlines": DEADLINES | {"corrective_plan": "2026-11-02T17:00:00+08:00"}}
    reply = await issue(case, pending, **changes)
    assert reply.status_code in REJECTED, reply.text
    if reply.status_code == 422:
        detail = reply.json().get("detail")
        if isinstance(detail, list):
            assert all(error.get("loc", [])[-1:] != ["action"] for error in detail), (
                f"issue transition is unavailable: {reply.text}"
            )
    status = await read_scar(case, pending)
    assert (status["status"], status["issued_date"], status["issued_by"]) == ("draft", None, None)
    assert not status.get("deliveries")


@pytest.mark.parametrize("delivery_state", ["sent", "failed", "unknown", "received", "manual_handover"])
async def test_scar04_channel_outcome_distinguishes_delivery_from_supplier_acknowledgment(scar_case, delivery_state):
    case = scar_case
    opened = await case.add_scar(status="open", issued_date=date(2026, 11, 2))
    reference = "PV42-CHANNEL-RECEIPT-1"
    reply = await case.api.post(
        f"{detail_url(opened)}/deliveries", headers=case.issuer,
        json={"version": 1, "state": delivery_state, "reference": reference, "recipient": CONTACT},
    )
    ok(reply)
    recorded, = (await read_scar(case, opened))["deliveries"]
    assert (recorded["version"], recorded["state"], recorded["reference"]) == (1, delivery_state, reference)
    assert bool(recorded["received_at"]) is (delivery_state == "received")
    assert bool(recorded["retry_allowed"]) is (delivery_state == "failed")


async def test_scar04_correction_keeps_original_published_version_and_late_acknowledgment(scar_case):
    case = scar_case
    opened = await case.add_scar(status="open", description="L1120 外径超差", issued_date=date(2026, 11, 2))
    original = await read_scar(case, opened)
    response = await case.api.put(
        detail_url(opened), headers=case.issuer,
        json={"description": "L1120 外径超差，补充 2 件报废", "revision_reason": "补充正式分选结果"},
    )
    ok(response)
    late = await case.api.post(
        f"{detail_url(opened)}/deliveries", headers=case.issuer,
        json={"version": 1, "state": "received", "reference": "PV42-V1-ACK", "recipient": CONTACT},
    )
    current = await read_scar(case, opened)
    versions = current.get("issued_versions")
    assert versions, "editing the live description discarded the published evidence"
    assert versions[0]["description"] == original["description"]
    assert versions[-1]["description"] == "L1120 外径超差，补充 2 件报废"
    assert ok(late)["version"] == 1


@pytest.mark.parametrize(
    ("submitted_at", "expected"),
    [
        ("2026-11-03T16:59:00+08:00", "on_time"),
        (CONTAINMENT_DUE, "on_time"),
        ("2026-11-03T17:01:00+08:00", "late"),
    ],
)
async def test_scar05_stage_deadline_is_inclusive_in_receiving_timezone(scar_case, issued_scar, submitted_at, expected):
    case = scar_case
    opened = issued_scar
    ok(await record_reply(
        case, opened, stage="containment", received_at=submitted_at,
        stage_deadline="2026-11-30T17:00:00+08:00",
    ))
    stored = await read_scar(case, opened)
    milestones = [item for item in stored.get("milestones", []) if item["name"] == "containment"]
    assert len(milestones) == 1, stored
    stage = milestones[0]
    assert stage["submission_status"] == expected
    assert stage["evidence_pending"] is True
    assert datetime.fromisoformat(stage["due_at"]) == datetime.fromisoformat(CONTAINMENT_DUE)
    assert datetime.fromisoformat(stage["received_at"]) == datetime.fromisoformat(submitted_at)


async def test_scar05_authorized_extension_keeps_original_deadline_and_owner_task(scar_case, issued_scar):
    case = scar_case
    opened = issued_scar
    ok(await record_reply(case, opened, stage="containment"))
    extension = {"stage": "corrective_plan", "old_due_at": CORRECTION_DUE, "new_due_at": "2026-11-12T17:00:00+08:00",
                 "reason": "等待定位销磨损测量报告"}
    reply = await case.api.put(
        detail_url(opened), headers=case.issuer, json={"due_date": "2026-11-12", "deadline_change": extension},
    )
    updated = ok(reply)
    assert updated["due_date"] == "2026-11-23"
    change, = updated["deadline_change_history"]
    assert change.pop("approved_at")
    assert change == extension | {"approved_by": str(case.issuer_id)}
    assert updated["issued_versions"][0]["deadlines"]["corrective_plan"] == CORRECTION_DUE
    summary = ok(await case.api.get(WORKBENCH, headers=case.engineer, params={"product_line": case.product_line_code}))
    task, = [item for item in summary.get("my_tasks", []) if item.get("scar_id") == str(opened.scar_id)]
    assert (task["stage"], task["owner_id"], task["due_at"]) == (
        "corrective_plan", str(case.engineer_id), extension["new_due_at"],
    )


async def test_scar05_corrective_plan_overdue_excludes_finished_containment_and_deduplicates(scar_case, issued_scar):
    case = scar_case
    opened = issued_scar
    ok(await record_reply(
        case, opened, stage="containment", stage_deadline=CONTAINMENT_DUE,
        next_due_at=CORRECTION_DUE, owner_id=str(case.engineer_id),
    ))
    query = {"product_line": case.product_line_code, "as_of": "2026-11-09T18:00:00+08:00"}
    visible = []
    for _ in range(2):
        summary = ok(await case.api.get(WORKBENCH, headers=case.engineer, params=query))
        tasks = [item for item in summary.get("my_tasks", []) if item.get("scar_id") == str(opened.scar_id)]
        assert len(tasks) == 1, summary
        task = tasks[0]
        assert task["stage"] == "corrective_plan" and task["overdue"]
        visible.append(task)
    assert visible[0] == visible[1]
    reader = ok(await case.api.get(WORKBENCH, headers=case.viewer, params=query))
    assert all(item.get("scar_id") != str(opened.scar_id) for item in reader.get("my_tasks", []))


async def test_scar05_receiving_effectiveness_evidence_keeps_corrective_reply_version(scar_case, issued_scar):
    case = scar_case
    ok(await record_reply(case, issued_scar, stage="containment"))
    corrective = ok(await record_reply(
        case, issued_scar, request_key="correction", stage="corrective_plan",
        received_at="2026-11-09T16:00:00+08:00", replaces_reply_version=1,
        supplier_response="已更换定位销，首件检验纳入换模记录",
    ))
    assert corrective["status"] == "responded"
    url = f"{detail_url(issued_scar)}/transition"
    fields = {
        "action": "record_effectiveness_submission", "reply_version": 2,
        "supplier_response": "三个后续批次的正式 IQC 记录供复核",
        "manufacturing_site": MANUFACTURING_SITE,
        "received_at": VERIFICATION_DUE, "supplier_responder": "供应商质量联系人王婧",
        "channel": "mail_record", "source_message_id": "effect-evidence", "evidence_refs": ["PV42-results.eml"],
    }
    stale = await case.api.post(url, headers=case.engineer, json=fields | {"reply_version": 1})
    assert stale.status_code in REJECTED
    registered = ok(await case.api.post(url, headers=case.engineer, json=fields))
    assert registered["reply_versions"] == corrective["reply_versions"]
    phase = registered["milestones"][-1]
    assert (phase["name"], phase["received_at"], phase["submission_status"], phase["reply_version"]) == (
        "effectiveness", VERIFICATION_DUE, "on_time", 2,
    )
    assert phase["evidence_pending"] and phase["source_message_id"] == "effect-evidence"
    repeated = await case.api.post(url, headers=case.engineer, json=fields)
    assert repeated.status_code in REJECTED


@pytest.fixture
async def containment_record(scar_case):
    case = scar_case
    iqc = await case.add_inspection(lot_no=LOT)
    scar = await case.add_scar(status="in_progress", source_type="iqc", source_id=iqc.inspection_id)
    return scar, {
        "lot_no": LOT,
        "source_inspection_id": str(iqc.inspection_id),
        "affected_positions": {"supplier_stock": 0, "in_transit": 0, "receiving_stock": 500, "already_used": 0},
        "dispositions": [
            {"result": "conforming", "quantity": 498, "reference": "PV42-L1120-SORT"},
            {"result": "scrapped", "quantity": 2, "reference": "PV42-L1120-SCRAP"},
        ],
        "executed_at": "2026-11-03T15:30:00+08:00",
        "responsible_person": "来料仓库",
        "evidence_refs": ["PV42-L1120-SORT", "PV42-L1120-SCRAP"],
    }


async def test_scar06_containment_reconciles_known_units_and_iqc_evidence(scar_case, containment_record):
    case = scar_case
    scar, containment = containment_record
    ok(await record_reply(case, scar, stage="containment", containment=containment))
    stored = (await read_scar(case, scar)).get("containment")
    assert stored is not None, "containment exists only in free text"
    assert stored["source_inspection_id"] == containment["source_inspection_id"]
    assert stored["affected_positions"] == containment["affected_positions"]
    assert {item["result"]: (item["quantity"], item["reference"]) for item in stored["dispositions"]} == {
        "conforming": (498, "PV42-L1120-SORT"), "scrapped": (2, "PV42-L1120-SCRAP"),
    }
    assert stored["recorded_by"] == str(case.engineer_id)
    assert not stored["complete"] and "missing_iqc_confirmation" in stored["pending_checks"]


@pytest.mark.parametrize("missing", ["promise", "quantity_does_not_balance", "unknown_transit"])
async def test_scar06_incomplete_containment_is_open_with_specific_evidence_gap(scar_case, containment_record, missing):
    case = scar_case
    scar, containment = containment_record
    if missing == "promise":
        containment = containment | {"dispositions": [], "executed_at": None, "evidence_refs": []}
    elif missing == "quantity_does_not_balance":
        containment = containment | {"dispositions": [{"result": "conforming", "quantity": 497}]}
    else:
        containment = containment | {"affected_positions": containment["affected_positions"] | {"in_transit": None}}
    ok(await record_reply(case, scar, stage="containment", containment=containment))
    stored = (await read_scar(case, scar)).get("containment")
    assert stored is not None and missing in stored["pending_checks"], stored
    assert not stored["complete"]
    if missing == "unknown_transit":
        assert stored["affected_positions"]["in_transit"] is None


async def test_scar06_confirmation_uses_executed_iqc_receipts_and_keeps_initial_submission(
    scar_case, containment_record, issueable_scar,
):
    case = scar_case
    _, facts = containment_record
    opened = issueable_scar
    inspection_id = opened.source_id
    facts = facts | {"source_inspection_id": str(inspection_id)}
    manager = await case.db.get(User, case.manager_id)
    iqc = await case.db.get(IqcInspection, inspection_id)
    iqc.judged_by = manager.user_id
    iqc.judged_at = datetime(2026, 11, 3, 2, tzinfo=UTC)
    permissions = await case.db.scalars(select(RolePermission).where(RolePermission.role_id == manager.role_id))
    role_permissions = {permission.module: permission for permission in permissions}
    role_permissions[Module.IQC].permission_level = PermissionLevel.APPROVE
    role_permissions[Module.ERP].permission_level = PermissionLevel.EDIT
    await case.db.flush()
    ok(await issue(case, opened))
    endpoint = f"{detail_url(opened)}/transition"
    ok(await case.api.post(endpoint, headers=case.engineer, json={"action": "start"}))

    dispositions = f"/api/iqc/inspections/{inspection_id}/dispositions"
    created = []
    for kind, item in zip(("scrap", "sort"), reversed(facts["dispositions"]), strict=True):
        requested = ok(await case.api.post(dispositions, headers=case.manager, json={
            "lot_no": LOT, "type": kind, "quantity": item["quantity"], "reason": "拒收批分选处置",
            "reference": item["reference"],
        }))
        created.append(requested)

    initial = ok(await record_reply(case, opened, stage="containment", containment=facts))
    assert not initial["containment"]["complete"] and initial["milestones"][0]["evidence_pending"]
    assert initial["containment"]["confirmed_iqc_dispositions"] == []
    for operation in created:
        receipt = ok(await case.api.post(
            f"{dispositions}/{operation['disposition_id']}/receipts", headers=case.manager,
            json={"event_id": f"WAREHOUSE-{operation['type']}", "status": "succeeded", "lot_no": LOT,
                  "quantity": operation["quantity"], "reference": operation["reference"]},
        ))
        assert receipt["state"] == "executed"
    supplement = {"action": "record_containment_supplement", "expected_containment_version": 1, "containment": facts}
    for _ in range(2):
        saved = ok(await case.api.post(endpoint, headers=case.engineer, json=supplement))
        assert len(saved["containment_history"]) == 2
    assert saved["containment"]["complete"] and not saved["milestones"][0]["evidence_pending"]
    assert saved["milestones"][0]["received_at"] == initial["milestones"][0]["received_at"]
    assert saved["reply_versions"] == initial["reply_versions"]
    assert not saved["containment_history"][0]["complete"]
    assert {row["disposition_id"] for row in saved["containment"]["confirmed_iqc_dispositions"]} == {
        row["disposition_id"] for row in created
    }
    assert (await read_scar(case, opened))["containment"] == saved["containment"]


async def test_scar06_rejects_an_unrelated_source_without_creating_a_reply(scar_case, containment_record):
    case = scar_case
    scar, facts = containment_record
    other = await case.add_inspection()
    reply = await record_reply(case, scar, stage="containment", containment=facts | {
        "source_inspection_id": str(other.inspection_id),
    })
    assert reply.status_code in REJECTED, reply.text
    stored = await read_scar(case, scar)
    assert stored["containment_history"] == [] and stored["reply_versions"] == []


async def test_scar07_supplier_reply_preserves_original_author_recorder_and_source(scar_case):
    case = scar_case
    opened = await case.add_scar(status="in_progress")
    original_body = "\n已完成遏制。\n    全数分选后 498 件合规、2 件报废。\n"
    ok(await record_reply(case, opened, supplier_response=original_body, recorded_by=str(case.manager_id)))
    after = await read_scar(case, opened)
    assert after["status"] == "responded"
    versions = after.get("reply_versions", [])
    assert len(versions) == 1, after
    version = versions[0]
    assert version["content"] == original_body
    assert version["supplier_responder"] == "供应商质量联系人王婧"
    assert version["recorded_by"] == str(case.engineer_id)
    assert version["manufacturing_site"] == MANUFACTURING_SITE
    assert datetime.fromisoformat(version["received_at"]).astimezone(UTC) == datetime(2026, 11, 3, 8, 40, tzinfo=UTC)
    assert set(version["evidence_refs"]) == {"PV42-L1120-reply.eml", "PV42-L1120-sort.pdf"}
    assert (version["provenance"], version["channel"], version["source_message_id"]) == (
        "manual_record", "mail_record", "message-1",
    )


async def test_scar07_return_and_resubmit_keeps_both_versions_and_ignores_replayed_source(scar_case):
    case = scar_case
    opened = await case.add_scar(status="in_progress")
    first = ok(await record_reply(case, opened, supplier_response="已分选，待提供报废单"))
    ok(await case.api.post(
        f"{detail_url(opened)}/transition", headers=case.manager,
        json={
            "action": "reject", "reason": "缺报废单", "reply_version": 1,
            "responsible_user_id": str(case.engineer_id), "resubmission_due_at": "2026-11-16T17:00:00+08:00",
        },
    ))
    ok(await case.api.post(f"{detail_url(opened)}/transition", headers=case.engineer, json={"action": "start"}))
    duplicate = await record_reply(case, opened, request_key="message-1", replaces_reply_version=1)
    assert duplicate.status_code in {400, 409}, duplicate.text
    assert (await read_scar(case, opened))["status"] == "in_progress"
    ok(await record_reply(
        case, opened, request_key="message-2", supplier_response="已补原批次报废单", replaces_reply_version=1,
    ))
    retry = await record_reply(
        case, opened, request_key="message-2", supplier_response="已补原批次报废单", replaces_reply_version=1,
    )
    assert retry.is_success or retry.status_code in {400, 409}, retry.text
    versions = (await read_scar(case, opened)).get("reply_versions")
    assert versions is not None, "supplier re-submission replaced the first reply"
    assert [(item["version"], item["content"]) for item in versions] == [
        (1, first["supplier_response"]), (2, "已补原批次报废单"),
    ]


async def test_scar07_rejects_other_batch_attachment_without_formalizing_reply(scar_case):
    case = scar_case
    iqc = await case.add_inspection(lot_no=LOT)
    other_batch = await case.add_inspection(lot_no="L1121")
    opened = await case.add_scar(status="in_progress", source_type="iqc", source_id=iqc.inspection_id)
    reply = await record_reply(case, opened, evidence_refs=[
        {"source_inspection_id": str(other_batch.inspection_id), "lot_no": "L1121", "file": "L1121-sort.pdf"},
    ])
    stored = await read_scar(case, opened)
    if reply.is_success:
        assert stored["status"] == "in_progress"
        assert "attachment_scope" in stored.get("pending_checks", [])
    else:
        assert reply.status_code in REJECTED, reply.text
        assert stored["status"] == "in_progress"
