"""Integration tests for agent API routes.

Uses the project's existing `admin_client` fixture (dependency overrides) to
authenticate as an admin user.  The LLM provider is stubbed so no real API call
is made.
"""
import uuid

import pytest
from sqlalchemy import select

from app.core.deps import get_current_user, get_request_scope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.main import app
from app.models.audit import AuditLog
from app.services.agent import provider_adapter
from tests.services.agent_runtime.conftest import grant_task_start

pytestmark = pytest.mark.requires_db


def _scope_for(user, default_factory, accessible_factory_ids=None, pl_mode="ALL", pl_codes=None):
    from app.core.deps import RequestScope

    return RequestScope(
        factory_scope=FactoryScope(accessible_factory_ids=accessible_factory_ids, default_factory_id=default_factory.id),
        effective_factory_id=default_factory.id,
        pl_scope=ProductLineScope(mode=pl_mode, codes=pl_codes),
        user=user,
    )


@pytest.fixture
async def stub_llm(monkeypatch, db, admin_user):
    """Stub provider_adapter so the agent loop runs locally."""

    await grant_task_start(db, admin_user.role_id)

    async def _fake_chat(pc, messages, tools):
        return provider_adapter.AssistantTurn(content="ok", tool_calls=[])

    async def _fake_client(db_):
        return provider_adapter.ProviderClient(provider="openai", client=None, model="m")

    monkeypatch.setattr(provider_adapter, "chat_with_tools", _fake_chat)
    monkeypatch.setattr(provider_adapter, "build_client", _fake_client)


@pytest.mark.asyncio
async def test_create_session_and_post_message(admin_client, stub_llm):
    r = await admin_client.post("/api/agent/sessions", json={"scenario": "copilot"})
    assert r.status_code == 201
    body = r.json()
    assert "session_id" in body
    assert body["scenario"] == "copilot"
    sid = body["session_id"]

    r2 = await admin_client.post(
        f"/api/agent/sessions/{sid}/messages", json={"content": "帮我查 SPC"}
    )
    assert r2.status_code == 200
    msg = r2.json()
    assert "assistant_text" in msg
    assert msg["assistant_text"] == "ok"
    assert msg["blocked"] is False


@pytest.mark.asyncio
async def test_list_sessions_for_current_user(admin_client, stub_llm):
    r = await admin_client.post("/api/agent/sessions", json={"scenario": "copilot"})
    assert r.status_code == 201

    r_list = await admin_client.get("/api/agent/sessions")
    assert r_list.status_code == 200
    items = r_list.json()
    assert isinstance(items, list)
    assert any(i["scenario"] == "copilot" for i in items)


@pytest.mark.asyncio
async def test_whitelist_admin_crud(admin_client):
    payload = {
        "tool_name": "draft_note",
        "action": "create",
        "entity_type": "note",
        "max_scope": {"factory_ids": [str(uuid.uuid4())]},
        "required_permission": {"module": "fmea", "min_level": 3},
        "enabled": True,
    }
    r = await admin_client.post("/api/agent/whitelist", json=payload)
    assert r.status_code == 201
    body = r.json()
    assert body["tool_name"] == "draft_note"
    wid = body["id"]

    r_get = await admin_client.get(f"/api/agent/whitelist/{wid}")
    assert r_get.status_code == 200
    assert r_get.json()["id"] == wid

    r_list = await admin_client.get("/api/agent/whitelist")
    assert r_list.status_code == 200
    assert any(i["id"] == wid for i in r_list.json())

    updated = {**payload, "enabled": False}
    r_put = await admin_client.put(f"/api/agent/whitelist/{wid}", json=updated)
    assert r_put.status_code == 200
    assert r_put.json()["enabled"] is False

    r_del = await admin_client.delete(f"/api/agent/whitelist/{wid}")
    assert r_del.status_code == 204

    r_get2 = await admin_client.get(f"/api/agent/whitelist/{wid}")
    assert r_get2.status_code == 404


@pytest.mark.asyncio
async def test_whitelist_rejects_unknown_max_scope_keys(admin_client):
    payload = {
        "tool_name": "draft_note",
        "action": "create",
        "entity_type": "note",
        "max_scope": {"factories": [str(uuid.uuid4())]},
        "required_permission": {"module": "fmea", "min_level": 3},
        "enabled": True,
    }
    r = await admin_client.post("/api/agent/whitelist", json=payload)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_post_message_ownership_check(admin_client, other_admin_user, default_factory, stub_llm):
    r = await admin_client.post("/api/agent/sessions", json={"scenario": "copilot"})
    assert r.status_code == 201
    sid = r.json()["session_id"]

    # Switch auth to another admin in the same factory
    app.dependency_overrides[get_current_user] = lambda: other_admin_user
    app.dependency_overrides[get_request_scope] = lambda: _scope_for(other_admin_user, default_factory)
    try:
        r2 = await admin_client.post(
            f"/api/agent/sessions/{sid}/messages", json={"content": "帮我查 SPC"}
        )
    finally:
        # admin_client fixture teardown will clear overrides; restore in case other tests share scope
        pass
    assert r2.status_code == 403
    assert "无权操作他人会话" in r2.json()["detail"]


@pytest.mark.asyncio
async def test_action_decision_not_found_returns_404(admin_client):
    missing_id = str(uuid.uuid4())
    for endpoint in ("approve", "reject", "modify"):
        url = f"/api/agent/actions/{missing_id}/{endpoint}"
        payload = {"reason": "test"} if endpoint != "modify" else {"reason": "test", "new_payload": {}}
        r = await admin_client.post(url, json=payload)
        assert r.status_code == 404, f"{endpoint} should return 404 for missing action"
        assert "动作不存在" in r.json()["detail"]


@pytest.mark.asyncio
async def test_whitelist_crud_writes_audit_log(admin_client, db):
    payload = {
        "tool_name": "draft_note",
        "action": "create",
        "entity_type": "note",
        "max_scope": {"factory_ids": [str(uuid.uuid4())]},
        "required_permission": {"module": "fmea", "min_level": 3},
        "enabled": True,
    }
    r = await admin_client.post("/api/agent/whitelist", json=payload)
    assert r.status_code == 201
    wid = r.json()["id"]

    result = await db.execute(
        select(AuditLog)
        .where(AuditLog.table_name == "agent_commit_whitelist")
        .where(AuditLog.record_id == uuid.UUID(wid))
        .where(AuditLog.action == "create")
    )
    assert result.scalar_one_or_none() is not None

    updated = {**payload, "enabled": False}
    r_put = await admin_client.put(f"/api/agent/whitelist/{wid}", json=updated)
    assert r_put.status_code == 200
    result = await db.execute(
        select(AuditLog)
        .where(AuditLog.table_name == "agent_commit_whitelist")
        .where(AuditLog.record_id == uuid.UUID(wid))
        .where(AuditLog.action == "update")
    )
    assert result.scalar_one_or_none() is not None

    r_del = await admin_client.delete(f"/api/agent/whitelist/{wid}")
    assert r_del.status_code == 204
    result = await db.execute(
        select(AuditLog)
        .where(AuditLog.table_name == "agent_commit_whitelist")
        .where(AuditLog.record_id == uuid.UUID(wid))
        .where(AuditLog.action == "delete")
    )
    assert result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_list_actions_requires_factory(admin_client, default_factory):
    r = await admin_client.get("/api/agent/actions")
    assert r.status_code == 422  # factory_id query param required

    r2 = await admin_client.get(
        f"/api/agent/actions?factory_id={default_factory.id}"
    )
    assert r2.status_code == 200
    assert r2.json() == []


@pytest.mark.asyncio
async def test_action_decision_viewer_same_factory_forbidden(admin_client, viewer_user, default_factory, db):
    """A non-admin viewer in the same factory must not approve a pending commit action."""
    from app.models.agent import AgentAction, AgentSession

    session = AgentSession(
        user_id=viewer_user.user_id,
        factory_id=default_factory.id,
        tenant_schema="public",
        scenario="copilot",
    )
    db.add(session)
    await db.flush()

    action = AgentAction(
        session_id=session.session_id,
        factory_id=default_factory.id,
        tool_name="commit_tag",
        level="commit",
        payload={"tag": "x"},
        status="pending",
    )
    db.add(action)
    await db.flush()
    await db.refresh(action)

    # Switch auth to viewer scoped to the same factory
    app.dependency_overrides[get_current_user] = lambda: viewer_user
    app.dependency_overrides[get_request_scope] = lambda: _scope_for(
        viewer_user, default_factory, accessible_factory_ids=[default_factory.id]
    )
    try:
        r = await admin_client.post(
            f"/api/agent/actions/{action.action_id}/approve", json={"reason": "test"}
        )
    finally:
        pass  # admin_client fixture teardown clears overrides
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_missing_agent_create_denies_new_and_existing_sessions(admin_client, admin_user, db, monkeypatch):
    from unittest.mock import AsyncMock

    from sqlalchemy import delete

    from app.core.permissions import Module
    from app.models.role import RolePermission

    await grant_task_start(db, admin_user.role_id)
    created = await admin_client.post("/api/agent/sessions", json={})
    sid = created.json()["session_id"]
    await db.execute(delete(RolePermission).where(
        RolePermission.role_id == admin_user.role_id, RolePermission.module == Module.AGENT_TASK,
    ))
    build = AsyncMock()
    monkeypatch.setattr(provider_adapter, "build_client", build)
    assert (await admin_client.post("/api/agent/sessions", json={})).status_code == 403
    assert (await admin_client.get("/api/agent/sessions")).status_code == 403
    response = await admin_client.post(f"/api/agent/sessions/{sid}/messages", json={"content": "检查"})
    assert response.status_code == 403
    build.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_send", "after_send", "after_commit"])
async def test_session_revocation_stops_inference_or_delivery(
    admin_client, admin_user, db, stub_llm, monkeypatch, when,
):
    from sqlalchemy import delete

    from app.core.permissions import Module
    from app.models.role import RolePermission
    from app.services.egress_guard import before_physical_request

    created = await admin_client.post("/api/agent/sessions", json={})
    sid = created.json()["session_id"]
    sent = []

    async def revoke():
        await db.execute(delete(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == Module.AGENT_TASK,
        ))

    async def chat(pc, messages, tools):
        assert pc.max_output_tokens == 1024
        if when == "before_send":
            await revoke()
        await before_physical_request()
        sent.append(True)
        if when == "after_send":
            await revoke()
        return provider_adapter.AssistantTurn("受限内容", [])

    monkeypatch.setattr(provider_adapter, "chat_with_tools", chat)
    if when == "after_commit":
        original = db.commit

        async def commit():
            await original()
            await revoke()

        monkeypatch.setattr(db, "commit", commit)
    response = await admin_client.post(f"/api/agent/sessions/{sid}/messages", json={"content": "检查"})
    assert sent == ([] if when == "before_send" else [True])
    assert response.status_code == 403 and "受限内容" not in response.text


@pytest.mark.asyncio
async def test_session_shares_page_inference_slots_and_usage_limits(
    admin_client, admin_user, db, stub_llm, monkeypatch,
):
    from unittest.mock import AsyncMock

    from app.services import search_budget
    from app.services.agent import pi_agent
    from app.services.agent.assistant_capacity import inference_slot

    created = await admin_client.post("/api/agent/sessions", json={})
    url = "/api/agent/sessions/" + created.json()["session_id"] + "/messages"
    body = {"content": "查一下"}
    start = AsyncMock(wraps=pi_agent.run_agent)
    monkeypatch.setattr(pi_agent, "run_agent", start)
    assert (await admin_client.post(url, json={"content": "字" * 501})).status_code == 422
    async with inference_slot(db.bind, "public", admin_user.user_id):
        response = await admin_client.post(url, json=body)
        assert response.status_code == 429 and int(response.headers["retry-after"]) > 0
    async with inference_slot(db.bind, "public", uuid.uuid4()), inference_slot(db.bind, "public", uuid.uuid4()):
        assert (await admin_client.post(url, json=body)).status_code == 429
    start.assert_not_awaited()
    monkeypatch.setitem(search_budget.LIMITS, "user", (30, search_budget.TURN_UNITS))
    assert (await admin_client.post(url, json=body)).status_code == 200
    response = await admin_client.post(url, json=body)
    assert response.status_code == 429 and int(response.headers["retry-after"]) > 60
    start.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_budget_precedes_every_tool_turn(admin_client, monkeypatch, stub_llm):
    from unittest.mock import AsyncMock

    from app.services import search_budget

    created = await admin_client.post("/api/agent/sessions", json={})
    url = "/api/agent/sessions/" + created.json()["session_id"] + "/messages"
    monkeypatch.setitem(search_budget.LIMITS, "user", (1, search_budget.TURN_UNITS * 2))
    chat = AsyncMock(return_value=provider_adapter.AssistantTurn("", [
        {"id": "one", "name": "unknown_tool", "arguments": {}},
    ]))
    monkeypatch.setattr(provider_adapter, "chat_with_tools", chat)
    response = await admin_client.post(url, json={"content": "检查"})
    assert response.status_code == 429
    chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_authorized_session_survives_separate_request_transactions(
    db, admin_client, stub_llm, monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.database import get_db
    from app.models.agent import AgentMessage
    from app.services import search_budget

    conn = await db.connection()

    async def request_db():
        async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint") as tx:
            yield tx

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    monkeypatch.setattr(search_budget, "SESSIONS_PER_HOUR", 1)
    created = await admin_client.post("/api/agent/sessions", json={})
    sid = created.json()["session_id"]
    assert (await admin_client.post("/api/agent/sessions", json={})).status_code == 429
    page = await admin_client.get("/api/agent/sessions", params={"limit": 1})
    assert page.json()[0]["session_id"] == sid
    response = await admin_client.post(f"/api/agent/sessions/{sid}/messages", json={"content": "复核"})
    assert response.status_code == 200
    messages = await db.scalars(select(AgentMessage.role).where(AgentMessage.session_id == uuid.UUID(sid)))
    assert sorted(messages) == ["assistant", "user"]
