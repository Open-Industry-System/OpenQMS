"""WB-14–18 role and group aggregation gates on authenticated API requests.

The existing group routes are exercised for real. Product-line rows, compatible
rate metadata and factory-record drilldown describe proposed response extensions.
"""

from decimal import Decimal

import pytest
from sqlalchemy import delete, update

from app.core.permissions import Module, PermissionLevel
from app.models.factory import UserFactory
from app.models.product_line import ProductLine
from app.models.role import RolePermission, UserProductLine
from app.models.user import User
from tests.quality_goal_gates.test_measurement_contract import seed_iqc_result
from tests.quality_workbench_gates.test_metrics_contract import add_scar, checked, seed_scoped_metrics, window

pytestmark = pytest.mark.requires_db
DASHBOARD = "/api/group/dashboard"
COMPARISON = "/api/group/comparison"
DENIED = {403, 404}


def records_path(factory):
    return f"{DASHBOARD}/factories/{factory}/records"


def by_factory(payload):
    return {row["factory_id"]: row for row in payload["factories"]}


async def group(case, headers=None, **filters):
    return checked(await case.api.get(DASHBOARD, headers=headers or case.manager, params=window(**filters)))


@pytest.mark.parametrize("actor", ["viewer", "engineer", "outsider"])
async def test_wb14_ordinary_accounts_can_read_local_summary_but_cannot_read_group(wb, actor):
    headers = getattr(wb, actor)
    assert (await wb.api.get("/api/dashboard/summary", headers=headers)).is_success
    authorized = await wb.api.get(DASHBOARD, headers=wb.manager)
    assert authorized.is_success
    for path in (DASHBOARD, COMPARISON):
        response = await wb.api.get(path, headers=headers)
        assert response.status_code == 403, response.text


@pytest.mark.parametrize("actor", ["viewer", "engineer"])
async def test_wb14_group_permission_does_not_turn_an_operational_role_into_management(wb, actor):
    user = await wb.db.get(User, getattr(wb, f"{actor}_id"))
    await wb.db.execute(update(RolePermission).where(
        RolePermission.role_id == user.role_id, RolePermission.module == Module.GROUP,
    ).values(permission_level=PermissionLevel.VIEW))
    response = await wb.api.get(DASHBOARD, headers=getattr(wb, actor))
    assert response.status_code in DENIED, response.text


async def test_wb14_single_factory_manager_sees_only_its_factory_name(wb):
    await wb.add_capa()
    await wb.add_capa(factory_id=wb.other_factory_id)
    result = by_factory(await group(wb, wb.single_factory_manager))
    assert set(result) == {str(wb.factory_id)}
    assert result[str(wb.factory_id)]["open_capa_count"] == 1


async def test_wb15_native_manager_capa_total_excludes_the_ungranted_same_factory_line(wb):
    await seed_scoped_metrics(wb)
    manager = await group(wb)
    admin = await group(wb, wb.admin)
    local = str(wb.factory_id)
    remote = str(wb.other_factory_id)
    assert set(by_factory(manager)) == {local, remote}
    assert admin["totals"]["open_capa_count"] == 3
    assert (by_factory(manager)[local]["open_capa_count"], manager["totals"]["open_capa_count"]) == (1, 2)


async def test_wb15_native_group_scar_count_uses_only_formal_open_cases(wb):
    await add_scar(wb, status="pending_approval")
    await add_scar(wb, status="draft")
    await add_scar(wb, status="closed")
    local = by_factory(await group(wb))[str(wb.factory_id)]
    assert local["open_scars"] == 1


@pytest.mark.parametrize("actor,expected", [("manager", (2, 2, 2)), ("admin", (3, 3, 2))])
async def test_wb15_group_quality_totals_match_the_approved_three_line_matrix(wb, actor, expected):
    await seed_scoped_metrics(wb)
    result = await group(wb, getattr(wb, actor))
    total = result["totals"]
    assert tuple(total.get(name) for name in ("open_capa_count", "abnormal_iqc_count", "open_scars")) == expected
    local = by_factory(result)[str(wb.factory_id)]
    scope = {wb.line} if actor == "manager" else {wb.line, wb.other_line_code}
    assert set(local["product_line_codes"]) == scope


@pytest.mark.parametrize("scope", ["factory_without_line", "line_without_factory", "inactive_line"])
async def test_wb15_scope_requires_both_active_factory_and_line_grants(wb, scope):
    await wb.add_capa(factory_id=wb.other_factory_id)
    baseline = await group(wb)
    assert str(wb.other_factory_id) in by_factory(baseline)
    if scope == "factory_without_line":
        await wb.db.execute(delete(UserProductLine).where(
            UserProductLine.user_id == wb.manager_id, UserProductLine.product_line_code == wb.other_factory_line,
        ))
    elif scope == "line_without_factory":
        await wb.db.execute(delete(UserFactory).where(
            UserFactory.user_id == wb.manager_id, UserFactory.factory_id == wb.other_factory_id,
        ))
    else:
        await wb.db.execute(update(ProductLine).where(ProductLine.code == wb.other_factory_line).values(is_active=False))
    result = await group(wb)
    assert str(wb.other_factory_id) not in by_factory(result)
    assert result["totals"]["open_capa_count"] == 0


async def test_wb15_group_query_does_not_accept_ungranted_line_or_ignore_factory_selection(wb):
    await seed_scoped_metrics(wb)
    only_ningbo = await group(wb, factory_id=str(wb.other_factory_id), product_line=wb.other_factory_line)
    hidden = await wb.api.get(DASHBOARD, headers=wb.manager, params=window(
        factory_id=str(wb.factory_id), product_line=wb.other_line_code,
    ))
    assert set(by_factory(only_ningbo)) == {str(wb.other_factory_id)}
    if hidden.is_success:
        assert not by_factory(hidden.json())
    else:
        assert hidden.status_code in DENIED, hidden.text


async def test_wb16_comparison_reports_weighted_rate_or_explicit_unavailability(wb):
    await seed_iqc_result(wb, accepted=48, rejected=1, concession=1)
    await seed_iqc_result(wb, accepted=950, rejected=0, concession=0, line=wb.other_line_code)
    response = checked(await wb.api.get(COMPARISON, headers=wb.admin, params=window(
        factory_id=str(wb.factory_id), metric_names="iqc_first_pass_rate",
    )))
    key = "iqc_first_pass_rate"
    local = by_factory(response)[str(wb.factory_id)]
    rate = local["metrics"].get(key)
    assert isinstance(rate, dict), f"比率需要可复算数据或明确的不可用状态，当前返回 {rate!r}"
    if rate["status"] == "unavailable":
        assert rate["value"] is None and rate["reason"]
    else:
        assert rate["status"] == "known"
        assert (rate["numerator"], rate["denominator"]) == (998, 1000)
        assert Decimal(str(rate["value"])) == Decimal("99.8")


async def test_wb16_group_comparison_does_not_count_the_same_capa_twice(wb):
    await wb.add_capa()
    await wb.add_capa(factory_id=wb.other_factory_id)
    result = checked(await wb.api.get(COMPARISON, headers=wb.manager, params={"metric_names": "open_capa_count"}))
    rows = by_factory(result)
    assert set(rows) == {str(wb.factory_id), str(wb.other_factory_id)}
    assert [row["metrics"]["open_capa_count"] for row in rows.values()] == [1, 1]
    assert (await group(wb))["totals"]["open_capa_count"] == 2


async def test_wb17_group_drilldown_rows_match_aggregation_and_supply_real_source_links(wb):
    mine = await wb.add_capa()
    foreign = await wb.add_capa(product_line_code=wb.other_line_code)
    await wb.add_capa(factory_id=wb.other_factory_id)
    native = await wb.api.get(f"/api/capa/{mine.report_id}", headers=wb.manager)
    assert native.is_success, native.text
    response = checked(await wb.api.get(records_path(wb.factory_id), headers=wb.manager, params=window(metric="open_capa")))
    row, = response["items"]
    assert response["total"] == 1 and row["source_id"] == str(mine.report_id)
    assert row["product_line_code"] == wb.line and str(foreign.report_id) not in str(response)
    assert row["detail_url"] == f"/capa/{mine.report_id}"


@pytest.mark.parametrize("state", ["another_line", "no_source_module"])
async def test_wb17_source_detail_does_not_inherit_access_from_group(wb, state):
    target = await wb.add_capa(product_line_code=wb.other_line_code if state == "another_line" else wb.line)
    source = f"/api/capa/{target.report_id}"
    assert (await wb.api.get(source, headers=wb.admin)).is_success
    if state == "no_source_module":
        user = await wb.db.get(User, wb.manager_id)
        await wb.db.execute(delete(RolePermission).where(
            RolePermission.role_id == user.role_id, RolePermission.module == Module.CAPA,
        ))
    assert (await wb.api.get(source, headers=wb.manager)).status_code in DENIED


async def test_wb18_revoking_product_line_drops_old_counts_and_direct_source_access(wb):
    target = await wb.add_capa()
    await wb.add_capa(factory_id=wb.other_factory_id)
    path = f"/api/capa/{target.report_id}"
    old_session = wb.manager
    assert (await wb.api.get(path, headers=old_session)).is_success
    assert (await group(wb, old_session))["totals"]["open_capa_count"] == 2

    await wb.db.execute(delete(UserProductLine).where(
        UserProductLine.user_id == wb.manager_id, UserProductLine.product_line_code == wb.line,
    ))
    current = await group(wb, old_session)
    response = await wb.api.get(path, headers=old_session)
    assert (set(by_factory(current)), current["totals"]["open_capa_count"], response.status_code in DENIED) == (
        {str(wb.other_factory_id)}, 1, True,
    )


async def test_wb18_group_scopes_are_isolated_across_tenant_accounts(wb_tenants):
    first, second = wb_tenants
    assert (await group(first))["totals"]["open_capa_count"] == 1
    second_view = await group(second)
    assert str(first.factory_id) not in by_factory(second_view)
    assert second_view["totals"]["open_capa_count"] == 1
    wrong_tenant = first.manager | {"X-Tenant-ID": second.manager["X-Tenant-ID"]}
    response = await second.api.get(DASHBOARD, headers=wrong_tenant)
    assert response.status_code in DENIED, response.text
