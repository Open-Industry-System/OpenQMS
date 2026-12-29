"""PLM imports must participate in the same authorization and edit transaction as FMEA."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_request_scope
from app.core.tenant_utils import set_search_path_sql
from app.main import app
from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.models.plm import PLMBOM, PLMPart, PLMPartFMEALink
from app.models.recommendation_cache import RecommendationCache
from app.models.role import RolePermission
from tests.conftest import _scope_for

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.fixture
async def target(db, plm_connection, default_factory, other_admin_user):
    fields = dict(product_line_code="DC-DC-100", factory_id=default_factory.id)
    doc = FMEADocument(
        document_no=uuid4().hex, title="Controlled BOM", created_by=other_admin_user.user_id,
        graph_data={"nodes": [{"id": "old", "name": "Existing"}], "edges": [], "wizardScope": {"step": 1}},
        lock_version=4, **fields,
    )
    db.add(doc)
    key = plm_connection.connection_id
    parts = [PLMPart(connection_id=key, part_number=name, name=name, external_id=name, **fields)
             for name in ("ROOT", "CHILD")]
    db.add_all(parts)
    db.add(PLMBOM(connection_id=key, parent_part_number="ROOT", child_part_number="CHILD",
                  external_id="edge", level=1, **fields))
    await db.flush()
    db.add(PLMPartFMEALink(fmea_id=doc.fmea_id, part_id=parts[0].part_id, node_id="old",
                           link_type="auto_import", factory_id=default_factory.id))
    db.add(RecommendationCache(fmea_id=doc.fmea_id, trigger_type="test", context_hash="test", suggestions=[],
                               source="test", expires_at=datetime.now(UTC) + timedelta(hours=1), **fields))
    await db.flush()
    url = f"/api/plm/connections/{key}/boms/ROOT/import-to-fmea"
    return doc, url, {"fmea_id": str(doc.fmea_id), "overwrite": True, "lock_version": 4}


async def effects(db, fid):
    audit = (await db.scalars(select(AuditLog).where(AuditLog.record_id == fid))).all()
    events = await db.scalar(select(func.count()).select_from(GraphSyncOutbox).where(
        GraphSyncOutbox.aggregate_id == fid, GraphSyncOutbox.event_type == "fmea.updated"))
    cache = await db.scalar(select(func.count()).select_from(RecommendationCache).where(RecommendationCache.fmea_id == fid))
    embeds = await db.scalar(text("SELECT count(*) FROM embedding_sync_outbox WHERE entity_id=:id"), {"id": fid})
    links = sorted((await db.scalars(select(PLMPartFMEALink.node_id).where(PLMPartFMEALink.fmea_id == fid))).all())
    return audit, events, cache, embeds, links


@pytest.mark.parametrize(("case", "expected"), [
    ("fmea", 403), ("plm", 403), ("in_review", 409), ("approved", 409), ("archived", 409),
    ("missing", 422), ("stale", 409), ("mismatch", 400), ("line", 404), ("factory", 404), ("tenant", 404),
])
async def test_rejected_import_cannot_modify_graph_or_links(
    db, admin_client, admin_user, default_factory, target, case, expected,
):
    doc, url, body = target
    if case in ("fmea", "plm"):
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module.in_(["plm", "fmea"]),
        ).values(permission_level=3))
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == case,
        ).values(permission_level=1))
    elif case == "missing":
        del body["lock_version"]
    elif case == "stale":
        body["lock_version"] = 3
    elif case == "factory":
        factory = Factory(code=uuid4().hex[:8], name="Other")
        db.add(factory)
        await db.flush()
        doc.factory_id = factory.id
        group = _scope_for(admin_user, default_factory)
        group.effective_factory_id = None
        app.dependency_overrides[get_request_scope] = lambda: group
    elif case == "mismatch":
        doc.product_line_code = "OTHER"
    elif case == "line":
        scope = _scope_for(admin_user, default_factory, [default_factory.id], "EXPLICIT", ["OTHER"])
        app.dependency_overrides[get_request_scope] = lambda: scope
    elif case == "tenant":
        # A different schema has its own empty document table. The request
        # must not reuse the identity-map copy or fall back to public.
        await db.execute(text("CREATE SCHEMA tenant_bom_restricted"))
        await db.execute(text("CREATE TABLE tenant_bom_restricted.fmea_documents (LIKE public.fmea_documents)"))
        await db.execute(text(set_search_path_sql("tenant_bom_restricted")))
    else:
        doc.status = case
    await db.flush()
    # The source-epoch trigger also versions factory and line changes made by the fixture.
    if case in ("mismatch", "factory"):
        await db.refresh(doc)
        body["lock_version"] = doc.lock_version
    before = doc.lock_version
    response = await admin_client.post(url, json=body)
    assert response.status_code == expected, response.text
    if case == "tenant":
        await db.execute(text("SET LOCAL search_path TO public"))
    await db.refresh(doc)
    assert doc.graph_data["nodes"][0]["id"] == "old" and doc.lock_version == before
    assert await effects(db, doc.fmea_id) == ([], 0, 1, 0, ["old"])


@pytest.mark.parametrize("state", ["draft", "rework"])
async def test_import_increments_once_and_replaces_only_auto_links(db, admin_client, admin_user, target, state):
    doc, url, body = target
    doc.status = state
    await db.flush()
    response = await admin_client.post(url, json=body)
    assert response.status_code == 200, response.text
    await db.refresh(doc)
    assert doc.lock_version == 5 and doc.updated_by == admin_user.user_id
    assert doc.graph_data["wizardScope"] == {"step": 1}
    assert len(doc.graph_data["edges"]) == 1
    audit, *counts = await effects(db, doc.fmea_id)
    assert len(audit) == 1 and audit[0].action == "UPDATE" and audit[0].operated_by == admin_user.user_id
    assert counts == [1, 0, 1, ["plm:CHILD:A", "plm:ROOT:A"]]
    assert (await admin_client.post(url, json=body)).status_code == 409
    body["lock_version"] = 5
    assert (await admin_client.post(url, json=body)).status_code == 200
    await db.refresh(doc)
    assert doc.lock_version == 6
    audit, *counts = await effects(db, doc.fmea_id)
    assert len(audit) == 2 and counts == [2, 0, 2, ["plm:CHILD:A", "plm:ROOT:A"]]


async def test_link_failure_rolls_back_all_fmea_effects(db, admin_client, target, monkeypatch):
    from sqlalchemy.dialects.postgresql.dml import Insert
    from app.database import get_db

    doc, url, body = target
    async with AsyncSession(bind=await db.connection(), join_transaction_mode="create_savepoint") as session:
        app.dependency_overrides[get_db] = lambda: session
        execute = session.execute

        async def fail_link(stmt, *args, **kwargs):
            if isinstance(stmt, Insert) and stmt.table.name == "plm_part_fmea_links":
                raise ValueError("simulated link write failure")
            return await execute(stmt, *args, **kwargs)

        monkeypatch.setattr(session, "execute", fail_link)
        response = await admin_client.post(url, json=body)
        assert response.status_code == 422 and "simulated link" in response.text
    await db.refresh(doc)
    assert doc.lock_version == 4 and doc.graph_data["nodes"][0]["id"] == "old"
    assert await effects(db, doc.fmea_id) == ([], 0, 1, 0, ["old"])


async def test_link_hides_inaccessible_targets_and_persists_factory(
    db, target, admin_client, admin_user, plm_connection,
):
    doc, _, _ = target
    part = await db.scalar(select(PLMPart).where(
        PLMPart.connection_id == plm_connection.connection_id, PLMPart.part_number == "CHILD",
    ))
    url = f"/api/plm/parts/{part.part_id}/link-fmea"
    permission = update(RolePermission).where(
        RolePermission.role_id == admin_user.role_id, RolePermission.module == "fmea",
    )
    payload = {"fmea_id": str(doc.fmea_id), "node_id": "old"}
    await db.execute(permission.values(permission_level=0))
    for candidate in [payload, payload | {"node_id": "missing"}, payload | {"fmea_id": str(uuid4())}]:
        reply = await admin_client.post(url, json=candidate)
        assert reply.status_code == 404 and reply.json() == {"detail": "FMEA not found"}, reply.text
    await db.execute(permission.values(permission_level=1))
    for change in [{"node_id": "missing"}, {"fmea_id": str(uuid4())}]:
        reply = await admin_client.post(url, json=payload | change)
        assert reply.status_code == 404 and reply.json() == {"detail": "FMEA not found"}
    query = select(PLMPartFMEALink).where(PLMPartFMEALink.part_id == part.part_id)
    assert await db.scalar(query) is None
    for _ in range(2):
        reply = await admin_client.post(url, json=payload)
        assert reply.status_code == 200, reply.text
    link = (await db.scalars(query)).one()
    assert link.factory_id == part.factory_id and link.link_type == "manual"
