"""CP-14 measurement evidence, SPC scope, and control-plan history through public APIs."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.factory import Factory
from app.models.gauge import Gauge
from app.models.grr import GrrResult, GrrStudy
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch, SampleValue
from app.services import control_plan_service

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
CHARACTERISTIC = "导向套定位间隙"
PRODUCT_LINE = "DC-DC-100"


@pytest.fixture
async def measurement_plan(db, admin_user, default_factory, monkeypatch):
    # Automatic jobs open their own session and cannot read this HTTP test's uncommitted data.
    # Tests exercise the real validator through its synchronous API.
    async def no_background_validation(*_args, **_kwargs):
        pass

    monkeypatch.setattr(control_plan_service, "_run_validation_background", no_background_validation)
    cp = ControlPlan(
        document_no=f"CP-PV42-{uuid4().hex[:8]}",
        title="PV-42 泵体装配",
        part_no="PV-42",
        part_name="泵体",
        drawing_rev="B",
        phase="production",
        org_factory=default_factory.name,
        core_group="工艺、质量",
        product_line_code=PRODUCT_LINE,
        factory_id=default_factory.id,
        created_by=admin_user.user_id,
        status="draft",
    )
    db.add(cp)
    await db.flush()
    item = ControlPlanItem(
        cp_id=cp.cp_id,
        factory_id=default_factory.id,
        step_no="OP20",
        process_name="密封圈装配",
        characteristic_no="PC-20",
        process_characteristic=CHARACTERISTIC,
        specification_tolerance="0.01–0.10 mm",
        evaluation_method="塞规",
        sample_size="1 件",
        sample_frequency="换班及换工装后",
        control_method="首件记录量测值，合格后放行",
        reaction_plan="间隙超限时停用工装并隔离在制品，由质量复核后恢复",
    )
    db.add(item)
    await db.flush()
    return f"/api/control-plans/{cp.cp_id}", item


@pytest.fixture
async def measurement_factory(db):
    other = Factory(code=f"F-{uuid4().hex[:8]}", name="其他工厂")
    db.add(other)
    await db.flush()
    return other


@pytest.fixture
async def measurement_gauge(db, admin_user, default_factory):
    async def create(*, factory_id=None, status="active", days_until_calibration=30):
        gauge = Gauge(
            gauge_no=f"PG-{uuid4().hex[:8]}",
            name="OP20 定位间隙塞规",
            factory_id=factory_id or default_factory.id,
            created_by=admin_user.user_id,
            product_line_code=PRODUCT_LINE,
            status=status,
            next_calibration_date=date.today() + timedelta(days=days_until_calibration),
        )
        db.add(gauge)
        await db.flush()
        return gauge

    return create


@pytest.fixture
async def measurement_chart(db, admin_user, default_factory):
    async def create(*, factory_id=None, characteristic_name=CHARACTERISTIC):
        chart = InspectionCharacteristic(
            ic_code=f"IC-PV42-{uuid4().hex[:8]}",
            factory_id=factory_id or default_factory.id,
            product_line=PRODUCT_LINE,
            process_name="密封圈装配",
            characteristic_name=characteristic_name,
            spec_lower=0.01,
            spec_upper=0.10,
            chart_type="imr",
            subgroup_size=1,
            control_limits_locked=True,
            created_by_id=admin_user.user_id,
        )
        db.add(chart)
        await db.flush()
        db.add(
            ControlLimitSnapshot(
                factory_id=chart.factory_id,
                ic_id=chart.ic_id,
                lcl=0.03,
                cl=0.05,
                ucl=0.07,
                is_active=True,
                is_locked=True,
            )
        )
        await db.flush()
        return chart

    return create


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


async def row_data(client, path):
    return ok(await client.get(path))["items"][0]


async def findings(client, path, item_id):
    ok(await client.post(f"{path}/validate"))
    result = ok(await client.get(f"{path}/validation-results"))
    return " ".join(
        f"{item['title']} {item.get('description') or ''} {item.get('suggestion') or ''}"
        for item in result["items"]
        if str(item_id) in item["affected_items"]
    )


async def test_cp14_save_and_reopen_valid_measurement_links(
    admin_client,
    measurement_plan,
    measurement_gauge,
    measurement_chart,
):
    path, item = measurement_plan
    gauge = await measurement_gauge()
    chart = await measurement_chart()
    linkage = {"gauge_id": str(gauge.gauge_id), "spc_chart_id": str(chart.ic_id)}
    row = await row_data(admin_client, path)
    ok(await admin_client.put(path, json={"items": [{**row, **linkage}]}))

    reopened = await row_data(admin_client, path)
    assert (reopened["item_id"], reopened["characteristic_no"]) == (str(item.item_id), "PC-20")
    assert {key: reopened[key] for key in linkage} == linkage

    legacy_update = {key: value for key, value in reopened.items() if key not in linkage}
    ok(await admin_client.put(path, json={"items": [legacy_update]}))
    reopened_legacy = await row_data(admin_client, path)
    assert {key: reopened_legacy[key] for key in linkage} == linkage

    ok(await admin_client.put(path, json={"items": [{**legacy_update, "gauge_id": None}]}))
    updated = await row_data(admin_client, path)
    assert (updated["item_id"], updated["gauge_id"], updated["spc_chart_id"]) == (
        str(item.item_id), None, linkage["spc_chart_id"],
    )


@pytest.mark.parametrize("link", ["gauge", "spc"])
@pytest.mark.parametrize("different_scope", ["factory", "product-line"])
async def test_cp14_denies_out_of_scope_measurement_links(
    db,
    admin_client,
    measurement_plan,
    measurement_gauge,
    measurement_chart,
    measurement_factory,
    link,
    different_scope,
):
    path, item = measurement_plan
    old_row = await row_data(admin_client, path)
    if link == "gauge":
        foreign = await measurement_gauge(factory_id=measurement_factory.id if different_scope == "factory" else None)
        if different_scope == "product-line":
            foreign.product_line_code = "OTHER-LINE"
        field, foreign_id = "gauge_id", foreign.gauge_id
    else:
        foreign = await measurement_chart(factory_id=measurement_factory.id if different_scope == "factory" else None)
        if different_scope == "product-line":
            foreign.product_line = "OTHER-LINE"
        field, foreign_id = "spc_chart_id", foreign.ic_id
    await db.flush()

    response = await admin_client.put(path, json={
        "title": "越界保存不应更新表头", "items": [{**old_row, field: str(foreign_id)}],
    })
    reopened = ok(await admin_client.get(path))
    assert reopened["title"] == "PV-42 泵体装配"
    assert reopened["items"][0] == old_row
    update_audits = await db.scalars(
        select(AuditLog.log_id).where(
            AuditLog.record_id == item.cp_id,
            AuditLog.action == "UPDATE",
        )
    )
    assert list(update_audits) == []
    assert response.status_code in {400, 403, 404, 409, 422}, response.text


@pytest.mark.parametrize(
    ("status", "days_until_calibration", "message"),
    [("inactive", 30, "不可用于检验"), ("active", -1, "校准已过期")],
    ids=["inactive", "expired"],
)
async def test_cp14_refuses_invalid_gauge_at_approval(
    db,
    admin_client,
    measurement_plan,
    measurement_gauge,
    status,
    days_until_calibration,
    message,
):
    path, item = measurement_plan
    gauge = await measurement_gauge(status=status, days_until_calibration=days_until_calibration)
    # An already submitted row can reference a gauge that expired during review.
    plan = await db.get(ControlPlan, item.cp_id)
    plan.status = "review"
    item.gauge_id = gauge.gauge_id
    await db.flush()

    response = await admin_client.post(f"{path}/approve")
    assert response.status_code in {400, 409, 422}, response.text
    assert message in response.text
    current = ok(await admin_client.get(path))
    assert (current["status"], current["approved_by"]) == ("review", None)
    assert ok(await admin_client.get(f"{path}/versions"))["total"] == 0


@pytest.mark.parametrize(
    "evidence_case",
    ["none", "wrong-unit", "wrong-characteristic"],
)
async def test_cp14_gauge_number_alone_or_unrelated_msa_leaves_evidence_pending(
    db,
    admin_client,
    admin_user,
    measurement_plan,
    measurement_gauge,
    evidence_case,
):
    path, item = measurement_plan
    gauge = await measurement_gauge()
    item.gauge_id = gauge.gauge_id
    if evidence_case != "none":
        study = GrrStudy(
            study_no=f"GRR-PV42-{uuid4().hex[:8]}",
            title="测量系统研究",
            gauge_id=gauge.gauge_id,
            characteristic_name=CHARACTERISTIC if evidence_case == "wrong-unit" else "密封圈外径",
            unit="inch" if evidence_case == "wrong-unit" else "mm",
            status="completed",
            accepted_by=admin_user.user_id,
            created_by=admin_user.user_id,
            factory_id=gauge.factory_id,
            product_line_code=PRODUCT_LINE,
        )
        db.add(study)
        await db.flush()
        db.add(
            GrrResult(
                study_id=study.study_id,
                factory_id=gauge.factory_id,
                ev=0.002,
                av=0.001,
                grr=0.003,
                pv=0.03,
                tv=0.031,
                ndc=12,
                grr_percent_tol=3.3,
                grr_percent_tv=9.7,
                ev_percent=6.4,
                av_percent=3.2,
                pv_percent=96.8,
                conclusion="acceptable",
            )
        )
    await db.flush()

    issue = (await findings(admin_client, path, item.item_id)).lower()
    assert "msa" in issue or "测量能力" in issue or "测量系统" in issue, issue
    assert any(term in issue for term in ("缺", "待补", "待核", "不匹配", "不适用", "missing", "incompatible")), issue


async def test_cp14_same_factory_chart_for_other_characteristic_requires_review(
    db,
    admin_client,
    measurement_plan,
    measurement_chart,
):
    path, item = measurement_plan
    mismatched_chart = await measurement_chart(characteristic_name="密封圈外径")
    item.spc_chart_id = mismatched_chart.ic_id
    await db.flush()

    issue = (await findings(admin_client, path, item.item_id)).lower()
    assert "spc" in issue or "控制图" in issue, issue
    assert "不一致" in issue or "不匹配" in issue or "mismatch" in issue, issue


async def test_cp14_plan_specification_and_chart_limits_are_independently_readable(
    db,
    admin_client,
    measurement_plan,
    measurement_chart,
):
    path, item = measurement_plan
    chart = await measurement_chart()
    item.spc_chart_id = chart.ic_id
    batch = SampleBatch(
        ic_id=chart.ic_id,
        factory_id=chart.factory_id,
        batch_no="OP20-SHIFT-A",
        sampled_at=datetime.now(UTC),
        subgroup_size=1,
    )
    db.add(batch)
    await db.flush()
    db.add(
        SampleValue(
            batch_id=batch.batch_id,
            factory_id=chart.factory_id,
            sequence_no=1,
            value=0.06,
        )
    )
    await db.flush()

    cp_row = await row_data(admin_client, path)
    chart_path = f"/api/spc/inspection-characteristics/{cp_row['spc_chart_id']}"
    characteristic = ok(await admin_client.get(chart_path))
    chart_data = ok(await admin_client.get(f"{chart_path}/chart-data"))

    assert cp_row["process_characteristic"] == characteristic["characteristic_name"] == CHARACTERISTIC
    assert cp_row["specification_tolerance"] == "0.01–0.10 mm"
    assert (float(characteristic["spec_lower"]), float(characteristic["spec_upper"])) == (0.01, 0.10)
    assert (chart_data["limits"]["lcl"], chart_data["limits"]["ucl"]) == (0.03, 0.07)
    assert [(point["batch_no"], point["x_value"]) for point in chart_data["data_points"]] == [
        ("OP20-SHIFT-A", 0.06),
    ]


async def test_cp14_history_keeps_previous_measurement_links_after_row_deletion(
    db,
    admin_client,
    measurement_plan,
    measurement_gauge,
    measurement_chart,
):
    path, item = measurement_plan
    gauge = await measurement_gauge()
    chart = await measurement_chart()
    item.gauge_id = gauge.gauge_id
    item.spc_chart_id = chart.ic_id
    await db.flush()

    # Create a reviewable snapshot while editing remains available.
    first = ok(await admin_client.post(f"{path}/versions", json={"change_summary": "更换量测方式前"}), 201)
    snapshot_path = f"{path}/versions/{first['major_no']}/{first['minor_no']}"
    before = ok(await admin_client.get(snapshot_path))

    changed = await admin_client.put(path, json={"items": []})
    if changed.is_success:
        assert ok(changed)["items"] == []
    else:
        # The product may block removal while the old row has active references.
        assert changed.status_code in {400, 409, 422}, changed.text
        assert await row_data(admin_client, path)
    history = ok(await admin_client.get(snapshot_path))
    assert history == before
    old_row = next(row for row in history["items_snapshot"] if row["item_id"] == str(item.item_id))
    assert old_row["evaluation_method"] == "塞规"
    assert ok(await admin_client.get(f"/api/gauges/{gauge.gauge_id}"))["gauge_no"] == gauge.gauge_no
    assert ok(await admin_client.get(f"/api/spc/inspection-characteristics/{chart.ic_id}"))["ic_id"] == str(chart.ic_id)
    assert (old_row.get("gauge_id"), old_row.get("spc_chart_id")) == (str(gauge.gauge_id), str(chart.ic_id))
