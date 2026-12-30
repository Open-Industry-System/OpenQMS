"""embedding_sync_worker capa_lesson + factory_id 写入测试（Task 13）。

R14：worker 支持与首次 enqueue 同 commit 落地。
R15：upsert_embeddings INSERT 含 factory_id 列。
R16：fmea_node 分支也带 factory_id（回归）。
R17：6 元组 table_field_map，所有 entity_type 都写 factory_id。
R18：capa 通用路径回归（5→6 元组改造后）。
R9：capa_lesson upsert 前重查存在性，已删则丢弃。
"""
# Opt-in per-module fixtures; never process the retained public/browser queue.
from tests.embedding_isolation import embedding_test_engine, db, sessionmaker

import json
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.models.capa import CAPAEightD
from app.models.capa_lesson import CapaLessonLearned
from app.models.document_embedding import DocumentEmbedding, EmbeddingSyncOutbox
from app.models.fmea import FMEADocument
from app.services.embedding_sync_worker import mark_failed, process_batch_once

pytestmark = pytest.mark.requires_db


async def _embedding_column_exists(db) -> tuple[bool, int | None]:
    """Return (exists, atttypmod) for document_embeddings.embedding vector column."""
    row = await db.execute(
        text(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid='document_embeddings'::regclass AND attname='embedding'"
        )
    )
    r = row.fetchone()
    if r is None or r[0] in (None, 0, -1):
        return False, None
    return True, r[0]


@pytest_asyncio.fixture
async def vector_db(db):
    """Skip module tests if the test DB lacks the pgvector embedding column.
    Returns (db, dimensions) so the fake provider can match the table vector dim."""
    exists, dim = await _embedding_column_exists(db)
    if not exists:
        pytest.skip("document_embeddings.embedding vector column not available")
    return db, dim


class _FakeProvider:
    """Mock embedding provider — returns fixed vectors matching table dims, no network."""

    def __init__(self, dimensions: int = 1536):
        self._model = "fake-test-model"
        self._dimensions = dimensions

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * self._dimensions for _ in texts]

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def aclose(self):
        pass


async def _seed_outbox(
    db,
    entity_type,
    entity_id,
    *,
    factory_id,
    product_line_code="DC-DC-100",
    content_hash=None,
    retry_count=0,
    max_attempts=5,
):
    """Insert a pending embedding_sync_outbox event directly."""
    await db.execute(
        text(
            "INSERT INTO embedding_sync_outbox "
            "(id, entity_type, entity_id, product_line_code, factory_id, status, "
            " next_attempt_at, content_hash, retry_count, max_attempts) "
            "VALUES (gen_random_uuid(), :et, :eid, :plc, :fid, 'pending', NOW(), "
            " :ch, :rc, :ma)"
        ),
        {
            "et": entity_type,
            "eid": entity_id,
            "plc": product_line_code,
            "fid": factory_id,
            "ch": content_hash,
            "rc": retry_count,
            "ma": max_attempts,
        },
    )
    await db.flush()


async def _seed_knowledge_entry(
    db,
    *,
    factory_id,
    entry_id=None,
    content_hash="h1" * 32,
    embedding_text="lesson summary for knowledge entry embedding",
    embedding_status="pending",
):
    from app.models.knowledge_entry import KnowledgeEntry

    eid = entry_id or uuid.uuid4()
    entry = KnowledgeEntry(
        entry_id=eid,
        source_type="capa",
        source_id=uuid.uuid4(),
        factory_id=factory_id,
        product_line_code="DC-DC-100",
        document_no=f"8D-KNOW-{uuid.uuid4().hex[:6]}",
        title="knowledge entry title",
        severity="一般",
        fields={"lesson_summary": embedding_text, "tags": ["a", "b", "c"]},
        status="active",
        llm_status="done",
        embedding_text=embedding_text,
        content_hash=content_hash,
        embedding_status=embedding_status,
        embedding_id=None,
    )
    db.add(entry)
    await db.flush()
    return entry


# ── capa_lesson 处理 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_worker_processes_capa_lesson(vector_db, default_factory, admin_user):
    db, dim = vector_db
    capa = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no=f"8D-LESSON-WORK-{uuid.uuid4().hex[:6]}",
        title="t",
        product_line_code="DC-DC-100",
        factory_id=default_factory.id,
        created_by=admin_user.user_id,
        status="D8_CLOSURE",
        d7_prevention="预防内容",
    )
    db.add(capa)
    await db.flush()
    lesson_id = uuid.uuid5(uuid.NAMESPACE_URL, "capa_lesson:test:capa_lesson_worker")
    lesson = CapaLessonLearned(
        lesson_id=lesson_id,
        capa_id=capa.report_id,
        factory_id=default_factory.id,
        product_line_code="DC-DC-100",
        lesson_text="防呆工装避免误装。",
        lesson_text_normalized="防呆工装避免误装。",
        category="prevention",
        source_d_step="d7",
        tags=[],
    )
    db.add(lesson)
    await db.flush()
    await _seed_outbox(db, "capa_lesson", lesson_id, factory_id=default_factory.id)

    provider = _FakeProvider(dimensions=dim)
    await process_batch_once(db, provider)

    de = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "capa_lesson",
            DocumentEmbedding.entity_id == lesson_id,
        )
    )
    assert de is not None
    assert de.entity_field == "lesson_text"
    # R17：显式断言 factory_id 写入（非空 + 正确工厂）
    assert de.factory_id == default_factory.id


@pytest.mark.asyncio
async def test_worker_skips_deleted_lesson(vector_db, default_factory, admin_user):
    db, dim = vector_db
    lesson_id = uuid.uuid5(uuid.NAMESPACE_URL, "capa_lesson:test:skip_deleted")
    # 不创建 lesson 行（模拟 lesson 已被删），只 seed outbox 事件
    await _seed_outbox(db, "capa_lesson", lesson_id, factory_id=default_factory.id)

    provider = _FakeProvider(dimensions=dim)
    await process_batch_once(db, provider)

    de = await db.scalar(
        select(DocumentEmbedding).where(DocumentEmbedding.entity_type == "capa_lesson")
    )
    assert de is None  # R9：不写 stale embedding


# ── R16: fmea_node 回归 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_worker_processes_fmea_node_factory_id(vector_db, default_factory, admin_user):
    db, dim = vector_db
    fmea_id = uuid.uuid4()
    graph = {
        "nodes": [
            {"id": "fm-1", "type": "FailureMode", "name": "虚焊",
             "description": "焊点虚焊", "requirement": "", "specification": ""},
        ],
        "edges": [],
    }
    fmea = FMEADocument(
        fmea_id=fmea_id,
        document_no=f"PFMEA-WORK-{uuid.uuid4().hex[:6]}",
        title="t",
        fmea_type="PFMEA",
        product_line_code="DC-DC-100",
        factory_id=default_factory.id,
        status="draft",
        created_by=admin_user.user_id,
        graph_data=graph,
    )
    db.add(fmea)
    await db.flush()
    await _seed_outbox(db, "fmea_node", fmea_id, factory_id=default_factory.id)

    provider = _FakeProvider(dimensions=dim)
    await process_batch_once(db, provider)

    de = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "fmea_node",
            DocumentEmbedding.entity_id == fmea_id,
        )
    )
    assert de is not None
    assert de.factory_id == default_factory.id


# ── mark_failed error path (regression: events must not be left in processing) ──
#
# These use real-commit sessions (sessionmaker). process_batch_once rolls back
# on batch error before mark_failed; the flush-only ``db`` fixture would lose
# the outbox row on that rollback.


async def _committed_worker_fixtures(sessionmaker):
    """Persist factory + user + capa for worker error-path tests that need real commits."""
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User

    factory_id = uuid.uuid4()
    pl_code = f"PL-W-{factory_id.hex[:8]}"
    user_id = uuid.uuid4()
    capa_id = uuid.uuid4()
    role_id = uuid.uuid4()
    async with sessionmaker() as s:
        s.add(Factory(id=factory_id, code=f"W-{factory_id.hex[:8]}", name="Worker Factory"))
        s.add(ProductLine(code=pl_code, name=pl_code, factory_id=factory_id))
        s.add(
            RoleDefinition(
                id=role_id,
                role_key=f"admin_w_{factory_id.hex[:8]}",
                name_zh="W Admin",
                name_en="W Admin",
                is_system=True,
                is_editable=False,
                bypass_row_level_security=True,
                sort_order=1,
                is_active=True,
            )
        )
        await s.flush()
        s.add(
            User(
                user_id=user_id,
                username=f"w-{factory_id.hex[:8]}",
                password_hash="x",
                factory_id=factory_id,
                role_id=role_id,
                legacy_role="admin",
                is_active=True,
            )
        )
        await s.flush()
        s.add(
            CAPAEightD(
                report_id=capa_id,
                document_no=f"8D-W-{factory_id.hex[:6]}",
                title="t",
                product_line_code=pl_code,
                factory_id=factory_id,
                created_by=user_id,
                status="D8_CLOSURE",
                d7_prevention="预防内容",
            )
        )
        await s.commit()
    return {
        "factory_id": factory_id,
        "pl_code": pl_code,
        "user_id": user_id,
        "capa_id": capa_id,
        "role_id": role_id,
    }


async def _teardown_worker_fixtures(sessionmaker, fx, *, entry_ids=None):
    from sqlalchemy import delete as sa_delete
    from app.models.factory import Factory
    from app.models.product_line import ProductLine
    from app.models.role import RoleDefinition
    from app.models.user import User
    from app.models.knowledge_entry import KnowledgeEntry

    async with sessionmaker() as s:
        if entry_ids:
            for eid in entry_ids:
                await s.execute(
                    text("DELETE FROM embedding_sync_outbox WHERE entity_id = :eid"),
                    {"eid": eid},
                )
                await s.execute(
                    text("DELETE FROM document_embeddings WHERE entity_id = :eid"),
                    {"eid": eid},
                )
                await s.execute(
                    sa_delete(KnowledgeEntry).where(KnowledgeEntry.entry_id == eid)
                )
        await s.execute(
            text("DELETE FROM embedding_sync_outbox WHERE entity_id = :eid"),
            {"eid": fx["capa_id"]},
        )
        await s.execute(sa_delete(CAPAEightD).where(CAPAEightD.report_id == fx["capa_id"]))
        await s.execute(sa_delete(User).where(User.user_id == fx["user_id"]))
        await s.execute(sa_delete(RoleDefinition).where(RoleDefinition.id == fx["role_id"]))
        await s.execute(sa_delete(ProductLine).where(ProductLine.code == fx["pl_code"]))
        await s.execute(sa_delete(Factory).where(Factory.id == fx["factory_id"]))
        await s.commit()


@pytest.mark.asyncio
async def test_worker_mark_failed_on_embed_error(sessionmaker, vector_db):
    _db, dim = vector_db
    fx = await _committed_worker_fixtures(sessionmaker)
    try:
        async with sessionmaker() as db:
            await _seed_outbox(
                db, "capa", fx["capa_id"], factory_id=fx["factory_id"],
                product_line_code=fx["pl_code"],
            )
            await db.commit()

            class _FailingProvider(_FakeProvider):
                async def embed(self, texts: list[str]) -> list[list[float]]:
                    raise RuntimeError("PRIVATE_EMBED_ERROR_CANARY")

            provider = _FailingProvider(dimensions=dim)
            await process_batch_once(db, provider)

            row = await db.execute(
                text(
                    "SELECT status, retry_count, last_error FROM embedding_sync_outbox "
                    "WHERE entity_id = :eid"
                ),
                {"eid": fx["capa_id"]},
            )
            event = row.fetchone()
            assert event is not None
            assert event[0] == "pending"
            assert event[1] == 1
            assert event[2] is not None
            assert event[2] == "Provider request failed: RuntimeError"
            assert "PRIVATE_EMBED_ERROR_CANARY" not in event[2]
    finally:
        await _teardown_worker_fixtures(sessionmaker, fx)


@pytest.mark.asyncio
async def test_worker_rollback_then_mark_failed_after_aborted_tx(
    sessionmaker, vector_db, monkeypatch
):
    """If embed path aborts the session mid-tx, mark_failed still leaves processing."""
    from app.services import embedding_sync_worker as worker_mod

    _db, dim = vector_db
    fx = await _committed_worker_fixtures(sessionmaker)
    try:
        async with sessionmaker() as db:
            await _seed_outbox(
                db, "capa", fx["capa_id"], factory_id=fx["factory_id"],
                product_line_code=fx["pl_code"],
            )
            await db.commit()

            async def boom_upsert(db_, chunks, vectors, model_name):
                # Force a statement error that aborts the current transaction so the
                # except path must rollback before mark_failed can commit.
                await db_.execute(text("SELECT 1 FROM __no_such_table_for_abort__"))

            monkeypatch.setattr(worker_mod, "upsert_embeddings", boom_upsert)

            provider = _FakeProvider(dimensions=dim)
            await process_batch_once(db, provider)

            row = await db.execute(
                text(
                    "SELECT status, retry_count, last_error FROM embedding_sync_outbox "
                    "WHERE entity_id = :eid"
                ),
                {"eid": fx["capa_id"]},
            )
            event = row.fetchone()
            assert event is not None
            assert event[0] != "processing"
            assert event[1] == 1
            assert event[2] is not None
    finally:
        await _teardown_worker_fixtures(sessionmaker, fx)


# ── R18: capa 通用路径回归 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_worker_processes_capa_factory_id(vector_db, default_factory, admin_user):
    db, dim = vector_db
    capa = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no=f"8D-WORK-{uuid.uuid4().hex[:6]}",
        title="t",
        product_line_code="DC-DC-100",
        factory_id=default_factory.id,
        created_by=admin_user.user_id,
        status="D8_CLOSURE",
        d2_description="描述内容",
        d4_root_cause="根因内容",
        d5_correction="纠正内容",
        d7_prevention="预防内容",
    )
    db.add(capa)
    await db.flush()
    await _seed_outbox(db, "capa", capa.report_id, factory_id=default_factory.id)

    provider = _FakeProvider(dimensions=dim)
    await process_batch_once(db, provider)

    de = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "capa",
            DocumentEmbedding.entity_id == capa.report_id,
        )
    )
    assert de is not None
    assert de.factory_id == default_factory.id


# ── knowledge_entry (US-E2E-01.8 Task 2) ─────────────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_persists_content_hash(db, default_factory):
    from app.services.embedding_outbox import enqueue_embedding

    eid = uuid.uuid4()
    await enqueue_embedding(
        db, "knowledge_entry", eid, "DC-DC-100", default_factory.id, content_hash="abc"
    )
    await db.commit()
    row = await db.execute(
        text("SELECT content_hash FROM embedding_sync_outbox WHERE entity_id=:e"),
        {"e": eid},
    )
    assert row.scalar() == "abc"


@pytest.mark.asyncio
async def test_worker_ready_and_stale_hash(vector_db, default_factory, admin_user):
    db, dim = vector_db
    h1 = "a" * 64
    h0 = "b" * 64
    entry = await _seed_knowledge_entry(
        db,
        factory_id=default_factory.id,
        content_hash=h1,
        embedding_text="ready path knowledge text",
    )
    await _seed_outbox(
        db,
        "knowledge_entry",
        entry.entry_id,
        factory_id=default_factory.id,
        content_hash=h1,
    )

    provider = _FakeProvider(dimensions=dim)
    await process_batch_once(db, provider)

    await db.refresh(entry)
    assert entry.embedding_status == "ready"
    assert entry.embedding_id is not None

    de = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "knowledge_entry",
            DocumentEmbedding.entity_id == entry.entry_id,
        )
    )
    assert de is not None
    assert de.id == entry.embedding_id
    assert de.chunk_text == "ready path knowledge text"
    assert de.factory_id == default_factory.id
    first_updated = de.updated_at

    # Stale outbox: entry stays at H1, event carries H0 → complete without overwrite
    await _seed_outbox(
        db,
        "knowledge_entry",
        entry.entry_id,
        factory_id=default_factory.id,
        content_hash=h0,
    )
    await process_batch_once(db, provider)

    await db.refresh(entry)
    assert entry.embedding_status == "ready"
    assert entry.embedding_id == de.id

    de2 = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "knowledge_entry",
            DocumentEmbedding.entity_id == entry.entry_id,
        )
    )
    assert de2 is not None
    assert de2.id == de.id
    assert de2.chunk_text == "ready path knowledge text"
    assert de2.updated_at == first_updated

    stale_status = await db.scalar(
        text(
            "SELECT status FROM embedding_sync_outbox "
            "WHERE entity_id = :eid AND content_hash = :h"
        ),
        {"eid": entry.entry_id, "h": h0},
    )
    assert stale_status == "completed"


@pytest.mark.asyncio
async def test_worker_dead_letter_marks_failed(sessionmaker, vector_db, default_factory):
    _db, dim = vector_db
    h1 = "c" * 64
    entry_id = uuid.uuid4()
    # default_factory is flushed in the outer db fixture tx; ensure it exists
    # for real-commit sessions by upserting the stable factory id.
    from app.models.factory import Factory

    async with sessionmaker() as db:
        existing = await db.get(Factory, default_factory.id)
        if existing is None:
            db.add(
                Factory(
                    id=default_factory.id,
                    code=default_factory.code,
                    name=default_factory.name,
                )
            )
            await db.commit()
        entry = await _seed_knowledge_entry(
            db,
            factory_id=default_factory.id,
            entry_id=entry_id,
            content_hash=h1,
            embedding_text="dead letter knowledge text",
        )
        await _seed_outbox(
            db,
            "knowledge_entry",
            entry.entry_id,
            factory_id=default_factory.id,
            content_hash=h1,
            retry_count=4,
            max_attempts=5,
        )
        await db.commit()

        class _FailingProvider(_FakeProvider):
            async def embed(self, texts: list[str]) -> list[list[float]]:
                raise RuntimeError("PRIVATE_EMBED_ERROR_CANARY")

        provider = _FailingProvider(dimensions=dim)
        await process_batch_once(db, provider)

        status = await db.scalar(
            text("SELECT embedding_status FROM knowledge_entries WHERE entry_id = :eid"),
            {"eid": entry_id},
        )
        assert status == "failed"

        event = (
            await db.execute(
                text(
                    "SELECT status, retry_count, last_error FROM embedding_sync_outbox "
                    "WHERE entity_id = :eid"
                ),
                {"eid": entry_id},
            )
        ).fetchone()
        assert event is not None
        assert event[0] == "dead_letter"
        assert event[1] == 5
        assert event[2] == "Provider request failed: RuntimeError"
        assert "PRIVATE_EMBED_ERROR_CANARY" not in event[2]

        await db.execute(
            text("DELETE FROM embedding_sync_outbox WHERE entity_id = :eid"),
            {"eid": entry_id},
        )
        await db.execute(
            text("DELETE FROM knowledge_entries WHERE entry_id = :eid"),
            {"eid": entry_id},
        )
        await db.commit()


@pytest.mark.asyncio
async def test_worker_dead_letter_stale_hash_does_not_mark_failed(
    vector_db, default_factory, admin_user
):
    """Old-hash dead_letter must not flip a newer resink entry to failed."""
    db, _dim = vector_db
    old_hash = ("e" * 64)
    new_hash = ("f" * 64)
    entry = await _seed_knowledge_entry(
        db,
        factory_id=default_factory.id,
        content_hash=new_hash,  # entry already resunk to new content
        embedding_text="newer content after resink",
        embedding_status="pending",
    )
    event_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO embedding_sync_outbox "
            "(id, entity_type, entity_id, product_line_code, factory_id, status, "
            " next_attempt_at, content_hash, retry_count, max_attempts) "
            "VALUES (:id, 'knowledge_entry', :eid, 'DC-DC-100', :fid, 'processing', "
            " NOW(), :ch, 4, 5)"
        ),
        {
            "id": event_id,
            "eid": entry.entry_id,
            "fid": default_factory.id,
            "ch": old_hash,
        },
    )
    await db.flush()

    await mark_failed(
        db,
        str(event_id),
        "stale event embed failed",
        retry_count=4,
        max_attempts=5,
        entity_type="knowledge_entry",
        entity_id=entry.entry_id,
        content_hash=old_hash,
    )

    await db.refresh(entry)
    # Entry stays pending — old-hash dead_letter must not flip newer entry
    assert entry.embedding_status == "pending"
    assert entry.content_hash == new_hash

    event = (
        await db.execute(
            text(
                "SELECT status FROM embedding_sync_outbox WHERE id = :id"
            ),
            {"id": event_id},
        )
    ).fetchone()
    assert event is not None
    assert event[0] == "dead_letter"


@pytest.mark.asyncio
async def test_worker_transient_fail_keeps_pending(
    sessionmaker, vector_db, default_factory
):
    _db, dim = vector_db
    h1 = "d" * 64
    entry_id = uuid.uuid4()
    from app.models.factory import Factory

    async with sessionmaker() as db:
        existing = await db.get(Factory, default_factory.id)
        if existing is None:
            db.add(
                Factory(
                    id=default_factory.id,
                    code=default_factory.code,
                    name=default_factory.name,
                )
            )
            await db.commit()
        entry = await _seed_knowledge_entry(
            db,
            factory_id=default_factory.id,
            entry_id=entry_id,
            content_hash=h1,
            embedding_text="transient fail knowledge text",
        )
        await _seed_outbox(
            db,
            "knowledge_entry",
            entry.entry_id,
            factory_id=default_factory.id,
            content_hash=h1,
            retry_count=0,
            max_attempts=5,
        )
        await db.commit()

        class _FailingProvider(_FakeProvider):
            async def embed(self, texts: list[str]) -> list[list[float]]:
                raise RuntimeError("transient embed failed")

        provider = _FailingProvider(dimensions=dim)
        await process_batch_once(db, provider)

        status = await db.scalar(
            text(
                "SELECT embedding_status FROM knowledge_entries WHERE entry_id = :eid"
            ),
            {"eid": entry_id},
        )
        emb_id = await db.scalar(
            text("SELECT embedding_id FROM knowledge_entries WHERE entry_id = :eid"),
            {"eid": entry_id},
        )
        assert status == "pending"
        assert emb_id is None

        event = (
            await db.execute(
                text(
                    "SELECT status, retry_count FROM embedding_sync_outbox "
                    "WHERE entity_id = :eid"
                ),
                {"eid": entry_id},
            )
        ).fetchone()
        assert event is not None
        assert event[0] == "pending"
        assert event[1] == 1

        await db.execute(
            text("DELETE FROM embedding_sync_outbox WHERE entity_id = :eid"),
            {"eid": entry_id},
        )
        await db.execute(
            text("DELETE FROM knowledge_entries WHERE entry_id = :eid"),
            {"eid": entry_id},
        )
        await db.commit()

@pytest.mark.asyncio
async def test_embedding_fixture_never_reaches_retained_database_across_commits(sessionmaker):
    import os
    import re
    from sqlalchemy.engine import make_url
    retained = make_url(os.environ['TEST_DATABASE_URL']).database
    private = sessionmaker.kw['bind'].url.database
    assert re.fullmatch(r'qms_migtest_[0-9a-f]{32}_test', private)
    assert private != retained
    for _ in range(2):
        async with sessionmaker() as session:
            for boundary in ('commit', 'rollback', 'commit'):
                database, schema, queue_is_local = (await session.execute(text(
                    "SELECT current_database(), current_schema(), "
                    "to_regclass('embedding_sync_outbox') = to_regclass('public.embedding_sync_outbox')"
                ))).one()
                assert database == private and database != retained
                assert schema == 'public' and queue_is_local is True
                await getattr(session, boundary)()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["remove", "clear", "move", "partial"])
async def test_fmea_search_revalidates_before_index_catches_up(
    vector_db, admin_user, default_factory, change,
):
    from app.models.product_line import ProductLine
    from app.services.search_service import SearchService

    db, dim = vector_db
    old = {"id": "obsolete", "type": "FailureMode", "name": "quarantineword"}
    keep = {"id": "keep", "type": "FailureMode", "name": "remaining"}
    doc = FMEADocument(document_no=uuid.uuid4().hex, title="Scope", factory_id=default_factory.id,
                       product_line_code="DC-DC-100", graph_data={"nodes": [old, keep]})
    db.add(doc)
    await db.flush()
    provider = _FakeProvider(dim)
    search = SearchService(db, provider)

    async def refresh():
        await _seed_outbox(db, "fmea_node", doc.fmea_id, factory_id=default_factory.id)
        assert await process_batch_once(db, provider)

    async def read(service):
        return (await service.semantic_search(query="quarantineword", user=admin_user,
                product_line_code="DC-DC-100", entity_types=["fmea_node"])).results

    await refresh()
    hits = await read(search)
    assert {item.node_id for item in hits} == {"obsolete", "keep"}
    await search.require_current_capa_sources(admin_user, hits)
    if change == "move":
        db.add(ProductLine(code="FMEA-B", name="Other", factory_id=default_factory.id))
        await db.flush()
        doc.product_line_code = "FMEA-B"
    else:
        nodes = {"partial": [keep], "remove": [], "clear": [dict(old, name="")]}[change]
        doc.graph_data = {"nodes": nodes}
    await db.flush()
    # Even before a new outbox event and without a lock_version bump.
    with pytest.raises(PermissionError):
        await search.require_current_capa_sources(admin_user, hits)
    for service in (SearchService(db), SearchService(db, provider)):
        assert all(hit.node_id != "obsolete" for hit in await read(service))
    await refresh()
    rows = (await db.execute(select(DocumentEmbedding.node_id, DocumentEmbedding.product_line_code)
             .where(DocumentEmbedding.entity_id == doc.fmea_id))).all()
    if change == "move":
        assert set(rows) == {("obsolete", "FMEA-B"), ("keep", "FMEA-B")}
    elif change == "partial":
        assert rows == [("keep", "DC-DC-100")]
    else:
        assert not rows


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["embedding", "answer"])
async def test_fmea_changes_during_provider_work(vector_db, admin_user, default_factory, monkeypatch, phase):
    from app.services.agent import provider_adapter
    from app.services.egress_guard import before_physical_request
    from app.services.search_service import SearchService

    db, dim = vector_db
    doc = FMEADocument(document_no=uuid.uuid4().hex, title="Race", factory_id=default_factory.id,
                       product_line_code="DC-DC-100", graph_data={"nodes": [
                           {"id": "one", "type": "FailureMode", "name": "oldnode"}]})
    db.add(doc)
    await db.flush()
    await _seed_outbox(db, "fmea_node", doc.fmea_id, factory_id=default_factory.id)
    provider = _FakeProvider(dim)

    async def remove_node():
        doc.graph_data = {"nodes": []}
        await db.flush()

    if phase == "embedding":
        async def embed(texts):
            await remove_node()
            return await _FakeProvider(dim).embed(texts)
        monkeypatch.setattr(provider, "embed", embed)
        await process_batch_once(db, provider)
        assert not await db.scalar(select(DocumentEmbedding.id).where(DocumentEmbedding.entity_id == doc.fmea_id))
        assert await db.scalar(select(EmbeddingSyncOutbox.retry_count).where(
            EmbeddingSyncOutbox.entity_id == doc.fmea_id)) == 1
    else:
        await process_batch_once(db, provider)
        async def build(_db):
            return object()

        async def send(*args):
            await remove_node()
            await before_physical_request()
            pytest.fail("Obsolete source must be blocked before sending")

        monkeypatch.setattr(provider_adapter, "build_client", build)
        monkeypatch.setattr(provider_adapter, "complete_json", send)
        with pytest.raises(PermissionError):
            await SearchService(db, provider).ask("oldnode", admin_user, "public")
        assert doc.graph_data == {"nodes": []}


@pytest.mark.asyncio
async def test_fmea_indexing_yields_between_slices_and_reuses_unchanged_vectors(vector_db, default_factory, admin_user):
    from app.services.fmea_search_source import CURRENT_FMEA

    db, dim = vector_db
    nodes = [{"id": str(i), "name": f"node-{i}", "type": "FailureMode"} for i in range(34)]
    doc = FMEADocument(document_no=uuid.uuid4().hex, title="Large", factory_id=default_factory.id,
                       product_line_code="DC-DC-100", graph_data={"nodes": nodes})
    db.add(doc)
    await db.flush()
    for _ in range(2):
        await _seed_outbox(db, "fmea_node", doc.fmea_id, factory_id=default_factory.id)

    batches = []

    class Recording(_FakeProvider):
        async def embed(self, texts):
            batches.append(texts)
            return await super().embed(texts)

    provider = Recording(dim)
    visible = text(f"SELECT count(*) FROM document_embeddings de WHERE de.entity_id=:id AND {CURRENT_FMEA}")
    params = {"id": doc.fmea_id}
    assert len(await process_batch_once(db, provider)) == 2
    assert list(map(len, batches)) == [32]
    assert not await db.scalar(visible, params)
    assert not await process_batch_once(db, provider)
    await db.execute(text("UPDATE embedding_sync_outbox SET next_attempt_at=NOW() WHERE entity_id=:id"), params)
    assert await process_batch_once(db, provider)
    assert list(map(len, batches)) == [32, 2]
    assert await db.scalar(visible, params) == 34

    for replacement in (nodes, [dict(nodes[0], name="changed"), *nodes[1:]]):
        doc.graph_data = {"nodes": replacement}
        doc.lock_version += 1
        await db.flush()
        await _seed_outbox(db, "fmea_node", doc.fmea_id, factory_id=default_factory.id)
        assert await process_batch_once(db, provider)
        assert await db.scalar(visible, params) == 34
    assert list(map(len, batches)) == [32, 2, 1]
    assert batches[-1] == ["changed"]


@pytest.mark.asyncio
async def test_index_worker_marks_only_internal_background_requests(vector_db, default_factory):
    import httpx
    from openai import AsyncOpenAI
    from app.services.embedding_provider import OpenAIEmbeddingProvider

    db, dim = vector_db
    doc = FMEADocument(document_no=uuid.uuid4().hex, title="Shared", factory_id=default_factory.id,
                       product_line_code="DC-DC-100", graph_data={"nodes": [{"id": "n", "name": "new"}]})
    db.add(doc)
    await db.flush()
    await _seed_outbox(db, "fmea_node", doc.fmea_id, factory_id=default_factory.id)
    markers = []

    async def respond(request):
        markers.append(request.headers.get("X-OpenQMS-Background"))
        return httpx.Response(200, json={"data": [{"embedding": [0.25] * dim, "index": 0}]})

    url = "http://model-relay:18564/v1"
    provider = OpenAIEmbeddingProvider("test", base_url=url, dimensions=dim)
    await provider.aclose()
    provider._client = AsyncOpenAI(api_key="test", base_url=url,
                                   http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    try:
        assert await process_batch_once(db, provider)
        await provider.embed(["interactive"])
    finally:
        await provider.aclose()
    assert markers == ["1", None]
