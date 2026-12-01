"""D7 + D8 lessons extraction tests (Task 13 + Task 14).

advance_capa D7_PREVENTION → D8_CLOSURE after the gate (Task 12) passes and before the status mutation,
extracts d7_prevention lessons in a savepoint, fail-closed: extraction failure → savepoint rollback
+ status not mutated + no TRANSITION audit + no lesson rows.

update_capa changes d8_closure while status=D8_CLOSURE, inside a savepoint delete-and-rebuild
d8 lessons + cleans old embeddings/outbox, fail-closed: extraction failure -> the old lesson set stays unchanged.
"""
# Opt-in per-module fixtures; never process the retained public/browser queue.
from tests.embedding_isolation import embedding_test_engine, db, sessionmaker

import uuid

import pytest
from sqlalchemy import select, text

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.capa_lesson import CapaLessonLearned
from app.models.document_embedding import DocumentEmbedding
from app.schemas.capa import AdvanceRequest
from app.services.capa_service import advance_capa, update_capa
from app.services.embedding_sync_worker import fetch_chunks, process_batch_once, upsert_embeddings

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, *, d7_prevention="", d8_closure=None, status="D7_PREVENTION"):
    capa = CAPAEightD(
        report_id=uuid.uuid4(),
        document_no=f"8D-LESSON-{uuid.uuid4().hex[:6]}",
        title="t",
        product_line_code="DC-DC-100",
        factory_id=factory_id,
        created_by=user_id,
        status=status,
        d5_correction="ActionA",
        d7_prevention=d7_prevention,
        d8_closure=d8_closure,
    )
    db.add(capa)
    await db.flush()
    return capa


@pytest.mark.asyncio
async def test_d7_lessons_extracted_on_advance(db, default_factory, admin_user):
    # no FMEA -> gate passes trivially -> extract d7_prevention lessons
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        d7_prevention="Update the poka-yoke fixture against wrong assembly.\nAdd an inspection step for offsets.\nImprove system procedures.",
    )
    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"

    lessons = (
        await db.execute(
            select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id)
        )
    ).scalars().all()
    assert lessons and all(l.source_d_step == "d7" for l in lessons)
    # three non-empty sentences -> at least 3 lesson
    assert len(lessons) >= 3
    # category heuristic category coverage
    cats = {l.category for l in lessons}
    assert "prevention" in cats  # "poka-yoke"
    assert "detection" in cats  # "inspection"
    assert "systemic" in cats  # "system procedures"


@pytest.mark.asyncio
async def test_d7_extraction_failure_blocks_transition(db, default_factory, admin_user, monkeypatch):
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        d7_prevention="Preventive action one.\nPreventive action two.",
    )

    from app.services import capa_lessons_service as svc

    async def _boom(*a, **kw):
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(svc, "enqueue_embedding", _boom)

    with pytest.raises(ValueError, match="D7 lessons extraction failed"):
        await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))

    # R4: re-query the DB (not just the in-memory object) to confirm the status did not advance + no TRANSITION audit + no lesson rows
    await db.refresh(capa)
    assert capa.status == "D7_PREVENTION"
    audits = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.record_id == capa.report_id,
                AuditLog.action == "TRANSITION",
            )
        )
    ).scalars().all()
    assert len(audits) == 0
    lessons = (
        await db.execute(
            select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id)
        )
    ).scalars().all()
    assert len(lessons) == 0


@pytest.mark.asyncio
async def test_d7_no_d8_closure_extracted(db, default_factory, admin_user):
    # D7→D8 with an empty d8_closure on D7->D8 -> no source_d_step='d8' rows
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        d7_prevention="Preventive action.\nDetection action.",
    )
    capa.d8_closure = None
    await db.flush()

    advanced = await advance_capa(db, capa, admin_user.user_id, AdvanceRequest(target_state="D7_COMPLETED"))
    assert advanced.status == "D7_COMPLETED"

    lessons = (
        await db.execute(
            select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id)
        )
    ).scalars().all()
    assert lessons  # d7 lessons exist
    assert not any(l.source_d_step == "d8" for l in lessons)


# ── D8 delete-and-rebuild test (Task 14)────────────────────────────────────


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


@pytest.mark.asyncio
async def test_d8_lessons_delete_and_rebuild(db, default_factory, admin_user):
    # enter D8 + save d8_closure with 2 sentences -> 2 d8 lesson rows; edit d8_closure (delete 1, change 1, add 1) -> rows = new sentences, old sentences delete
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        status="D8_CLOSURE", d8_closure="Initial placeholder.",
    )
    await update_capa(db, capa, {"d8_closure": "Old lesson first sentence. Old lesson second sentence."}, admin_user.user_id)
    old = {(l.lesson_id, l.lesson_text) for l in (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()}
    assert len(old) == 2

    await update_capa(db, capa, {"d8_closure": "Old lesson first sentence changed. Brand-new lesson third sentence."}, admin_user.user_id)

    lessons = (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()
    assert len(lessons) == 2
    texts = {l.lesson_text for l in lessons}
    assert texts == {"Old lesson first sentence changed", "Brand-new lesson third sentence"}
    # the old set must be gone completely
    assert not any((l.lesson_id, l.lesson_text) in old for l in lessons)


@pytest.mark.asyncio
async def test_d8_duplicate_sentences_deduped(db, default_factory, admin_user):
    # d8_closure with duplicate sentences -> 1 row after dedupe
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        status="D8_CLOSURE", d8_closure="Placeholder.",
    )
    await update_capa(db, capa, {"d8_closure": "Duplicate sentence. Duplicate sentence. Another sentence."}, admin_user.user_id)

    lessons = (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()
    assert len(lessons) == 2
    texts = {l.lesson_text for l in lessons}
    assert texts == {"Duplicate sentence", "Another sentence"}


@pytest.mark.asyncio
async def test_d8_extraction_failure_blocks_save(db, default_factory, admin_user, monkeypatch):
    # seed old d8 lessons first; mock enqueue_embedding raises -> save fails; assert the old lesson set is completely unchanged (not len==0)
    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        status="D8_CLOSURE", d8_closure="Placeholder.",
    )
    await update_capa(db, capa, {"d8_closure": "Old lesson A. Old lesson B."}, admin_user.user_id)
    old_lessons = {(l.lesson_id, l.lesson_text) for l in (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()}
    assert old_lessons

    from app.services import capa_lessons_service as svc

    async def _boom(*a, **kw):
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(svc, "enqueue_embedding", _boom)

    with pytest.raises(ValueError, match="D8 lessons extraction failed"):
        await update_capa(db, capa, {"d8_closure": "New lesson A. New lesson B."}, admin_user.user_id)

    # re-query the DB: d8_closure keeps the old value + the old d8 lesson set is identical (savepoint rollback undoes delete+rebuild)
    await db.refresh(capa)
    assert capa.d8_closure == "Old lesson A. Old lesson B."
    new_lessons = {(l.lesson_id, l.lesson_text) for l in (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()}
    assert new_lessons == old_lessons


@pytest.mark.asyncio
async def test_d8_embedding_cleanup(db, default_factory, admin_user):
    # after editing d8_closure the document_embeddings rows (entity_type='capa_lesson') of deleted sentences are cleaned up
    exists, dim = await _embedding_column_exists(db)
    if not exists:
        pytest.skip("document_embeddings.embedding vector column not available")

    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        status="D8_CLOSURE", d8_closure="Placeholder.",
    )
    await update_capa(db, capa, {"d8_closure": "Lesson that will be deleted. Lesson that is kept."}, admin_user.user_id)

    # fix the quoting of the status default in the test DB (the real DB default stored 'pending' as a quoted string)
    # so the worker can claim these events and write embeddings.
    capa_lesson_ids = [l.lesson_id for l in (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()]
    await db.execute(
        text("""
            UPDATE embedding_sync_outbox
            SET status = 'pending'
            WHERE entity_type = 'capa_lesson' AND entity_id = ANY(:ids)
        """),
        {"ids": capa_lesson_ids},
    )
    await db.flush()

    provider = _FakeProvider(dim)
    await process_batch_once(db, provider)

    old_lessons = (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()
    old_ids = [l.lesson_id for l in old_lessons]
    assert old_ids

    old_embeddings = (await db.execute(
        select(DocumentEmbedding).where(DocumentEmbedding.entity_type == "capa_lesson",
                                          DocumentEmbedding.entity_id.in_(old_ids)))).scalars().all()
    assert len(old_embeddings) == len(old_ids)

    # update to completely different sentences -> embeddings of the old lesson_id set must be cleared
    await update_capa(db, capa, {"d8_closure": "A completely different new lesson."}, admin_user.user_id)

    remaining = (await db.execute(
        select(DocumentEmbedding).where(DocumentEmbedding.entity_type == "capa_lesson",
                                          DocumentEmbedding.entity_id.in_(old_ids)))).scalars().all()
    assert len(remaining) == 0


@pytest.mark.asyncio
async def test_d8_inflight_worker_race(db, default_factory, admin_user):
    # simulate a worker that already claimed an old lesson_id job (status='processing'); after cleanup the worker finishing the job re-checks, finds no lesson row -> drops it stale
    exists, dim = await _embedding_column_exists(db)
    if not exists:
        pytest.skip("document_embeddings.embedding vector column not available")

    capa = await _make_capa(
        db, default_factory.id, admin_user.user_id,
        status="D8_CLOSURE", d8_closure="Placeholder.",
    )
    await update_capa(db, capa, {"d8_closure": "Old lesson A. Old lesson B."}, admin_user.user_id)

    old_lessons = (await db.execute(
        select(CapaLessonLearned).where(CapaLessonLearned.capa_id == capa.report_id,
                                         CapaLessonLearned.source_d_step == "d8"))).scalars().all()
    assert len(old_lessons) == 2
    old_lesson_id = old_lessons[0].lesson_id

    # simulate the worker having claimed this event
    await db.execute(
        text("""
            INSERT INTO embedding_sync_outbox
            (id, entity_type, entity_id, product_line_code, factory_id, status, next_attempt_at)
            VALUES (gen_random_uuid(), 'capa_lesson', :eid, 'DC-DC-100', :fid, 'processing', NOW())
        """),
        {"eid": old_lesson_id, "fid": default_factory.id},
    )
    await db.flush()

    # cleanup only cancels pending, never processing; but it deletes the lesson rows and embeddings
    await update_capa(db, capa, {"d8_closure": "A completely different new lesson."}, admin_user.user_id)

    # simulate the worker finishing the old event: fetch_chunks returns nothing because the lesson row is gone
    event = {"entity_type": "capa_lesson", "entity_id": old_lesson_id,
             "product_line_code": "DC-DC-100", "retry_count": 0, "max_attempts": 5}
    chunks = await fetch_chunks(db, [event])
    assert not chunks

    # driving upsert_embeddings directly (with explicit re-check) does not write the stale embedding
    provider = _FakeProvider(dim)
    chunk = {
        "entity_type": "capa_lesson",
        "entity_id": old_lesson_id,
        "node_id": None,
        "entity_field": "lesson_text",
        "chunk_text": "stale embedding text",
        "product_line_code": "DC-DC-100",
        "factory_id": default_factory.id,
        "metadata": {},
    }
    await upsert_embeddings(db, [chunk], [[0.1] * dim], provider.model_name)

    de = await db.scalar(
        select(DocumentEmbedding).where(
            DocumentEmbedding.entity_type == "capa_lesson",
            DocumentEmbedding.entity_id == old_lesson_id,
        )
    )
    assert de is None  # R9: no stale embedding