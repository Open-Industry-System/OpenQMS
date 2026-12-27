"""DF-12–15、17：使用受工厂和产品线授权的真实测试账号，走 DFMEA HTTP API。"""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_db
from app.core.permissions import PermissionLevel
from app.main import app
from app.models.audit import AuditLog
from app.models.cp_sync_outbox import CPSyncOutbox
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.services.version_service import create_fmea_version
from tests.fmea.dfmea_contract_data import node, pump_graph
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def lines(db, default_factory):
    other = Factory(code=f"F-{uuid4().hex[:8]}", name="其他工厂")
    db.add(other)
    await db.flush()
    locations = {"pump": default_factory, "other_line": default_factory, "other_plant": other}
    result = {}
    for key, factory in locations.items():
        line = ProductLine(code=f"PL-{uuid4().hex[:8]}", name=key, factory_id=factory.id)
        db.add(line)
        result[key] = line
    await db.flush()
    return result


@pytest.fixture
async def actors(db, lines):
    """独立于系统默认种子，按场景中明确分配的权限与产品线登录。"""
    actors = {}
    roles = {}
    line = lines["pump"]
    for name, key, level in [
        ("viewer", "viewer", PermissionLevel.VIEW),
        ("engineer", "planning_qe", PermissionLevel.EDIT),
        ("colleague", "planning_qe", PermissionLevel.EDIT),
        ("manager", "manager", PermissionLevel.APPROVE),
    ]:
        if key not in roles:
            role = RoleDefinition(role_key=f"{key}-{uuid4().hex[:8]}", name_zh=key, name_en=key)
            db.add(role)
            await db.flush()
            db.add(RolePermission(role_id=role.id, module="fmea", permission_level=level))
            roles[key] = role
        user = User(
            user_id=uuid4(),
            username=f"{name}-{uuid4().hex[:8]}",
            role_id=roles[key].id,
            legacy_role=key,
            password_hash="unused",
            factory_id=line.factory_id,
        )
        db.add(user)
        await db.flush()
        await seed_employee_session(db, user)
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
        actors[name] = user
    await db.flush()
    return actors


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(
                method, f"/api/fmea{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs
            )

        yield send


@pytest.fixture
async def make_doc(db, lines, actors):
    async def create(scope="pump", status="draft", title="泵体密封设计"):
        line = lines[scope]
        doc = FMEADocument(
            document_no=f"DFMEA-{uuid4().hex[:12]}",
            title=title,
            fmea_type="DFMEA",
            factory_id=line.factory_id,
            product_line_code=line.code,
            status=status,
            graph_data=pump_graph(),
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


async def saved_state(db, doc):
    await db.refresh(doc)
    versions = await db.scalars(select(FMEAVersion.version_id).where(FMEAVersion.fmea_id == doc.fmea_id))
    events = await db.scalars(select(GraphSyncOutbox.id).where(GraphSyncOutbox.aggregate_id == doc.fmea_id))
    transitions = await db.scalars(
        select(AuditLog.log_id).where(AuditLog.record_id == doc.fmea_id, AuditLog.action == "TRANSITION")
    )
    return (
        doc.status,
        doc.title,
        deepcopy(doc.graph_data),
        doc.lock_version,
        doc.version,
        doc.approved_by,
        doc.approved_at,
        set(versions),
        set(events),
        set(transitions),
    )


def body(response):
    assert response.status_code == 200, response.text
    return response.json()


async def transition(request_as, actor, doc, target, reason=None):
    return await request_as(
        actor, "POST", f"/{doc.fmea_id}/transition", json={"target_status": target, "reason": reason}
    )


@pytest.mark.parametrize(
    "scope,status,actor,operation,expected",
    [
        ("pump", "draft", "viewer", "edit", (403,)),
        ("pump", "draft", "viewer", "in_review", (403,)),
        ("pump", "in_review", "engineer", "approved", (403,)),
        ("pump", "in_review", "engineer", "rework", (403,)),
        ("pump", "draft", "manager", "approved", (400, 409, 422)),
        ("pump", "in_review", "engineer", "edit", (409,)),
        ("pump", "approved", "engineer", "edit", (409,)),
        ("other_line", "draft", "engineer", "detail", (403, 404)),
        ("other_line", "approved", "engineer", "history", (403, 404)),
        ("other_line", "approved", "engineer", "snapshot", (403, 404)),
        ("other_line", "in_review", "manager", "approved", (403, 404)),
        ("other_plant", "draft", "engineer", "in_review", (403, 404)),
    ],
)
async def test_df12_role_scope_and_state(db, make_doc, request_as, scope, status, actor, operation, expected):
    doc = await make_doc(scope, status)
    before = await saved_state(db, doc)
    path = f"/{doc.fmea_id}"
    if operation == "edit":
        response = await request_as(actor, "PUT", path, json={"title": "尝试修改", "lock_version": doc.lock_version})
    elif operation in {"detail", "history", "snapshot"}:
        suffix = {"detail": "", "history": "/versions", "snapshot": "/versions/1/0"}[operation]
        response = await request_as(actor, "GET", path + suffix)
    else:
        response = await transition(request_as, actor, doc, operation, "评审结论")
    assert response.status_code in expected, f"{operation}: {response.status_code}"
    assert await saved_state(db, doc) == before


async def record_evidence(request_as, doc, evidence):
    detail = body(await request_as("engineer", "GET", f"/{doc.fmea_id}"))
    graph = detail["graph_data"]
    action = node(graph, "action-a")
    action["verification_evidence"] = evidence
    action["action_taken"] += f"；补录验证报告 {evidence}"
    return body(
        await request_as(
            "engineer", "PUT", f"/{doc.fmea_id}", json={"graph_data": graph, "lock_version": detail["lock_version"]}
        )
    )


async def test_df13_return_resubmit_approve(db, make_doc, actors, request_as):
    doc = await make_doc()
    path = f"/{doc.fmea_id}/versions"
    assert body(await transition(request_as, "engineer", doc, "in_review"))["status"] == "in_review"
    before = await saved_state(db, doc)
    refused = await transition(request_as, "manager", doc, "rework", "  ")
    assert refused.status_code in (400, 409, 422)
    assert await saved_state(db, doc) == before

    reason = "补充耐久试验依据"
    assert body(await transition(request_as, "manager", doc, "rework", reason))["status"] == "rework"
    updated = await record_evidence(request_as, doc, "DV-018")
    body(await transition(request_as, "engineer", doc, "in_review"))
    approved = body(await transition(request_as, "manager", doc, "approved"))
    assert approved["status"] == "approved"
    assert approved["approved_by"] == str(actors["manager"].user_id) and approved["approved_at"]

    history = body(await request_as("viewer", "GET", path))["items"]
    ordered = sorted(history, key=lambda v: (v["major_no"], v["minor_no"]))
    assert [v["change_type"] for v in ordered] == ["submit", "submit", "approve"]
    assert [v["created_by"] for v in ordered] == [
        str(actors["engineer"].user_id),
        str(actors["engineer"].user_id),
        str(actors["manager"].user_id),
    ]
    assert all(v["created_at"] for v in ordered)
    snapshots = []
    for item in ordered:
        detail = body(await request_as("viewer", "GET", f"{path}/{item['major_no']}/{item['minor_no']}"))
        snapshots.append(detail["snapshot"])
    assert node(snapshots[0], "action-a")["verification_evidence"] == "DV-017"
    assert "DV-018" not in node(snapshots[0], "action-a")["action_taken"]
    assert snapshots[1] == snapshots[2] == updated["graph_data"]
    assert "DV-018" in node(snapshots[2], "action-a")["action_taken"]

    audits = (
        await db.scalars(select(AuditLog).where(AuditLog.record_id == doc.fmea_id, AuditLog.action == "TRANSITION"))
    ).all()
    assert any(
        log.changed_fields.get("reason") == reason and log.operated_by == actors["manager"].user_id for log in audits
    )
    assert not (await db.scalars(select(CPSyncOutbox.id).where(CPSyncOutbox.fmea_id == doc.fmea_id))).all()


async def test_df14_stale_edit_keeps_first_save(make_doc, request_as):
    doc = await make_doc()
    path = f"/{doc.fmea_id}"
    first = body(await request_as("engineer", "GET", path))
    stale = body(await request_as("colleague", "GET", path))
    assert stale["lock_version"] == first["lock_version"]
    body(await request_as("engineer", "PUT", path, json={"title": "第一次修改", "lock_version": first["lock_version"]}))
    conflict = await request_as(
        "colleague", "PUT", path, json={"title": "第二次修改", "lock_version": stale["lock_version"]}
    )
    assert conflict.status_code == 409
    fresh = body(await request_as("colleague", "GET", path))
    assert fresh["title"] == "第一次修改" and fresh["lock_version"] > stale["lock_version"]
    merged = "第一次修改、第二次修改"
    body(await request_as("colleague", "PUT", path, json={"title": merged, "lock_version": fresh["lock_version"]}))
    reopened = body(await request_as("engineer", "GET", path))
    assert reopened["title"] == merged and reopened["status"] == "draft"


async def test_df15_viewer_finds_own_published_analysis(make_doc, request_as, actors):
    title = f"泵体授权-{uuid4().hex[:8]}"
    own = await make_doc("pump", "approved", title)
    await make_doc("other_line", "approved", title)
    listing = body(await request_as("viewer", "GET", "", params={"status": "approved", "search": title}))
    assert listing["total"] == 1
    assert [item["fmea_id"] for item in listing["items"]] == [str(own.fmea_id)]
    detail = body(await request_as("viewer", "GET", f"/{own.fmea_id}"))
    assert detail["status"] == "approved" and detail["approved_by"] == str(actors["manager"].user_id)
    version = body(await request_as("viewer", "GET", f"/{own.fmea_id}/versions/1/0"))
    assert detail["graph_data"] == version["snapshot"] == pump_graph()
    assert version["change_type"] == "approve"


async def test_df17_engineer_can_initiate_revision(make_doc, request_as):
    doc = await make_doc(status="approved")
    # 当前公开的重开入口；若新增独立的发起修订入口，应在这里改为调用该入口。
    body(await transition(request_as, "engineer", doc, "rework", "补充验证结论"))
    change = await record_evidence(request_as, doc, "DV-019")
    assert change["status"] in {"draft", "rework"}
    v1 = body(await request_as("viewer", "GET", f"/{doc.fmea_id}/versions/1/0"))
    assert node(v1["snapshot"], "action-a")["verification_evidence"] == "DV-017"


async def test_df17_latest_approved_version_survives_revision(make_doc, request_as, actors):
    doc = await make_doc(status="approved")
    path = f"/{doc.fmea_id}/versions"
    original = body(await request_as("viewer", "GET", f"{path}/1/0"))
    body(await transition(request_as, "manager", doc, "rework", "修订验证结论"))
    await record_evidence(request_as, doc, "DV-019")

    versions = body(await request_as("viewer", "GET", path, params={"major_only": True}))
    assert [item["version_id"] for item in versions["items"]] == [original["version_id"]]
    assert body(await request_as("viewer", "GET", f"{path}/1/0")) == original
    body(await transition(request_as, "engineer", doc, "in_review"))
    body(await transition(request_as, "manager", doc, "approved"))
    current = body(await request_as("viewer", "GET", path, params={"major_only": True}))["items"]
    assert [(item["major_no"], item["minor_no"]) for item in current] == [(2, 0), (1, 0)]
    v2 = body(await request_as("viewer", "GET", f"{path}/2/0"))
    assert v2["change_type"] == "approve" and v2["created_by"] == str(actors["manager"].user_id)
    assert "DV-019" in node(v2["snapshot"], "action-a")["action_taken"]
    assert body(await request_as("viewer", "GET", f"{path}/1/0")) == original
    assert node(original["snapshot"], "action-a")["verification_evidence"] == "DV-017"
