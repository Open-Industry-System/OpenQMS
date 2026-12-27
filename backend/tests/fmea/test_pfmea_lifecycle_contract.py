"""PF-12–15、17、19–20：经身份认证的 PFMEA 生命周期及控制计划门禁。"""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_db
from app.core.permissions import PermissionLevel
from app.core.tenant_context import TenantContextMiddleware
from app.main import app
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.cp_sync_outbox import CPSyncOutbox
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.services import cp_sync_worker
from app.services.version_service import create_fmea_version
from tests.fmea.pfmea_contract_data import (
    accepted_control,
    node,
    pump_graph,
    structured_pump_graph,
    sync_payload,
)
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
REVISION_REASON = "OP20 更换装配工装并新增到位检测"
REJECTED = (403, 404)


@pytest.fixture
async def lines(db, default_factory):
    other = Factory(code=f"F-{uuid4().hex[:8]}", name="其他工厂")
    db.add(other)
    await db.flush()
    result = {
        scope: ProductLine(code=f"PL-{uuid4().hex[:8]}", name=scope, factory_id=factory.id)
        for scope, factory in [
            ("pump", default_factory), ("other_line", default_factory), ("other_plant", other)
        ]
    }
    db.add_all(result.values())
    await db.flush()
    return result


@pytest.fixture
async def actors(db, lines):
    result = {}
    for actor, permission in [
        ("viewer", PermissionLevel.VIEW),
        ("engineer", PermissionLevel.EDIT),
        ("colleague", PermissionLevel.EDIT),
        ("manager", PermissionLevel.APPROVE),
    ]:
        role = RoleDefinition(
            role_key=f"{actor}-{uuid4().hex[:8]}", name_zh=actor, name_en=actor,
        )
        db.add(role)
        await db.flush()
        db.add_all(
            RolePermission(role_id=role.id, module=module, permission_level=permission)
            for module in ("fmea", "planning")
        )
        user = User(
            username=role.role_key, role_id=role.id, legacy_role="viewer",
            password_hash="unused", factory_id=lines["pump"].factory_id,
        )
        db.add(user)
        await db.flush()
        await seed_employee_session(db, user)
        db.add(UserProductLine(user_id=user.user_id, product_line_code=lines["pump"].code))
        result[actor] = user
    await db.flush()
    return result


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def send(actor, method, path, *, claims=None, headers=None, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id), **(claims or {})})
            return await client.request(
                method, f"/api{path}", headers={"Authorization": f"Bearer {token}", **(headers or {})}, **kwargs,
            )

        yield send


@pytest.fixture
async def make_doc(db, lines, actors):
    async def create(scope="pump", status="draft", title="泵体装配", graph=None):
        line = lines[scope]
        doc = FMEADocument(
            document_no=f"PFMEA-PV42-{uuid4().hex[:8]}",
            title=title,
            fmea_type="PFMEA",
            factory_id=line.factory_id,
            product_line_code=line.code,
            status=status,
            graph_data=pump_graph() if graph is None else graph,
            created_by=actors["engineer"].user_id,
        )
        db.add(doc)
        await db.flush()
        if status == "approved":
            doc.approved_by = actors["manager"].user_id
            doc.approved_at = datetime.now(UTC)
            await create_fmea_version(db, doc, "approve", "批准 V1", doc.approved_by)
        return doc

    return create


def body(response):
    assert response.status_code == 200, response.text
    return response.json()


async def transition(request_as, actor, doc, target, reason=None):
    return await request_as(
        actor, "POST", f"/fmea/{doc.fmea_id}/transition", json={"target_status": target, "reason": reason},
    )


async def sync_requests(db, doc):
    result = await db.scalars(select(CPSyncOutbox).where(CPSyncOutbox.fmea_id == doc.fmea_id))
    return result.all()


async def saved_state(db, doc):
    await db.refresh(doc)
    versions = await db.scalars(select(FMEAVersion.version_id).where(FMEAVersion.fmea_id == doc.fmea_id))
    events = await db.scalars(select(GraphSyncOutbox.id).where(GraphSyncOutbox.aggregate_id == doc.fmea_id))
    audits = await db.scalars(select(AuditLog.log_id).where(AuditLog.record_id == doc.fmea_id))
    return (
        doc.status, doc.title, deepcopy(doc.graph_data), doc.version, doc.lock_version,
        doc.approved_by, doc.approved_at, set(versions), set(events), set(audits),
        {event.id for event in await sync_requests(db, doc)},
    )


@pytest.mark.parametrize("scope,status,actor,operation,expected", [
    ("pump", "draft", "viewer", "edit", (403,)),
    ("pump", "draft", "viewer", "in_review", (403,)),
    ("pump", "in_review", "viewer", "approved", (403,)),
    ("pump", "in_review", "engineer", "approved", (403,)),
    ("pump", "in_review", "engineer", "rework", (403,)),
    ("pump", "draft", "manager", "approved", (400, 409, 422)),
    ("pump", "in_review", "engineer", "edit", (409,)),
    ("pump", "approved", "engineer", "edit", (409,)),
    ("other_line", "draft", "engineer", "detail", REJECTED),
    ("other_line", "draft", "engineer", "edit", REJECTED),
    ("other_line", "approved", "engineer", "history", REJECTED),
    ("other_line", "approved", "engineer", "snapshot", REJECTED),
    ("other_line", "in_review", "manager", "approved", REJECTED),
    ("other_plant", "draft", "engineer", "detail", REJECTED),
    ("other_plant", "draft", "engineer", "in_review", REJECTED),
    ("other_plant", "approved", "engineer", "snapshot", REJECTED),
])
async def test_pf12_role_scope_and_state(db, make_doc, request_as, scope, status, actor, operation, expected):
    doc = await make_doc(scope, status)
    before = await saved_state(db, doc)
    path = f"/fmea/{doc.fmea_id}"
    if operation == "edit":
        response = await request_as(actor, "PUT", path, json={"title": "尝试修改", "lock_version": doc.lock_version})
    elif operation in {"detail", "history", "snapshot"}:
        suffix = {"detail": "", "history": "/versions", "snapshot": "/versions/1/0"}[operation]
        response = await request_as(actor, "GET", path + suffix)
    else:
        response = await transition(request_as, actor, doc, operation, "评审结论")
    assert response.status_code in expected, f"{operation}: {response.status_code}"
    assert await saved_state(db, doc) == before


@pytest.mark.parametrize("method,suffix,payload", [
    ("GET", "", None),
    ("GET", "/versions", None),
    ("GET", "/versions/1/0", None),
    ("POST", "/transition", {"target_status": "rework", "reason": REVISION_REASON}),
])
async def test_pf12_pfmea_routes_reject_foreign_tenant_jwt(
    db, monkeypatch, make_doc, request_as, method, suffix, payload,
):
    from app.config import settings

    doc = await make_doc(status="approved")
    before = await saved_state(db, doc)
    selected_tenant = SimpleNamespace(
        id=uuid4(), slug="plant-b", status="active", schema_name="tenant_plant_b", generation=1,
    )

    async def resolve_slug(_middleware, slug):
        assert slug == "plant-b"
        return selected_tenant

    # Test the HTTP tenant/auth boundary; tenant registry lookup is the fixture.
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(TenantContextMiddleware, "_resolve_by_slug", resolve_slug)
    response = await request_as(
        "manager", method, f"/fmea/{doc.fmea_id}{suffix}",
        claims={"tenant_id": str(uuid4())}, headers={"X-Tenant-ID": "plant-b"}, json=payload,
    )
    assert response.status_code == 403, response.text
    assert "tenant mismatch" in response.text.lower()
    assert await saved_state(db, doc) == before


async def update_evidence(request_as, doc, evidence):
    path = f"/fmea/{doc.fmea_id}"
    detail = body(await request_as("engineer", "GET", path))
    graph = detail["graph_data"]
    action = node(graph, "action-a")
    action["verification_evidence"] = evidence
    action["action_taken"] += f"。补录验证报告 {evidence}"
    return body(await request_as("engineer", "PUT", path, json={
        "graph_data": graph, "lock_version": detail["lock_version"],
    }))


async def test_pf13_return_resubmit_approve(db, make_doc, actors, request_as):
    doc = await make_doc()
    path = f"/fmea/{doc.fmea_id}/versions"
    assert body(await transition(request_as, "engineer", doc, "in_review"))["status"] == "in_review"
    before = await saved_state(db, doc)
    refused = await transition(request_as, "manager", doc, "rework", "  ")
    assert refused.status_code in (400, 409, 422)
    assert await saved_state(db, doc) == before

    reason = "补充到位检测验证依据"
    assert body(await transition(request_as, "manager", doc, "rework", reason))["status"] == "rework"
    updated = await update_evidence(request_as, doc, "PV-018")
    body(await transition(request_as, "engineer", doc, "in_review"))
    approved = body(await transition(request_as, "manager", doc, "approved"))
    assert approved["status"] == "approved"
    assert approved["approved_by"] == str(actors["manager"].user_id) and approved["approved_at"]

    history = body(await request_as("viewer", "GET", path))["items"]
    ordered = sorted(history, key=lambda v: (v["major_no"], v["minor_no"]))
    assert [v["change_type"] for v in ordered] == ["submit", "submit", "approve"]
    assert [v["created_by"] for v in ordered] == [
        str(actors["engineer"].user_id), str(actors["engineer"].user_id), str(actors["manager"].user_id),
    ]
    assert all(v["created_at"] for v in ordered)
    snapshots = []
    for item in ordered:
        detail = body(await request_as("viewer", "GET", f"{path}/{item['major_no']}/{item['minor_no']}"))
        snapshots.append(detail["snapshot"])
    assert node(snapshots[0], "action-a")["verification_evidence"] == "PV-017"
    assert "PV-018" not in node(snapshots[0], "action-a")["action_taken"]
    assert snapshots[1] == snapshots[2] == updated["graph_data"]
    assert "PV-018" in node(snapshots[2], "action-a")["action_taken"]

    audits = await db.scalars(select(AuditLog).where(AuditLog.record_id == doc.fmea_id, AuditLog.action == "TRANSITION"))
    assert any(
        log.changed_fields.get("reason") == reason and log.operated_by == actors["manager"].user_id for log in audits
    )
    events = await sync_requests(db, doc)
    assert [str(event.fmea_version_id) for event in events] == [ordered[-1]["version_id"]]


async def test_pf14_stale_edit_keeps_first_save(make_doc, request_as):
    doc = await make_doc()
    path = f"/fmea/{doc.fmea_id}"
    first = body(await request_as("engineer", "GET", path))
    stale = body(await request_as("colleague", "GET", path))
    assert stale["lock_version"] == first["lock_version"]
    body(await request_as("engineer", "PUT", path, json={"title": "第一次修改", "lock_version": first["lock_version"]}))
    conflict = await request_as(
        "colleague", "PUT", path, json={"title": "第二次修改", "lock_version": stale["lock_version"]},
    )
    assert conflict.status_code == 409
    fresh = body(await request_as("colleague", "GET", path))
    assert fresh["title"] == "第一次修改" and fresh["lock_version"] > stale["lock_version"]
    merged = "第一次修改、第二次修改"
    body(await request_as("colleague", "PUT", path, json={"title": merged, "lock_version": fresh["lock_version"]}))
    reopened = body(await request_as("engineer", "GET", path))
    assert reopened["title"] == merged and reopened["status"] == "draft"


async def test_pf15_viewer_finds_own_published_analysis(make_doc, request_as, actors):
    title = f"泵体授权-{uuid4().hex[:8]}"
    own = await make_doc("pump", "approved", title)
    await make_doc("other_line", "approved", title)
    await make_doc("other_plant", "approved", title)
    listing = body(await request_as("viewer", "GET", "/fmea", params={
        "status": "approved", "search": title, "fmea_type": "PFMEA",
    }))
    assert listing["total"] == 1
    assert [item["fmea_id"] for item in listing["items"]] == [str(own.fmea_id)]
    detail = body(await request_as("viewer", "GET", f"/fmea/{own.fmea_id}"))
    assert detail["status"] == "approved" and detail["approved_by"] == str(actors["manager"].user_id)
    assert detail["approved_at"]
    version = body(await request_as("viewer", "GET", f"/fmea/{own.fmea_id}/versions/1/0"))
    assert detail["graph_data"] == version["snapshot"] == pump_graph()
    assert version["change_type"] == "approve"


@pytest.mark.parametrize("actor,scope", [
    ("viewer", "pump"), ("engineer", "other_line"), ("engineer", "other_plant"),
])
async def test_pf17_legacy_manager_rework_is_still_guarded(db, make_doc, request_as, actor, scope):
    doc = await make_doc(scope, "approved")
    before = await saved_state(db, doc)
    all_ids = set(await db.scalars(select(FMEADocument.fmea_id)))
    response = await transition(request_as, actor, doc, "rework", REVISION_REASON)
    assert response.status_code in REJECTED
    assert await saved_state(db, doc) == before
    assert set(await db.scalars(select(FMEADocument.fmea_id))) == all_ids


@pytest.fixture
async def make_plan(db):
    async def create(doc, *, linked=True, source_version=None):
        cp = ControlPlan(
            document_no=f"CP-PV42-{uuid4().hex[:8]}",
            title="PV-42 现场控制计划",
            fmea_ref_id=doc.fmea_id if linked else None,
            source_fmea_version_id=source_version,
            product_line_code=doc.product_line_code,
            factory_id=doc.factory_id,
        )
        db.add(cp)
        await db.flush()
        authored = {"control_method": "OP30 下线气密试验", "reaction_plan": "停线隔离并复查受影响批次"}
        if source_version is not None:
            version = await db.get(FMEAVersion, source_version)
            fields = accepted_control(version, "op20", "op20-function", authored)
        else:
            fields = {
                **authored, "step_no": "OP20", "process_name": "密封圈装配",
                "source_fmea_node_id": "op20" if linked else None,
                "product_characteristic": "密封圈装配到位", "special_class": "SC",
                "process_characteristic": "导向套定位间隙", "specification_tolerance": "沿用原装配要求",
            }
        item = ControlPlanItem(cp_id=cp.cp_id, factory_id=doc.factory_id, **fields)
        db.add(item)
        await db.flush()
        return cp, item

    return create


async def plan_state(db, cp, item):
    await db.refresh(cp)
    await db.refresh(item)
    return (
        cp.sync_pending,
        cp.source_fmea_version_id,
        item.step_no,
        item.specification_tolerance,
        item.control_method,
        item.reaction_plan,
    )


async def plan_audit(db, cp):
    result = await db.scalars(select(AuditLog).where(
        AuditLog.record_id == cp.cp_id,
        AuditLog.table_name == "control_plans",
        AuditLog.action == "UPDATE",
    ))
    return result.all()


async def test_pf19_notifications_start_on_approval_and_retry_is_idempotent(
    db, make_doc, make_plan, request_as, monkeypatch,
):
    doc = await make_doc()
    plans = [await make_plan(doc), await make_plan(doc)]
    unrelated = await make_plan(doc, linked=False)
    original = [await plan_state(db, *plan) for plan in plans]
    unrelated_before = await plan_state(db, *unrelated)

    # Saving a completed analysis, submission and return do not notify CP.
    body(await request_as("engineer", "PUT", f"/fmea/{doc.fmea_id}", json={"title": "PV-42 工艺确认"}))
    assert await sync_requests(db, doc) == []
    body(await transition(request_as, "engineer", doc, "in_review"))
    assert await sync_requests(db, doc) == []
    body(await transition(request_as, "manager", doc, "rework", "确认新导向套验证结论"))
    assert await sync_requests(db, doc) == []
    body(await transition(request_as, "engineer", doc, "in_review"))
    assert await sync_requests(db, doc) == []

    body(await transition(request_as, "manager", doc, "approved"))
    v1 = body(await request_as("viewer", "GET", f"/fmea/{doc.fmea_id}/versions/1/0"))
    event, = await sync_requests(db, doc)
    assert event.event_type == "cp.sync_pending_set"
    assert str(event.fmea_version_id) == v1["version_id"]
    assert [await plan_state(db, *plan) for plan in plans] == original

    async def unavailable(*args):
        raise RuntimeError("模拟控制计划处理暂时不可用")

    with monkeypatch.context() as patch:
        patch.setattr(cp_sync_worker, "apply_cp_sync_pending", unavailable)
        assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 0

    await db.refresh(event)
    assert event.status == "pending" and event.attempt_count == 1
    assert event.processed_at is None
    assert [await plan_state(db, *plan) for plan in plans] == original
    event.next_attempt_at = datetime.now(UTC)
    await db.flush()
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 0
    await db.refresh(event)
    assert event.status == "completed" and event.processed_at
    for (cp, item), previous in zip(plans, original, strict=True):
        assert await plan_state(db, cp, item) == (True, *previous[1:])
        audit, = await plan_audit(db, cp)
        assert audit.changed_fields["trigger_fmea_version_id"] == v1["version_id"]
        assert "source_fmea_version_id" not in audit.changed_fields
    assert await plan_state(db, *unrelated) == unrelated_before
    assert await plan_audit(db, unrelated[0]) == []


@pytest.fixture
async def plan_for_v1(db, make_doc, make_plan, request_as):
    doc = await make_doc(status="approved", graph=structured_pump_graph())
    history = f"/fmea/{doc.fmea_id}/versions"
    v1 = body(await request_as("viewer", "GET", f"{history}/1/0"))
    version_id = await db.scalar(select(FMEAVersion.version_id).where(
        FMEAVersion.fmea_id == doc.fmea_id, FMEAVersion.change_type == "approve",
    ))
    return doc, v1, await make_plan(doc, source_version=version_id)


async def revise_control_requirements(db, doc, request_as, *, add_process_characteristic=False):
    # The existing manager rework route seeds an editable copy for this CP test.
    # The separate engineer-revision action is tested at the browser boundary.
    body(await transition(request_as, "manager", doc, "rework", REVISION_REASON))
    # Fill the same proposed change in the actual document update entry.
    graph = deepcopy(doc.graph_data)
    product = node(graph, "op20-function")["characteristics"][0]
    product["specification"] = "整圈正确入槽且到位检测通过"
    if add_process_characteristic:
        node(graph, "machine-function")["characteristics"] = [{
            **node(structured_pump_graph(include_process=True), "machine-function")["characteristics"][0],
            "related_product_characteristic_ids": [product["id"]],
        }]
    node(graph, "dc-a")["name"] = "OP20 装配到位联锁及 OP30 气密试验"
    body(await request_as("engineer", "PUT", f"/fmea/{doc.fmea_id}", json={
        "graph_data": graph, "lock_version": doc.lock_version,
    }))
    assert await sync_requests(db, doc) == []
    body(await transition(request_as, "engineer", doc, "in_review"))
    assert await sync_requests(db, doc) == []


async def test_pf19_reapproval_keeps_v1_until_manager_applies_preview(db, request_as, plan_for_v1):
    doc, v1, (cp, item) = plan_for_v1
    cp_path = f"/control-plans/{cp.cp_id}"
    original = await plan_state(db, cp, item)
    await revise_control_requirements(db, doc, request_as)
    assert await plan_state(db, cp, item) == original

    body(await transition(request_as, "manager", doc, "approved"))
    v2 = body(await request_as("viewer", "GET", f"/fmea/{doc.fmea_id}/versions/2/0"))
    assert v2["change_type"] == "approve"
    assert body(await request_as("viewer", "GET", f"/fmea/{doc.fmea_id}/versions/1/0")) == v1
    event, = await sync_requests(db, doc)
    assert str(event.fmea_version_id) == v2["version_id"] != v1["version_id"]
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    assert await plan_state(db, cp, item) == (True, *original[1:])

    preview = body(await request_as("manager", "GET", f"{cp_path}/sync-preview"))
    assert preview["fmea_version_id"] == v2["version_id"]
    change, = [row for row in preview["items"] if row["item_id"] == str(item.item_id)]
    assert change["step_no"] == "OP20" and change["action"] == "sync"
    assert change["merged_value"]["specification_tolerance"] == "整圈正确入槽且到位检测通过"
    selection = sync_payload(preview, change)
    assert (await request_as("viewer", "POST", f"{cp_path}/sync-from-fmea", json=selection)).status_code == 403
    assert await plan_state(db, cp, item) == (True, *original[1:])
    body(await request_as("manager", "POST", f"{cp_path}/sync-from-fmea", json=selection))
    actual = await plan_state(db, cp, item)
    assert actual[0] is False and str(actual[1]) == v2["version_id"]
    assert actual[2:4] == ("OP20", "整圈正确入槽且到位检测通过")


async def test_pf19_preview_uses_last_approved_version_while_revision_is_in_review(db, request_as, plan_for_v1):
    doc, v1, (cp, _) = plan_for_v1
    await revise_control_requirements(db, doc, request_as)
    preview = body(await request_as("manager", "GET", f"/control-plans/{cp.cp_id}/sync-preview"))
    assert preview["fmea_version_id"] == v1["version_id"], "预览须基于最后一次批准的 PFMEA 快照"
    assert not cp.sync_pending and str(cp.source_fmea_version_id) == v1["version_id"]


async def test_pf19_sync_cannot_apply_pending_review_changes(db, request_as, plan_for_v1):
    doc, v1, (cp, item) = plan_for_v1
    await revise_control_requirements(db, doc, request_as)
    submit_version = body(await request_as("viewer", "GET", f"/fmea/{doc.fmea_id}/versions/1/1"))
    cp_path = f"/control-plans/{cp.cp_id}"
    preview = body(await request_as("manager", "GET", f"{cp_path}/sync-preview"))
    response = await request_as(
        "manager", "POST", f"{cp_path}/sync-from-fmea",
        json=sync_payload(preview, source_version_id=submit_version["version_id"]),
    )
    assert response.status_code == 409, response.text
    _, applied_source, _, applied_requirement, _, _ = await plan_state(db, cp, item)
    assert str(applied_source) == v1["version_id"], "待评审快照被写为控制计划来源"
    assert applied_requirement != "整圈正确入槽且到位检测通过"


async def test_pf19_each_approval_enqueues_its_own_notice(db, make_doc, make_plan, request_as):
    doc = await make_doc()
    cp, _ = await make_plan(doc)
    body(await transition(request_as, "engineer", doc, "in_review"))
    body(await transition(request_as, "manager", doc, "approved"))
    v1, = await sync_requests(db, doc)
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    body(await transition(request_as, "manager", doc, "rework", REVISION_REASON))
    await update_evidence(request_as, doc, "PV-019")
    body(await transition(request_as, "engineer", doc, "in_review"))
    body(await transition(request_as, "manager", doc, "approved"))
    versions = body(await request_as("viewer", "GET", f"/fmea/{doc.fmea_id}/versions", params={"major_only": True}))
    assert {str(event.fmea_version_id) for event in await sync_requests(db, doc)} == {
        row["version_id"] for row in versions["items"]
    }
    assert len(versions["items"]) == 2
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    audit, = await plan_audit(db, cp)
    assert audit.changed_fields["trigger_fmea_version_id"] == str(v1.fmea_version_id)



@pytest.mark.parametrize("effect_source", ["dfmea", "drawing"])
async def test_pf20_design_source_is_saved_and_traceable_from_published_snapshot(make_doc, request_as, effect_source):
    graph = pump_graph()
    if effect_source == "drawing":
        node(graph, "effect")["design_input"] = {
            "document_no": "PV42-DRAWING", "version": "B", "reference": "密封要求",
            "applicability": "本工序无适用的 DFMEA 输入，按图纸密封要求评估",
        }
    doc = await make_doc()
    path = f"/fmea/{doc.fmea_id}"
    body(await request_as("engineer", "PUT", path, json={"graph_data": graph, "lock_version": doc.lock_version}))
    body(await transition(request_as, "engineer", doc, "in_review"))
    body(await transition(request_as, "manager", doc, "approved"))

    published = body(await request_as("viewer", "GET", f"{path}/versions/1/0"))["snapshot"]
    for item in ("effect", "op20-function"):
        assert node(published, item).get("design_input") == node(graph, item)["design_input"]
    assert {"source": "op20", "type": "HAS_FUNCTION", "target": "op20-function"} in published["edges"]


@pytest.fixture
async def preview_op20(db, plan_for_v1, request_as):
    doc, _, (cp, item) = plan_for_v1
    await revise_control_requirements(db, doc, request_as, add_process_characteristic=True)
    body(await transition(request_as, "manager", doc, "approved"))
    preview = body(await request_as("manager", "GET", f"/control-plans/{cp.cp_id}/sync-preview"))
    return cp, item, preview


async def test_pf20_product_special_characteristic_stays_on_its_process_step(preview_op20):
    _, _, preview = preview_op20
    rows = [row for row in preview["items"] if row["action"] != "delete"]
    assert {
        (row["step_no"], row["merged_value"].get("product_characteristic"))
        for row in rows if row["merged_value"].get("special_class") == "SC"
    } == {("OP20", "密封圈装配到位")}
    assert all("气密试验" not in (row["merged_value"].get("product_characteristic") or "") for row in rows)


async def test_pf20_keeps_process_characteristic_as_a_separate_check(preview_op20):
    _, _, preview = preview_op20
    rows = [row for row in preview["items"] if row["action"] != "delete"]
    assert any(
        row["step_no"] == "OP20"
        and row["merged_value"].get("process_characteristic") == "导向套定位间隙"
        and row["merged_value"].get("product_characteristic") != "密封圈装配到位"
        for row in rows
    ), "工装间隙应有独立检查项目"


async def test_pf20_applied_control_plan_links_detection_and_reaction(db, request_as, preview_op20):
    cp, item, preview = preview_op20
    cp_path = f"/control-plans/{cp.cp_id}"
    changed, = [row for row in preview["items"] if row["item_id"] == str(item.item_id)]
    assert changed["step_no"] == "OP20"
    body(await request_as("manager", "POST", f"{cp_path}/sync-from-fmea", json=sync_payload(preview, changed)))
    await db.refresh(item)
    assert item.source_fmea_node_id == "op20"
    assert item.control_method == "OP30 下线气密试验"
    assert item.reaction_plan == "停线隔离并复查受影响批次"

    source = body(await request_as("viewer", "GET", f"/fmea/{cp.fmea_ref_id}/versions/2/0"))
    method = node(source["snapshot"], "dc-a")["name"]
    assert "到位联锁" in method and "气密" in method
    assert item.source_characteristic_ref["accepted_source_version_id"] == source["version_id"]

    draft = body(await request_as("engineer", "GET", cp_path))
    row, = draft["items"]
    row["control_method"] = method
    saved = body(await request_as("engineer", "PUT", cp_path, json={
        "items": [row], "lock_version": draft["lock_version"],
    }))
    updated, = saved["items"]
    assert updated["control_method"] == method
    assert updated["reaction_plan"] == "停线隔离并复查受影响批次"
