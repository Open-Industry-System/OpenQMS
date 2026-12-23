"""PPAP-01–08 acceptance tests for submission identity and production evidence."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.bias import BiasStudy
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.gauge import Gauge
from app.models.iqc_inspection import IqcInspection
from app.models.mes import MESConnection, MESProductionOrder
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch
from app.models.supplier import Supplier, SupplierPPAPElement, SupplierPPAPSubmission
from app.models.user import User
from app.services.version_service import create_cp_version, create_fmea_version
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db, pytest.mark.usefixtures("evidence_origins")]

PPAP = "/api/ppap"
TRIAL = "PV42-TR01"
START = datetime(2026, 11, 20, 0, tzinfo=UTC)
END = datetime(2026, 11, 20, 4, tzinfo=UTC)
PROCESS = "OP20 密封圈装配"
FEATURE = "PC-20 导向套定位间隙"
DRAWING = "B"
BAD_REQUESTS = {400, 403, 409, 422}


@pytest.fixture
async def pump(db):
    suffix = uuid4().hex[:8]
    factory = Factory(code=f"PPAP-{suffix}", name="苏州工厂")
    db.add(factory)
    await db.flush()
    line = ProductLine(code=f"PV42-{suffix}", name="泵阀线", factory_id=factory.id)
    db.add(line)
    await db.flush()
    actors = {}
    for key, name, permission in (
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
        ("viewer", "陈岚", PermissionLevel.VIEW),
    ):
        role = RoleDefinition(role_key=f"ppap-{key}-{suffix}", name_zh=name, name_en=key)
        db.add(role)
        await db.flush()
        user = User(
            username=f"ppap-{key}-{suffix}", display_name=name, legacy_role="viewer",
            password_hash="unused", factory_id=factory.id, role_id=role.id,
        )
        db.add_all([user, RolePermission(role_id=role.id, module=Module.PPAP.value, permission_level=permission)])
        await db.flush()
        await seed_employee_session(db, user)
        db.add_all([
            UserFactory(user_id=user.user_id, factory_id=factory.id),
            UserProductLine(user_id=user.user_id, product_line_code=line.code),
        ])
        actors[key] = user
    suppliers = [
        Supplier(
            supplier_no=f"OR-{suffix}-{index}", name=name, short_name=name,
            factory_id=factory.id, status="approved", created_by=actors["manager"].user_id,
        )
        for index, name in enumerate(("苏州密封件", "无锡密封件"), 1)
    ]
    db.add_all(suppliers)
    await db.flush()
    return line, actors, suppliers


@pytest.fixture
async def ppap_request(db, pump, monkeypatch):
    _, actors, _ = pump
    connection = await db.connection()

    async def request_session():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def accepted(response):
    assert response.status_code in {200, 201}, response.text
    return response.json()


def rejection_mentions(response, *terms):
    assert response.status_code in BAD_REQUESTS, response.text
    assert any(term.casefold() in response.text.casefold() for term in terms), response.text


def expected_fields(record, fields):
    assert {key: record.get(key) for key in fields} == fields


def package_payload(pump, **overrides):
    line, _, suppliers = pump
    return {
        "supplier_id": str(suppliers[0].supplier_id),
        "customer_name": "客户 A",
        "product_line_code": line.code,
        "part_no": "PV-42",
        "part_name": "泵体",
        "submission_level": 3,
        "drawing_revision": DRAWING,
        "manufacturing_site": "苏州装配车间",
        "manufacturing_scope": {"process": "OP20", "tool": "T-20", "cavities": ["C1", "C2"]},
        "submission_direction": "outbound",
        "submission_reason": "initial",
        "customer_requirement_version": "CSR-A-V1",
        "trial_batch_no": TRIAL,
        **overrides,
    }


@pytest.fixture
def draft(ppap_request, pump):
    async def make(**changes):
        return accepted(await ppap_request("engineer", "POST", PPAP, json=package_payload(pump, **changes)))

    return make


def path_for(package):
    return f"{PPAP}/{package['submission_id']}"


def material(package, name):
    row, = [element for element in package["elements"] if name == element["element_name"].split(" (", 1)[0]]
    return row


async def review_material(request, package, name, *, actor="manager", **fields):
    row = material(package, name)
    return await request(actor, "PUT", f"{path_for(package)}/elements/{row['element_id']}", json=fields)


async def transition(request, package, action, actor):
    return await request(actor, "POST", f"{path_for(package)}/transition", json={"action": action})


@pytest.fixture
async def review(draft, db, ppap_request, pump):
    async def begin(target, **changes):
        package = await draft(**changes)
        package_id = UUID(package["submission_id"])
        # Begin in the review stage. The fixture supplies approved peer
        # materials so an unrelated missing row cannot block the case.
        await db.execute(
            update(SupplierPPAPSubmission).where(SupplierPPAPSubmission.submission_id == package_id)
            .values(status="under_review", submission_date=START.date())
        )
        await db.execute(
            update(SupplierPPAPElement)
            .where(
                SupplierPPAPElement.submission_id == package_id,
                SupplierPPAPElement.element_id != UUID(material(package, target)["element_id"]),
            )
            .values(
                status="approved", file_url="https://evidence.example.test/pv42/approved-peer-material",
                reviewed_by=pump[1]["manager"].user_id, reviewed_at=END,
            )
        )
        return accepted(await ppap_request("viewer", "GET", path_for(package)))

    return begin


async def require_evidence_to_block(request, package, name, evidence, *terms):
    attempted = await review_material(
        request, package, name, status="approved", evidence=evidence, file_url=evidence["file_url"],
    )
    if attempted.is_success:
        # An implementation may defer validating a material until the final
        # review gate, where the decision must name the broken evidence.
        attempted = await transition(request, package, "approve", "manager")
    current = accepted(await request("viewer", "GET", path_for(package)))
    assert (attempted.status_code in BAD_REQUESTS, current["status"], current["approved_at"]) == (
        True, "under_review", None,
    ), f"错配证据不得通过评审（{name}，HTTP {attempted.status_code}）：{attempted.text[:300]}"
    rejection_mentions(attempted, *terms)


async def test_ppap01_same_part_number_keeps_supplier_and_customer_records_separate(db, draft, pump, ppap_request):
    line, _, suppliers = pump
    records = [
        await draft(),
        await draft(customer_name="客户 B"),
        await draft(customer_name="本方", supplier_id=str(suppliers[1].supplier_id), submission_direction="inbound"),
    ]
    assert len({row["submission_id"] for row in records}) == len(records)
    associations = zip(records, ("客户 A", "客户 B", "本方"), (suppliers[0], suppliers[0], suppliers[1]), strict=True)
    for row, customer, supplier in associations:
        persisted = accepted(await ppap_request("viewer", "GET", path_for(row)))
        assert (persisted["part_no"], persisted["customer_name"], persisted["supplier_id"]) == (
            "PV-42", customer, str(supplier.supplier_id),
        )
        stored = await db.get(SupplierPPAPSubmission, UUID(row["submission_id"]))
        assert (stored.factory_id, stored.product_line_code) == (line.factory_id, line.code)


@pytest.mark.parametrize("direction", ["outbound", "inbound"])
async def test_ppap01_manufacturing_identity_round_trips(draft, pump, ppap_request, direction):
    fields = {
        "submission_direction": direction,
        "drawing_revision": DRAWING,
        "manufacturing_site": "苏州装配车间",
        "manufacturing_scope": {"process": "OP20", "tool": "T-20", "cavities": ["C1", "C2"]},
        "submission_reason": "initial",
    }
    package = await draft(**fields)
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    expected_fields(current, {**fields, "factory_id": str(pump[0].factory_id)})


@pytest.mark.parametrize(
    ("field", "terms"),
    [
        ("drawing_revision", ("图纸", "版本", "drawing")),
        ("manufacturing_site", ("地点", "manufacturing site")),
        ("manufacturing_scope", ("生产范围", "manufacturing scope")),
        ("submission_reason", ("提交原因", "submission reason")),
    ],
)
async def test_ppap01_incomplete_draft_can_be_read_but_cannot_enter_review(draft, ppap_request, field, terms):
    package = await draft(**{field: None})
    before = accepted(await ppap_request("viewer", "GET", path_for(package)))
    assert before["status"] == "draft"
    response = await transition(ppap_request, package, "submit", "engineer")
    after = accepted(await ppap_request("viewer", "GET", path_for(package)))
    assert (response.status_code in BAD_REQUESTS, after["status"]) == (True, "draft"), response.text[:300]
    rejection_mentions(response, *terms)


@pytest.mark.parametrize(
    ("level", "dispositions"),
    [
        (1, {"零件提交保证书": "submit", "控制计划": "retain", "外观批准报告": "not_applicable"}),
        (3, {"零件提交保证书": "submit", "控制计划": "submit", "外观批准报告": "not_applicable"}),
        (4, {"零件提交保证书": "submit", "控制计划": "retain", "尺寸结果": "submit"}),
    ],
)
async def test_ppap02_customer_checklist_distinguishes_submission_retention_and_applicability(
    draft, ppap_request, level, dispositions,
):
    requirements = [
        {"material": name, "disposition": disposition} for name, disposition in dispositions.items()
    ]
    package = await draft(submission_level=level, customer_material_requirements=requirements)
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    assert current["submission_level"] == level
    actual = {
        "customer_requirement_version": current.get("customer_requirement_version"),
        "dispositions": {key: material(current, key).get("disposition") for key in dispositions},
    }
    assert actual == {"customer_requirement_version": "CSR-A-V1", "dispositions": dispositions}


async def test_ppap02_controlled_master_sample_and_checking_aids_have_distinct_checklist_rows(draft):
    package = await draft()
    names = [row["element_name"] for row in package["elements"]]
    assert any("检具" in name for name in names), names
    assert any("标准样件" in name or "master sample" in name.casefold() for name in names), names


async def test_ppap02_level_one_cannot_approve_missing_required_retained_control_plan(
    db, draft, ppap_request,
):
    package = await draft(submission_level=1, customer_material_requirements=[
        {"material": "零件提交保证书", "disposition": "submit"},
        {"material": "控制计划", "disposition": "retain"},
    ])
    submission = await transition(ppap_request, package, "submit", "engineer")
    if not submission.is_success:
        rejection_mentions(submission, "控制计划", "留存", "retain")
        current = accepted(await ppap_request("viewer", "GET", path_for(package)))
        assert current["status"] == "draft"
        return
    retain_id = UUID(material(package, "控制计划")["element_id"])
    await db.execute(
        update(SupplierPPAPElement)
        .where(
            SupplierPPAPElement.submission_id == UUID(package["submission_id"]),
            SupplierPPAPElement.element_id != retain_id,
        )
        .values(status="approved", file_url="https://evidence.example.test/pv42/approved-peer-material")
    )
    approval = await transition(ppap_request, package, "approve", "manager")
    result = accepted(await ppap_request("viewer", "GET", path_for(package)))
    assert (approval.status_code in BAD_REQUESTS, result["status"]) == (True, "under_review"), approval.text[:300]
    rejection_mentions(approval, "控制计划", "留存", "retain")


async def test_ppap02_level_change_preserves_material_identity_and_evidence(draft, ppap_request):
    package = await draft(submission_level=3)
    before = material(package, "控制计划")
    file_url = "https://evidence.example.test/pv42/cp-v1"
    updated = accepted(await review_material(ppap_request, package, "控制计划", file_url=file_url))
    assert updated["file_url"] == file_url
    after = accepted(await ppap_request("engineer", "PUT", path_for(package), json={"submission_level": 1}))
    row = material(after, "控制计划")
    assert after["submission_level"] == 1
    assert (row["element_id"], row["file_url"]) == (before["element_id"], file_url)
    assert row.get("disposition") == "retain", "改变对客清单后，适用控制计划仍须留存备查"


async def test_ppap03_cannot_confirm_not_applicable_without_reason(draft, ppap_request):
    package = await draft(submission_level=1)
    before = material(package, "外观批准报告")
    result = await review_material(ppap_request, package, "外观批准报告", status="not_applicable")
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    assert (result.status_code in BAD_REQUESTS, material(current, "外观批准报告")["status"]) == (
        True, before["status"],
    ), result.text
    rejection_mentions(result, "原因", "reason")


async def test_ppap03_authorized_reviewer_can_record_nonapplicability(draft, ppap_request, pump):
    package = await draft(submission_level=1)
    result = accepted(await review_material(
        ppap_request, package, "外观批准报告", status="not_applicable", notes="图纸 B 未将泵体指定为外观件",
    ))
    assert result["status"] == "not_applicable"
    assert result["reviewed_by"] == str(pump[1]["manager"].user_id)
    assert result["reviewed_at"]
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    expected_fields(material(current, "外观批准报告"), {
        "status": "not_applicable", "notes": "图纸 B 未将泵体指定为外观件",
    })


async def test_ppap03_editor_cannot_record_authorized_nonapplicability(draft, ppap_request):
    package = await draft(submission_level=1)
    result = await review_material(
        ppap_request, package, "外观批准报告", actor="engineer",
        status="not_applicable", notes="图纸 B 未将泵体指定为外观件",
    )
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    row = material(current, "外观批准报告")
    assert (result.status_code, row["status"], row["reviewed_by"]) == (403, "pending", None), result.text


@pytest.mark.parametrize("waiver_state", ["missing", "expired", "wrong_revision", "valid"])
async def test_ppap03_customer_required_material_needs_valid_customer_waiver(review, ppap_request, waiver_state):
    subject = "外观批准报告"
    package = await review(subject, customer_material_requirements=[{"material": subject, "disposition": "submit"}])
    waiver = {
        "reference": "CUSTOMER-A-W-42", "customer_name": "客户 A", "authorized_by": "Customer A QE",
        "part_no": "PV-42", "drawing_revision": "A" if waiver_state == "wrong_revision" else DRAWING,
        "scope": subject, "valid_until": "2024-01-01" if waiver_state == "expired" else "2099-01-01",
    }
    response = await review_material(
        ppap_request, package, subject, status="not_applicable", notes="申请客户豁免",
        customer_waiver=None if waiver_state == "missing" else waiver,
    )
    if response.is_success:
        response = await transition(ppap_request, package, "approve", "manager")
    current = accepted(await ppap_request("viewer", "GET", path_for(package)))
    if waiver_state == "valid":
        assert response.is_success, response.text
        expected_fields(material(current, subject), {"customer_waiver": waiver})
    else:
        assert response.status_code in BAD_REQUESTS, response.text
        assert current["status"] == "under_review"
        assert current["approved_at"] is None
        if waiver_state == "expired":
            rejection_mentions(response, "过期", "失效", "expired")
        elif waiver_state == "wrong_revision":
            rejection_mentions(response, "版本", "revision")


@pytest.fixture
async def trial_order(db, pump):
    line, actors, _ = pump
    connection = MESConnection(
        name="苏州试生产工单", connector_type="mock", product_line_code=line.code,
        factory_id=line.factory_id, created_by=actors["engineer"].user_id,
    )
    db.add(connection)
    await db.flush()
    order = MESProductionOrder(
        connection_id=connection.connection_id, order_no=TRIAL, product_line_code=line.code,
        factory_id=line.factory_id, product_model="PV-42", process_route="PV42-OP10-OP30-V1",
        planned_qty=300, actual_qty=300, status="completed", started_at=START, completed_at=END,
        mes_raw_data={"tool": "T-20", "cavities": ["C1", "C2"], "units_per_hour": 75},
    )
    db.add(order)
    await db.flush()
    return {
        "file_url": "https://evidence.example.test/pv42/production/tr01-v1",
        "order_id": str(order.order_id), "batch_no": TRIAL, "sample_origin": "production",
        "process_version": order.process_route, "manufacturing_site": "苏州装配车间",
        "tool": "T-20", "cavities": ["C1", "C2"], "actual_qty": order.actual_qty,
        "units_per_hour": 75, "sample_ids": ["TR01-C1-01", "TR01-C2-01"],
    }


async def assert_persisted_evidence(request, package, subject, evidence):
    updated = accepted(await review_material(
        request, package, subject, status="in_review", evidence=evidence, file_url=evidence["file_url"],
    ))
    assert updated["file_url"] == evidence["file_url"]
    result = accepted(await request("viewer", "GET", path_for(package)))
    expected_fields(material(result, subject), {"evidence": evidence})


async def test_ppap04_trial_samples_point_to_order_and_production_conditions(draft, ppap_request, trial_order):
    await assert_persisted_evidence(ppap_request, await draft(), "样件", trial_order)


@pytest.mark.parametrize(
    ("override", "terms"),
    [
        ({"sample_origin": "laboratory"}, ("实验室", "试生产", "production")),
        ({"tool": "T-21"}, ("工装", "tool")),
        ({"cavities": ["C1"], "sample_ids": ["TR01-C1-01"]}, ("型腔", "cavity", "cavities")),
        ({"actual_qty": 5}, ("产量", "数量", "quantity", "sample size")),
    ],
    ids=["laboratory-parts", "wrong-tool", "missing-cavity", "insufficient-quantity"],
)
async def test_ppap04_trial_scope_mismatch_blocks_review(review, ppap_request, trial_order, override, terms):
    package = await review("样件")
    await require_evidence_to_block(ppap_request, package, "样件", {**trial_order, **override}, *terms)


@pytest.fixture
async def upstream_versions(db, pump):
    line, actors, _ = pump
    manager = actors["manager"].user_id
    pfmea = FMEADocument(
        document_no=f"PFMEA-{line.code}", title="PV42 PFMEA", fmea_type="PFMEA",
        product_line_code=line.code, factory_id=line.factory_id, status="approved", approved_by=manager,
    )
    db.add(pfmea)
    await db.flush()
    pfmea_v1 = await create_fmea_version(db, pfmea, "approve", "初始方案", manager)
    pfmea_v2 = await create_fmea_version(db, pfmea, "approve", "修订 OP20", manager)
    plan = ControlPlan(
        document_no=f"CP-{line.code}", title="PV42 控制计划", part_no="PV-42", drawing_rev=DRAWING,
        fmea_ref_id=pfmea.fmea_id, source_fmea_version_id=pfmea_v1.version_id,
        product_line_code=line.code, factory_id=line.factory_id, status="approved", approved_by=manager,
    )
    plan.items = [
        ControlPlanItem(
            factory_id=line.factory_id, step_no="OP20", process_name=PROCESS, characteristic_no=number,
            evaluation_method=method, specification_tolerance=specification,
        )
        for number, method, specification in (
            ("PC-20", "位移量仪", "≤ 0.10 mm"),
            ("SC-20", "到位检具", "密封圈完整入槽"),
        )
    ]
    db.add(plan)
    await db.flush()
    correct = await create_cp_version(db, plan, "approve", "批准试产", manager, pfmea_v1.version_id)
    plan.drawing_rev = "A"
    old_drawing = await create_cp_version(db, plan, "approve", "旧图纸审批记录", manager, pfmea_v1.version_id)
    plan.drawing_rev = DRAWING
    plan.status = "draft"
    unreviewed = await create_cp_version(db, plan, "create", "待评审", manager, pfmea_v1.version_id)
    return {
        "control_plan": {
            "file_url": "https://evidence.example.test/pv42/cp-v1", "control_plan_version_id": str(correct.version_id),
            "pfmea_version_id": str(pfmea_v1.version_id), "flow_version": "PV42-FLOW-V1",
            "operation": "OP20", "characteristic_ids": ["SC-20", "PC-20"],
        },
        "old_drawing": str(old_drawing.version_id), "unreviewed": str(unreviewed.version_id),
        "other_pfmea": str(pfmea_v2.version_id),
    }


async def test_ppap05_keeps_versioned_op20_evidence_and_characteristics(draft, ppap_request, upstream_versions):
    await assert_persisted_evidence(ppap_request, await draft(), "控制计划", upstream_versions["control_plan"])


async def test_ppap05_locked_reviewed_plan_can_be_cited_before_customer_release(draft, ppap_request, upstream_versions):
    evidence = {**upstream_versions["control_plan"], "release_status": "awaiting_customer_approval", "locked": True}
    await assert_persisted_evidence(ppap_request, await draft(), "控制计划", evidence)


@pytest.mark.parametrize(
    ("source", "key", "terms"),
    [
        ("old_drawing", "control_plan_version_id", ("图纸", "drawing")),
        ("unreviewed", "control_plan_version_id", ("草稿", "待评审", "draft")),
        ("other_pfmea", "pfmea_version_id", ("PFMEA", "版本")),
    ],
)
async def test_ppap05_wrong_source_version_blocks_review(review, ppap_request, upstream_versions, source, key, terms):
    package = await review("控制计划")
    evidence = {**upstream_versions["control_plan"], key: upstream_versions[source]}
    await require_evidence_to_block(ppap_request, package, "控制计划", evidence, *terms)


@pytest.fixture
async def measurement_evidence(db, pump):
    line, actors, _ = pump
    manager = actors["manager"].user_id
    scope = {"factory_id": line.factory_id, "product_line_code": line.code}
    chart = InspectionCharacteristic(
        ic_code=f"SPC-{line.code}", factory_id=line.factory_id, product_line=line.code, process_name=PROCESS,
        characteristic_name=FEATURE, spec_lower=0, spec_upper=0.10,
        chart_type="xbar_r", subgroup_size=3, control_limits_locked=True, created_by_id=manager,
    )
    gauges = [
        Gauge(
            gauge_no=f"{line.code}-{index}", name=name, status=status, resolution=0.001,
            next_calibration_date=due, created_by=manager, **scope,
        )
        for index, (name, status, due) in enumerate(
            (("PC-20 位移量仪", "active", date(2027, 1, 31)), ("旧位移量仪", "expired", date(2026, 10, 31))),
        )
    ]
    db.add_all([chart, *gauges])
    await db.flush()
    studies = [
        BiasStudy(
            study_no=f"BIAS-{gauge.gauge_no}", title=gauge.name, gauge_id=gauge.gauge_id,
            characteristic_name=FEATURE, reference_value=0.05, unit="mm", status="accepted",
            spc_characteristic_id=chart.ic_id, accepted_by=manager, created_by=manager, **scope,
        )
        for gauge in gauges
    ]
    limit = ControlLimitSnapshot(
        ic_id=chart.ic_id, factory_id=line.factory_id, ucl=0.0623, lcl=0.0377, cl=0.05,
        r_ucl=0.0309, r_lcl=0, r_cl=0.012, version_no=1, is_active=True, is_locked=True,
    )
    batches = [
        SampleBatch(ic_id=chart.ic_id, factory_id=line.factory_id, batch_no=batch, sampled_at=START, subgroup_size=3)
        for batch in (TRIAL, "PV42-DIFFERENT-LOT")
    ]
    db.add_all([*studies, limit, *batches])
    await db.flush()
    return {
        "msa": {
            "file_url": "https://evidence.example.test/pv42/msa-pc20-v1", "study_id": str(studies[0].study_id),
            "gauge_id": str(gauges[0].gauge_id), "method": "位移量仪", "unit": "mm",
            "study_version": 1, "status": "accepted",
        },
        "expired_msa": {"study_id": str(studies[1].study_id), "gauge_id": str(gauges[1].gauge_id)},
        "spc": {
            "file_url": "https://evidence.example.test/pv42/spc-pc20-r1", "spc_characteristic_id": str(chart.ic_id),
            "batch_id": str(batches[0].batch_id), "batch_no": TRIAL, "sample_window": [START.isoformat(), END.isoformat()],
            "control_limit_version_id": str(limit.snapshot_id), "capability_criterion_version": "PV42-PC20-CAP-V1",
            "spec_upper": 0.10, "capability_index": "CPU", "value": 1.467, "status": "accepted",
        },
        "wrong_batch": {"batch_id": str(batches[1].batch_id), "batch_no": batches[1].batch_no},
    }


@pytest.mark.parametrize(("subject", "category"), [("测量系统分析", "msa"), ("初始过程研究", "spc")])
async def test_ppap06_persists_applicable_measurement_evidence(draft, ppap_request, measurement_evidence, subject, category):
    await assert_persisted_evidence(ppap_request, await draft(), subject, measurement_evidence[category])


async def test_ppap06_accepts_customer_defined_attribute_conformance_without_a_numeric_capability_index(
    draft, ppap_request,
):
    evidence = {
        "file_url": "https://evidence.example.test/pv42/sc20-conformance",
        "characteristic_id": "SC-20", "batch_no": TRIAL, "inspected_count": 300, "nonconforming_count": 0,
        "criterion_version": "PV42-SC20-ATTRIBUTE-V1", "customer_authorization": "CUSTOMER-A-ATTR-42",
        "criterion": "300 件全检均为装配到位",
    }
    await assert_persisted_evidence(ppap_request, await draft(), "初始过程研究", evidence)


@pytest.mark.parametrize(
    ("subject", "category", "alternative", "override", "terms"),
    [
        ("测量系统分析", "msa", None, {"method": "塞规通止"}, ("方法", "量测", "method")),
        ("测量系统分析", "msa", "expired_msa", {}, ("失准", "校准", "量具", "calibration")),
        ("初始过程研究", "spc", "wrong_batch", {}, ("试产", "批次", "batch")),
        ("初始过程研究", "spc", None, {"status": "pending_evaluation"}, ("待评估", "未判定", "pending")),
    ],
    ids=["old-method", "out-of-calibration", "incorrect-trial-batch", "capability-pending"],
)
async def test_ppap06_rejects_inapplicable_or_inconclusive_evidence(
    review, ppap_request, measurement_evidence, subject, category, alternative, override, terms,
):
    package = await review(subject)
    evidence = {**measurement_evidence[category], **measurement_evidence.get(alternative, {}), **override}
    await require_evidence_to_block(ppap_request, package, subject, evidence, *terms)


DIMENSIONS = {
    "file_url": "https://evidence.example.test/pv42/dimensions-b",
    "drawing_revision": DRAWING,
    "measurements": [
        {"dimension": "DIM-07", "sample_id": "TR01-C1-01", "unit": "mm", "limits": [7.90, 8.10], "value": 8.03},
        {"dimension": "DIM-07", "sample_id": "TR01-C2-01", "unit": "mm", "limits": [7.90, 8.10], "value": 8.05},
    ],
}
PERFORMANCE = {
    "file_url": "https://evidence.example.test/pv42/performance-b",
    "specification_version": "PV42-OP30-AIRTIGHT-B", "sample_id": "TR01-C2-01",
    "laboratory": "LAB-A", "lab_scope": ["airtightness"], "method": "airtightness", "report_no": "LAB-A-2026-20",
}


@pytest.mark.parametrize(
    ("subject", "evidence"), [("尺寸结果", DIMENSIONS), ("材料/性能试验结果", PERFORMANCE)],
)
async def test_ppap07_controlled_result_keeps_requirement_and_sample(draft, ppap_request, subject, evidence):
    await assert_persisted_evidence(ppap_request, await draft(), subject, evidence)


@pytest.mark.parametrize(
    ("subject", "source", "override", "terms"),
    [
        ("尺寸结果", DIMENSIONS, {"measurements": []}, ("尺寸", "dimension")),
        ("尺寸结果", DIMENSIONS, {"drawing_revision": "A"}, ("图纸", "drawing")),
        ("尺寸结果", DIMENSIONS, {"measurements": [
            DIMENSIONS["measurements"][0], {**DIMENSIONS["measurements"][1], "value": 8.11},
        ]}, ("超限", "不合格", "out of spec")),
        ("材料/性能试验结果", PERFORMANCE, {"lab_scope": ["hardness"]}, ("资质", "实验室", "laboratory", "lab scope")),
    ],
    ids=["missing-dimension", "wrong-drawing", "one-sample-out-of-spec", "lab-out-of-scope"],
)
async def test_ppap07_unverified_measurement_or_lab_blocks_acceptance(review, ppap_request, subject, source, override, terms):
    await require_evidence_to_block(ppap_request, await review(subject), subject, {**source, **override}, *terms)


@pytest.fixture
async def purchased_part(db, pump, draft):
    line, actors, suppliers = pump
    approvals = []
    for supplier in suppliers:
        item = await draft(
            part_no="PV42-SEAL", part_name="密封圈", supplier_id=str(supplier.supplier_id),
            submission_direction="inbound", customer_name="本方", submission_level=1,
        )
        await db.execute(
            update(SupplierPPAPSubmission).where(SupplierPPAPSubmission.submission_id == UUID(item["submission_id"]))
            .values(status="approved", approved_by=actors["manager"].user_id, approved_at=END)
        )
        approvals.append(item["submission_id"])
    inspection = IqcInspection(
        inspection_no=f"IQC-{line.code}", supplier_id=suppliers[0].supplier_id, part_no="PV42-SEAL",
        lot_no="SEAL-L12", lot_qty=300, sample_qty=20, inspection_result="pass", status="completed",
        inspected_by=actors["manager"].user_id, factory_id=line.factory_id, product_line_code=line.code,
    )
    db.add(inspection)
    await db.flush()
    return {
        "expected": {
            "file_url": "https://evidence.example.test/pv42/purchased-parts", "part_no": "PV42-SEAL",
            "supplier_id": str(suppliers[0].supplier_id), "installation_batch": TRIAL, "drawing_revision": DRAWING,
            "manufacturing_site": "苏州密封件车间", "record_type": "ppap", "approval_id": approvals[0],
        },
        "other_source": {"approval_id": approvals[1]},
        "iqc": {"record_type": "iqc_inspection", "approval_id": str(inspection.inspection_id)},
    }


async def test_ppap08_right_purchased_part_approval_can_be_traced(draft, ppap_request, purchased_part):
    await assert_persisted_evidence(ppap_request, await draft(), "客户特殊要求", purchased_part["expected"])


@pytest.mark.parametrize("wrong_source", ["other_source", "iqc"])
async def test_ppap08_wrong_purchased_source_cannot_be_substituted(review, ppap_request, purchased_part, wrong_source):
    package = await review(
        "客户特殊要求",
        customer_material_requirements=[{"material": "客户特殊要求", "disposition": "submit"}],
    )
    evidence = {**purchased_part["expected"], **purchased_part[wrong_source]}
    await require_evidence_to_block(ppap_request, package, "客户特殊要求", evidence, "外购", "供应商", "approval", "supplier")
