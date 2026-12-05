"""CA-01–06 and CA-15–16 through the customer audit and workbench APIs.

Fields and actions for reports, tasks, revisions and re-audits describe proposed
API shapes where the current operations do not expose those capabilities.
All customer documents and notifications in these tests are fixture records.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PLANS = "/api/audit-plans"
FINDINGS = "/api/audit-findings"
CUSTOMER_STATS = f"{PLANS}/customer-stats"
WORKBENCH = "/api/dashboard/summary"
REJECTED = {400, 403, 409, 422}
AUDIT_DATE = "2026-11-16"
SCOPE = "OP20 换模首件检查和成品放行"
CRITERIA_V2 = "客户 A 过程审核清单 A-PV-2026 第 2 版"
CRITERIA_V3 = "客户 A 过程审核清单 A-PV-2026 第 3 版"
REPORT_NO = "CA-PV42-2026-01"
SITE = "客户 A 苏州质量中心"


def ok(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def plan_url(plan):
    return f"{PLANS}/{plan.audit_id}"


def finding_url(finding):
    return f"{FINDINGS}/{finding.finding_id}"


async def create_plan(case, **changes):
    return await case.api.post(PLANS, headers=case.engineer, json={
        "audit_category": "customer", "customer_id": case.customer_id,
        "customer_name": "客户 A", "customer_type": "OEM", "customer_site": SITE,
        "factory_id": case.factory_id, "product_line_code": case.product_line_code,
        "product_id": "PV-42", "product_revision": "B", "process_code": "OP20",
        "audit_scope": SCOPE, "audit_criteria": CRITERIA_V2, "audit_mode": "on_site",
        "planned_date": AUDIT_DATE, "external_report_no": REPORT_NO,
        "customer_auditors": [{"name": "陈岚", "organization": "客户 A"}],
        "source": {"kind": "customer_notice", "reference": "A-AUDIT-NOTICE-01"},
    } | changes)


async def create_finding(case, plan, **changes):
    return await case.api.post(FINDINGS, headers=case.engineer, json={
        "audit_id": str(plan.audit_id), "customer_finding_no": "F01",
        "finding_type": "major_nc", "clause_ref": "A-PV-2026/8.5.1.3",
        "description": "抽查 5 次换模，其中 2 次缺首件记录",
        "process_code": "OP20", "criteria_version": 2,
        "assignee_id": str(case.engineer_id), "due_date": "2026-11-23",
        "evidence": [{"reference": "A-PV42-SAMPLE-01", "factory_id": case.factory_id}],
    } | changes)


async def revisions(case, plan):
    return ok(await case.api.get(f"{plan_url(plan)}/revisions", headers=case.viewer))["items"]


async def plan_audit_log(case, plan):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "audit_plans", AuditLog.record_id == plan.audit_id,
    )))


@pytest.mark.parametrize("mode", ["on_site", "remote"])
async def test_ca01_registration_preserves_scope_auditors_and_customer_notice(ca_case, mode):
    created = ok(await create_plan(ca_case, audit_mode=mode))
    body = ok(await ca_case.api.get(f"{PLANS}/{created['audit_id']}", headers=ca_case.viewer))
    assert body["audit_id"] == created["audit_id"]
    assert (body["audit_category"], body["audit_mode"], body["audit_scope"], body["planned_date"]) == (
        "customer", mode, SCOPE, AUDIT_DATE,
    )
    assert {key: body.get(key) for key in (
        "customer_id", "customer_site", "factory_id", "product_line_code",
        "product_id", "product_revision", "process_code", "external_report_no",
    )} == {
        "customer_id": ca_case.customer_id, "customer_site": SITE,
        "factory_id": ca_case.factory_id, "product_line_code": ca_case.product_line_code,
        "product_id": "PV-42", "product_revision": "B", "process_code": "OP20",
        "external_report_no": REPORT_NO,
    }
    assert [auditor["name"] for auditor in body["customer_auditors"]] == ["陈岚"]
    assert [source["reference"] for source in body["sources"]] == ["A-AUDIT-NOTICE-01"]


async def test_ca01_repeated_report_retains_both_sources_without_another_audit(ca_case):
    first = ok(await create_plan(ca_case))
    forwarded = ok(await create_plan(
        ca_case, source={"kind": "customer_notice", "reference": "A-AUDIT-FORWARDED-01"},
    ))
    assert forwarded["audit_id"] == first["audit_id"]
    detail = ok(await ca_case.api.get(f"{PLANS}/{first['audit_id']}", headers=ca_case.viewer))
    assert {source["reference"] for source in detail["sources"]} == {
        "A-AUDIT-NOTICE-01", "A-AUDIT-FORWARDED-01",
    }
    page = ok(await ca_case.api.get(PLANS, headers=ca_case.viewer, params={
        "audit_category": "customer", "customer_id": ca_case.customer_id,
        "product_line_code": ca_case.product_line_code,
    }))
    assert page["total"] == 1


async def test_ca01_same_report_number_is_independent_across_customers(ca_case):
    first = ok(await create_plan(ca_case))
    second = ok(await create_plan(
        ca_case, customer_id=ca_case.other_customer_id, customer_name="客户 B",
        source={"kind": "customer_notice", "reference": "B-AUDIT-NOTICE-01"},
    ))
    assert first["audit_id"] != second["audit_id"]
    assert first["external_report_no"] == second["external_report_no"] == REPORT_NO
    assert second["customer_id"] == ca_case.other_customer_id


@pytest.mark.parametrize("name", ["客户A", "客户 B"], ids=["alias", "different-customer"])
async def test_ca01_display_name_cannot_override_the_customer_master_record(ca_case, name):
    response = await create_plan(ca_case, customer_name=name)
    if response.status_code in REJECTED:
        return
    result = ok(response)
    assert (result["customer_id"], result["customer_name"]) == (ca_case.customer_id, "客户 A")


@pytest.mark.parametrize("scope_field", ["other_line_code", "other_factory_line_code"])
async def test_ca01_registration_requires_authorized_factory_and_product_line(ca_case, scope_field):
    factory_id = ca_case.factory_id if scope_field == "other_line_code" else ca_case.other_factory_id
    response = await create_plan(ca_case, factory_id=factory_id, product_line_code=getattr(ca_case, scope_field))
    assert response.status_code in {403, 404}, response.text


async def test_ca01_list_only_contains_authorized_audits_of_requested_category(ca_case):
    customer = await ca_case.add_plan(audit_category="customer")
    internal = await ca_case.add_plan(audit_category="internal")
    supplier = await ca_case.add_plan(audit_category="supplier")
    await ca_case.add_plan(product_line_code=ca_case.other_line_code)
    await ca_case.add_plan(factory_id=UUID(ca_case.other_factory_id), product_line_code=ca_case.other_factory_line_code)
    for category, wanted in (("customer", customer), ("internal", internal), ("supplier", supplier)):
        result = ok(await ca_case.api.get(PLANS, headers=ca_case.viewer, params={"audit_category": category}))
        assert result["total"] == 1
        assert [row["audit_id"] for row in result["items"]] == [str(wanted.audit_id)]


async def test_ca02_update_retains_old_criteria_scope_and_planned_date_in_audit_log(ca_case):
    plan = await ca_case.add_plan(audit_scope=SCOPE, audit_criteria=CRITERIA_V2, planned_date=date.fromisoformat(AUDIT_DATE))
    changed = {
        "audit_scope": "OP20 换模首件检查", "audit_criteria": CRITERIA_V3, "planned_date": "2026-11-18",
    }
    ok(await ca_case.api.put(plan_url(plan), headers=ca_case.engineer, json=changed))
    current = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert {key: current[key] for key in changed} == changed
    log, = await plan_audit_log(ca_case, plan)
    assert (log.action, log.operated_by) == ("UPDATE", ca_case.engineer_id)
    assert log.changed_fields == {
        key: {"before": previous, "after": changed[key]}
        for key, previous in (("audit_scope", SCOPE), ("audit_criteria", CRITERIA_V2), ("planned_date", AUDIT_DATE))
    }


async def test_ca02_new_checklist_version_leaves_previous_finding_basis_intact(ca_case):
    check_v2 = {"check_id": "OP20-FA", "criteria_version": 2, "result": "nonconforming"}
    check_v3 = {"check_id": "OP20-FA", "criteria_version": 3, "result": "pending"}
    plan = await ca_case.add_plan(audit_criteria=CRITERIA_V2, checklist=[check_v2], status="in_progress")
    previous = await ca_case.add_finding(plan, clause_ref="A-PV-2026-v2/8.5.1.3")
    event = {"kind": "customer_approval", "reference": "A-CRITERIA-V3-APPROVAL"}
    ok(await ca_case.api.post(f"{plan_url(plan)}/revisions", headers=ca_case.manager, json={
        "criteria_version": 3, "audit_criteria": CRITERIA_V3, "checklist": [check_v3],
        "source": event, "audit_scope": SCOPE,
        "customer_specific_requirements": ["CSR-A-07"],
    }))
    revised_items = await revisions(ca_case, plan)
    assert [(row["criteria_version"], row["checklist"]) for row in revised_items] == [(2, [check_v2]), (3, [check_v3])]
    assert revised_items[-1]["source"] == event
    assert revised_items[-1]["customer_specific_requirements"] == ["CSR-A-07"]
    current_plan = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert (current_plan["audit_criteria"], current_plan["checklist"]) == (CRITERIA_V3, [check_v3])
    current_finding = ok(await ca_case.api.get(finding_url(previous), headers=ca_case.viewer))
    assert current_finding["criteria_version"] == 2
    assert current_finding["clause_ref"] == "A-PV-2026-v2/8.5.1.3"


async def test_ca02_remote_item_skipped_without_basis_does_not_count_as_reviewed(ca_case):
    plan = await ca_case.add_plan(audit_mode="remote", checklist=[{"check_id": "OP20-FA", "result": "pending"}])
    response = await ca_case.api.put(plan_url(plan), headers=ca_case.engineer, json={
        "checklist": [{"check_id": "OP20-FA", "result": "not_applicable", "exclusion_reason": None}],
    })
    if response.status_code not in REJECTED:
        ok(response)
    detail = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert detail["checklist"][0]["result"] == "pending"


@pytest.mark.parametrize("mode", ["on_site", "remote"])
async def test_ca03_start_records_actual_date_and_actor(ca_case, mode):
    plan = await ca_case.add_plan(audit_mode=mode, status="planned", actual_date=None)
    earliest = date.today()
    ok(await ca_case.api.post(f"{plan_url(plan)}/start", headers=ca_case.engineer))
    current = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert (current["status"], current["audit_mode"]) == ("in_progress", mode)
    assert earliest <= date.fromisoformat(current["actual_date"]) <= date.today()
    log, = await plan_audit_log(ca_case, plan)
    assert log.operated_by == ca_case.engineer_id
    assert log.changed_fields["status"] == {"before": "planned", "after": "in_progress"}


async def test_ca03_reschedule_reassigns_prep_task_and_preserves_original_notice(ca_case):
    plan = await ca_case.add_plan(planned_date=date.fromisoformat(AUDIT_DATE), status="planned")
    initial = {
        "planned_date": AUDIT_DATE, "department": "客户质量",
        "assignee_id": str(ca_case.engineer_id), "required_documents": ["OP20 首件记录", "放行记录"],
        "source": {"kind": "customer_notice", "reference": "A-AUDIT-NOTICE-01"},
    }
    task_url = f"{plan_url(plan)}/schedule"
    initial_result = ok(await ca_case.api.post(task_url, headers=ca_case.manager, json=initial))
    revised = initial | {
        "planned_date": "2026-11-18", "assignee_id": str(ca_case.manager_id),
        "reason": "客户审核员改期", "source": {"kind": "customer_notice", "reference": "A-AUDIT-RESCHEDULE-01"},
    }
    second = ok(await ca_case.api.post(task_url, headers=ca_case.manager, json=revised))
    replay = ok(await ca_case.api.post(task_url, headers=ca_case.manager, json=revised))
    assert second["task_id"] == replay["task_id"] == initial_result["task_id"]
    detail = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert detail["planned_date"] == revised["planned_date"]
    assert {(r["planned_date"], r["source"]["reference"]) for r in detail["schedule_history"]} == {
        (AUDIT_DATE, "A-AUDIT-NOTICE-01"), ("2026-11-18", "A-AUDIT-RESCHEDULE-01"),
    }
    assert [r["source_ref"] for r in detail["schedule_notifications"]].count("A-AUDIT-RESCHEDULE-01") == 1
    workbench = ok(await ca_case.api.get(WORKBENCH, headers=ca_case.manager))
    task, = [task for task in workbench["my_tasks"] if task["source_id"] == str(plan.audit_id)]
    assert task["id"] == second["task_id"]
    assert task["owner_id"] == str(ca_case.manager_id)
    assert task["due_date"] == revised["planned_date"]
    assert task["required_documents"] == revised["required_documents"]
    previous_workbench = ok(await ca_case.api.get(WORKBENCH, headers=ca_case.engineer))
    assert all(task["source_id"] != str(plan.audit_id) for task in previous_workbench["my_tasks"])


async def test_ca03_customer_cancellation_keeps_started_audit_and_existing_finding(ca_case):
    plan = await ca_case.add_plan(status="in_progress", actual_date=date.fromisoformat(AUDIT_DATE))
    finding = await ca_case.add_finding(plan, status="in_progress")
    ok(await ca_case.api.post(f"{plan_url(plan)}/cancel", headers=ca_case.manager, json={
        "reason": "客户取消剩余远程审核", "source_ref": "A-CANCEL-01",
    }))
    detail = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    after = ok(await ca_case.api.get(finding_url(finding), headers=ca_case.viewer))
    assert (detail["status"], detail["actual_date"]) == ("cancelled", AUDIT_DATE)
    assert detail["cancellation"]["source_ref"] == "A-CANCEL-01"
    assert after["status"] == "in_progress"


def customer_report(*, version=1, outcome="findings_issued", completed=None, not_covered=None):
    return {
        "external_report_no": REPORT_NO, "version": version, "issued_on": AUDIT_DATE,
        "criteria_version": 2, "actual_scope": SCOPE, "customer_conclusion": outcome,
        "checked_items": ["OP20-FA", "OP20-RELEASE"] if completed is None else completed,
        "not_covered": [] if not_covered is None else not_covered,
        "assessment": {"score": 82, "grade": "B", "rule_ref": "A-PV-2026-v2/评分规则"},
        "attachment": {"file_name": f"{REPORT_NO}-v{version}.pdf", "reference": f"A-REPORT-V{version}"},
    }


@pytest.mark.parametrize(("mode", "outcome", "completed", "not_covered"), [
    ("on_site", "findings_issued", ["OP20-FA", "OP20-RELEASE"], []),
    ("remote", "limited_scope", ["OP20-FA"], [{"check_id": "OP20-RELEASE", "reason": "远程无法查看设备"}]),
    ("on_site", "no_findings", ["OP20-FA", "OP20-RELEASE"], []),
], ids=["full", "limited-remote", "official-zero-findings"])
async def test_ca04_official_report_keeps_original_result_and_actual_coverage(ca_case, mode, outcome, completed, not_covered):
    plan = await ca_case.add_plan(audit_mode=mode, status="in_progress")
    report_url = f"{plan_url(plan)}/reports"
    report = customer_report(outcome=outcome, completed=completed, not_covered=not_covered)
    ok(await ca_case.api.post(report_url, headers=ca_case.engineer, json=report))
    saved, = ok(await ca_case.api.get(report_url, headers=ca_case.viewer))["items"]
    for key, expected in report.items():
        assert saved[key] == expected


async def test_ca04_latest_report_can_be_corrected_without_overwriting_customer_original(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    report_url = f"{plan_url(plan)}/reports"
    first = customer_report()
    corrected = customer_report(version=2) | {
        "assessment": {"score": 80, "grade": "B", "rule_ref": "A-PV-2026-v2/评分规则"},
        "correction_reason": "客户重新核算扣分",
    }
    for revision in (first, corrected):
        ok(await ca_case.api.post(report_url, headers=ca_case.engineer, json=revision))
    history = ok(await ca_case.api.get(report_url, headers=ca_case.viewer))
    assert history["current_version"] == 2
    assert {item["version"]: item["assessment"]["score"] for item in history["items"]} == {1: 82, 2: 80}
    assert {item["attachment"]["reference"] for item in history["items"]} == {"A-REPORT-V1", "A-REPORT-V2"}


async def test_ca04_report_still_expected_is_distinct_from_a_formal_zero_findings_report(ca_case):
    plan = await ca_case.add_plan(status="in_progress", actual_date=date.fromisoformat(AUDIT_DATE))
    body = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert body.get("report_status") == "awaiting_customer_report"
    assert body.get("customer_conclusion") is None


@pytest.mark.parametrize(("number", "category", "clause", "fact"), [
    ("F01", "major_nc", "A-PV-2026/8.5.1.3", "抽查 5 次换模，其中 2 次缺首件记录"),
    ("F02", "minor_nc", "A-PV-2026/7.5.3", "OP20 现场仍使用第 1 版检验指导书"),
    ("O01", "observation", "A-PV-2026/8.5.1", "观察到现场可在交接时标明检查责任人"),
], ids=["major-nonconformity", "minor-nonconformity", "observation"])
async def test_ca05_finding_fact_and_source_are_traceable_to_customer_report(ca_case, number, category, clause, fact):
    plan = await ca_case.add_plan(status="in_progress")
    reply = ok(await create_finding(ca_case, plan, customer_finding_no=number, finding_type=category, clause_ref=clause, description=fact))
    row = ok(await ca_case.api.get(f"{FINDINGS}/{reply['finding_id']}", headers=ca_case.viewer))
    assert (row["audit_id"], row["finding_type"], row["clause_ref"], row["description"]) == (
        str(plan.audit_id), category, clause, fact,
    )
    assert (row.get("customer_finding_no"), row.get("criteria_version"), row.get("process_code")) == (number, 2, "OP20")
    evidence, = row["evidence"]
    assert (evidence["reference"], evidence["factory_id"]) == ("A-PV42-SAMPLE-01", ca_case.factory_id)


async def test_ca05_invalid_finding_type_leaves_audit_findings_unchanged(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    response = await create_finding(ca_case, plan, finding_type="unknown")
    assert response.status_code == 422, response.text
    page = ok(await ca_case.api.get(f"{plan_url(plan)}/findings", headers=ca_case.viewer))
    assert page["total"] == 0


async def test_ca05_duplicate_import_keeps_single_original_finding(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    first = ok(await create_finding(ca_case, plan))
    second = await create_finding(ca_case, plan)
    if second.status_code != 409:
        assert ok(second)["finding_id"] == first["finding_id"]
    page = ok(await ca_case.api.get(f"{plan_url(plan)}/findings", headers=ca_case.viewer))
    assert [row["finding_id"] for row in page["items"]] == [first["finding_id"]]


async def test_ca05_wrong_factory_evidence_cannot_be_recorded_with_finding(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    response = await create_finding(ca_case, plan, evidence=[{
        "reference": "A-PV42-SAMPLE-WRONG-FACTORY", "factory_id": ca_case.other_factory_id,
    }])
    assert response.status_code in REJECTED, response.text
    page = ok(await ca_case.api.get(f"{plan_url(plan)}/findings", headers=ca_case.viewer))
    assert page["total"] == 0


async def test_ca05_customer_observation_cannot_be_upgraded_without_customer_basis(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    observation = await ca_case.add_finding(plan, finding_type="observation")
    response = await ca_case.api.put(finding_url(observation), headers=ca_case.engineer, json={"finding_type": "major_nc"})
    assert response.status_code in REJECTED, response.text
    after = ok(await ca_case.api.get(finding_url(observation), headers=ca_case.viewer))
    assert after["finding_type"] == "observation"


async def test_ca05_authorized_grade_correction_keeps_original_customer_finding(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    observation = await ca_case.add_finding(plan, finding_type="observation")
    path = f"{finding_url(observation)}/corrections"
    reference = "A-REPORT-FINDING-CORRECTION-01"
    ok(await ca_case.api.post(path, headers=ca_case.manager, json={
        "finding_type": "minor_nc", "reason": "客户更正发现项等级", "customer_source_ref": reference,
    }))
    revised = ok(await ca_case.api.get(finding_url(observation), headers=ca_case.viewer))
    assert revised["finding_type"] == "minor_nc"
    change, = ok(await ca_case.api.get(path, headers=ca_case.viewer))["items"]
    assert (change["previous_finding_type"], change["finding_type"], change["customer_source_ref"]) == (
        "observation", "minor_nc", reference,
    )


@pytest.mark.parametrize(("level", "required"), [
    ("major_nc", True), ("minor_nc", True), ("observation", False), ("observation", True),
], ids=["major", "minor", "observation-evaluation", "observation-customer-required"])
async def test_ca06_action_requirement_matches_finding_and_customer_direction(ca_case, level, required):
    plan = await ca_case.add_plan(status="in_progress")
    due = "2026-11-23" if required else None
    result = ok(await create_finding(ca_case, plan, finding_type=level, due_date=due, action_requirement={
        "required": required, "source_ref": "A-AUDIT-REQUIREMENTS-01", "evaluation": "记录交接责任人" if not required else None,
    }))
    after = ok(await ca_case.api.get(f"{FINDINGS}/{result['finding_id']}", headers=ca_case.viewer))
    assert after["due_date"] == due
    assert after.get("assignee_id") == str(ca_case.engineer_id)
    assert after["action_requirement"]["required"] is required
    if not required:
        assert after["action_requirement"]["evaluation"] == "记录交接责任人"


@pytest.mark.parametrize(("field", "missing"), [("assignee_id", "owner"), ("due_date", "deadline")])
async def test_ca06_missing_accountability_is_rejected_or_remains_explicitly_pending(ca_case, field, missing):
    plan = await ca_case.add_plan(status="in_progress")
    response = await create_finding(ca_case, plan, **{field: None})
    if response.status_code in REJECTED:
        return
    row = ok(response)
    assert row["status"] == "open"
    assert missing in row.get("missing_requirements", []), row


async def test_ca06_due_date_update_is_retained_through_existing_finding_api(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    finding = await ca_case.add_finding(plan, due_date=date(2026, 11, 23))
    updated = ok(await ca_case.api.put(finding_url(finding), headers=ca_case.engineer, json={"due_date": "2026-11-25"}))
    after = ok(await ca_case.api.get(finding_url(finding), headers=ca_case.viewer))
    assert after["due_date"] == updated["due_date"] == "2026-11-25"
    assert after["status"] == "open"
    log, = list(await ca_case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "audit_findings", AuditLog.record_id == finding.finding_id,
    )))
    assert log.changed_fields["due_date"] == {"before": "2026-11-23", "after": "2026-11-25"}


@pytest.mark.parametrize("days_ago", [0, 1], ids=["due-today", "just-overdue"])
async def test_ca06_replayed_reminder_updates_one_current_owner_task(ca_case, days_ago):
    plan = await ca_case.add_plan(status="in_progress")
    due = date.today() - timedelta(days=days_ago)
    finding = await ca_case.add_finding(plan, due_date=due, status="in_progress")
    path = f"{finding_url(finding)}/followup"
    handoff = {
        "assignee_id": str(ca_case.manager_id), "due_date": due.isoformat(),
        "action": "verify_corrective_action", "reason": "质量负责人接手验证", "request_ref": "A-HANDOFF-01",
    }
    first = ok(await ca_case.api.post(path, headers=ca_case.engineer, json=handoff))
    replay = ok(await ca_case.api.post(path, headers=ca_case.engineer, json=handoff))
    assert replay["task_id"] == first["task_id"]
    board = ok(await ca_case.api.get(WORKBENCH, headers=ca_case.manager))
    task, = [task for task in board["my_tasks"] if task["source_id"] == str(finding.finding_id)]
    assert (task["id"], task["owner_id"], task["action"], task["due_date"]) == (
        first["task_id"], str(ca_case.manager_id), handoff["action"], handoff["due_date"],
    )
    assert task["status"] == ("overdue" if days_ago else "pending")
    assert task["reason"] == handoff["reason"]


@pytest.mark.parametrize("reason", ["additional_finding", "effectiveness_failed", "confirmation_misfiled"])
async def test_ca15_reaudit_replay_preserves_completed_original_and_its_evidence(ca_case, reason):
    plan = await ca_case.add_plan(status="completed", actual_date=date.fromisoformat(AUDIT_DATE))
    finding = await ca_case.add_finding(
        plan, status="closed", closed_at=datetime(2026, 11, 24, 8, tzinfo=UTC),
        customer_confirmed=True, customer_confirmation_date=date(2026, 11, 23),
        customer_confirmation_attachments=[{"reference": "A-F01-VERIFIED-V2"}],
    )
    initial = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    initial_finding = ok(await ca_case.api.get(finding_url(finding), headers=ca_case.viewer))
    path = f"{plan_url(plan)}/re-audits"
    data = {"reason": reason, "source_ref": "A-REAUDIT-01", "affected_finding_id": str(finding.finding_id)}
    first = ok(await ca_case.api.post(path, headers=ca_case.manager, json=data))
    replay = ok(await ca_case.api.post(path, headers=ca_case.manager, json=data))
    assert first["audit_id"] == replay["audit_id"] != initial["audit_id"]
    assert replay["parent_audit_id"] == initial["audit_id"]
    assert replay["status"] == "planned"
    after = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    after_finding = ok(await ca_case.api.get(finding_url(finding), headers=ca_case.viewer))
    assert (after["status"], after["actual_date"], after["audit_criteria"]) == (
        "completed", initial["actual_date"], initial["audit_criteria"],
    )
    assert after_finding == initial_finding


async def test_ca15_completed_audit_cannot_have_historical_scope_silently_overwritten(ca_case):
    plan = await ca_case.add_plan(status="completed", audit_scope=SCOPE, audit_criteria=CRITERIA_V2)
    response = await ca_case.api.put(plan_url(plan), headers=ca_case.engineer, json={
        "audit_scope": "仅审核成品放行", "audit_criteria": CRITERIA_V3,
    })
    assert response.status_code in REJECTED, response.text
    actual = ok(await ca_case.api.get(plan_url(plan), headers=ca_case.viewer))
    assert (actual["status"], actual["audit_scope"], actual["audit_criteria"]) == ("completed", SCOPE, CRITERIA_V2)


async def test_ca16_in_scope_audit_count_matches_list_drilldown_for_active_records(ca_case):
    planned = await ca_case.add_plan(status="planned")
    active = await ca_case.add_plan(status="in_progress")
    await ca_case.add_plan(status="in_progress", product_line_code=ca_case.other_line_code)
    stats = ok(await ca_case.api.get(CUSTOMER_STATS, headers=ca_case.viewer, params={
        "product_line_code": ca_case.product_line_code,
    }))
    listing = ok(await ca_case.api.get(PLANS, headers=ca_case.viewer, params={
        "audit_category": "customer", "status": "in_progress", "product_line_code": ca_case.product_line_code,
    }))
    assert (stats["total_customer_audits"], stats["planned"], stats["in_progress"]) == (2, 1, 1)
    assert listing["total"] == stats["in_progress"]
    assert {row["audit_id"] for row in listing["items"]} == {str(active.audit_id)}
    assert str(planned.audit_id) not in {row["audit_id"] for row in listing["items"]}


@pytest.mark.parametrize("explicit_line", [False, True], ids=["no-line-parameter", "explicit-restricted-line"])
async def test_ca16_stats_respect_product_line_scope_even_if_user_provides_another_line(ca_case, explicit_line):
    await ca_case.add_plan(status="in_progress")
    restricted = await ca_case.add_plan(status="in_progress", product_line_code=ca_case.other_line_code)
    await ca_case.add_finding(restricted, finding_type="major_nc")
    params = {"product_line_code": ca_case.other_line_code} if explicit_line else {}
    response = await ca_case.api.get(CUSTOMER_STATS, headers=ca_case.viewer, params=params)
    if explicit_line and response.status_code in {403, 404}:
        return
    stats = ok(response)
    assert (stats["in_progress"], stats["major_nc_count"]) == (0 if explicit_line else 1, 0)


async def test_ca16_counts_separate_observations_and_trace_pending_customer_confirmation(ca_case):
    plan = await ca_case.add_plan(status="in_progress")
    yesterday = date.today() - timedelta(days=1)
    major = await ca_case.add_finding(
        plan, finding_type="major_nc", status="in_progress", customer_confirmed=False,
        due_date=yesterday, root_cause="换模放行未绑定首件检查", corrective_action="首件检查通过后才能放行",
    )
    await ca_case.add_finding(plan, finding_type="minor_nc", status="closed", customer_confirmed=True, due_date=yesterday)
    await ca_case.add_finding(plan, finding_type="observation", status="open", customer_confirmed=False, due_date=None)
    stats = ok(await ca_case.api.get(CUSTOMER_STATS, headers=ca_case.viewer, params={
        "product_line_code": ca_case.product_line_code,
    }))
    assert {key: stats.get(key) for key in (
        "major_nc_count", "pending_confirmation_count", "closed_findings_count", "overdue_count", "observation_count",
    )} == {
        "major_nc_count": 1, "pending_confirmation_count": 1, "closed_findings_count": 1,
        "overdue_count": 1, "observation_count": 1,
    }
    listing = ok(await ca_case.api.get(f"{plan_url(plan)}/findings", headers=ca_case.viewer, params={"stage": "awaiting_customer_confirmation"}))
    assert listing["total"] == stats["pending_confirmation_count"]
    item, = listing["items"]
    assert item["finding_id"] == str(major.finding_id)
    assert item["assignee_id"]


async def test_ca16_customer_and_period_filters_exclude_other_accounts_and_cancelled_audits(ca_case):
    current = await ca_case.add_plan(customer_name="客户 A", planned_date=date(2026, 11, 16), status="in_progress")
    await ca_case.add_plan(customer_name="客户 B", planned_date=date(2026, 11, 16), status="in_progress")
    previous = await ca_case.add_plan(customer_name="客户 A", planned_date=date(2026, 10, 16), status="in_progress")
    carried = await ca_case.add_finding(previous, status="in_progress", due_date=date(2026, 10, 26))
    await ca_case.add_plan(customer_name="客户 A", planned_date=date(2026, 11, 18), status="cancelled")
    scope = {
        "product_line_code": ca_case.product_line_code, "customer_id": ca_case.customer_id,
        "date_from": "2026-11-01", "date_to": "2026-11-30",
    }
    stats = ok(await ca_case.api.get(CUSTOMER_STATS, headers=ca_case.viewer, params=scope))
    listing = ok(await ca_case.api.get(PLANS, headers=ca_case.viewer, params=scope | {
        "audit_category": "customer", "status": "in_progress",
    }))
    assert stats["in_progress"] == listing["total"] == 1
    assert [row["audit_id"] for row in listing["items"]] == [str(current.audit_id)]
    historical_list = ok(await ca_case.api.get(f"{plan_url(previous)}/findings", headers=ca_case.viewer))
    assert [row["finding_id"] for row in historical_list["items"]] == [str(carried.finding_id)]
    assert historical_list["items"][0]["status"] == "in_progress"
