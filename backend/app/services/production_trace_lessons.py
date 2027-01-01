"""Match only published knowledge to positive, scoped process observations."""
from sqlalchemy import or_, select, text

from app.models.capa import CAPAEightD
from app.models.knowledge_entry import KnowledgeEntry
from app.schemas.production_trace import ProductionTrace, TraceLesson
from app.services.capa_d4_material import ordinary_capa_predicate
from app.services.capa_outcome_review import read_outcome_review
from app.services.capa_r6_local_closure import require_ordinary_full_material
from app.services.capa_review_guard import REVIEWED_STATES, OutcomeReviewConflict, OutcomeReviewLimit


async def _match_lessons(db, scope, trace: ProductionTrace):
    """Called after live knowledge + CAPA admission, never from caller-supplied facts."""
    for group in trace.groups:
        observations = {
            fact.fields["defect_type"]: fact.source_id for fact in group.facts
            if fact.kind == "defect" and 0 < fact.fields["defect_qty"] <= fact.fields["total_qty"]
            and len(fact.fields["defect_type"].strip()) >= 2
        }
        if not observations:
            continue
        entry, report = KnowledgeEntry, CAPAEightD
        # Require both an exact part and a literal observation in D2. Tags
        # alone can come from generated or unreviewed closure summaries.
        query = select(entry.entry_id, entry.content_hash, report.report_id, report.document_no,
                       report.d2_description).join(report, report.report_id == entry.source_id).where(
            entry.source_type == "capa", entry.status == "active",
            entry.factory_id == group.factory_id, entry.product_line_code == group.product_line_code,
            report.factory_id == group.factory_id, report.product_line_code == group.product_line_code,
            report.status.in_(REVIEWED_STATES), report.document_no == entry.document_no,
            report.gate_evidence["part_no"].astext == group.material_code,
            report.gate_evidence["lot_no"].astext != trace.lot_no,
            entry.fields["d2"].astext == report.d2_description,
            entry.fields["d5"].astext == report.d5_correction,
            or_(*(report.d2_description.contains(s, autoescape=True) for s in observations)),
            text(ordinary_capa_predicate("knowledge_entries.source_id")),
        )
        candidates = (await db.execute(query.order_by(entry.updated_at.desc(), entry.entry_id).limit(3))).all()
        for candidate in candidates:
            try:
                await require_ordinary_full_material(db, candidate.report_id)
                review = await read_outcome_review(db, scope, candidate.report_id)
            except (PermissionError, LookupError, OutcomeReviewConflict, OutcomeReviewLimit):
                continue
            action = (review.core.d5_correction or "").strip()
            verification = (review.core.d6_verification or "").strip()
            if review.binding_status != "verified" or not action or not verification:
                continue
            # A withdrawn entry, reopened report or changed match cannot be
            # delivered even when a previous review receipt was valid.
            final = (await db.execute(query.where(entry.entry_id == candidate.entry_id)
                                      .with_for_update(read=True, of=entry))).one_or_none()
            if final != candidate:
                continue
            symptom = next(s for s in observations if s in candidate.d2_description)
            group.lessons.append(TraceLesson(
                report_id=candidate.report_id, document_no=candidate.document_no, revision=review.revision,
                entry_id=candidate.entry_id, content_hash=candidate.content_hash,
                evidence_id=observations[symptom], symptom=symptom, action=action, verification=verification,
            ))
