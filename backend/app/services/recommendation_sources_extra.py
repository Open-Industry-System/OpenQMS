import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import distinct, func, select, text

from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.knowledge_entry import KnowledgeEntry
from app.models.mes import MESEquipmentStatus, MESScrapRecord
from app.models.product_line import ProductLine
from app.models.spc import InspectionCharacteristic, SPCAlarm
from app.models.capa import CAPAEightD
from app.models.capa_lesson import CapaLessonLearned
from app.models.supplier import SupplierSCAR
from app.services import spc_service, supplier_quality_service
from app.services.embedding_provider import EmbeddingProvider
from app.services.recommendation_types import RecommendationCandidate, RecommendationContext

logger = logging.getLogger(__name__)


class KnowledgeAuditError(Exception):
    """Raised when KNOWLEDGE_RETRIEVED audit write fails; must fail the request."""


class SPCAnomalySource:
    name = "spc_anomaly"

    def __init__(self, db, embedding_provider=None):
        self.db = db

    async def should_skip(self, context: RecommendationContext) -> str | None:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id  # R1-fix: factory_id isolation
        since = datetime.now(timezone.utc) - timedelta(days=30)
        cnt = await self.db.scalar(
            select(func.count())
            .select_from(SPCAlarm)
            .join(InspectionCharacteristic, SPCAlarm.ic_id == InspectionCharacteristic.ic_id)
            .where(
                InspectionCharacteristic.product_line == pl,
                InspectionCharacteristic.factory_id == fid,  # R1-fix
                SPCAlarm.factory_id == fid,  # R14-fix: spc_alarms carries factory_id itself; filter the main table explicitly per ADR-0003
                SPCAlarm.triggered_at >= since,
            )
        )
        return "No SPC data for this product line yet" if cnt == 0 else None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id  # R1-fix
        since = datetime.now(timezone.utc) - timedelta(days=30)
        alarms = (
            await self.db.execute(
                select(SPCAlarm)
                .join(InspectionCharacteristic, SPCAlarm.ic_id == InspectionCharacteristic.ic_id)
                .where(
                    InspectionCharacteristic.product_line == pl,
                    InspectionCharacteristic.factory_id == fid,  # R1-fix
                    SPCAlarm.factory_id == fid,  # R14-fix: filter the main table by factory_id
                    SPCAlarm.triggered_at >= since,
                )
                .order_by(SPCAlarm.triggered_at.desc())
            )
        ).scalars().all()
        cands = []
        for alarm in alarms[:10]:
            try:
                matches = await spc_service.match_fmea_for_alarm(self.db, alarm)
            except Exception:
                matches = []
            for m in (matches or []):
                cands.append(
                    RecommendationCandidate(
                        source="spc_anomaly",
                        content=f"SPC out of control: rule {alarm.rule_no} triggered, linked failure mode {m.get('failure_mode_name', '')}",
                        category=None,
                        confidence=0.5,
                        match_reason="SPC out-of-control linked failure mode",
                        metadata={
                            "spc_chart_id": str(alarm.ic_id),
                            "alarm_id": str(alarm.alarm_id),
                            "failure_mode_node_id": m.get("failure_mode_node_id"),
                            "product_line_code": pl,
                            "factory_id": str(fid),
                        },
                    )
                )
        return cands


class IQCSource:
    name = "iqc"

    def __init__(self, db, embedding_provider=None):
        self.db = db

    async def should_skip(self, context: RecommendationContext) -> str | None:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)
        cnt = await self.db.scalar(
            select(func.count())
            .select_from(IqcInspection)
            .where(
                IqcInspection.product_line_code == pl,
                IqcInspection.factory_id == fid,
                IqcInspection.defect_qty > 0,
                IqcInspection.inspection_date >= since.date(),
            )
        )
        return "No IQC defect data for this product line yet" if cnt == 0 else None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)
        inspections = (
            await self.db.execute(
                select(IqcInspection)
                .where(
                    IqcInspection.product_line_code == pl,
                    IqcInspection.factory_id == fid,
                    IqcInspection.defect_qty > 0,
                    IqcInspection.inspection_date >= since.date(),
                )
                .order_by(IqcInspection.inspection_date.desc(), IqcInspection.created_at.desc())
                .limit(10)
            )
        ).scalars().all()

        cands = []
        for insp in inspections:
            part_name = insp.part_name or insp.part_no or "Unknown part number"
            defect = insp.defect_description or "not specified"
            cands.append(
                RecommendationCandidate(
                    source="iqc",
                    content=f"Incoming defect: {part_name} defect {defect} ({insp.defect_qty} pcs)",
                    category=None,
                    confidence=0.5,
                    match_reason="IQC incoming defect record",
                    metadata={
                        "supplier_id": str(insp.supplier_id),
                        "part_no": insp.part_no,
                        "inspection_id": str(insp.inspection_id),
                        "defect_qty": insp.defect_qty,
                        "product_line_code": pl,
                        "factory_id": str(fid),
                    },
                )
            )
        return cands


class SupplierHistorySource:
    name = "supplier_history"

    def __init__(self, db, embedding_provider=None):
        self.db = db

    async def should_skip(self, context: RecommendationContext) -> str | None:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)
        supplier_ids = set()

        # path (a): IQC inspections with defects in the last 30 days for this factory + product line
        if pl and fid:
            rows = await self.db.execute(
                select(distinct(IqcInspection.supplier_id)).where(
                    IqcInspection.product_line_code == pl,
                    IqcInspection.factory_id == fid,
                    IqcInspection.defect_qty > 0,
                    IqcInspection.inspection_date >= since.date(),
                )
            )
            supplier_ids.update(rows.scalars().all())

        # path (b): SupplierSCARs linked to the current CAPA (factory scope)
        # note: context.capa_data does not carry report_id yet; this branch only takes effect once it does
        capa_report_id = context.capa_data.get("report_id")
        if capa_report_id and fid:
            scar_rows = await self.db.execute(
                select(distinct(SupplierSCAR.supplier_id)).where(
                    SupplierSCAR.capa_ref_id == capa_report_id,
                    SupplierSCAR.factory_id == fid,
                )
            )
            supplier_ids.update(scar_rows.scalars().all())

        return None if supplier_ids else "No supplier history linked to this product line"

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)

        # path (a): suppliers with defective IQC inspections in the last 30 days
        rows = await self.db.execute(
            select(distinct(IqcInspection.supplier_id))
            .where(
                IqcInspection.product_line_code == pl,
                IqcInspection.factory_id == fid,
                IqcInspection.defect_qty > 0,
                IqcInspection.inspection_date >= since.date(),
            )
        )
        supplier_ids = list(rows.scalars().all())

        # path (b): SupplierSCAR suppliers linked to the current CAPA (effective when report_id is known)
        capa_report_id = context.capa_data.get("report_id")
        if capa_report_id and fid:
            scar_rows = await self.db.execute(
                select(distinct(SupplierSCAR.supplier_id)).where(
                    SupplierSCAR.capa_ref_id == capa_report_id,
                    SupplierSCAR.factory_id == fid,
                )
            )
            supplier_ids.extend(scar_rows.scalars().all())

        # dedupe while keeping the order (IQC first, SCAR as supplement), then limit the count
        supplier_ids = list(dict.fromkeys(supplier_ids))[:5]

        cands = []
        for sid in supplier_ids:
            try:
                detail = await supplier_quality_service.get_supplier_quality_detail(
                    self.db, str(sid), factory_id=fid
                )
            except Exception as exc:
                logger.warning("SupplierHistorySource detail failed for %s: %s", sid, exc)
                continue
            supplier = detail.get("supplier")
            stats = detail.get("stats") or {}
            name = getattr(supplier, "name", None) or "unknown"
            grade = stats.get("grade") or "N/A"
            ppm = stats.get("ppm") or 0.0
            scar_count = stats.get("open_scar_count") or 0
            cands.append(
                RecommendationCandidate(
                    source="supplier_history",
                    content=f"Supplier {name} rating {grade}, PPM={ppm:.2f}, {scar_count} historical SCARs",
                    category=None,
                    confidence=0.5,
                    match_reason="Supplier quality history",
                    metadata={
                        "supplier_id": str(sid),
                        "grade": grade,
                        "ppm": ppm,
                        "scar_count": scar_count,
                        "product_line_code": pl,
                        "factory_id": str(fid),
                    },
                )
            )
        return cands


class MESSource:
    name = "mes"

    def __init__(self, db, embedding_provider=None):
        self.db = db

    async def should_skip(self, context: RecommendationContext) -> str | None:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)

        scrap_cnt = await self.db.scalar(
            select(func.count())
            .select_from(MESScrapRecord)
            .where(
                MESScrapRecord.product_line_code == pl,
                MESScrapRecord.factory_id == fid,
                MESScrapRecord.recorded_at >= since,
            )
        )
        equipment_cnt = await self.db.scalar(
            select(func.count())
            .select_from(MESEquipmentStatus)
            .where(
                MESEquipmentStatus.product_line_code == pl,
                MESEquipmentStatus.factory_id == fid,
                MESEquipmentStatus.downtime_reason.is_not(None),
                MESEquipmentStatus.recorded_at >= since,
            )
        )
        return "No MES data for this product line yet" if scrap_cnt == 0 and equipment_cnt == 0 else None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        pl = context.capa_data.get("product_line_code")
        fid = context.factory_id
        since = datetime.now(timezone.utc) - timedelta(days=30)

        scrap_records = (
            await self.db.execute(
                select(MESScrapRecord)
                .where(
                    MESScrapRecord.product_line_code == pl,
                    MESScrapRecord.factory_id == fid,
                    MESScrapRecord.recorded_at >= since,
                )
                .order_by(MESScrapRecord.recorded_at.desc())
                .limit(5)
            )
        ).scalars().all()

        equipment_records = (
            await self.db.execute(
                select(MESEquipmentStatus)
                .where(
                    MESEquipmentStatus.product_line_code == pl,
                    MESEquipmentStatus.factory_id == fid,
                    MESEquipmentStatus.downtime_reason.is_not(None),
                    MESEquipmentStatus.recorded_at >= since,
                )
                .order_by(MESEquipmentStatus.recorded_at.desc())
                .limit(5)
            )
        ).scalars().all()

        cands = []
        for record in scrap_records:
            cands.append(
                RecommendationCandidate(
                    source="mes",
                    content=f"MES scrap: {record.defect_type} ({record.defect_qty} pcs)",
                    category=None,
                    confidence=0.5,
                    match_reason="MES scrap record",
                    metadata={
                        "scrap_record_id": str(record.scrap_id),
                        "defect_type": record.defect_type,
                        "defect_qty": record.defect_qty,
                        "product_line_code": pl,
                        "factory_id": str(fid),
                    },
                )
            )

        for record in equipment_records:
            equipment_label = record.equipment_name or record.equipment_code
            cands.append(
                RecommendationCandidate(
                    source="mes",
                    content=f"Equipment downtime: {equipment_label} {record.downtime_reason}",
                    category=None,
                    confidence=0.5,
                    match_reason="MES equipment downtime record",
                    metadata={
                        "equipment_id": str(record.record_id),
                        "equipment_code": record.equipment_code,
                        "downtime_reason": record.downtime_reason,
                        "product_line_code": pl,
                        "factory_id": str(fid),
                    },
                )
            )

        return cands


class SameTypeProductKBSource:
    """Same-type product KB recall: FMEA semantic search within the same factory and product_type_code across product lines."""

    name = "same_type_product_kb"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def _resolve_product_type_code(self, context: RecommendationContext) -> str | None:
        pl_code = context.capa_data.get("product_line_code")
        fid = context.factory_id
        if not pl_code or not fid:
            return None
        result = await self.db.execute(
            select(ProductLine.product_type_code).where(
                ProductLine.code == pl_code,
                ProductLine.factory_id == fid,
            )
        )
        return result.scalar_one_or_none()

    async def should_skip(self, context: RecommendationContext) -> str | None:
        pt = await self._resolve_product_type_code(context)
        if not pt:
            return "No same-type product KB"
        return None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []

        # consistent with SemanticSearchSource: return empty when there are no authorized product lines
        if context.user_product_lines == []:
            return []

        fid = context.factory_id
        if not fid:
            return []

        pl_code = context.capa_data.get("product_line_code")
        if not pl_code:
            return []

        pt = await self._resolve_product_type_code(context)
        if not pt:
            return []

        # build the query text (D4 uses d2_description, D5 prefers d4_root_cause)
        if context.stage == "d4":
            query_text = context.capa_data.get("d2_description", "")
        else:
            query_text = context.capa_data.get("d4_root_cause", "")
            if not query_text:
                query_text = context.capa_data.get("d2_description", "")

        if not query_text or not query_text.strip():
            return []

        query_vector = await self.embedding.embed([query_text])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        user_pls = context.user_product_lines

        params: dict[str, Any] = {
            "query_vector": vec_str,
            "product_type_code": pt,
            "current_pl": pl_code,
            "factory_id": fid,
            "limit": 20,
        }
        pl_filter = ""
        if user_pls is not None:
            pl_filter = "AND de.product_line_code = ANY(:product_line_codes)"
            params["product_line_codes"] = user_pls

        # R16-fix: scope by factory_id and filter both document_embeddings and product_lines
        # to prevent cross-factory reads of the same product_type.
        stmt = text(f"""
            SELECT de.entity_id AS fmea_id, de.node_id,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   de.product_line_code
            FROM document_embeddings de
            JOIN product_lines pl ON de.product_line_code = pl.code
            WHERE pl.product_type_code = :product_type_code
              AND de.product_line_code != :current_pl
              AND de.entity_type = 'fmea_node'
              AND (de.metadata->>'node_type' = 'FailureCause'
                   OR de.metadata->>'node_type' = 'FailureMode')
              AND de.factory_id = :factory_id
              AND pl.factory_id = :factory_id
              {pl_filter}
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
        """)

        rows = await self.db.execute(stmt, params)
        raw_matches = rows.fetchall()

        # key fix: the fmea_docs preloaded by the D4/D5 APIs only contain the current PL, so cross-PL recalls
        # cannot backtrack the graph via context.fmea_docs. Load the FMEA documents of the current factory
        # directly by fmea_id from the DB and build our own doc_map.
        fmea_ids = {str(row.fmea_id) for row in raw_matches}
        docs = (await self.db.execute(
            select(FMEADocument).where(
                FMEADocument.fmea_id.in_(fmea_ids),
                FMEADocument.factory_id == fid,
            )
        )).scalars().all()
        doc_map = {
            str(f.fmea_id): {
                "fmea_id": f.fmea_id,
                "document_no": f.document_no,
                "graph_data": f.graph_data,
                "product_line_code": f.product_line_code,
            }
            for f in docs
        }

        candidates: list[RecommendationCandidate] = []
        for row in raw_matches:
            fmea_id = str(row.fmea_id)
            node_id = row.node_id
            similarity = float(row.similarity)

            doc = doc_map.get(fmea_id)
            if not doc or not node_id:
                continue

            graph = doc["graph_data"]
            node_map = {n["id"]: n for n in graph.get("nodes", [])}
            node = node_map.get(node_id)
            if not node:
                continue

            node_type = node.get("type")
            edges = graph.get("edges", [])

            # D4: recall FailureCause or FailureMode
            if context.stage == "d4":
                if node_type == "FailureCause":
                    fm_id = None
                    fm_name = None
                    for e in edges:
                        if e["source"] == node_id and e["type"] == "CAUSE_OF":
                            parent = node_map.get(e["target"])
                            if parent and parent.get("type") == "FailureMode":
                                fm_id = parent["id"]
                                fm_name = parent.get("name")
                                break
                    candidates.append(RecommendationCandidate(
                        source="same_type_product_kb",
                        content=node.get("name", ""),
                        category=None,
                        confidence=similarity * 0.7,
                        match_reason="Same-type product KB related failure cause",
                        metadata={
                            "failure_cause_node_id": node_id,
                            "failure_cause_desc": node.get("description"),
                            "failure_mode_node_id": fm_id,
                            "failure_mode_name": fm_name,
                            "fmea_id": fmea_id,
                            "fmea_document_no": doc.get("document_no"),
                            "product_line_code": doc.get("product_line_code"),
                            "product_type_code": pt,
                            "factory_id": str(fid),
                        },
                    ))
                elif node_type == "FailureMode":
                    candidates.append(RecommendationCandidate(
                        source="same_type_product_kb",
                        content=node.get("name", ""),
                        category=None,
                        confidence=similarity * 0.5,
                        match_reason="Same-type product KB related failure mode",
                        metadata={
                            "failure_mode_node_id": node_id,
                            "failure_mode_name": node.get("name"),
                            "fmea_id": fmea_id,
                            "fmea_document_no": doc.get("document_no"),
                            "product_line_code": doc.get("product_line_code"),
                            "product_type_code": pt,
                            "factory_id": str(fid),
                        },
                    ))

            # D5: only recall FailureCauses (handed to FMEAControlExpander afterwards)
            elif context.stage == "d5" and node_type == "FailureCause":
                fm_id = None
                fm_name = None
                for e in edges:
                    if e["source"] == node_id and e["type"] == "CAUSE_OF":
                        parent = node_map.get(e["target"])
                        if parent and parent.get("type") == "FailureMode":
                            fm_id = parent["id"]
                            fm_name = parent.get("name")
                            break
                candidates.append(RecommendationCandidate(
                    source="same_type_product_kb",
                    content=node.get("name", ""),
                    category=None,
                    confidence=similarity * 0.8,
                    match_reason="Same-type product KB related failure cause",
                    metadata={
                        "failure_cause_node_id": node_id,
                        "failure_cause_desc": node.get("description"),
                        "failure_mode_node_id": fm_id,
                        "failure_mode_name": fm_name,
                        "fmea_id": fmea_id,
                        "fmea_document_no": doc.get("document_no"),
                        "product_line_code": doc.get("product_line_code"),
                        "product_type_code": pt,
                        "factory_id": str(fid),
                    },
                ))

        return candidates


class LessonsLearnedSource:
    """Lessons learned semantic recall: searches capa_lessons_learned by factory + product line permissions."""

    name = "lessons_learned"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def should_skip(self, context: RecommendationContext) -> str | None:
        if self.embedding is None:
            return "No embedding"
        fid = context.factory_id
        if not fid:
            return "No lessons learned data"
        # R16-fix: filter factory_id on all three tables, but should_skip only needs to count the lesson table (NOT NULL factory_id)
        cnt = await self.db.scalar(
            select(func.count())
            .select_from(CapaLessonLearned)
            .where(CapaLessonLearned.factory_id == fid)
        )
        return "No lessons learned data" if cnt == 0 else None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []

        if context.user_product_lines == []:
            return []

        fid = context.factory_id
        if not fid:
            return []

        # build the query text: D4 uses d2_description; D5 prefers d4_root_cause,fallback d2_description
        if context.stage == "d4":
            query_text = context.capa_data.get("d2_description", "")
        else:
            query_text = context.capa_data.get("d4_root_cause", "")
            if not query_text:
                query_text = context.capa_data.get("d2_description", "")

        if not query_text or not query_text.strip():
            return []

        query_vector = await self.embedding.embed([query_text])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        user_pls = context.user_product_lines

        params: dict[str, Any] = {
            "query_vector": vec_str,
            "factory_id": fid,
            "limit": 20,
        }
        pl_filter = ""
        if user_pls is not None:
            pl_filter = "AND de.product_line_code = ANY(:product_line_codes)"
            params["product_line_codes"] = user_pls

        # R15-fix: JOIN capa_eightd to get source_capa_document_no (the lesson table has no document_no)
        # R16-fix: factory_id filter on all three tables (de + lesson + capa) to prevent orphan/cross-factory reads
        stmt = text(f"""
            SELECT de.entity_id AS lesson_id, de.chunk_text,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   lesson.lesson_text, lesson.category, lesson.capa_id, lesson.product_line_code,
                   lesson.source_d_step,
                   capa.document_no AS source_capa_document_no
            FROM document_embeddings de
            JOIN capa_lessons_learned lesson ON de.entity_id = lesson.lesson_id
            JOIN capa_eightd capa ON lesson.capa_id = capa.report_id AND capa.factory_id = lesson.factory_id
            WHERE de.entity_type = 'capa_lesson'
              AND de.entity_field = 'lesson_text'
              AND lesson.lesson_id IS NOT NULL
              AND de.factory_id = :factory_id
              AND lesson.factory_id = :factory_id
              AND capa.factory_id = :factory_id
              {pl_filter}
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
        """)

        rows = await self.db.execute(stmt, params)
        candidates: list[RecommendationCandidate] = []
        for row in rows.fetchall():
            lesson_text = row.lesson_text or row.chunk_text or ""
            category = row.category
            source_capa_id = row.capa_id
            source_capa_document_no = row.source_capa_document_no
            lesson_id = row.lesson_id
            similarity = float(row.similarity)
            confidence = min(similarity * 0.8, 0.8)
            unreviewed = row.source_d_step == "d8"
            prefix = "Unreviewed supplement (must not be used as reviewed root cause or verified effect): " if unreviewed else ""

            candidates.append(
                RecommendationCandidate(
                    source="lessons_learned",
                    content=f"{prefix}Lesson learned: {lesson_text} (from {source_capa_document_no}, category {category})",
                    category=None,
                    confidence=confidence,
                    match_reason="Similar lessons learned hit",
                    metadata={
                        "source_capa_id": str(source_capa_id),
                        "source_capa_document_no": source_capa_document_no,
                        "lesson_id": str(lesson_id),
                        "source_d_step": row.source_d_step,
                        **({"review_scope": "unreviewed_supplement"} if unreviewed else {}),
                        "category": category,
                        "product_line_code": row.product_line_code,
                        "factory_id": str(fid),
                    },
                )
            )
        return candidates


class KnowledgeEntrySource:
    """Knowledge entry semantic recall: factory + current product line + ready embedding; hits write KNOWLEDGE_RETRIEVED."""

    name = "knowledge_entry"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def should_skip(self, context: RecommendationContext) -> str | None:
        if self.embedding is None:
            return "No embedding"
        fid = context.factory_id
        if not fid:
            return "No knowledge base data"
        if context.user_product_lines == []:
            return "No product line permission"
        pl = context.capa_data.get("product_line_code")
        if not pl:
            return "No knowledge base data"
        cnt = await self.db.scalar(
            select(func.count())
            .select_from(KnowledgeEntry)
            .where(
                KnowledgeEntry.factory_id == fid,
                KnowledgeEntry.product_line_code == pl,
                KnowledgeEntry.status == "active",
                KnowledgeEntry.embedding_status == "ready",
            )
        )
        return "No ready knowledge base entries" if cnt == 0 else None

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []
        if context.user_product_lines == []:
            return []
        fid = context.factory_id
        if not fid:
            return []

        pl = context.capa_data.get("product_line_code")
        if not pl:
            return []
        user_pls = context.user_product_lines
        if user_pls is not None and pl not in user_pls:
            return []

        if context.stage == "d4":
            query_text = context.capa_data.get("d2_description", "")
        else:
            query_text = context.capa_data.get("d4_root_cause", "")
            if not query_text:
                query_text = context.capa_data.get("d2_description", "")
        if not query_text or not str(query_text).strip():
            return []

        query_vector = await self.embedding.embed([query_text])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        params: dict[str, Any] = {
            "query_vector": vec_str,
            "factory_id": fid,
            "pl": pl,
            "limit": 20,
        }

        # Mirror LessonsLearnedSource: de + entry factory_id; current CAPA PL only.
        stmt = text(
            """
            SELECT de.id AS embedding_id,
                   de.entity_id AS entry_id,
                   de.chunk_text,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   entry.document_no,
                   entry.source_id,
                   entry.source_type,
                   entry.fields,
                   entry.embedding_text,
                   entry.product_line_code
            FROM document_embeddings de
            JOIN knowledge_entries entry ON de.entity_id = entry.entry_id
            WHERE de.entity_type = 'knowledge_entry'
              AND de.factory_id = :factory_id
              AND entry.factory_id = :factory_id
              AND entry.product_line_code = :pl
              AND entry.status = 'active'
              AND entry.embedding_status = 'ready'
              AND de.product_line_code = :pl
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
            """
        )

        rows = await self.db.execute(stmt, params)
        candidates: list[RecommendationCandidate] = []
        entry_ids: list[str] = []
        for row in rows.fetchall():
            fields = row.fields or {}
            summary = fields.get("lesson_summary") if isinstance(fields, dict) else None
            content = (summary or row.embedding_text or row.chunk_text or "")[:500]
            unreviewed = row.source_type == "capa" and "closure" in fields
            if unreviewed:
                content = f"Unreviewed supplement (closure was not part of the review and must not be used as reviewed root cause or verified effect): {content}"[:500]
            similarity = float(row.similarity)
            confidence = min(similarity * 0.8, 0.8)
            entry_id_str = str(row.entry_id)
            entry_ids.append(entry_id_str)
            candidates.append(
                RecommendationCandidate(
                    source="knowledge_entry",
                    content=content,
                    category=None,
                    confidence=confidence,
                    match_reason="Similar knowledge entry hit",
                    metadata={
                        "entry_id": entry_id_str,
                        **({"closure_review_scope": "unreviewed_supplement"} if unreviewed else {}),
                        "document_no": row.document_no,
                        "capa_id": str(row.source_id),
                        "embedding_id": str(row.embedding_id),
                        "product_line_code": row.product_line_code,
                        "factory_id": str(fid),
                    },
                )
            )

        if candidates:
            report_id_raw = context.capa_data.get("report_id")
            if not report_id_raw:
                raise KnowledgeAuditError("capa_data.report_id required for KNOWLEDGE_RETRIEVED")
            try:
                record_id = uuid.UUID(str(report_id_raw))
            except (TypeError, ValueError) as e:
                raise KnowledgeAuditError(f"invalid capa_data.report_id: {report_id_raw}") from e
            try:
                self.db.add(
                    AuditLog(
                        table_name="capa_eightd",
                        record_id=record_id,
                        action="KNOWLEDGE_RETRIEVED",
                        factory_id=fid,
                        operated_by=None,
                        changed_fields={
                            "entry_ids": entry_ids,
                            "product_line_code": pl,
                            "hit_count": len(candidates),
                            "stage": 5,
                        },
                    )
                )
            except Exception as e:
                raise KnowledgeAuditError(f"KNOWLEDGE_RETRIEVED audit failed: {e}") from e

        return candidates
