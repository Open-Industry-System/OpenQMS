import uuid
from datetime import UTC, datetime
from math import isfinite

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import SupplierSCAR
from app.schemas.scar import (
    SCAREffectiveness,
    SCARFirstArticleEvidence,
    SCARFirstArticleMeasurement,
    SCARReplyVersion,
    SCARTransitionRequest,
    SCARVerificationBatch,
    SCARVerificationBatchRef,
    SCARVerificationHistory,
    SCARVerificationPlan,
)
from app.services.iqc_inventory_service import has_amended_inspection
from app.services.iqc_measurement_service import effective_value


def _now() -> datetime:
    return datetime.now(UTC)


def _lot_key(lot_no: str) -> str:
    return lot_no.strip().casefold()


def verification_history(scar: SupplierSCAR) -> SCARVerificationHistory:
    return SCARVerificationHistory.model_validate(scar.verification_history or {})


def current_plan(history: SCARVerificationHistory, reply_version: int | None) -> SCARVerificationPlan | None:
    return next((plan for plan in reversed(history.plans) if plan.reply_version == reply_version), None)


def current_effectiveness(history: SCARVerificationHistory, reply_version: int | None) -> SCAREffectiveness | None:
    return next((run for run in reversed(history.runs) if run.reply_version == reply_version), None)


def _scoped_inspections(scar: SupplierSCAR):
    return select(IqcInspection).where(
        IqcInspection.supplier_id == scar.supplier_id,
        IqcInspection.factory_id == scar.factory_id,
        IqcInspection.product_line_code == scar.product_line_code,
    )


async def approve_plan(
    db: AsyncSession,
    scar: SupplierSCAR,
    reply: SCARReplyVersion,
    request: SCARTransitionRequest,
    approver: uuid.UUID,
) -> None:
    criteria = request.verification_plan
    if criteria is None:
        raise ValueError("请填写验证计划")
    if scar.source_type != "iqc" or scar.source_id is None:
        raise ValueError("效果计划需要关联原来料检验拒收单")
    original = await db.scalar(_scoped_inspections(scar).where(IqcInspection.inspection_id == scar.source_id))
    if (
        original is None or original.status != "judged" or original.inspection_result != "rejected"
        or original.part_no != criteria.part_no or not original.lot_no or not original.inspection_date
    ):
        raise ValueError("原来料拒收单和计划料号不一致，或缺少原批次和检验日期")
    if reply.manufacturing_site and reply.manufacturing_site != criteria.manufacturing_site:
        raise ValueError("计划制造地点须与当前供应商回复一致")

    now = _now()
    if criteria.start_on < now.date() or criteria.start_on <= original.inspection_date or criteria.end_on < criteria.start_on:
        raise ValueError("验证窗口须在批准后开始，晚于原检验日，且结束日不得早于开始日")
    if criteria.max_out_of_spec_per_lot >= criteria.samples_per_lot:
        raise ValueError("允许不合格数须小于每批实检数要求")

    history = verification_history(scar)
    previous = current_plan(history, reply.version)
    if request.expected_plan_version != (previous.version if previous else None):
        raise ValueError("验证计划版本已变更，请刷新后修改")
    if previous and (now.date() >= previous.start_on or not request.reason):
        raise ValueError("变更计划须注明理由，并在原验证窗口开始前批准")

    plan = SCARVerificationPlan(
        **criteria.model_dump(), version=len(history.plans) + 1, reply_version=reply.version,
        approved_by=approver, approved_at=now, reason=request.reason,
        original_inspection_id=original.inspection_id, original_lot=original.lot_no,
    )
    history.plans.append(plan)
    scar.verification_history = history.model_dump(mode="json")
    db.add(AuditLog(
        table_name=SupplierSCAR.__tablename__, record_id=scar.scar_id, factory_id=scar.factory_id,
        action="APPROVE_VERIFICATION_PLAN", operated_by=approver,
        changed_fields={"plan_version": plan.version, "reply_version": reply.version, "reason": request.reason},
    ))


def _first_article(inspection: IqcInspection, item_id: uuid.UUID) -> SCARFirstArticleEvidence:
    item = next((item for item in inspection.items if item.item_id == item_id), None)
    categories = {"first_article", "first article", "首件", "首件检验", "首件检查"}
    if (
        item is None or item.factory_id != inspection.factory_id or item.category.strip().casefold() not in categories
        or item.result not in {"pass", "fail"} or len(item.measurements) < max(1, item.sample_size or 0)
    ):
        raise ValueError("首件证据须为本批检验单中含实测结果的首件检验项")

    passed = item.result == "pass" and item.defect_qty == 0
    sequence_numbers: set[int] = set()
    measurements = []
    for measurement in sorted(item.measurements, key=lambda entry: entry.sequence_no):
        if (
            measurement.factory_id != inspection.factory_id or measurement.sequence_no < 1
            or measurement.sequence_no in sequence_numbers
        ):
            raise ValueError("首件实测记录范围不一致或样本重复")
        sequence_numbers.add(measurement.sequence_no)
        if item.inspect_type == "variable":
            value = effective_value(measurement)
            limits = [value for value in (item.spec_lower, item.spec_upper) if value is not None]
            if value is None or not isfinite(value) or not limits or any(not isfinite(limit) for limit in limits):
                raise ValueError("首件尺寸实测记录缺少有效数值或规格限")
            passed = passed and (item.spec_lower is None or value >= item.spec_lower) and (
                item.spec_upper is None or value <= item.spec_upper
            )
        elif measurement.attribute_result in {"pass", "fail"}:
            passed = passed and measurement.attribute_result == "pass"
        else:
            raise ValueError("首件实测记录缺少检验结果")
        measurements.append(SCARFirstArticleMeasurement(
            measurement_id=measurement.measurement_id, sequence_no=measurement.sequence_no,
            measured_value=measurement.measured_value if item.inspect_type == "variable" else None,
            attribute_result=measurement.attribute_result if item.inspect_type != "variable" else None,
        ))

    return SCARFirstArticleEvidence(
        item_id=item.item_id, item_name=item.item_name, passed=passed,
        spec_lower=item.spec_lower, spec_upper=item.spec_upper,
        measurements=measurements,
    )


def _batch_snapshot(
    ref: SCARVerificationBatchRef,
    inspection: IqcInspection,
    plan: SCARVerificationPlan,
    now: datetime,
) -> SCARVerificationBatch:
    if (ref.manufacturing_site, ref.part_revision) != (plan.manufacturing_site, plan.part_revision):
        raise ValueError("验证批次的制造地点或物料版本与计划不一致")
    if (
        inspection.part_no != plan.part_no or not inspection.lot_no or not _lot_key(inspection.lot_no)
        or _lot_key(inspection.lot_no) == _lot_key(plan.original_lot)
        or inspection.re_inspection or inspection.parent_inspection_id is not None
    ):
        raise ValueError("验证批次须为相同料号的独立后续批次")
    if (
        inspection.status != "judged" or inspection.inspection_result not in {"accepted", "rejected"}
        or inspection.judged_at is None or inspection.judged_by is None or inspection.inspection_date is None
    ):
        raise ValueError("验证批次须有正式 IQC 判定、检验日期及判定人")
    if (
        not plan.start_on <= inspection.inspection_date <= min(plan.end_on, now.date())
        or not plan.approved_at < inspection.judged_at <= now
    ):
        raise ValueError("验证批次须在批准之后、计划窗口内完成检验")
    if (
        inspection.sample_qty is None or inspection.sample_qty < plan.samples_per_lot
        or inspection.defect_qty is None or not 0 <= inspection.defect_qty <= inspection.sample_qty
    ):
        raise ValueError("IQC 实检数不足或不合格数无效")
    if plan.requires_first_article and ref.first_article_item_id is None:
        raise ValueError("验证计划要求每个批次均有首件检验记录")

    return SCARVerificationBatch(
        **ref.model_dump(), inspection_no=inspection.inspection_no, lot_no=inspection.lot_no,
        inspected_on=inspection.inspection_date, judged_by=inspection.judged_by, judged_at=inspection.judged_at,
        inspection_result=inspection.inspection_result,
        sample_quantity=inspection.sample_qty, out_of_spec_quantity=inspection.defect_qty,
        first_article=_first_article(inspection, ref.first_article_item_id) if ref.first_article_item_id else None,
    )


async def verify_effectiveness(
    db: AsyncSession,
    scar: SupplierSCAR,
    reply: SCARReplyVersion,
    request: SCARTransitionRequest,
    reviewer: uuid.UUID,
) -> SCAREffectiveness:
    history = verification_history(scar)
    plan = current_plan(history, reply.version)
    if plan is None:
        raise ValueError("当前回复版本没有预先批准的验证计划")
    if request.verification_plan is not None or request.verification_plan_version != plan.version:
        raise ValueError("按已批准的当前计划版本提交验证证据")
    if current_effectiveness(history, reply.version):
        raise ValueError("本版回复已有验证结果，请补充整改并登记新版本")

    ids = {batch.inspection_id for batch in request.verification_batches}
    if len(ids) != len(request.verification_batches) or len(ids) < plan.distinct_lot_count:
        raise ValueError(f"至少需要 {plan.distinct_lot_count} 个不同的后续批次")
    rows = (await db.scalars(
        _scoped_inspections(scar).where(IqcInspection.inspection_id.in_(ids))
        .order_by(IqcInspection.inspection_id).with_for_update(of=IqcInspection, read=True)
    )).all()
    by_id = {inspection.inspection_id: inspection for inspection in rows}
    if len(by_id) != len(ids):
        raise ValueError("验证单据不存在或超出当前供应商、工厂或产品线")
    if await has_amended_inspection(db, ids):
        raise ValueError("验证批次的来料检验已更正，须使用影响复核后的有效检验证据")

    now = _now()
    batches = [_batch_snapshot(ref, by_id[ref.inspection_id], plan, now) for ref in request.verification_batches]
    if len({_lot_key(batch.lot_no) for batch in batches}) != len(batches):
        raise ValueError("不同来料单不得重复使用同一制造批次")
    nonconforming = [batch.lot_no for batch in batches if (
        batch.inspection_result != "accepted" or batch.out_of_spec_quantity > plan.max_out_of_spec_per_lot
        or (batch.first_article and not batch.first_article.passed)
    )]
    reason = None
    if nonconforming:
        reason = request.reason or f"批次 {'、'.join(nonconforming)} 未达到批准的验证条件"
    result = SCAREffectiveness(
        reply_version=reply.version, plan_version=plan.version, result="failed" if nonconforming else "passed",
        verified_by=reviewer, verified_at=now, batches=batches, follow_up_required=bool(nonconforming),
        reason=reason,
    )
    history.runs.append(result)
    scar.verification_history = history.model_dump(mode="json")
    return result
