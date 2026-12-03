"""MR-09 to MR-15, through authenticated requests and persisted meeting data.

Snapshot, decision, assignment and verification fields describe the proposed
business contract on the current management-review and dashboard routes.
"""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from tests.quality_goal_gates.test_measurement_contract import seed_customer_ppm

pytestmark = pytest.mark.requires_db

API = "/api/management-reviews"
SNAPSHOT = "MR-2026-Q4-PACK-V1"
PERIOD_END = "2026-11-30"
AS_OF = "2026-11-30T23:59:00+08:00"
SIGNED_AT = datetime(2026, 12, 1, 3, tzinfo=UTC)
VERIFY_DUE = date(2026, 12, 20)
REJECTED = {400, 409, 422}
MINUTES = "最高管理者确认来料目标未达标、内审夜班待补，并决定跟进整改。"
SOURCES = ["QG-2026-014", "AUD-2026-011"]
VERIFY_METHOD = "复核夜班三次换模首件记录及现场执行"


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def path(review, suffix=""):
    return f"{API}/{review.review_id}{suffix}"


async def saved_review_status(case, review):
    return await case.db.scalar(select(ManagementReview.status).where(ManagementReview.review_id == review.review_id))


async def saved_output(case, output):
    return (await case.db.execute(select(
        ReviewOutput.status, ReviewOutput.completion_notes, ReviewOutput.verified_by, ReviewOutput.verified_at,
        ReviewOutput.responsible_id, ReviewOutput.due_date,
    ).where(ReviewOutput.output_id == output.output_id))).one()


async def events_for(case, record_id, action):
    return (await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == record_id, AuditLog.action == action,
    ))).all()


def material(case, *, customer_id=None, critical_missing=False):
    result = {
        "snapshot_id": SNAPSHOT,
        "factory_id": str(case.factory_id),
        "product_line_code": case.line,
        "period_start": "2026-10-01",
        "period_end": PERIOD_END,
        "as_of": AS_OF,
        "inputs": [
            {"key": "quality_goals", "status": "available", "source_ids": SOURCES[:1]},
            {"key": "internal_audits", "status": "available", "source_ids": SOURCES[1:]},
        ],
        "quality_goals": {"qualified": 48, "judged": 50, "actual": 96, "target": 98},
        "internal_audits": {"pending_shift": "night", "open_major_findings": ["IA-F01"]},
    }
    if critical_missing:
        result["inputs"].append({"key": "field_safety", "status": "unavailable", "critical_for_conclusion": True})
    if customer_id:
        result["customer_performance"] = [{"customer_id": customer_id, "status": "not_achieved", "numerator": 5,
                                           "denominator": 1000, "actual_ppm": 5000, "target_ppm": 1000}]
    return result


def report_content(case, *, customer_plan=None, no_actions=False, verification_method=VERIFY_METHOD):
    decision = {"source_ids": SOURCES, "snapshot_id": SNAPSHOT}
    improvement = {"category": "improvement_opportunity", "action_required": not no_actions,
                   "reason": "跟进 L1120 整改" if not no_actions else "现有改进计划足以覆盖风险", **decision}
    if not no_actions:
        improvement.update(responsible_id=str(case.engineer_id), due_date=VERIFY_DUE.isoformat(),
                           verification_method=verification_method)
    content = {
        "sections": [{"key": "quality_goals", "title": "来料目标 96%／98%", "source": "data_package",
                      "base_text": "48／50，未达标", "ai_analysis": "", "findings": ["L1120 后续复检通过"],
                      "recommendations": [], "manual_text": "", "data_snapshot": {"actual": 96, "target": 98}}],
        "executive_summary": MINUTES,
        "snapshot_id": SNAPSHOT,
        "draft_version": 1,
        "attendees": [str(case.chair_id), str(case.manager_id), str(case.engineer_id)],
        "meeting_minutes": MINUTES,
        "conclusions": [
            {"topic": "suitability", "finding": "体系适宜，需要改善夜班执行", **decision},
            {"topic": "adequacy", "finding": "需要增配夜班首件测量资源", **decision},
            {"topic": "effectiveness", "finding": "来料目标未达成，核查供应商整改", **decision},
        ],
        "decisions": [
            improvement,
            {"category": "system_change", "action_required": False, "reason": "现行守则已覆盖首件要求", **decision},
            {"category": "resource_need", "action_required": False, "reason": "本次无需新增设备预算", **decision},
        ],
    }
    if customer_plan is not None:
        content["customer_action_plans"] = [customer_plan]
    return content


async def seed_signed_review(case, *, no_actions=False, critical_missing=False, verification_method=VERIFY_METHOD):
    content = report_content(case, no_actions=no_actions, verification_method=verification_method)
    review = await case.add_review(
        status="in_review", report_status="final", data_package=material(case, critical_missing=critical_missing),
        actual_date=date(2026, 12, 1), meeting_minutes=MINUTES, generated_report=content,
    )
    version = await case.add_report(review, content, finalized_at=SIGNED_AT)
    return review, version


@pytest.mark.parametrize("state", ["draft", "in_review", "closed"])
async def test_mr09_start_rejects_unprepared_or_already_started_review(mr, state):
    review = await mr.add_review(status=state)
    result = await mr.api.post(path(review, "/start-review"), headers=mr.chair, json={"snapshot_id": SNAPSHOT})
    assert result.status_code in REJECTED, result.text
    assert await saved_review_status(mr, review) == state


async def test_mr09_start_records_actual_meeting_and_prepared_material(mr):
    review = await mr.add_review(status="data_collected", data_package=material(mr))
    attendees = [str(mr.chair_id), str(mr.engineer_id)]
    result = await mr.api.post(path(review, "/start-review"), headers=mr.chair, json={
        "snapshot_id": SNAPSHOT, "participants": [{"user_id": person} for person in attendees],
    })
    assert await saved_review_status(mr, review) == "in_review", result.text
    transition, = await events_for(mr, review.review_id, "TRANSITION")
    assert transition.operated_by == mr.chair_id
    started = checked(result)
    assert started["data_package"]["snapshot_id"] == SNAPSHOT
    assert started["actual_date"] and {entry["user_id"] for entry in started["participants"]} == set(attendees)


async def test_mr09_in_meeting_supplement_yields_new_material_version(mr):
    review = await mr.add_review(status="in_review", data_package=material(mr))
    result = checked(await mr.api.post(path(review, "/refresh-data"), headers=mr.manager, json={
        "period_start": "2026-10-01", "period_end": PERIOD_END, "as_of": AS_OF,
        "reason": "补入审核验证材料",
    }))
    assert result["status"] == "in_review"
    assert result["data_package"]["snapshot_id"] != SNAPSHOT
    history = checked(await mr.api.get(path(review, "/input-snapshots"), headers=mr.manager))["items"]
    assert {SNAPSHOT, result["data_package"]["snapshot_id"]} <= {entry["snapshot_id"] for entry in history}


@pytest.mark.parametrize("minutes", ["签到：周敏、林艳。", "自动生成：本期各项运行平稳。", "同意。"])
async def test_mr10_minutes_without_human_evidence_based_conclusion_cannot_close(mr, minutes):
    review = await mr.add_review(status="in_review", meeting_minutes=minutes, data_package=material(mr))
    response = await mr.api.post(path(review, "/close"), headers=mr.chair)
    assert await saved_review_status(mr, review) == "in_review", f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED, response.text


async def test_mr10_records_discussion_in_progress_without_closing_review(mr):
    review = await mr.add_review(status="in_review", data_package=material(mr, critical_missing=True))
    changed = checked(await mr.api.put(path(review), headers=mr.manager, json={"meeting_minutes": MINUTES}))
    assert changed["status"] == "in_review" and changed["meeting_minutes"] == MINUTES
    refused = await mr.api.post(path(review, "/close"), headers=mr.chair)
    assert refused.status_code in REJECTED, refused.text
    assert await saved_review_status(mr, review) == "in_review"


async def test_mr10_prepared_inputs_alone_are_not_enough_to_close(mr):
    review = await mr.add_review(status="in_review", data_package=material(mr))
    response = await mr.api.post(path(review, "/close"), headers=mr.chair)
    assert response.status_code in REJECTED, response.text
    assert await saved_review_status(mr, review) == "in_review"


@pytest.mark.parametrize(("category", "decision"), [
    ("improvement_opportunity", "跟进 L1120 的复检和供方整改"),
    ("system_change", "复核并修订换模首件控制"),
    ("resource_need", "配置夜班首件测量资源"),
])
async def test_mr11_decisions_store_category_evidence_responsible_and_verification(mr, category, decision):
    review = await mr.add_review(status="in_review", data_package=material(mr))
    response = checked(await mr.api.post(path(review, "/outputs"), headers=mr.manager, json={
        "category": category, "description": decision, "source_ids": SOURCES, "priority": "high",
        "responsible_id": str(mr.engineer_id), "due_date": VERIFY_DUE.isoformat(),
        "verification_method": VERIFY_METHOD,
    }))
    outputs = checked(await mr.api.get(path(review, "/outputs"), headers=mr.manager))
    (output,) = [stored for stored in outputs if stored["output_id"] == response["output_id"]]
    assert output["category"] == category and output["description"] == decision
    assert output["responsible_id"] == str(mr.engineer_id) and output["due_date"] == VERIFY_DUE.isoformat()
    assert output["source_ids"] == SOURCES and output["priority"] == "high"
    assert output["verification_method"] == VERIFY_METHOD


@pytest.mark.parametrize("missing", ["responsible_id", "due_date", "verification_method"])
async def test_mr11_incomplete_action_remains_pending_at_review_close(mr, missing):
    review, version = await seed_signed_review(mr, verification_method=None if missing == "verification_method" else VERIFY_METHOD)
    overrides = {missing: None} if missing in {"responsible_id", "due_date"} else {}
    output = await mr.add_output(review, **overrides)
    response = await mr.api.post(path(review, "/close"), headers=mr.chair, json={"report_version": version.version_no})
    assert await saved_review_status(mr, review) == "in_review", f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED, response.text
    assert (await saved_output(mr, output)).status == "pending"


def customer_plan(case, customer_id, *, approved=True):
    return {"customer_id": customer_id, "product_line_code": case.line, "actual_ppm": 5000, "target_ppm": 1000,
            "measures": ["扩大批次追溯", "核对首件控制"], "resources": "夜班质量复核两人",
            "responsible_id": str(case.engineer_id), "due_date": VERIFY_DUE.isoformat(),
            "evaluation_method": "下次客户计分卡零公里 PPM 不高于 1,000", "evidence_ref": "8D-PV42-014",
            "approved_by": str(case.chair_id) if approved else None}


@pytest.mark.parametrize("problem", ["only_minutes", "wrong_customer", "no_chair_confirmation"])
async def test_mr12_customer_kpi_miss_requires_a_matching_written_plan(mr, problem):
    customer = await seed_customer_ppm(mr, shipments=1000, defects=5)
    customer_id = str(customer.customer_id)
    plan = None
    if problem == "wrong_customer":
        other_customer = await seed_customer_ppm(mr)
        plan = customer_plan(mr, str(other_customer.customer_id))
    elif problem == "no_chair_confirmation":
        plan = customer_plan(mr, customer_id, approved=False)
    review = await mr.add_review(status="in_review", data_package=material(mr, customer_id=customer_id),
                                 meeting_minutes=MINUTES, generated_report=report_content(mr, customer_plan=plan),
                                 report_status="draft")
    response = await mr.api.post(path(review, "/report/finalize"), headers=mr.chair,
                                 json={"snapshot_id": SNAPSHOT, "draft_version": 1})
    versions = await mr.db.scalars(select(ReviewReport.report_id).where(ReviewReport.review_id == review.review_id))
    assert not versions.all(), f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED, response.text


async def test_mr12_confirmed_customer_plan_is_part_of_the_formal_result(mr):
    customer = await seed_customer_ppm(mr, shipments=1000, defects=5)
    customer_id = str(customer.customer_id)
    plan = customer_plan(mr, customer_id)
    review = await mr.add_review(status="in_review", data_package=material(mr, customer_id=customer_id),
                                 meeting_minutes=MINUTES, generated_report=report_content(mr, customer_plan=plan),
                                 report_status="draft")
    finalized = checked(await mr.api.post(path(review, "/report/finalize"), headers=mr.chair,
                                          json={"snapshot_id": SNAPSHOT, "draft_version": 1}))
    assert finalized["finalized_by"] == str(mr.chair_id)
    assert finalized["content"]["customer_action_plans"] == [plan]


async def test_mr13_signed_review_closes_while_ongoing_action_remains_open(mr):
    review, version = await seed_signed_review(mr)
    output = await mr.add_output(review, status="in_progress", description="跟进 L1120 的复检和供方整改", due_date=VERIFY_DUE)
    response = await mr.api.post(path(review, "/close"), headers=mr.chair, json={"report_version": version.version_no})
    assert await saved_review_status(mr, review) == "closed", response.text
    assert (await saved_output(mr, output)).status == "in_progress"
    assert checked(response)["report_status"] == "final"


async def test_mr13_required_safety_input_blocks_closing_even_when_action_exists(mr):
    review, version = await seed_signed_review(mr, critical_missing=True)
    await mr.add_output(review, status="in_progress", due_date=VERIFY_DUE)
    response = await mr.api.post(path(review, "/close"), headers=mr.chair, json={"report_version": version.version_no})
    assert await saved_review_status(mr, review) == "in_review", f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED, response.text


async def test_mr13_review_can_close_with_explicit_no_action_decisions(mr):
    review, version = await seed_signed_review(mr, no_actions=True)
    response = await mr.api.post(path(review, "/close"), headers=mr.chair, json={"report_version": version.version_no})
    assert await saved_review_status(mr, review) == "closed", response.text
    assert checked(response)["report_status"] == "final"


async def tasks_for(case, headers, output):
    summary = checked(await case.api.get("/api/dashboard/summary", headers=headers, params={"product_line": case.line}))
    return [task for task in summary.get("my_tasks", []) if task.get("source_id") == str(output.output_id)]


async def test_mr14_retry_does_not_duplicate_owners_review_action(mr):
    review, version = await seed_signed_review(mr)
    output = await mr.add_output(review, status="in_progress", due_date=VERIFY_DUE)
    for _ in range(2):
        await mr.api.post(path(review, "/close"), headers=mr.chair, json={"report_version": version.version_no})
    assert await saved_review_status(mr, review) == "closed"
    tasks = await tasks_for(mr, mr.engineer, output)
    assert len(tasks) == 1, tasks
    task = tasks[0]
    assert task["assignee_id"] == str(mr.engineer_id) and task["due_date"] == VERIFY_DUE.isoformat()
    assert task["detail_url"] and task["review_id"] == str(review.review_id)
    assert not await tasks_for(mr, mr.editor, output)


async def test_mr14_reassign_and_extend_keeps_original_action_history(mr):
    review = await mr.add_review(status="closed", report_status="final", data_package=material(mr))
    output = await mr.add_output(review, due_date=VERIFY_DUE, status="in_progress")
    changed_due = "2026-12-23"
    updated = checked(await mr.api.put(path(review, f"/outputs/{output.output_id}"), headers=mr.manager, json={
        "responsible_id": str(mr.editor_id), "due_date": changed_due, "reason": "原责任人休假，转交值班工程师",
    }))
    assert updated["responsible_id"] == str(mr.editor_id) and updated["due_date"] == changed_due
    audit, = await events_for(mr, output.output_id, "UPDATE")
    assert audit.changed_fields["due_date"] == {"before": VERIFY_DUE.isoformat(), "after": changed_due}
    assert audit.changed_fields["responsible_id"]["before"] == str(mr.engineer_id)
    assert not await tasks_for(mr, mr.engineer, output)
    assert len(await tasks_for(mr, mr.editor, output)) == 1


async def test_mr15_owner_can_submit_completion_without_automatically_verifying(mr):
    review = await mr.add_review(status="closed", report_status="final")
    output = await mr.add_output(review, status="in_progress", due_date=VERIFY_DUE)
    completion = {
        "status": "completed", "completion_notes": "核对夜班首件并确认供方改进已执行",
        "implementation_evidence": ["L1120-EXECUTION-RECORD"],
    }
    endpoint = path(review, f"/outputs/{output.output_id}")
    denied = await mr.api.put(endpoint, headers=mr.editor, json=completion)
    assert denied.status_code == 403 and (await saved_output(mr, output)).status == "in_progress"
    completed = checked(await mr.api.put(endpoint, headers=mr.engineer, json=completion))
    assert completed["status"] == "completed" and not completed["verified_by"]
    assert (await saved_output(mr, output)).status == "completed"


async def test_mr15_generic_output_update_cannot_bypass_verification(mr):
    review = await mr.add_review(status="closed", report_status="final")
    output = await mr.add_output(review, status="completed", responsible_id=mr.editor_id)
    response = await mr.api.put(path(review, f"/outputs/{output.output_id}"), headers=mr.editor, json={"status": "verified"})
    stored = await saved_output(mr, output)
    assert stored.status == "completed" and not stored.verified_by, f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED | {403}, response.text


@pytest.mark.parametrize("state", ["pending", "in_progress"])
async def test_mr15_incomplete_action_cannot_be_verified(mr, state):
    review = await mr.add_review(status="closed", report_status="final")
    output = await mr.add_output(review, status=state)
    response = await mr.api.post(path(review, f"/outputs/{output.output_id}/verify"), headers=mr.manager, json={
        "verification_notes": "复核后续首件原始数据",
        "outcome": "passed",
        "evidence": [{"kind": "measured_result", "reference": "QG-2026-014-2026-11"}],
    })
    assert response.status_code in REJECTED, response.text
    assert (await saved_output(mr, output)).status == state


@pytest.mark.parametrize(("description", "evidence"), [
    ("完成培训并上传照片", {"kind": "photo", "reference": "training-picture"}),
    ("关联 8D 已关闭", {"kind": "capa", "reference": "8D-PV42-014"}),
    ("整改之前的月份合格", {"kind": "measured_result", "period": "2026-10", "numerator": 49, "denominator": 50}),
])
async def test_mr15_effectiveness_requires_actual_subsequent_result_not_completion_evidence(mr, description, evidence):
    review = await mr.add_review(status="closed", report_status="final", review_date=date(2026, 11, 3), actual_date=date(2026, 11, 3))
    output = await mr.add_output(review, status="completed", completion_notes="行动于 11 月 5 日执行完成")
    response = await mr.api.post(path(review, f"/outputs/{output.output_id}/verify"), headers=mr.manager, json={
        "verification_notes": description, "outcome": "passed", "evidence": [evidence],
    })
    assert (await saved_output(mr, output)).status == "completed", f"HTTP {response.status_code}: {response.text}"
    assert response.status_code in REJECTED, response.text


@pytest.mark.parametrize(("passed", "numerator", "expected_status"), [(True, 49, "verified"), (False, 46, "in_progress")])
async def test_mr15_effectiveness_records_verified_or_returned_outcome(mr, passed, numerator, expected_status):
    review = await mr.add_review(status="closed", report_status="final", review_date=date(2026, 11, 3), actual_date=date(2026, 11, 3))
    output = await mr.add_output(review, status="completed", completion_notes="行动于 11 月 5 日执行完成")
    result = checked(await mr.api.post(path(review, f"/outputs/{output.output_id}/verify"), headers=mr.manager, json={
        "verification_notes": f"11 月实际首件判定 {numerator}／50，按已定的 98% 目标复核",
        "outcome": "passed" if passed else "failed",
        "evidence": [{"kind": "measured_result", "period": "2026-11", "numerator": numerator, "denominator": 50,
                      "reference": "QG-2026-014-2026-11"}],
    }))
    assert result["status"] == expected_status and (await saved_output(mr, output)).status == expected_status
    event, = await events_for(mr, output.output_id, "TRANSITION")
    assert event.operated_by == mr.manager_id
    if passed:
        assert result["verified_by"] == str(mr.manager_id) and result["verified_at"]
