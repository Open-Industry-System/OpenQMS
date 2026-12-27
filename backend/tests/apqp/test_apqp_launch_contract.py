"""APQP-08–12: verify trial evidence, customer release, and launch exit."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrResult, GrrStudy
from app.models.mes import MESConnection, MESProductionOrder, MESScrapRecord
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch, SampleValue
from app.models.supplier import Supplier, SupplierPPAPElement, SupplierPPAPSubmission
from app.models.user import User
from app.services.version_service import create_cp_version
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PROJECTS = "/api/apqp-projects"
CUSTOMER = "客户 A"
DRAWING = "B"
SITE = "苏州工厂泵阀线"
PART = "PV-42"
TRIAL = "PV42-TR01"
TOOL = "T-20"
START = datetime(2026, 11, 20, 0, tzinfo=UTC)
END = START + timedelta(hours=4)
COMPLETION = END + timedelta(days=5)
DENIED = {400, 409, 422}


@dataclass(frozen=True)
class LaunchScope:
    line: ProductLine
    engineer: User
    manager: User
    viewer: User
    receiver: User


@pytest.fixture
async def launch_scope(db, default_factory):
    suffix = uuid4().hex[:8]
    line = ProductLine(code=f"PV42-{suffix}", name="泵阀线", factory_id=default_factory.id)
    db.add(line)
    await db.flush()
    accounts = []
    for label, name, level in (
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
        ("viewer", "陈岚", PermissionLevel.VIEW),
        ("receiver", "韩工", PermissionLevel.VIEW),
    ):
        key = f"apqp-launch-{label}-{suffix}"
        role = RoleDefinition(role_key=key, name_zh=name, name_en=label)
        db.add(role)
        await db.flush()
        user = User(
            username=key, display_name=name, password_hash="unused",
            factory_id=line.factory_id, role_id=role.id, legacy_role=label,
        )
        db.add_all((user, RolePermission(role_id=role.id, module=Module.PLANNING, permission_level=level)))
        await db.flush()
        await seed_employee_session(db, user)
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
        accounts.append(user)
    await db.flush()
    return LaunchScope(line, *accounts)


@pytest.fixture
async def request_as(db, launch_scope, monkeypatch):
    connection = await db.connection()

    async def request_session():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://apqp-launch-test") as client:
        async def send(role, method, url, **kwargs):
            user = getattr(launch_scope, role)
            token = employee_token({"sub": str(user.user_id)})
            return await client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def body(response):
    assert response.status_code == 200, response.text
    return response.json()


def project_path(project):
    return f"{PROJECTS}/{project.project_id}"


@pytest.fixture
def seed_project(db, launch_scope, control_plans):
    async def seed(phase, *, ppap=None, control_plan=None):
        line = launch_scope.line
        prior_completion = {
            f"phase_{number}_completed_at": START - timedelta(days=6 - number)
            for number in range(1, phase)
        }
        plan = control_plan or control_plans[0]
        project = APQPProject(
            project_code=f"APQP-LAUNCH-{uuid4().hex[:12]}",
            project_name="PV-42 泵体量产准备",
            product_name="PV-42 泵体",
            product_line_code=line.code,
            factory_id=line.factory_id,
            customer_name=CUSTOMER,
            created_by=launch_scope.engineer.user_id,
            current_phase=phase,
            target_sop_date=date(2026, 12, 28),
            control_plan_id=plan.cp_id,
            ppap_submission_id=ppap.submission_id if ppap else None,
            **prior_completion,
        )
        db.add(project)
        await db.flush()
        return project

    return seed


@pytest.fixture
def seed_ppap(db, launch_scope):
    async def seed(status="approved", *, customer=CUSTOMER, part=PART):
        line = launch_scope.line
        supplier = Supplier(
            supplier_no=f"PV42-SEAL-{uuid4().hex[:8]}", name="苏州密封圈厂",
            short_name="苏密", factory_id=line.factory_id, created_by=launch_scope.manager.user_id,
        )
        db.add(supplier)
        await db.flush()
        ppap = SupplierPPAPSubmission(
            ppap_no=f"PPAP-PV42-{uuid4().hex[:9]}",
            supplier_id=supplier.supplier_id, factory_id=line.factory_id, product_line_code=line.code,
            part_no=part, part_name="泵体", submission_level=3, status=status,
            revision=1, customer_name=customer, submission_date=START.date(),
            drawing_revision=DRAWING, trial_batch_no=TRIAL, customer_requirement_version="CSR-A-V1",
            approved_by=launch_scope.manager.user_id if status == "approved" else None,
            approved_at=END if status == "approved" else None,
            rejection_reason="验证未覆盖量产范围" if status == "rejected" else None,
            created_by=launch_scope.engineer.user_id,
        )
        db.add(ppap)
        await db.flush()
        return ppap

    return seed


@pytest.fixture
async def control_plans(db, launch_scope):
    line = launch_scope.line
    manager_id = launch_scope.manager.user_id
    plan = ControlPlan(
        document_no=f"CP-{line.code}", title="PV-42 泵体量产控制计划", part_no=PART,
        drawing_rev="A", factory_id=line.factory_id, product_line_code=line.code,
        status="approved", phase="production", approved_at=START, approved_by=manager_id,
    )
    db.add(plan)
    await db.flush()
    db.add_all([
        ControlPlanItem(
            cp_id=plan.cp_id, factory_id=line.factory_id, step_no=operation, characteristic_no=characteristic,
            evaluation_method=method, reaction_plan=reaction, sort_order=index,
        )
        for index, (operation, characteristic, method, reaction) in enumerate((
            ("OP20", "SC-20", "到位检具", "暂停装配、隔离受影响批次"),
            ("OP20", "PC-20", "位移量仪", "停用工装、复测后复核"),
            ("OP30", "SC-30", "气密检具", "隔离批次、按加强计划复查"),
        ))
    ])
    await db.flush()
    old = await create_cp_version(db, plan, "approve", "旧图纸 A 版", manager_id)
    plan.drawing_rev = DRAWING
    await db.flush()
    applicable = await create_cp_version(db, plan, "approve", "现行图纸 B 版", manager_id)
    return plan, applicable, old


async def submit_and_approve(request_as, project, evidence):
    # Stage evidence has no dedicated product endpoint. Supply the proposed
    # structured fields through real project editing, then exercise the gate.
    for method, url, payload, actor in (
        ("PUT", project_path(project), {"stage_evidence": evidence}, "engineer"),
        ("POST", f"{project_path(project)}/transition", {"action": "submit_gate"}, "engineer"),
    ):
        response = await request_as(actor, method, url, json=payload)
        if response.status_code in DENIED:
            return response
        body(response)

    return await request_as("manager", "POST", f"{project_path(project)}/transition", json={
        "action": "approve_gate",
        "comments": "已复核本阶段提交的受控材料",
    })


async def approval_history(request_as, project, phase):
    detail = body(await request_as("viewer", "GET", project_path(project)))
    entry, = [
        event for event in detail["gate_history"]
        if event["phase"] == phase and event["action"] == "approve"
    ]
    return detail, entry.get("stage_evidence") or {}


async def assert_gate_blocked(db, request_as, project, phase, response, *reason):
    current = body(await request_as("viewer", "GET", project_path(project)))
    transitions = (await db.scalars(select(AuditLog).where(
        AuditLog.table_name == "apqp_projects", AuditLog.record_id == project.project_id,
        AuditLog.action == "TRANSITION",
    ))).all()
    successful_approvals = [row for row in transitions if (row.changed_fields or {}).get("action") == "approve_gate"]
    assert (
        response.status_code in DENIED,
        current["current_phase"],
        current["project_status"],
        current[f"phase_{phase}_completed_at"],
        len(successful_approvals),
    ) == (True, phase, "active", None, 0), f"门禁应拦截且不留下成功审批审计，实际 HTTP {response.status_code}"
    assert any(term.casefold() in response.text.casefold() for term in reason), response.text


@pytest.fixture
def seed_trial(db, launch_scope):
    async def seed(good_quantity=360, *, tool=TOOL, kind="production_trial", route="PV42-FLOW-V1/OP20/OP30"):
        line = launch_scope.line
        connection = MESConnection(
            name="PV42 试产数据源", connector_type="mock", product_line_code=line.code,
            factory_id=line.factory_id, created_by=launch_scope.engineer.user_id,
        )
        db.add(connection)
        await db.flush()
        order = MESProductionOrder(
            connection_id=connection.connection_id, order_no=TRIAL, product_model=PART,
            process_route=route, planned_qty=400, actual_qty=400, status="completed",
            started_at=START, completed_at=END, product_line_code=line.code, factory_id=line.factory_id,
            mes_raw_data={
                "batch_no": TRIAL, "tool_id": tool, "run_kind": kind, "drawing_revision": DRAWING,
                "sample_ids": ["PV42-TR01-001", "PV42-TR01-200", "PV42-TR01-400"],
            },
        )
        db.add(order)
        await db.flush()
        db.add(MESScrapRecord(
            connection_id=connection.connection_id, external_id=f"{TRIAL}-scrap",
            order_id=order.order_id, order_no=order.order_no, factory_id=line.factory_id,
            equipment_code=tool, defect_type="气密超限", defect_qty=400 - good_quantity,
            total_qty=400, recorded_at=END, product_line_code=line.code,
        ))
        await db.flush()
        return {
            "order_id": str(order.order_id), "batch_no": TRIAL,
            "drawing_revision": DRAWING, "required_process_route": "PV42-FLOW-V1/OP20/OP30",
            "required_tool_id": TOOL, "minimum_good_units_per_hour": 85,
            "sample_ids": order.mes_raw_data["sample_ids"],
        }

    return seed


async def seed_chart(db, launch_scope, process, characteristic, *, chart_type="xbar_r"):
    line = launch_scope.line
    chart = InspectionCharacteristic(
        ic_code=f"APQP-{uuid4().hex}", product_line=line.code, factory_id=line.factory_id,
        process_name=process, characteristic_name=characteristic, spec_lower=0,
        spec_upper=0.1 if chart_type == "xbar_r" else 1.0,
        chart_type=chart_type, subgroup_size=3 if chart_type == "xbar_r" else 1,
        control_limits_locked=True, created_by_id=launch_scope.engineer.user_id,
    )
    db.add(chart)
    await db.flush()
    return chart


async def seed_attribute_batch(db, chart, batch_no, when, defects, inspected):
    batch = SampleBatch(
        ic_id=chart.ic_id, factory_id=chart.factory_id, batch_no=batch_no,
        sampled_at=when, subgroup_size=inspected, inspected_count=inspected,
        defect_count=defects, is_locked=False,
    )
    db.add(batch)
    await db.flush()
    return batch


@pytest.fixture
async def measurement_sources(db, launch_scope, control_plans):
    line = launch_scope.line
    manager_id = launch_scope.manager.user_id
    chart = await seed_chart(db, launch_scope, "OP20 密封圈装配", "PC-20 导向套定位间隙")
    chart.unit = "mm"
    chart.spec_lower = None
    chart.capability_criterion = {"version": "PC20-CAP-V1", "index": "cpu", "threshold": 1.33, "minimum_sample_count": 6}
    limit = ControlLimitSnapshot(
        ic_id=chart.ic_id, factory_id=line.factory_id, ucl=0.0623, lcl=0.0377, cl=0.0500,
        r_ucl=0.0309, r_lcl=0.0, r_cl=0.012, version_no=1, is_active=True, is_locked=True,
        baseline_evidence={"control_plan_version_ids": [str(control_plans[1].version_id)]},
    )
    batches = [
        SampleBatch(ic_id=chart.ic_id, factory_id=line.factory_id, batch_no=TRIAL,
                    sampled_at=START + timedelta(minutes=minute), subgroup_size=3, is_locked=False)
        for minute in (0, 15)
    ]
    batch = batches[0]
    db.add_all((limit, *batches))
    await db.flush()
    db.add_all(
        SampleValue(batch_id=source.batch_id, factory_id=line.factory_id, sequence_no=i, value=value)
        for source in batches for i, value in enumerate((0.044, 0.050, 0.056), 1)
    )
    gauges = []
    studies = []
    for index, (calibration_result, due) in enumerate((
        ("passed", date(2027, 3, 1)),
        ("failed", date(2026, 11, 19)),
    )):
        gauge = Gauge(
            gauge_no=f"{line.code}-GAUGE-{index}", name="PC-20 位移量仪", resolution=0.001,
            status="active" if index == 0 else "expired", next_calibration_date=due,
            product_line_code=line.code, factory_id=line.factory_id, created_by=manager_id,
        )
        db.add(gauge)
        await db.flush()
        db.add(GaugeCalibration(
            gauge_id=gauge.gauge_id, factory_id=line.factory_id, calibration_date=date(2026, 10, 30),
            result=calibration_result, next_calibration_date=due,
        ))
        study = GrrStudy(
            study_no=f"{line.code}-GRR-{index}", title="PC-20 位移测量 GR&R",
            gauge_id=gauge.gauge_id, spc_characteristic_id=chart.ic_id,
            characteristic_name="PC-20 导向套定位间隙", unit="mm", study_date=date(2026, 11, 2),
            status="accepted", accepted_by=manager_id, created_by=manager_id,
            product_line_code=line.code, factory_id=line.factory_id,
        )
        db.add(study)
        await db.flush()
        db.add(GrrResult(
            study_id=study.study_id, factory_id=line.factory_id, ev=0.001, av=0.002,
            grr=0.0022, pv=0.028, tv=0.0281, ndc=17, grr_percent_tol=2.2,
            grr_percent_tv=7.83, ev_percent=3.56, av_percent=7.12, pv_percent=99.64,
            conclusion="acceptable",
        ))
        gauges.append(gauge)
        studies.append(study)
    wrong_chart = await seed_chart(db, launch_scope, "OP30 气密检查", "SC-30 气密性能")
    wrong_limit = ControlLimitSnapshot(
        ic_id=wrong_chart.ic_id, factory_id=line.factory_id, cl=0.050, ucl=0.080, lcl=0.020,
        version_no=1, is_active=True, is_locked=True,
    )
    wrong_batch = SampleBatch(
        ic_id=wrong_chart.ic_id, factory_id=line.factory_id, batch_no=TRIAL,
        sampled_at=START, subgroup_size=3, is_locked=True,
    )
    db.add_all((wrong_limit, wrong_batch))
    await db.flush()
    attr_chart = await seed_chart(db, launch_scope, "OP20 密封圈装配", "SC-20 密封圈装配到位", chart_type="p")
    attr_chart.capability_criterion = {"version": "SC20-ATTR-V1", "method": "batch_conformance",
                                      "customer_authorization": "CUSTOMER-A-ATTR-42", "minimum_sample_count": 1}
    conformance = await seed_attribute_batch(db, attr_chart, TRIAL, START, 0, 300)
    return {
        "msa": {
            "study_id": str(studies[0].study_id), "gauge_id": str(gauges[0].gauge_id),
            "operation": "OP20", "characteristic_id": "PC-20", "method": "位移量仪", "unit": "mm",
            "expiry_date": "2027-03-01",
        },
        "expired_gauge": {
            "study_id": str(studies[1].study_id), "gauge_id": str(gauges[1].gauge_id),
            "expiry_date": "2026-11-19",
        },
        "capability": {
            "spc_characteristic_id": str(chart.ic_id), "control_limit_version_id": str(limit.snapshot_id),
            "batch_id": str(batch.batch_id), "batch_no": TRIAL, "operation": "OP20", "characteristic_id": "PC-20",
            "unit": "mm", "spec_upper": 0.1, "status": "accepted",
            "criterion_version": "PC20-CAP-V1",
        },
        "other_process": {
            "spc_characteristic_id": str(wrong_chart.ic_id), "control_limit_version_id": str(wrong_limit.snapshot_id),
            "batch_id": str(wrong_batch.batch_id), "operation": "OP30",
        },
        "attribute": {
            "spc_characteristic_id": str(attr_chart.ic_id), "batch_id": str(conformance.batch_id),
            "batch_no": TRIAL, "operation": "OP20", "characteristic_id": "SC-20",
            "criterion_version": "SC20-ATTR-V1", "customer_authorization": "CUSTOMER-A-ATTR-42",
            "inspected_count": 300, "nonconforming_count": 0,
        },
    }


@pytest.fixture
def seed_customer_decision(db, launch_scope):
    async def seed(ppap, *, status="approved", revision=DRAWING, site=SITE, receipt_no="CSR-A-PV42-APPROVAL"):
        receipt = None
        if receipt_no:
            receipt = SupplierPPAPElement(
                submission_id=ppap.submission_id, element_no=3, element_name="客户批准回执",
                sort_order=3, status="approved", reviewed_by=launch_scope.manager.user_id,
                reviewed_at=END, file_url=f"https://controlled.example.test/pv42/{receipt_no}.pdf",
                source_version=receipt_no, evidence_revision=ppap.revision,
            )
            db.add(receipt)
            await db.flush()
        decision = {
            "submission_id": str(ppap.submission_id),
            "submission_revision": ppap.revision,
            "customer_name": ppap.customer_name,
            "part_no": ppap.part_no,
            "drawing_revision": revision,
            "manufacturing_site": site,
            "status": status,
            "production_scope": "PV-42 Rev.B T-20 量产" if status == "approved" else "试产批次",
        }
        if receipt:
            decision.update(receipt_no=receipt_no, evidence_id=str(receipt.element_id))
        if status == "interim_approved":
            decision.update(batch_no=TRIAL, quantity_limit=120, expires_at="2026-12-20T18:00:00+08:00")
        return decision

    return seed


@pytest.fixture
def trial_ready(db, seed_trial, seed_ppap, seed_customer_decision, measurement_sources, control_plans):
    async def assemble(trial=None):
        ppap = await seed_ppap()
        reports = []
        for number, name, filename in ((9, "尺寸结果", "DIM-PV42-TR01"), (10, "性能结果", "LEAK-PV42-TR01")):
            report = SupplierPPAPElement(
                submission_id=ppap.submission_id, element_no=number, element_name=name,
                sort_order=number, status="approved", file_url=f"https://controlled.example.test/{filename}.pdf",
                source_version=filename, evidence_revision=ppap.revision,
            )
            db.add(report)
            reports.append(report)
        await db.flush()
        return ppap, {
            "project_scope": {"part_no": PART, "drawing_revision": DRAWING, "manufacturing_site": SITE},
            "trial": trial if trial is not None else await seed_trial(),
            "msa": measurement_sources["msa"],
            "initial_capability": measurement_sources["capability"],
            "attribute_conformance": measurement_sources["attribute"],
            "customer_approval_required": True,
            "customer_requirements_version": "CSR-A-V1",
            "customer_decision": await seed_customer_decision(ppap),
            "control_plan_version_id": str(control_plans[1].version_id),
            "dimensional_report": {
                "evidence_id": str(reports[0].element_id), "drawing_revision": DRAWING, "status": "accepted",
            },
            "performance_report": {
                "evidence_id": str(reports[1].element_id), "drawing_revision": DRAWING, "status": "accepted",
            },
        }

    return assemble


@pytest.mark.parametrize(("good_quantity", "rate"), [(360, 90), (340, 85)])
async def test_apqp08_good_pieces_per_hour_includes_inclusive_capacity_boundary(
    request_as, seed_project, seed_trial, trial_ready, good_quantity, rate
):
    trial = await seed_trial(good_quantity)
    ppap, evidence = await trial_ready(trial)
    project = await seed_project(4, ppap=ppap)
    body(await submit_and_approve(request_as, project, evidence))
    current, frozen = await approval_history(request_as, project, 4)
    assert current["current_phase"] == 5
    assert current["phase_4_completed_at"]
    reviewed_trial = frozen.get("trial") or {}
    assert {
        field: reviewed_trial.get(field)
        for field in ("order_id", "batch_no", "good_quantity", "good_units_per_hour")
    } == {
        "order_id": trial["order_id"], "batch_no": TRIAL,
        "good_quantity": good_quantity, "good_units_per_hour": rate,
    }, "阶段通过应记录由合格件及四小时窗口计算的产能和受控工单"


@pytest.mark.parametrize(("trial_setup", "terms"), [
    pytest.param({"good_quantity": 320}, ("产能", "capacity", "80"), id="320-good-pieces"),
    pytest.param({"kind": "laboratory"}, ("试产", "样件", "laboratory"), id="laboratory-samples"),
    pytest.param({"tool": "T-21"}, ("工装", "tool"), id="wrong-tool"),
    pytest.param({"route": "PV42-FLOW-V1/OP20"}, ("范围", "OP30", "scope"), id="route-missing-operation"),
])
async def test_apqp08_rejects_laboratory_wrong_tool_and_insufficient_good_output(
    db, request_as, seed_project, seed_trial, trial_ready, trial_setup, terms
):
    ppap, evidence = await trial_ready(await seed_trial(**trial_setup))
    project = await seed_project(4, ppap=ppap)
    response = await submit_and_approve(request_as, project, evidence)
    await assert_gate_blocked(db, request_as, project, 4, response, *terms)


@pytest.mark.parametrize(("bad_proof", "terms"), [
    pytest.param("expired_gauge", ("量具", "失准", "校准", "calibration"), id="expired-gauge"),
    pytest.param("other_process", ("工序", "SPC", "operation"), id="other-process-capability"),
    pytest.param("pending", ("待评估", "能力", "capability"), id="capability-pending"),
    pytest.param("expired_study", ("过期", "有效", "expired"), id="stale-study"),
    pytest.param("missing_dimensions", ("尺寸", "dimensional"), id="missing-dimensional-result"),
    pytest.param("wrong_performance", ("版本", "性能", "performance"), id="old-revision-performance"),
])
async def test_apqp09_stage4_rejects_invalid_measurement_and_product_evidence(
    db, request_as, seed_project, trial_ready, measurement_sources, bad_proof, terms
):
    ppap, evidence = await trial_ready()
    if bad_proof == "expired_gauge":
        evidence["msa"] = {**evidence["msa"], **measurement_sources["expired_gauge"]}
    elif bad_proof == "other_process":
        evidence["initial_capability"] = {**evidence["initial_capability"], **measurement_sources["other_process"]}
    elif bad_proof == "pending":
        evidence["initial_capability"] = {**evidence["initial_capability"], "status": "pending_evaluation"}
    elif bad_proof == "expired_study":
        evidence["msa"] = {**evidence["msa"], "expiry_date": "2026-11-19"}
    elif bad_proof == "missing_dimensions":
        evidence.pop("dimensional_report")
    elif bad_proof == "wrong_performance":
        evidence["performance_report"] = {**evidence["performance_report"], "drawing_revision": "A"}
    project = await seed_project(4, ppap=ppap)
    response = await submit_and_approve(request_as, project, evidence)
    await assert_gate_blocked(db, request_as, project, 4, response, *terms)


async def test_apqp09_retains_authorized_attribute_conformance_without_a_capability_index(
    request_as, seed_project, trial_ready,
):
    ppap, evidence = await trial_ready()
    project = await seed_project(4, ppap=ppap)
    body(await submit_and_approve(request_as, project, evidence))
    current, approved_evidence = await approval_history(request_as, project, 4)
    attribute = approved_evidence.get("attribute_conformance") or {}
    assert current["current_phase"] == 5
    assert {
        key: attribute.get(key)
        for key in ("characteristic_id", "batch_id", "criterion_version", "inspected_count", "nonconforming_count")
    } == {
        key: evidence["attribute_conformance"][key]
        for key in ("characteristic_id", "batch_id", "criterion_version", "inspected_count", "nonconforming_count")
    }, "计数证据无需伪造能力指数，但批准时须留存批次、样本和适用准则"
    assert "capability_index" not in attribute


@pytest.mark.parametrize(("status", "decision_status"), [
    pytest.param(None, None, id="missing-ppap"),
    pytest.param("draft", None, id="draft-ppap"),
    pytest.param("approved", None, id="internally-approved-without-receipt"),
    pytest.param("under_review", "pending_customer", id="awaiting-customer"),
    pytest.param("rejected", "rejected", id="customer-rejected"),
    pytest.param("interim_approved", "interim_approved", id="limited-interim-approval"),
])
async def test_apqp10_customer_requires_formal_ppap_before_stage4_approval(
    db, request_as, seed_project, seed_ppap, seed_customer_decision, trial_ready, status, decision_status
):
    _, evidence = await trial_ready()
    ppap = await seed_ppap(status) if status else None
    evidence["customer_decision"] = (
        await seed_customer_decision(
            ppap, status=decision_status,
            receipt_no="CUSTOMER-A-INTERIM-PV42" if decision_status == "interim_approved" else None,
        )
        if decision_status else None
    )
    project = await seed_project(4, ppap=ppap)
    response = await submit_and_approve(request_as, project, evidence)
    await assert_gate_blocked(db, request_as, project, 4, response, "PPAP", "客户", "customer")


@pytest.mark.parametrize(("customer", "drawing", "site", "part", "terms"), [
    pytest.param("客户 B", DRAWING, SITE, PART, ("客户", "customer"), id="wrong-customer"),
    pytest.param(CUSTOMER, "A", SITE, PART, ("图纸", "drawing", "版本"), id="wrong-drawing"),
    pytest.param(CUSTOMER, DRAWING, "无锡工厂", PART, ("地点", "工厂", "site"), id="wrong-site"),
    pytest.param(CUSTOMER, DRAWING, SITE, "PV-43", ("零件", "产品", "part"), id="wrong-part"),
])
async def test_apqp10_rejects_a_formal_ppap_receipt_for_different_scope(
    db, request_as, seed_project, seed_ppap, seed_customer_decision, trial_ready,
    customer, drawing, site, part, terms
):
    _, evidence = await trial_ready()
    ppap = await seed_ppap(customer=customer, part=part)
    evidence["customer_decision"] = await seed_customer_decision(ppap, revision=drawing, site=site)
    project = await seed_project(4, ppap=ppap)
    response = await submit_and_approve(request_as, project, evidence)
    await assert_gate_blocked(db, request_as, project, 4, response, *terms)


async def test_apqp10_formal_receipt_preserves_product_and_site_scope_in_the_decision(
    request_as, seed_project, trial_ready,
):
    ppap, evidence = await trial_ready()
    project = await seed_project(4, ppap=ppap)
    body(await submit_and_approve(request_as, project, evidence))
    current, approved_evidence = await approval_history(request_as, project, 4)
    assert current["current_phase"] == 5
    decision = approved_evidence.get("customer_decision") or {}
    assert {
        key: decision.get(key)
        for key in ("submission_id", "part_no", "drawing_revision", "manufacturing_site", "receipt_no")
    } == {
        key: evidence["customer_decision"][key]
        for key in ("submission_id", "part_no", "drawing_revision", "manufacturing_site", "receipt_no")
    }, "阶段通过须记录实际客户决定的提交版本及对应量产范围"


async def test_apqp10_controlled_internal_release_if_customer_formal_ppap_is_not_required(
    request_as, seed_project, trial_ready, launch_scope
):
    _, evidence = await trial_ready()
    evidence.update(
        customer_approval_required=False,
        customer_requirements_version="CSR-NO-CUSTOMER-PPAP-V1",
        customer_decision=None,
        internal_release={
            "criterion_version": "CSR-NO-CUSTOMER-PPAP-V1", "part_no": PART, "drawing_revision": DRAWING,
            "manufacturing_site": SITE, "approved_by": str(launch_scope.manager.user_id),
            "approved_at": END.isoformat(), "evidence_id": "PV42-INTERNAL-RELEASE",
        },
    )
    project = await seed_project(4)
    body(await submit_and_approve(request_as, project, evidence))
    current, approved_evidence = await approval_history(request_as, project, 4)
    assert current["current_phase"] == 5
    assert (approved_evidence.get("internal_release") or {}).get("evidence_id") == "PV42-INTERNAL-RELEASE"


@pytest.fixture
def seed_launch_batches(db, launch_scope):
    async def seed(defects_per_batch):
        chart = await seed_chart(db, launch_scope, "OP30 气密检查", "SC-30 气密性能", chart_type="p")
        batches = [
            await seed_attribute_batch(
                db, chart, f"PV42-LAUNCH-{sequence:02}", END + timedelta(days=sequence), defects, 30,
            )
            for sequence, defects in enumerate(defects_per_batch, 1)
        ]
        return [
            {"batch_id": str(batch.batch_id), "batch_no": batch.batch_no,
             "checked": batch.inspected_count, "rejected": batch.defect_count}
            for batch in batches
        ]

    return seed


@pytest.fixture
async def handoff_evidence(control_plans, launch_scope):
    _, plan, _ = control_plans
    return {
        "part_no": PART, "drawing_revision": DRAWING, "manufacturing_site": SITE,
        "production_control_plan_version_id": str(plan.version_id), "work_instructions_version": "PV42-WI-B",
        "reaction_plan_version": "PV42-REACT-V2", "traceability_reference": "PV42-TRACE-V1",
        "training_record": "PV42-OP20-TRAINING-V1",
        "acceptance": {
            "receiver_id": str(launch_scope.receiver.user_id), "received_at": COMPLETION.isoformat(),
            "production_team": "苏州泵阀制造组",
        },
        "launch_metrics": [{"name": "首检气密合格率", "measure": 1, "source": "PV42-LAUNCH-03"}],
        "open_blocking_risks": [],
        "transferred_actions": [{
            "reference": "PV42-FOLLOWUP-01", "task_link": "/tasks/PV42-FOLLOWUP-01",
            "owner_id": str(launch_scope.engineer.user_id), "due_date": "2026-12-28",
        }],
    }


def safe_launch(observations, *, customer_confirmation_required=False, **details):
    return {
        "required": True,
        "approved_plan_reference": "PV42-SL-V1",
        "minimum_consecutive_passing_batches": 3,
        "observations": observations,
        "customer_confirmation_required": customer_confirmation_required,
        **details,
    }


@pytest.mark.parametrize(("defects", "extra", "terms"), [
    pytest.param((0, 0), {}, ("加强", "连续", "Safe Launch"), id="only-two-lots"),
    pytest.param((0, 0, 1), {}, ("气密", "连续", "Safe Launch"), id="third-lot-failed"),
    pytest.param(
        (0, 1, 0, 0), {"corrective_action": "CAPA-PV42-OP30", "recovery_evidence": "LEAK-RETEST-PV42"},
        ("连续", "Safe Launch"), id="before-failure-does-not-count",
    ),
    pytest.param(
        (0, 1, 0, 0, 0), {}, ("处置", "恢复", "Safe Launch"), id="three-later-lots-without-recovery",
    ),
    pytest.param(
        (0, 0, 0), {"customer_confirmation_required": True}, ("客户", "customer"), id="missing-customer-exit",
    ),
])
async def test_apqp11_stage5_cannot_exit_safe_launch_without_consistent_results(
    db, request_as, seed_project, control_plans, handoff_evidence, seed_launch_batches, defects, extra, terms,
):
    plan, _, _ = control_plans
    project = await seed_project(5, control_plan=plan)
    observations = await seed_launch_batches(defects)
    response = await submit_and_approve(request_as, project, {
        "safe_launch": safe_launch(observations, **extra), "handoff": handoff_evidence,
    })
    await assert_gate_blocked(db, request_as, project, 5, response, *terms)


@pytest.mark.parametrize("previous_failure", [False, True], ids=["first-three-lots", "three-lots-after-verified-recovery"])
async def test_apqp11_qualifying_consecutive_batches_are_retained_as_the_basis_of_exit(
    request_as, seed_project, control_plans, handoff_evidence, seed_launch_batches, launch_scope, previous_failure
):
    plan, _, _ = control_plans
    project = await seed_project(5, control_plan=plan)
    defects = (0, 1, 0, 0, 0) if previous_failure else (0, 0, 0)
    observations = await seed_launch_batches(defects)
    recovery = {
        "corrective_action": "CAPA-PV42-OP30", "recovery_evidence": "LEAK-RETEST-PV42",
        "recovered_after_batch_id": observations[1]["batch_id"],
        "recovery_verified_by": str(launch_scope.manager.user_id),
    } if previous_failure else {}
    body(await submit_and_approve(request_as, project, {
        "safe_launch": safe_launch(observations, **recovery), "handoff": handoff_evidence,
    }))
    current, frozen = await approval_history(request_as, project, 5)
    assert current["project_status"] == "completed"
    safe_launch_exit = frozen.get("safe_launch_exit") or {}
    assert safe_launch_exit.get("basis_batch_ids") == [batch["batch_id"] for batch in observations[-3:]]
    assert safe_launch_exit.get("approved_by") == str(launch_scope.manager.user_id)


@pytest.mark.parametrize(("omission", "terms"), [
    pytest.param("acceptance", ("接收", "移交", "handoff"), id="receiver-not-confirmed"),
    pytest.param("blocking_risk", ("风险", "risk"), id="open-blocking-risk"),
    pytest.param("old_control_plan", ("控制计划", "control plan", "版本"), id="wrong-production-scope"),
    pytest.param("unowned_action", ("责任", "任务", "owner"), id="action-without-owner"),
    pytest.param("metrics_source", ("指标", "来源", "metric"), id="untraceable-launch-metrics"),
])
async def test_apqp12_stage5_requires_handoff_risk_assignment_and_metrics(
    db, request_as, seed_project, control_plans, handoff_evidence, omission, terms,
):
    plan, _, old = control_plans
    if omission == "acceptance":
        handoff_evidence.pop("acceptance")
    elif omission == "blocking_risk":
        handoff_evidence["open_blocking_risks"] = [{"id": "PV42-LEAK", "status": "open"}]
    elif omission == "old_control_plan":
        handoff_evidence["production_control_plan_version_id"] = str(old.version_id)
    elif omission == "unowned_action":
        handoff_evidence["transferred_actions"][0].pop("owner_id")
    elif omission == "metrics_source":
        handoff_evidence["launch_metrics"][0].pop("source")
    project = await seed_project(5, control_plan=plan)
    response = await submit_and_approve(request_as, project, {
        "safe_launch": {"required": False, "approved_applicability_reference": "CSR-A-SL-N/A"},
        "handoff": handoff_evidence,
    })
    await assert_gate_blocked(db, request_as, project, 5, response, *terms)


async def test_apqp12_handoff_with_assigned_nonblocking_action_remains_readable_after_close(
    request_as, seed_project, control_plans, handoff_evidence,
):
    plan, _, _ = control_plans
    project = await seed_project(5, control_plan=plan)
    body(await submit_and_approve(request_as, project, {
        "safe_launch": {"required": False, "approved_applicability_reference": "CSR-A-SL-N/A"},
        "handoff": handoff_evidence,
    }))
    current, frozen = await approval_history(request_as, project, 5)
    assert current["project_status"] == "completed"
    assert current["phase_5_completed_at"]
    handoff = frozen.get("handoff") or {}
    assert {key: handoff.get(key) for key in ("production_control_plan_version_id", "acceptance", "transferred_actions")} == {
        key: handoff_evidence[key] for key in ("production_control_plan_version_id", "acceptance", "transferred_actions")
    }
