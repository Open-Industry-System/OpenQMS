"""US-E2E-01.8: CAPA knowledge sink on D8 close (fail-closed)."""
from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaD7NodeAction, CapaRootCauseVerification
from app.models.capa_d3 import CapaD3ImpactReport, CapaD3ImportRun
from app.models.knowledge_entry import KnowledgeEntry
from app.models.supplier_risk import SupplierRiskAlert
from app.services.agent import provider_adapter
from app.services.agent.provider_adapter import ProviderNotConfiguredError
from app.services.embedding_outbox import delete_embeddings_for_entity, enqueue_embedding

logger = logging.getLogger(__name__)

_FIELD_MAX_CHARS = 2000

_LLM_RESPONSE_SCHEMA = {
    "type": "object",
    "required": ["lesson_summary", "tags"],
    "properties": {
        "lesson_summary": {"type": "string", "minLength": 1},
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 8,
        },
    },
}


class KnowledgeSinkBlockedError(Exception):
    """LLM unavailable — fail closed with outcome=blocked."""

    def __init__(self, message: str = "知识库沉淀需要 LLM，当前未配置", *, reason: str = "llm_unavailable"):
        super().__init__(message)
        self.reason = reason
        self.message = message


class KnowledgeSinkFailedError(Exception):
    """LLM call/schema/validation failed — fail closed with outcome=failed."""

    def __init__(self, message: str, *, reason: str = "llm_failed"):
        super().__init__(message)
        self.reason = reason
        self.message = message


def _clip(value: str | None, max_chars: int = _FIELD_MAX_CHARS) -> str:
    text_v = value or ""
    if len(text_v) <= max_chars:
        return text_v
    return text_v[: max_chars - 1] + "…"


async def _assemble_d3(db: AsyncSession, capa: CAPAEightD) -> str:
    base = capa.d3_interim or ""
    # Optional D3 impact summary. On DB error, rollback + fail-closed so the
    # session is not reused in a broken state (and sink does not silently drop
    # linkage context that callers assume was assembled).
    try:
        run = await db.scalar(
            select(CapaD3ImportRun)
            .where(
                CapaD3ImportRun.capa_id == capa.report_id,
                CapaD3ImportRun.factory_id == capa.factory_id,
                CapaD3ImportRun.is_current == True,  # noqa: E712
            )
            .limit(1)
        )
        if run is None:
            return base
        report = await db.scalar(
            select(CapaD3ImpactReport)
            .where(
                CapaD3ImpactReport.run_id == run.run_id,
                CapaD3ImpactReport.factory_id == capa.factory_id,
                CapaD3ImpactReport.is_current == True,  # noqa: E712
                CapaD3ImpactReport.status == "done",
            )
            .limit(1)
        )
        if report is None:
            return base
        parts: list[str] = []
        if report.risk_level:
            parts.append(f"风险等级={report.risk_level}")
        if report.risk_explanation:
            parts.append(report.risk_explanation.strip())
        if report.batches:
            parts.append(f"批次={report.batches}")
        if not parts:
            return base
        scope = "；".join(parts)
        if base:
            return f"{base}\n受影响范围：{scope}"
        return f"受影响范围：{scope}"
    except Exception as e:
        logger.exception("D3 impact summary load failed")
        try:
            await db.rollback()
        except Exception:
            logger.exception("rollback after D3 assemble failure also failed")
        raise KnowledgeSinkFailedError(
            f"D3 影响范围装载失败: {e}", reason="db_error"
        ) from e


async def _assemble_d4(db: AsyncSession, capa: CAPAEightD) -> str:
    current = (capa.d4_root_cause or "").strip()
    if not current:
        return ""
    verif = (await db.execute(
        select(CapaRootCauseVerification.method,CapaRootCauseVerification.verified_at)
        .where(
            CapaRootCauseVerification.capa_id == capa.report_id,
            CapaRootCauseVerification.factory_id == capa.factory_id,
            CapaRootCauseVerification.conclusion == "passed",
            CapaRootCauseVerification.root_cause_text == current,
        )
        .order_by(
            CapaRootCauseVerification.verified_at.desc().nulls_last(),
            CapaRootCauseVerification.created_at.desc(),
        )
        .limit(1)
    )).one_or_none()
    if verif is None:
        return current
    bits = [current]
    if verif.method:
        bits.append(f"method={verif.method}")
    if verif.verified_at is not None:
        bits.append(f"verified_at={verif.verified_at.isoformat()}")
    return " | ".join(bits)


async def _assemble_d7(db: AsyncSession, capa: CAPAEightD) -> str:
    rows = (
        await db.execute(
            select(CapaD7NodeAction).where(
                CapaD7NodeAction.capa_id == capa.report_id,
                CapaD7NodeAction.factory_id == capa.factory_id,
                CapaD7NodeAction.action.in_(("confirmed", "auto_filled")),
            )
        )
    ).scalars().all()
    if not rows:
        return capa.d7_prevention or ""
    lines: list[str] = []
    for r in rows:
        parts = [
            f"fm={r.failure_mode_node_id}",
            f"action={r.action}",
        ]
        if r.fmea_id is not None:
            parts.append(f"fmea_id={r.fmea_id}")
        prev = r.prevention_control_name_after or r.prevention_control_name_before
        if prev:
            parts.append(f"prevention={prev}")
        if r.reason:
            parts.append(f"reason={r.reason}")
        lines.append("; ".join(parts))
    return "\n".join(lines)


async def _assemble_linkage(db: AsyncSession, capa: CAPAEightD) -> dict:
    fmea_ids: list[str] = []
    seen: set[str] = set()

    def _add(fid):
        if fid is None:
            return
        s = str(fid)
        if s not in seen:
            seen.add(s)
            fmea_ids.append(s)

    # Header link (never fails the outer transaction)
    _add(capa.fmea_ref_id)

    # Optional collectors use nested savepoints so a query failure cannot abort
    # the outer sink transaction.
    try:
        async with db.begin_nested():
            verifs = (
                await db.execute(
                    select(CapaRootCauseVerification.source_ref).where(
                        CapaRootCauseVerification.capa_id == capa.report_id,
                        CapaRootCauseVerification.factory_id == capa.factory_id,
                    )
                )
            ).scalars().all()
            for v in verifs:
                ref = v or {}
                if isinstance(ref, dict) and ref.get("fmea_id"):
                    _add(ref["fmea_id"])
    except Exception:
        logger.exception("D4 source_ref fmea collection failed")

    try:
        async with db.begin_nested():
            d7_rows = (
                await db.execute(
                    select(CapaD7NodeAction.fmea_id).where(
                        CapaD7NodeAction.capa_id == capa.report_id,
                        CapaD7NodeAction.factory_id == capa.factory_id,
                        CapaD7NodeAction.fmea_id.is_not(None),
                    )
                )
            ).scalars().all()
            for fid in d7_rows:
                _add(fid)
    except Exception:
        logger.exception("D7 fmea_id collection failed")

    scar_id = str(capa.scar_ref_id) if capa.scar_ref_id else None

    alert_ids: list[str] = []
    try:
        async with db.begin_nested():
            alerts = (
                await db.execute(
                    select(SupplierRiskAlert.alert_id).where(
                        SupplierRiskAlert.linked_capa_id == capa.report_id,
                        SupplierRiskAlert.factory_id == capa.factory_id,
                    )
                )
            ).scalars().all()
            alert_ids = [str(a) for a in alerts]
    except Exception:
        logger.exception("SupplierRiskAlert collection failed")

    return {
        "fmea_ids": fmea_ids,
        "scar_id": scar_id,
        "supplier_risk_alert_ids": alert_ids,
    }


async def _assemble_deterministic_fields(db: AsyncSession, capa: CAPAEightD) -> dict:
    from app.services.capa_d4_material import require_legacy_root_only
    await require_legacy_root_only(db, capa.report_id)
    d3 = await _assemble_d3(db, capa)
    d4 = await _assemble_d4(db, capa)
    d7 = await _assemble_d7(db, capa)
    linkage = await _assemble_linkage(db, capa)
    return {
        "d2": _clip(capa.d2_description or ""),
        "d3": _clip(d3),
        "d4_root_cause": _clip(d4),
        "d5": _clip(capa.d5_correction or ""),
        "d7_node_action": _clip(d7),
        "linkage": linkage,
        "closure": _clip(capa.d8_closure or ""),
        "closure_review_scope": "unreviewed_supplement",
    }


def _build_embedding_text(
    document_no: str,
    title: str,
    severity: str | None,
    fields: dict,
) -> str:
    tags = fields.get("tags") or []
    tag_str = ", ".join(str(t) for t in tags)
    summary_prefix = "未审核补充（closure 未纳入审核，不得作为已审根因或已验证效果）: " if fields.get("closure") else ""
    return (
        f"[{document_no}] {title}\n"
        f"严重度: {severity or ''}\n"
        f"D2: {fields.get('d2', '')}\n"
        f"D3: {fields.get('d3', '')}\n"
        f"D4: {fields.get('d4_root_cause', '')}\n"
        f"D5: {fields.get('d5', '')}\n"
        f"D7: {fields.get('d7_node_action', '')}\n"
        f"关闭（未审核补充）: {fields.get('closure', '')}\n"
        f"摘要: {summary_prefix}{fields.get('lesson_summary', '')}\n"
        f"标签: {tag_str}"
    )


def _build_prompt(capa: CAPAEightD, fields: dict) -> str:
    blocks = (
        f"document_no: {capa.document_no}\n"
        f"title: {capa.title}\n"
        f"severity: {capa.severity or ''}\n"
        f"product_line_code: {capa.product_line_code}\n"
        f"D2: {fields['d2']}\n"
        f"D3: {fields['d3']}\n"
        f"D4: {fields['d4_root_cause']}\n"
        f"D5: {fields['d5']}\n"
        f"D7: {fields['d7_node_action']}\n"
        f"linkage: {fields['linkage']}\n"
        f"closure_review_scope: {fields['closure_review_scope']}\n"
        f"closure（未审核补充）: {fields['closure']}\n"
    )
    return (
        "你是质量知识库编辑。根据以下 8D 确定性字段，生成 JSON："
        '{"lesson_summary": string(非空), "tags": string[3..8]}。'
        "lesson_summary 用中文总结可复用的经验教训；tags 为短标签。"
        "closure 是未审核补充，未纳入本次审核，不得解释为已审根因或已验证效果；"
        "若摘要引用 closure，必须保留其未审核补充身份，不得覆盖 D4/D5/D6/D7 正式材料。"
        "只输出 JSON，不要 markdown。\n\n"
        f"{blocks}"
    )



def _normalize_tags(tags) -> list[str]:
    """Coerce LLM tags to 3–8 non-empty unique strings.

    Fail-closed only when zero usable tags remain after strip/dedupe.
    Short lists are padded with stable defaults so small models (e.g. 2 tags)
    do not block D8 close; long lists are truncated to 8.
    """
    if not isinstance(tags, list):
        raise KnowledgeSinkFailedError(
            f"tags 须为长度 3–8 的字符串列表，实际={tags!r}", reason="llm_failed"
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for t in tags:
        if not isinstance(t, str):
            continue
        s = t.strip()
        if not s or s in seen:
            continue
        seen.add(s)
        cleaned.append(s)
    if not cleaned:
        raise KnowledgeSinkFailedError(
            f"tags 须为长度 3–8 的字符串列表，实际={tags!r}", reason="llm_failed"
        )
    defaults = ["8D经验", "质量改进", "预防措施", "根因分析", "过程控制"]
    for d in defaults:
        if len(cleaned) >= 3:
            break
        if d not in seen:
            cleaned.append(d)
            seen.add(d)
    # Still short (pathological defaults collision) — pad with numbered fillers
    i = 1
    while len(cleaned) < 3:
        filler = f"标签{i}"
        if filler not in seen:
            cleaned.append(filler)
            seen.add(filler)
        i += 1
    return cleaned[:8]


async def sink_capa_on_close(
    db: AsyncSession,
    capa: CAPAEightD,
    user_id: uuid.UUID,
    *,
    manual: bool = False,
    use_approved_record: bool = False,
) -> KnowledgeEntry:
    """Fail-closed knowledge sink. Does not commit and does not mutate capa.status."""
    from types import SimpleNamespace
    from app.core.permissions import PermissionLevel
    from app.services.capa_d4_material import legacy_capa_read_binding
    from app.services.capa_r6_local_closure import require_ordinary_full_material

    actor = SimpleNamespace(user_id=user_id)
    report_id = capa.report_id
    initial_binding = await legacy_capa_read_binding(db, actor, report_id,
        required_level=PermissionLevel.EDIT)
    await require_ordinary_full_material(db, report_id)

    async def fence(*, lock=False):
        if lock:
            await db.execute(select(CAPAEightD.report_id).where(
                CAPAEightD.report_id == report_id).with_for_update())
        current = await legacy_capa_read_binding(db, actor, report_id,
            required_level=PermissionLevel.EDIT)
        if current != initial_binding:
            raise PermissionError("D4_MATERIAL_CHANGED: continue manual D5")
        await require_ordinary_full_material(db, report_id)

    fields = await _assemble_deterministic_fields(db, capa)
    if use_approved_record:
        summary = fields["closure"]
        tags = [value for value in (capa.part_no, "8D", "人工审批") if value]
        llm_status = "skipped"
    else:
        try:
            pc = await provider_adapter.build_client(db)
        except ProviderNotConfiguredError as e:
            raise KnowledgeSinkBlockedError(
                "知识库沉淀需要 LLM，当前未配置", reason="llm_unavailable"
            ) from e
        if pc is None:
            raise KnowledgeSinkBlockedError(
                "知识库沉淀需要 LLM，当前未配置", reason="llm_unavailable"
            )
        prompt = _build_prompt(capa, fields)
        await fence()
        try:
            raw = await provider_adapter.with_delivery_guard(fence,
                lambda: provider_adapter.complete_json(pc, prompt, _LLM_RESPONSE_SCHEMA))
        except PermissionError:
            raise
        except Exception as e:
            raise KnowledgeSinkFailedError(f"LLM 调用失败: {e}", reason="llm_failed") from e

        if not isinstance(raw, dict):
            raise KnowledgeSinkFailedError("LLM 返回非对象", reason="llm_failed")
        summary = raw.get("lesson_summary")
        tags = _normalize_tags(raw.get("tags"))
        llm_status = "done"
    await fence(lock=True)
    if not isinstance(summary, str) or not summary.strip():
        raise KnowledgeSinkFailedError("知识库结案摘要为空或非法", reason="invalid_summary")

    fields["lesson_summary"] = summary.strip()
    fields["tags"] = tags

    # 4. Assemble entry identity + embedding_text / content_hash
    entry_id = uuid.uuid5(uuid.NAMESPACE_URL, f"knowledge:capa:{capa.report_id}")
    embedding_text = _build_embedding_text(
        capa.document_no, capa.title, capa.severity, fields
    )
    content_hash = hashlib.sha256(embedding_text.encode()).hexdigest()
    now = datetime.now(UTC)

    # 5. Serialize persistence for this source until the caller commits or
    # rolls back. Concurrent first inserts can conflict on either the PK or
    # the source unique index; ON CONFLICT only arbitrates one of them.
    # Acquire after the LLM call so unrelated sources and summary generation
    # remain concurrent. The deterministic UUID also namespaces the lock.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(entry_id.bytes[:8], "big", signed=True)},
    )
    # Atomic upsert ON CONFLICT (entry_id PK). Do NOT overwrite status.
    upsert_stmt = (
        pg_insert(KnowledgeEntry)
        .values(
            entry_id=entry_id,
            source_type="capa",
            source_id=capa.report_id,
            factory_id=capa.factory_id,
            product_line_code=capa.product_line_code,
            document_no=capa.document_no,
            title=capa.title,
            severity=capa.severity,
            fields=fields,
            status="active",
            llm_status=llm_status,
            embedding_text=embedding_text,
            content_hash=content_hash,
            embedding_status="pending",
            embedding_id=None,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=["entry_id"],
            set_={
                "factory_id": capa.factory_id,
                "product_line_code": capa.product_line_code,
                "document_no": capa.document_no,
                "title": capa.title,
                "severity": capa.severity,
                "fields": fields,
                "llm_status": llm_status,
                "embedding_text": embedding_text,
                "content_hash": content_hash,
                "embedding_status": "pending",
                "embedding_id": None,
                "updated_at": now,
                # status intentionally omitted — leave active / do not flip
            },
        )
        .returning(KnowledgeEntry.entry_id)
    )
    result = await db.execute(upsert_stmt)
    returned_entry_id = result.scalar_one()
    # Refresh only the knowledge entry (do NOT expire_all — that would
    # invalidate `capa` and trigger async lazy-load MissingGreenlet).
    entry = await db.get(
        KnowledgeEntry, returned_entry_id, populate_existing=True
    )
    if entry is None:
        # Fallback natural-key load if get misses (e.g. identity-map race)
        entry = await db.scalar(
            select(KnowledgeEntry)
            .where(
                KnowledgeEntry.source_type == "capa",
                KnowledgeEntry.source_id == capa.report_id,
            )
            .execution_options(populate_existing=True)
        )
    if entry is None:
        raise KnowledgeSinkFailedError(
            "知识库 upsert 后无法读取条目", reason="db_error"
        )
    await db.flush()

    # Cancel pending outbox; leave processing for content_hash stale-drop
    await db.execute(
        text(
            """
            UPDATE embedding_sync_outbox
            SET status = 'cancelled'
            WHERE entity_type = 'knowledge_entry'
              AND entity_id = :id
              AND status = 'pending'
            """
        ),
        {"id": entry.entry_id},
    )
    await delete_embeddings_for_entity(db, "knowledge_entry", entry.entry_id)

    # 6. Enqueue with content_hash (must be before commit)
    await enqueue_embedding(
        db,
        "knowledge_entry",
        entry.entry_id,
        capa.product_line_code,
        capa.factory_id,
        content_hash=content_hash,
    )

    # 7. Audit KNOWLEDGE_SUNK — UUID fields as str
    db.add(
        AuditLog(
            table_name="capa_eightd",
            record_id=capa.report_id,
            action="KNOWLEDGE_SUNK",
            changed_fields={
                "entry_id": str(entry.entry_id),
                "product_line_code": capa.product_line_code,
                "document_no": capa.document_no,
                "content_hash": content_hash,
                "manual": manual,
                "embedding_status": "pending",
            },
            operated_by=user_id,
            factory_id=capa.factory_id,
        )
    )

    await fence()
    return entry
