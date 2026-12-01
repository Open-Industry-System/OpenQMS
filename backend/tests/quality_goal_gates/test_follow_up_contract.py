"""QG-12 through QG-16 and QG-20, exercised through authenticated APIs.

The period-result, confirmation, follow-up and history routes specify a proposed
interface. Dashboard and management-review calls use the existing routes.
"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.management_review import ManagementReview
from tests.quality_goal_gates.test_measurement_contract import (
    CUSTOMER_PPM,
    CUTOFF,
    PERIOD,
    calculate_result,
    seed_customer_ppm,
    seed_iqc_result,
)

pytestmark = pytest.mark.requires_db
GOALS = "/api/quality-goals"
WORKBENCH = "/api/dashboard/summary"
REJECTED = {400, 403, 409, 422}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def goal_path(goal):
    return f"{GOALS}/{goal.goal_id}"


def result_path(goal, period=PERIOD):
    return f"{goal_path(goal)}/results/{period}"


async def calculate_and_confirm(case, goal):
    result = checked(await calculate_result(case, goal))
    confirmed = checked(await case.api.post(f"{result_path(goal)}/confirm", headers=case.manager,
                                           json={"result_id": result["result_id"]}))
    assert confirmed["result_id"] == result["result_id"]
    assert confirmed["confirmed_by"] == str(case.manager_id)
    return confirmed


def goal_rows(summary, goal):
    return [row for row in summary.get("quality_goals", []) if row.get("goal_id") == str(goal.goal_id)]


async def test_qg12_workbench_shows_threshold_actual_and_gap_by_period(qg):
    goal = await qg.add_goal(doc_no="QG-2026-014", actual_value="96%")
    await seed_iqc_result(qg)
    result = await calculate_and_confirm(qg, goal)
    summary = checked(await qg.api.get(WORKBENCH, headers=qg.viewer, params={"product_line": qg.line, "period": PERIOD}))
    row, = goal_rows(summary, goal)
    assert row["period"] == PERIOD and row["result_id"] == result["result_id"]
    assert str(row["target_value"]).rstrip("%") in {"98", "≥98", "98.0", "98.00"}
    assert Decimal(str(row["actual_value"])) == 96 and Decimal(str(row["gap"])) == -2
    assert row["status"] == "not_achieved" and row["confirmed"] is True


async def test_qg12_workbench_distinguishes_mid_period_update_from_confirmed_result(qg):
    goal = await qg.add_goal(actual_value="96%")
    await seed_iqc_result(qg)
    pending = checked(await calculate_result(qg, goal, as_of="2026-11-24T16:00:00Z"))
    summary = checked(await qg.api.get(WORKBENCH, headers=qg.viewer, params={"product_line": qg.line, "period": PERIOD}))
    row, = goal_rows(summary, goal)
    assert row["result_id"] == pending["result_id"] and row["confirmed"] is False
    assert row.get("formal_status") is None
    assert not goal_rows(checked(await qg.api.get(WORKBENCH, headers=qg.other_line)), goal)


async def assigned_tasks(case, goal, headers):
    summary = checked(await case.api.get(WORKBENCH, headers=headers, params={"product_line": case.line}))
    return [task for task in summary.get("my_tasks", []) if task.get("source_id") == str(goal.goal_id)]


async def test_qg13_repeated_confirmation_creates_one_my_task_for_owner(qg):
    goal = await qg.add_goal()
    await seed_iqc_result(qg)
    result = await calculate_and_confirm(qg, goal)
    replay = await qg.api.post(f"{result_path(goal)}/confirm", headers=qg.manager, json={"result_id": result["result_id"]})
    assert replay.is_success or replay.status_code == 409, replay.text
    task, = await assigned_tasks(qg, goal, qg.engineer)
    assert task["period"] == PERIOD and task["result_id"] == result["result_id"]
    assert task["assignee_id"] == str(qg.engineer_id) and task["due_date"] and task["detail_url"]
    assert Decimal(str(task["gap"])) == -2
    assert not await assigned_tasks(qg, goal, qg.viewer)


@pytest.mark.parametrize("data", ["achieved", "incomplete"])
async def test_qg13_only_confirmed_miss_generates_corrective_follow_up(qg, data):
    if data == "achieved":
        goal = await qg.add_goal()
        await seed_iqc_result(qg, accepted=49, rejected=1, concession=0)
        await calculate_and_confirm(qg, goal)
        assert await assigned_tasks(qg, goal, qg.engineer) == []
    else:
        goal = await qg.add_goal(data_source_formula=CUSTOMER_PPM, unit="PPM", target_value="≤1000")
        await seed_customer_ppm(qg, sync_status="failed")
        result = checked(await calculate_result(qg, goal))
        assert result["status"] == "data_pending"
        response = await qg.api.post(f"{result_path(goal)}/confirm", headers=qg.manager, json={"result_id": result["result_id"]})
        assert response.status_code in REJECTED or response.json()["status"] == "data_pending", response.text
        task, = await assigned_tasks(qg, goal, qg.engineer)
        assert task["kind"] == "complete_data"


ACTION = {
    "measures": "核对 L1120 初检与供应商整改并验证下一批",
    "resources": "首件测量和供应商复检工时",
    "due_date": "2026-12-15",
    "evaluation_method": "后续周期按同口径复核来料首次判定合格率",
    "customer_requirement_ref": "CUSTOMER-PV42-SCORECARD-2026-11",
}


@pytest.mark.parametrize("missing", [None, "measures", "resources", "due_date", "evaluation_method"])
async def test_qg14_customer_performance_action_requires_documented_plan_and_approval(qg, missing):
    goal = await qg.add_goal(name="客户零公里 PPM", description="PV-42 客户绩效计分卡指标",
                             data_source_formula=CUSTOMER_PPM, unit="PPM", target_value="≤1000")
    customer = await seed_customer_ppm(qg, shipments=1000, defects=2)
    result = await calculate_and_confirm(qg, goal)
    assert result["status"] == "not_achieved" and Decimal(str(result["actual_value"])) == 2000
    path = f"{result_path(goal)}/follow-up/plan"
    payload = ACTION | {
        "customer_id": str(customer.customer_id), "responsible_id": str(qg.engineer_id),
        "result_id": result["result_id"], "evaluation_method": "下期客户计分卡零公里 PPM ≤ 1000",
    }
    if missing:
        payload.pop(missing)
    draft = await qg.api.put(path, headers=qg.engineer, json=payload)
    if missing and not draft.is_success:
        assert draft.status_code in REJECTED, draft.text
        return
    checked(draft)
    if missing:
        approval = await qg.api.post(f"{path}/approve", headers=qg.manager)
        assert approval.status_code in REJECTED, approval.text
        return
    assert (await qg.api.post(f"{path}/approve", headers=qg.engineer)).status_code in {403, 404}
    approved = checked(await qg.api.post(f"{path}/approve", headers=qg.manager))
    assert approved["approved_by"] == str(qg.manager_id) and approved["approved_at"]
    assert approved["responsible_id"] == str(qg.engineer_id)
    assert all(approved[key] == payload[key] for key in (*ACTION, "customer_id"))


@pytest.mark.parametrize("proof_kind", ["valid", "photo_only", "wrong_period", "not_achieved", "self_verify"])
async def test_qg15_follow_up_needs_separate_independent_effectiveness(qg, proof_kind):
    goal = await qg.add_goal()
    inspections = await seed_iqc_result(qg)
    result = await calculate_and_confirm(qg, goal)
    path = f"{result_path(goal)}/follow-up"
    plan = ACTION | {"responsible_id": str(qg.engineer_id), "result_id": result["result_id"]}
    plan.pop("customer_requirement_ref")
    checked(await qg.api.put(f"{path}/plan", headers=qg.engineer, json=plan))
    checked(await qg.api.post(f"{path}/plan/approve", headers=qg.manager))
    execution = checked(await qg.api.post(f"{path}/execution", headers=qg.engineer, json={
        "evidence_refs": ["PV42-L1120-整改执行记录"], "completed_at": "2026-12-04T10:00:00+08:00",
    }))
    assert execution["status"] == "awaiting_verification"

    subsequent = await seed_iqc_result(qg, accepted=50 if proof_kind != "not_achieved" else 48,
                                       rejected=0 if proof_kind != "not_achieved" else 2, concession=0)
    for row in subsequent:
        row.judged_at = row.judged_at.replace(month=12)
        row.inspection_date = row.inspection_date.replace(month=12)
        row.created_at = row.created_at.replace(month=12)
        row.updated_at = row.updated_at.replace(month=12)
    await qg.db.flush()
    after = checked(await calculate_result(qg, goal, period="2026-12", as_of="2026-12-31T16:00:00Z"))
    payload = {"result_id": after["result_id"], "evidence_refs": [str(subsequent[0].inspection_id)]}
    if proof_kind == "photo_only":
        payload = {"evidence_refs": ["培训照片"]}
    if proof_kind == "wrong_period":
        payload = {"result_id": result["result_id"], "evidence_refs": [str(inspections[0].inspection_id)]}
    response = await qg.api.post(f"{path}/verify", json=payload,
                                 headers=qg.engineer if proof_kind == "self_verify" else qg.second_manager)
    if proof_kind == "valid":
        verification = checked(response)
        assert verification["status"] == "verified" and verification["verified_by"] == str(qg.second_manager_id)
    elif response.is_success:
        assert response.json()["status"] in {"awaiting_verification", "returned"}
        assert proof_kind != "self_verify"
    else:
        assert response.status_code in REJECTED, response.text
    original = checked(await qg.api.get(result_path(goal), headers=qg.viewer))
    assert original["status"] == "not_achieved" and Decimal(str(original["actual_value"])) == 96


async def add_review(qg):
    review = ManagementReview(
        doc_no=f"MR-QG-{uuid4().hex[:10]}", title="PV-42 质量目标季度评审", review_date=date(2026, 12, 2),
        factory_id=qg.factory_id, product_line_code=qg.line, chair_person_id=qg.manager_id,
        created_by=qg.manager_id, status="draft",
    )
    qg.db.add(review)
    await qg.db.flush()
    return f"/api/management-reviews/{review.review_id}"


async def test_qg16_management_review_collects_quality_goals_for_selected_line(qg):
    root = await qg.add_goal(level=1)
    await qg.add_goal(parent_id=root.goal_id, actual_value="96%")
    await qg.add_goal(parent_id=root.goal_id, product_line_code=qg.other_line_code, actual_value="99.9%")
    review_path = await add_review(qg)
    package = checked(await qg.api.post(f"{review_path}/collect-data", headers=qg.manager))["data_package"]["quality_goals"]
    assert package["total"] == 1 and package["achieved"] == 0


async def test_qg16_management_review_keeps_confirmed_input_at_its_cutoff(qg):
    goal = await qg.add_goal(doc_no="QG-2026-014", actual_value="96%")
    await qg.add_goal(product_line_code=qg.other_line_code, actual_value="99.9%")

    await seed_iqc_result(qg)
    confirmed = await calculate_and_confirm(qg, goal)
    review_path = await add_review(qg)
    params = {"period": PERIOD, "as_of": CUTOFF}
    collected = checked(await qg.api.post(f"{review_path}/collect-data", headers=qg.manager, params=params))
    original = collected["data_package"]["quality_goals"]
    assert original["as_of"] == CUTOFF
    row, = original["items"]
    assert row["goal_id"] == str(goal.goal_id) and row["result_id"] == confirmed["result_id"]
    assert row["goal_version"] and row["source_ids"]
    assert Decimal(str(row["actual_value"])) == 96 and row["status"] == "not_achieved"
    assert "follow_up_status" in row

    late = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0)
    late[0].created_at = late[0].created_at.replace(month=12, day=1)
    await qg.db.flush()
    checked(await calculate_result(qg, goal, as_of="2026-12-02T16:00:00Z"))
    retained = checked(await qg.api.get(review_path, headers=qg.manager))["data_package"]["quality_goals"]
    assert retained == original
    refreshed = checked(await qg.api.post(f"{review_path}/refresh-data", headers=qg.manager,
                                         params=params | {"as_of": "2026-12-02T16:00:00Z"}))["data_package"]["quality_goals"]
    assert refreshed["snapshot_id"] != original["snapshot_id"]


async def test_qg20_archive_keeps_goal_identity_and_operation_audit(qg):
    goal = await qg.add_goal(actual_value="96%")
    archived = checked(await qg.api.post(f"{goal_path(goal)}/archive", headers=qg.manager))
    assert archived["status"] == "archived"
    stored = checked(await qg.api.get(goal_path(goal), headers=qg.viewer))
    assert stored["doc_no"] == goal.doc_no and stored["actual_value"] == "96%"
    events = list(await qg.db.scalars(select(AuditLog).where(
        AuditLog.record_id == goal.goal_id, AuditLog.table_name == "quality_goals",
    )))
    event, = events
    assert event.operated_by == qg.manager_id and event.operated_at
    assert event.changed_fields["status"] == {"before": "active", "after": "archived"}


async def test_qg20_history_connects_an_archived_miss_to_sources_and_open_action(qg):
    goal = await qg.add_goal()
    await seed_iqc_result(qg)
    result = await calculate_and_confirm(qg, goal)
    task, = await assigned_tasks(qg, goal, qg.engineer)
    checked(await qg.api.post(f"{goal_path(goal)}/archive", headers=qg.manager))
    assert [row["task_id"] for row in await assigned_tasks(qg, goal, qg.engineer)] == [task["task_id"]]
    history = checked(await qg.api.get(f"{goal_path(goal)}/history", headers=qg.engineer))["items"]
    matching = {entry["event"]: entry for entry in history if entry.get("result_id") == result["result_id"]}
    assert {"calculated", "confirmed", "follow_up_created"} <= matching.keys()
    assert matching["calculated"]["source_ids"] and matching["confirmed"]["goal_version"]
    assert all(row["actor_id"] and row["at"] for row in matching.values())
