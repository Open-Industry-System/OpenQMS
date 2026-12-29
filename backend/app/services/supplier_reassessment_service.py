"""Find the supplier review work due for a quality owner."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import null, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation
from app.services.supplier_service import effective_supplier_evaluation, supplier_scope_filters
from app.services.workbench_metrics_service import FACTORY_ZONE


async def current_tasks(
    db: AsyncSession, actor: UUID, as_of: datetime | None, factory_ids: list[UUID] | None, lines: list[str] | None,
    *, can_view_iqc: bool,
) -> list[dict]:
    now = as_of or datetime.now(UTC)
    today = now.astimezone(FACTORY_ZONE).date()
    latest_evaluation = select(SupplierEvaluation.eval_id).where(
        SupplierEvaluation.supplier_id == Supplier.supplier_id, SupplierEvaluation.factory_id == Supplier.factory_id,
        SupplierEvaluation.created_at <= now, effective_supplier_evaluation(),
    ).order_by(SupplierEvaluation.created_at.desc(), SupplierEvaluation.eval_id).limit(1).correlate(Supplier)
    low = select(SupplierEvaluation.eval_id).where(
        SupplierEvaluation.eval_id == latest_evaluation.scalar_subquery(), SupplierEvaluation.grade.in_(("C", "D")),
    ).scalar_subquery()
    safety = select(IqcInspection.inspection_id).where(
        IqcInspection.supplier_id == Supplier.supplier_id, IqcInspection.factory_id == Supplier.factory_id,
        IqcInspection.product_line_code == Supplier.product_scope, IqcInspection.has_safety_defect.is_(True),
        IqcInspection.inspection_result.in_(("reject", "rejected", "concession")),
        IqcInspection.status.in_(("judged", "completed", "closed")),
        IqcInspection.inspection_date.between(today - timedelta(days=90), today),
    ).order_by(IqcInspection.inspection_date.desc(), IqcInspection.inspection_id).limit(1).scalar_subquery()
    if not can_view_iqc:
        safety = null()
    certificate = select(SupplierCertification.cert_id).where(
        SupplierCertification.supplier_id == Supplier.supplier_id, SupplierCertification.factory_id == Supplier.factory_id,
        SupplierCertification.file_url.is_not(None),
        or_(SupplierCertification.expiry_date < today,
            SupplierCertification.verification_data["verification_status"].astext == "revoked"),
    ).order_by(SupplierCertification.expiry_date.desc().nulls_last(), SupplierCertification.cert_id).limit(1).scalar_subquery()
    query = select(Supplier.supplier_id, Supplier.supplier_no, low.label("evaluation"), safety.label("iqc"),
                   certificate.label("certificate")).where(
        *supplier_scope_filters(allowed_factory_ids=factory_ids, allowed_product_line_codes=lines),
        Supplier.status == "approved",
        or_(Supplier.admission_data["approval"]["approved_by"].astext == str(actor),
            Supplier.admission_data["approval"].is_(None) & (Supplier.created_by == actor)),
        or_(low.is_not(None), safety.is_not(None), certificate.is_not(None)),
    )
    tasks = []
    for supplier_id, supplier_no, evaluation, iqc, cert in await db.execute(query):
        triggers = [(name, label, record_id) for name, label, record_id in (
            ("evaluation", "低评级", evaluation), ("iqc", "来料安全异常", iqc), ("certificate", "资质过期或撤销", cert),
        ) if record_id]
        tasks.append({
            "task_kind": "supplier_reassessment", "task_id": str(supplier_id),
            "title": f"{supplier_no} 供方复评", "owner_id": str(actor), "status": "pending",
            "reason": "、".join(label for _, label, _ in triggers),
            "sources": [{"type": name, "id": str(record_id)} for name, _, record_id in triggers],
            "record_url": f"/suppliers/{supplier_id}",
        })
    return tasks
