"""WB-07 through WB-13 and WB-20 against authenticated APIs and persistent records.

Personal task projection, origin linking, sharing and history use provisional
routes and field names. The source review and SCAR endpoints remain native.
"""

import asyncio
from datetime import UTC, date, datetime
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.quality_goal import QualityGoal
from app.models.supplier import Supplier, SupplierSCAR
from tests.quality_goal_gates.test_measurement_contract import seed_iqc_result
from tests.quality_workbench_gates.test_metrics_contract import add_inspection

pytestmark = pytest.mark.requires_db

SUMMARY = "/api/dashboard/summary"
TASKS = "/api/dashboard/tasks"
AS_OF = "2026-11-30T16:00:00Z"
SIGNED_AT = datetime(2026, 11, 27, 9, tzinfo=UTC)
INVALID = {400, 403, 404, 409, 422}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


async def add_review(case, *, line=None, factory_id=None, status="closed"):
    review = ManagementReview(
        doc_no=f"MR-WB-{uuid4().hex[:9]}", title="PV-42 来料异常评审", review_date=SIGNED_AT.date(),
        actual_date=SIGNED_AT.date(), status=status, report_status="final", factory_id=factory_id or case.factory_id,
        product_line_code=line or case.line, chair_person_id=case.manager_id, created_by=case.manager_id,
        created_at=SIGNED_AT, updated_at=SIGNED_AT,
    )
    case.db.add(review)
    await case.db.flush()
    case.db.add(ReviewReport(
        review_id=review.review_id, version_no=1, content={"executive_summary": "评审核对 L1120 并跟踪改善"},
        created_by=case.manager_id, finalized_by=case.manager_id, finalized_at=SIGNED_AT,
        created_at=SIGNED_AT, updated_at=SIGNED_AT,
    ))
    await case.db.flush()
    return review


async def add_output(case, review, **overrides):
    defaults = {
        "review_id": review.review_id, "factory_id": review.factory_id, "category": "improvement_opportunity",
        "description": "跟进 L1120 的复检和供应商整改", "responsible_id": case.engineer_id,
        "status": "in_progress", "due_date": date(2026, 12, 1), "created_at": SIGNED_AT, "updated_at": SIGNED_AT,
    }
    output = ReviewOutput(**(defaults | overrides))
    case.db.add(output)
    await case.db.flush()
    return output


def output_path(review, output=None):
    path = f"/api/management-reviews/{review.review_id}/outputs"
    return path if output is None else f"{path}/{output.output_id}"


async def source_outputs(case, review, headers=None):
    return checked(await case.api.get(output_path(review), headers=headers or case.manager,
                                      params={"factory_id": str(review.factory_id)}))


async def summary(case, actor, line=None):
    return checked(await case.api.get(SUMMARY, headers=getattr(case, actor), params={
        "product_line": line or case.line, "as_of": AS_OF,
    }))


async def listed_tasks(case, actor, *, line=None, **params):
    return checked(await case.api.get(TASKS, headers=getattr(case, actor), params={
        "product_line": line or case.line, "as_of": AS_OF, **params,
    }))


def originating_tasks(rows, source_id):
    return [row for row in rows if row.get("source_id") == str(source_id)]


async def own_task(case, actor, source_id):
    data = await summary(case, actor)
    assert "my_tasks" in data, f"工作台尚未返回个人任务，实际字段 {sorted(data)}"
    matches = originating_tasks(data["my_tasks"], source_id)
    assert len(matches) == 1, matches
    return matches[0]


async def test_wb07_business_source_distinguishes_two_owners_on_the_same_line(wb):
    review = await add_review(wb)
    mine = await add_output(wb, review)
    other = await add_output(wb, review, responsible_id=wb.manager_id)
    sources = await source_outputs(wb, review)
    assert {item["output_id"]: item["responsible_id"] for item in sources} == {
        str(mine.output_id): str(wb.engineer_id), str(other.output_id): str(wb.manager_id),
    }


async def test_wb07_my_list_filters_assignee_but_team_list_retains_other_open_items(wb):
    review = await add_review(wb)
    my_output = await add_output(wb, review)
    other_output = await add_output(wb, review, responsible_id=wb.manager_id)
    await source_outputs(wb, review)
    task = await own_task(wb, "engineer", my_output.output_id)
    assert task["relationship"] == "assigned"
    my_rows = (await summary(wb, "engineer"))["my_tasks"]
    assert not originating_tasks(my_rows, other_output.output_id)
    manager_task = await own_task(wb, "manager", other_output.output_id)
    assert manager_task["relationship"] == "assigned"
    team = (await listed_tasks(wb, "manager", view="team"))["items"]
    assert {row["source_id"] for row in team} >= {str(my_output.output_id), str(other_output.output_id)}


async def test_wb07_personal_pending_count_does_not_grow_when_a_team_members_capa_is_added(wb):
    before = await summary(wb, "engineer")
    report = await wb.add_capa(created_by=wb.manager_id, d1_team=[{
        "user_id": str(wb.manager_id), "role": "team_leader", "name": "周敏",
    }], status="D4_ROOT_CAUSE")
    response = await wb.api.get(f"/api/capa/{report.report_id}", headers=wb.manager)
    assert response.is_success, response.text
    after = await summary(wb, "engineer")
    # The legacy workbench card is labelled 待办事项 and consumes pending_actions.
    count_key = "my_task_count" if "my_task_count" in after else "pending_actions"
    assert after[count_key] == before[count_key], f"{count_key} counted another owner's CAPA"


@pytest.mark.parametrize("due", [date(2026, 12, 1), None])
async def test_wb08_action_metadata_and_link_identify_the_native_review_record(wb, due):
    review = await add_review(wb)
    output = await add_output(wb, review, due_date=due)
    source, = await source_outputs(wb, review)
    assert source["due_date"] == (due.isoformat() if due else None)
    task = await own_task(wb, "engineer", output.output_id)
    assert task["title"] == output.description
    assert task["source_module"] == "management_review" and task["source_record_no"] == review.doc_no
    assert task["assignee_id"] == str(wb.engineer_id) and task["product_line_code"] == wb.line
    assert task["due_date"] == source["due_date"] and task["status"] == source["status"]
    assert task["next_action"] and task["source_version"] == 1
    assert urlsplit(task["detail_url"]).path == f"/management-reviews/{review.review_id}"


async def test_wb08_assigned_audit_finding_links_exact_open_measure_and_evidence(wb):
    tag = uuid4().hex[:8]
    program = AuditProgram(
        program_no=f"AP-WB-{tag}", program_year=2026, audit_type="process", scope="泵阀线首件与放行",
        criteria="PV-42 控制计划 B 版", status="active", factory_id=wb.factory_id,
        product_line_code=wb.line, created_by=wb.manager_id,
    )
    wb.db.add(program)
    await wb.db.flush()
    plan = AuditPlan(
        plan_no=f"AUD-WB-{tag}", program_id=program.program_id, audit_scope="夜班首件",
        audit_criteria="PV-42 控制计划 B 版", planned_date=SIGNED_AT.date(),
        status="in_progress", factory_id=wb.factory_id, product_line_code=wb.line,
        lead_auditor=wb.manager_id, created_by=wb.manager_id,
    )
    wb.db.add(plan)
    await wb.db.flush()
    finding = AuditFinding(
        audit_id=plan.audit_id, factory_id=wb.factory_id, finding_type="major_nc", status="in_progress",
        description="IA-F01 夜班首次放行证据待补", created_by=wb.manager_id,
    )
    wb.db.add(finding)
    await wb.db.flush()
    source = f"/api/audit-findings/{finding.finding_id}"
    assert checked(await wb.api.get(source, headers=wb.manager))["finding_id"] == str(finding.finding_id)
    follow_up = checked(await wb.api.put(f"{source}/follow-up", headers=wb.manager, json={
        "assignee_id": str(wb.engineer_id), "due_date": "2026-12-02", "action_required": True,
        "next_action": "上传夜班首件与放行证据", "assessment": "确认需要整改",
    }))
    task = await own_task(wb, "engineer", finding.finding_id)
    assert task["task_id"] == follow_up["task_id"] and task["source_module"] == "audit"
    assert task["next_action"] == "上传夜班首件与放行证据" and task["due_date"] == "2026-12-02"
    assert urlsplit(task["detail_url"]).path == f"/internal-audits/{plan.audit_id}"


async def test_wb09_orders_overdue_today_future_and_unscheduled_actions_in_factory_time(wb):
    review = await add_review(wb)
    overdue = await add_output(wb, review, due_date=date(2026, 11, 30), description="昨日到期")
    today = await add_output(wb, review, due_date=date(2026, 12, 1), description="今天到期")
    future = await add_output(wb, review, due_date=date(2026, 12, 2), description="明日到期")
    unscheduled = await add_output(wb, review, due_date=None, description="未设置期限")
    historical = await add_output(wb, review, due_date=date(2026, 11, 20), status="verified")
    await source_outputs(wb, review)
    before = await listed_tasks(wb, "engineer", view="mine", as_of="2026-11-30T15:59:59Z")
    assert originating_tasks(before["items"], overdue.output_id)[0]["due_state"] == "due_today"
    action = await listed_tasks(wb, "engineer", view="mine")
    selected = [overdue, today, future, unscheduled]
    assert action["total"] == len(selected)
    assert [(item["source_id"], item["due_state"]) for item in action["items"]] == [
        (str(output.output_id), disposition)
        for output, disposition in zip(selected, ("overdue", "due_today", "upcoming", "unscheduled"), strict=True)
    ]
    history = await listed_tasks(wb, "engineer", view="history")
    assert originating_tasks(history["items"], historical.output_id)


async def test_wb09_completed_action_is_verification_work_for_the_reviewer(wb):
    review = await add_review(wb)
    output = await add_output(wb, review, status="completed", completion_notes="三批整改执行记录已上传")
    source, = await source_outputs(wb, review)
    assert source["status"] == "completed" and source["verified_by"] is None
    manager = await own_task(wb, "manager", output.output_id)
    assert manager["action_kind"] == "verify" and manager["relationship"] == "approval"
    assert not originating_tasks((await summary(wb, "engineer"))["my_tasks"], output.output_id)


async def add_goal(case):
    goal = QualityGoal(
        doc_no=f"QG-WB-{uuid4().hex[:9]}", level=2, product_line_code=case.line, factory_id=case.factory_id,
        name="来料批次合格率", target_value="≥98%", actual_value="96%", unit="%", period="月度",
        owner_id=case.engineer_id, status="active", approved_by=case.manager_id, approved_at=SIGNED_AT,
        data_source_formula="iqc.first_pass_batches", created_at=SIGNED_AT, updated_at=SIGNED_AT,
    )
    case.db.add(goal)
    await case.db.flush()
    return goal


async def test_wb08_confirmed_quality_goal_links_actual_period_result_and_counts(wb):
    goal = await add_goal(wb)
    native = checked(await wb.api.get(f"/api/quality-goals/{goal.goal_id}", headers=wb.engineer))
    assert native["actual_value"] == "96%" and native["target_value"] == "≥98%"
    await seed_iqc_result(wb)
    path = f"/api/quality-goals/{goal.goal_id}/results/2026-11"
    result = checked(await wb.api.post(f"{path}/calculate", headers=wb.manager, json={"as_of": AS_OF}))
    assert (result["numerator"], result["denominator"], result["status"]) == (48, 50, "not_achieved")
    confirmed = checked(await wb.api.post(f"{path}/confirm", headers=wb.manager, json={"result_id": result["result_id"]}))
    task = await own_task(wb, "engineer", goal.goal_id)
    assert task["source_module"] == "quality_goal" and task["source_record_no"] == goal.doc_no
    assert task["result_id"] == confirmed["result_id"] and task["period"] == "2026-11" and task["next_action"]


async def test_wb10_existing_action_links_two_sources_but_resolves_to_one_personal_task(wb):
    review = await add_review(wb)
    output = await add_output(wb, review)
    goal = await add_goal(wb)
    await source_outputs(wb, review)
    assert (await wb.api.get(f"/api/quality-goals/{goal.goal_id}", headers=wb.engineer)).is_success
    task = await own_task(wb, "engineer", output.output_id)
    origin = {"source_module": "quality_goal", "source_id": str(goal.goal_id), "period": "2026-11"}
    endpoint = f"{TASKS}/{task['task_id']}/origins"
    first = await wb.api.post(endpoint, headers=wb.manager, json=origin)
    second = await wb.api.post(endpoint, headers=wb.manager, json=origin)
    assert first.is_success and (second.is_success or second.status_code == 409), (first.text, second.text)
    updated = await own_task(wb, "engineer", output.output_id)
    assert updated["task_id"] == task["task_id"]
    assert {item["source_module"] for item in updated["origins"]} == {"management_review", "quality_goal"}
    assert len(updated["origins"]) == 2


async def test_wb10_same_title_from_distinct_reviews_and_periods_is_not_merged(wb):
    first, second = await add_review(wb), await add_review(wb)
    same_title = "跟进来料整改"
    left = await add_output(wb, first, description=same_title, due_date=date(2026, 12, 1))
    right = await add_output(wb, second, description=same_title, due_date=date(2027, 1, 1))
    first_task = await own_task(wb, "engineer", left.output_id)
    second_task = await own_task(wb, "engineer", right.output_id)
    assert first_task["task_id"] != second_task["task_id"]
    assert first_task["source_record_no"] != second_task["source_record_no"]


async def add_scar(case, *, status="responded"):
    tag = uuid4().hex[:9]
    supplier = Supplier(
        supplier_no=f"SUP-WB-{tag}", name="密封圈供应商", short_name=f"WB-{tag}", status="approved",
        factory_id=case.factory_id, product_scope=case.line, created_by=case.manager_id,
    )
    case.db.add(supplier)
    await case.db.flush()
    original = None
    if status == "responded":
        original = await add_inspection(
            case, supplier, product_line_code=case.line, lot_no="WB-ROOT-LOT",
            inspection_date=date(2026, 11, 1), judged_at=datetime(2026, 11, 1, 10, tzinfo=UTC),
        )
    scar = SupplierSCAR(
        scar_no=f"SCAR-WB-{tag}", supplier_id=supplier.supplier_id,
        source_type="iqc" if original else "manual", source_id=original.inspection_id if original else None,
        factory_id=case.factory_id, product_line_code=case.line, description="L1120 密封圈来料整改",
        status="in_progress" if original else status, requested_action="提交隔离与再发防止证据", due_date=date(2026, 12, 1),
        issued_by=case.engineer_id, issued_date=date(2026, 11, 27), created_at=SIGNED_AT,
    )
    case.db.add(scar)
    await case.db.flush()
    if original is not None:
        verified_batch = await add_inspection(
            case, supplier, product_line_code=case.line, lot_no="WB-VERIFICATION-LOT", inspection_result="accepted",
            inspection_date=date(2026, 11, 20), judged_at=datetime(2026, 11, 20, 10, tzinfo=UTC),
        )
        await case.db.commit()
        checked(await scar_action(
            case, scar, "engineer", "respond", supplier_response="已提供纠正措施与验证计划所需回复",
            reply_version=1, manufacturing_site="Workbench 测试工厂", supplier_responder="测试质量联系人",
            received_at="2026-11-07T09:00:00Z", source_message_id=f"WB-REPLY-{tag}", channel="manual",
            evidence_refs=[{"source_inspection_id": str(original.inspection_id), "lot_no": original.lot_no,
                            "file": f"WB-REPLY-{tag}.pdf"}],
        ))
        with patch("app.services.scar_effectiveness_service._now", return_value=datetime(2026, 11, 8, tzinfo=UTC)):
            checked(await scar_action(case, scar, "manager", "approve_verification_plan", reply_version=1, verification_plan={
                "start_on": "2026-11-12", "end_on": "2026-11-25", "manufacturing_site": "Workbench 测试工厂",
                "part_no": original.part_no, "part_revision": "B", "distinct_lot_count": 1, "samples_per_lot": 32,
                "max_out_of_spec_per_lot": 0, "requires_first_article": False,
            }))
        scar.wb_verify_evidence = {
            "reply_version": 1, "verification_plan_version": 1,
            "verification_batches": [{"inspection_id": str(verified_batch.inspection_id), "manufacturing_site": "Workbench 测试工厂",
                                     "part_revision": "B", "traceability_reference": f"WB-LOT-TRACE-{tag}"}],
        }
    return scar


def scar_path(scar):
    return f"/api/scars/{scar.scar_id}"


async def scar_action(case, scar, actor, action, **inputs):
    evidence = getattr(scar, "wb_verify_evidence", {}) if action == "verify" else {}
    return await case.api.post(f"{scar_path(scar)}/transition", headers=getattr(case, actor),
                               json={"action": action, **evidence, **inputs})


async def stored_scar(case, scar):
    return checked(await case.api.get(scar_path(scar), headers=case.manager))


async def transitions(case, scar):
    query = select(AuditLog).where(
        AuditLog.table_name == "supplier_scars", AuditLog.record_id == scar.scar_id, AuditLog.action == "TRANSITION",
    )
    return list(await case.db.scalars(query))


async def test_wb11_native_action_checks_current_permission_and_source_state(wb):
    scar = await add_scar(wb)
    denied = await scar_action(wb, scar, "engineer", "verify")
    assert denied.status_code == 403, denied.text
    origin = await transitions(wb, scar)
    assert (await stored_scar(wb, scar))["status"] == "responded" and len(origin) == 1
    checked(await scar_action(wb, scar, "manager", "verify"))
    replay = await scar_action(wb, scar, "manager", "verify")
    assert replay.status_code in INVALID, replay.text
    assert (await stored_scar(wb, scar))["status"] == "verified"
    event, = [row for row in await transitions(wb, scar) if row not in origin]
    assert (event.old_values["status"], event.new_values["status"], event.operated_by) == ("responded", "verified", wb.manager_id)


async def test_wb11_workbench_removes_the_manager_verify_action_after_native_review(wb):
    scar = await add_scar(wb)
    assert (await stored_scar(wb, scar))["status"] == "responded"
    checked(await scar_action(wb, scar, "manager", "verify"))
    assert (await stored_scar(wb, scar))["status"] == "verified"
    data = await summary(wb, "manager")
    assert "my_tasks" in data, f"SCAR 已验证，工作台尚无任务投影 {sorted(data)}"
    assert all(item["action_kind"] != "verify" for item in originating_tasks(data["my_tasks"], scar.scar_id))
    closed_next = [item for item in originating_tasks(data["my_tasks"], scar.scar_id) if item.get("action_kind") == "close"]
    assert len(closed_next) == 1 and urlsplit(closed_next[0]["detail_url"]).path == f"/scars/{scar.scar_id}"


async def test_wb11_unscoped_supplier_denies_draft_access_and_handoff(wb):
    scar = await add_scar(wb, status="draft")
    supplier = await wb.db.get(Supplier, scar.supplier_id)
    supplier.product_scope = None
    await wb.db.flush()
    detail = await wb.api.get(scar_path(scar), headers=wb.manager)
    submit = await scar_action(wb, scar, "engineer", "submit", approver_id=str(wb.manager_id))
    assert detail.status_code == submit.status_code == 404
    await wb.db.refresh(scar)
    assert scar.status == "draft"
    assert not await transitions(wb, scar)


async def test_wb11_submitting_the_draft_hands_off_the_same_source_to_named_approver(wb):
    scar = await add_scar(wb, status="draft")
    assert (await stored_scar(wb, scar))["status"] == "draft"
    submitted = checked(await scar_action(wb, scar, "engineer", "submit", approver_id=str(wb.manager_id)))
    assert submitted["status"] == "pending_approval" and submitted["scar_id"] == str(scar.scar_id)
    assert not originating_tasks((await summary(wb, "engineer"))["my_tasks"], scar.scar_id)
    manager = await own_task(wb, "manager", scar.scar_id)
    assert manager["action_kind"] == "approve" and manager["relationship"] == "approval"


async def test_wb11_direct_business_link_cannot_complete_someone_elses_action(wb):
    review = await add_review(wb)
    output = await add_output(wb, review, responsible_id=wb.single_factory_manager_id)
    before, = await source_outputs(wb, review)
    assert before["status"] == "in_progress" and before["responsible_id"] == str(wb.single_factory_manager_id)
    changed = await wb.api.put(output_path(review, output), headers=wb.engineer, json={
        "status": "completed", "completion_notes": "未分派账号试图标记执行完成",
    })
    stored, = await source_outputs(wb, review)
    assert stored["status"] == "in_progress", changed.text
    assert changed.status_code in {403, 404}, changed.text


async def test_wb12_reassign_published_action_and_preserve_old_deadline(wb):
    review = await add_review(wb)
    output = await add_output(wb, review)
    original, = await source_outputs(wb, review)
    assert original["responsible_id"] == str(wb.engineer_id) and original["due_date"] == "2026-12-01"
    response = await wb.api.put(output_path(review, output), headers=wb.manager, json={
        "responsible_id": str(wb.single_factory_manager_id), "due_date": "2026-12-03", "reason": "转给同线值班负责人",
    })
    updated, = await source_outputs(wb, review)
    assert (updated["responsible_id"], updated["due_date"]) == (str(wb.single_factory_manager_id), "2026-12-03"), response.text
    assert response.is_success, response.text
    old = await listed_tasks(wb, "engineer", view="mine")
    assert not originating_tasks(old["items"], output.output_id)
    new_task = await own_task(wb, "single_factory_manager", output.output_id)
    history = checked(await wb.api.get(f"{TASKS}/{new_task['task_id']}/history", headers=wb.manager))["items"]
    transfer = [event for event in history if event.get("action") == "reassign"]
    assert any(event["before"]["assignee_id"] == str(wb.engineer_id) and event["before"]["due_date"] == "2026-12-01"
               and event["after"]["due_date"] == "2026-12-03" for event in transfer)


async def test_wb13_shared_summary_requires_both_explicit_sharing_and_current_line_scope(wb):
    review = await add_review(wb, line=wb.other_line_code)
    output = await add_output(wb, review, responsible_id=wb.admin_id, completion_notes="内部测量附件与个人草稿")
    native, = await source_outputs(wb, review, headers=wb.admin)
    assert native["completion_notes"] == "内部测量附件与个人草稿"
    inbox = await listed_tasks(wb, "admin", line=wb.other_line_code, view="mine")
    task, = originating_tasks(inbox["items"], output.output_id)
    endpoint = f"{TASKS}/{task['task_id']}"
    before = await wb.api.get(endpoint, headers=wb.viewer)
    assert before.status_code in {403, 404}, before.text
    share = await wb.api.post(f"{endpoint}/share", headers=wb.admin, json={
        "user_ids": [str(wb.viewer_id), str(wb.engineer_id)], "summary": "仅共享已经确认的检验事实",
    })
    shared = checked(share)
    assert shared["summary"] == "仅共享已经确认的检验事实"
    viewer = checked(await wb.api.get(endpoint, headers=wb.viewer))
    assert viewer["summary"] == shared["summary"] and viewer["relationship"] == "shared"
    assert "内部测量附件与个人草稿" not in str(viewer) and not viewer.get("actions")
    denied = await wb.api.get(endpoint, headers=wb.engineer)
    assert denied.status_code in {403, 404}, denied.text
    revoked = await wb.api.delete(f"{endpoint}/share/{wb.viewer_id}", headers=wb.admin)
    assert revoked.is_success, revoked.text
    assert (await wb.api.get(endpoint, headers=wb.viewer)).status_code in {403, 404}


async def test_wb20_personal_total_matches_all_pages_and_excludes_completed_actions(wb):
    review = await add_review(wb)
    expected = {str((await add_output(wb, review, description=f"当前行动 {n:02}")).output_id) for n in range(7)}
    await add_output(wb, review, status="verified")
    await add_output(wb, review, responsible_id=wb.manager_id)
    await source_outputs(wb, review)
    ids = []
    for page in (1, 2, 3):
        result = await listed_tasks(wb, "engineer", view="mine", page=page, page_size=3)
        assert result["total"] == 7 and len(result["items"]) == (1 if page == 3 else 3)
        ids.extend(item["source_id"] for item in result["items"])
    assert len(ids) == len(set(ids)) and set(ids) == expected
    assert (await summary(wb, "engineer"))["my_task_count"] == 7


async def test_wb20_concurrent_source_transition_logs_only_one_completion(wb_committed):
    case = wb_committed
    scar = await add_scar(case)
    await case.db.commit()
    await case.db.execute(select(SupplierSCAR.scar_id).where(SupplierSCAR.scar_id == scar.scar_id).with_for_update())
    requests = [asyncio.create_task(scar_action(case, scar, "manager", "verify")) for _ in range(2)]
    try:
        async with asyncio.timeout(8):
            while True:
                await case.db.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked = await case.db.scalar(text("""
                    WITH RECURSIVE waiters(pid) AS (
                        SELECT pg_backend_pid()
                        UNION
                        SELECT activity.pid FROM pg_stat_activity AS activity
                        JOIN waiters ON waiters.pid = ANY(pg_blocking_pids(activity.pid))
                        WHERE activity.datname = current_database()
                    )
                    SELECT count(*) - 1 FROM waiters
                """))
                if blocked + sum(request.done() for request in requests) >= len(requests):
                    break
                await asyncio.sleep(0.02)
    finally:
        await case.db.commit()
        responses = await asyncio.gather(*requests)
    assert any(response.is_success for response in responses), [response.text for response in responses]
    assert all(response.is_success or response.status_code in INVALID for response in responses)
    assert (await stored_scar(case, scar))["status"] == "verified"
    events = [row for row in await transitions(case, scar) if (row.new_values or {}).get("status") == "verified"]
    assert len(events) == 1, [(event.old_values, event.new_values) for event in events]


async def test_wb20_failed_source_commit_leaves_no_completion_then_retry_succeeds_once(wb_committed):
    case = wb_committed
    scar = await add_scar(case)
    await case.db.execute(text(
        "ALTER TABLE audit_logs ADD CONSTRAINT wb_verify_failure "
        "CHECK (action <> 'TRANSITION' OR new_values->>'status' IS DISTINCT FROM 'verified')"
    ))
    await case.db.commit()
    failed = await scar_action(case, scar, "manager", "verify")
    assert not failed.is_success, failed.text
    assert (await stored_scar(case, scar))["status"] == "responded"
    assert not [row for row in await transitions(case, scar) if (row.new_values or {}).get("status") == "verified"]
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT wb_verify_failure"))
    await case.db.commit()
    assert checked(await scar_action(case, scar, "manager", "verify"))["status"] == "verified"
    assert len([row for row in await transitions(case, scar) if (row.new_values or {}).get("status") == "verified"]) == 1
