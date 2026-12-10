"""IA-17/18/20 product gates through authenticated APIs and real PostgreSQL.

Period cutoffs and the report publishing operations use proposed contracts
where the current endpoints do not yet expose the confirmed behavior.
"""

import asyncio
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.models.audit import AuditLog
from app.models.management_review import ManagementReview
from tests.internal_audit_gates.test_reporting_closeout_contract import (
    AUDIT_SCOPE,
    CRITERIA,
    checked_shifts,
    draft_report,
    publish_report,
    save_checklist,
)

pytestmark = pytest.mark.requires_db
PLANS = "/api/audit-plans"
FINDINGS = "/api/audit-findings"
STATS = "/api/audit-programs"
REVIEWS = "/api/management-reviews"
DENIED = {403, 404}
REJECTED = {400, 403, 409, 422}
CUTOFF = "2026-12-05"


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def plan_path(plan):
    return f"{PLANS}/{plan.audit_id}"


async def events(case, record_id, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == record_id, AuditLog.action == action,
    )))


async def test_ia17_basic_internal_counts_match_existing_eligible_rows(ia_case):
    case = ia_case
    program = await case.add_program()
    waiting = await case.add_plan(program, status="planned")
    fieldwork = await case.add_plan(program, status="in_progress")
    await case.add_plan(program, status="cancelled")
    await case.add_finding(fieldwork, status="open")
    stats = checked(await case.api.get(STATS, headers=case.viewer))
    plans = checked(await case.api.get(PLANS, headers=case.viewer, params={"audit_category": "internal", "status": "planned"}))
    assert stats["planned_count"] == plans["total"] == 1
    assert [item["audit_id"] for item in plans["items"]] == [str(waiting.audit_id)]
    assert (stats["in_progress_count"], stats["major_nc_count"]) == (1, 1)


async def test_ia17_counters_exclude_customer_audit_and_same_factory_unauthorized_line(ia_case):
    case = ia_case
    eligible = await case.add_plan(status="planned")
    await case.add_plan(status="cancelled")
    await case.add_plan(status="planned", product_line_code=case.other_line_code)
    await case.add_plan(status="planned", audit_category="customer", customer_name="客户 A")
    await case.add_plan(status="planned", factory_id=UUID(case.other_factory_id), product_line_code=case.other_factory_line_code)
    params = {"audit_category": "internal", "product_line_code": case.product_line_code, "status": "planned"}
    page = checked(await case.api.get(PLANS, headers=case.viewer, params=params))
    stats = checked(await case.api.get(STATS, headers=case.viewer, params=params))
    assert [item["audit_id"] for item in page["items"]] == [str(eligible.audit_id)]
    assert stats["planned_count"] == page["total"] == 1


async def test_ia17_open_major_count_includes_actions_in_progress(ia_case):
    case = ia_case
    plan = await case.add_plan()
    pending = await case.add_finding(plan, status="in_progress")
    await case.add_finding(plan, status="closed", closed_at=datetime(2026, 12, 2, tzinfo=UTC))
    stats = checked(await case.api.get(STATS, headers=case.viewer))
    details = checked(await case.api.get(f"{plan_path(plan)}/findings", headers=case.viewer, params={"status": "in_progress"}))
    actual = (stats["major_nc_count"], [item["finding_id"] for item in details["items"]])
    assert actual == (1, [str(pending.finding_id)])


async def test_ia17_closure_rate_reconciles_required_findings_at_cutoff(ia_case):
    case = ia_case
    plan = await case.add_plan()
    found_at = datetime(2026, 11, 30, tzinfo=UTC)
    await case.add_finding(plan, status="closed", created_at=found_at, closed_at=datetime(2026, 12, 2, tzinfo=UTC))
    outstanding = await case.add_finding(plan, status="closed", created_at=found_at, closed_at=datetime(2026, 12, 8, tzinfo=UTC))
    await case.add_finding(plan, finding_type="observation", status="open", due_date=None, created_at=found_at)
    result = checked(await case.api.get(STATS, headers=case.viewer, params={"as_of": CUTOFF, "product_line_code": case.product_line_code}))
    assert result.get("required_findings") == 2 and result.get("closed_required_findings") == 1, result
    assert result.get("closure_rate") == 0.5
    assert result.get("open_required_finding_ids") == [str(outstanding.finding_id)]


async def seed_management_review(case):
    review = ManagementReview(
        doc_no=f"MR-IA-{uuid4().hex[:10]}", title="PV-42 内审纳入管理评审", review_date=date.fromisoformat(CUTOFF),
        factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        chair_person_id=case.manager_id, created_by=case.manager_id, status="draft",
    )
    case.db.add(review)
    await case.db.flush()
    return f"{REVIEWS}/{review.review_id}"


async def review_snapshot(case, path, action="collect-data", **params):
    response = await case.api.post(f"{path}/{action}", headers=case.manager, params=params)
    return checked(response)["data_package"]["internal_audits"]


async def test_ia18_review_cutoff_and_source_scope_exclude_unrelated_and_late_close(ia_case):
    case = ia_case
    plan = await case.add_plan()
    found = await case.add_finding(plan, created_at=datetime(2026, 11, 30, tzinfo=UTC), status="closed",
                                   closed_at=datetime(2026, 12, 8, tzinfo=UTC))
    for scope in (
        {"product_line_code": case.other_line_code},
        {"factory_id": UUID(case.other_factory_id), "product_line_code": case.other_factory_line_code},
        {"audit_category": "customer", "customer_name": "客户 A"},
    ):
        unrelated = await case.add_plan(**scope)
        await case.add_finding(unrelated, created_at=datetime(2026, 11, 30, tzinfo=UTC), status="open")
    path = await seed_management_review(case)
    snapshot = await review_snapshot(case, path, period_from="2026-11-01", as_of=CUTOFF)
    assert (snapshot["total_findings"], snapshot["closed_findings"], snapshot["open_findings"]) == (1, 0, 1)
    assert snapshot.get("as_of") == CUTOFF
    assert snapshot.get("source_finding_ids") == [str(found.finding_id)]
    assert {"planned_coverage", "actual_coverage", "uncovered_scope", "overdue_findings"} <= snapshot.keys()


async def test_ia18_management_snapshot_stays_fixed_until_refreshed(ia_case):
    case = ia_case
    plan = await case.add_plan()
    finding = await case.add_finding(plan, status="open", created_at=datetime(2026, 11, 30, tzinfo=UTC))
    path = await seed_management_review(case)
    first = await review_snapshot(case, path)
    assert (first["total_findings"], first["closed_findings"]) == (1, 0)
    finding.status = "closed"
    finding.closed_at = datetime(2026, 12, 3, tzinfo=UTC)
    await case.db.flush()
    still_saved = checked(await case.api.get(path, headers=case.manager))["data_package"]["internal_audits"]
    assert still_saved == first
    latest = await review_snapshot(case, path, action="refresh-data")
    assert (latest["total_findings"], latest["closed_findings"]) == (1, 1)


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize("operation", ["program", "plan", "finding", "list_findings", "start"])
async def test_ia20_direct_requests_respect_factory_and_product_line(ia_case, actor, operation):
    case = ia_case
    program = await case.add_program()
    plan = await case.add_plan(program, status="planned")
    finding = await case.add_finding(plan)
    headers = getattr(case, actor)
    paths = {
        "program": f"{STATS}/{program.program_id}", "plan": plan_path(plan), "finding": f"{FINDINGS}/{finding.finding_id}",
        "list_findings": f"{plan_path(plan)}/findings", "start": f"{plan_path(plan)}/start",
    }
    path = paths[operation]
    if operation == "start":
        response = await case.api.post(path, headers=headers)
        persisted = checked(await case.api.get(plan_path(plan), headers=case.viewer))
        assert persisted["status"] == "planned", response.text
    else:
        assert (await case.api.get(path, headers=case.viewer)).is_success
        response = await case.api.get(path, headers=headers)
    if operation == "list_findings" and response.is_success:
        assert response.json()["items"] == []
    else:
        assert response.status_code in DENIED, response.text


@pytest.mark.parametrize("action", ["start", "complete"])
async def test_ia20_read_only_can_view_but_cannot_change_audit_state(ia_case, action):
    case = ia_case
    plan = await case.add_plan(status="planned" if action == "start" else "in_progress")
    assert (await case.api.get(plan_path(plan), headers=case.viewer)).status_code == 200
    denial = await case.api.post(f"{plan_path(plan)}/{action}", headers=case.viewer)
    assert denial.status_code in DENIED, denial.text
    assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == plan.status


async def test_ia20_tenant_boundary_denies_detail_evidence_and_completion(ia_tenants):
    (owner, plan, finding), (outsider, own_plan, _) = ia_tenants
    assert (await owner.api.get(plan_path(plan), headers=owner.viewer)).is_success
    assert (await outsider.api.get(plan_path(own_plan), headers=outsider.viewer)).is_success
    for path in (plan_path(plan), f"{FINDINGS}/{finding.finding_id}"):
        denied = await outsider.api.get(path, headers=outsider.manager)
        assert denied.status_code in DENIED, denied.text
    covered = await outsider.api.get(f"{plan_path(plan)}/findings", headers=outsider.manager)
    assert covered.status_code in DENIED or (covered.is_success and covered.json()["items"] == [])
    denied = await outsider.api.post(f"{plan_path(plan)}/complete", headers=outsider.manager)
    assert denied.status_code in DENIED, denied.text
    assert checked(await owner.api.get(plan_path(plan), headers=owner.viewer))["status"] == "in_progress"


async def test_ia20_start_replays_keep_one_transition(ia_committed_case):
    case = ia_committed_case
    plan = await case.add_plan(status="planned")
    await case.db.commit()
    path = f"{plan_path(plan)}/start"
    first = checked(await case.api.post(path, headers=case.engineer))
    second = await case.api.post(path, headers=case.engineer)
    assert second.is_success or second.status_code in REJECTED, second.text
    transitions = await events(case, plan.audit_id, "TRANSITION")
    assert first["status"] == "in_progress" and len(transitions) == 1
    assert transitions[0].operated_by == case.engineer_id


async def test_ia20_failed_start_audit_log_rolls_back_then_retries_once(ia_committed_case):
    case = ia_committed_case
    plan = await case.add_plan(status="planned")
    await case.db.execute(text("ALTER TABLE audit_logs ADD CONSTRAINT ia_block_transition CHECK (action <> 'TRANSITION')"))
    await case.db.commit()
    path = f"{plan_path(plan)}/start"
    failed = await case.api.post(path, headers=case.engineer)
    assert not failed.is_success, failed.text
    assert checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"] == "planned"
    assert not await events(case, plan.audit_id, "TRANSITION")
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT ia_block_transition"))
    await case.db.commit()
    assert checked(await case.api.post(path, headers=case.engineer))["status"] == "in_progress"
    assert len(await events(case, plan.audit_id, "TRANSITION")) == 1


async def test_ia20_concurrent_report_publication_keeps_one_signed_version(ia_committed_case):
    case = ia_committed_case
    plan = await case.add_plan(audit_scope=AUDIT_SCOPE, audit_criteria=CRITERIA)
    await case.db.commit()
    checked(await save_checklist(case, plan, *checked_shifts(case)))
    version = checked(await draft_report(case, plan))["version"]
    responses = await asyncio.gather(publish_report(case, plan, version), publish_report(case, plan, version))
    assert any(response.is_success for response in responses)
    assert all(response.is_success or response.status_code in REJECTED for response in responses)
    reports = checked(await case.api.get(f"{plan_path(plan)}/reports", headers=case.viewer))["items"]
    signed = [item for item in reports if item["status"] == "published"]
    assert len(signed) == 1 and signed[0]["version"] == version
    assert signed[0]["recipient_ids"] == [str(case.manager_id)]
    assert signed[0]["published_by"] == str(case.engineer_id)


async def test_ia20_new_required_finding_cannot_race_past_close(ia_committed_case):
    case = ia_committed_case
    plan = await case.add_plan(audit_scope=AUDIT_SCOPE, audit_criteria=CRITERIA)
    await case.db.commit()
    checked(await save_checklist(case, plan, *checked_shifts(case)))
    version = checked(await draft_report(case, plan))["version"]
    checked(await publish_report(case, plan, version))
    close, finding = await asyncio.gather(
        case.api.post(f"{plan_path(plan)}/complete", headers=case.manager, json={"report_version": version}),
        case.api.post(FINDINGS, headers=case.engineer, json={
            "audit_id": str(plan.audit_id), "finding_type": "major_nc", "clause_ref": "WI-OP20 V2",
            "description": "IA-F03 夜班放行控制失效", "finding_no": "IA-F03", "assignee_id": str(case.rectifier_id),
            "due_date": CUTOFF, "evidence_refs": ["NIGHT-OP20-04"],
        }),
    )
    assert close.is_success != finding.is_success, (close.text, finding.text)
    assert all(response.is_success or response.status_code in REJECTED for response in (close, finding))
    state = checked(await case.api.get(plan_path(plan), headers=case.viewer))["status"]
    records = checked(await case.api.get(f"{plan_path(plan)}/findings", headers=case.viewer))["items"]
    assert (state, len(records)) == (("completed", 0) if close.is_success else ("in_progress", 1))
