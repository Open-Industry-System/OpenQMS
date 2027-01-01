"""QG-01–05 and QG-19 through authenticated API requests and PostgreSQL.

Structured goal definitions, annual reviews, version history and period result
routes are proposed coverage where the legacy goal API has no equivalent.
Existing create, edit, submit, reject, approve and archive routes are used
directly so regressions on the current entry points stay visible.
"""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.quality_goal import QualityGoal
from app.models.role import RolePermission
from app.models.user import User

pytestmark = pytest.mark.requires_db

GOALS = "/api/quality-goals"
INVALID = {400, 409, 422}
DENIED = {403, 404}
NOVEMBER, DECEMBER = "2026-11", "2026-12"


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def path(goal):
    return f"{GOALS}/{goal.goal_id}"


def definition(**changes):
    return {
        "metric_key": "iqc_first_decision_batch_pass_rate",
        "numerator": "首次正式判定为合格的批次",
        "denominator": "有首次正式判定的批次",
        "direction": "at_least",
        "attribution_rule": "首次有效正式判定日期",
        "timezone": "Asia/Shanghai",
        "monitoring_frequency": "monthly",
        "year": 2026,
        "requirements": [{"document_no": "PV42-SQ", "version": "B", "clause": "5.1"}],
        "due_date": "2026-12-31",
        "measures": "对密封圈来料实施首次判定记录核对",
        "resources": "每周 2 小时供应商质量工程复核",
        "evaluation_method": "按期复算正式批次及阈值",
    } | changes


def draft(case, **changes):
    return {
        "level": 1,
        "name": "PV-42 来料批次合格率",
        "target_value": "≥ 98%",
        "unit": "%",
        "period": "年度",
        "owner_id": str(case.engineer_id),
        "definition": definition(),
    } | changes


async def get_goal(case, goal):
    return checked(await case.api.get(path(goal), headers=case.manager))


async def audit_events(case, goal):
    rows = await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "quality_goals", AuditLog.record_id == goal.goal_id,
    ))
    return list(rows)


def approved_events(events):
    return [row for row in events if (row.changed_fields or {}).get("status", {}).get("after") == "active"]


async def test_qg01_annual_goal_keeps_requirements_owner_resources_and_monitoring(qg):
    payload = draft(qg)
    created = checked(await qg.api.post(GOALS, headers=qg.engineer, json=payload))
    stored = checked(await qg.api.get(f"{GOALS}/{created['goal_id']}", headers=qg.manager))
    assert stored["status"] == "draft" and stored["period"] == "年度"
    assert stored["owner_id"] == payload["owner_id"]
    assert stored["definition"] == payload["definition"]


async def test_qg01_new_year_review_identifies_existing_responsibility_and_requirements(qg):
    # Keep the boundary scenario deterministic when CI runs on the first day of
    # a new year: an explicit prior-year definition must be due for review.
    goal = await qg.add_goal(
        level=1,
        period="年度",
        status="active",
        goal_data={"definition": {"year": 2026}},
    )
    response = await qg.api.get(f"{GOALS}/annual-review", headers=qg.manager, params={"year": 2027})
    review = checked(response)
    row = next((item for item in review["items"] if item["goal_id"] == str(goal.goal_id)), None)
    assert row is not None and row["status"] == "review_due"
    assert row["owner_id"] == str(goal.owner_id)


async def test_qg02_existing_hierarchy_can_be_read_at_each_level(qg):
    company = await qg.add_goal(level=1, name="公司来料目标")
    line = await qg.add_goal(level=2, parent_id=company.goal_id, name="泵阀线来料目标")
    process = await qg.add_goal(level=3, parent_id=line.goal_id, name="IQC 首次正式判定目标")
    records = [await get_goal(qg, goal) for goal in (company, line, process)]
    assert [record["level"] for record in records] == [1, 2, 3]
    assert [record["parent_id"] for record in records] == [None, str(company.goal_id), str(line.goal_id)]
    assert [record["product_line_code"] for record in records] == [None, qg.line, qg.line]
    assert all(record["factory_id"] == str(qg.factory_id) for record in records)


async def test_qg02_can_create_line_then_process_goal_under_valid_parent(qg):
    company = await qg.add_goal(level=1)
    line_payload = draft(qg, level=2, period="月度", product_line_code=qg.line, parent_id=str(company.goal_id))
    line = checked(await qg.api.post(GOALS, headers=qg.engineer, json=line_payload))
    process_payload = line_payload | {
        "level": 3, "parent_id": line["goal_id"], "name": "IQC 首验目标", "process_code": "IQC",
    }
    process = checked(await qg.api.post(GOALS, headers=qg.engineer, json=process_payload))
    assert (line["level"], process["level"], process["parent_id"]) == (2, 3, line["goal_id"])
    assert process["product_line_code"] == qg.line
    assert process["process_code"] == "IQC"


@pytest.mark.parametrize("level,parent_level", [(1, 1), (2, None), (3, 1)])
async def test_qg02_invalid_parent_level_is_rejected_at_creation(qg, level, parent_level):
    parent = await qg.add_goal(level=parent_level) if parent_level else None
    payload = draft(qg, level=level, product_line_code=qg.line if level > 1 else None,
                    parent_id=str(parent.goal_id) if parent else None)
    response = await qg.api.post(GOALS, headers=qg.engineer, json=payload)
    assert response.status_code in INVALID, response.text
    assert any(reason in response.text.lower() for reason in ("parent", "上级", "父级")), response.text


@pytest.mark.parametrize("wrong_scope", ["parent_factory", "parent_line", "child_line"])
async def test_qg02_hierarchy_links_and_new_children_respect_scope(qg, wrong_scope):
    if wrong_scope == "parent_factory":
        parent = await qg.add_goal(level=1, factory_id=qg.other_factory_id, owner_id=qg.other_factory_id_user)
        level, line = 2, qg.line
    elif wrong_scope == "parent_line":
        parent = await qg.add_goal(level=2, product_line_code=qg.other_line_code)
        level, line = 3, qg.line
    else:
        parent = await qg.add_goal(level=1)
        level, line = 2, qg.other_line_code
    payload = draft(qg, level=level, product_line_code=line, parent_id=str(parent.goal_id))
    response = await qg.api.post(GOALS, headers=qg.engineer, json=payload)
    detail = str(response.json().get("detail", "")).lower()
    assert response.status_code in DENIED or (
        response.status_code in INVALID
        and "integrityerror" not in detail
        and any(reason in detail for reason in ("scope", "parent", "factory", "product_line", "厂", "产线", "上级"))
    ), response.text


@pytest.mark.parametrize("relationship", ["self", "descendant"])
async def test_qg02_cyclic_parent_edits_do_not_change_hierarchy(qg, relationship):
    goal = await qg.add_goal(level=1, status="draft")
    child = await qg.add_goal(level=2, parent_id=goal.goal_id)
    checked(await qg.api.put(path(goal), headers=qg.engineer, json={"name": "公司目标复核"}))
    parent_id = goal.goal_id if relationship == "self" else child.goal_id
    response = await qg.api.put(path(goal), headers=qg.engineer, json={"parent_id": str(parent_id)})
    assert (await get_goal(qg, goal))["parent_id"] is None
    assert response.status_code in INVALID, response.text


@pytest.mark.parametrize(("change", "basis_change", "expected_issue"), [
    ({}, {"denominator": None}, "denominator"),
    ({}, {"numerator": "抽样合格件数"}, "numerator"),
    ({"unit": "PPM"}, {}, "unit"),
    ({"target_value": "≥ 101%"}, {}, "target"),
    ({}, {"attribution_rule": None}, "attribution"),
])
async def test_qg03_cannot_submit_a_goal_with_an_invalid_calculation_basis(qg, change, basis_change, expected_issue):
    goal = await qg.add_goal(status="draft", target_value="≥ 98%", unit="%")
    updated = await qg.api.put(path(goal), headers=qg.engineer, json=change | {"definition": definition(**basis_change)})
    failure = updated if not updated.is_success else await qg.api.post(f"{path(goal)}/submit", headers=qg.engineer)
    assert failure.status_code in INVALID, failure.text
    assert expected_issue in failure.text.lower() or any(
        label in failure.text for label in {"denominator": ("分母",), "numerator": ("分子", "口径"), "unit": ("单位",),
                                             "target": ("目标值", "阈值"), "attribution": ("归期", "统计口径")}[expected_issue]
    ), failure.text
    assert (await get_goal(qg, goal))["status"] == "draft"


async def test_qg04_existing_submit_reject_edit_resubmit_and_approve_lifecycle(qg):
    goal = await qg.add_goal(status="draft", target_value="≥ 98%")
    location = path(goal)
    assert checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))["status"] == "pending"
    assert (await qg.api.post(f"{location}/approve", headers=qg.engineer)).status_code == 403
    no_reason = await qg.api.post(f"{location}/reject", headers=qg.manager, json={"reject_reason": " "})
    assert no_reason.status_code in INVALID
    reason = "补充来料监视频次"
    rejected = checked(await qg.api.post(f"{location}/reject", headers=qg.manager, json={"reject_reason": reason}))
    assert (rejected["status"], rejected["reject_reason"]) == ("draft", reason)
    checked(await qg.api.put(location, headers=qg.engineer, json={"description": "每月复算首验批次"}))
    checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    approved = checked(await qg.api.post(f"{location}/approve", headers=qg.manager))
    assert (approved["status"], approved["approved_by"]) == ("active", str(qg.manager_id))
    assert approved["approved_at"] and approved["description"] == "每月复算首验批次"
    events = await audit_events(qg, goal)
    assert any(row.changed_fields.get("reject_reason") == reason and row.operated_by == qg.manager_id for row in events)
    assert len(approved_events(events)) == 1


async def test_qg04_draft_and_withdrawn_submissions_are_not_approvable(qg):
    goal = await qg.add_goal(status="draft")
    location = path(goal)
    assert (await qg.api.post(f"{location}/approve", headers=qg.manager)).status_code in INVALID
    checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    checked(await qg.api.post(f"{location}/withdraw", headers=qg.engineer))
    refused = await qg.api.post(f"{location}/approve", headers=qg.manager)
    assert refused.status_code in INVALID, refused.text
    assert (await get_goal(qg, goal))["status"] == "draft"
    assert not approved_events(await audit_events(qg, goal))


async def test_qg04_stale_approval_cannot_approve_a_replacement_submission(qg):
    goal = await qg.add_goal(status="draft", target_value="≥ 98%")
    location = path(goal)
    previous = checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    checked(await qg.api.post(f"{location}/withdraw", headers=qg.engineer))
    checked(await qg.api.put(location, headers=qg.engineer, json={"target_value": "≥ 99%"}))
    replacement = checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))

    # The first submitted version is 1 when the legacy response omits version metadata.
    stale = await qg.api.post(f"{location}/approve", headers=qg.manager, json={"version": previous.get("version", 1)})
    assert stale.status_code in INVALID, stale.text
    still_pending = await get_goal(qg, goal)
    assert (still_pending["status"], still_pending["target_value"]) == ("pending", "≥ 99%")
    approved = checked(await qg.api.post(f"{location}/approve", headers=qg.manager, json={"version": replacement["version"]}))
    assert approved["version"] == replacement["version"]


async def test_qg04_history_retains_the_contents_of_each_submission(qg):
    goal = await qg.add_goal(status="draft", target_value="≥ 98%")
    location = path(goal)
    checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    reason = "顾客规范已升级"
    checked(await qg.api.post(f"{location}/reject", headers=qg.manager, json={"reject_reason": reason}))
    checked(await qg.api.put(location, headers=qg.engineer, json={"target_value": "≥ 99%"}))
    checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    checked(await qg.api.post(f"{location}/approve", headers=qg.manager))
    history = checked(await qg.api.get(f"{location}/history", headers=qg.manager))["items"]
    submitted = [item for item in history if item["event"] == "submitted"]
    assert [item["snapshot"]["target_value"] for item in submitted] == ["≥ 98%", "≥ 99%"]
    assert len({item["version"] for item in submitted}) == 2
    rejected = next(item for item in history if item["event"] == "rejected")
    assert rejected["reason"] == reason and rejected["actor_id"] == str(qg.manager_id)
    assert rejected["version"] == submitted[0]["version"] and rejected["occurred_at"]
    approved = next(item for item in history if item["event"] == "approved")
    assert approved["version"] == submitted[1]["version"] and approved["effective_from"]


async def test_qg04_owner_can_find_approved_version_from_an_in_app_notification(qg):
    goal = await qg.add_goal(status="pending", owner_id=qg.engineer_id)
    approved = checked(await qg.api.post(f"{path(goal)}/approve", headers=qg.manager))
    notices = checked(await qg.api.get(f"{path(goal)}/notifications", headers=qg.engineer))["items"]
    matches = [item for item in notices if item["event"] == "goal_approved"]
    assert len(matches) == 1
    notice, = matches
    assert notice["recipient_id"] == str(qg.engineer_id)
    assert notice["version"] == approved["version"]
    assert notice["link"] and str(goal.goal_id) in notice["link"]


def revision(**changes):
    return {"base_version": 1, "target_value": "≥ 99%", "effective_from": "2026-12-01",
            "change_reason": "顾客规范升级", "definition": definition(
                requirements=[{"document_no": "PV42-SQ", "version": "C", "clause": "5.1"}],
            )} | changes


async def add_revision(case, goal, **changes):
    return await case.api.post(f"{path(goal)}/versions", headers=case.engineer, json=revision(**changes))


async def approve_revision(case, goal, item):
    location = f"{path(goal)}/versions/{item['version']}"
    checked(await case.api.post(f"{location}/submit", headers=case.engineer))
    return await case.api.post(f"{location}/approve", headers=case.manager)


async def test_qg02_parent_revision_flags_child_review_without_changing_its_criteria(qg):
    parent = await qg.add_goal(level=1, status="active", target_value="≥ 98%")
    child = await qg.add_goal(level=2, parent_id=parent.goal_id, status="active", target_value="≥ 97%")
    planned = checked(await add_revision(qg, parent))
    approved = checked(await approve_revision(qg, parent, planned))
    unchanged = await get_goal(qg, child)
    assert (unchanged["status"], unchanged["target_value"]) == ("active", "≥ 97%")
    history = checked(await qg.api.get(f"{path(child)}/history", headers=qg.manager))["items"]
    flags = [entry for entry in history if entry["event"] == "parent_review_required"]
    assert [(entry["source_goal_id"], entry["source_version"]) for entry in flags] == [(str(parent.goal_id), approved["version"])]


async def test_qg05_approved_revision_does_not_rewrite_previous_period(qg):
    goal = await qg.add_goal(status="active", target_value="≥ 98%", actual_value="96%")
    item = checked(await add_revision(qg, goal))
    assert item["status"] == "draft"
    assert (await get_goal(qg, goal))["target_value"] == "≥ 98%"
    checked(await approve_revision(qg, goal, item))
    versions = checked(await qg.api.get(f"{path(goal)}/versions", headers=qg.manager))["items"]
    by_version = {entry["version"]: entry for entry in versions}
    assert by_version[1]["target_value"] == "≥ 98%"
    assert by_version[item["version"]]["effective_from"] == "2026-12-01"
    assert by_version[item["version"]]["definition"]["requirements"][0]["version"] == "C"
    november = checked(await qg.api.get(f"{path(goal)}/results/{NOVEMBER}", headers=qg.manager))
    december = checked(await qg.api.get(f"{path(goal)}/results/{DECEMBER}", headers=qg.manager))
    assert (november["target_version"], november["target_value"], november["unit"]) == (1, "≥ 98%", "%")
    assert Decimal(str(november["actual_value"])) == Decimal("96")
    assert (december["target_version"], december["target_value"]) == (item["version"], "≥ 99%")


@pytest.mark.parametrize("invalid_revision", ["overlap", "no_reason"])
async def test_qg05_invalid_revision_cannot_change_approved_version(qg, invalid_revision):
    goal = await qg.add_goal(status="active", target_value="≥ 98%")
    first = checked(await add_revision(qg, goal))
    checked(await approve_revision(qg, goal, first))
    options = {"effective_from": "2026-11-15", "effective_to": "2026-12-15"} if invalid_revision == "overlap" else {"change_reason": " "}
    before = await get_goal(qg, goal)
    response = await add_revision(qg, goal, base_version=first["version"], target_value="≥ 97%", **options)
    if response.is_success:
        location = f"{path(goal)}/versions/{response.json()['version']}"
        response = await qg.api.post(f"{location}/submit", headers=qg.engineer)
        if response.is_success:
            response = await qg.api.post(f"{location}/approve", headers=qg.manager)
    assert response.status_code in INVALID, response.text
    after = await get_goal(qg, goal)
    assert after["target_value"] == before["target_value"]


async def test_qg05_active_value_cannot_be_edited_in_place_and_archived_result_remains_readable(qg):
    goal = await qg.add_goal(status="active", target_value="≥ 98%", actual_value="96%")
    changed = await qg.api.put(path(goal), headers=qg.engineer, json={"target_value": "≥ 95%"})
    assert changed.status_code in INVALID, changed.text
    archived = checked(await qg.api.post(f"{path(goal)}/archive", headers=qg.manager))
    assert archived["status"] == "archived"
    stored = await get_goal(qg, goal)
    assert (stored["target_value"], stored["actual_value"]) == ("≥ 98%", "96%")
    assert (await qg.api.delete(path(goal), headers=qg.manager)).status_code in INVALID


async def test_qg19_concurrent_approvals_commit_one_effective_decision(qg_committed):
    case = qg_committed
    goal = await case.add_goal(status="pending")
    await case.db.commit()
    await case.db.execute(select(QualityGoal.goal_id).where(QualityGoal.goal_id == goal.goal_id).with_for_update())
    requests = [asyncio.create_task(case.api.post(f"{path(goal)}/approve", headers=headers))
                for headers in (case.manager, case.second_manager)]
    try:
        # Hold the row until both requests reach the database (or one is denied).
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
    assert any(response.is_success for response in responses)
    assert all(response.is_success or response.status_code in INVALID for response in responses)
    events = approved_events(await audit_events(case, goal))
    assert len(events) == 1, [(row.operated_by, row.changed_fields) for row in events]
    stored = await get_goal(case, goal)
    assert stored["status"] == "active" and stored["approved_by"] == str(events[0].operated_by)
    assert all(response.json()["approved_by"] == stored["approved_by"] for response in responses if response.is_success)


async def test_qg19_pending_approval_cannot_pick_up_unsubmitted_draft_edit(qg_committed):
    case = qg_committed
    goal = await case.add_goal(status="draft", target_value="≥ 98%")
    await case.db.commit()
    checked(await case.api.post(f"{path(goal)}/submit", headers=case.engineer))
    updated, approved = await asyncio.gather(
        case.api.put(path(goal), headers=case.engineer, json={"target_value": "≥ 95%"}),
        case.api.post(f"{path(goal)}/approve", headers=case.manager),
    )
    assert updated.status_code in INVALID, updated.text
    assert checked(approved)["target_value"] == "≥ 98%"
    assert (await get_goal(case, goal))["target_value"] == "≥ 98%"


async def test_qg19_failed_audit_write_rolls_back_approval_and_retry_commits_once(qg_committed):
    case = qg_committed
    goal = await case.add_goal(status="pending")
    await case.db.execute(text("""
        ALTER TABLE audit_logs ADD CONSTRAINT qg_block_approval
        CHECK ((changed_fields #>> '{status,after}') <> 'active')
    """))
    await case.db.commit()
    location = f"{path(goal)}/approve"
    failed = await case.api.post(location, headers=case.manager)
    assert not failed.is_success, failed.text
    state = await get_goal(case, goal)
    assert state["status"] == "pending" and state["approved_by"] is None
    assert not approved_events(await audit_events(case, goal))
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT qg_block_approval"))
    await case.db.commit()
    retried = checked(await case.api.post(location, headers=case.manager))
    assert retried["status"] == "active" and retried["approved_by"] == str(case.manager_id)
    assert len(approved_events(await audit_events(case, goal))) == 1


@pytest.mark.parametrize("action", ["withdraw", "reject"])
async def test_qg04_stale_action_preserves_replacement_and_history(qg, action):
    goal = await qg.add_goal(status="draft")
    location = path(goal)
    previous = checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    checked(await qg.api.post(f"{location}/withdraw", headers=qg.engineer, json={"version": previous["version"]}))
    current = checked(await qg.api.post(f"{location}/submit", headers=qg.engineer))
    assert previous["version"] < current["version"]
    before = len(await audit_events(qg, goal))
    headers = qg.engineer if action == "withdraw" else qg.manager
    body = {"reject_reason": "需补充抽样依据"} if action == "reject" else {}
    response = await qg.api.post(f"{location}/{action}", headers=headers, json=body | {"version": previous["version"]})
    assert response.status_code in INVALID
    assert (await get_goal(qg, goal))["status"] == "pending"
    assert len(await audit_events(qg, goal)) == before
    result = checked(await qg.api.post(f"{location}/{action}", headers=headers, json=body | {"version": current["version"]}))
    assert result["status"] == "draft"
    assert len(await audit_events(qg, goal)) == before + 1


async def test_qg04_only_current_owner_can_withdraw(qg):
    goal = await qg.add_goal(status="pending")
    denied = await qg.api.post(f"{path(goal)}/withdraw", headers=qg.manager)
    assert denied.status_code in DENIED
    assert (await get_goal(qg, goal))["status"] == "pending"
    assert not await audit_events(qg, goal)


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_qg17_recheck_approval_rights_after_opening_goal(qg, action):
    goal = await qg.add_goal(status="pending")
    pending = await get_goal(qg, goal)
    actor = await qg.db.get(User, qg.manager_id)
    permission = await qg.db.scalar(select(RolePermission).where(
        RolePermission.role_id == actor.role_id, RolePermission.module == Module.QUALITY_GOAL,
    ))
    permission.permission_level = PermissionLevel.VIEW
    await qg.db.flush()

    body = {"version": pending["version"]}
    if action == "reject":
        body["reject_reason"] = "补充依据"
    result = await qg.api.post(f"{path(goal)}/{action}", headers=qg.manager, json=body)
    assert result.status_code == 403
    current = checked(await qg.api.get(path(goal), headers=qg.second_manager))
    assert current == pending
    assert not await audit_events(qg, goal)


async def test_qg04_legacy_pending_version_advances_after_withdrawal(qg):
    goal = await qg.add_goal(status="pending", goal_data=None)
    previous = await get_goal(qg, goal)
    checked(await qg.api.post(f"{path(goal)}/withdraw", headers=qg.engineer))
    updated = checked(await qg.api.post(f"{path(goal)}/submit", headers=qg.engineer))
    assert updated["version"] == previous["version"] + 1
