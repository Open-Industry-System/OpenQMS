
from sqlalchemy import func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document_embedding import DocumentEmbedding
from app.services.lessons_learned.audit_access import audit_access, audit_binding, visible_audit_chunks
from app.services.lessons_learned.context import LessonsLearnedContext
from app.services.lessons_learned.sources.base import LessonsSource
from app.services.recommendation_types import RecommendationCandidate


class AuditFindingSource(LessonsSource):
    """审核发现项召回源 — pgvector 语义搜索 + audit_plans JOIN。"""

    name = "audit_finding"

    def __init__(self, db: AsyncSession, embedding: object | None):
        self.db = db
        self.embedding = embedding

    async def retrieve(self, context: LessonsLearnedContext) -> list[RecommendationCandidate]:
        if self.embedding is None:
            return []

        if not context.query_text or not context.query_text.strip():
            return []

        access = await audit_access(self.db, context.actor_id)
        if access is None:
            return []
        try:
            query_vector = await self.embedding.embed([context.query_text])
            if not query_vector:
                return []
            vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        except Exception:
            return []

        if access != await audit_access(self.db, context.actor_id):
            raise PermissionError("AUDIT_SCOPE_CHANGED")
        stmt = visible_audit_chunks(access)
        if context.user_product_lines is not None:
            stmt = stmt.where(DocumentEmbedding.product_line_code.in_(context.user_product_lines))
        distance = "document_embeddings.embedding <=> CAST(:query_vector AS vector)"
        stmt = stmt.add_columns(
            func.left(DocumentEmbedding.chunk_text, 100), text(f"1 - ({distance}) AS similarity"),
        ).order_by(text(distance)).limit(20)
        rows = (await self.db.execute(stmt, {"query_vector": vec_str})).fetchall()

        candidates: list[RecommendationCandidate] = []
        for row in rows:
            _, finding_id, audit_id, _, pl_code, audit_category, plan_no, chunk_text, similarity = row
            same_pl = pl_code == context.product_line_code
            confidence = min(similarity + (0.1 if same_pl else 0.0), 0.85)

            candidates.append(
                RecommendationCandidate(
                    source=self.name,
                    content=chunk_text[:100],
                    category=None,
                    confidence=round(confidence, 2),
                    match_reason="语义搜索" if similarity > 0.5 else "审核发现匹配",
                    metadata={
                        "_audit_binding": audit_binding(row),
                        "finding_id": str(finding_id),
                        "document_no": plan_no,
                        "product_line_code": pl_code,
                        "same_product_line": same_pl,
                        "action": None,
                        "severity": None,
                        "source_type": "audit",
                        "audit_id": str(audit_id),
                        "audit_category": audit_category,
                    },
                )
            )

        candidates.sort(key=lambda c: c.confidence, reverse=True)
        return candidates[:10]
