import asyncio
import uuid
from datetime import date, timedelta
from typing import List, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierEvaluation, SupplierSCAR
from app.services.report_budget import ReportBudget, too_large
from app.services.supplier_delivery_metrics import delivery_records, summarize_delivery
from app.services.supplier_receipt_metrics import by_month, by_supplier, receipt_records, summarize_receipts
from app.services.supplier_service import effective_supplier_evaluation, evaluation_rule_version, supplier_scope_filters


async def get_quality_dashboard(
    db: AsyncSession,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    product_line_code: Optional[str] = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
    part_no: str | None = None,
    include_export_evidence: bool = False,
) -> dict:
    if not end_date:
        end_date = date.today()
    if not start_date:
        start_date = end_date - timedelta(days=min(end_date.toordinal() - 1, 180))

    budget = ReportBudget() if include_export_evidence else None
    if budget and not 0 <= (end_date - start_date).days < 366:
        raise too_large()

    supplier_filters = supplier_scope_filters(factory_id, allowed_factory_ids, allowed_product_line_codes)
    if product_line_code:
        supplier_filters.append(Supplier.product_scope == product_line_code)
    visible_supplier_ids = select(Supplier.supplier_id).where(*supplier_filters)
    iqc_filter = [
        IqcInspection.inspection_date >= start_date,
        IqcInspection.inspection_date <= end_date,
        IqcInspection.supplier_id.in_(visible_supplier_ids),
    ]
    if product_line_code:
        iqc_filter.append(IqcInspection.product_line_code == product_line_code)
    if factory_id is not None:
        iqc_filter.append(IqcInspection.factory_id == factory_id)
    if allowed_factory_ids is not None:
        iqc_filter.append(IqcInspection.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        iqc_filter.append(IqcInspection.product_line_code.in_(allowed_product_line_codes))

    if part_no:
        iqc_filter.append(IqcInspection.part_no == part_no)
    receipts = await receipt_records(db, *iqc_filter, budget=budget)
    intake = summarize_receipts(receipts)
    receipts_by_supplier = by_supplier(receipts)
    deliveries = await delivery_records(
        db, visible_supplier_ids, start_date, end_date,
        lines=[product_line_code] if product_line_code else allowed_product_line_codes, part_no=part_no, budget=budget,
    )

    # A formal issue counts from its issued date. A later closure does not alter period-end history.
    scar_scope = [
        SupplierSCAR.status != "draft", SupplierSCAR.issued_date <= end_date, SupplierSCAR.supplier_id.in_(visible_supplier_ids),
    ]
    if factory_id is not None:
        scar_scope.append(SupplierSCAR.factory_id == factory_id)
    if allowed_factory_ids is not None:
        scar_scope.append(SupplierSCAR.factory_id.in_(allowed_factory_ids))
    if product_line_code:
        scar_scope.append(SupplierSCAR.product_line_code == product_line_code)
    if allowed_product_line_codes is not None:
        scar_scope.append(SupplierSCAR.product_line_code.in_(allowed_product_line_codes))
    open_scar_where = [*scar_scope, or_(
        SupplierSCAR.closed_date > end_date,
        and_(SupplierSCAR.closed_date.is_(None), SupplierSCAR.status != "closed"),
    )]
    open_scar_count = await db.scalar(
        select(func.count()).select_from(SupplierSCAR).where(*open_scar_where)
    ) or 0
    issued_scar_count = await db.scalar(select(func.count()).select_from(SupplierSCAR).where(
        *scar_scope, SupplierSCAR.issued_date >= start_date,
    )) or 0
    overdue_scar_count = await db.scalar(select(func.count()).select_from(SupplierSCAR).where(
        *open_scar_where, SupplierSCAR.due_date < end_date,
    )) or 0

    # Total suppliers
    total_suppliers = await db.scalar(select(func.count()).select_from(Supplier).where(*supplier_filters)) or 0

    ppm_trend = [{"month": month, "ppm": counts["ppm"]} for month, counts in by_month(receipts).items()]

    # Grade distribution from latest evaluations using MAX(created_at)
    latest_eval_subq = (
        select(
            SupplierEvaluation.supplier_id,
            func.max(SupplierEvaluation.created_at).label("max_created_at"),
        )
        .join(Supplier, and_(
            Supplier.supplier_id == SupplierEvaluation.supplier_id, Supplier.factory_id == SupplierEvaluation.factory_id,
        ))
        .where(*supplier_filters, effective_supplier_evaluation())
        .group_by(SupplierEvaluation.supplier_id)
        .subquery()
    )

    grade_result = await db.execute(
        select(
            SupplierEvaluation.grade,
            func.count(func.distinct(SupplierEvaluation.supplier_id)).label("count"),
        )
        .select_from(SupplierEvaluation)
        .join(
            latest_eval_subq,
            and_(
                SupplierEvaluation.supplier_id == latest_eval_subq.c.supplier_id,
                SupplierEvaluation.created_at == latest_eval_subq.c.max_created_at,
            ),
        )
        .join(Supplier, and_(
            Supplier.supplier_id == SupplierEvaluation.supplier_id, Supplier.factory_id == SupplierEvaluation.factory_id,
        ))
        .where(*supplier_filters, effective_supplier_evaluation())
        .group_by(SupplierEvaluation.grade)
    )
    grade_distribution = {"A": 0, "B": 0, "C": 0, "D": 0}
    for row in grade_result.all():
        if row.grade in grade_distribution:
            grade_distribution[row.grade] = row.count

    # Supplier ranking (top 20)
    ranking_result = await db.execute(
        select(
            Supplier.supplier_id,
            Supplier.supplier_no,
            Supplier.name,
            SupplierEvaluation.grade,
            SupplierEvaluation.total_score,
            SupplierEvaluation.eval_id,
        )
        .select_from(Supplier)
        .join(SupplierEvaluation, Supplier.supplier_id == SupplierEvaluation.supplier_id)
        .join(
            latest_eval_subq,
            and_(
                SupplierEvaluation.supplier_id == latest_eval_subq.c.supplier_id,
                SupplierEvaluation.created_at == latest_eval_subq.c.max_created_at,
            ),
        )
        .where(*supplier_filters, SupplierEvaluation.factory_id == Supplier.factory_id, effective_supplier_evaluation())
        .order_by(SupplierEvaluation.total_score.desc())
        .limit(20)
    )
    ranking_rows = ranking_result.all()

    ranking = []
    for row in ranking_rows:
        counts = summarize_receipts(receipts_by_supplier.get(row.supplier_id, []))

        supp_scar_count = await db.scalar(
            select(func.count()).select_from(SupplierSCAR)
            .where(SupplierSCAR.supplier_id == row.supplier_id, *open_scar_where)
        ) or 0

        ranking.append({
            "supplier_id": row.supplier_id,
            "supplier_no": row.supplier_no,
            "name": row.name,
            "grade": row.grade,
            "evaluation_id": row.eval_id,
            **counts,
            **summarize_delivery(deliveries.get(row.supplier_id, [])),
            "open_scar_count": supp_scar_count,
        })

    summary = {
        "kpi": {
            "total_suppliers": total_suppliers,
            **intake,
            "overall_ppm": intake["ppm"],
            "open_scar_count": open_scar_count,
            "issued_scar_count": issued_scar_count,
            "overdue_scar_count": overdue_scar_count,
        },
        "ppm_trend": ppm_trend,
        "grade_distribution": grade_distribution,
        "ranking": ranking,
    }
    if include_export_evidence:
        supplier_rows = await budget.fetch(db,
            select(Supplier, Factory.name).join(Factory, Supplier.factory_id == Factory.id)
            .where(*supplier_filters).order_by(Supplier.supplier_no)
        )
        summary["export_suppliers"] = [(row[0], row[1]) for row in supplier_rows]
        summary["receipts_by_supplier"] = receipts_by_supplier
        summary["delivery_by_supplier"] = deliveries
        summary["date_window"] = (start_date.isoformat(), end_date.isoformat())
        latest_reviews = await budget.fetch(db,
            select(SupplierEvaluation).join(
                latest_eval_subq,
                and_(SupplierEvaluation.supplier_id == latest_eval_subq.c.supplier_id,
                     SupplierEvaluation.created_at == latest_eval_subq.c.max_created_at),
            ).join(Supplier, and_(Supplier.supplier_id == SupplierEvaluation.supplier_id,
                                  Supplier.factory_id == SupplierEvaluation.factory_id))
            .where(*supplier_filters, effective_supplier_evaluation())
            .order_by(SupplierEvaluation.eval_id), penalties=True,
        )
        summary["export_evaluations"] = {entry.supplier_id: entry for entry in
                                         sorted((row[0] for row in latest_reviews), key=lambda e: e.eval_id)}
    return summary


async def get_supplier_quality_detail(
    db: AsyncSession,
    supplier_id: str,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_product_line_codes: list[str] | None = None,
    part_no: str | None = None,
) -> dict:
    from app.services.supplier_service import get_supplier

    supplier = await get_supplier(db, supplier_id)
    if factory_id is None:
        factory_id = supplier.factory_id

    if not start_date:
        start_date = date.today() - timedelta(days=180)
    if not end_date:
        end_date = date.today()

    # Latest evaluation via MAX(created_at)
    latest_eval_subq = (
        select(
            SupplierEvaluation.supplier_id,
            func.max(SupplierEvaluation.created_at).label("max_created_at"),
        )
        .where(SupplierEvaluation.supplier_id == supplier_id, SupplierEvaluation.factory_id == factory_id, effective_supplier_evaluation())
        .group_by(SupplierEvaluation.supplier_id)
        .subquery()
    )

    latest_eval = await db.execute(
        select(SupplierEvaluation)
        .select_from(SupplierEvaluation)
        .join(
            latest_eval_subq,
            and_(
                SupplierEvaluation.supplier_id == latest_eval_subq.c.supplier_id,
                SupplierEvaluation.created_at == latest_eval_subq.c.max_created_at,
            ),
        )
        .where(SupplierEvaluation.factory_id == factory_id, effective_supplier_evaluation())
        .limit(1)
    )
    eval_row = latest_eval.scalar_one_or_none()

    iqc_filter = [
        IqcInspection.supplier_id == supplier_id,
        IqcInspection.inspection_date >= start_date,
        IqcInspection.inspection_date <= end_date,
    ]
    if factory_id is not None and hasattr(IqcInspection, "factory_id"):
        iqc_filter.append(IqcInspection.factory_id == factory_id)
    if allowed_product_line_codes is not None:
        iqc_filter.append(IqcInspection.product_line_code.in_(allowed_product_line_codes))

    if part_no:
        iqc_filter.append(IqcInspection.part_no == part_no)
    receipts = await receipt_records(db, *iqc_filter)
    intake = summarize_receipts(receipts)
    delivery_lines = (await delivery_records(
        db, select(Supplier.supplier_id).where(Supplier.supplier_id == supplier.supplier_id),
        start_date, end_date, lines=allowed_product_line_codes, part_no=part_no,
    )).get(supplier.supplier_id, [])

    scar_where = [SupplierSCAR.supplier_id == supplier_id]
    if factory_id is not None:
        scar_where.append(SupplierSCAR.factory_id == factory_id)
    if allowed_product_line_codes is not None:
        scar_where.append(SupplierSCAR.product_line_code.in_(allowed_product_line_codes))
    scar_count = await db.scalar(
        select(func.count()).select_from(SupplierSCAR).where(*scar_where)
    ) or 0

    open_scar_where = [
        *scar_where,
        SupplierSCAR.status != "closed",
    ]
    open_scar_count = await db.scalar(
        select(func.count()).select_from(SupplierSCAR).where(*open_scar_where)
    ) or 0

    months = by_month(receipts)
    ppm_trend = [{"month": month, "ppm": counts["ppm"]} for month, counts in months.items()]
    acceptance_trend = [{"month": month, "rate": counts["batch_acceptance_rate"]} for month, counts in months.items()]

    return {
        "supplier": supplier,
        "stats": {
            "grade": eval_row.grade if eval_row else "N/A",
            "evaluation_id": eval_row.eval_id if eval_row else None,
            "eval_period": eval_row.eval_period if eval_row else None,
            "rule_version": evaluation_rule_version(eval_row),
            "total_score": eval_row.total_score if eval_row else 0.0,
            "quality_score": eval_row.quality_score if eval_row else 0.0,
            "delivery_score": eval_row.delivery_score if eval_row else 0.0,
            "service_score": eval_row.service_score if eval_row else 0.0,
            **intake,
            **summarize_delivery(delivery_lines),
            "scar_count": scar_count,
            "open_scar_count": open_scar_count,
        },
        "ppm_trend": ppm_trend,
        "acceptance_trend": acceptance_trend,
        "receipts": receipts,
        "delivery_lines": delivery_lines,
    }


async def get_supplier_compare(
    db: AsyncSession,
    supplier_ids: List[str],
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_product_line_codes: list[str] | None = None,
    part_no: str | None = None,
) -> dict:
    if not start_date:
        start_date = date.today() - timedelta(days=180)
    if not end_date:
        end_date = date.today()

    suppliers = []
    ppm_trends = {}

    for sid in supplier_ids:
        detail = await get_supplier_quality_detail(
            db, sid, start_date, end_date, factory_id=factory_id, allowed_product_line_codes=allowed_product_line_codes,
            part_no=part_no,
        )
        suppliers.append({
            "supplier_id": sid,
            "name": detail["supplier"].name,
            "supplier_no": detail["supplier"].supplier_no,
            "grade": detail["stats"]["grade"],
            "ppm": detail["stats"]["ppm"],
            "batch_acceptance_rate": detail["stats"]["batch_acceptance_rate"],
            "delivery_rate": detail["stats"]["delivery_rate"],
            "on_time_lines": detail["stats"]["on_time_lines"],
            "due_lines": detail["stats"]["due_lines"],
            "open_scar_count": detail["stats"]["open_scar_count"],
            "quality_score": detail["stats"]["quality_score"],
            "delivery_score": detail["stats"]["delivery_score"],
            "service_score": detail["stats"]["service_score"],
            "eval_period": detail["stats"]["eval_period"],
            "rule_version": detail["stats"]["rule_version"],
            "part_no": part_no,
            "source_inspections": [row["source_inspection_id"] for row in detail["receipts"]],
        })
        ppm_trends[sid] = detail["ppm_trend"]

    return {"suppliers": suppliers, "ppm_trends": ppm_trends}


async def export_quality_dashboard_excel(
    db: AsyncSession,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    product_line_code: Optional[str] = None,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
    part_no: str | None = None,
) -> bytes:
    from app.services.excel_jobs import write_workbook

    dashboard_data = await get_quality_dashboard(
        db, start_date, end_date, product_line_code, factory_id=factory_id,
        allowed_factory_ids=allowed_factory_ids, allowed_product_line_codes=allowed_product_line_codes, part_no=part_no,
        include_export_evidence=True,
    )

    headers = [
        "排名", "供应商编号", "供应商名称", "制造地点", "收货工厂", "产品线", "物料", "物料版本", "评价周期",
        "数据状态", "数据来源", "PPM 定义", "交付准时率定义", "规则版本", "收货件数", "确认不合格件数", "PPM",
        "到期交付行", "准时交付行", "交付准时率", "质量得分", "交付得分", "服务得分", "总分", "评级",
        "后续行动", "批次合格率", "开放SCAR", "统计起日", "统计止日", "评价记录",
    ]
    ws = [headers]

    receipt_sheet = []
    receipt_sheet.append(["供应商编号", "收货单", "来料批次", "收货件数", "确认不合格件数", "检验依据", "接收日期"])
    delivery_sheet = []
    delivery_sheet.append(["供应商编号", "计划行", "到期时间", "足量收货时间", "计划状态", "源行标识"])
    penalty_sheet = []
    penalty_sheet.append(["供应商编号", "事件编号", "类别", "责任状态", "本次扣分", "来源类型", "来源标识"])

    evaluations = dashboard_data["export_evaluations"]
    supplier_rows = sorted(dashboard_data["export_suppliers"], key=lambda row: (
        row[0].supplier_id not in evaluations,
        -evaluations[row[0].supplier_id].total_score if row[0].supplier_id in evaluations else 0,
        row[0].supplier_no,
    ))
    ranking = {row["supplier_id"]: row for row in dashboard_data["ranking"]}
    ranked = 0
    for index, (supplier, factory_name) in enumerate(supplier_rows):
        if index and index % 128 == 0:
            await asyncio.sleep(0)
        supplier_id = supplier.supplier_id
        scope = supplier.approval_scope or {}
        receipts = dashboard_data["receipts_by_supplier"].get(supplier_id, [])
        deliveries = dashboard_data["delivery_by_supplier"].get(supplier_id, [])
        if part_no and scope.get("part_no") != part_no and not (receipts or deliveries):
            continue
        inspection = summarize_receipts(receipts)
        delivery = summarize_delivery(deliveries)
        evaluation = evaluations.get(supplier_id)
        review = (evaluation.review_data or {}) if evaluation else {}
        if evaluation:
            ranked += 1
        approved_scope_matches = part_no == scope.get("part_no") if part_no else False
        source_labels = [name for has_data, name in (
            (receipts, "来料检验"), (deliveries, "ERP 采购交付与收货"), (evaluation, "供应商绩效评价"),
        ) if has_data]
        data_status = "待评价" if not evaluation else (
            "完整" if inspection["ppm"] is not None and delivery["delivery_rate"] is not None else "指标待补"
        )
        ws.append([
            ranked if evaluation else None, supplier.supplier_no, supplier.name,
            scope.get("manufacturing_site", supplier.manufacturing_site), factory_name, supplier.product_scope, part_no,
            scope.get("part_revision") if approved_scope_matches else None, evaluation.eval_period if evaluation else None,
            data_status, "／".join(source_labels) or None,
            "确认不合格件数 ÷ 收货件数 × 1,000,000",
            "截止约定到期时间足量收货的有效计划行 ÷ 已到期有效计划行",
            evaluation_rule_version(evaluation), inspection["received_qty"], inspection["confirmed_nonconforming_qty"],
            round(inspection["ppm"], 2) if inspection["ppm"] is not None else None, delivery["due_lines"], delivery["on_time_lines"],
            f'{delivery["delivery_rate"]:.2%}' if delivery["delivery_rate"] is not None else None,
            evaluation.quality_score if evaluation else None, evaluation.delivery_score if evaluation else None,
            evaluation.service_score if evaluation else None, evaluation.total_score if evaluation else None,
            evaluation.grade if evaluation else None, review.get("next_action"),
            f'{inspection["batch_acceptance_rate"]:.2%}' if inspection["batch_acceptance_rate"] is not None else None,
            ranking.get(supplier_id, {}).get("open_scar_count"), *dashboard_data["date_window"],
            str(evaluation.eval_id) if evaluation else None,
        ])
        for receipt in receipts:
            receipt_sheet.append([
                supplier.supplier_no, None, receipt["lot_no"], receipt["received_quantity"],
                receipt["confirmed_defect_quantity"], receipt["inspection_no"], receipt["inspection_date"].isoformat(),
            ])
        for line in deliveries:
            delivery_sheet.append([
                supplier.supplier_no, f'{line["po_number"]}/{line["line_number"]}', line["due_at"],
                line["full_received_at"], "已批准取消" if line["status"] == "cancelled_approved" else (
                    "证据待补" if line["status"] == "pending_evidence" else "有效"
                ), str(line["source_po_id"]),
            ])
        for event in review.get("penalty_details", []):
            penalty_sheet.append([
                supplier.supplier_no, event["event_id"],
                {"customer_disruption": "客户中断", "premium_freight": "加急运费"}[event["kind"]],
                {"confirmed": "已确认", "pending": "待确认", "not_attributable": "不归责"}[event["status"]],
                event["deduction"], event["source_type"], event["source_id"],
            ])

    ws2 = []
    ws2.append(["月份", "PPM"])
    for point in dashboard_data["ppm_trend"]:
        ws2.append([point["month"], round(point["ppm"], 2) if point["ppm"] is not None else None])

    return await write_workbook({
        "供应商质量排名": ws, "收货明细": receipt_sheet, "交付明细": delivery_sheet,
        "扣分明细": penalty_sheet, "PPM月度趋势": ws2,
    })
