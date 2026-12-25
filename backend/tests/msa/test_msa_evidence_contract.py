"""MSA-12/14: accepting a study and using it as production evidence."""

import json
from datetime import date, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.permissions import PermissionLevel
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.control_plan_version import ControlPlanVersion
from app.models.factory import Factory, UserFactory
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrMeasurement, GrrResult, GrrStudy
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import InspectionCharacteristic
from app.models.special_characteristic import SpecialCharacteristic
from app.models.user import User
from app.services.version_service import create_cp_version
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

GAP = "导向套定位间隙"
WRONG_FEATURE = "密封圈外径"
PROCESS = "密封圈装配"
REJECTION = {400, 403, 404, 409, 422}


def ok(response, statuses=(200,)):
    assert response.status_code in statuses, response.text
    return response.json()


@pytest.fixture
async def lines(db):
    factories = [Factory(code=f"MF-{uuid4().hex[:8]}", name=name) for name in ("苏州工厂", "其他工厂")]
    db.add_all(factories)
    await db.flush()
    lines = [
        ProductLine(code=f"ML-{uuid4().hex[:8]}", name=name, factory_id=factory.id)
        for factory, name in (
            (factories[0], "泵阀线"),
            (factories[0], "同厂其他线"),
            (factories[1], "跨厂泵阀线"),
        )
    ]
    db.add_all(lines)
    await db.flush()
    return lines


@pytest.fixture
async def actors(db, lines):
    actors = {}
    for label, permission in (
        ("engineer", PermissionLevel.EDIT),
        ("manager", PermissionLevel.APPROVE),
        ("viewer", PermissionLevel.VIEW),
    ):
        key = f"msa-{label}-{uuid4().hex[:7]}"
        role = RoleDefinition(role_key=key, name_zh=label, name_en=label)
        db.add(role)
        await db.flush()
        db.add_all(
            RolePermission(role_id=role.id, module=module, permission_level=permission)
            for module in ("msa", "planning", "spc", "special_characteristic")
        )
        actor = User(
            username=key,
            password_hash="unused",
            role_id=role.id,
            legacy_role="viewer",
            factory_id=lines[0].factory_id,
        )
        db.add(actor)
        await db.flush()
        await seed_employee_session(db, actor)
        db.add_all(
            [
                UserFactory(user_id=actor.user_id, factory_id=lines[0].factory_id),
                UserProductLine(user_id=actor.user_id, product_line_code=lines[0].code),
            ]
        )
        actors[label] = actor
    await db.flush()
    return actors


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:

        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(method, f"/api{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


@pytest.fixture
async def make_gauge(db, lines, actors):
    async def create(*, calibrated=True):
        gauge = Gauge(
            gauge_no=f"PG-{uuid4().hex[:8]}",
            name="OP20 位移量仪",
            model="PV42-G-01",
            resolution=0.0001,
            measuring_range="0–0.2 mm",
            next_calibration_date=date.today() + timedelta(days=30),
            product_line_code=lines[0].code,
            factory_id=lines[0].factory_id,
            status="active",
            created_by=actors["engineer"].user_id,
        )
        db.add(gauge)
        await db.flush()
        if not calibrated:
            return gauge
        db.add(
            GaugeCalibration(
                gauge_id=gauge.gauge_id,
                factory_id=gauge.factory_id,
                calibration_date=date.today() - timedelta(days=10),
                result="pass",
                certificate_no="PV42-CAL-01",
                calibrated_by="周敏",
                next_calibration_date=gauge.next_calibration_date,
            )
        )
        await db.flush()
        return gauge

    return create


@pytest.fixture
async def make_chart(db, lines, actors):
    async def create(line=0, characteristic=GAP):
        chart = InspectionCharacteristic(
            ic_code=f"PV42-{uuid4().hex[:8]}",
            process_name=PROCESS,
            characteristic_name=characteristic,
            spec_lower=0,
            spec_upper=0.1,
            chart_type="imr",
            subgroup_size=1,
            product_line=lines[line].code,
            factory_id=lines[line].factory_id,
            created_by_id=actors["engineer"].user_id,
        )
        db.add(chart)
        await db.flush()
        return chart

    return create


@pytest.fixture
async def make_study(db, actors, lines, make_gauge):
    async def create(*, gauge=None, chart=None, pct=6, conclusion="可接受", accepted=False, result=True, **metadata):
        gauge = gauge or await make_gauge()
        study = GrrStudy(
            study_no=f"GRR-PV42-{uuid4().hex[:8]}",
            title="PV-42 OP20 定位间隙测量",
            characteristic_name=metadata.get("characteristic_name", GAP),
            spc_characteristic_id=chart.ic_id if chart else None,
            gauge_id=gauge.gauge_id,
            unit=metadata.get("unit", "mm"),
            method="average_range",
            product_line_code=lines[0].code,
            factory_id=lines[0].factory_id,
            created_by=actors["engineer"].user_id,
            status="completed" if accepted else "ongoing",
            accepted_by=actors["manager"].user_id if accepted else None,
            tolerance_lower=0,
            tolerance_upper=0.10,
            appraiser_count=3,
            part_count=10,
            trial_count=3,
        )
        db.add(study)
        await db.flush()
        # Test review preconditions with a stored, known result. Numeric
        # acceptance and the five engines are exercised in MSA-04 through 11.
        if result:
            db.add(
                GrrResult(
                    study_id=study.study_id,
                    factory_id=study.factory_id,
                    ev=pct * 0.001,
                    av=0.0,
                    grr=pct * 0.001,
                    pv=0.077,
                    tv=0.08,
                    ndc=18 if pct == 6 else 5,
                    grr_percent_tol=pct,
                    grr_percent_tv=pct * 1.25,
                    ev_percent=pct * 1.25,
                    av_percent=0.0,
                    pv_percent=96.25,
                    conclusion=conclusion,
                )
            )
        db.add_all(
            GrrMeasurement(
                study_id=study.study_id,
                factory_id=study.factory_id,
                appraiser_name=appraiser,
                part_no=f"PV42-{part:02d}",
                trial_no=trial,
                value=round(0.012 + part * 0.006 + trial * 0.0001, 4),
            )
            for appraiser in ("林艳", "周宁", "陈燕")
            for part in range(1, 11)
            for trial in range(1, 4)
        )
        await db.flush()
        return study

    return create


def study_path(study):
    return f"/msa/grr/{study.study_id}"


async def study_state(request_as, study):
    return ok(await request_as("viewer", "GET", study_path(study)))


async def audit_records(db, entity_id):
    return list(await db.scalars(select(AuditLog).where(AuditLog.record_id == entity_id)))


@pytest.mark.parametrize(
    ("actor", "expected"),
    [("viewer", 403), ("engineer", 403)],
)
async def test_msa12_formal_acceptance_requires_approval_role(db, request_as, make_study, actor, expected):
    study = await make_study()
    response = await request_as(actor, "POST", study_path(study) + "/complete", params={"accepted": True})
    current = await study_state(request_as, study)
    assert (
        response.status_code,
        current["status"],
        current["accepted_by"],
        len(await audit_records(db, study.study_id)),
    ) == (expected, "ongoing", None, 0)


async def test_msa12_manager_accepts_computed_study_and_leaves_audit(db, request_as, make_study, actors):
    study = await make_study()
    response = await request_as("manager", "POST", study_path(study) + "/complete", params={"accepted": True})
    assert ok(response)["status"] == "completed"
    persisted = await study_state(request_as, study)
    assert persisted["accepted_by"] == str(actors["manager"].user_id)
    assert [(a.action, a.operated_by) for a in await audit_records(db, study.study_id)] == [
        ("TRANSITION", actors["manager"].user_id)
    ]


@pytest.mark.parametrize(
    ("pct", "conclusion", "hint"),
    [
        (18, "条件接受", ("范围", "限制", "复评", "condition", "scope")),
        (38, "不可接受", ("不可接受", "不合格", "unacceptable")),
    ],
    ids=["missing-conditional-acceptance-details", "failed-result"],
)
async def test_msa12_blocks_unjustified_acceptance(db, request_as, make_study, pct, conclusion, hint):
    study = await make_study(pct=pct, conclusion=conclusion)
    response = await request_as("manager", "POST", study_path(study) + "/complete", params={"accepted": True})
    state = await study_state(request_as, study)
    assert (response.status_code in REJECTION, state["status"], state["accepted_by"]) == (True, "ongoing", None), (
        response.text
    )
    assert any(text in response.text.casefold() for text in hint)
    assert not await audit_records(db, study.study_id)


async def test_msa12_cannot_complete_before_calculation(db, request_as, make_study):
    study = await make_study(result=False)
    response = await request_as("manager", "POST", study_path(study) + "/complete", params={"accepted": True})
    state = await study_state(request_as, study)
    assert response.status_code in REJECTION and state["status"] == "ongoing"
    assert state["accepted_by"] is None and not await audit_records(db, study.study_id)


async def test_msa12_nonaccepted_study_can_be_closed_with_its_result(request_as, make_study):
    study = await make_study(pct=38, conclusion="不可接受")
    path = study_path(study)
    before = ok(await request_as("viewer", "GET", path + "/result"))
    response = await request_as("manager", "POST", path + "/complete", params={"accepted": False})
    assert (ok(response)["status"], response.json()["accepted_by"]) == ("completed", None)
    assert ok(await request_as("viewer", "GET", path + "/result")) == before


async def test_msa12_bias_review_preserves_signed_result_and_calibration_on_export(db, request_as, lines, make_gauge, actors):
    gauge = await make_gauge()
    study = ok(await request_as("engineer", "POST", "/msa/bias", json={
        "title": "OP20 定位间隙偏倚研究", "characteristic_name": "PC-20 定位间隙",
        "reference_value": 0.05, "unit": "mm", "gauge_id": str(gauge.gauge_id),
        "sample_size": 5, "product_line_code": lines[0].code,
    }))
    path = f"/msa/bias/{study['study_id']}"
    measurements = {"measurements": [
        {"sequence_no": order, "value": value}
        for order, value in enumerate([0.049, 0.0495, 0.05, 0.0505, 0.051], 1)
    ]}
    ok(await request_as("engineer", "POST", path + "/measurements", json=measurements))
    result = ok(await request_as("engineer", "POST", path + "/compute"))
    assert result["conclusion"] == "可接受"
    assert (await request_as("manager", "POST", path + "/complete", params={"accepted": False})).status_code in REJECTION
    assert ok(await request_as("engineer", "POST", path + "/submit"))["status"] == "review"
    assert (await request_as("engineer", "POST", path + "/complete")).status_code == 403
    assert (await request_as("engineer", "POST", path + "/measurements", json=measurements)).status_code in REJECTION
    assert (await request_as("manager", "POST", path + "/complete")).status_code in REJECTION
    reviewed = ok(await request_as("manager", "POST", path + "/complete", json={"reference_record": "PV42-REF-5"}))
    assert (reviewed["status"], reviewed["accepted_by"]) == ("completed", str(actors["manager"].user_id))
    assert (await request_as("manager", "POST", path + "/compute")).status_code in REJECTION
    assert ok(await request_as("viewer", "GET", path + "/result")) == result

    db.add(GaugeCalibration(
        gauge_id=gauge.gauge_id, factory_id=gauge.factory_id, result="pass",
        calibration_date=date.today(), certificate_no="PV42-CAL-LATER",
    ))
    await db.flush()
    downloaded = await request_as("viewer", "GET", path + "/report")
    assert downloaded.status_code == 200 and "attachment" in downloaded.headers["content-disposition"]
    assert all(value in downloaded.text for value in (
        study["study_no"], "已确认", "PV42-REF-5", "PV42-CAL-01", "BIAS-R1", actors["manager"].username,
    ))
    assert "PV42-CAL-LATER" not in downloaded.text


@pytest.mark.parametrize(
    ("method", "suffix", "kwargs"),
    [
        ("PUT", "", {"json": {"unit": "cm", "characteristic_name": WRONG_FEATURE}}),
        ("POST", "/measurements", None),
        ("POST", "/compute", {}),
        ("POST", "/complete", {"params": {"accepted": False}}),
        ("DELETE", "", {}),
    ],
    ids=["study-context", "source-data", "replace-result", "recomplete", "delete-history"],
)
async def test_msa12_formal_evidence_remains_frozen(db, request_as, make_study, method, suffix, kwargs):
    study = await make_study(accepted=True)
    path = study_path(study)
    evidence_id = study.study_id
    paths = [path, path + "/measurements", path + "/result"]
    before = [ok(await request_as("viewer", "GET", target)) for target in paths]
    if kwargs is None:
        measurements = [
            {key: row[key] for key in ("appraiser_name", "part_no", "trial_no", "value")} for row in before[1]
        ]
        measurements[0]["value"] += 0.001
        kwargs = {"json": {"measurements": measurements}}
    response = await request_as("manager", method, path + suffix, **kwargs)
    after = [await request_as("viewer", "GET", target) for target in paths]
    assert response.status_code in REJECTION, (
        f"{method} {suffix or 'study'} returned {response.status_code}, "
        f"subsequent evidence reads returned {[r.status_code for r in after]}"
    )
    assert [ok(item) for item in after] == before
    assert not await audit_records(db, evidence_id)


@pytest.mark.parametrize(
    ("chart_line", "name"),
    [(0, WRONG_FEATURE), (1, GAP), (2, GAP)],
    ids=["wrong-characteristic", "other-line", "other-factory"],
)
async def test_msa14_association_rejects_wrong_spc_context(request_as, make_study, make_chart, chart_line, name):
    compatible_chart = await make_chart()
    evidence = await make_study(chart=compatible_chart)
    wrong_chart = await make_chart(line=chart_line, characteristic=name)
    path = study_path(evidence)
    assert (await study_state(request_as, evidence))["spc_characteristic_id"] == str(compatible_chart.ic_id)
    response = await request_as("engineer", "PUT", path, json={"spc_characteristic_id": str(wrong_chart.ic_id)})
    after = await study_state(request_as, evidence)
    assert (response.status_code in REJECTION, after["spc_characteristic_id"]) == (True, str(compatible_chart.ic_id)), (
        response.text
    )


async def test_msa14_matching_spc_link_is_readable(request_as, make_study, make_chart):
    chart = await make_chart()
    evidence = await make_study()
    path = study_path(evidence)
    response = await request_as("engineer", "PUT", path, json={"spc_characteristic_id": str(chart.ic_id)})
    assert ok(response)["spc_characteristic_id"] == str(chart.ic_id)
    persisted = await study_state(request_as, evidence)
    assert (persisted["spc_characteristic_id"], persisted["characteristic_name"], persisted["unit"]) == (
        str(chart.ic_id),
        GAP,
        "mm",
    )


@pytest.fixture
async def required_plan(db, actors, lines, make_gauge, make_chart):
    async def create(gauge=None, chart=None):
        gauge = gauge or await make_gauge()
        chart = chart or await make_chart()
        line = lines[0]
        plan = ControlPlan(
            document_no=f"CP-PV42-{uuid4().hex[:8]}",
            title="PV-42 泵体装配",
            part_no="PV-42",
            part_name="泵体",
            drawing_rev="B",
            core_group="工艺和质量",
            phase="production",
            org_factory="苏州工厂",
            factory_id=line.factory_id,
            product_line_code=line.code,
            created_by=actors["engineer"].user_id,
            status="review",
            customer_requirements=[
                {
                    "title": "PV42-MSA-B / PC-20 量测证据",
                    "description": "批准前必须核对 OP20 PC-20 位移量仪的正式 MSA 研究，单位 mm。",
                    "source": "manual",
                }
            ],
        )
        item = ControlPlanItem(
            factory_id=line.factory_id,
            step_no="OP20",
            process_name=PROCESS,
            characteristic_no="PC-20",
            process_characteristic=GAP,
            special_class="SC",
            specification_tolerance="≤ 0.10 mm",
            evaluation_method="位移量仪",
            sample_size="1 次",
            sample_frequency="换班及换工装",
            control_method="记录间隙实际值",
            reaction_plan="超限停用工装，隔离相关零件，通知设备和质量复核。",
            gauge_id=gauge.gauge_id,
            spc_chart_id=chart.ic_id,
        )
        plan.items = [item]
        db.add(plan)
        await db.flush()
        return plan, item, gauge, chart

    return create


async def add_trace(db, plan, item, study=None):
    trace = SpecialCharacteristic(
        sc_code=f"SC-PV42-{uuid4().hex[:8]}",
        sc_name=GAP,
        sc_type="SC",
        sc_category="process",
        source_type="PFMEA",
        source_node_id="machine-function",
        cp_item_id=item.item_id,
        msa_study_id=study.study_id if study else None,
        msa_status="PASS" if study and study.accepted_by else "PENDING",
        product_line_code=plan.product_line_code,
        factory_id=plan.factory_id,
    )
    db.add(trace)
    await db.flush()
    return trace


@pytest.mark.parametrize(
    "evidence",
    ["no-study", "unconfirmed", "wrong-characteristic", "wrong-unit", "wrong-gauge"],
)
async def test_msa14_required_control_item_blocks_invalid_msa_evidence(
    db, request_as, required_plan, make_study, evidence
):
    plan, item, gauge, chart = await required_plan()
    plan_id = plan.cp_id
    study = None
    if evidence != "no-study":
        study = await make_study(
            gauge=gauge if evidence != "wrong-gauge" else None,
            chart=chart,
            accepted=evidence != "unconfirmed",
            unit="cm" if evidence == "wrong-unit" else "mm",
            characteristic_name=WRONG_FEATURE if evidence == "wrong-characteristic" else GAP,
        )
    await add_trace(db, plan, item, study)

    response = await request_as("manager", "POST", f"/control-plans/{plan_id}/approve")
    await db.refresh(plan)
    issued = list(await db.scalars(select(ControlPlanVersion).where(ControlPlanVersion.cp_id == plan_id)))
    events = [a.action for a in await audit_records(db, plan_id)]
    assert (response.status_code in REJECTION, plan.status, len(issued), "APPROVE" in events) == (
        True,
        "review",
        0,
        False,
    ), f"HTTP {response.status_code}, plan status {plan.status}: {response.text}"
    assert any(hint in response.text.casefold() for hint in ("msa", "研究", "测量系统", "量测"))
    assert any(hint in response.text for hint in ("PC-20", "OP20", str(item.item_id)))


async def test_msa14_plan_cannot_adopt_study_after_its_gauge_expires(db, request_as, required_plan, make_study):
    plan, item, gauge, chart = await required_plan()
    plan_id = plan.cp_id
    study = await make_study(gauge=gauge, chart=chart, accepted=True)
    await add_trace(db, plan, item, study)
    gauge.next_calibration_date = date.today() - timedelta(days=1)
    await db.flush()

    response = await request_as("manager", "POST", f"/control-plans/{plan_id}/approve")
    assert response.status_code in REJECTION and "校准已过期" in response.text, response.text
    await db.refresh(plan)
    assert plan.status == "review" and plan.approved_by is None
    assert not await audit_records(db, plan_id)
    assert (await study_state(request_as, study))["status"] == "completed"


@pytest.mark.parametrize("declared", [True, False], ids=["declared-study", "matching-study"])
async def test_msa14_approval_saves_the_accepted_study_and_result_in_the_published_version(
    db, request_as, required_plan, make_study, declared,
):
    plan, item, gauge, chart = await required_plan()
    correct = await make_study(gauge=gauge, chart=chart, accepted=True)
    await make_study(gauge=gauge, chart=chart, accepted=True, unit="cm")
    await add_trace(db, plan, item, correct if declared else None)
    result_id = await db.scalar(select(GrrResult.result_id).where(GrrResult.study_id == correct.study_id))
    path = f"/control-plans/{plan.cp_id}"

    assert ok(await request_as("manager", "POST", path + "/approve"))["status"] == "approved"

    version = ok(await request_as("viewer", "GET", path + "/versions/1/0"))
    snapshot = version["items_snapshot"][0]
    assert (snapshot["msa_study_id"], snapshot["msa_result_id"]) == (str(correct.study_id), str(result_id))


async def test_msa14_recalibration_does_not_restore_an_accepted_study_after_a_calibration_failure(
    db, request_as, required_plan, make_study,
):
    plan, item, gauge, chart = await required_plan()
    study = await make_study(gauge=gauge, chart=chart, accepted=True)
    study.study_date = date.today() - timedelta(days=6)
    await add_trace(db, plan, item, study)
    for days_ago, result in ((4, "fail"), (2, "pass")):
        db.add(GaugeCalibration(
            gauge_id=gauge.gauge_id, factory_id=gauge.factory_id,
            calibration_date=date.today() - timedelta(days=days_ago), result=result,
            certificate_no=f"PV42-RECAL-{days_ago}",
        ))
    await db.flush()

    response = await request_as("manager", "POST", f"/control-plans/{plan.cp_id}/approve")
    assert response.status_code in REJECTION and "PC-20" in response.text, response.text
    await db.refresh(plan)
    assert plan.status == "review"
    assert (await study_state(request_as, study))["status"] == "completed"


async def test_msa14_matching_evidence_can_be_read_from_special_characteristic(
    db, request_as, required_plan, make_study
):
    plan, item, gauge, chart = await required_plan()
    study = await make_study(gauge=gauge, chart=chart, accepted=True)
    trace = await add_trace(db, plan, item, study)
    response = await request_as("viewer", "GET", f"/special-characteristics/{trace.sc_id}")
    current = ok(response)
    assert (current["cp_item_id"], current["msa_study_id"], current["msa_status"]) == (
        str(item.item_id),
        str(study.study_id),
        "PASS",
    )
    linked = await study_state(request_as, study)
    assert (linked["characteristic_name"], linked["unit"], linked["gauge_id"]) == (GAP, "mm", str(gauge.gauge_id))


async def test_msa14_numeric_callback_cannot_turn_unlinked_study_into_approved_evidence(db, request_as, required_plan):
    plan, item, _, _ = await required_plan()
    trace = await add_trace(db, plan, item)
    # The existing callback may report a discrepancy, but a percentage with
    # no study reference is insufficient to authorize a matching control item.
    response = await request_as(
        "manager", "POST", f"/special-characteristics/msa-callback/{trace.sc_id}", params={"grr_percent": 6}
    )
    await db.refresh(trace)
    assert (trace.msa_study_id, trace.msa_status) == (None, "PENDING"), response.text


async def test_msa14_historical_control_plan_keeps_then_used_study(db, request_as, required_plan, make_study, actors):
    plan, item, gauge, chart = await required_plan()
    first = await make_study(gauge=gauge, chart=chart, accepted=True)
    trace = await add_trace(db, plan, item, first)
    plan.status = "approved"
    plan.approved_by = actors["manager"].user_id
    version = await create_cp_version(db, plan, "approve", "原批准版", actors["manager"].user_id)

    newer = await make_study(gauge=gauge, chart=chart, accepted=True)
    trace.msa_study_id = newer.study_id
    await db.flush()
    historical = ok(
        await request_as(
            "viewer",
            "GET",
            f"/control-plans/{plan.cp_id}/versions/{version.major_no}/{version.minor_no}",
        )
    )
    assert any(row["characteristic_no"] == "PC-20" for row in historical["items_snapshot"])
    snapshot = json.dumps(historical, ensure_ascii=False)
    assert str(first.study_id) in snapshot
    assert str(newer.study_id) not in snapshot


async def test_msa14_delete_cannot_clear_control_plan_gauge(db, request_as, required_plan, make_gauge):
    gauge = await make_gauge(calibrated=False)
    _, item, _, _ = await required_plan(gauge=gauge)
    expected_id = gauge.gauge_id
    response = await request_as("engineer", "DELETE", f"/gauges/{expected_id}")
    await db.refresh(item)
    assert response.status_code in {400, 409}, (response.status_code, item.gauge_id)
    assert item.gauge_id == expected_id
