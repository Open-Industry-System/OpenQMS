"""PV-42 product gates 8D-01–07 through the public CAPA API.

Origin references, D2 fact revisions, owner tasks and source availability are
proposed response fields where the API lacks the confirmed business behavior.
ERP and other source records are local PostgreSQL data. Only the external
model response used to describe D3 risk is deterministic test input.
"""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.customer_quality import Customer, CustomerComplaint, ShipmentRecord
from app.models.erp import ERPConnection, ERPInventoryBalance, ERPShipment, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.role import UserProductLine
from app.models.user import User
from app.services.agent import provider_adapter

pytestmark = pytest.mark.requires_db
CAPA = "/api/capa"
LOT = "L1120"
PART = "OR-PV42"
DISCOVERED = date(2026, 11, 16)
OCCURRENCE = "模具定位销磨损导致错模"
ESCAPE = "换模后未执行首件外径检查"
GAGE = "量具校准偏差"
REJECTED = {400, 403, 409, 422}


def read(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def report_url(report):
    return f"{CAPA}/{report.report_id}"


async def detail(case, url):
    return read(await case.api.get(url, headers=case.viewer))


async def transition(case, url, target):
    return await case.api.post(f"{url}/advance", json={"target_state": target}, headers=case.engineer)


async def rejected_transition(case, url, *, current, target):
    response = await transition(case, url, target)
    assert response.status_code in REJECTED, response.text
    assert (await detail(case, url))["status"] == current


def source_payload(kind, number, record_id):
    return {"kind": kind, "record_id": str(record_id), "document_no": number}


async def create_report(case, number, origin, **fields):
    return await case.api.post(CAPA, headers=case.engineer, json={
        "document_no": number, "title": "PV-42 B 密封圈外径超差", "severity": "serious",
        "product_line_code": case.product_line_code, "supplier_id": case.supplier_id,
        "origin": origin, "part_no": PART, "part_revision": "B", "lot_no": LOT,
    } | fields)


async def seed_inspection(case):
    item = IqcInspection(
        inspection_no=f"IQC-8D-{uuid4().hex[:8]}", factory_id=UUID(case.factory_id),
        supplier_id=UUID(case.supplier_id), product_line_code=case.product_line_code,
        part_no=PART, lot_no=LOT, lot_qty=500, sample_qty=80, defect_qty=2,
        inspection_date=DISCOVERED, defect_description="两件外径超上限",
        inspection_result="rejected", status="judged",
        inspected_by=case.engineer_id, judged_by=case.manager_id,
    )
    case.db.add(item)
    await case.db.flush()
    return item


@pytest.mark.parametrize("kind", ["internal_incident", "iqc_inspection"])
async def test_8d01_report_creation_persists_source_and_scope(eightd_case, kind):
    case = eightd_case
    if kind == "internal_incident":
        source_no = "现场异常-PV42-L1120"
        origin = {"kind": kind, "document_no": source_no, "evidence_ref": "现场原始记录-OP20"}
    else:
        inspection = await seed_inspection(case)
        source_no = inspection.inspection_no
        origin = source_payload(kind, source_no, inspection.inspection_id)
    number = f"8D-PV42-{uuid4().hex[:8]}"
    created = read(await create_report(case, number, origin))
    report = await detail(case, f"{CAPA}/{created['report_id']}")
    assert (report["document_no"], report["status"], report["product_line_code"]) == (
        number, "D1_TEAM", case.product_line_code,
    )
    assert report.get("lot_no") == LOT and report.get("part_revision") == "B"
    assert source_no in {source["document_no"] for source in report.get("sources", [])}


@pytest.mark.parametrize("kind", ["complaint", "audit_finding"])
async def test_8d01_linked_workflow_keeps_original_reference(eightd_case, kind):
    case = eightd_case
    factory = UUID(case.factory_id)
    if kind == "complaint":
        source = CustomerComplaint(
            complaint_no=f"CQ-8D-{uuid4().hex[:8]}", factory_id=factory,
            customer_id=UUID(case.customer_id), product_line_code=case.product_line_code,
            product_id=PART, batch_no=LOT, category="function", severity="严重",
            defect_desc="PV-42 密封圈外径超差", received_date=DISCOVERED, created_by=case.engineer_id,
        )
        case.db.add(source)
        await case.db.flush()
        response = await case.api.post(
            f"/api/customer-complaints/{source.complaint_id}/create-capa",
            params={"document_no": f"8D-PV42-{uuid4().hex[:8]}"}, headers=case.engineer,
        )
        report_id = read(response)["capa_ref_id"]
        source_id = source.complaint_id
    else:
        tag = uuid4().hex[:8]
        program = AuditProgram(
            program_no=f"AP-8D-{tag}", program_year=DISCOVERED.year, audit_type="customer",
            scope="OP20", criteria="PV-42 换模首件", factory_id=factory,
            product_line_code=case.product_line_code, created_by=case.engineer_id,
        )
        case.db.add(program)
        await case.db.flush()
        plan = AuditPlan(
            plan_no=f"CA-8D-{tag}", program_id=program.program_id, audit_scope="OP20",
            audit_criteria="PV-42 换模首件", planned_date=DISCOVERED, status="in_progress",
            audit_category="customer", customer_name="客户 A", factory_id=factory,
            product_line_code=case.product_line_code, created_by=case.engineer_id,
        )
        case.db.add(plan)
        await case.db.flush()
        source = AuditFinding(
            audit_id=plan.audit_id, factory_id=factory, clause_ref="OP20-01",
            finding_type="major_nc", description="两次换模缺首件记录", created_by=case.engineer_id,
        )
        case.db.add(source)
        await case.db.flush()
        response = await case.api.post(f"/api/audit-findings/{source.finding_id}/create-capa", headers=case.engineer)
        report_id = read(response)["capa_id"]
        source_id = source.finding_id
    report = await detail(case, f"{CAPA}/{report_id}")
    assert report["product_line_code"] == case.product_line_code
    assert (kind, str(source_id)) in {(item["kind"], item["record_id"]) for item in report.get("sources", [])}


async def test_8d01_same_verified_source_reuses_open_report(eightd_case):
    case = eightd_case
    inspection = await seed_inspection(case)
    source = source_payload("iqc_inspection", inspection.inspection_no, inspection.inspection_id)
    number = f"8D-PV42-{uuid4().hex[:8]}"
    first = read(await create_report(case, number, source))
    replay = read(await create_report(case, f"{number}-R", source))
    assert replay["report_id"] == first["report_id"]
    assert (await detail(case, f"{CAPA}/{first['report_id']}"))["document_no"] == number


def owner(user_id, label):
    return {"user_id": str(user_id), "name": label, "role": "负责人"}


async def test_8d02_team_owner_and_due_date_are_readable_after_submission(eightd_case):
    case = eightd_case
    url = report_url(await case.add_report(status="D1_TEAM"))
    roster = [owner(case.engineer_id, "林艳"), {"name": "现场检验员", "role": "检验分选"}]
    due = date(2026, 12, 15).isoformat()
    read(await case.api.put(url, headers=case.engineer, json={"d1_team": roster, "due_date": due}))
    assert read(await transition(case, url, "D2_DESCRIPTION"))["capa"]["status"] == "D2_DESCRIPTION"
    report = await detail(case, url)
    assert report["d1_team"] == roster
    assert report["due_date"] == due


@pytest.mark.parametrize("invalid_owner", ["missing", "inactive", "outside_line"])
async def test_8d02_team_owner_must_be_active_and_in_scope(eightd_case, invalid_owner):
    case = eightd_case
    roster = [{"name": "现场检验员", "role": "检验分选"}]
    if invalid_owner == "inactive":
        actor = await case.db.get(User, case.manager_id)
        actor.is_active = False
        roster.append(owner(actor.user_id, actor.display_name))
    elif invalid_owner == "outside_line":
        user_id = await case.db.scalar(
            select(UserProductLine.user_id).where(UserProductLine.product_line_code == case.other_line_code)
        )
        assert user_id is not None
        roster.append(owner(user_id, "同厂其他线负责人"))
    await case.db.flush()
    url = report_url(await case.add_report(status="D1_TEAM", due_date=date(2026, 12, 15)))
    saved = await case.api.put(url, headers=case.engineer, json={"d1_team": roster})
    if saved.status_code in REJECTED:
        assert (await detail(case, url))["status"] == "D1_TEAM"
        return
    read(saved)
    await rejected_transition(case, url, current="D1_TEAM", target="D2_DESCRIPTION")


async def test_8d02_owner_transfer_moves_the_open_task(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D1_TEAM", due_date=date(2026, 12, 15))
    url = report_url(report)
    for user_id, label in ((case.engineer_id, "林艳"), (case.manager_id, "周敏"), (case.manager_id, "周敏")):
        read(await case.api.put(url, headers=case.engineer, json={"d1_team": [owner(user_id, label)]}))
    new_board = read(await case.api.get("/api/dashboard/summary", headers=case.manager))
    old_board = read(await case.api.get("/api/dashboard/summary", headers=case.engineer))
    tasks = [task for task in new_board.get("my_tasks", []) if task["source_id"] == str(report.report_id)]
    assert len(tasks) == 1 and tasks[0]["owner_id"] == str(case.manager_id)
    assert tasks[0]["due_date"] == "2026-12-15"
    assert all(task["source_id"] != str(report.report_id) for task in old_board.get("my_tasks", []))


def sampled_fact(**overrides):
    return {
        "occurred_on": DISCOVERED.isoformat(), "process_step": "OP20",
        "part_no": PART, "part_revision": "B", "lot_no": LOT, "lot_quantity": 500,
        "sample_size": 80, "sample_nonconforming": 2, "lot_nonconforming": None,
        "characteristic": "首件外径", "recorded_mm": [42.07, 42.08],
        "nominal": 42.0, "unit": "mm", "attachments": [{"lot_no": LOT, "reference": "IQC-L1120-01"}],
    } | overrides


async def test_8d03_full_sort_updates_lot_facts_preserving_original_sample(eightd_case):
    case = eightd_case
    url = report_url(await case.add_report(status="D2_DESCRIPTION"))
    sample = sampled_fact()
    read(await case.api.put(url, headers=case.engineer, json={
        "d2_description": "L1120 来料抽检 2／80 超差，整批不合格数量待核对", "d2_fact": sample,
    }))
    first = await detail(case, url)
    read(await case.api.put(url, headers=case.engineer, json={
        "d2_description": "全数分选：L1120 2／500 不合格",
        "d2_fact": sample | {"lot_nonconforming": 2},
        "revision_reason": "全数分选已完成",
    }))
    latest = await detail(case, url)
    assert first.get("d2_fact") == sample
    assert latest.get("d2_fact") == sample | {"lot_nonconforming": 2}
    histories = latest.get("d2_fact_history", [])
    assert [revision["fact"]["lot_nonconforming"] for revision in histories] == [None, 2]
    assert histories[-1]["reason"] == "全数分选已完成"


@pytest.mark.parametrize("invalid_fact", [
    {"unit": "kg"},
    {"attachments": [{"lot_no": "L1121", "reference": "IQC-L1121-01"}]},
    {"attachments": []},
], ids=["wrong-unit", "wrong-lot", "missing-source"])
async def test_8d03_unverified_or_wrong_scope_measurements_do_not_advance(eightd_case, invalid_fact):
    case = eightd_case
    url = report_url(await case.add_report(status="D2_DESCRIPTION"))
    saved = await case.api.put(url, headers=case.engineer, json={
        "d2_description": "L1120 来料外径超差", "d2_fact": sampled_fact(**invalid_fact),
    })
    if saved.status_code in REJECTED:
        assert (await detail(case, url))["status"] == "D2_DESCRIPTION"
        return
    read(saved)
    await rejected_transition(case, url, current="D2_DESCRIPTION", target="D3_INTERIM")


@pytest.fixture
def risk_provider(monkeypatch):
    async def build_test_provider(_db):
        return SimpleNamespace(model="test-risk-classifier")

    async def risk_description(_client, _prompt, _schema):
        return {"risk_level": "medium", "risk_explanation": "PV-42 批次需跟踪"}

    monkeypatch.setattr(provider_adapter, "build_client", build_test_provider)
    monkeypatch.setattr(provider_adapter, "complete_json", risk_description)


async def seed_d3_sources(case, *, inventory=500, shipment_state="checked"):
    report = await case.add_report(status="D3_INTERIM")
    connection = ERPConnection(
        name="PV-42 测试 ERP", connector_type="mock", factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code, created_by=case.engineer_id,
    )
    case.db.add(connection)
    await case.db.flush()
    balance = ERPInventoryBalance(
        connection_id=connection.connection_id, factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code, material_code=PART, lot_no=LOT,
        quantity=inventory, unit="pcs", location_code="质量隔离库",
    )
    case.db.add(balance)
    now = datetime.now(UTC)
    case.db.add(ERPSyncJob(
        connection_id=connection.connection_id, factory_id=UUID(case.factory_id), data_type="shipments",
        checkpoint=now if shipment_state == "checked" else None,
        completed_at=now if shipment_state == "checked" else None,
        status="completed" if shipment_state == "checked" else "failed",
        error_message=None if shipment_state == "checked" else "发货数据未返回",
    ))
    await seed_inspection(case)
    return report_url(report), connection, balance


async def import_d3(case, url):
    imported = read(await case.api.post(f"{url}/d3/import", headers=case.engineer, json={}))
    assert {item["snapshot_type"] for item in imported["snapshots"]} == {"inventory", "shipment", "iqc", "spc"}
    assert imported["report_status"] == "done", imported
    report = await detail(case, f"{url}/d3/report")
    assert report["run_id"] == imported["run_id"]
    return report


def pieces(data, status):
    return sum(row["qty"] for row in data["impact_qty"].get(status, []) if row["unit"] == "pcs")


async def test_8d04_report_versions_hold_observed_inventory_and_source_references(eightd_case, risk_provider):
    case = eightd_case
    url, _, balance = await seed_d3_sources(case)
    original = await import_d3(case, url)
    assert pieces(original, "inventory") == 500
    batch, = [row for row in original["batches"] if row["lot_no"] == LOT]
    assert {ref["snapshot_type"] for ref in batch["source_refs"]} >= {"inventory", "iqc"}
    balance.quantity = 498
    await case.db.flush()
    latest = await import_d3(case, url)
    assert latest["run_id"] != original["run_id"]
    assert pieces(latest, "inventory") == 498
    history = read(await case.api.get(
        f"{url}/d3/report", params={"run_id": original["run_id"]}, headers=case.viewer,
    ))
    assert pieces(history, "inventory") == 500
    assert history["report_id"] == original["report_id"]


@pytest.mark.parametrize(("shipment_state", "expected"), [("checked", "verified_zero"), ("unavailable", "unavailable")])
async def test_8d04_distinguishes_verified_zero_from_unavailable_shipments(eightd_case, risk_provider, shipment_state, expected):
    case = eightd_case
    url, _, _ = await seed_d3_sources(case, shipment_state=shipment_state)
    report = await import_d3(case, url)
    assert report.get("source_availability", {}).get("shipment") == expected
    if shipment_state == "checked":
        assert pieces(report, "shipped") == 0 and report["customer_impact"] == []
    else:
        assert report.get("unresolved_sources") == ["shipment"]


async def test_8d04_counts_linked_erp_shipment_once_and_includes_independent_business_shipment(eightd_case, risk_provider):
    case = eightd_case
    url, connection, _ = await seed_d3_sources(case, inventory=470)
    customer = await case.db.get(Customer, UUID(case.customer_id))
    for quantity in (10, 20):
        shipment = ShipmentRecord(
            customer_id=customer.customer_id, factory_id=UUID(case.factory_id),
            product_line_code=case.product_line_code, shipment_date=DISCOVERED,
            quantity=quantity, batch_no=LOT, created_by=case.engineer_id,
        )
        case.db.add(shipment)
        await case.db.flush()
        if quantity == 10:
            case.db.add(ERPShipment(
                connection_id=connection.connection_id, factory_id=UUID(case.factory_id),
                product_line_code=case.product_line_code, shipment_number="PV42-L1120-1",
                external_id="PV42-L1120-1", openqms_shipment_id=shipment.shipment_id,
                customer_code=customer.customer_code, material_code=PART, lot_no=LOT,
                quantity=quantity, shipment_date=DISCOVERED,
                erp_raw_data={"unit": "pcs", "arrival_status": "signed"},
            ))
    await case.db.flush()
    report = await import_d3(case, url)
    assert pieces(report, "inventory") == 470
    assert pieces(report, "shipped") == 30
    assert sum(q["qty"] for row in report["customer_impact"] for q in row["quantities"]) == 30


async def record_containment(case, url, *, result="completed", amount=500):
    return read(await case.api.post(f"{url}/d3/execution", headers=case.engineer, json={
        "source": "manual", "measure_text": "L1120 已隔离并核对分选与报废数量", "result_status": result,
        "evidence_refs": [{
            "name": "L1120 隔离与分选凭证", "url": "/evidence/L1120", "lot_no": LOT,
            "isolated_qty": amount, "sorted_conforming": 498, "scrapped": 2,
        }],
    }))


async def test_8d05_requires_recorded_execution_then_accepts_manual_evidence(eightd_case, risk_provider):
    case = eightd_case
    url, _, _ = await seed_d3_sources(case)
    await import_d3(case, url)
    await rejected_transition(case, url, current="D3_INTERIM", target="D4_ROOT_CAUSE")
    execution = await record_containment(case, url)
    executions = await detail(case, f"{url}/d3/executions")
    assert any(item["execution_id"] == execution["execution_id"] for item in executions)
    assert execution["evidence_refs"][0]["isolated_qty"] == 500
    assert read(await transition(case, url, "D4_ROOT_CAUSE"))["capa"]["status"] == "D4_ROOT_CAUSE"


@pytest.mark.parametrize(("state", "amount", "shipment_state"), [
    ("in_progress", 500, "checked"),
    ("completed", 400, "checked"),
    ("completed", 500, "unavailable"),
], ids=["execution-in-progress", "quantity-disagreement", "unverified-shipment-scope"])
async def test_8d05_incomplete_containment_holds_d3(eightd_case, risk_provider, state, amount, shipment_state):
    case = eightd_case
    url, _, _ = await seed_d3_sources(case, shipment_state=shipment_state)
    await import_d3(case, url)
    await record_containment(case, url, result=state, amount=amount)
    await rejected_transition(case, url, current="D3_INTERIM", target="D4_ROOT_CAUSE")


async def verify(case, url, root, conclusion, **fields):
    return await case.api.post(f"{url}/root-cause-verifications", headers=case.engineer, json={
        "root_cause_text": root, "conclusion": conclusion, "method": "measurement",
        "result": "用基准量具与原工装重复测量", "evidence_attachments": [{
            "name": "OP20 换模现场测量", "url": "/evidence/PV42-C01", "process_step": "OP20",
        }],
    } | fields)


async def test_8d06_retains_confirmed_pending_and_ruled_out_hypotheses(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D4_ROOT_CAUSE", d4_root_cause=OCCURRENCE)
    url = report_url(report)
    read(await verify(case, url, OCCURRENCE, "passed", method="reproduction"))
    read(await verify(case, url, ESCAPE, "pending", evidence_attachments=[]))
    read(await verify(case, url, GAGE, "failed", result="量具用校验件复测正常"))
    checks = await detail(case, f"{url}/root-cause-verifications")
    assert {row["root_cause_text"]: row["conclusion"] for row in checks} == {
        OCCURRENCE: "passed", ESCAPE: "pending", GAGE: "failed",
    }
    assert next(row for row in checks if row["root_cause_text"] == GAGE)["result"] == "量具用校验件复测正常"
    assert (await detail(case, url))["d4_retry_count"] == 1


async def test_8d06_occurrence_evidence_cannot_stand_in_for_unverified_escape_cause(eightd_case):
    case = eightd_case
    url = report_url(await case.add_report(status="D4_ROOT_CAUSE", d4_root_cause=OCCURRENCE))
    read(await verify(case, url, OCCURRENCE, "passed", method="reproduction"))
    read(await verify(case, url, ESCAPE, "pending", evidence_attachments=[]))
    await rejected_transition(case, url, current="D4_ROOT_CAUSE", target="D5_CORRECTION")


@pytest.mark.parametrize("invalid_proof", [
    [],
    [{"name": "OP30 现场记录", "url": "/evidence/PV42-OP30", "process_step": "OP30"}],
], ids=["missing-attachment", "wrong-process"])
async def test_8d07_invalid_proof_does_not_confirm_or_advance_a_root_cause(eightd_case, invalid_proof):
    case = eightd_case
    report = await case.add_report(
        status="D4_ROOT_CAUSE", d4_root_cause=OCCURRENCE,
        gate_evidence={"d2_fact_history": [{"fact": {"process_step": "OP20"}}]},
    )
    url = report_url(report)
    result = await verify(case, url, OCCURRENCE, "passed", evidence_attachments=invalid_proof)
    await rejected_transition(case, url, current="D4_ROOT_CAUSE", target="D5_CORRECTION")
    if result.status_code not in REJECTED:
        assert not read(result)["is_verified"]


async def test_8d07_changed_root_cause_requires_new_verification_preserving_old_proof(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D4_ROOT_CAUSE", d4_root_cause=OCCURRENCE)
    url = report_url(report)
    first = read(await verify(case, url, OCCURRENCE, "passed"))
    assert first["verified_by"] == str(case.engineer_id) and first["verified_at"] is not None
    updated_root = f"{OCCURRENCE}，并伴随夹具间隙超差"
    read(await case.api.put(url, headers=case.engineer, json={"d4_root_cause": updated_root}))
    await rejected_transition(case, url, current="D4_ROOT_CAUSE", target="D5_CORRECTION")
    saved = await detail(case, f"{url}/root-cause-verifications")
    assert first["source_proof_issued"] is False
    assert saved == [{key: value for key, value in first.items() if key != "source_proof_issued"}]
    audit = await case.db.scalar(select(AuditLog).where(
        AuditLog.record_id == report.report_id, AuditLog.action == "D4_VERIFICATION_PASSED",
    ))
    assert audit is not None and audit.operated_by == case.engineer_id
    assert audit.changed_fields["verification_id"] == first["verification_id"]
    assert audit.changed_fields["root_cause_text"] == {"changed": True}


async def test_8d07_manual_d5_stays_available_without_agent_source_confirmation(eightd_case):
    case = eightd_case
    url = report_url(await case.add_report(status="D4_ROOT_CAUSE", d4_root_cause=OCCURRENCE))
    passed = read(await verify(case, url, OCCURRENCE, "passed"))
    assert passed["source_proof_issued"] is False
    assert read(await transition(case, url, "D5_CORRECTION"))["capa"]["status"] == "D5_CORRECTION"
    response = await case.api.get(f"{url}/d5-source-confirmation", headers=case.engineer)
    assert read(response) == {"state": "unavailable", "items": []}
    assert await detail(case, f"{url}/root-cause-verifications") == [
        {key: value for key, value in passed.items() if key != "source_proof_issued"}
    ]
    correction = "更换磨损的定位销，换模后复测首件外径。"
    read(await case.api.put(url, headers=case.engineer, json={"d5_correction": correction}))
    assert (await detail(case, url))["d5_correction"] == correction


@pytest.mark.parametrize("missing_line", [False, True])
async def test_8d01_supplier_scope_required_for_create_edit_and_historical_projections(eightd_case, missing_line):
    from app.models.capa import CAPAEightD
    from app.models.supplier import Supplier
    case = eightd_case
    supplier = await case.db.get(Supplier, UUID(case.supplier_id))
    supplier.product_scope = None if missing_line else case.other_line_code
    await case.db.flush()
    number = f"8D-SUP-{uuid4().hex[:8]}"
    origin = {"kind": "internal_incident", "document_no": "现场异常-PV42", "evidence_ref": "现场原始记录-OP20"}
    denied = await create_report(case, number, origin)
    assert denied.status_code == 400, denied.text
    assert await case.db.scalar(select(CAPAEightD.report_id).where(CAPAEightD.document_no == number)) is None
    report = await case.add_report()
    denied = await case.api.put(report_url(report), headers=case.engineer, json={"supplier_id": case.supplier_id})
    assert denied.status_code == 400, denied.text
    await case.db.refresh(report)
    assert report.supplier_id is None
    report.supplier_id = supplier.supplier_id
    await case.db.flush()
    result = await detail(case, report_url(report))
    listing = await detail(case, CAPA)
    for row in (result, next(item for item in listing["items"] if item["report_id"] == str(report.report_id))):
        assert row["supplier_id"] is None and row["supplier_no"] is None and row["supplier_name"] is None


async def test_8d01_line_move_must_recheck_retained_supplier(eightd_case):
    case = eightd_case
    case.db.add(UserProductLine(user_id=case.engineer_id, product_line_code=case.other_line_code))
    report = await case.add_report(supplier_id=UUID(case.supplier_id))
    moved = {"product_line_code": case.other_line_code}
    denied = await case.api.put(report_url(report), headers=case.engineer, json=moved)
    assert denied.status_code == 400, denied.text
    await case.db.refresh(report)
    assert report.product_line_code == case.product_line_code
    result = read(await case.api.put(report_url(report), headers=case.engineer, json=moved | {"supplier_id": None}))
    assert result["product_line_code"] == case.other_line_code and result["supplier_id"] is None
