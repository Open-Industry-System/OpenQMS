"""SPC-01–04/16: configure, collect and protect manufacturing samples."""

from datetime import datetime, time
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import tenant_context
from app.core.permissions import PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.factory import Factory, UserFactory
from app.models.gauge import Gauge
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch, SampleValue, SPCAlarm
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from app.services.version_service import create_cp_version
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

CHARTS = "/api/spc/inspection-characteristics"
ALARMS = "/api/spc/alarms"
INGEST = "/api/spc/spc-data-ingestion"
PROCESS = "OP20 密封圈装配"
FEATURE = "PC-20 导向套定位间隙"
METHOD = "位移量仪测量"
TIMES = ["2026-05-01T09:00:00+08:00", "2026-05-01T09:10:00+08:00", "2026-05-01T09:20:00+08:00"]
VALID_VALUES = [0.044, 0.05, 0.056]
BASELINE_GROUPS = [VALID_VALUES, [0.041, 0.05, 0.059], [0.047, 0.05, 0.053]]
REJECTED = {400, 403, 404, 409, 422}


@pytest.fixture
async def lines(db):
    factories = [
        Factory(code=f"SPC-{uuid4().hex[:8]}", name=name)
        for name in ("苏州工厂", "无锡工厂")
    ]
    db.add_all(factories)
    await db.flush()
    lines = {}
    for label, factory in (
        ("pump", factories[0]),
        ("same_factory_other_line", factories[0]),
        ("other_factory", factories[1]),
    ):
        lines[label] = ProductLine(code=f"PV42-{uuid4().hex[:8]}", name=label, factory_id=factory.id)
    db.add_all(lines.values())
    await db.flush()
    return lines


@pytest.fixture
async def actors(db, lines):
    actors = {}
    for label, level, line in (
        ("engineer", PermissionLevel.EDIT, "pump"),
        ("creator", PermissionLevel.CREATE, "pump"),
        ("manager", PermissionLevel.APPROVE, "pump"),
        ("viewer", PermissionLevel.VIEW, "pump"),
        ("other_line_owner", PermissionLevel.APPROVE, "same_factory_other_line"),
        ("other_factory_owner", PermissionLevel.APPROVE, "other_factory"),
    ):
        key = f"spc-{label}-{uuid4().hex[:5]}"
        role = RoleDefinition(role_key=key, name_zh=label, name_en=label)
        db.add(role)
        await db.flush()
        actor = User(
            username=key,
            display_name=label,
            password_hash="unused",
            legacy_role="viewer",
            factory_id=lines[line].factory_id,
            role_id=role.id,
        )
        db.add_all([RolePermission(role_id=role.id, module="spc", permission_level=level), actor])
        await db.flush()
        await seed_employee_session(db, actor)
        db.add_all([
            UserFactory(user_id=actor.user_id, factory_id=lines[line].factory_id),
            UserProductLine(user_id=actor.user_id, product_line_code=lines[line].code),
        ])
        actors[label] = actor
    await db.flush()
    return actors


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    connection = await db.connection()

    async def request_db():
        # Keep request commit/rollback semantics while the outer test rolls back.
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://spc-test") as client:
        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def response_json(response, statuses=(200, 201)):
    assert response.status_code in statuses, response.text
    return response.json()


def chart_payload(line, chart_type="xbar_r", subgroup_size=3, **changes):
    return {
        "product_line": line.code,
        "process_name": PROCESS,
        "characteristic_name": FEATURE,
        "chart_type": chart_type,
        "subgroup_size": subgroup_size,
        "spec_lower": 0.0,
        "spec_upper": 0.1,
        **changes,
    }


@pytest.fixture
def make_chart(request_as, lines):
    async def create(actor="engineer", line="pump", **changes):
        response = await request_as(actor, "POST", CHARTS, json=chart_payload(lines[line], **changes))
        return f"{CHARTS}/{response_json(response)['ic_id']}"

    return create


def sample_payload(batch_no="PV42-L1120", sampled_at=TIMES[0], **values):
    return {"batch_no": batch_no, "sampled_at": sampled_at, **values}


def workbook_upload(headers, *rows):
    workbook = Workbook()
    workbook.active.append(headers)
    for row in rows:
        workbook.active.append(row)
    content = BytesIO()
    workbook.save(content)
    return {"file": ("spc-samples.xlsx", content.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}


async def batch_ids(db, path):
    return set(await db.scalars(select(SampleBatch.batch_id).where(SampleBatch.ic_id == UUID(path.split("/")[-1]))))


async def audit_for(db, record_id):
    return list(await db.scalars(select(AuditLog).where(AuditLog.record_id == UUID(str(record_id)))))


@pytest.fixture
async def approved_plan_binding(db, actors, lines):
    line = lines["pump"]
    approver_id = actors["manager"].user_id
    gauge = Gauge(
        gauge_no=f"PV42-G-{uuid4().hex[:8]}",
        name="OP20 位移量仪",
        resolution=0.0001,
        measuring_range="0–0.2 mm",
        created_by=approver_id,
        factory_id=line.factory_id,
        product_line_code=line.code,
    )
    plan = ControlPlan(
        document_no=f"CP-PV42-{uuid4().hex[:8]}",
        title="PV-42 泵体装配控制计划",
        part_no="PV-42",
        status="approved",
        factory_id=line.factory_id,
        product_line_code=line.code,
        created_by=approver_id,
        approved_by=approver_id,
    )
    db.add_all([gauge, plan])
    await db.flush()
    item = ControlPlanItem(
        cp_id=plan.cp_id,
        step_no="OP20",
        process_name=PROCESS,
        characteristic_no="PC-20",
        product_characteristic=FEATURE,
        specification_tolerance="≤0.10 mm",
        evaluation_method=METHOD,
        sample_size="3",
        sample_frequency="每 30 分钟",
        reaction_plan="隔离批次并复测",
        gauge_id=gauge.gauge_id,
        factory_id=line.factory_id,
    )
    db.add(item)
    await db.flush()
    version = await create_cp_version(db, plan, "approve", "OP20 位移量仪方案批准", approver_id)
    return {
        "control_plan_version_id": str(version.version_id),
        "control_plan_item_id": str(item.item_id),
        "gauge_id": str(gauge.gauge_id),
        "unit": "mm",
        "measurement_method": METHOD,
        "sampling_frequency": "每 30 分钟",
        "msa_required": True,
    }


async def test_spc01_draft_configuration_round_trips_source_and_unit(request_as, make_chart, approved_plan_binding, lines):
    path = await make_chart(**approved_plan_binding)
    record = response_json(await request_as("viewer", "GET", path))
    expected_context = {
        **approved_plan_binding,
        "factory_id": str(lines["pump"].factory_id),
        "product_line": lines["pump"].code,
        "process_name": PROCESS,
        "characteristic_name": FEATURE,
        "subgroup_size": 3,
        "control_limits_locked": False,
    }
    assert {k: record.get(k) for k in expected_context} == expected_context


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ({"characteristic_name": "SC-20 密封圈装配到位"}, ("特性", "characteristic")),
        ({"unit": "cm"}, ("单位", "unit")),
        ({"measurement_method": "塞规通过／不通过"}, ("方法", "method")),
    ],
    ids=["other-characteristic", "other-unit", "unapproved-method"],
)
async def test_spc01_chart_binding_rejects_mismatched_control_plan(
    request_as, lines, approved_plan_binding, change, detail,
):
    payload = chart_payload(lines["pump"], **(approved_plan_binding | change))
    response = await request_as("engineer", "POST", CHARTS, json=payload)
    assert response.status_code in REJECTED and any(hint in response.text.casefold() for hint in detail), response.text
    charts = response_json(await request_as("viewer", "GET", CHARTS))
    assert charts["items"] == []


async def test_spc01_rejects_a_different_gauge_even_when_it_has_the_same_unit(
    db, actors, request_as, lines, approved_plan_binding,
):
    line = lines["pump"]
    replacement = Gauge(
        gauge_no="PV42-G-REPLACEMENT", name="同单位备用位移量仪", resolution=0.0001,
        measuring_range="0–0.2 mm", factory_id=line.factory_id, product_line_code=line.code,
        created_by=actors["engineer"].user_id,
    )
    db.add(replacement)
    await db.flush()
    binding = approved_plan_binding | {"gauge_id": str(replacement.gauge_id)}
    response = await request_as("engineer", "POST", CHARTS, json=chart_payload(line, **binding))
    assert response.status_code in REJECTED, response.text
    assert any(label in response.text.casefold() for label in ("量具", "量仪", "gauge")), response.text
    assert response_json(await request_as("viewer", "GET", CHARTS))["items"] == []


@pytest.mark.parametrize("operation", ["formal-monitoring", "formal-capability"])
async def test_spc01_missing_required_msa_allows_sampling_but_blocks_formal_conclusion(
    request_as, make_chart, approved_plan_binding, operation,
):
    path = await make_chart(**approved_plan_binding)
    for index, (sampled_at, values) in enumerate(zip(TIMES, BASELINE_GROUPS, strict=True)):
        response_json(await request_as(
            "engineer", "POST", path + "/samples",
            json=sample_payload(f"PV42-{index}", sampled_at, values=values),
        ))

    if operation == "formal-monitoring":
        response = await request_as("manager", "POST", path + "/lock-limits", json={"locked": True})
        record = response_json(await request_as("viewer", "GET", path))
        assert (response.status_code in REJECTED, record["control_limits_locked"]) == (True, False), response.text
    else:
        response = await request_as("manager", "GET", path + "/capability")
        if response.status_code == 200:
            assert response.json().get("status") in {"pending_evaluation", "待评估"}, response.text
        else:
            assert response.status_code in REJECTED, response.text
    assert any(text in response.text.casefold() for text in ("msa", "量测", "测量系统", "证据")), response.text


@pytest.mark.parametrize(
    ("chart", "inputs", "reason"),
    [
        ("xbar_r", {"values": [0.044, 0.05]}, ("xbar_r", "子组")),
        ("xbar_r", {"values": ["不通过", "通过", "通过"]}, ("values", "计量", "数值")),
        ("xbar_r", {"values": [False, True, True]}, ("values", "计量", "数值")),
        ("imr", {"values": [0.044, 0.05]}, ("imr", "一个", "单值")),
        ("p", {"values": [2]}, ("inspected_count", "检验数")),
        ("np", {"values": [2]}, ("inspected_count", "检验数")),
        ("c", {"values": [2]}, ("defect_count", "缺陷数")),
        ("u", {"defect_count": 2}, ("inspected_count", "检验数")),
    ],
    ids=["incomplete-xbar", "decisions-in-variable-chart", "booleans-in-variable-chart", "two-imr-points",
         "raw-p", "raw-np", "raw-c", "u-no-denominator"],
)
async def test_spc02_chart_rejects_wrong_data_type(db, request_as, make_chart, chart, inputs, reason):
    path = await make_chart(chart_type=chart, subgroup_size=3 if chart == "xbar_r" else 1)
    response = await request_as("engineer", "POST", path + "/samples", json=sample_payload(**inputs))
    assert (response.status_code in REJECTED, await batch_ids(db, path)) == (True, set()), response.text
    assert any(text in response.text.casefold() for text in reason), response.text


@pytest.mark.parametrize("chart", ["np", "c"])
async def test_spc02_fixed_chart_rejects_a_later_batch_with_changed_inspection_quantity(db, request_as, make_chart, chart):
    path = await make_chart(chart_type=chart, subgroup_size=3)
    first = response_json(await request_as(
        "engineer", "POST", path + "/samples",
        json=sample_payload(inspected_count=3, defect_count=1),
    ))
    changed = await request_as(
        "engineer", "POST", path + "/samples",
        json=sample_payload("PV42-L1121", TIMES[1], inspected_count=4, defect_count=1),
    )
    assert (changed.status_code in REJECTED, await batch_ids(db, path)) == (True, {UUID(first["batch_id"])}), changed.text
    assert any(text in changed.text.casefold() for text in ("固定", "样本量", "fixed", "inspected_count")), changed.text


@pytest.mark.parametrize(
    ("chart", "inspected", "defects"),
    [("p", 100, 101), ("np", 3, 4), ("p", 0, 0), ("np", 0, 0), ("u", 0, 0), ("c", 3, -1), ("u", 3, 1.5)],
    ids=["p-exceeds-denominator", "np-exceeds-denominator", "p-zero", "np-zero", "u-zero", "c-negative", "u-fractional"],
)
async def test_spc03_rejects_invalid_counts_without_storing_a_batch(
    db, request_as, make_chart, chart, inspected, defects,
):
    path = await make_chart(chart_type=chart)
    response = await request_as(
        "engineer", "POST", path + "/samples",
        json=sample_payload(inspected_count=inspected, defect_count=defects),
    )
    assert (response.status_code in REJECTED, await batch_ids(db, path)) == (True, set()), response.text
    assert any(label in response.text for label in ("inspected_count", "defect_count", "检验数", "缺陷数")), response.text


@pytest.mark.parametrize("chart", ["c", "u"])
async def test_spc03_accepts_multiple_defects_on_one_inspected_unit(db, request_as, make_chart, chart):
    path = await make_chart(chart_type=chart, subgroup_size=1)
    accepted = response_json(await request_as(
        "engineer", "POST", path + "/samples",
        json=sample_payload(inspected_count=1, defect_count=3),
    ))
    assert (accepted["inspected_count"], accepted["defect_count"]) == (1, 3)
    batch = await db.get(SampleBatch, UUID(accepted["batch_id"]))
    assert (batch.inspected_count, batch.defect_count) == (1, 3)


async def test_spc03_manual_record_preserves_measurements_date_and_operator(db, request_as, make_chart, actors):
    path = await make_chart()
    data = sample_payload(values=VALID_VALUES)
    result = response_json(await request_as("engineer", "POST", path + "/samples", json=data))
    batch = await db.get(SampleBatch, UUID(result["batch_id"]))
    raw = await db.execute(
        select(SampleValue.sequence_no, SampleValue.value)
        .where(SampleValue.batch_id == batch.batch_id)
        .order_by(SampleValue.sequence_no)
    )
    audit = await audit_for(db, batch.batch_id)
    assert (batch.batch_no, batch.sampled_at, batch.subgroup_size) == ("PV42-L1120", datetime.fromisoformat(TIMES[0]), 3)
    assert [(index, float(value)) for index, value in raw] == list(enumerate(VALID_VALUES, 1))
    assert [(entry.action, entry.operated_by) for entry in audit] == [("CREATE", actors["engineer"].user_id)]


async def test_spc03_manual_record_preserves_original_unit_device_and_source(db, request_as, make_chart):
    path = await make_chart(unit="mm", measurement_method=METHOD)
    metadata = {"unit": "mm", "equipment": "OP20-位移量仪-01", "source": "manual", "sample_record_id": "PV42-1120-G01"}
    result = response_json(await request_as(
        "engineer", "POST", path + "/samples",
        json=sample_payload(values=VALID_VALUES, **metadata),
    ))
    audits = await audit_for(db, result["batch_id"])
    trace = (audits[0].new_values or {}) | (audits[0].changed_fields or {}) | result
    assert {key: trace.get(key) for key in metadata} == metadata


async def test_spc03_manual_record_rejects_unconfirmed_unit_mix(db, request_as, make_chart):
    path = await make_chart(unit="mm", measurement_method=METHOD)
    wrong_unit = await request_as(
        "engineer", "POST", path + "/samples", json=sample_payload(values=VALID_VALUES, unit="cm")
    )
    assert (wrong_unit.status_code in REJECTED, await batch_ids(db, path)) == (True, set()), wrong_unit.text
    assert any(text in wrong_unit.text.casefold() for text in ("单位", "unit")), wrong_unit.text


async def test_spc03_import_reports_invalid_line_without_silently_saving_samples(db, request_as, make_chart):
    path = await make_chart()
    headers = ["批次号*", "采样时间*", "样本值1", "样本值2", "样本值3"]
    valid_row = ["L1120", TIMES[0], *VALID_VALUES]
    invalid_row = ["L1121", TIMES[1], VALID_VALUES[0], "错误值", VALID_VALUES[2]]
    mixed = response_json(await request_as(
        "engineer", "POST", path + "/samples/import", files=workbook_upload(headers, valid_row, invalid_row)
    ), statuses=(200, 422))
    assert {(error["row"], error["field"]) for error in mixed["errors"]} == {(3, "value_2")}
    assert mixed["imported_count"] == len(await batch_ids(db, path))
    assert mixed["imported_count"] in {0, 1}
    if mixed["imported_count"] == 0:
        retry = response_json(await request_as(
            "engineer", "POST", path + "/samples/import", files=workbook_upload(headers, valid_row)
        ))
        assert retry["imported_count"] == 1 and retry["errors"] == []
    assert set(await db.scalars(select(SampleBatch.batch_no).where(SampleBatch.batch_id.in_(await batch_ids(db, path))))) == {"L1120"}


@pytest.mark.parametrize(
    ("chart", "inspected", "defects", "field"),
    [("p", 0, 0, "inspected_count"), ("np", 3, 1.5, "defect_count"), ("u", 3, -1, "defect_count")],
    ids=["p-zero", "np-fractional", "u-negative"],
)
async def test_spc03_import_enforces_count_validation(db, request_as, make_chart, chart, inspected, defects, field):
    path = await make_chart(chart_type=chart)
    response = await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(["批次号*", "采样时间*", "检验数", "缺陷数"], ["L1120", TIMES[0], inspected, defects]),
    )
    assert (response.status_code, await batch_ids(db, path)) == (422, set()), response.text
    failure = response.json()
    assert failure["imported_count"] == 0 and {(item["row"], item["field"]) for item in failure["errors"]} == {(2, field)}


@pytest.mark.parametrize("chart", ["c", "u"])
async def test_spc03_import_can_record_more_defects_than_inspected_items(db, request_as, make_chart, chart):
    path = await make_chart(chart_type=chart)
    response = await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(["批次号*", "采样时间*", "检验数", "缺陷数"], ["L1120", TIMES[0], 2, 5]),
    )
    assert response_json(response)["imported_count"] == 1
    batch_id, = await batch_ids(db, path)
    batch = await db.get(SampleBatch, batch_id)
    assert (batch.inspected_count, batch.defect_count) == (2, 5)


@pytest.mark.parametrize(
    ("invalid_values", "field", "message"),
    [
        ((TIMES[1], True, 0), "inspected_count", "检验数必须为整数"),
        ((TIMES[1], False, 0), "inspected_count", "检验数必须为整数"),
        ((TIMES[1], 10, True), "defect_count", "缺陷数必须为整数"),
        ((TIMES[1], 10, False), "defect_count", "缺陷数必须为整数"),
        ((time(8, 30), 10, 0), "sampled_at", "日期格式无效"),
    ],
    ids=["inspected-true", "inspected-false", "defects-true", "defects-false", "time-only"],
)
async def test_spc03_invalid_workbook_saves_nothing_and_accepts_corrected_rows(
    db, request_as, make_chart, invalid_values, field, message,
):
    path = await make_chart(chart_type="p")
    headers = ["批次号*", "采样时间*", "检验数", "缺陷数"]
    valid_row = ["L1120", TIMES[0], 12, 1]
    rejected = await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(headers, valid_row, ["L1121", *invalid_values]),
    )

    assert rejected.status_code == 422, rejected.text
    failure = rejected.json()
    assert failure["imported_count"] == 0
    error, = failure["errors"]
    assert (error["row"], error["field"]) == (3, field)
    assert message in error["message"]
    assert await batch_ids(db, path) == set()

    retry = await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(headers, valid_row, ["L1121", TIMES[1], 10, 0]),
    )
    assert response_json(retry) == {"imported_count": 2, "errors": []}
    batch_ids_after_retry = await batch_ids(db, path)
    saved_counts = await db.execute(
        select(SampleBatch.batch_no, SampleBatch.inspected_count, SampleBatch.defect_count)
        .where(SampleBatch.batch_id.in_(batch_ids_after_retry))
    )
    assert set(saved_counts) == {("L1120", 12, 1), ("L1121", 10, 0)}


@pytest.mark.parametrize("chart", ["np", "c"])
async def test_spc03_import_rejects_changed_quantities_in_fixed_count_chart(db, request_as, make_chart, chart):
    path = await make_chart(chart_type=chart)
    response = await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(
            ["批次号*", "采样时间*", "检验数", "缺陷数"],
            ["L1120", TIMES[0], 2, 1],
            ["L1121", TIMES[1], 3, 1],
        ),
    )
    assert (response.status_code, await batch_ids(db, path)) == (422, set()), response.text
    assert {(item["row"], item["field"]) for item in response.json()["errors"]} == {(3, "inspected_count")}


async def test_spc03_import_keeps_unit_and_import_source(db, request_as, make_chart):
    path = await make_chart(unit="mm")
    headers = ["批次号*", "采样时间*", "样本值1", "样本值2", "样本值3", "单位", "采样记录标识"]
    result = response_json(await request_as(
        "engineer", "POST", path + "/samples/import",
        files=workbook_upload(headers, ["L1120", TIMES[0], *VALID_VALUES, "mm", "PV42-1120-G01"]),
    ))
    assert result["imported_count"] == 1
    batch_id, = await batch_ids(db, path)
    audit, = await audit_for(db, batch_id)
    trace = (audit.new_values or {}) | (audit.changed_fields or {})
    assert (trace.get("unit"), trace.get("source"), trace.get("sample_record_id")) == ("mm", "import", "PV42-1120-G01")


async def test_spc04_retry_reuses_sample_and_does_not_repeat_its_alarm(db, request_as, make_chart):
    path = await make_chart()
    for index, values in enumerate(BASELINE_GROUPS):
        response_json(await request_as(
            "engineer", "POST", path + "/samples",
            json=sample_payload(f"baseline-{index}", TIMES[index], values=values),
        ))
    response_json(await request_as("manager", "POST", path + "/lock-limits", json={"locked": True}))
    data = sample_payload(sampled_at="2026-05-01T09:30:00+08:00",
                          values=[0.064, 0.065, 0.066], sample_record_id="PV42-1120-G01")
    first = response_json(await request_as("engineer", "POST", path + "/samples", json=data))
    before = await batch_ids(db, path)
    def alarm_ids(record):
        return {alarm["alarm_id"] for alarm in record["items"] if alarm["batch_id"] == first["batch_id"]}

    alarms_before = alarm_ids(response_json(await request_as("viewer", "GET", path + "/alarms")))
    assert alarms_before, "Outlier setup must generate an alarm before testing its retry"
    replay = await request_as("engineer", "POST", path + "/samples", json=data)
    alarms_after = alarm_ids(response_json(await request_as("viewer", "GET", path + "/alarms")))
    assert (replay.status_code in {200, 201}, await batch_ids(db, path), alarms_after) == (True, before, alarms_before), replay.text
    assert replay.json()["batch_id"] == first["batch_id"]


async def test_spc04_rejects_conflicting_retry_and_retains_original_values(db, request_as, make_chart):
    path = await make_chart()
    data = sample_payload(values=VALID_VALUES, sample_record_id="PV42-1120-G01")
    first = response_json(await request_as("engineer", "POST", path + "/samples", json=data))
    conflicting = await request_as("engineer", "POST", path + "/samples", json=data | {"values": [0.01, 0.02, 0.03]})
    batch_id = UUID(first["batch_id"])
    retained = await db.scalars(
        select(SampleValue.value).where(SampleValue.batch_id == batch_id).order_by(SampleValue.sequence_no)
    )
    assert (conflicting.status_code in REJECTED, await batch_ids(db, path), [float(value) for value in retained]) == (
        True, {batch_id}, VALID_VALUES,
    ), conflicting.text
    assert any(text in conflicting.text.casefold() for text in ("冲突", "conflict", "不同")), conflicting.text


@pytest.mark.parametrize("channel", ["manual", "import"])
async def test_spc04_one_batch_can_contain_multiple_distinct_subgroups(db, request_as, make_chart, channel):
    path = await make_chart()
    if channel == "manual":
        for index, sampled_at in enumerate(TIMES[:2]):
            response_json(await request_as(
                "engineer", "POST", path + "/samples",
                json=sample_payload(sampled_at=sampled_at, values=VALID_VALUES, sample_record_id=f"L1120-G{index + 1}"),
            ))
    else:
        headers = ["批次号*", "采样时间*", "样本值1", "样本值2", "样本值3", "采样记录标识"]
        result = response_json(await request_as(
            "engineer", "POST", path + "/samples/import",
            files=workbook_upload(headers, *[
                ["PV42-L1120", sampled_at, *VALID_VALUES, f"L1120-G{index + 1}"]
                for index, sampled_at in enumerate(TIMES[:2])
            ]),
        ))
        assert result["imported_count"] == 2
    assert len(await batch_ids(db, path)) == 2
    points = response_json(await request_as("viewer", "GET", path + "/chart-data"))["data_points"]
    assert [point["batch_no"] for point in points] == ["PV42-L1120", "PV42-L1120"]


async def test_spc04_late_observation_is_inserted_at_sampling_time(db, request_as, make_chart):
    path = await make_chart(chart_type="imr", subgroup_size=1)
    for index in (0, 2, 1):
        result = response_json(await request_as(
            "engineer", "POST", path + "/samples",
            json=sample_payload(f"PV42-{index}", TIMES[index], values=[VALID_VALUES[index]]),
        ))
    late = await db.get(SampleBatch, UUID(result["batch_id"]))
    assert late.sampled_at == datetime.fromisoformat(TIMES[1]) and late.created_at > late.sampled_at
    points = response_json(await request_as("viewer", "GET", path + "/chart-data"))["data_points"]
    assert [point["batch_no"] for point in points] == ["PV42-0", "PV42-1", "PV42-2"]
    assert [point["x_value"] for point in points] == VALID_VALUES
    assert [point["r_value"] for point in points[1:]] == pytest.approx([0.006, 0.006])


async def test_spc04_late_observation_marks_the_affected_window(db, request_as, make_chart):
    path = await make_chart(chart_type="imr", subgroup_size=1)
    for index in (0, 2):
        response_json(await request_as(
            "engineer", "POST", path + "/samples",
            json=sample_payload(f"PV42-{index}", TIMES[index], values=[VALID_VALUES[index]]),
        ))
    result = response_json(await request_as(
        "engineer", "POST", path + "/samples", json=sample_payload("PV42-1", TIMES[1], values=[VALID_VALUES[1]]),
    ))
    audit, = await audit_for(db, result["batch_id"])
    trace = (audit.new_values or {}) | (audit.changed_fields or {}) | result
    window = trace.get("recalculation_window")
    assert window, "Late observation must expose the time window requiring recalculation"
    assert datetime.fromisoformat(window["start"]) <= datetime.fromisoformat(TIMES[1])
    assert datetime.fromisoformat(window["end"]) >= datetime.fromisoformat(TIMES[2])


@pytest.fixture
def scoped_records(db, request_as, make_chart, lines):
    async def setup(line, owner):
        path = await make_chart(owner, line, chart_type="imr", subgroup_size=1)
        for index, value in enumerate([0.044, 0.056]):
            sample = response_json(await request_as(
                owner, "POST", path + "/samples",
                json=sample_payload(f"SEC-{index}", TIMES[index], values=[value]),
            ))
        chart_id = UUID(path.split("/")[-1])
        alarm = SPCAlarm(
            ic_id=chart_id, factory_id=lines[line].factory_id, batch_id=UUID(sample["batch_id"]),
            rule_no=1, severity="critical", status="open", fmea_recommendations=[],
        )
        snapshot = ControlLimitSnapshot(
            ic_id=chart_id, factory_id=lines[line].factory_id, cl=0.05, ucl=0.062, lcl=0.038,
        )
        db.add_all([alarm, snapshot])
        await db.flush()
        return path, alarm, snapshot

    return setup


async def test_spc16_external_ingestion_requires_scoped_editor(db, request_as, make_chart, actors):
    path = await make_chart(actor="manager")
    chart = await db.get(InspectionCharacteristic, UUID(path.split("/")[-1]))
    data = sample_payload(ic_code=chart.ic_code, values=VALID_VALUES)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://spc-test") as client:
        for headers in ({}, {"X-API-Key": "unused"}):
            denied = await client.post(INGEST, headers=headers, json=data)
            assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
    for actor, status in (
        ("viewer", 403), ("creator", 403), ("other_line_owner", 404), ("other_factory_owner", 404),
    ):
        denied = await request_as(actor, "POST", INGEST, json=data)
        assert denied.status_code == status, denied.text
    for invalid in ([True, 0.05, 0.06], [0.05] * 11):
        rejected = await request_as("engineer", "POST", INGEST, json=data | {"values": invalid})
        assert rejected.status_code == 422
    assert not await batch_ids(db, path)

    first = response_json(await request_as("engineer", "POST", INGEST, json=data))
    retry = response_json(await request_as("engineer", "POST", INGEST, json=data))
    assert retry == first
    assert await batch_ids(db, path) == {UUID(first["batch_id"])}
    audit, = await audit_for(db, first["batch_id"])
    assert audit.operated_by == actors["engineer"].user_id != chart.created_by_id
    assert audit.factory_id == chart.factory_id
    assert audit.changed_fields["source"] == "external"


async def test_spc04_external_record_identity_prevents_conflicting_retries(db, request_as, make_chart):
    path = await make_chart()
    chart = await db.get(InspectionCharacteristic, UUID(path.split("/")[-1]))
    data = sample_payload(ic_code=chart.ic_code, values=VALID_VALUES, sample_record_id="OP20-G01")
    first = response_json(await request_as("engineer", "POST", INGEST, json=data))
    retry = await request_as("engineer", "POST", INGEST, json=data | {"values": [0.05] * 3})
    assert retry.status_code == 400
    assert await batch_ids(db, path) == {UUID(first["batch_id"])}
    assert (await audit_for(db, first["batch_id"]))[0].changed_fields["values"] == VALID_VALUES


async def test_spc16_viewer_list_only_contains_authorized_product_line(request_as, make_chart):
    own = await make_chart()
    await make_chart("other_line_owner", "same_factory_other_line")
    await make_chart("other_factory_owner", "other_factory")
    charts = response_json(await request_as("viewer", "GET", CHARTS))
    assert [item["ic_id"] for item in charts["items"]] == [own.split("/")[-1]]


@pytest.mark.parametrize(
    ("line", "owner"), [("same_factory_other_line", "other_line_owner"), ("other_factory", "other_factory_owner")],
    ids=["other-line", "other-factory"],
)
@pytest.mark.parametrize("resource", ["record", "chart-data", "capability", "alarms", "snapshots", "fmea-recommendations", "report"])
async def test_spc16_known_record_identifier_does_not_expand_viewers_scope(
    db, actors, request_as, scoped_records, line, owner, resource,
):
    path, alarm, _ = await scoped_records(line, owner)
    if resource == "fmea-recommendations":
        # Both actors can view FMEA. Object scope alone must still deny the second reader.
        db.add_all(RolePermission(
            role_id=actors[key].role_id, module="fmea", permission_level=PermissionLevel.VIEW,
        ) for key in (owner, "viewer"))
        await db.flush()
        path = f"{ALARMS}/{alarm.alarm_id}/fmea-recommendations"
    elif resource != "record":
        if resource == "report":
            response_json(await request_as(owner, "POST", path + "/lock-limits", json={"locked": True}))
        path += "/" + resource
    assert (await request_as(owner, "GET", path)).status_code == 200
    response = await request_as("viewer", "GET", path)
    assert response.status_code in {403, 404}, response.text


async def scope_state(db, path, alarm, actor):
    chart_id = UUID(path.split("/")[-1])
    active_snapshots = set(await db.scalars(
        select(ControlLimitSnapshot.snapshot_id)
        .where(ControlLimitSnapshot.ic_id == chart_id, ControlLimitSnapshot.is_active)
    ))
    alarm_row = (await db.execute(
        select(SPCAlarm.status, SPCAlarm.linked_capa_id, SPCAlarm.acknowledged_by_id).where(SPCAlarm.alarm_id == alarm.alarm_id)
    )).one()
    audit_ids = set(await db.scalars(select(AuditLog.log_id).where(AuditLog.operated_by == actor.user_id)))
    return await batch_ids(db, path), active_snapshots, alarm_row, audit_ids


@pytest.mark.parametrize(
    ("actor", "line", "owner"),
    [
        ("viewer", "pump", "manager"),
        ("engineer", "same_factory_other_line", "other_line_owner"),
        ("engineer", "other_factory", "other_factory_owner"),
    ],
    ids=["read-only", "other-line", "other-factory"],
)
@pytest.mark.parametrize("operation", ["sample", "activate", "acknowledge", "create-capa"])
async def test_spc16_denied_write_preserves_evidence(db, request_as, scoped_records, actors, actor, line, owner, operation):
    path, alarm, snapshot = await scoped_records(line, owner)
    before = await scope_state(db, path, alarm, actors[actor])
    if operation == "sample":
        response = await request_as(actor, "POST", path + "/samples",
                                    json=sample_payload("SEC-WRITE", TIMES[2], values=[0.05]))
    elif operation == "activate":
        response = await request_as(actor, "PATCH", f"{path}/snapshots/{snapshot.snapshot_id}/activate",
                                    params={"change_reason": "换工装后复核"})
    else:
        response = await request_as(actor, "POST", f"{ALARMS}/{alarm.alarm_id}/{operation}")
    assert (response.status_code in {403, 404}, await scope_state(db, path, alarm, actors[actor])) == (True, before), response.text


@pytest.fixture
async def tenant_charts(sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    models = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        InspectionCharacteristic, SampleBatch, SampleValue, ControlLimitSnapshot, SPCAlarm, AuditLog, CAPAEightD,
    )
    factory_id = uuid4()
    charts = {}
    async with sessionmaker() as setup:
        for label in ("a", "b"):
            slug = f"spcgates{label}{uuid4().hex[:8]}"
            tenant = Tenant(
                slug=slug, subdomain=slug, name=slug, schema_name=slug_to_schema_name(slug), status="active",
            )
            setup.add(tenant)
            await setup.flush()
            await setup.execute(text(f'CREATE SCHEMA "{tenant.schema_name}"'))
            for model in models:
                table = model.__tablename__
                await setup.execute(text(
                    f'CREATE TABLE "{tenant.schema_name}"."{table}" (LIKE public."{table}" INCLUDING DEFAULTS)'
                ))
            await setup.execute(text(set_search_path_sql(tenant.schema_name).replace("SET ", "SET LOCAL ", 1)))
            role = RoleDefinition(role_key="spc-manager", name_zh="质量负责人", name_en="Quality manager")
            line = ProductLine(code="PV42", name="泵阀线", factory_id=factory_id)
            setup.add_all([Factory(id=factory_id, code="SPC-F01", name="苏州工厂"), line, role])
            await setup.flush()
            user = User(
                username="spc-manager", role_id=role.id, password_hash="unused", legacy_role="viewer",
                factory_id=factory_id,
            )
            setup.add_all([user, RolePermission(role_id=role.id, module="spc", permission_level=PermissionLevel.APPROVE)])
            await setup.flush()
            await seed_employee_session(setup, user)
            chart = InspectionCharacteristic(
                **chart_payload(line, chart_type="imr", subgroup_size=1),
                ic_code="PV42-OP20-PC20", factory_id=factory_id, created_by_id=user.user_id,
            )
            setup.add_all([
                chart, UserFactory(user_id=user.user_id, factory_id=factory_id),
                UserProductLine(user_id=user.user_id, product_line_code=line.code),
            ])
            await setup.flush()
            batch = SampleBatch(
                batch_no="PV42-baseline", ic_id=chart.ic_id, factory_id=factory_id,
                sampled_at=datetime.fromisoformat(TIMES[0]), subgroup_size=1,
            )
            setup.add(batch)
            await setup.flush()
            setup.add(SampleValue(batch_id=batch.batch_id, factory_id=factory_id, sequence_no=1, value=0.044))
            await setup.flush()
            charts[label] = tenant, user, chart
            await setup.execute(text("SET LOCAL search_path TO public"))
        await setup.commit()

    try:
        yield charts
    finally:
        async with sessionmaker() as cleanup:
            for tenant, _, _ in charts.values():
                await cleanup.execute(text(f'DROP SCHEMA "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_spc16_tenant_scoped_requests_cannot_read_or_change_neighboring_tenant(tenant_charts):
    tenant_a, user_a, chart_a = tenant_charts["a"]
    tenant_b, user_b, chart_b = tenant_charts["b"]

    def headers(tenant, user, *, requested_tenant=None):
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": (requested_tenant or tenant).slug}

    own_chart = f"{CHARTS}/{chart_a.ic_id}"
    a_headers = headers(tenant_a, user_a)
    b_headers = headers(tenant_b, user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://spc-test") as client:
        before = response_json(await client.get(own_chart + "/chart-data", headers=a_headers))
        b_records = response_json(await client.get(CHARTS, headers=b_headers))
        assert [item["ic_id"] for item in b_records["items"]] == [str(chart_b.ic_id)]

        denied_read = await client.get(own_chart + "/chart-data", headers=b_headers)
        denied_write = await client.post(
            own_chart + "/samples", headers=b_headers, json=sample_payload("attempt", TIMES[1], values=[0.052])
        )
        wrong_tenant = await client.get(own_chart, headers=headers(tenant_a, user_a, requested_tenant=tenant_b))
        denied_ingest = await client.post(
            INGEST, headers=headers(tenant_b, user_b, requested_tenant=tenant_a),
            json=sample_payload(ic_code=chart_a.ic_code, values=[0.052]),
        )
        assert denied_ingest.status_code == 403
        after = response_json(await client.get(own_chart + "/chart-data", headers=a_headers))
        assert (denied_read.status_code, denied_write.status_code, wrong_tenant.status_code) == (404, 404, 403)
        assert after == before and after["total_batches"] == 1
