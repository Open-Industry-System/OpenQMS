"""SPC-07, SPC-12 to SPC-14 control-limit, alarm, and response workflow gates."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import get_db
from app.core.permissions import Module, PermissionLevel
from app.core.security import create_access_token
from app.database import Base
from app.main import app
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.gauge import Gauge
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import ControlLimitSnapshot, SPCAlarm
from app.models.user import User
from app.services import spc_service
from app.services.version_service import create_cp_version, create_fmea_version

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

CHARTS = "/api/spc/inspection-characteristics"
ALARMS = "/api/spc/alarms"
PROCESS = "OP20 密封圈装配"
CHARACTERISTIC = "PC-20 导向套定位间隙"
BASELINE = (
    (0.044, 0.050, 0.056),
    (0.041, 0.050, 0.059),
    (0.047, 0.050, 0.053),
)
BASELINE_START = datetime(2026, 11, 25, 8, tzinfo=UTC)


@pytest.fixture
async def lifecycle_actors(db, default_factory):
    suffix = uuid4().hex[:8]
    line = ProductLine(code=f"PV42-{suffix}", name="泵阀线", factory_id=default_factory.id)
    db.add(line)
    await db.flush()
    actors = {}
    for role_key, name, permission in (
        ("viewer", "陈岚", PermissionLevel.VIEW),
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
    ):
        key = f"spc-life-{role_key}-{suffix}"
        role = RoleDefinition(role_key=key, name_zh=name, name_en=role_key)
        db.add(role)
        await db.flush()
        user = User(
            username=key,
            display_name=name,
            role_id=role.id,
            legacy_role="viewer",
            password_hash="unused",
            factory_id=line.factory_id,
        )
        db.add(user)
        db.add_all(
            [
                RolePermission(role_id=role.id, module=module, permission_level=permission)
                for module in (Module.SPC, Module.CAPA, Module.FMEA, Module.PLANNING)
            ]
        )
        await db.flush()
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
        actors[role_key] = user
    await db.flush()
    return line, actors


@pytest.fixture
async def lifecycle_request(db, lifecycle_actors, monkeypatch):
    line, actors = lifecycle_actors
    # Exercise real JWT, scope, permission checks, routes and services against the
    # test transaction. Keep each scenario's records isolated without global cleanup.
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def send(actor, method, path, **kwargs):
            token = create_access_token({"sub": str(actors[actor].user_id)})
            return await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token}", "X-Product-Line": line.code},
                **kwargs,
            )

        yield send


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def trial_chart(lifecycle_request, lifecycle_actors):
    line, _ = lifecycle_actors
    chart = ok(await lifecycle_request(
        "engineer",
        "POST",
        CHARTS,
        json={
            "product_line": line.code,
            "process_name": PROCESS,
            "characteristic_name": CHARACTERISTIC,
            "spec_lower": 0,
            "spec_upper": 0.100,
            "chart_type": "xbar_r",
            "subgroup_size": 3,
            "rules_config": {f"rule_{n}": n == 1 for n in range(1, 9)},
        },
    ))
    path = f"{CHARTS}/{chart['ic_id']}"
    for index, values in enumerate(BASELINE, start=1):
        await add_sample(lifecycle_request, path, index, values)
    return path, UUID(chart["ic_id"])


async def add_sample(request, path, index, values=(0.064, 0.065, 0.066)):
    return ok(await request(
        "engineer",
        "POST",
        f"{path}/samples",
        json={
            "batch_no": f"PV42-{index:02}",
            "sampled_at": (BASELINE_START + timedelta(hours=index - 1)).isoformat(),
            "values": values,
        },
    ))


async def get_snapshots(request, path):
    return ok(await request("viewer", "GET", f"{path}/snapshots"))


async def lock_as_manager(request, path):
    chart = ok(await request("manager", "POST", f"{path}/lock-limits", json={"locked": True}))
    assert chart["control_limits_locked"] is True
    active, = [snapshot for snapshot in await get_snapshots(request, path) if snapshot["is_active"]]
    return active


async def add_alarm(request, path, index):
    batch = await add_sample(request, path, index)
    alarms = ok(await request("viewer", "GET", f"{path}/alarms"))["items"]
    alarm, = [item for item in alarms if item["batch_id"] == batch["batch_id"] and item["rule_no"] == 1]
    return batch, alarm


async def audit_rows(db, record_id, action):
    rows = await db.scalars(
        select(AuditLog).where(AuditLog.record_id == UUID(str(record_id)), AuditLog.action == action)
    )
    return list(rows)


async def candidate_snapshot(db, ic_id, factory_id, *, version, center):
    candidate = ControlLimitSnapshot(
        ic_id=ic_id,
        factory_id=factory_id,
        cl=center,
        lcl=center - 0.010,
        ucl=center + 0.010,
        r_cl=0.010,
        r_lcl=0,
        r_ucl=0.026,
        version_no=version,
        is_active=False,
        is_locked=True,
    )
    db.add(candidate)
    await db.flush()
    return candidate


async def test_spc07_calculates_trial_limits_without_activating(trial_chart, lifecycle_request):
    path, _ = trial_chart
    chart = ok(await lifecycle_request("viewer", "GET", path))
    trial = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    assert chart["control_limits_locked"] is False
    assert trial["total_batches"] == 3
    assert trial["limits"]["cl"] == pytest.approx(0.050)
    assert not any(snapshot["is_active"] for snapshot in await get_snapshots(lifecycle_request, path))


@pytest.mark.parametrize("operation", ["lock", "activate", "generic-update"])
async def test_spc07_edit_permission_cannot_approve_limits(
    db, trial_chart, lifecycle_actors, lifecycle_request, operation,
):
    path, ic_id = trial_chart
    line, _ = lifecycle_actors
    candidate = await candidate_snapshot(db, ic_id, line.factory_id, version=1, center=0.050)
    if operation == "lock":
        response = await lifecycle_request("engineer", "POST", f"{path}/lock-limits", json={"locked": True})
    elif operation == "activate":
        response = await lifecycle_request(
            "engineer", "PATCH", f"{path}/snapshots/{candidate.snapshot_id}/activate",
            params={"change_reason": "量测方案已检查"},
        )
    else:
        response = await lifecycle_request("engineer", "PUT", path, json={"control_limits_locked": True})
    chart = ok(await lifecycle_request("viewer", "GET", path))
    snapshots = await get_snapshots(lifecycle_request, path)
    assert (response.status_code, chart["control_limits_locked"], [v["version_no"] for v in snapshots if v["is_active"]]) == (
        403, False, [],
    ), f"修改={response.text}；锁定={chart['control_limits_locked']}；版本={snapshots}"


@pytest.fixture
async def upstream_sources(db, trial_chart, lifecycle_actors):
    _, ic_id = trial_chart
    line, actors = lifecycle_actors
    manager = actors["manager"].user_id
    engineer = actors["engineer"].user_id
    gauge = Gauge(
        gauge_no=f"PV42-{line.code}",
        name="位移量仪 G-20",
        factory_id=line.factory_id,
        product_line_code=line.code,
        resolution=0.001,
        status="active",
        next_calibration_date=date.today() + timedelta(days=30),
        created_by=engineer,
    )
    fmea = FMEADocument(
        document_no=f"PFMEA-{line.code}",
        title="PV-42 密封圈装配 PFMEA",
        fmea_type="PFMEA",
        product_line_code=line.code,
        factory_id=line.factory_id,
        status="approved",
        approved_by=manager,
        approved_at=datetime.now(UTC),
        graph_data={
            "nodes": [
                {"id": "op20", "name": PROCESS, "type": "ProcessStep"},
                {"id": "gap", "name": "导向套定位间隙超限", "type": "FailureMode"},
                {"id": "op30", "name": "OP30 气密试验", "type": "ProcessStep"},
                {"id": "leak", "name": "气密试验压力不足", "type": "FailureMode"},
            ],
            "edges": [
                {"source": "op20", "target": "gap", "type": "HAS_FAILURE_MODE"},
                {"source": "op30", "target": "leak", "type": "HAS_FAILURE_MODE"},
            ],
        },
    )
    db.add_all([gauge, fmea])
    await db.flush()
    fmea_version = await create_fmea_version(db, fmea, "approve", "批准装配和气密工序", manager)
    plan = ControlPlan(
        document_no=f"CP-{line.code}",
        title="PV-42 生产控制计划",
        factory_id=line.factory_id,
        product_line_code=line.code,
        part_no="PV-42",
        part_name="泵体",
        drawing_rev="B",
        phase="production",
        org_factory="苏州工厂",
        fmea_ref_id=fmea.fmea_id,
        source_fmea_version_id=fmea_version.version_id,
        status="approved",
        approved_by=manager,
        approved_at=datetime.now(UTC),
        created_by=engineer,
        customer_requirements=[{
            "title": "PC-20 连续量测要求有效 MSA",
            "description": "位移量仪量测，使用本工序、本特性的已接受 GRR 后才可正式监控。",
        }],
    )
    item = ControlPlanItem(
        factory_id=line.factory_id,
        step_no="OP20",
        process_name=PROCESS,
        characteristic_no="PC-20",
        process_characteristic=CHARACTERISTIC,
        equipment="装配工装 T-20",
        specification_tolerance="≤ 0.10 mm",
        evaluation_method="位移量仪量测",
        sample_size="连续 3 件",
        sample_frequency="换班及换工装后",
        reaction_plan="停用工装，隔离受影响批次，复测后提交质量复核",
        source_fmea_node_id="op20",
        spc_chart_id=ic_id,
        gauge_id=gauge.gauge_id,
    )
    plan.items = [item]
    db.add(plan)
    await db.flush()
    cp_version = await create_cp_version(db, plan, "approve", "批准位移量仪方案", manager, fmea_version.version_id)
    return plan, item, cp_version, fmea_version


async def test_spc07_manager_cannot_approve_without_required_msa(
    trial_chart, upstream_sources, lifecycle_request,
):
    path, _ = trial_chart
    response = await lifecycle_request("manager", "POST", f"{path}/lock-limits", json={"locked": True})
    chart = ok(await lifecycle_request("viewer", "GET", path))
    trial = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    snapshots = await get_snapshots(lifecycle_request, path)
    assert response.status_code in {400, 409, 422}, response.text
    assert "MSA" in response.text.upper() or "GRR" in response.text.upper(), response.text
    assert chart["control_limits_locked"] is False
    assert trial["total_batches"] == 3
    assert not any(snapshot["is_active"] for snapshot in snapshots)


async def test_spc07_active_limits_are_frozen_when_an_outlier_arrives(trial_chart, lifecycle_request):
    path, _ = trial_chart
    v1 = await lock_as_manager(lifecycle_request, path)
    before = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    batch, alarm = await add_alarm(lifecycle_request, path, 4)
    after = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    assert [snapshot for snapshot in await get_snapshots(lifecycle_request, path) if snapshot["is_active"]] == [v1]
    assert after["limits"] == before["limits"]
    assert after["total_batches"] == before["total_batches"] + 1
    assert alarm["batch_id"] == batch["batch_id"]


async def test_spc07_switch_records_manager_and_reason_and_keeps_one_active_on_retry(
    db, trial_chart, lifecycle_actors, lifecycle_request,
):
    path, ic_id = trial_chart
    line, actors = lifecycle_actors
    v1 = await lock_as_manager(lifecycle_request, path)
    v2 = await candidate_snapshot(db, ic_id, line.factory_id, version=2, center=0.070)
    reason = "OP20 更换导向工装，复核批准新基线"
    activate_path = f"{path}/snapshots/{v2.snapshot_id}/activate"
    assert [v["snapshot_id"] for v in await get_snapshots(lifecycle_request, path) if v["is_active"]] == [v1["snapshot_id"]]
    for _ in range(2):
        result = ok(await lifecycle_request("manager", "PATCH", activate_path, params={"change_reason": reason}))
        assert result["snapshot_id"] == str(v2.snapshot_id)
        assert result["is_active"] is True
    snapshots = await get_snapshots(lifecycle_request, path)
    assert [(version["version_no"], version["is_active"]) for version in snapshots] == [(2, True), (1, False)]
    chart = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    assert chart["limits"]["cl"] == pytest.approx(0.070)
    audits = await audit_rows(db, v2.snapshot_id, "TRANSITION")
    assert any(
        audit.operated_by == actors["manager"].user_id
        and audit.operated_at is not None
        and audit.changed_fields.get("change_reason") == reason
        for audit in audits
    )


async def test_spc07_parallel_activations_leave_exactly_one_active_version(mig_db_url):
    # Concurrent sessions have their own connections and real commits. The
    # repository's migration fixture disposes of this dedicated database.
    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as setup:
            factory = Factory(code="SPC-RACE", name="苏州工厂泵阀线")
            role = RoleDefinition(role_key="spc-approver", name_zh="质量负责人", name_en="Approver")
            setup.add_all((factory, role))
            await setup.flush()
            manager = User(
                username="spc-approver",
                role_id=role.id,
                password_hash="unused",
                legacy_role="manager",
                factory_id=factory.id,
            )
            line = ProductLine(code="PV42-PARALLEL", name="泵阀线", factory_id=factory.id)
            setup.add_all((manager, line))
            await setup.flush()
            chart = await spc_service.create_inspection_characteristic(
                setup,
                manager.user_id,
                {
                    "product_line": line.code,
                    "process_name": PROCESS,
                    "characteristic_name": CHARACTERISTIC,
                    "spec_lower": 0,
                    "spec_upper": 0.100,
                    "chart_type": "xbar_r",
                    "subgroup_size": 3,
                },
                factory_id=factory.id,
            )
            v1 = await candidate_snapshot(setup, chart.ic_id, factory.id, version=1, center=0.050)
            v2 = await candidate_snapshot(setup, chart.ic_id, factory.id, version=2, center=0.055)
            await setup.commit()

        async def activate_in_own_transaction(snapshot_id):
            async with sessions() as request_db:
                snapshot = await spc_service.activate_snapshot(
                    request_db, manager.user_id, chart.ic_id, snapshot_id, "质量复核确认",
                )
                assert snapshot.snapshot_id == snapshot_id

        await asyncio.gather(
            activate_in_own_transaction(v1.snapshot_id),
            activate_in_own_transaction(v2.snapshot_id),
        )
        async with sessions() as reader:
            versions = await spc_service.list_snapshots(reader, chart.ic_id)
        assert {version.snapshot_id for version in versions} == {v1.snapshot_id, v2.snapshot_id}
        assert sum(version.is_active for version in versions) == 1
    finally:
        await engine.dispose()


async def test_spc07_alarm_keeps_triggering_limit_version_after_switch(
    db, trial_chart, lifecycle_actors, lifecycle_request,
):
    path, ic_id = trial_chart
    line, _ = lifecycle_actors
    v1 = await lock_as_manager(lifecycle_request, path)
    batch, alarm = await add_alarm(lifecycle_request, path, 4)
    v2 = await candidate_snapshot(db, ic_id, line.factory_id, version=2, center=0.065)
    ok(await lifecycle_request(
        "manager", "PATCH", f"{path}/snapshots/{v2.snapshot_id}/activate",
        params={"change_reason": "新工装确认"},
    ))
    alarms = ok(await lifecycle_request("viewer", "GET", f"{path}/alarms"))["items"]
    reopened, = [item for item in alarms if item["alarm_id"] == alarm["alarm_id"]]
    assert reopened["batch_id"] == batch["batch_id"]
    assert reopened["rule_no"] == 1
    assert reopened.get("control_limit_snapshot_id") == v1["snapshot_id"], reopened


@pytest.fixture
async def open_alarm(trial_chart, lifecycle_request):
    path, _ = trial_chart
    await lock_as_manager(lifecycle_request, path)
    return await add_alarm(lifecycle_request, path, 4)


async def test_spc12_acknowledgment_records_owner_without_closing_alarm(
    db, trial_chart, open_alarm, lifecycle_actors, lifecycle_request,
):
    path, _ = trial_chart
    _, actors = lifecycle_actors
    batch, alarm = open_alarm
    alarm_path = f"{ALARMS}/{alarm['alarm_id']}/acknowledge"
    assert alarm["status"] == "open"
    assert (await lifecycle_request("viewer", "POST", alarm_path)).status_code == 403
    result = ok(await lifecycle_request("engineer", "POST", alarm_path))
    assert result["status"] == "acknowledged"
    assert result["acknowledged_by_id"] == str(actors["engineer"].user_id)
    assert result["acknowledged_at"] is not None
    assert result.get("closed_at") is None
    assert result["batch_id"] == batch["batch_id"]
    reopened, = ok(await lifecycle_request("viewer", "GET", f"{path}/alarms"))["items"]
    assert reopened == result
    audits = await audit_rows(db, alarm["alarm_id"], "UPDATE")
    assert [audit.operated_by for audit in audits] == [actors["engineer"].user_id]
    assert audits[0].changed_fields["status"] == {"before": "open", "after": "acknowledged"}


async def test_spc12_recurring_outlier_keeps_link_to_previous_reaction(
    db, trial_chart, open_alarm, lifecycle_request,
):
    path, _ = trial_chart
    _, prior = open_alarm
    closed = await db.get(SPCAlarm, UUID(prior["alarm_id"]))
    # A completed incident from historical data is the precondition. SPC currently
    # has an acknowledgment operation, but no public operation to close an alarm.
    closed.status = "closed"
    await db.flush()
    sample, recurring = await add_alarm(lifecycle_request, path, 5)
    assert recurring["status"] == "open"
    assert recurring["alarm_id"] != prior["alarm_id"]
    assert recurring["batch_id"] == sample["batch_id"]
    alarms = ok(await lifecycle_request("viewer", "GET", f"{path}/alarms"))["items"]
    assert next(item for item in alarms if item["alarm_id"] == prior["alarm_id"])["status"] == "closed"
    assert recurring.get("previous_alarm_id") == prior["alarm_id"], recurring


async def test_spc13_control_plan_match_needs_human_confirmation_and_records_signer(
    db, open_alarm, upstream_sources, lifecycle_actors, lifecycle_request,
):
    _, alarm = open_alarm
    plan, _, _, fmea_version = upstream_sources
    _, actors = lifecycle_actors
    alarm_path = f"{ALARMS}/{alarm['alarm_id']}"
    request = {"fmea_id": str(plan.fmea_ref_id), "node_id": "gap"}
    suggestions = ok(await lifecycle_request("viewer", "GET", f"{alarm_path}/fmea-recommendations", params={"force": "true"}))
    assert suggestions["has_confirmed"] is False
    candidate = suggestions["recommendations"][0]
    assert (candidate["match_source"], candidate["fmea_id"], candidate["node_id"]) == (
        "control_plan", request["fmea_id"], request["node_id"],
    )
    assert (await lifecycle_request("viewer", "POST", f"{alarm_path}/confirm-fmea", json=request)).status_code == 403
    assert ok(await lifecycle_request("engineer", "POST", f"{alarm_path}/confirm-fmea", json=request))["success"] is True
    confirmed = ok(await lifecycle_request("viewer", "GET", f"{alarm_path}/fmea-recommendations"))
    assert confirmed["has_confirmed"] is True
    assert (confirmed["confirmed_fmea_id"], confirmed["confirmed_fmea_node_id"]) == (request["fmea_id"], request["node_id"])
    audits = await audit_rows(db, alarm["alarm_id"], "UPDATE")
    confirmation, = [log for log in audits if log.changed_fields.get("confirmed_fmea_node_id") == "gap"]
    assert confirmation.operated_by == actors["engineer"].user_id
    assert confirmed.get("confirmed_fmea_version_id") == str(fmea_version.version_id), confirmed


async def test_spc13_cannot_confirm_mode_from_unrelated_operation(
    db, open_alarm, upstream_sources, lifecycle_request,
):
    _, alarm = open_alarm
    plan, _, _, _ = upstream_sources
    alarm_path = f"{ALARMS}/{alarm['alarm_id']}"
    existing = await audit_rows(db, alarm["alarm_id"], "UPDATE")
    response = await lifecycle_request(
        "engineer", "POST", f"{alarm_path}/confirm-fmea",
        json={"fmea_id": str(plan.fmea_ref_id), "node_id": "leak"},
    )
    confirmation = ok(await lifecycle_request("viewer", "GET", f"{alarm_path}/fmea-recommendations"))
    assert (response.status_code in {400, 409, 422}, confirmation["has_confirmed"], len(await audit_rows(db, alarm["alarm_id"], "UPDATE"))) == (
        True, False, len(existing),
    ), f"确认请求={response.text}；保存结果={confirmation}"


async def test_spc13_escalation_creates_one_capa_and_reuses_it_on_retry(
    db, trial_chart, open_alarm, upstream_sources, lifecycle_actors, lifecycle_request,
):
    path, _ = trial_chart
    line, actors = lifecycle_actors
    _, alarm = open_alarm
    plan, _, _, _ = upstream_sources
    alarm_path = f"{ALARMS}/{alarm['alarm_id']}"
    request = {"fmea_id": str(plan.fmea_ref_id), "node_id": "gap"}
    ok(await lifecycle_request("engineer", "POST", f"{alarm_path}/confirm-fmea", json=request))
    assert (await lifecycle_request("viewer", "POST", f"{alarm_path}/create-capa")).status_code == 403
    first = ok(await lifecycle_request("manager", "POST", f"{alarm_path}/create-capa"))
    capa = await db.get(CAPAEightD, UUID(first["capa_id"]))
    assert (capa.status, capa.product_line_code, capa.factory_id) == ("D1_TEAM", line.code, line.factory_id)
    assert (capa.fmea_ref_id, capa.fmea_node_id, capa.created_by) == (plan.fmea_ref_id, "gap", actors["manager"].user_id)
    retry = await lifecycle_request("manager", "POST", f"{alarm_path}/create-capa")
    stored_capas = await db.scalars(select(CAPAEightD.report_id).where(CAPAEightD.product_line_code == line.code))
    assert [str(report_id) for report_id in stored_capas] == [first["capa_id"]]
    linked, = ok(await lifecycle_request("viewer", "GET", f"{path}/alarms"))["items"]
    assert linked["linked_capa_id"] == first["capa_id"]
    audit, = await audit_rows(db, first["capa_id"], "CREATE")
    assert audit.operated_by == actors["manager"].user_id
    assert audit.changed_fields["alarm_id"] == alarm["alarm_id"]
    assert ok(retry)["capa_id"] == first["capa_id"]


async def test_spc13_escalation_carries_sample_rule_and_limit_context(
    db, trial_chart, open_alarm, lifecycle_request,
):
    path, ic_id = trial_chart
    batch, alarm = open_alarm
    v1, = await get_snapshots(lifecycle_request, path)
    result = ok(await lifecycle_request("manager", "POST", f"{ALARMS}/{alarm['alarm_id']}/create-capa"))
    report = ok(await lifecycle_request("manager", "GET", f"/api/capa/{result['capa_id']}"))
    audit, = await audit_rows(db, result["capa_id"], "CREATE")
    assert report["status"] == "D1_TEAM"
    assert audit.changed_fields["alarm_id"] == alarm["alarm_id"]
    # Existing CAPA detail and audit are both durable records of the escalation.
    context = report.get("spc_source") or audit.changed_fields.get("spc_source") or {}
    expected = {
        "ic_id": str(ic_id),
        "batch_id": batch["batch_id"],
        "batch_no": batch["batch_no"],
        "rule_no": 1,
        "control_limit_snapshot_id": v1["snapshot_id"],
    }
    assert {key: context.get(key) for key in expected} == expected
    assert datetime.fromisoformat(context["sampled_at"]) == datetime.fromisoformat(batch["sampled_at"])


async def test_spc14_published_equipment_change_retains_prior_baseline_and_source_version(
    db, open_alarm, trial_chart, upstream_sources, lifecycle_actors, lifecycle_request,
):
    path, _ = trial_chart
    batch, _ = open_alarm
    plan, item, v1_plan, fmea_version = upstream_sources
    _, actors = lifecycle_actors
    v1_limit, = await get_snapshots(lifecycle_request, path)
    reason = "定位工装 T-20 换成 T-21，评估换装后的装配过程"
    item.equipment = "装配工装 T-21"
    item.evaluation_method = "新位移传感器量测"
    await db.flush()
    v2_plan = await create_cp_version(
        db, plan, "approve", reason, actors["manager"].user_id, fmea_version.version_id,
    )
    old_plan, new_plan = [
        ok(await lifecycle_request("viewer", "GET", f"/api/control-plans/{plan.cp_id}/versions/{version.major_no}/0"))
        for version in (v1_plan, v2_plan)
    ]
    assert old_plan["items_snapshot"][0]["equipment"] == "装配工装 T-20"
    assert old_plan["items_snapshot"][0]["evaluation_method"] == "位移量仪量测"
    assert new_plan["items_snapshot"][0]["equipment"] == "装配工装 T-21"
    assert new_plan["items_snapshot"][0]["evaluation_method"] == "新位移传感器量测"
    assert new_plan["change_summary"] == reason
    historical, = [
        snapshot for snapshot in await get_snapshots(lifecycle_request, path)
        if snapshot["snapshot_id"] == v1_limit["snapshot_id"]
    ]
    assert historical["is_active"] is True
    assert (historical["ucl"], historical["lcl"]) == (v1_limit["ucl"], v1_limit["lcl"])
    chart = ok(await lifecycle_request("viewer", "GET", f"{path}/chart-data"))
    assert any(point["batch_no"] == batch["batch_no"] for point in chart["data_points"])
    assert historical.get("control_plan_version_id") == str(v1_plan.version_id), (
        "新版设备和量测方案发布后，旧控制限仍需标明原控制计划版本。"
    )
