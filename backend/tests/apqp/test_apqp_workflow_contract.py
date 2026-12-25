"""APQP-13–17: enforce decisions, evidence revisions and access boundaries."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan
from app.models.factory import Factory, UserFactory
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import SupplierPPAPSubmission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from app.services.version_service import create_fmea_version
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PROJECTS = "/api/apqp-projects"
DENIED = {403, 404}
INVALID = {400, 409, 412, 422}


async def add_actor(db, name, permission, line, *, assigned=True):
    key = f"apqp-{name}-{uuid4().hex[:6]}"
    role = RoleDefinition(role_key=key, name_en=name, name_zh=name)
    db.add(role)
    await db.flush()
    user = User(
        username=key, password_hash="unused", display_name=name, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id,
    )
    db.add_all([user, RolePermission(role_id=role.id, module=Module.PLANNING, permission_level=permission)])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=line.factory_id))
    if assigned:
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
    await db.flush()
    return user


async def add_project(db, line, owner, *, approver=None, **fields):
    suffix = uuid4().hex[:8]
    project = APQPProject(
        project_code=f"APQP-PV42-{suffix}", project_name=f"PV-42 泵体 {suffix}", product_name="PV-42",
        product_line_code=line.code, factory_id=line.factory_id, created_by=owner.user_id,
        target_sop_date=date(2027, 6, 1), customer_name="客户 A",
        team_members=[
            {"user_id": str(owner.user_id), "role": "project_owner", "name": owner.display_name},
            {"user_id": str((approver or owner).user_id), "role": "quality_approver",
             "name": (approver or owner).display_name},
        ],
        **fields,
    )
    db.add(project)
    await db.flush()
    return project


@pytest.fixture
async def scope(db):
    factory = Factory(code=f"APQP-{uuid4().hex[:6]}", name="苏州工厂")
    outside = Factory(code=f"APQP-{uuid4().hex[:6]}", name="无锡工厂")
    db.add_all([factory, outside])
    await db.flush()
    lines = {
        key: ProductLine(code=f"A-{uuid4().hex[:8]}", name=key, factory_id=plant.id)
        for key, plant in (("pump", factory), ("other-line", factory), ("other-factory", outside))
    }
    db.add_all(lines.values())
    await db.flush()
    users = {}
    for name, level, line, assigned in (
        ("viewer", PermissionLevel.VIEW, "pump", True),
        ("engineer", PermissionLevel.EDIT, "pump", True),
        ("manager", PermissionLevel.APPROVE, "pump", True),
        ("other-manager", PermissionLevel.APPROVE, "pump", True),
        ("admin", PermissionLevel.ADMIN, "pump", True),
        ("unassigned", PermissionLevel.APPROVE, "pump", False),
        ("other-line", PermissionLevel.APPROVE, "other-line", True),
        ("other-factory", PermissionLevel.APPROVE, "other-factory", True),
    ):
        users[name] = await add_actor(db, name, level, lines[line], assigned=assigned)
    return users, lines


def auth(user):
    return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}


@pytest.fixture
async def request_as(db, scope, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    users, _ = scope
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def send(user, method, path, *, headers=None, **kwargs):
            return await client.request(method, path, headers=auth(users[user]) | (headers or {}), **kwargs)

        yield send


@pytest.fixture
async def project(db, scope):
    users, lines = scope
    return await add_project(db, lines["pump"], users["engineer"], approver=users["manager"])


def url(project):
    return f"{PROJECTS}/{project.project_id}"


async def transition(send, actor, project, action, *, headers=None, **data):
    return await send(
        actor, "POST", url(project) + "/transition", headers=headers, json={"action": action, **data},
    )


def body(response):
    assert response.status_code in {200, 201}, response.text
    return response.json()


async def saved_state(db, project_id):
    state = (await db.execute(select(
        APQPProject.product_line_code, APQPProject.customer_name, APQPProject.description,
        APQPProject.current_phase, APQPProject.phase_status, APQPProject.project_status,
        APQPProject.phase_1_completed_at, APQPProject.phase_2_completed_at, APQPProject.phase_3_completed_at,
        APQPProject.phase_4_completed_at, APQPProject.phase_5_completed_at, APQPProject.gate_history,
        APQPProject.gate_approved_by, APQPProject.gate_approved_at, APQPProject.gate_comments,
        APQPProject.dfmea_id, APQPProject.pfmea_id, APQPProject.control_plan_id, APQPProject.ppap_submission_id,
    ).where(APQPProject.project_id == project_id))).one()
    audit_ids = set(await db.scalars(select(AuditLog.log_id).where(
        AuditLog.table_name == "apqp_projects", AuditLog.record_id == project_id,
    )))
    return state, audit_ids


@pytest.mark.parametrize(("actor", "action", "submitted"), [
    ("viewer", "submit_gate", False),
    ("engineer", "approve_gate", True),
    ("engineer", "reject_gate", True),
    ("manager", "cancel", False),
])
async def test_apqp13_actions_require_the_corresponding_role(db, request_as, project, actor, action, submitted):
    if submitted:
        body(await transition(request_as, "engineer", project, "submit_gate"))
    before = await saved_state(db, project.project_id)
    response = await transition(request_as, actor, project, action, comments="测试授权")
    assert response.status_code in DENIED, response.text
    assert await saved_state(db, project.project_id) == before


async def test_apqp13_cannot_approve_before_submitting_or_jump_via_update(db, request_as, project):
    before = await saved_state(db, project.project_id)
    direct = await transition(request_as, "manager", project, "approve_gate")
    assert direct.status_code in INVALID, direct.text
    skipped = await request_as("manager", "PUT", url(project), json={
        "current_phase": 4, "project_status": "completed", "phase_1_completed_at": "2026-12-01T00:00:00Z",
    })
    assert skipped.status_code in (INVALID | {200}), skipped.text
    assert await saved_state(db, project.project_id) == before


@pytest.mark.parametrize("comments", [None, " ", "\n\t"], ids=["missing", "blank", "whitespace"])
async def test_apqp13_rejection_requires_a_useful_reason(db, request_as, project, comments):
    body(await transition(request_as, "engineer", project, "submit_gate"))
    before = await saved_state(db, project.project_id)
    reply = await transition(request_as, "manager", project, "reject_gate", comments=comments)
    assert (reply.status_code in INVALID, await saved_state(db, project.project_id)) == (True, before), reply.text


async def test_apqp13_rejection_resubmission_and_approval_keep_one_phase_decision(db, request_as, project, scope):
    users, _ = scope
    body(await transition(request_as, "engineer", project, "submit_gate"))
    reason = "缺少客户确认的装配冲突处理结论"
    rejected = body(await transition(request_as, "manager", project, "reject_gate", comments=reason))
    assert (rejected["current_phase"], rejected["phase_status"], rejected["phase_1_completed_at"]) == (
        1, "in_progress", None,
    )
    body(await request_as("engineer", "PUT", url(project), json={"description": "已补充客户确认的装配评审"}))
    body(await transition(request_as, "engineer", project, "submit_gate"))
    approved = body(await transition(request_as, "manager", project, "approve_gate", comments="已复核补证"))
    assert (approved["current_phase"], approved["phase_status"]) == (2, "in_progress")
    assert approved["phase_1_completed_at"] and approved["phase_2_completed_at"] is None
    assert [
        (event["phase"], event["action"], event["user_id"]) for event in approved["gate_history"]
    ] == [(1, action, str(users[actor].user_id)) for action, actor in (
        ("submit", "engineer"), ("reject", "manager"), ("submit", "engineer"), ("approve", "manager"),
    )]
    assert approved["gate_history"][1]["comments"] == reason
    assert all(event["timestamp"] for event in approved["gate_history"])
    before = await saved_state(db, project.project_id)
    replay = await transition(request_as, "manager", project, "approve_gate", comments="已复核补证")
    assert replay.status_code in ({200} | INVALID), replay.text
    assert await saved_state(db, project.project_id) == before


async def test_apqp13_old_review_page_cannot_approve_a_returned_and_resubmitted_version(db, request_as, project):
    first = await transition(request_as, "engineer", project, "submit_gate")
    original = body(first)
    etag = first.headers.get("ETag", f'"{original["gate_history"][-1]["timestamp"]}"')
    body(await transition(request_as, "manager", project, "reject_gate", comments="请补齐选型依据"))
    body(await request_as("engineer", "PUT", url(project), json={"description": "已修订选型依据"}))
    body(await transition(request_as, "engineer", project, "submit_gate"))
    before = await saved_state(db, project.project_id)
    stale = await transition(request_as, "manager", project, "approve_gate", headers={"If-Match": etag})
    assert (stale.status_code in INVALID, await saved_state(db, project.project_id)) == (True, before), stale.text


async def test_apqp13_cancel_requires_reason_and_retains_existing_reviews(db, request_as, project, scope):
    users, _ = scope
    body(await transition(request_as, "engineer", project, "submit_gate"))
    reviewed = body(await transition(request_as, "manager", project, "approve_gate"))
    before = await saved_state(db, project.project_id)
    missing_reason = await transition(request_as, "admin", project, "cancel")
    assert (missing_reason.status_code in INVALID, await saved_state(db, project.project_id)) == (
        True, before,
    ), missing_reason.text
    reason = "客户取消 PV-42 订单，试产原材料退回采购"
    cancelled = body(await transition(request_as, "admin", project, "cancel", comments=reason))
    assert cancelled["project_status"] == "cancelled"
    assert cancelled["gate_history"][:len(reviewed["gate_history"])] == reviewed["gate_history"]
    event = cancelled["gate_history"][-1]
    assert (event["action"], event["comments"], event["user_id"]) == ("cancel", reason, str(users["admin"].user_id))


async def test_apqp13_authorized_cancellation_blocks_further_progress(db, request_as, project):
    body(await transition(request_as, "engineer", project, "submit_gate"))
    before_cancel = body(await transition(request_as, "manager", project, "approve_gate"))
    reason = "客户终止项目，剩余物料退采购"
    cancelled = body(await transition(request_as, "admin", project, "cancel", comments=reason))
    assert cancelled["project_status"] == "cancelled"
    assert cancelled["phase_1_completed_at"] == before_cancel["phase_1_completed_at"]
    assert cancelled["gate_history"][:len(before_cancel["gate_history"])] == before_cancel["gate_history"]
    audit = await db.scalar(select(AuditLog).where(
        AuditLog.record_id == project.project_id, AuditLog.changed_fields["action"].astext == "cancel",
    ))
    assert audit and audit.changed_fields["comments"] == reason
    after = await saved_state(db, project.project_id)
    response = await transition(request_as, "engineer", project, "submit_gate")
    assert response.status_code in INVALID, response.text
    assert await saved_state(db, project.project_id) == after


@pytest.mark.parametrize("blocker", ["客户正式批准", "关键安全验证", "适用法规证据"])
async def test_apqp14_conditional_review_cannot_approve_an_essential_missing_item(db, request_as, project, blocker):
    body(await transition(request_as, "engineer", project, "submit_gate"))
    before = await saved_state(db, project.project_id)
    response = await transition(
        request_as, "manager", project, "approve_gate", comments=f"待补 {blocker}",
        decision="conditional", review_conditions=[{"name": blocker, "status": "pending", "blocking": True}],
    )
    after = await saved_state(db, project.project_id)
    # Either refuse conditional use outright or keep the recorded condition
    # pending without creating a formal approval.
    assert response.status_code in (INVALID | {200}), response.text
    assert (after[0].current_phase, after[0].phase_1_completed_at, after[0].gate_approved_by) == (
        before[0].current_phase, None, None,
    ), response.text
    if response.status_code in INVALID:
        assert after == before


@pytest.mark.parametrize("expired", [False, True], ids=["preparation-only", "expired"])
async def test_apqp14_conditions_keep_the_phase_and_expose_the_due_record(db, request_as, project, scope, expired):
    users, _ = scope
    due = datetime.now(UTC) + timedelta(days=-1 if expired else 7)
    condition = {
        "name": "归档资料后再推进", "owner_id": str(users["engineer"].user_id),
        "due_at": due.isoformat(), "allowed_work": ["准备培训", "准备工装"],
        "verification_evidence": "归档记录及质量负责人复核", "status": "open",
    }
    body(await transition(request_as, "engineer", project, "submit_gate"))
    response = await transition(
        request_as, "manager", project, "approve_gate", decision="conditional",
        review_conditions=[condition],
    )
    current, _ = await saved_state(db, project.project_id)
    assert (
        current.current_phase, current.phase_1_completed_at, current.gate_approved_by,
    ) == (1, None, None), response.text
    if expired and response.status_code in INVALID:
        return
    body(response)
    record = body(await request_as("viewer", "GET", url(project)))
    saved = next((item for item in record.get("review_conditions", []) if item.get("name") == condition["name"]), {})
    for field in ("owner_id", "allowed_work", "verification_evidence"):
        assert saved.get(field) == condition[field], record
    assert datetime.fromisoformat(saved["due_at"]) == due
    assert saved["status"] == ("overdue" if expired else "open")


async def add_dfmea(db, line, approver, drawing_revision):
    suffix = uuid4().hex[:7]
    source = FMEADocument(
        document_no=f"DFMEA-PV42-{suffix}", title=f"PV-42 图纸 {drawing_revision} 密封设计",
        fmea_type="DFMEA", status="approved", product_line_code=line.code, factory_id=line.factory_id,
        created_by=approver.user_id, approved_by=approver.user_id, approved_at=datetime.now(UTC),
        graph_data={"nodes": [], "edges": [], "metadata": {"drawing_revision": drawing_revision}},
    )
    db.add(source)
    await db.flush()
    version = await create_fmea_version(db, source, "approve", f"图纸 {drawing_revision}", approver.user_id)
    return source, version


@pytest.fixture
async def design_package(db, scope):
    users, lines = scope
    line, approver = lines["pump"], users["manager"]
    source, version = await add_dfmea(db, line, approver, "B")
    project = await add_project(
        db, line, users["engineer"], approver=approver, dfmea_id=source.fmea_id, current_phase=2,
    )
    return project, source, version, approver


async def test_apqp15_new_approved_source_version_requires_recheck_before_advancing(db, request_as, design_package):
    project, source, first, approver = design_package
    body(await transition(request_as, "engineer", project, "submit_gate"))
    source.graph_data = {"nodes": [], "edges": [], "metadata": {"drawing_revision": "C"}}
    newer = await create_fmea_version(db, source, "approve", "图纸 C，修改密封设计", approver.user_id)
    assert newer.major_no == first.major_no + 1 and newer.version_id != first.version_id
    before = await saved_state(db, project.project_id)
    decision = await transition(request_as, "manager", project, "approve_gate")
    assert (decision.status_code in INVALID, await saved_state(db, project.project_id)) == (True, before), decision.text


async def test_apqp15_approved_review_retains_the_exact_source_revision(db, request_as, design_package):
    project, source, first, approver = design_package
    body(await transition(request_as, "engineer", project, "submit_gate"))
    approved = body(await transition(request_as, "manager", project, "approve_gate"))
    source.graph_data = {"nodes": [], "edges": [], "metadata": {"drawing_revision": "C"}}
    second = await create_fmea_version(db, source, "approve", "图纸 C 正式批准", approver.user_id)
    original = await db.get(FMEAVersion, first.version_id)
    assert original.snapshot["metadata"]["drawing_revision"] == "B"
    current = body(await request_as("viewer", "GET", url(project)))
    assert current["phase_2_completed_at"] == approved["phase_2_completed_at"]
    event = next(item for item in current["gate_history"] if item["action"] == "approve" and item["phase"] == 2)
    assert event["user_id"] == str(approver.user_id)
    assert event["timestamp"]
    versions = event.get("evidence_versions") or {}
    assert versions.get("dfmea") == str(first.version_id), (
        f"阶段 2 的历史评审必须固定来源版本 {first.version_id}，不能只查询当前版 {second.version_id}"
    )


async def test_apqp16_drawing_change_requires_scoped_review_and_keeps_prior_decision(db, request_as, design_package, scope):
    project, original, first, approver = design_package
    users, lines = scope
    body(await transition(request_as, "engineer", project, "submit_gate"))
    approved = body(await transition(request_as, "manager", project, "approve_gate"))
    unaffected = await add_project(db, lines["other-line"], users["other-line"])
    unaffected_before = await saved_state(db, unaffected.project_id)
    revised, new = await add_dfmea(db, lines["pump"], approver, "C")
    change = {
        "reason": "图纸 C 调整密封槽尺寸",
        "date": "2026-12-01",
        "customer": project.customer_name,
        "part_no": project.product_name,
        "factory_id": str(project.factory_id),
        "process": "OP20",
        "old_version_id": str(first.version_id),
        "new_version_id": str(new.version_id),
    }
    replacement = await request_as("engineer", "PUT", url(project), json={
        "dfmea_id": str(revised.fmea_id), "change_review": change,
    })
    assert replacement.status_code in (INVALID | {200}), replacement.text
    current = body(await request_as("manager", "GET", url(project)))
    assert current["gate_history"][:len(approved["gate_history"])] == approved["gate_history"]
    assert current["phase_2_completed_at"] == approved["phase_2_completed_at"]
    assert await saved_state(db, unaffected.project_id) == unaffected_before
    # Either refuse the direct switch or retain the previous authorization and
    # expose the affected scope for review.
    if replacement.status_code in INVALID:
        assert current["dfmea_id"] == str(original.fmea_id)
    else:
        review = current.get("change_review") or {}
        assert {key: review.get(key) for key in change} == change, current
        assert review.get("status") in {"pending_review", "review_required"}


@pytest.mark.parametrize("actor", ["viewer", "unassigned"])
@pytest.mark.parametrize("endpoint", ["list", "stats"])
async def test_apqp17_list_and_stats_use_the_same_authorized_product_line(db, scope, request_as, endpoint, actor):
    users, lines = scope
    own = await add_project(db, lines["pump"], users["engineer"])
    await add_project(db, lines["other-line"], users["other-line"])
    await add_project(db, lines["other-factory"], users["other-factory"])
    visible = [str(own.project_id)] if actor == "viewer" else []
    result = body(await request_as(actor, "GET", PROJECTS + ("/stats" if endpoint == "stats" else "")))
    if endpoint == "stats":
        assert result["total_projects"] == result["active_count"] == len(visible)
        assert result["phase_distribution"] == ({"1": 1} if visible else {})
    else:
        assert result["total"] == len(visible)
        assert [item["project_id"] for item in result["items"]] == visible


@pytest.mark.parametrize("outside", ["other-line", "other-factory"])
@pytest.mark.parametrize("operation", ["read", "edit", "review"])
async def test_apqp17_outside_project_cannot_be_read_or_written(db, scope, request_as, operation, outside):
    users, lines = scope
    protected = await add_project(db, lines[outside], users[outside], phase_status="pending_approval")
    owner_view = body(await request_as(outside, "GET", url(protected)))
    assert owner_view["project_id"] == str(protected.project_id)
    before = await saved_state(db, protected.project_id)
    if operation == "read":
        denied = await request_as("viewer", "GET", url(protected))
    elif operation == "edit":
        denied = await request_as("engineer", "PUT", url(protected), json={"description": "未授权修改"})
    else:
        denied = await transition(request_as, "manager", protected, "approve_gate")
    assert (denied.status_code in DENIED, await saved_state(db, protected.project_id)) == (True, before), denied.text


@pytest.mark.parametrize("outside", ["other-line", "other-factory"])
async def test_apqp17_scope_of_existing_project_cannot_be_moved_by_engineer(db, request_as, project, scope, outside):
    _, lines = scope
    before = await saved_state(db, project.project_id)
    denied = await request_as("engineer", "PUT", url(project), json={"product_line_code": lines[outside].code})
    assert (denied.status_code in (DENIED | INVALID), await saved_state(db, project.project_id)) == (
        True, before,
    ), denied.text


async def test_apqp17_viewer_of_project_cannot_see_restricted_source_metadata(db, request_as, design_package):
    project, source, _, _ = design_package
    source_reply = await request_as("viewer", "GET", f"/api/fmea/{source.fmea_id}")
    assert source_reply.status_code in DENIED, source_reply.text
    own = body(await request_as("viewer", "GET", url(project)))
    assert own["project_id"] == str(project.project_id)
    assert source.document_no not in str(own), "允许读 APQP 的账号仍须独立检查它能否访问关联 FMEA"


async def test_apqp17_manager_not_assigned_to_project_cannot_approve(db, request_as, project):
    body(await transition(request_as, "engineer", project, "submit_gate"))
    before = await saved_state(db, project.project_id)
    denied = await transition(request_as, "other-manager", project, "approve_gate")
    assert (denied.status_code in DENIED, await saved_state(db, project.project_id)) == (True, before), denied.text


async def test_apqp17_user_with_no_assigned_line_cannot_read_project_by_id(db, request_as, project):
    before = await saved_state(db, project.project_id)
    denied = await request_as("unassigned", "GET", url(project))
    assert (denied.status_code in DENIED, await saved_state(db, project.project_id)) == (True, before), denied.text


async def wait_for_contending_decisions(sessions, tag, tasks):
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :tag AND wait_event_type = 'Lock'"
            ), {"tag": tag})
            if waiting + sum(task.done() for task in tasks) >= len(tasks):
                return
            await observer.rollback()
            await asyncio.sleep(0.02)


async def test_apqp13_concurrent_approve_and_reject_commit_one_decision(mig_db_url, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as setup:
            factory = Factory(code="APQP-RACE", name="苏州工厂")
            setup.add(factory)
            await setup.flush()
            line = ProductLine(code="APQP-RACE", name="泵阀线", factory_id=factory.id)
            setup.add(line)
            await setup.flush()
            approver = await add_actor(setup, "approver", PermissionLevel.APPROVE, line)
            project = await add_project(setup, line, approver, phase_status="pending_approval")
            await setup.commit()

        tag = f"apqp-{uuid4().hex[:8]}"

        async def request_db():
            async with sessions() as session:
                await session.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
            sessions() as locker,
        ):
            await locker.scalar(select(APQPProject.project_id).where(
                APQPProject.project_id == project.project_id,
            ).with_for_update())
            path = url(project) + "/transition"
            # Same reviewer and same submitted version. Both requests are in
            # flight before the actual PostgreSQL row is released.
            tasks = [
                asyncio.create_task(client.post(path, headers=auth(approver), json={
                    "action": "approve_gate", "comments": "交付物齐全",
                })),
                asyncio.create_task(client.post(path, headers=auth(approver), json={
                    "action": "reject_gate", "comments": "证据需要复核",
                })),
            ]
            try:
                await asyncio.wait_for(wait_for_contending_decisions(sessions, tag, tasks), timeout=10)
            finally:
                await locker.rollback()
                responses = await asyncio.gather(*tasks)

        async with sessions() as reader:
            state, audits = await saved_state(reader, project.project_id)
        winning = [response for response in responses if response.is_success]
        denied = [response for response in responses if response.status_code in INVALID]
        assert (len(winning), len(denied), len(audits), len(state.gate_history)) == (1, 1, 1, 1), [
            response.status_code for response in responses
        ]
        assert state.current_phase == winning[0].json()["current_phase"]
        assert state.phase_status == winning[0].json()["phase_status"]
        assert bool(state.phase_1_completed_at) == (state.current_phase == 2)
    finally:
        await engine.dispose()


@pytest.fixture
async def tenant_projects(sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tables = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        APQPProject, FMEADocument, ControlPlan, SupplierPPAPSubmission, AuditLog,
    )
    tenants = []
    records = []
    factory_id = uuid4()
    try:
        async with sessionmaker() as setup:
            for namespace in ("a", "b"):
                slug = f"apqp{namespace}{uuid4().hex[:8]}"
                tenant = Tenant(
                    slug=slug, subdomain=slug, name=slug, schema_name=slug_to_schema_name(slug), status="active",
                )
                tenants.append(tenant)
                setup.add(tenant)
                await setup.flush()
                await setup.execute(text(f'CREATE SCHEMA "{tenant.schema_name}"'))
                for model in tables:
                    name = model.__tablename__
                    await setup.execute(text(
                        f'CREATE TABLE "{tenant.schema_name}"."{name}" (LIKE public."{name}" INCLUDING DEFAULTS)'
                    ))
                await setup.execute(text(set_search_path_sql(tenant.schema_name).replace("SET ", "SET LOCAL ", 1)))
                setup.add(Factory(id=factory_id, code="APQP", name="苏州工厂"))
                line = ProductLine(code="PV42", name="泵阀线", factory_id=factory_id)
                setup.add(line)
                await setup.flush()
                actor = await add_actor(setup, "manager", PermissionLevel.APPROVE, line)
                records.append((tenant, actor, await add_project(setup, line, actor, phase_status="pending_approval")))
                await setup.execute(text("SET LOCAL search_path TO public"))
            await setup.commit()

        yield records
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_apqp17_tenant_boundary_covers_projects_statistics_and_decisions(tenant_projects, sessionmaker):
    (tenant_a, user_a, project_a), (tenant_b, user_b, project_b) = tenant_projects

    def tenant_headers(tenant, user, *, requested=None):
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": (requested or tenant).slug}

    headers_a = tenant_headers(tenant_a, user_a)
    headers_b = tenant_headers(tenant_b, user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as request:
        before = body(await request.get(url(project_a), headers=headers_a))
        listing = body(await request.get(PROJECTS, headers=headers_b))
        assert [item["project_id"] for item in listing["items"]] == [str(project_b.project_id)]
        stats = body(await request.get(f"{PROJECTS}/stats", headers=headers_b))
        assert stats["total_projects"] == 1
        detail = await request.get(url(project_a), headers=headers_b)
        decision = await request.post(url(project_a) + "/transition", headers=headers_b, json={"action": "approve_gate"})
        wrong_tenant = await request.get(url(project_a), headers=tenant_headers(tenant_a, user_a, requested=tenant_b))
        assert (detail.status_code, decision.status_code, wrong_tenant.status_code) == (404, 404, 403)
        assert body(await request.get(url(project_a), headers=headers_a)) == before

    async with sessionmaker() as reader:
        await reader.execute(text(set_search_path_sql(tenant_a.schema_name).replace("SET ", "SET LOCAL ", 1)))
        state, audits = await saved_state(reader, project_a.project_id)
    assert state.phase_status == "pending_approval" and state.phase_1_completed_at is None and not audits
