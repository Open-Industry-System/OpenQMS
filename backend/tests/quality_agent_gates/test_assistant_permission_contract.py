"""AG-02: real Pi, ASGI and PostgreSQL, only the external providers are synthetic."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.audit import AuditLog
from app.models.role import RolePermission
from app.schemas.search import QAResponse
from app.services.agent import pi_agent, provider_adapter
from app.services.agent_runtime import model_egress, task_reads
from app.services.egress_guard import before_physical_request
from app.services.search_service import SearchService
from tests.services.agent_runtime.conftest import grant_task_start, sample_capa  # noqa: F401

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]
CHAT = "/api/agent/assistant"
ASK = "/api/search/ask"
QUESTION = {"question": "如何验证根因？"}
CALL = {"id": "query", "name": "search_knowledge", "arguments": {}}


async def remove(db, user, module):
    await db.execute(delete(RolePermission).where(
        RolePermission.role_id == user.role_id, RolePermission.module == module,
    ))


@pytest.fixture
def providers(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", False)
    monkeypatch.setattr(app.state, "embedding_provider", object(), raising=False)
    client = provider_adapter.ProviderClient("openai", None, "synthetic")
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=client))
    model = AsyncMock(return_value=provider_adapter.AssistantTurn("先核对现场记录。", []))
    monkeypatch.setattr(provider_adapter, "chat_with_tools", model)
    search = AsyncMock(return_value=QAResponse(
        answer="内部案例", sources=[], llm_available=True, query_time_ms=1,
    ))
    monkeypatch.setattr(SearchService, "ask", search)
    return model, search


@pytest.mark.parametrize("enabled", [False, True])
async def test_session_signals_task_runtime_without_changing_private_routes(admin_client, monkeypatch, enabled):
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", enabled)
    session = await admin_client.get("/api/auth/me")
    assert session.status_code == 200
    assert session.json()["agent_task_runtime_enabled"] is enabled
    availability = await admin_client.get("/api/agent/tasks/availability")
    assert availability.status_code == (200 if enabled else 404)


async def test_no_knowledge_grant_allows_plain_chat_but_no_retrieval(db, admin_user, admin_client, providers):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    await remove(db, admin_user, Module.KNOWLEDGE_GRAPH)
    response = await admin_client.post(CHAT, json=QUESTION)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["answer"] == "先核对现场记录。"
    assert response.json()["sources"] == []
    _, messages, tools = model.await_args.args
    assert tools == [] and messages[1:] == [{"role": "user", "content": QUESTION["question"]}]
    assert (await admin_client.post(ASK, json=QUESTION)).status_code == 403
    assert (await admin_client.get("/api/search/semantic", params={"q": "案例"})).status_code == 403
    model.return_value = provider_adapter.AssistantTurn("", [CALL])
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    search.assert_not_awaited()


async def test_knowledge_view_is_not_task_create(db, admin_user, admin_client, providers):
    model, search = providers
    await remove(db, admin_user, Module.AGENT_TASK)
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == admin_user.role_id, RolePermission.module == Module.KNOWLEDGE_GRAPH,
    ).values(permission_level=PermissionLevel.VIEW))
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    model.assert_not_awaited()
    assert (await admin_client.post(ASK, json=QUESTION)).json()["answer"] == "内部案例"
    search.assert_awaited_once()


async def test_pi_knowledge_tool_does_not_replay_evidence_to_chat(db, admin_user, admin_client, providers):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    model.return_value = provider_adapter.AssistantTurn("", [CALL])
    response = await admin_client.post(CHAT, json=QUESTION)
    assert response.status_code == 200 and response.json()["answer"] == "内部案例"
    model.assert_awaited_once()
    assert [tool["function"]["name"] for tool in model.await_args.args[2]] == ["search_knowledge"]
    search.assert_awaited_once()
    assert search.await_args.kwargs["question"] == QUESTION["question"]
    assert search.await_args.kwargs["user"].user_id == admin_user.user_id
    audit = await db.scalar(select(AuditLog).where(
        AuditLog.action == "assistant_reply", AuditLog.operated_by == admin_user.user_id,
    ))
    assert audit.new_values == {"tools": ["search_knowledge"]}


@pytest.mark.parametrize("path", [ASK, CHAT])
async def test_knowledge_revoked_while_searching_drops_answer(db, admin_user, admin_client, providers, path):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    model.return_value = provider_adapter.AssistantTurn("", [CALL])

    async def revoke(**kwargs):
        await remove(db, admin_user, Module.KNOWLEDGE_GRAPH)
        return search.return_value

    search.side_effect = revoke
    response = await admin_client.post(path, json=QUESTION)
    search.assert_awaited_once()
    assert response.status_code == 403 and "内部案例" not in response.text


@pytest.mark.parametrize("module", [Module.KNOWLEDGE_GRAPH, Module.AGENT_TASK])
async def test_revoke_during_pi_turn_denies_tool(db, admin_user, admin_client, providers, module):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)

    async def revoke(*args):
        await remove(db, admin_user, module)
        return provider_adapter.AssistantTurn("", [CALL])

    model.side_effect = revoke
    response = await admin_client.post(CHAT, json=QUESTION)
    model.assert_awaited_once()
    assert response.status_code == 403
    search.assert_not_awaited()


async def test_revoke_before_send_prevents_physical_call(db, admin_user, admin_client, providers):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    sent = []

    async def revoke(*args):
        await remove(db, admin_user, Module.AGENT_TASK)
        await before_physical_request()
        sent.append(True)

    model.side_effect = revoke
    response = await admin_client.post(CHAT, json=QUESTION)
    model.assert_awaited_once()
    assert response.status_code == 403 and not sent
    search.assert_not_awaited()


async def test_pi_unavailable_no_provider_or_knowledge_fallback(db, admin_user, admin_client, providers, monkeypatch):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    monkeypatch.setattr(pi_agent.shutil, "which", lambda _: None)
    response = await admin_client.post(CHAT, json=QUESTION)
    assert response.status_code == 503
    model.assert_not_awaited()
    search.assert_not_awaited()


async def test_no_page_injection_or_business_tool_from_chat(db, admin_user, admin_client, providers):
    model, search = providers
    await grant_task_start(db, admin_user.role_id)
    for extra in ({"report_id": "other"}, {"scope": "all"}, {"d4_root_cause": "正文"}):
        assert (await admin_client.post(CHAT, json=QUESTION | extra)).status_code == 422
    model.assert_not_awaited()
    for call in (CALL | {"arguments": {"factory_id": "other"}}, CALL | {"name": "save_candidate"}):
        model.return_value = provider_adapter.AssistantTurn("", [call])
        assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    search.assert_not_awaited()


@pytest.mark.parametrize(("stage", "profile", "action"), [
    ("D4_ROOT_CAUSE", model_egress.D4_PROFILE, "analyze_d4"),
    ("D5_CORRECTION", model_egress.R6_PROFILE, "suggest_d5"),
])
async def test_pi_composes_current_report_tools_without_knowledge_or_writing(
    db, admin_user, admin_client, providers, sample_capa, monkeypatch, stage, profile, action,  # noqa: F811
):
    model, search = providers
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    await grant_task_start(db, admin_user.role_id)
    await remove(db, admin_user, Module.KNOWLEDGE_GRAPH)
    sample_capa.status = stage
    sample_capa.d2_description = "私有报告正文"
    await db.flush()
    monkeypatch.setattr(task_reads, "list_installations", AsyncMock(return_value={
        "items": [{"installation_id": "approved"}],
    }))
    deployments = AsyncMock(return_value=[{"profile": profile, "installation_id": "approved"}])
    monkeypatch.setattr(model_egress, "selectable_deployments", deployments)
    model.return_value = provider_adapter.AssistantTurn("", [
        CALL | {"name": "show_history"}, CALL | {"id": "next", "name": action},
    ])
    body = {"question": "看看此前的建议，再给这一步提个方案", "report_id": str(sample_capa.report_id)}
    response = await admin_client.post(CHAT, json=body)
    assert response.status_code == 200 and response.json()["actions"] == ["show_history", action]
    _, messages, tools = model.await_args.args
    assert {t["function"]["name"] for t in tools} == {"open_tasks", "show_history", "prepare_task", action}
    for private in (sample_capa.d2_description, str(sample_capa.report_id), sample_capa.document_no):
        assert private not in str((messages, tools))
    assert not sample_capa.d4_root_cause and not sample_capa.d5_correction
    search.assert_not_awaited()

    # The page can opt out while work is in progress, but cannot add tools.
    assert (await admin_client.post(CHAT, json=body | {"analysis_unavailable": True})).status_code == 403
    assert action not in {t["function"]["name"] for t in model.await_args.args[2]}
    if stage == "D4_ROOT_CAUSE":
        sample_capa.d4_root_cause = "已确认的正式根因"
        await db.flush()
        assert (await admin_client.post(CHAT, json=body)).status_code == 403
        assert action not in {t["function"]["name"] for t in model.await_args.args[2]}
        model.return_value = provider_adapter.AssistantTurn("", [CALL | {"name": "alternative_d4"}])
        follow_up = body | {"question": "还有没有别的根因？"}
        reply = await admin_client.post(CHAT, json=follow_up)
        assert reply.status_code == 200 and reply.json()["actions"] == ["alternative_d4"]
        assert "已确认的正式根因" not in str(model.await_args.args)
        assert sample_capa.d4_root_cause == "已确认的正式根因"
        assert (await admin_client.post(CHAT, json=follow_up | {"analysis_unavailable": True})).status_code == 403
        sample_capa.d4_root_cause = None
        await db.flush()
        assert (await admin_client.post(CHAT, json=follow_up)).status_code == 403
        model.return_value = provider_adapter.AssistantTurn("", [CALL | {"name": action}])

    # A stale plan cannot run after the installation/deployment binding changes.
    deployments.return_value = [{"profile": profile, "installation_id": "other"}]
    assert (await admin_client.post(CHAT, json=body)).status_code == 403
    model.reset_mock()
    await remove(db, admin_user, Module.CAPA)
    assert (await admin_client.post(CHAT, json=body)).status_code == 403
    model.assert_not_awaited()


async def test_active_report_view_lost_before_tool_does_not_release_action(
    db, admin_user, admin_client, providers, sample_capa,  # noqa: F811
):
    model, _ = providers
    await grant_task_start(db, admin_user.role_id)

    async def lose_report(*args):
        await remove(db, admin_user, Module.CAPA)
        return provider_adapter.AssistantTurn("", [CALL | {"name": "show_history"}])

    model.side_effect = lose_report
    response = await admin_client.post(CHAT, json=QUESTION | {"report_id": str(sample_capa.report_id)})
    model.assert_awaited_once()
    assert response.status_code == 403 and "show_history" not in response.text


@pytest.mark.parametrize(("model", "has_tools", "effort"), [
    ("gpt-6.1-terra", True, "none"),
    ("gpt-6.1-terra", False, None),
    ("other", True, None),
])
async def test_chat_completions_only_adjusts_terra_function_calls(model, has_tools, effort):
    create = AsyncMock(return_value=SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(content="回答", tool_calls=[])),
    ]))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    pc = provider_adapter.ProviderClient("openai", client, model)
    tools = [{"type": "function"}] if has_tools else []
    await provider_adapter.chat_with_tools(pc, [{"role": "user", "content": "我的任务"}], tools)
    options = create.await_args.kwargs
    assert ("tools" in options) == has_tools
    assert options.get("reasoning_effort") == effort


async def test_assistant_budgets_cover_user_tenant_and_cluster(db, admin_user, admin_client, providers):
    from contextlib import AsyncExitStack
    from uuid import uuid4

    from app.services.agent.assistant_capacity import AssistantBusy, inference_slot

    await grant_task_start(db, admin_user.role_id)
    model, _ = providers
    async with AsyncExitStack() as leases:
        await leases.enter_async_context(inference_slot(db.bind, "public", admin_user.user_id))
        # A business commit must not release the independent inference slot.
        await db.commit()
        denied = await admin_client.post(CHAT, json=QUESTION)
        assert denied.status_code == 429 and denied.headers["cache-control"] == "no-store"
        assert "retry-after" in denied.headers
        model.assert_not_awaited()
        await leases.enter_async_context(inference_slot(db.bind, "public", uuid4()))
        with pytest.raises(AssistantBusy):
            async with inference_slot(db.bind, "public", uuid4()):
                pytest.fail("tenant budget exceeded")
        await leases.enter_async_context(inference_slot(db.bind, "tenant-b", admin_user.user_id))
        await leases.enter_async_context(inference_slot(db.bind, "tenant-b", uuid4()))
        with pytest.raises(AssistantBusy):
            async with inference_slot(db.bind, "tenant-c", uuid4()):
                pytest.fail("global budget exceeded")
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 200
    model.assert_awaited_once()


async def test_assistant_exception_and_cancellation_return_all_capacity(db, admin_user):
    import asyncio

    from app.services.agent.assistant_capacity import inference_slot

    acquired = asyncio.Event()

    async def run():
        async with inference_slot(db.bind, "public", admin_user.user_id):
            acquired.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await asyncio.wait_for(acquired.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(RuntimeError):
        async with inference_slot(db.bind, "public", admin_user.user_id):
            raise RuntimeError
    async with inference_slot(db.bind, "public", admin_user.user_id):
        pass


async def test_impact_pair_reserves_one_actor_and_two_shared_slots(db, admin_user):
    from contextlib import AsyncExitStack
    from uuid import uuid4

    from app.services.agent.assistant_capacity import AssistantBusy, impact_batch_slots, inference_slot

    actor = admin_user.user_id
    async with AsyncExitStack() as other:
        # Three existing requests leave one global slot. The partial second
        # reservation must roll back without losing the first one.
        for name in ("tenant-a", "tenant-b", "tenant-c"):
            await other.enter_async_context(inference_slot(db.bind, name, uuid4()))
        async with impact_batch_slots(db.bind, "public", actor, paired=True) as release_extra:
            assert release_extra is None
            with pytest.raises(AssistantBusy):
                async with inference_slot(db.bind, "other", uuid4()):
                    pytest.fail("global limit exceeded")
    async with (
        inference_slot(db.bind, "public", uuid4()),
        impact_batch_slots(db.bind, "public", actor, paired=True) as release_extra,
    ):
        assert release_extra is None
    async with inference_slot(db.bind, "public", actor):
        with pytest.raises(AssistantBusy):
            async with impact_batch_slots(db.bind, "public", actor, paired=True):
                pytest.fail("actor already busy")
    async with impact_batch_slots(db.bind, "public", actor, paired=True) as release_extra:
        assert release_extra is not None
        with pytest.raises(AssistantBusy):
            async with inference_slot(db.bind, "public", uuid4()):
                pytest.fail("second file did not reserve tenant capacity")
        await release_extra()
        async with inference_slot(db.bind, "public", uuid4()):
            pass
        with pytest.raises(AssistantBusy):
            async with inference_slot(db.bind, "public", actor):
                pytest.fail("actor released before the second file finished")
