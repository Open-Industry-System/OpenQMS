"""CAPA lessons lessons extraction service (Task 13 + Task 14).

Splits d7_prevention / d8_closure text into sentences, deduplicates, classifies heuristically, upserts into capa_lessons_learned,
and enqueues an embedding outbox event for every lesson (same transaction, savepoint wrapped, fail-closed).
"""
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa_lesson import CapaLessonLearned
from app.services.embedding_outbox import enqueue_embedding


async def _extract_d8_with_cleanup(
    db: AsyncSession,
    capa,
    new_d8_closure: str,
) -> list[CapaLessonLearned]:
    """d8_closure update deletes and rebuilds the d8 lessons (savepoint + embedding cleanup + fail-closed).

    R4+R13: pass the new_d8_closure text; do not mutate capa.d8_closure first.
    Any step fails -> savepoint rollback; the old d8 lesson set stays unchanged and capa.d8_closure is not modified.
    """
    capa_id = capa.report_id
    factory_id = capa.factory_id

    try:
        async with db.begin_nested():
            # ① load the old d8 lesson_ids
            result = await db.execute(
                text("""
                    SELECT lesson_id FROM capa_lessons_learned
                    WHERE capa_id = :capa_id AND source_d_step = 'd8' AND factory_id = :factory_id
                """),
                {"capa_id": capa_id, "factory_id": factory_id},
            )
            old_ids = [row[0] for row in result.fetchall()]

            if old_ids:
                # ② cancel pending outbox events (Fix 5: real table name embedding_sync_outbox)
                await db.execute(
                    text("""
                        UPDATE embedding_sync_outbox
                        SET status = 'cancelled'
                        WHERE entity_type = 'capa_lesson' AND entity_id = ANY(:ids) AND status = 'pending'
                    """),
                    {"ids": old_ids},
                )
                # ③ delete the old embeddings
                await db.execute(
                    text("""
                        DELETE FROM document_embeddings
                        WHERE entity_type = 'capa_lesson' AND entity_id = ANY(:ids)
                    """),
                    {"ids": old_ids},
                )
                # ④ delete the old d8 lesson rows
                await db.execute(
                    text("""
                        DELETE FROM capa_lessons_learned
                        WHERE capa_id = :capa_id AND source_d_step = 'd8' AND factory_id = :factory_id
                    """),
                    {"capa_id": capa_id, "factory_id": factory_id},
                )

            # ⑤ re-extract from the new text (R13: text_override carries the new text; capa.d8_closure is not read)
            lessons = await _extract_lessons(db, capa, "d8", text_override=new_d8_closure)

            # ⑥ write LESSON_EXTRACTED audit
            db.add(AuditLog(
                table_name="capa_eightd",
                record_id=capa_id,
                action="LESSON_EXTRACTED",
                changed_fields={"source_d_step": "d8"},
                operated_by=None,
                factory_id=factory_id,
                correlation_id=uuid.uuid5(
                    uuid.NAMESPACE_URL, f"lesson_extract_d8:{capa_id}"
                ),
            ))
        return lessons
    except Exception as exc:
        # savepoint rolled back; fail-closed: block the d8_closure field mutation
        raise ValueError("D8 lessons extraction failed; cannot save closure summary, please retry") from exc


async def _extract_lessons(
    db: AsyncSession,
    capa,
    source_d_step: str,
    text_override: str | None = None,
) -> list[CapaLessonLearned]:
    """Extract lessons from the capa, upsert them and enqueue embeddings.

    text_override not None -> use it (Task 14 d8 extraction passes the new d8_closure without mutating capa fields);
    None → read capa.d7_prevention (source_d_step="d7") or capa.d8_closure (="d8").
    """
    if text_override is not None:
        raw = text_override
    elif source_d_step == "d7":
        raw = capa.d7_prevention or ""
    elif source_d_step == "d8":
        raw = capa.d8_closure or ""
    else:
        raise ValueError(f"unsupported source_d_step: {source_d_step}")

    sentences = _split_sentences(raw)
    if not sentences:
        return []

    capa_id = capa.report_id
    factory_id = capa.factory_id
    product_line_code = capa.product_line_code

    seen: dict[str, str] = {}  # normalized -> sentence
    for s in sentences:
        norm = _normalize(s)
        if not norm or norm in seen:
            continue
        seen[norm] = s

    lessons: list[CapaLessonLearned] = []
    for norm, sentence in seen.items():
        lesson_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"capa_lesson:{capa_id}:{source_d_step}:{norm}",
        )
        category = _category_for(sentence)
        tags = ["review_scope:unreviewed_supplement"] if source_d_step == "d8" else []
        values = {
            "lesson_id": lesson_id,
            "capa_id": capa_id,
            "factory_id": factory_id,
            "product_line_code": product_line_code,
            "lesson_text": sentence,
            "lesson_text_normalized": norm,
            "category": category,
            "source_d_step": source_d_step,
            "tags": tags,
        }
        stmt = pg_insert(CapaLessonLearned).values(**values).on_conflict_do_update(
            index_elements=["lesson_id"],
            set_={
                "category": category,
                "tags": tags,
                "updated_at": datetime.now(UTC),
            },
        )
        await db.execute(stmt)
        # enqueue_embedding BEFORE savepoint exit / commit(prevents outbox row loss)
        await enqueue_embedding(db, "capa_lesson", lesson_id, product_line_code, factory_id)
        lessons.append(
            CapaLessonLearned(
                lesson_id=lesson_id,
                capa_id=capa_id,
                factory_id=factory_id,
                product_line_code=product_line_code,
                lesson_text=sentence,
                lesson_text_normalized=norm,
                category=category,
                source_d_step=source_d_step,
                tags=tags,
            )
        )
    return lessons


def _split_sentences(text: str) -> list[str]:
    """Split into sentences at full stops / line breaks and drop empty sentences."""
    if not text:
        return []
    parts: list[str] = []
    for chunk in text.replace("\r\n", "\n").split("\n"):
        # full stops followed by whitespace/end (keeps decimals such as 8.12 intact),
        # plus the legacy ideographic full stop
        for s in re.split(r"\.(?=\s|$)|\u3002", chunk):
            s = s.strip()
            if s:
                parts.append(s)
    return parts


def _normalize(text: str) -> str:
    return "".join(text.lower().split())


def _category_for(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("prevent", "vorbeug", "poka-yoke", "fehlerverhütung", "poka")):
        return "prevention"
    if any(k in low for k in ("inspection", "detection", "detect", "prüfung", "prüf")):
        return "detection"
    if any(k in low for k in ("system", "procedure", "verfahren", "prozess")):
        return "systemic"
    return "process"
