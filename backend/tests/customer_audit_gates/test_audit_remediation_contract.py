"""CA-07–14 and CA-18 via the public audit API and PostgreSQL.

The correction details, verification attempts, links and submissions APIs
express proposed test contracts where no public operation currently exists.
Customer confirmations, plan completion and finding closure use current routes.
"""

import asyncio
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.role import RolePermission
from app.models.user import User

PLANS = "/api/audit-plans"
FINDINGS = "/api/audit-findings"
REJECTED = {400, 409, 422}
DENIED = {403, 404}
CONFIRM_DATE = "2026-11-25"
ROOT_CAUSE = "换模检查表缺少首件确认，5 次换模中 2 次漏记"
ACTION = "在 OP20 换模放行前强制记录首件外径并由班长复核"
REPORT_ATTACHMENT = {
    "file_name": "客户 A 审核报告 V2.pdf",
    "file_url": "/attachments/ca-pv42-audit-v2.pdf",
}
F01_ATTACHMENT = {
    "file_name": "F01 客户完成确认 V2.pdf",
    "file_url": "/attachments/ca-pv42-f01-v2.pdf",
}
F02_ATTACHMENT = {
    "file_name": "F02 客户完成确认 V1.pdf",
    "file_url": "/attachments/ca-pv42-f02-v1.pdf",
}
SUPPLEMENT_ATTACHMENT = {
    "file_name": "F01 客户要求补件 V1.pdf",
    "file_url": "/attachments/ca-pv42-f01-v1-supplement.pdf",
}
pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def plan_path(plan):
    return f"{PLANS}/{plan.audit_id}"


def finding_path(finding):
    return f"{FINDINGS}/{finding.finding_id}"


async def get_finding(case, finding):
    return checked(await case.api.get(finding_path(finding), headers=case.viewer))


async def close_finding(case, finding, headers=None):
    return await case.api.post(f"{finding_path(finding)}/close", headers=headers or case.manager)


async def completion(case, plan, headers=None):
    return await case.api.post(f"{plan_path(plan)}/complete", headers=headers or case.manager)


async def audit_events(case, row_id, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == row_id,
        AuditLog.action == action,
    )))


async def prepared_major(case, plan=None, **overrides):
    if plan is None:
        plan = await case.add_plan(status="in_progress", actual_date=date(2026, 11, 16))
    finding = await case.add_finding(plan, **({
        "finding_type": "major_nc",
        "clause_ref": "A-PV-2026 v2 §4.2",
        "description": "F01 / OP20 抽查 5 次换模中有 2 次缺首件检查记录",
        "root_cause": ROOT_CAUSE,
        "corrective_action": ACTION,
        "status": "in_progress",
    } | overrides))
    return plan, finding


def confirmation(case, finding, *, version, decision="corrective_action_accepted", **overrides):
    attachment = F01_ATTACHMENT if finding.finding_type == "major_nc" else F02_ATTACHMENT
    return {
        "confirmation_date": CONFIRM_DATE,
        "attachments": [attachment],
        "customer_id": case.customer_id,
        "finding_id": str(finding.finding_id),
        "confirmer_name": "客户 A 审核员",
        "evidence_version": version,
        "decision": decision,
    } | overrides


async def register_confirmation(case, finding, payload, headers=None):
    return await case.api.post(
        f"{finding_path(finding)}/customer-confirm", headers=headers or case.engineer, json=payload,
    )


def measurements():
    return [
        {
            "changeover_id": f"OP20-C0{index}", "process_step": "OP20", "date": f"2026-11-{day}",
            "spec_revision": "PV-42-B", "outer_diameter_mm": diameter,
            "record_reference": f"FA-PV42-C0{index}",
        }
        for index, day, diameter in ((1, 20, 42.01), (2, 21, 42.0), (3, 22, 41.99))
    ]


def effectiveness_request(case, records):
    return {
        "criteria": {
            "minimum_changeovers": 3, "process_step": "OP20", "spec_revision": "PV-42-B",
            "lower_limit_mm": 41.95, "upper_limit_mm": 42.05, "correction_effective_date": "2026-11-19",
        },
        "verifier_id": str(case.manager_id),
        "records": records,
    }


async def submit(case, finding, version, *, state="delivered", records=None, **kwargs):
    if records is None:
        records = [item["record_reference"] for item in measurements()]
    return await case.api.post(f"{finding_path(finding)}/submissions", headers=case.engineer, json={
        "version": version,
        "customer_id": case.customer_id,
        "recipient": "客户 A 审核员",
        "requested_at": "2026-11-23T09:00:00+08:00",
        "evidence_references": records,
        "delivery_status": state,
        "delivery_reference": f"MAIL-PV42-{finding.finding_id.hex[:8]}-V{version}" if state == "delivered" else None,
    } | kwargs)


async def test_ca07_correction_plan_and_execution_are_read_back_separately(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    remediation = {
        "temporary_control": "暂停未确认首件的换模批次放行",
        "root_cause_evidence": ["OP20 换模记录 C01-C05"],
        "planned_date": "2026-11-19",
        "implemented_at": "2026-11-19T14:00:00+08:00",
        "implementation_evidence": [{"reference": "OP20-LPA-19", "process_step": "OP20"}],
    }
    checked(await case.api.put(finding_path(finding), headers=case.engineer, json={
        "root_cause": ROOT_CAUSE,
        "correction": "补建换模首件确认卡，历史缺失记录保留",
        "corrective_action": ACTION,
        "remediation": remediation,
    }))
    read_back = await get_finding(case, finding)
    assert read_back["root_cause"] == ROOT_CAUSE
    assert read_back["corrective_action"] == ACTION
    assert read_back["remediation"] == remediation


@pytest.mark.parametrize("missing", ["root_cause", "corrective_action"])
async def test_ca07_basic_close_rejects_missing_root_cause_or_action(ca_case, missing):
    case = ca_case
    _, finding = await prepared_major(case, customer_confirmed=True, **{missing: None})
    response = await close_finding(case, finding)
    assert response.status_code in REJECTED, response.text
    assert (await get_finding(case, finding))["status"] == "in_progress"


@pytest.mark.parametrize("evidence", ["plan_only", "wrong_process", "training_only"])
async def test_ca07_unproven_execution_does_not_close_finding(ca_case, evidence):
    case = ca_case
    descriptions = {
        "plan_only": "计划下周上线首件门禁",
        "wrong_process": "OP30 已上线首件门禁，来源 OP30-LPA-19",
        "training_only": "只提供培训签到表",
    }
    _, finding = await prepared_major(case, correction=descriptions[evidence], customer_confirmed=True)
    response = await close_finding(case, finding)
    assert response.status_code in REJECTED, response.text
    assert (await get_finding(case, finding))["status"] == "in_progress"


async def test_ca08_three_distinct_in_spec_changeovers_become_traceable_verification(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    records = measurements()
    path = f"{finding_path(finding)}/effectiveness-verifications"
    verified = checked(await case.api.post(path, headers=case.manager, json=effectiveness_request(case, records)))
    assert verified["result"] == "passed"
    assert verified["verifier_id"] == str(case.manager_id)
    assert verified["records"] == records
    attempts = checked(await case.api.get(path, headers=case.viewer))["items"]
    assert attempts[-1]["verification_id"] == verified["verification_id"]


@pytest.mark.parametrize("defect", [
    "one_missing", "duplicate_changeover", "wrong_process", "out_of_limit", "pre_correction", "wrong_spec",
])
async def test_ca08_nonconforming_verification_is_retained_and_stays_unverified(ca_case, defect):
    case = ca_case
    _, finding = await prepared_major(case)
    records = measurements()
    if defect == "one_missing":
        records.pop()
    elif defect == "duplicate_changeover":
        records[-1]["changeover_id"] = records[0]["changeover_id"]
    else:
        fields = {
            "wrong_process": {"process_step": "OP30"},
            "out_of_limit": {"outer_diameter_mm": 42.10},
            "pre_correction": {"date": "2026-11-17"},
            "wrong_spec": {"spec_revision": "PV-42-A"},
        }
        records[-1].update(fields[defect])
    path = f"{finding_path(finding)}/effectiveness-verifications"
    response = await case.api.post(path, headers=case.manager, json=effectiveness_request(case, records))
    if response.is_success:
        assert response.json()["result"] == "failed"
    else:
        assert response.status_code in REJECTED, response.text
    attempts = checked(await case.api.get(path, headers=case.viewer))["items"]
    assert attempts[-1]["result"] == "failed" and attempts[-1]["records"] == records
    detail = await get_finding(case, finding)
    assert detail["status"] != "closed" and detail["effectiveness_status"] != "passed"
    assert detail["pending_action"]["assignee_id"] == str(case.engineer_id)


async def test_ca09_capa_creation_and_linking_require_distinct_target_permissions(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    target = await case.add_capa()
    path = finding_path(finding)
    payload = {"kind": "capa", "record_id": str(target.report_id)}
    grant = update(RolePermission).where(
        RolePermission.role_id == select(User.role_id).where(User.user_id == case.engineer_id).scalar_subquery(),
        RolePermission.module == Module.CAPA,
    )
    await case.db.execute(grant.values(permission_level=PermissionLevel.NONE))
    denied = await case.api.post(f"{path}/links", headers=case.engineer, json=payload)
    assert denied.status_code == 403 and target.document_no not in denied.text
    assert (await get_finding(case, finding))["capa_ref_id"] is None
    await case.db.execute(grant.values(permission_level=PermissionLevel.VIEW))
    count = select(func.count()).select_from(CAPAEightD)
    before = await case.db.scalar(count)
    assert (await case.api.post(f"{path}/create-capa", headers=case.engineer)).status_code == 403
    assert await case.db.scalar(count) == before
    assert (await get_finding(case, finding))["capa_ref_id"] is None
    linked = checked(await case.api.post(f"{path}/links", headers=case.engineer, json=payload))
    assert linked["document_no"] == target.document_no
    await case.db.execute(grant.values(permission_level=PermissionLevel.NONE))
    assert (await case.api.post(f"{path}/links", headers=case.engineer, json=payload)).status_code == 403


async def test_ca09_create_eight_d_preserves_factory_line_and_single_link(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    path = f"{finding_path(finding)}/create-capa"
    created = checked(await case.api.post(path, headers=case.engineer))
    retry = await case.api.post(path, headers=case.engineer)
    linked = await case.db.get(CAPAEightD, UUID(created["capa_id"]))
    assert linked.factory_id == UUID(case.factory_id)
    assert linked.product_line_code == case.product_line_code
    assert (await get_finding(case, finding))["capa_ref_id"] == created["capa_id"]
    assert retry.status_code in REJECTED or checked(retry)["capa_id"] == created["capa_id"], retry.text


@pytest.mark.parametrize("capa_status", ["D3_INTERIM", "D8_CLOSURE"])
async def test_ca09_eight_d_closure_cannot_replace_finding_verification(ca_case, capa_status):
    case = ca_case
    capa = await case.add_capa(status=capa_status)
    _, finding = await prepared_major(case, capa_ref_id=capa.report_id, customer_confirmed=True)
    denied = await close_finding(case, finding)
    assert denied.status_code in REJECTED, denied.text
    detail = await get_finding(case, finding)
    assert (detail["status"], detail["capa_ref_id"]) == ("in_progress", str(capa.report_id))


@pytest.mark.parametrize("out_of_scope", ["line", "factory"])
async def test_ca09_cannot_link_formally_closed_eight_d_from_another_scope(ca_case, out_of_scope):
    case = ca_case
    _, finding = await prepared_major(case)
    own = await case.add_capa(status="D8_CLOSURE")
    checked(await case.api.post(f"{finding_path(finding)}/links", headers=case.engineer, json={
        "kind": "capa", "record_id": str(own.report_id),
    }))
    scope = (
        {"product_line_code": case.other_line_code} if out_of_scope == "line"
        else {"factory_id": UUID(case.other_factory_id), "product_line_code": case.other_factory_line_code}
    )
    wrong = await case.add_capa(status="D8_CLOSURE", **scope)
    response = await case.api.post(f"{finding_path(finding)}/links", headers=case.engineer, json={
        "kind": "capa", "record_id": str(wrong.report_id),
    })
    assert response.status_code in DENIED | REJECTED, response.text
    assert (await get_finding(case, finding))["capa_ref_id"] == str(own.report_id)


@pytest.mark.parametrize("revision", ["approved_applied", "draft", "wrong_step", "old_in_use"])
async def test_ca10_control_plan_change_tracks_formal_revision_and_shopfloor_use(ca_case, revision):
    case = ca_case
    _, finding = await prepared_major(case)
    control_plan = ControlPlan(
        document_no=f"CP-PV42-{uuid4().hex[:9]}", title="PV-42 换模首件检查",
        factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        version=2, status="draft" if revision == "draft" else "approved", created_by=case.engineer_id,
    )
    item = ControlPlanItem(
        control_plan=control_plan, step_no="OP30" if revision == "wrong_step" else "OP20",
        factory_id=control_plan.factory_id,
        characteristic_no="FA-OD", product_characteristic="换模首件外径",
        sample_frequency="每次换模首件", specification_tolerance="42.00 ± 0.05 mm",
    )
    case.db.add(item)
    await case.db.flush()
    payload = {
        "kind": "control_plan",
        "record_id": str(control_plan.cp_id),
        "revision": 2,
        "process_step": "OP20",
        "control_item_id": str(item.item_id),
        "effective_date": "2026-11-19",
        "shopfloor_evidence": {
            "reference": "OP20-现场-首件交接表",
            "in_use_revision": 1 if revision == "old_in_use" else 2,
        },
    }
    link = checked(await case.api.post(f"{finding_path(finding)}/links", headers=case.engineer, json=payload))
    assert link["revision"] == 2
    assert link["document_no"] == control_plan.document_no
    assert link["shopfloor_evidence"] == payload["shopfloor_evidence"]
    assert link["requirement_satisfied"] is (revision == "approved_applied")
    if revision != "approved_applied":
        denied = await close_finding(case, finding)
        assert denied.status_code in REJECTED, denied.text


async def test_ca11_submission_history_distinguishes_draft_failure_and_delivery(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    for version, status in enumerate(("draft", "failed", "delivered"), start=1):
        result = checked(await submit(case, finding, version, state=status))
        assert result["delivery_status"] == status
        assert result["customer_id"] == case.customer_id and result["version"] == version
    history = checked(await case.api.get(f"{finding_path(finding)}/submissions", headers=case.viewer))["items"]
    assert {item["version"]: item["delivery_status"] for item in history} == {1: "draft", 2: "failed", 3: "delivered"}
    for item in history:
        assert bool(item["delivery_reference"]) is (item["delivery_status"] == "delivered")
        assert item["recipient"] == "客户 A 审核员"
        assert len(item["evidence_references"]) == 3 and item["requested_at"]


async def test_ca11_late_plan_acceptance_is_bound_to_original_submission(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    checked(await submit(case, finding, 1))
    checked(await submit(case, finding, 2))
    recorded = checked(await register_confirmation(case, finding, confirmation(
        case, finding, version=1, decision="plan_accepted",
    )))
    assert recorded["customer_confirmed"] is False
    assert recorded["current_submitted_version"] == 2
    assert recorded["confirmation_history"][-1]["evidence_version"] == 1
    assert recorded["confirmation_history"][-1]["decision"] == "plan_accepted"


async def test_ca12_confirmation_records_date_and_file_on_selected_finding(ca_case):
    case = ca_case
    plan, major = await prepared_major(case)
    minor = await case.add_finding(plan, finding_type="minor_nc", description="F02 现场仍使用旧指导书")
    checked(await submit(case, minor, 1, records=["WI-OP20-V2"]))
    confirmed = checked(await register_confirmation(case, minor, confirmation(case, minor, version=1)))
    assert confirmed["customer_confirmed"] and confirmed["status"] != "closed"
    assert confirmed["customer_confirmation_date"] == CONFIRM_DATE
    assert confirmed["customer_confirmation_attachments"][0]["file_name"] == F02_ATTACHMENT["file_name"]
    unaffected = await get_finding(case, major)
    assert unaffected["customer_confirmed"] is False and unaffected["status"] == "in_progress"


async def test_ca12_f01_stays_open_until_the_customer_accepts_supplementary_v2(ca_case):
    case = ca_case
    plan, major = await prepared_major(case)
    minor = await case.add_finding(plan, finding_type="minor_nc", description="F02 现场仍使用旧指导书")
    for finding in (major, minor):
        evidence = ["FA-PV42-C01", "FA-PV42-C02", "FA-PV42-C03-result-only"] if finding is major else ["WI-OP20-V2"]
        checked(await submit(case, finding, 1, records=evidence))
    checked(await register_confirmation(case, minor, confirmation(case, minor, version=1)))
    supplement = checked(await register_confirmation(case, major, confirmation(
        case, major, version=1, decision="supplement_required",
        attachments=[SUPPLEMENT_ATTACHMENT], missing_evidence=["FA-PV42-C03"],
    )))
    assert supplement["customer_confirmed"] is False
    assert supplement["confirmation_history"][-1]["missing_evidence"] == ["FA-PV42-C03"]
    assert (await get_finding(case, minor))["customer_confirmed"] is True
    premature = await close_finding(case, major)
    assert premature.status_code in REJECTED, premature.text

    verified = checked(await case.api.post(
        f"{finding_path(major)}/effectiveness-verifications", headers=case.manager,
        json=effectiveness_request(case, measurements()),
    ))
    assert verified["result"] == "passed"
    checked(await submit(case, major, 2))
    corrected = checked(await register_confirmation(case, major, confirmation(case, major, version=2)))
    assert corrected["customer_confirmed"] is True
    assert [(r["evidence_version"], r["decision"]) for r in corrected["confirmation_history"]] == [
        (1, "supplement_required"), (2, "corrective_action_accepted"),
    ]
    assert corrected["confirmation_history"][-1]["confirmer_name"] == "客户 A 审核员"
    assert checked(await close_finding(case, major))["status"] == "closed"
    assert (await get_finding(case, minor))["customer_confirmed"] is True


@pytest.mark.parametrize("bad_field", ["attachments", "customer_id", "confirmer_name", "confirmation_date", "finding_id", "evidence_version"])
async def test_ca12_missing_or_mismatched_proof_cannot_create_customer_confirmation(ca_case, bad_field):
    case = ca_case
    _, finding = await prepared_major(case)
    invalid = {
        "attachments": [],
        "customer_id": case.other_customer_id,
        "confirmer_name": "",
        "confirmation_date": None,
        "finding_id": str(uuid4()),
        "evidence_version": 99,
    }
    payload = confirmation(case, finding, version=2, **{bad_field: invalid[bad_field]})
    response = await register_confirmation(case, finding, payload)
    assert response.status_code in REJECTED, response.text
    assert (await get_finding(case, finding))["customer_confirmed"] is False


async def test_ca12_reverification_does_not_transfer_old_acceptance_to_new_evidence(ca_case):
    case = ca_case
    _, finding = await prepared_major(case)
    checked(await submit(case, finding, 1))
    approved = checked(await register_confirmation(case, finding, confirmation(case, finding, version=1)))
    assert approved["customer_confirmed"] is True
    checked(await submit(case, finding, 2, records=["FA-PV42-NEW-C01", "FA-PV42-NEW-C02", "FA-PV42-NEW-C03"]))
    current = await get_finding(case, finding)
    assert current["current_submitted_version"] == 2
    assert current["customer_confirmed"] is False
    assert current["confirmation_history"][-1]["evidence_version"] == 1
    assert (await close_finding(case, finding)).status_code in REJECTED


async def test_ca13_signed_report_receipt_does_not_confirm_its_findings(ca_case):
    case = ca_case
    plan, major = await prepared_major(case)
    minor = await case.add_finding(plan, finding_type="minor_nc", description="F02 现场仍使用旧指导书")
    signed = checked(await case.api.put(f"{plan_path(plan)}/customer-confirm", headers=case.engineer, json={
        "confirmation_date": CONFIRM_DATE, "attachments": [REPORT_ATTACHMENT],
        "decision": "report_received", "customer_id": case.customer_id, "report_version": 2,
    }))
    assert signed["customer_confirmation_doc"][0]["file_name"] == REPORT_ATTACHMENT["file_name"]
    for finding in (major, minor):
        assert (await get_finding(case, finding))["customer_confirmed"] is False


@pytest.mark.parametrize("listed_count", [1, 2])
async def test_ca13_one_customer_letter_applies_only_to_explicit_findings_and_versions(ca_case, listed_count):
    case = ca_case
    plan, major = await prepared_major(case)
    minor = await case.add_finding(plan, finding_type="minor_nc", description="F02 现场仍使用旧指导书")
    expected_versions = {major.finding_id: 2, minor.finding_id: 1}
    included = (major, minor)[:listed_count]
    for finding in (major, minor):
        checked(await submit(case, finding, expected_versions[finding.finding_id]))
    checked(await case.api.put(f"{plan_path(plan)}/customer-confirm", headers=case.engineer, json={
        "confirmation_date": CONFIRM_DATE, "attachments": [REPORT_ATTACHMENT],
        "decision": "findings_accepted", "customer_id": case.customer_id, "report_version": 2,
        "findings": [{
            "finding_id": str(finding.finding_id),
            "evidence_version": expected_versions[finding.finding_id],
            "confirmer_name": "客户 A 审核员",
        } for finding in included],
    }))
    for finding in (major, minor):
        detail = await get_finding(case, finding)
        assert detail["customer_confirmed"] is (finding in included)
        if finding in included:
            assert detail["confirmation_history"][-1]["evidence_version"] == expected_versions[finding.finding_id]
            assert detail["customer_confirmation_attachments"][0]["file_name"] == REPORT_ATTACHMENT["file_name"]


async def test_ca14_unclosed_findings_block_audit_completion(ca_case):
    case = ca_case
    plan, _ = await prepared_major(case)
    denied = await completion(case, plan)
    assert denied.status_code in REJECTED, denied.text
    assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == "in_progress"
    assert not await audit_events(case, plan.audit_id, "TRANSITION")


async def test_ca14_legacy_closed_without_customer_confirmation_cannot_complete(ca_case):
    case = ca_case
    plan, _ = await prepared_major(case, status="closed", customer_confirmed=False)
    denied = await completion(case, plan)
    assert denied.status_code in REJECTED, denied.text
    assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == "in_progress"


async def test_ca14_pending_report_blocks_even_with_no_open_findings(ca_case):
    case = ca_case
    plan, _ = await prepared_major(case, status="closed", customer_confirmed=True)
    denied = await completion(case, plan)
    assert denied.status_code in REJECTED, denied.text
    assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == "in_progress"


@pytest.mark.parametrize("report_context", ["confirmed_zero", "closed_nc", "evaluated_observation"])
async def test_ca14_completion_records_decision_for_each_valid_case(ca_case, report_context):
    case = ca_case
    plan = await case.add_plan(status="in_progress", actual_date=date(2026, 11, 16))
    if report_context == "closed_nc":
        await prepared_major(case, plan, status="closed", customer_confirmed=True)
    if report_context == "evaluated_observation":
        await case.add_finding(
            plan, finding_type="observation", status="closed", description="O01 建议标注当班责任人",
            correction="已评估，客户仅要求记录评估，当前无须整改",
        )
    checked(await case.api.put(f"{plan_path(plan)}/customer-confirm", headers=case.engineer, json={
        "confirmation_date": CONFIRM_DATE, "attachments": [REPORT_ATTACHMENT],
        "decision": "final_report_accepted", "customer_id": case.customer_id, "report_version": 2,
        "scope": "PV-42 B · OP20 换模首件与成品放行", "zero_findings": report_context == "confirmed_zero",
    }))
    closed = checked(await completion(case, plan))
    assert closed["status"] == "completed" and closed["actual_date"] == "2026-11-16"
    assert closed["closure"]["number"] and closed["closure"]["closed_at"]
    assert closed["closure"]["approved_by"] == str(case.manager_id)
    events = await audit_events(case, plan.audit_id, "TRANSITION")
    assert len(events) == 1 and events[0].operated_by == case.manager_id


@pytest.mark.parametrize("actor", ["viewer", "engineer"])
@pytest.mark.parametrize("record", ["plan", "finding"])
async def test_ca18_only_quality_approver_can_close(ca_case, actor, record):
    case = ca_case
    plan, finding = await prepared_major(case, customer_confirmed=True)
    headers = getattr(case, actor)
    if record == "plan":
        # Remove unrelated open-item blockers to exercise the permission check.
        finding.status = "closed"
        await case.db.flush()
        plan.customer_confirmation_doc = [REPORT_ATTACHMENT]
        await case.db.flush()
        response = await completion(case, plan, headers=headers)
    else:
        response = await close_finding(case, finding, headers=headers)
    assert response.status_code == 403, response.text
    if record == "plan":
        assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == "in_progress"
    else:
        assert (await get_finding(case, finding))["status"] == "in_progress"


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize("operation", ["view_plan", "view_finding", "list_findings", "confirm_finding", "create_capa"])
async def test_ca18_direct_requests_respect_factory_and_line(ca_case, actor, operation):
    case = ca_case
    plan, finding = await prepared_major(case)
    code = getattr(case, actor)
    path = finding_path(finding)
    if operation == "view_plan":
        result = await case.api.get(plan_path(plan), headers=code)
    elif operation == "view_finding":
        result = await case.api.get(path, headers=code)
    elif operation == "list_findings":
        result = await case.api.get(f"{plan_path(plan)}/findings", headers=code)
        if result.is_success:
            assert result.json()["items"] == [] and result.json()["total"] == 0, result.text
            return
    elif operation == "confirm_finding":
        result = await register_confirmation(case, finding, confirmation(case, finding, version=2), headers=code)
    else:
        result = await case.api.post(f"{path}/create-capa", headers=code)
    assert result.status_code in DENIED, result.text
    clean = await get_finding(case, finding)
    assert clean["customer_confirmed"] is False and clean["capa_ref_id"] is None


async def test_ca18_concurrent_replays_of_same_customer_confirmation_record_one_decision(ca_committed_case):
    case = ca_committed_case
    _, finding = await prepared_major(case)
    await case.db.commit()
    payload = confirmation(case, finding, version=2)
    key = {"Idempotency-Key": f"customer-confirm-{finding.finding_id}-v2"}
    results = await asyncio.gather(*(
        register_confirmation(case, finding, payload, headers | key)
        for headers in (case.manager, case.second_manager)
    ))
    assert any(item.is_success for item in results), [item.text for item in results]
    assert all(item.is_success or item.status_code in REJECTED for item in results)
    saved = await get_finding(case, finding)
    events = await audit_events(case, finding.finding_id, "CUSTOMER_CONFIRM")
    assert len(events) == 1, [(item.status_code, item.text) for item in results]
    assert saved["customer_confirmed"] is True and saved["customer_confirmation_date"] == CONFIRM_DATE
    assert len(saved["confirmation_history"]) == 1
    assert saved["confirmation_history"][0]["evidence_version"] == 2


async def test_ca18_concurrent_audit_completion_and_new_finding_cannot_both_take_effect(ca_committed_case):
    case = ca_committed_case
    plan = await case.add_plan(
        status="in_progress", actual_date=date(2026, 11, 16), customer_confirmation_doc=[REPORT_ATTACHMENT],
    )
    await case.db.commit()
    close, discover = await asyncio.gather(
        completion(case, plan),
        case.api.post(FINDINGS, headers=case.second_manager, json={
            "audit_id": str(plan.audit_id), "clause_ref": "A-PV-2026 v2 §4.3",
            "finding_type": "major_nc", "description": "F03 新发现，换模设备点检未留证",
        }),
    )
    assert close.is_success != discover.is_success, (close.text, discover.text)
    assert all(reply.is_success or reply.status_code in REJECTED for reply in (close, discover))
    detail = checked(await case.api.get(plan_path(plan), headers=case.viewer))
    findings = checked(await case.api.get(f"{plan_path(plan)}/findings", headers=case.viewer))["items"]
    events = await audit_events(case, plan.audit_id, "TRANSITION")
    if close.is_success:
        assert detail["status"] == "completed" and not findings and len(events) == 1
    else:
        assert detail["status"] == "in_progress" and not events
        assert len(findings) == 1 and findings[0]["status"] == "open"


async def test_ca18_failed_confirmation_audit_write_rolls_back_then_recovers(ca_committed_case):
    case = ca_committed_case
    _, finding = await prepared_major(case)
    await case.db.execute(text(
        "ALTER TABLE audit_logs ADD CONSTRAINT ca_block_confirmation CHECK (action <> 'CUSTOMER_CONFIRM')"
    ))
    await case.db.commit()
    request = confirmation(case, finding, version=2)
    failed = await register_confirmation(case, finding, request)
    assert not failed.is_success, failed.text
    previous = await get_finding(case, finding)
    assert previous["customer_confirmed"] is False and not previous["customer_confirmation_attachments"]
    assert not await audit_events(case, finding.finding_id, "CUSTOMER_CONFIRM")
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT ca_block_confirmation"))
    await case.db.commit()
    completed = checked(await register_confirmation(case, finding, request))
    assert completed["customer_confirmed"] is True
    assert completed["customer_confirmation_attachments"][0]["file_name"] == F01_ATTACHMENT["file_name"]
    events = await audit_events(case, finding.finding_id, "CUSTOMER_CONFIRM")
    assert len(events) == 1 and events[0].operated_by == case.engineer_id
