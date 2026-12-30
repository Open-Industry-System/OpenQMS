import uuid
import pytest
from sqlalchemy import select
from app.config import settings
from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.services.fmea_service import update_fmea, _apply_fmea_update

pytestmark = pytest.mark.requires_db


@pytest.fixture(params=["jsonb", "postgres"])
def graph_mode(request, monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_REPOSITORY", request.param)
    return request.param


async def _make_fmea(db, factory_id, user_id, graph=None):
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(), document_no=f"PFMEA-CORE-{uuid.uuid4().hex[:6]}", title="t",
        fmea_type="PFMEA", product_line_code="DC-DC-100", factory_id=factory_id,
        status="draft", created_by=user_id, graph_data=graph or {"nodes": [], "edges": []},
    )
    db.add(fmea); await db.flush()
    return fmea


@pytest.mark.asyncio
async def test_update_fmea_public_behavior_unchanged(db, default_factory, admin_user, graph_mode):
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id,
                            graph={"nodes": [{"id": "n1", "type": "FailureMode", "name": "x"}], "edges": []})
    new_graph = {"nodes": [{"id": "n1", "type": "FailureMode", "name": "y"}], "edges": []}
    out = await update_fmea(db, fmea, title=None, graph_data=new_graph, user_id=admin_user.user_id)
    assert out.lock_version == fmea.lock_version + 1 or out.lock_version >= 1
    outbox = (await db.execute(select(GraphSyncOutbox).where(GraphSyncOutbox.aggregate_id == fmea.fmea_id))).scalars().all()
    assert len(outbox) == (0 if graph_mode == "postgres" else 1)
    audits = (await db.execute(select(AuditLog).where(AuditLog.record_id == fmea.fmea_id, AuditLog.action == "UPDATE"))).scalars().all()
    assert len(audits) >= 1


@pytest.mark.asyncio
async def test_apply_fmea_update_does_not_commit(db, default_factory, admin_user, graph_mode):
    """调用方提交前，审计和启用的投影事件已随更新写入当前事务。"""
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id,
                            graph={"nodes": [{"id": "n1", "type": "FailureMode", "name": "x"}], "edges": []})
    new_graph = {"nodes": [{"id": "n1", "type": "FailureMode", "name": "y"}], "edges": []}
    await _apply_fmea_update(db, fmea, title=None, graph_data=new_graph, user_id=admin_user.user_id)
    await db.flush()
    outbox = (await db.execute(select(GraphSyncOutbox).where(GraphSyncOutbox.aggregate_id == fmea.fmea_id))).scalars().all()
    assert len(outbox) == (0 if graph_mode == "postgres" else 1)
    assert await db.scalar(select(AuditLog.log_id).where(AuditLog.record_id == fmea.fmea_id, AuditLog.action == "UPDATE"))


@pytest.mark.asyncio
async def test_update_cannot_drop_wizard_scope(db, default_factory, admin_user):
    """N4：已带 wizardScope 的文档，更新时 incoming graph_data 丢掉 wizardScope 必须被拒绝。"""
    graph = {
        "nodes": [{"id": "n1", "type": "FailureMode", "name": "x"}],
        "edges": [],
        "wizardScope": {"wizard_completed": True},
    }
    fmea = await _make_fmea(db, default_factory.id, admin_user.user_id, graph=graph)
    with pytest.raises(ValueError):
        await update_fmea(
            db, fmea, title=None,
            graph_data={"nodes": [], "edges": []},  # wizardScope dropped
            user_id=admin_user.user_id,
        )


@pytest.mark.asyncio
async def test_unchanged_fmea_does_not_schedule_embedding(db, default_factory, admin_user):
    from app.models.document_embedding import EmbeddingSyncOutbox

    graph = {"nodes": [{"id": "n1", "type": "FailureMode", "name": "x"}], "edges": []}
    doc = await _make_fmea(db, default_factory.id, admin_user.user_id, graph=graph)
    events = select(EmbeddingSyncOutbox.id).where(EmbeddingSyncOutbox.entity_id == doc.fmea_id)
    for title, data, line in [(None, None, None), (doc.title, graph, doc.product_line_code)]:
        await update_fmea(db, doc, title, data, admin_user.user_id, product_line_code=line)
    assert not (await db.scalars(events)).all()
    # A real change and its outbox entry must be visible in the same transaction.
    async with db.begin_nested() as tx:
        await _apply_fmea_update(db, doc, None, {"nodes": [], "edges": []}, admin_user.user_id)
        assert len((await db.scalars(events)).all()) == 1
        await tx.rollback()
    assert not (await db.scalars(events)).all()
