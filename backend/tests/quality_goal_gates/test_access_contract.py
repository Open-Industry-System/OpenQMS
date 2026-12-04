"""QG-17 covers role, factory, product line, tenant and source access."""

import pytest

from tests.quality_goal_gates.test_follow_up_contract import (
    GOALS,
    calculate_and_confirm,
    checked,
    goal_path,
    result_path,
)
from tests.quality_goal_gates.test_measurement_contract import seed_iqc_result

pytestmark = pytest.mark.requires_db
DENIED = {403, 404}


async def test_qg17_scoped_list_hides_other_product_lines_and_factories(qg):
    mine = await qg.add_goal()
    await qg.add_goal(product_line_code=qg.other_line_code)
    await qg.add_goal(factory_id=qg.other_factory_id)
    response = checked(await qg.api.get(GOALS, headers=qg.viewer))
    assert response["total"] == 1
    assert [row["goal_id"] for row in response["items"]] == [str(mine.goal_id)]


async def test_qg17_viewer_does_not_see_unshared_draft(qg):
    visible = await qg.add_goal()
    draft = await qg.add_goal(status="draft")
    assert (await qg.api.get(goal_path(visible), headers=qg.viewer)).is_success
    listed = checked(await qg.api.get(GOALS, headers=qg.viewer))
    detail = await qg.api.get(goal_path(draft), headers=qg.viewer)
    assert (str(draft.goal_id) in {row["goal_id"] for row in listed["items"]}, detail.status_code in DENIED) == (False, True)


@pytest.mark.parametrize("actor", ["other_line", "other_factory", "no_module"])
async def test_qg17_direct_detail_requires_module_and_data_scope(qg, actor):
    goal = await qg.add_goal()
    assert (await qg.api.get(goal_path(goal), headers=qg.viewer)).is_success
    inaccessible = await qg.api.get(goal_path(goal), headers=getattr(qg, actor))
    assert inaccessible.status_code in DENIED, inaccessible.text


@pytest.mark.parametrize("actor", ["other_line", "other_factory", "engineer", "viewer"])
async def test_qg17_only_in_scope_approver_can_activate_goal(qg, actor):
    goal = await qg.add_goal(status="pending")
    response = await qg.api.post(f"{goal_path(goal)}/approve", headers=getattr(qg, actor))
    readback = checked(await qg.api.get(goal_path(goal), headers=qg.manager))
    assert (response.status_code in DENIED, readback["status"]) == (True, "pending"), response.text


async def test_qg17_edit_permission_does_not_allow_writing_someone_elses_actual(qg):
    goal = await qg.add_goal(owner_id=qg.second_manager_id, actual_value="96%")
    response = await qg.api.post(f"{goal_path(goal)}/actual-value", headers=qg.engineer,
                                 json={"actual_value": "100%"})
    assert response.status_code in DENIED, response.text
    assert checked(await qg.api.get(goal_path(goal), headers=qg.manager))["actual_value"] == "96%"


@pytest.mark.parametrize("actor", ["other_line", "other_factory", "viewer"])
async def test_qg17_legacy_actual_value_write_honors_roles_and_scope(qg, actor):
    goal = await qg.add_goal(actual_value="96%")
    result = await qg.api.post(f"{goal_path(goal)}/actual-value", headers=getattr(qg, actor), json={"actual_value": "100%"})
    stored = checked(await qg.api.get(goal_path(goal), headers=qg.manager))
    assert (result.status_code in DENIED, stored["actual_value"]) == (True, "96%"), result.text


async def test_qg17_statistics_do_not_reveal_ungranted_lines_or_module(qg):
    root = await qg.add_goal(level=1)
    await qg.add_goal(parent_id=root.goal_id, actual_value="96%")
    await qg.add_goal(parent_id=root.goal_id, product_line_code=qg.other_line_code, actual_value="99%")
    read = checked(await qg.api.get(f"{GOALS}/stats", headers=qg.viewer))
    blocked = await qg.api.get(f"{GOALS}/stats", headers=qg.no_module)
    assert (read["achieved"], blocked.status_code in DENIED) == (0, True)


async def test_qg17_tenant_boundary_for_native_read_and_approval(qg_tenants):
    (owner, goal), (outsider, own_goal) = qg_tenants
    assert (await owner.api.get(goal_path(goal), headers=owner.viewer)).is_success
    assert (await outsider.api.get(goal_path(own_goal), headers=outsider.viewer)).is_success
    goal_path_in_other_tenant = goal_path(goal)
    assert (await outsider.api.get(goal_path_in_other_tenant, headers=outsider.manager)).status_code in DENIED
    denied = await outsider.api.post(f"{goal_path_in_other_tenant}/archive", headers=outsider.manager)
    assert denied.status_code in DENIED, denied.text
    assert checked(await owner.api.get(goal_path(goal), headers=owner.viewer))["status"] == "active"


async def test_qg17_view_of_aggregate_does_not_grant_source_detail(qg):
    goal = await qg.add_goal()
    inspections = await seed_iqc_result(qg)
    source_id = str(inspections[0].inspection_id)
    path = f"/api/iqc/inspections/{source_id}"
    assert (await qg.api.get(path, headers=qg.engineer)).is_success
    assert (await qg.api.get(path, headers=qg.viewer)).status_code in DENIED
    await calculate_and_confirm(qg, goal)
    result = checked(await qg.api.get(result_path(goal), headers=qg.viewer))
    assert (result["numerator"], result["denominator"]) == (48, 50)
    assert source_id not in str(result), "读汇总权限不能替代源记录权限"
