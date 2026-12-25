"""APQP-01–07: scope, planning, design and manufacturing readiness gates."""

from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.apqp import APQPProject
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.services.version_service import create_cp_version, create_fmea_version
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]

PROJECTS = "/api/apqp-projects"
REJECTED = {400, 403, 404, 409, 422}
DRAWING = "B"
SITE = "苏州装配车间"
SOP = "2027-02-01"
ACTED = datetime(2026, 12, 1, 9, tzinfo=UTC)
TEAM = [{"name": "林艳", "role": "项目负责人"}, {"name": "周敏", "role": "质量负责人"}]
PLANNING = {
    "customer_requirements": "CSR-A-V1",
    "quality_target": "试产气密全部符合",
    "delivery_target": "2027-02-01",
    "feasibility": "FEAS-PV42 V1 已确认",
    "special_characteristic_source": "PV-42-B/SC-20",
    "initial_bom": "BOM-PV42 V1",
    "initial_flow": "PFD-PV42 V1",
    "risk_owner": "周敏",
    "supplier_risk": "密封圈供应商产能已核实",
}
PROTOTYPE = {"drawing": DRAWING, "leak_test": "passed", "report": "DV-B-77"}


@pytest.fixture
async def stage_actors(db, default_factory):
    suffix = uuid4().hex[:8]
    line = ProductLine(code=f"APQP-{suffix}", name="泵阀线", factory_id=default_factory.id)
    db.add(line)
    await db.flush()
    actors = {}
    for role, name, level in (
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
        ("viewer", "陈岚", PermissionLevel.VIEW),
    ):
        key = f"apqp-stage-{role}-{suffix}"
        definition = RoleDefinition(role_key=key, name_zh=name, name_en=role)
        db.add(definition)
        await db.flush()
        actor = User(
            username=key, display_name=name, role_id=definition.id,
            password_hash="fixture", legacy_role="viewer", factory_id=line.factory_id,
        )
        db.add_all([actor, RolePermission(role_id=definition.id, module=Module.PLANNING, permission_level=level)])
        await db.flush()
        await seed_employee_session(db, actor)
        db.add_all([
            UserFactory(user_id=actor.user_id, factory_id=line.factory_id),
            UserProductLine(user_id=actor.user_id, product_line_code=line.code),
        ])
        actors[role] = actor
    await db.flush()
    return line, actors


@pytest.fixture
async def stage_request(db, stage_actors, monkeypatch):
    _, actors = stage_actors
    connection = await db.connection()

    async def request_session():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://apqp-stage-test",
    ) as client:
        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def accepted(reply):
    assert reply.is_success, reply.text
    return reply.json()


def header(line, owner):
    return {
        "project_name": "PV-42 先期策划",
        "product_name": "PV-42 泵体",
        "product_line_code": line.code,
        "customer_name": "客户 A",
        "part_no": "PV-42",
        "drawing_revision": DRAWING,
        "factory_id": str(line.factory_id),
        "manufacturing_site": SITE,
        "customer_requirement_version": "CSR-A-V1",
        "project_owner_id": str(owner.user_id),
        "target_sop_date": SOP,
        "team_members": TEAM,
    }


@pytest.fixture
async def project_at(db, stage_actors):
    line, actors = stage_actors

    async def seed(phase, **overrides):
        entries = {
            "project_code": f"APQP-STAGE-{uuid4().hex[:10]}",
            "project_name": "PV-42 先期策划", "product_name": "PV-42 泵体",
            "customer_name": "客户 A", "target_sop_date": date.fromisoformat(SOP), "team_members": TEAM,
            "product_line_code": line.code, "factory_id": line.factory_id,
            "created_by": actors["engineer"].user_id, "current_phase": phase,
        }
        entries.update({f"phase_{completed}_completed_at": ACTED for completed in range(1, phase)})
        project = APQPProject(**(entries | overrides))
        db.add(project)
        await db.flush()
        return f"{PROJECTS}/{project.project_id}"

    return seed


async def transition(request, actor, path, action):
    return await request(actor, "POST", path + "/transition", json={"action": action})


async def expect_blocked(request, path, phase, *, terms, at_submission=False):
    attempt = await transition(request, "engineer", path, "submit_gate")
    if attempt.is_success and not at_submission:
        attempt = await transition(request, "manager", path, "approve_gate")
    after = accepted(await request("viewer", "GET", path))
    assert after["current_phase"] == phase, (
        f"应拦截 {terms}，HTTP {attempt.status_code} 后实际已推进至阶段 {after['current_phase']}"
    )
    assert after[f"phase_{phase}_completed_at"] is None
    if at_submission:
        assert after["phase_status"] == "in_progress", f"送审未拦截 {terms}，当前为 {after['phase_status']}"
    assert attempt.status_code in REJECTED, f"应拦截 {terms}，实际返回 HTTP {attempt.status_code}"
    assert any(term.casefold() in attempt.text.casefold() for term in terms), attempt.text


async def approve_stage(request, path, phase):
    submitted = accepted(await transition(request, "engineer", path, "submit_gate"))
    assert submitted["current_phase"] == phase and submitted["phase_status"] == "pending_approval"
    approved = accepted(await transition(request, "manager", path, "approve_gate"))
    assert approved["current_phase"] == phase + 1 and approved[f"phase_{phase}_completed_at"]


async def prepare(request, path, **evidence):
    # These candidate fields express confirmed business data on the existing
    # project update route. The current API may ignore fields it cannot store.
    return await request("engineer", "PUT", path, json=evidence)


async def test_apqp01_incomplete_draft_can_be_created_and_reopened(stage_request, stage_actors):
    line, actors = stage_actors
    data = header(line, actors["engineer"])
    for key in ("drawing_revision", "project_owner_id", "target_sop_date", "team_members"):
        data.pop(key)
    reply = await stage_request("engineer", "POST", PROJECTS, json=data)
    if not reply.is_success:
        # Diagnose a response failing after commit by reading through the normal list API.
        current = accepted(await stage_request("viewer", "GET", PROJECTS))
        persisted = any(row["project_name"] == data["project_name"] for row in current["items"])
        pytest.fail(f"建档返回 HTTP {reply.status_code}，列表中{'已' if persisted else '未'}出现草稿")
    created = accepted(reply)
    reopened = accepted(await stage_request("viewer", "GET", f"{PROJECTS}/{created['project_id']}"))
    assert reopened["product_name"] == data["product_name"] and reopened["customer_name"] == data["customer_name"]
    assert reopened["product_line_code"] == line.code
    assert reopened["current_phase"] == 1 and reopened["phase_1_completed_at"] is None


async def test_apqp01_structured_scope_and_responsible_team_are_readable(stage_request, stage_actors, project_at):
    line, actors = stage_actors
    path = await project_at(1)
    data = header(line, actors["engineer"])
    accepted(await prepare(stage_request, path, **data))
    reopened = accepted(await stage_request("viewer", "GET", path))
    assert {key: reopened.get(key) for key in data} == data


@pytest.mark.parametrize(
    ("field", "terms"),
    [
        ("drawing_revision", ("图纸", "drawing")),
        ("manufacturing_site", ("地点", "site")),
        ("project_owner_id", ("负责人", "owner")),
        ("target_sop_date", ("投产", "sop", "里程碑")),
        ("customer_requirement_version", ("顾客要求", "客户要求", "customer requirement", "CSR")),
    ],
)
async def test_apqp01_incomplete_scope_is_disclosed_before_sending_review(
    stage_request, stage_actors, project_at, field, terms,
):
    line, actors = stage_actors
    path = await project_at(1)
    accepted(await prepare(stage_request, path, **(header(line, actors["engineer"]) | {field: None})))
    await expect_blocked(stage_request, path, 1, terms=terms, at_submission=True)


async def test_apqp02_required_gate_zero_must_have_leadership_decision(stage_request, project_at):
    path = await project_at(1)
    accepted(await prepare(
        stage_request, path, gate_zero_required=True, gate_zero={"status": "pending", "risk_review": "R0-V1"},
    ))
    await expect_blocked(stage_request, path, 1, terms=("Gate 0", "立项", "领导"))


async def test_apqp02_gate_zero_nonapplicability_records_project_basis(stage_request, project_at):
    path = await project_at(1)
    basis = {"status": "not_applicable", "reason": "客户既有项目年度沿用", "basis": "CSR-A-V1 §3"}
    accepted(await prepare(stage_request, path, gate_zero_required=False, gate_zero=basis))
    current = accepted(await stage_request("viewer", "GET", path))
    assert current.get("gate_zero_required") is False
    assert current.get("gate_zero") == basis


async def test_apqp02_revised_checklist_keeps_frozen_prior_review(stage_request, project_at):
    historical = {
        "phase": 1, "action": "approve", "timestamp": ACTED.isoformat(), "checklist_version": "CSR-A-V1",
        "evidence_versions": {"feasibility": "FEAS-PV42 V1"},
    }
    path = await project_at(2, gate_history=[historical], phase_1_completed_at=ACTED)
    revised = {
        "version": "CSR-A-V2",
        "added": ["试产节拍分析"], "changed": ["供应商风险确认"], "removed": ["过期客户表单"],
    }
    accepted(await prepare(stage_request, path, checklist=revised))
    current = accepted(await stage_request("viewer", "GET", path))
    assert current["gate_history"][0] == historical
    assert current.get("checklist") == revised


async def test_apqp02_engineer_cannot_exempt_mandatory_feasibility(stage_request, stage_actors, project_at):
    line, actors = stage_actors
    path = await project_at(1)
    reply = await prepare(
        stage_request, path, **header(line, actors["engineer"]),
        stage_evidence=PLANNING | {"feasibility": {"status": "not_applicable", "reason": "待补材料"}},
    )
    if reply.is_success:
        await expect_blocked(stage_request, path, 1, terms=("可行性", "豁免", "feasibility"))
    else:
        assert reply.status_code in REJECTED and "可行性" in reply.text, reply.text


@pytest.mark.parametrize(
    ("removed", "terms"),
    [
        ("feasibility", ("可行性", "feasibility")),
        ("special_characteristic_source", ("特殊特性", "special characteristic")),
        ("risk_owner", ("风险责任", "risk owner")),
    ],
)
async def test_apqp03_missing_planning_deliverable_blocks_phase_one(
    stage_request, stage_actors, project_at, removed, terms,
):
    line, actors = stage_actors
    path = await project_at(1)
    evidence = {key: value for key, value in PLANNING.items() if key != removed}
    accepted(await prepare(stage_request, path, **header(line, actors["engineer"]), stage_evidence=evidence))
    await expect_blocked(stage_request, path, 1, terms=terms)


async def test_apqp03_complete_planning_evidence_allows_phase_one_approval(stage_request, stage_actors, project_at):
    line, actors = stage_actors
    path = await project_at(1)
    accepted(await prepare(
        stage_request, path, **header(line, actors["engineer"]), stage_evidence=PLANNING,
        gate_zero_required=False,
        gate_zero={"status": "not_applicable", "basis": "CSR-A-V1 §3", "reason": "客户既有项目年度沿用"},
    ))
    await approve_stage(stage_request, path, 1)


@pytest.fixture
async def design_source(db, stage_actors):
    line, actors = stage_actors

    async def seed(*, fmea_type="DFMEA", status="approved", drawing=DRAWING, source_line=None):
        assigned = source_line or line
        manager = actors["manager"].user_id
        fmea = FMEADocument(
            document_no=f"{fmea_type}-{uuid4().hex[:10]}", title=f"PV-42 图纸 {drawing} 版 {fmea_type}",
            product_line_code=assigned.code, factory_id=assigned.factory_id, fmea_type=fmea_type,
            status=status, created_by=actors["engineer"].user_id,
            approved_by=manager if status == "approved" else None,
            approved_at=ACTED if status == "approved" else None,
            graph_data={"nodes": [], "edges": [], "drawing_revision": drawing},
        )
        db.add(fmea)
        await db.flush()
        snapshot = await create_fmea_version(
            db, fmea, "approve" if status == "approved" else "create", f"图纸 {drawing} 版", manager,
        )
        return fmea, snapshot

    return seed


@pytest.mark.parametrize(
    ("changes", "terms"),
    [
        ({"status": "draft"}, ("未批准", "草稿", "approved", "draft")),
        ({"drawing": "A"}, ("图纸", "drawing", "版次")),
        ({"fmea_type": "PFMEA"}, ("DFMEA", "设计 FMEA")),
    ],
    ids=["draft", "wrong-drawing", "wrong-fmea-kind"],
)
async def test_apqp04_design_review_rejects_unsuitable_dfmea(
    stage_request, project_at, design_source, changes, terms,
):
    fmea, snapshot = await design_source(**changes)
    path = await project_at(2)
    reply = await prepare(
        stage_request, path, dfmea_id=str(fmea.fmea_id), drawing_revision=DRAWING,
        stage_evidence={
            "design_responsibility": "organization", "dfmea_version_id": str(snapshot.version_id),
            "prototype_validation": PROTOTYPE,
        },
    )
    if reply.is_success:
        await expect_blocked(stage_request, path, 2, terms=terms)
    else:
        assert reply.status_code in REJECTED and any(term.casefold() in reply.text.casefold() for term in terms), reply.text


@pytest.mark.parametrize("site_mismatch", [False, True], ids=["unrelated-line", "foreign-factory"])
async def test_apqp01_scope_mismatch_cannot_supply_design_evidence(
    db, stage_request, stage_actors, project_at, design_source, site_mismatch,
):
    original, _ = stage_actors
    factory_id = original.factory_id
    if site_mismatch:
        factory = Factory(code=f"ALT-{uuid4().hex[:8]}", name="异厂车间")
        db.add(factory)
        await db.flush()
        factory_id = factory.id
    other = ProductLine(code=f"OTHER-{uuid4().hex[:8]}", name="同料号其他范围", factory_id=factory_id)
    db.add(other)
    await db.flush()
    fmea, snapshot = await design_source(source_line=other)
    path = await project_at(2)
    reply = await prepare(
        stage_request, path, dfmea_id=str(fmea.fmea_id),
        stage_evidence={"dfmea_version_id": str(snapshot.version_id)},
    )
    terms = ("工厂", "factory", "site") if site_mismatch else ("产品线", "product line", "scope")
    if reply.is_success:
        await expect_blocked(stage_request, path, 2, terms=terms)
    else:
        assert reply.status_code in REJECTED and any(term.casefold() in reply.text.casefold() for term in terms), reply.text


async def test_apqp04_customer_design_can_use_project_accepted_controlled_reference(stage_request, project_at):
    path = await project_at(2)
    accepted(await prepare(
        stage_request, path,
        stage_evidence={
            "design_responsibility": "customer", "dfmea_applicability": "客户 A 负责设计，已确认",
            "controlled_design_reference": "PV42-CUST-DRAWING-B", "interface_review": "IF-PV42 V1 已确认",
            "prototype_validation": PROTOTYPE,
        },
    ))
    await approve_stage(stage_request, path, 2)


async def test_apqp04_organization_design_cannot_reuse_customer_design_exception(stage_request, project_at):
    path = await project_at(2)
    accepted(await prepare(
        stage_request, path,
        stage_evidence={
            "design_responsibility": "organization", "dfmea_applicability": "客户 A 负责设计，已确认",
            "controlled_design_reference": "PV42-CUST-DRAWING-B", "interface_review": "IF-PV42 V1 已确认",
        },
    ))
    await expect_blocked(stage_request, path, 2, terms=("DFMEA", "设计 FMEA", "设计责任"))


@pytest.mark.parametrize(
    ("validation", "terms"),
    [
        ({"drawing": "A", "leak_test": "passed", "report": "DV-A-77"}, ("图纸", "drawing", "旧版")),
        ({"drawing": "B", "leak_test": None, "report": "DV-B-77"}, ("气密", "leak", "validation")),
        ({"drawing": "B", "leak_test": "failed", "report": "DV-B-77"}, ("气密", "leak", "未通过")),
    ],
    ids=["old-sample", "missing-leak-test", "unresolved-failure"],
)
async def test_apqp05_prototype_design_validation_needs_passing_current_evidence(
    stage_request, project_at, design_source, validation, terms,
):
    fmea, snapshot = await design_source()
    path = await project_at(2, dfmea_id=fmea.fmea_id)
    accepted(await prepare(
        stage_request, path, drawing_revision=DRAWING,
        stage_evidence={"dfmea_version_id": str(snapshot.version_id), "prototype_validation": validation},
    ))
    await expect_blocked(stage_request, path, 2, terms=terms)


async def test_apqp05_current_design_and_validation_allow_phase_two_approval(stage_request, project_at, design_source):
    fmea, snapshot = await design_source()
    path = await project_at(2, dfmea_id=fmea.fmea_id)
    accepted(await prepare(
        stage_request, path, drawing_revision=DRAWING,
        stage_evidence={
            "design_responsibility": "organization", "dfmea_version_id": str(snapshot.version_id),
            "prototype_validation": PROTOTYPE,
        },
    ))
    await approve_stage(stage_request, path, 2)


@pytest.fixture
async def process_sources(db, stage_actors, design_source):
    line, actors = stage_actors
    pfmea, version = await design_source(fmea_type="PFMEA")
    _, different_version = await design_source(fmea_type="PFMEA")

    async def seed(*, status="approved", drawing=DRAWING, include_special=True, match_fmea=True, phase="pre_launch"):
        source = version if match_fmea else different_version
        plan = ControlPlan(
            document_no=f"CP-{uuid4().hex[:10]}", title="PV-42 试产控制计划",
            product_line_code=line.code, factory_id=line.factory_id, phase=phase,
            fmea_ref_id=source.fmea_id, source_fmea_version_id=source.version_id, status=status,
            drawing_rev=drawing, part_no="PV-42", created_by=actors["engineer"].user_id,
            approved_by=actors["manager"].user_id if status == "approved" else None,
            approved_at=ACTED if status == "approved" else None,
        )
        attributes = [("PC-20", "位移量仪", "≤0.10 mm")]
        if include_special:
            attributes.append(("SC-20", "到位检具", "密封圈完整入槽"))
        plan.items = [
            ControlPlanItem(
                factory_id=line.factory_id, step_no="OP20", process_name="密封圈装配",
                characteristic_no=number, evaluation_method=method, specification_tolerance=criteria,
                sample_frequency="每班", reaction_plan="停机隔离并通知质量",
                special_class="SC" if number == "SC-20" else None,
            )
            for number, method, criteria in attributes
        ]
        db.add(plan)
        await db.flush()
        snapshot = await create_cp_version(
            db, plan, "approve" if status == "approved" else "create",
            "试产控制计划", actors["manager"].user_id, source.version_id,
        )
        return pfmea, version, plan, snapshot

    return seed


def process_evidence(pfmea_version, plan_version, **overrides):
    return {
        "process_flow": "PFD-PV42 V1",
        "pfmea_version_id": str(pfmea_version.version_id),
        "control_plan_version_id": str(plan_version.version_id),
        "operation": "OP20", "special_characteristic_ids": ["SC-20"],
        "work_instruction": "WI-OP20 V1", "tooling_readiness": "T-20 verified",
        "operator_training": "TRAIN-PV42 V1 confirmed", "traceability_check": "TRACE-PV42 V1",
        "supplier_readiness": "密封圈供应商试产已确认", "error_proofing": "EP-OP20 verified",
        "measurement_plan": {"characteristic": "PC-20", "method": "位移量仪", "study": "计量型能力研究"},
    } | overrides


@pytest.mark.parametrize(
    ("changes", "terms"),
    [
        ({"status": "draft"}, ("未批准", "草稿", "approved", "draft")),
        ({"drawing": "A"}, ("图纸", "drawing", "版次")),
        ({"include_special": False}, ("SC-20", "特殊特性", "special characteristic")),
        ({"match_fmea": False}, ("来源", "PFMEA", "source")),
    ],
    ids=["draft-plan", "wrong-drawing", "lost-special-characteristic", "wrong-pfmea"],
)
async def test_apqp06_process_review_rejects_inconsistent_versioned_chain(
    stage_request, project_at, process_sources, changes, terms,
):
    pfmea, version, plan, snapshot = await process_sources(**changes)
    path = await project_at(3, pfmea_id=pfmea.fmea_id, control_plan_id=plan.cp_id)
    accepted(await prepare(
        stage_request, path, drawing_revision=DRAWING, stage_evidence=process_evidence(version, snapshot),
    ))
    await expect_blocked(stage_request, path, 3, terms=terms)


@pytest.mark.parametrize(
    ("overrides", "terms"),
    [
        ({"tooling_readiness": None}, ("工装", "tooling")),
        ({"operator_training": None}, ("培训", "training")),
        ({"supplier_readiness": None}, ("供应商", "supplier")),
        ({"measurement_plan": {"characteristic": "PC-20", "method": "塞规", "study": "计量型能力研究"}},
         ("塞规", "量测", "测量", "method")),
    ],
    ids=["unverified-tooling", "training-missing", "supplier-readiness-missing", "counting-method-variable-study"],
)
async def test_apqp07_incomplete_trial_readiness_blocks_process_gate(
    stage_request, project_at, process_sources, overrides, terms,
):
    pfmea, version, plan, snapshot = await process_sources()
    path = await project_at(3, pfmea_id=pfmea.fmea_id, control_plan_id=plan.cp_id)
    accepted(await prepare(
        stage_request, path, stage_evidence=process_evidence(version, snapshot, **overrides),
    ))
    await expect_blocked(stage_request, path, 3, terms=terms)


async def test_apqp07_approved_process_chain_and_trial_readiness_allow_phase_three_approval(
    stage_request, project_at, process_sources,
):
    pfmea, version, plan, snapshot = await process_sources()
    path = await project_at(3, pfmea_id=pfmea.fmea_id, control_plan_id=plan.cp_id)
    accepted(await prepare(
        stage_request, path, drawing_revision=DRAWING, stage_evidence=process_evidence(version, snapshot),
    ))
    await approve_stage(stage_request, path, 3)
