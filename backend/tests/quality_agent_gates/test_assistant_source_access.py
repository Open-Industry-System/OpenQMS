"""RAG citations must remain readable until delivery, even with the same role ID."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, update

from app.core.permissions import Module
from app.main import app
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.schemas.search import SearchResultItem, SemanticSearchResponse
from app.services.agent import provider_adapter
from app.services.egress_guard import before_physical_request
from app.services.search_service import SearchService

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


@pytest.mark.parametrize("revocation", ["module", "line", None])
async def test_non_capa_citation_authority(db, admin_user, admin_client, monkeypatch, revocation):
    await db.execute(update(RoleDefinition).where(RoleDefinition.id == admin_user.role_id)
                     .values(bypass_row_level_security=False))
    db.add(UserProductLine(user_id=admin_user.user_id, product_line_code="DC-DC-100"))
    await db.flush()
    source = SearchResultItem(entity_type="fmea_node", entity_id=uuid4(), entity_field="graph_data",
                              chunk_text="受限焊接记录", score=0.9, source="vector", product_line_code="DC-DC-100")
    monkeypatch.setattr(app.state, "embedding_provider", object(), raising=False)
    monkeypatch.setattr(SearchService, "semantic_search", AsyncMock(return_value=SemanticSearchResponse(
        results=[source], total=1, query_time_ms=1,
    )))
    client = provider_adapter.ProviderClient("openai", None, "synthetic")
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=client))
    sent = []

    async def complete(*args):
        if revocation == "module":
            await db.execute(delete(RolePermission).where(
                RolePermission.role_id == admin_user.role_id, RolePermission.module == Module.FMEA,
            ))
        await before_physical_request()
        sent.append(True)
        if revocation == "line":
            await db.execute(delete(UserProductLine).where(UserProductLine.user_id == admin_user.user_id))
        return {"answer": "受限焊接回答"}

    monkeypatch.setattr(provider_adapter, "complete_json", complete)
    response = await admin_client.post("/api/search/ask", json={"question": "焊接问题"})
    assert sent == ([] if revocation == "module" else [True])
    if revocation:
        assert response.status_code == 403 and "受限焊接" not in response.text
    else:
        assert response.status_code == 200 and response.json()["answer"] == "受限焊接回答"
