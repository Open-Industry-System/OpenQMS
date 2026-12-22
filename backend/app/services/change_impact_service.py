import uuid

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.factory_scope import apply_scope_filter, validate_factory_invariant
from app.core.permissions import Module
from app.graph.repository import FMEAGraphRepository
from app.models.audit import AuditLog
from app.models.change_impact import ChangeImpactAnalysis
from app.models.fmea import FMEADocument
from app.schemas.change_impact import ChangeImpactAnalysisResponse, ChangeImpactResult


def _calculate_impact_score(result: ChangeImpactResult) -> int:
    """Service 层单点评分算法。

    公式：failure_modes_affected * 2 + ap_upgraded_count * 3 + (max_hop_distance > 2 ? 2 : 0)，封顶 10
    """
    summary = result.summary
    score = (
        summary.failure_modes_affected * 2
        + summary.ap_upgraded_count * 3
        + (2 if summary.max_hop_distance > 2 else 0)
    )
    return min(score, 10)


async def _create_audit_log(
    db: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    target_type: str,
    target_id: uuid.UUID,
    detail: dict | None = None,
) -> AuditLog:
    """Create an AuditLog entry."""
    audit_log = AuditLog(
        table_name=target_type,
        record_id=target_id,
        action=action,
        changed_fields=detail or {},
        operated_by=user_id,
    )
    db.add(audit_log)
    return audit_log


class ChangeImpactService:
    def __init__(self, db: AsyncSession, repo: FMEAGraphRepository | None = None):
        self._db = db
        if repo is not None:
            self._repo = repo
        else:
            # 默认回退到 JSONBRepository（向后兼容）
            from app.graph.jsonb_repository import JSONBRepository
            self._repo = JSONBRepository(db)

    async def analyze(
        self,
        fmea_id: uuid.UUID,
        node_id: str,
        node_type: str,
        node_name: str,
        change_type: str,
        field_name: str | None,
        new_value: str | None,
        old_value: str | None,
        user_id: uuid.UUID,
    ) -> ChangeImpactAnalysisResponse:
        """执行变更影响分析、评分、持久化并记录审计日志。"""
        # 获取 FMEA 以提取 product_line_code
        fmea_result = await self._db.execute(
            select(FMEADocument).where(FMEADocument.fmea_id == fmea_id)
        )
        fmea = fmea_result.scalar_one_or_none()
        if not fmea:
            raise ValueError(f"FMEA document not found: {fmea_id}")

        product_line_code = fmea.product_line_code

        # 调用 Repository 分析（不含评分）
        result = await self._repo.analyze_change_impact(
            fmea_id=fmea_id,
            node_id=node_id,
            change_type=change_type,
            field_name=field_name,
            new_value=new_value,
        )

        # Service 层单点评分
        impact_score = _calculate_impact_score(result)

        # 持久化
        record = ChangeImpactAnalysis(
            fmea_id=fmea_id,
            product_line_code=product_line_code,
            factory_id=fmea.factory_id,
            node_id=node_id,
            node_type=node_type,
            node_name=node_name,
            change_type=change_type,
            field_name=field_name,
            old_value=old_value,
            new_value=new_value,
            scope="single_fmea",
            status="completed",
            impact_score=impact_score,
            impact_result=result.model_dump(),
            created_by=user_id,
        )
        await validate_factory_invariant(record, self._db)
        self._db.add(record)
        await self._db.flush()
        await self._db.refresh(record)

        # 审计日志
        await _create_audit_log(
            db=self._db,
            user_id=user_id,
            action="ANALYZE",
            target_type="change_impact_analysis",
            target_id=record.id,
            detail={
                "fmea_id": str(fmea_id),
                "node_id": node_id,
                "node_type": node_type,
                "node_name": node_name,
                "change_type": change_type,
                "field_name": field_name,
                "impact_score": impact_score,
            },
        )
        await self._db.commit()
        await self._db.refresh(record)

        return ChangeImpactAnalysisResponse.model_validate(record)

    def _visible_analyses(self, scope: RequestScope):
        # Require both the historical analysis and its current parent to be visible.
        query = select(ChangeImpactAnalysis).join(
            FMEADocument, FMEADocument.fmea_id == ChangeImpactAnalysis.fmea_id,
        )
        for model in (FMEADocument, ChangeImpactAnalysis):
            query = apply_scope_filter(
                query, model, Module.FMEA, scope.factory_scope,
                scope.effective_factory_id, scope.pl_scope, scope.user, self._db,
            )
        return query

    async def list_all(
        self, scope: RequestScope, *, product_line_code: str | None = None,
        fmea_id: uuid.UUID | None = None, page: int = 1, page_size: int = 20,
    ) -> tuple[list[ChangeImpactAnalysisResponse], int]:
        query = self._visible_analyses(scope)
        if product_line_code:
            query = query.where(ChangeImpactAnalysis.product_line_code == product_line_code)
        if fmea_id is not None:
            query = query.where(ChangeImpactAnalysis.fmea_id == fmea_id)
        total = await self._db.scalar(select(func.count()).select_from(query.subquery()))
        items = await self._db.scalars(
            query.order_by(desc(ChangeImpactAnalysis.created_at))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return [ChangeImpactAnalysisResponse.model_validate(i) for i in items], total or 0

    async def get_by_id(
        self, analysis_id: uuid.UUID, scope: RequestScope,
    ) -> ChangeImpactAnalysisResponse | None:
        record = await self._db.scalar(
            self._visible_analyses(scope).where(ChangeImpactAnalysis.id == analysis_id)
        )
        return ChangeImpactAnalysisResponse.model_validate(record) if record else None
