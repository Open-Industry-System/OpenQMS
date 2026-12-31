"""Real Pi and gateway, with synthetic provider turns."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.main import app
from app.models.agent import AgentAction, AgentMessage
from app.models.audit import AuditLog
from app.schemas.search import QAResponse
from app.services.agent import harness, pi_agent, provider_adapter
from app.services.agent.provider_adapter import AssistantTurn
from tests.services.agent import demo  # noqa: F401 — register gateway tools
from app.services.search_service import SearchService
from tests.services.agent_runtime.conftest import grant_task_start

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


@pytest.fixture
def model(monkeypatch):
    client = provider_adapter.ProviderClient("openai", None, "synthetic")
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=client))
    chat = AsyncMock(return_value=AssistantTurn(" \n", []))
    monkeypatch.setattr(provider_adapter, "chat_with_tools", chat)
    return chat


@pytest.mark.parametrize("retrieve", [False, True])
async def test_empty_page_answer_has_no_success_audit(db, admin_user, admin_client, model, monkeypatch, retrieve):
    await grant_task_start(db, admin_user.role_id)
    if retrieve:
        monkeypatch.setattr(app.state, "embedding_provider", object(), raising=False)
        model.return_value = AssistantTurn("正在查询", [{"id": "q", "name": "search_knowledge", "arguments": {}}])
        search = AsyncMock(return_value=QAResponse(answer=" ", sources=[], llm_available=True, query_time_ms=1))
        monkeypatch.setattr(SearchService, "ask", search)
    response = await admin_client.post("/api/agent/assistant", json={"question": "如何验证根因？"})
    assert response.status_code == 503
    model.assert_awaited_once()
    if retrieve:
        search.assert_awaited_once()
    assert await db.scalar(select(AuditLog).where(
        AuditLog.action == "assistant_reply", AuditLog.operated_by == admin_user.user_id,
    )) is None


@pytest.mark.parametrize("exhaust", [False, True])
async def test_stop_without_answer_never_persists_success(db, admin_user, default_factory, model, exhaust):
    await grant_task_start(db, admin_user.role_id)
    session = await harness.create_session(db, admin_user, default_factory.id, "public", "copilot")
    if exhaust:
        model.side_effect = [
            AssistantTurn("正在查询", [{"id": str(i), "name": "echo_factory", "arguments": {}}])
            for i in range(harness._MAX_ITER)
        ]
    with pytest.raises(pi_agent.PiUnavailable):
        await harness.run_message(db, session, admin_user, None, "核对工厂")
    assert model.await_count == (harness._MAX_ITER if exhaust else 1)
    assert await db.scalar(select(AgentMessage).where(
        AgentMessage.session_id == session.session_id, AgentMessage.role == "assistant",
    )) is None


async def test_pending_action_survives_blank_final_turn(db, admin_user, default_factory, model):
    await grant_task_start(db, admin_user.role_id)
    session = await harness.create_session(db, admin_user, default_factory.id, "public", "copilot")
    model.side_effect = [
        AssistantTurn("", [{"id": "note", "name": "draft_note", "arguments": {"text": "核对量具"}}]),
        AssistantTurn(" ", []),
    ]
    result = await harness.run_message(db, session, admin_user, None, "起草笔记")
    action = await db.scalar(select(AgentAction).where(AgentAction.session_id == session.session_id))
    assert action.status == "pending" and result.pending_action_ids == [action.action_id]
    assert result.assistant_text.strip()
    assert await db.scalar(select(AgentMessage.content).where(
        AgentMessage.session_id == session.session_id, AgentMessage.role == "assistant",
    )) == result.assistant_text
