"""8D-16–19 and 8D-21–22 through authenticated CAPA and related module APIs.

The recurrence, reopening and manual risk assessment request shapes are
proposals where the product does not expose the approved operations yet.
"""

import asyncio
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.capa import CAPAEightD
from app.models.customer_quality import CustomerComplaint
from app.models.iqc_inspection import IqcInspection
from app.models.knowledge_entry import KnowledgeEntry
from app.models.product_line import ProductLine
from app.models.product_type import ProductType
from app.models.role import UserProductLine
from app.models.supplier_risk import SupplierRiskAlert
from app.models.user import User
from app.services.agent import provider_adapter
from tests.capa.conftest import _make_done_analysis

pytestmark = pytest.mark.requires_db

CAPA = "/api/capa"
LOT = "L1120"
REJECTED = {400, 403, 409, 422}
DENIED = {403, 404}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def path(report):
    return f"{CAPA}/{report.report_id}"


async def advance(case, report, target, headers=None, **kwargs):
    return await case.api.post(f"{path(report)}/advance", headers=headers or case.manager, json={
        "target_state": target,
    } | kwargs)


async def approve(case, report):
    review = await case.outcome_expectation(report)
    return await advance(case, report, "D8_CLOSURE", **review)


async def saved(case, report):
    return checked(await case.api.get(path(report), headers=case.viewer))


async def audit_records(case, report, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "capa_eightd", AuditLog.record_id == report.report_id, AuditLog.action == action,
    )))


async def prepared_report(case, status="D8_GATE_PENDING", **overrides):
    fields = {
        "status": status, "d1_team": [{"name": "林艳", "role": "负责人"}],
        "d2_description": "OR-PV42 B 版 L1120 抽检 80 件发现 2 件外径超差",
        "d3_interim": "L1120 隔离 500，分选合格 498，报废 2",
        "d4_root_cause": "定位销磨损造成错模，换模后漏做首件外径检查",
        "d5_correction": "更换定位销，实施换模首件外径检查",
        "d6_verification": "整改后 3 批，每批抽 80 件，首件有实测且零超差",
        "d7_prevention": "培训交接负责人并采用已批准的首件检查要求",
        "d8_closure": "周敏复核，批准关闭",
    }
    return await case.add_report(**(fields | overrides))


async def ready_for_approval(case, **overrides):
    """Arrange a checked no-affected result for tests of the subsequent business decision."""
    report = await prepared_report(case, **overrides)
    await case.add_verified_cause(report)
    engineer = await case.db.get(User, case.engineer_id)
    await _make_done_analysis(case.db, report, engineer, [])
    await case.db.commit()
    checked(await case.api.post(
        f"{path(report)}/doc-gate/confirm-no-affected", headers=case.engineer,
        json={"reason": "核对本厂线在用的首件和反应计划后确认无需变更"},
    ))
    assert checked(await advance(case, report, "D8_APPROVAL_PENDING", case.engineer))["capa"]["status"] == "D8_APPROVAL_PENDING"
    return report


@pytest.fixture
def evidence_provider(monkeypatch):
    """Provide the external knowledge summary while using real CAPA and scope services."""
    async def client(db):
        return provider_adapter.ProviderClient(provider="openai", client=object(), model="8d-test")

    async def complete(client, prompt, schema):
        return {"lesson_summary": "更换定位销并在换模后保存首件实测", "tags": ["PV-42", "定位销", "首件"]}

    monkeypatch.setattr(provider_adapter, "build_client", client)
    monkeypatch.setattr(provider_adapter, "complete_json", complete)
    return client


async def test_8d16_scar_is_linked_in_both_directions_with_its_own_status(eightd_case):
    case = eightd_case
    report = await prepared_report(case, "D3_INTERIM", supplier_id=UUID(case.supplier_id))
    response = await case.api.post(f"{path(report)}/trigger-scar", headers=case.engineer, json={
        "supplier_id": case.supplier_id, "requested_action": "核对苏州制造点换模首件",
        "affected_batches": [LOT],
    })
    scar = checked(response)
    assert scar["capa_ref_id"] == str(report.report_id) and scar["supplier_id"] == case.supplier_id
    assert scar["product_line_code"] == case.product_line_code and LOT in scar["description"]
    back = await saved(case, report)
    assert back["linked_scar"]["scar_no"] == scar["scar_no"]
    assert back["linked_scar"]["status"] == scar["status"]
    assert back["status"] == "D3_INTERIM"


async def test_8d16_closure_preserves_open_related_decisions(eightd_case, evidence_provider):
    case = eightd_case
    report = await ready_for_approval(case)
    factory = UUID(case.factory_id)
    customer = UUID(case.customer_id)
    scope = {"factory_id": factory, "product_line_code": case.product_line_code, "created_by": case.engineer_id}
    scar = checked(await case.api.post(f"{path(report)}/trigger-scar", headers=case.engineer, json={
        "supplier_id": case.supplier_id, "affected_batches": [LOT],
    }))
    complaint = CustomerComplaint(
        **scope, complaint_no=f"CQ-8D-{uuid4().hex[:8]}", customer_id=customer,
        product_id="OR-PV42", batch_no=LOT, status="investigating", severity="严重", category="function",
        defect_desc="密封圈外径超差", received_date=date(2026, 11, 16), capa_ref_id=report.report_id,
    )
    program = AuditProgram(
        **scope, program_no=f"AP-8D-{uuid4().hex[:8]}", program_year=2026, audit_type="customer",
        scope="OP20", criteria="A-PV-2026 第 2 版", status="active",
    )
    case.db.add_all([complaint, program])
    await case.db.flush()
    plan = AuditPlan(
        **scope, program_id=program.program_id, plan_no=f"CA-8D-{uuid4().hex[:8]}",
        audit_scope="OP20", audit_criteria=program.criteria, audit_category="customer",
        customer_name="客户 A", customer_type="OEM", status="in_progress", planned_date=date(2026, 11, 16),
    )
    case.db.add(plan)
    await case.db.flush()
    finding = AuditFinding(
        audit_id=plan.audit_id, factory_id=factory, finding_type="major_nc", description="F01 缺首件记录",
        status="in_progress", created_by=case.engineer_id, capa_ref_id=report.report_id,
    )
    alert = SupplierRiskAlert(
        supplier_id=UUID(case.supplier_id), factory_id=factory, product_line_code=case.product_line_code,
        risk_level="high", risk_score=80, quality_score=100, delivery_score=0, compliance_score=0,
        status="open", linked_capa_id=report.report_id, snapshot_date=date(2026, 11, 16),
    )
    inspection = IqcInspection(
        factory_id=factory, product_line_code=case.product_line_code, supplier_id=UUID(case.supplier_id),
        inspection_no=f"IQC-8D-{uuid4().hex[:8]}", part_no="OR-PV42", lot_no=LOT, lot_qty=500,
        sample_qty=80, defect_qty=2, inspection_result="reject", status="completed",
    )
    case.db.add_all([finding, alert, inspection])
    await case.db.flush()

    assert checked(await approve(case, report))["capa"]["status"] == "D8_CLOSURE"
    fresh = await saved(case, report)
    assert fresh["linked_scar"]["status"] == scar["status"]
    for record in (complaint, finding, alert, inspection):
        await case.db.refresh(record)
    assert (complaint.status, finding.status, finding.customer_confirmed) == ("investigating", "in_progress", False)
    assert alert.status in {"open", "pending_review"}
    assert inspection.inspection_result == "reject"


async def test_8d17_no_similar_product_records_empty_assessment(eightd_case, evidence_provider):
    case = eightd_case
    report = await ready_for_approval(case)
    result = checked(await approve(case, report))["capa"]
    assert result["status"] == "D8_CLOSURE"
    check = result["lateral_diffusion"]
    assert check["status"] == "empty" and check["similar_products"] == []


async def add_similar_line(case):
    product_type = ProductType(code=f"PV42-{uuid4().hex[:8]}", name="PV-42 泵体")
    case.db.add(product_type)
    await case.db.flush()
    for code in (case.product_line_code, case.other_line_code):
        line = await case.db.get(ProductLine, code)
        line.product_type_code = product_type.code
    case.db.add(UserProductLine(user_id=case.manager_id, product_line_code=case.other_line_code))
    await case.db.flush()
    return product_type.code


def risk_assessment(case, product_type, *, unresolved=False):
    return {
        "product_type_code": product_type, "product_line_code": case.other_line_code,
        "hit_criteria": ["same_product_type"], "status": "pending_scope" if unresolved else "evaluated",
        "decision": "notify", "reason": "相同产品型式，需抽查换模首件控制", "responsible_user_id": str(case.manager_id),
        "follow_up_action": "核对同型产品在用的换模首件记录", "evidence_refs": ["PV42-B-OP20 同型产品核对单"],
    }


async def test_8d17_manual_assessment_allows_closure_when_automated_advice_is_unavailable(eightd_case):
    case = eightd_case
    similar_type = await add_similar_line(case)
    report = await ready_for_approval(case)
    proposal = risk_assessment(case, similar_type)
    reviewed = checked(await case.api.post(f"{path(report)}/lateral-diffusion/manual-assessment", headers=case.manager, json={
        "assessments": [proposal],
    }))
    assert reviewed["assessments"][0]["evidence_refs"] == proposal["evidence_refs"]
    completed = checked(await approve(case, report))["capa"]
    assert completed["status"] == "D8_CLOSURE"
    assert (await saved(case, report))["lateral_diffusion"]["assessments"][0]["decision"] == "notify"


async def test_8d17_critical_similar_scope_stays_open_until_human_decision(eightd_case):
    case = eightd_case
    similar_type = await add_similar_line(case)
    report = await ready_for_approval(case)
    proposal = risk_assessment(case, similar_type, unresolved=True)
    pending = checked(await case.api.post(f"{path(report)}/lateral-diffusion/manual-assessment", headers=case.manager, json={
        "assessments": [proposal],
    }))
    assert pending["assessments"][0]["status"] == "pending_scope"
    refused = await approve(case, report)
    assert refused.status_code in REJECTED, refused.text
    assert (await saved(case, report))["status"] == "D8_APPROVAL_PENDING"


async def test_8d17_unreviewed_similar_scope_keeps_approval_pending(eightd_case, evidence_provider):
    case = eightd_case
    await add_similar_line(case)
    report = await ready_for_approval(case)
    rejected = await approve(case, report)
    assert rejected.status_code in REJECTED, rejected.text
    assert (await saved(case, report))["status"] == "D8_APPROVAL_PENDING"
    assert not await audit_records(case, report, "D8_APPROVED")


async def test_8d18_recurrence_replays_return_one_new_linked_report(eightd_case):
    case = eightd_case
    original = await prepared_report(case, "D8_CLOSURE")
    request = {"source_ref": "IQC-PV42-L1127", "lot_no": "L1127", "description": "后续制造批外径再次超差"}
    route = f"{path(original)}/recurrences"
    first = checked(await case.api.post(route, headers=case.engineer, json=request))
    duplicate = checked(await case.api.post(route, headers=case.engineer, json=request))
    assert first["report_id"] == duplicate["report_id"] != str(original.report_id)
    assert first["previous_report_id"] == str(original.report_id)
    assert first["lot_no"] == "L1127"
    assert (await saved(case, original))["status"] == "D8_CLOSURE"


async def test_8d18_reopen_preserves_previous_approval_and_requires_fresh_evidence(eightd_case):
    case = eightd_case
    original = await prepared_report(case, "D8_CLOSURE")
    case.db.add(AuditLog(table_name="capa_eightd", record_id=original.report_id, operated_by=case.manager_id,
                         action="D8_APPROVED", changed_fields={"new_status": "D8_CLOSURE", "closure_version": 1}))
    await case.db.flush()
    route = f"{path(original)}/reopen"
    request = {"reason": "D6 第三批误引用其他产品线", "invalidated_evidence": ["PV42-D6-B03"]}
    denied = await case.api.post(route, headers=case.engineer, json=request)
    assert denied.status_code in DENIED, denied.text
    reopened = checked(await case.api.post(route, headers=case.manager, json=request))
    assert reopened["report_id"] == str(original.report_id)
    assert reopened["status"] == "D6_VERIFICATION"
    assert reopened["previous_closures"][0]["version"] == 1
    assert reopened["previous_closures"][0]["approved_by"] == str(case.manager_id)
    assert (await advance(case, original, "D8_CLOSURE")).status_code in REJECTED


async def test_8d19_knowledge_replays_keep_one_source_and_respect_scope(eightd_case, evidence_provider):
    case = eightd_case
    report = await ready_for_approval(case)
    assert checked(await approve(case, report))["capa"]["status"] == "D8_CLOSURE"
    first = checked(await case.api.post(f"{path(report)}/sink-knowledge", headers=case.engineer))
    repeat = checked(await case.api.post(f"{path(report)}/sink-knowledge", headers=case.engineer))
    assert first["entry_id"] == repeat["entry_id"] and first["source_id"] == str(report.report_id)
    listing = checked(await case.api.get("/api/knowledge/entries", headers=case.viewer, params={"q": report.document_no}))
    assert [item["entry_id"] for item in listing["items"]] == [first["entry_id"]]
    entry_url = f"/api/knowledge/entries/{first['entry_id']}"
    knowledge = checked(await case.api.get(entry_url, headers=case.viewer))
    assert "定位销" in knowledge["fields"]["d4_root_cause"]
    assert "首件" in knowledge["fields"]["d5"]
    for headers in (case.other_line, case.other_factory):
        hidden = await case.api.get(entry_url, headers=headers)
        assert hidden.status_code in DENIED, hidden.text


async def test_8d19_failed_knowledge_retry_leaves_closed_source_then_recovers(eightd_case, evidence_provider, monkeypatch):
    case = eightd_case
    report = await prepared_report(case, "D8_CLOSURE")

    async def unavailable(db):
        raise provider_adapter.ProviderNotConfiguredError("test provider outage")

    route = f"{path(report)}/sink-knowledge"
    with monkeypatch.context() as outage:
        outage.setattr(provider_adapter, "build_client", unavailable)
        failed = await case.api.post(route, headers=case.engineer)
    assert failed.status_code == 422, failed.text
    assert (await saved(case, report))["status"] == "D8_CLOSURE"
    result = checked(await case.api.post(route, headers=case.engineer))
    assert result["source_id"] == str(report.report_id)
    entries = list(await case.db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.source_id == report.report_id)))
    assert [str(entry.entry_id) for entry in entries] == [result["entry_id"]]


@pytest.mark.parametrize("actor", ["viewer", "other_line", "other_factory"])
async def test_8d21_non_editor_cannot_modify_directly(eightd_case, actor):
    case = eightd_case
    report = await case.add_report()
    response = await case.api.put(path(report), headers=getattr(case, actor), json={"title": "错误产品线修改"})
    assert (await saved(case, report))["title"] == report.title
    assert response.status_code in DENIED, response.text


@pytest.mark.parametrize("operation", ["detail", "history", "advance", "ppt"])
@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
async def test_8d21_scope_applies_to_direct_actions_and_exports(eightd_case, operation, actor):
    case = eightd_case
    report = await prepared_report(case, "D8_CLOSURE" if operation == "ppt" else "D1_TEAM")
    methods = {
        "detail": ("GET", "", None), "history": ("GET", "/root-cause-verifications", None),
        "advance": ("POST", "/advance", {"target_state": "D2_DESCRIPTION"}), "ppt": ("POST", "/ppt-export", None),
    }
    method, suffix, payload = methods[operation]
    denied = await case.api.request(method, f"{path(report)}{suffix}", headers=getattr(case, actor), json=payload)
    state = await saved(case, report)
    assert state["status"] == report.status
    assert denied.status_code in DENIED, f"{operation}: HTTP {denied.status_code}"


async def test_8d21_tenant_boundary_denies_read_write_and_shared_evidence(eightd_tenants):
    (owner, report), (other, outside) = eightd_tenants
    assert (await saved(owner, report))["report_id"] == str(report.report_id)
    assert (await saved(other, outside))["report_id"] == str(outside.report_id)
    for method, suffix, payload in (
        ("GET", "", None), ("GET", "/root-cause-verifications", None),
        ("PUT", "", {"title": "跨租户修改"}), ("POST", "/ppt-export", None),
    ):
        request = await other.api.request(method, f"{path(report)}{suffix}", headers=other.manager, json=payload)
        assert request.status_code in DENIED, request.text
    assert (await saved(owner, report))["title"] == report.title


async def test_8d22_concurrent_creation_keeps_one_report_and_one_audit(eightd_committed_case):
    case = eightd_committed_case
    number = f"8D-L1120-{uuid4().hex[:8]}"
    request = {"title": "L1120 外径超差", "document_no": number, "product_line_code": case.product_line_code}
    responses = await asyncio.gather(*[case.api.post(CAPA, headers=case.engineer, json=request) for _ in range(2)])
    stored = list(await case.db.scalars(select(CAPAEightD).where(CAPAEightD.document_no == number)))
    assert len(stored) == 1, [(response.status_code, response.text) for response in responses]
    assert any(response.is_success for response in responses)
    assert all(response.is_success or response.status_code in REJECTED for response in responses)
    assert len(await audit_records(case, stored[0], "CREATE")) == 1


@pytest.mark.parametrize("second_target", ["D8_CLOSURE", "D7_PREVENTION"])
async def test_8d22_competing_approval_decisions_have_one_effect(eightd_committed_case, evidence_provider, second_target):
    case = eightd_committed_case
    report = await ready_for_approval(case)
    second_args = {"reject_reason": "验证记录需重新核对"} if second_target == "D7_PREVENTION" else {}
    first_review = await case.outcome_expectation(report, case.manager)
    second_review = await case.outcome_expectation(report, case.second_manager)
    assert first_review == second_review
    outcomes = await asyncio.gather(
        advance(case, report, "D8_CLOSURE", **first_review),
        advance(case, report, second_target, case.second_manager, **second_review, **second_args),
    )
    assert sum(response.is_success for response in outcomes) == 1, [(r.status_code, r.text) for r in outcomes]
    assert all(response.is_success or response.status_code in REJECTED for response in outcomes)
    approved = await audit_records(case, report, "D8_APPROVED")
    rejected = await audit_records(case, report, "D8_REJECTED")
    assert len(approved) + len(rejected) == 1
    assert (await saved(case, report))["status"] == ("D8_CLOSURE" if approved else "D7_PREVENTION")


async def test_8d22_failed_signoff_rolls_back_knowledge_and_retry_is_single(eightd_committed_case, evidence_provider):
    case = eightd_committed_case
    report = await ready_for_approval(case)
    await case.db.execute(text("ALTER TABLE audit_logs ADD CONSTRAINT block_8d_approval CHECK (action <> 'D8_APPROVED')"))
    await case.db.commit()
    outcome = await approve(case, report)
    assert not outcome.is_success, outcome.text
    assert (await saved(case, report))["status"] == "D8_APPROVAL_PENDING"
    assert not await audit_records(case, report, "D8_APPROVED")
    assert not list(await case.db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.source_id == report.report_id)))
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT block_8d_approval"))
    await case.db.commit()
    assert checked(await approve(case, report))["capa"]["status"] == "D8_CLOSURE"
    assert len(await audit_records(case, report, "D8_APPROVED")) == 1


@pytest.mark.parametrize("level", [0, 1, 2])
async def test_8d16_scar_creation_needs_target_permission(eightd_case, level):
    from sqlalchemy import update
    from app.models.role import RolePermission
    from app.models.supplier import SupplierSCAR

    case = eightd_case
    report = await prepared_report(case, "D3_INTERIM", supplier_id=UUID(case.supplier_id))
    role = await case.db.scalar(select(User.role_id).where(User.user_id == case.engineer_id))
    await case.db.execute(update(RolePermission).where(
        RolePermission.role_id == role, RolePermission.module == "scar",
    ).values(permission_level=level))
    response = await case.api.post(f"{path(report)}/trigger-scar", headers=case.engineer,
                                   json={"supplier_id": case.supplier_id})
    await case.db.refresh(report)
    if level == 2:
        assert checked(response)["scar_id"] == str(report.scar_ref_id)
    else:
        assert response.status_code == 403
        assert report.scar_ref_id is None
        assert not await case.db.scalar(select(SupplierSCAR.scar_id).where(
            SupplierSCAR.capa_ref_id == report.report_id))
        assert not await case.db.scalar(select(AuditLog.log_id).where(
            AuditLog.record_id == report.report_id, AuditLog.action == "SCAR_TRIGGERED"))
