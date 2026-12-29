"""Shared, transactional limits ahead of retrieval and model I/O."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.main import app
from app.schemas.search import QAResponse
from app.services import search_budget as budget
from app.services.agent import provider_adapter
from app.services.agent.assistant_capacity import inference_slot
from app.services.search_service import SearchService

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


async def test_slot_and_user_limits_block_both_endpoints_before_provider(
    admin_client, db, admin_user, monkeypatch,
):
    monkeypatch.setattr(app.state, "embedding_provider", object(), raising=False)
    ask = AsyncMock(return_value=QAResponse(answer="ok", sources=[], llm_available=True, query_time_ms=1))
    search = AsyncMock()
    monkeypatch.setattr(SearchService, "ask", ask)
    monkeypatch.setattr(SearchService, "semantic_search", search)
    monkeypatch.setitem(budget.LIMITS, "user", (3, budget.ASK_UNITS))
    body = {"question": "案例"}
    async with inference_slot(budget._engine(db), "public", admin_user.user_id):
        response = await admin_client.post("/api/search/ask", json=body)
        assert response.status_code == 429 and int(response.headers["retry-after"]) > 0
        ask.assert_not_awaited()
    assert (await admin_client.post("/api/search/ask", json=body)).status_code == 200
    for response in (await admin_client.post("/api/search/ask", json=body),
                     await admin_client.get("/api/search/semantic", params={"q": "案例"})):
        assert response.status_code == 429 and 1 <= int(response.headers["retry-after"]) <= 60
    ask.assert_awaited_once()
    search.assert_not_awaited()


async def test_atomic_tenant_budget_and_independent_daily_user_window(db, monkeypatch):
    tenant = uuid4().hex
    first, second = uuid4(), uuid4()
    monkeypatch.setitem(budget.LIMITS, "tenant", (3, 20 * budget.ASK_UNITS))

    async def use(user):
        await budget.reserve_knowledge(db, tenant, user, answer=True)

    results = await asyncio.gather(use(first), use(second), return_exceptions=True)
    assert results.count(None) == 1
    assert sum(isinstance(r, budget.KnowledgeBusy) for r in results) == 1
    await db.rollback()
    monkeypatch.setitem(budget.LIMITS, "tenant", (6, 20 * budget.ASK_UNITS))
    monkeypatch.setitem(budget.LIMITS, "user", (30, budget.ASK_UNITS))
    winner, loser = (first, second) if results[0] is None else (second, first)
    with pytest.raises(budget.KnowledgeBusy) as busy:
        await use(winner)
    assert 60 < busy.value.retry_after <= 86400
    # Rejected reservations do not consume the other counters.
    await use(loser)
    await budget.reserve_knowledge(db, uuid4().hex, winner, answer=True)


async def test_global_limit_shared_across_tenants(db, monkeypatch):
    namespace = uuid4().hex
    digest = budget.login_key
    monkeypatch.setattr(budget, "login_key", lambda key: digest(namespace + key))
    monkeypatch.setitem(budget.LIMITS, "global", (3, budget.ASK_UNITS))
    await budget.reserve_knowledge(db, uuid4().hex, uuid4(), answer=True)
    with pytest.raises(budget.KnowledgeBusy):
        await budget.reserve_knowledge(db, uuid4().hex, uuid4(), answer=False)


async def test_json_fallback_preserves_generation_limit():
    message = SimpleNamespace(content='{"answer":"ok"}')
    create = AsyncMock(side_effect=[ValueError("response_format"),
                                   SimpleNamespace(choices=[SimpleNamespace(message=message)])])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    pc = provider_adapter.ProviderClient("openai", client, "synthetic", max_output_tokens=budget.MAX_OUTPUT_TOKENS)
    assert await provider_adapter.complete_json(pc, "example", {}) == {"answer": "ok"}
    assert [c.kwargs["max_completion_tokens"] for c in create.await_args_list] == [1024, 1024]


async def test_large_multibyte_context_stops_before_completion(db, admin_user, monkeypatch):
    from app.schemas.search import SearchResultItem, SemanticSearchResponse

    service = SearchService(db)
    hit = SearchResultItem(entity_type="scar", entity_id=uuid4(), entity_field="title",
                           chunk_text="例" * 11000, score=1, source="vector")
    monkeypatch.setattr(service, "semantic_search", AsyncMock(return_value=SemanticSearchResponse(
        results=[hit], total=1, query_time_ms=1)))
    pc = provider_adapter.ProviderClient("openai", None, "synthetic")
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=pc))
    complete = AsyncMock()
    monkeypatch.setattr(provider_adapter, "complete_json", complete)
    result = await service.ask("案例", admin_user, "public")
    assert not result.sources and "过长" in result.answer
    complete.assert_not_awaited()
