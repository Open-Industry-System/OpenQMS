"""PostgreSQL 单存储只关闭图投影，保留事务内其他业务副作用。"""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.cli import graph_rebuild
from app.config import settings
from app.core.permissions import PermissionLevel
from app.graph.deps import get_graph_repository
from app.graph.jsonb_repository import JSONBRepository
from app.models.audit import AuditLog
from app.models.cp_sync_outbox import CPSyncOutbox
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.models.product_line import ProductLine
from app.services import fmea_service, graph_sync_worker
from tests.fmea.pfmea_contract_data import pump_graph


@pytest.mark.requires_db
@pytest.mark.parametrize("mode", ["postgres", "jsonb", "neo4j"])
async def test_fmea_projection_policy(db, default_factory, admin_user, other_admin_user, monkeypatch, mode):
    monkeypatch.setattr(settings, "GRAPH_REPOSITORY", mode)
    line = ProductLine(code=uuid4().hex[:10], name="装配", factory_id=default_factory.id)
    db.add(line)
    await db.flush()
    author = admin_user.user_id

    async def create():
        return await fmea_service.create_fmea(
            db, "泵体装配", uuid4().hex, "PFMEA", author, line.code, default_factory.id,
        )

    draft = await create()
    await fmea_service.delete_fmea(db, draft.fmea_id, author)
    doc = await create()
    await fmea_service.update_fmea(db, doc, None, pump_graph(), author)
    await fmea_service.transition_fmea(db, doc, "in_review", author)
    await fmea_service.transition_fmea(db, doc, "approved", other_admin_user.user_id)

    assert await db.scalar(select(CPSyncOutbox.id).where(CPSyncOutbox.fmea_id == doc.fmea_id))
    assert await db.scalar(text(
        "SELECT count(*) FROM embedding_sync_outbox WHERE entity_id = :id AND entity_type = 'fmea_node'"
    ), {"id": doc.fmea_id}) == 2
    actions = await db.scalars(select(AuditLog.action).where(AuditLog.record_id == doc.fmea_id))
    assert sorted(actions) == ["CREATE", "TRANSITION", "TRANSITION", "UPDATE"]
    events = await db.scalars(select(GraphSyncOutbox.event_type).where(
        GraphSyncOutbox.aggregate_id.in_([doc.fmea_id, draft.fmea_id])
    ))
    if mode == "postgres":
        assert not events.all()
        repo = await get_graph_repository(db)
        assert isinstance(repo, JSONBRepository)
        assert (await repo.get_cross_fmea_stats(line.code))["total_fmeas"] == 1
    else:
        assert sorted(events) == [
            "fmea.approved", "fmea.created", "fmea.created", "fmea.deleted", "fmea.updated", "fmea.updated",
        ]


@pytest.mark.requires_db
async def test_postgres_disables_rebuild_and_leaves_old_events_alone(db, admin_client, monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_REPOSITORY", "postgres")
    old = GraphSyncOutbox(aggregate_id=uuid4(), event_type="fmea.updated", status="dead", attempt_count=5)
    db.add(old)
    await db.commit()
    # 普通管理员没有图谱 ADMIN，仍须先检查权限。
    assert (await admin_client.post("/api/graph/rebuild")).status_code == 403
    monkeypatch.setattr("app.api.graph.get_user_permission", AsyncMock(return_value=PermissionLevel.ADMIN))
    response = await admin_client.post("/api/graph/rebuild")
    assert response.status_code == 409
    for action in (graph_rebuild.retry_failed, graph_rebuild.full_rebuild, graph_sync_worker.run_worker):
        with pytest.raises(RuntimeError, match="GRAPH_REPOSITORY=postgres"):
            await action()
    await db.refresh(old)
    assert (old.status, old.attempt_count) == ("dead", 5)
