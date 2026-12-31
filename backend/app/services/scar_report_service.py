from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.factory_scope import apply_scope_filter
from app.core.permissions import Module
from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierSCAR
from app.schemas.scar import (
    SCARClosure, SCARContainmentRecord, SCARCorrectiveReview, SCAREffectiveness,
    SCARIssuanceHistory, SCARIssuedVersion, SCARReplyVersion,
)
from app.services import (
    iqc_inventory_service, scar_closeout_service, scar_effectiveness_service, scar_issuance_service, scar_reply_service,
)
from app.services.excel_jobs import write_workbook
from app.services.report_budget import ReportBudget
from app.services.supplier_reference import scar_supplier_join

SUMMARY = "整改摘要"
REVISIONS = "发单与回复"
DEADLINES = "阶段期限"
CONTAINMENT = "遏制措施"
ACTION = "根因与措施"
PLAN = "验证计划"
RESULTS = "验证实绩"
LINKS = "来源与关联"
HISTORY = "关闭与重开"
HEADERS = {
    SUMMARY: ["供应商编号", "制造地点", "接收工厂", "产品线", "料号", "物料版本", "制造批", "原始问题",
              "当前状态", "已发版本", "采纳回复版本", "复发", "关闭人", "关闭时间", "关闭结论", "相似范围评估",
              "后续监视", "待补证据", "关闭版本"],
    REVISIONS: ["类别", "版本", "时间", "实际人员", "录入人员", "原件凭证", "处理结果", "原文", "收件渠道", "接收对象"],
    DEADLINES: ["阶段", "责任人", "截止时间", "实际提交时间", "及时性", "待补证据"],
    CONTAINMENT: ["位置", "实际数量", "合规数", "报废数", "其他处置数", "待处理数", "执行人", "时间", "证据",
                  "制造批", "遏制版本", "原来料单", "IQC成功回执", "数量依据"],
    ACTION: ["原因类型", "根因", "根因证据", "措施", "负责人", "完成时间", "实施证据", "文件决定", "审批依据", "复核人"],
    PLAN: ["计划版本", "批准人", "批准时间", "验证开始", "验证结束", "最少独立批数", "每批样本数",
           "每批最大超差数", "需首件记录", "回复版本"],
    RESULTS: ["计划版本", "制造地点", "物料版本", "制造批", "验证日期", "实抽数", "超差数", "首件记录", "检验证据",
              "首件实测", "首件规格下限", "首件规格上限", "首件结论",
              "来料判定", "来料判定人", "来料判定时间", "验证结论", "追溯依据", "地点版本核对来源"],
    LINKS: ["关联类型", "单据号", "来源记录ID", "记录时间"],
    HISTORY: ["事件", "关闭版本", "操作者", "时间", "结论或重开原因", "后续监视"],
}
STAGE_NAMES = {"containment": "遏制结果", "corrective_plan": "根因及整改方案", "effectiveness": "效果验证"}
STOCK_NAMES = {"supplier_stock": "供应商库存", "in_transit": "在途", "receiving_stock": "接收工厂库存", "already_used": "已用料"}
STATUSES = {"open": "待处理", "in_progress": "处理中", "responded": "待验证", "verified": "已验证", "closed": "已关闭"}


async def report_record(db, scope, budget: ReportBudget, scar_id):
    query = apply_scope_filter(
        select(SupplierSCAR, Supplier.supplier_no).join(
            Supplier, scar_supplier_join(scope.pl_scope.allowed_codes),
        ).where(SupplierSCAR.scar_id == scar_id),
        SupplierSCAR, Module.SCAR, scope.factory_scope, scope.effective_factory_id, scope.pl_scope, scope.user, db,
    )
    # Include nested versions, lots, actions and measurements before deserializing evidence.
    records = await budget.fetch(db, query, json_paths={
        field: ['strict $.** ? (@.type() == "array")[*]']
        for field in ("issuance_history", "reply_versions", "verification_history")
    })
    return records[0][:2] if records else None


def _join(values) -> str | None:
    return " / ".join(str(value) for value in values if value) or None


def _iso(value) -> str | None:
    return value.isoformat() if value else None


async def _source_rows(
    db: AsyncSession, scar: SupplierSCAR, history: SCARIssuanceHistory, issued: SCARIssuedVersion,
    closure: SCARClosure | None, budget: ReportBudget, *, can_view_capa: bool,
) -> list[list]:
    ids = scar_issuance_service.draft_source_ids(scar, issued.scope)
    inspections = await budget.fetch(db, select(
        IqcInspection.inspection_no, IqcInspection.inspection_id, IqcInspection.judged_at,
    ).where(
        IqcInspection.inspection_id.in_(ids), IqcInspection.factory_id == scar.factory_id,
        IqcInspection.product_line_code == scar.product_line_code, IqcInspection.supplier_id == scar.supplier_id,
    ).order_by(IqcInspection.inspection_no))
    if not inspections or len(inspections) != len(ids):
        raise ValueError("正式发单所依据的来料单据不可核查")
    rows = [["来料检验", item.inspection_no, str(item.inspection_id), _iso(item.judged_at)] for item in inspections]
    if can_view_capa:
        if closure and closure.capa_id and closure.capa_no:
            rows.append(["内部8D", closure.capa_no, str(closure.capa_id), None])
        if closure is None and scar.capa_ref_id:
            linked = await budget.fetch(db, select(CAPAEightD.document_no, CAPAEightD.report_id).where(
                CAPAEightD.report_id == scar.capa_ref_id, CAPAEightD.factory_id == scar.factory_id,
                CAPAEightD.product_line_code == scar.product_line_code,
                CAPAEightD.supplier_id.is_(None) | (CAPAEightD.supplier_id == scar.supplier_id),
            ))
            if linked:
                rows.append(["内部8D", linked[0].document_no, str(linked[0].report_id), None])
    if history.recurrence:
        prior = history.recurrence
        rows.append(["复发原单", prior.prior_scar_no, str(prior.prior_scar_id), _iso(prior.occurred_at)])
    return rows


def _revision_rows(history: SCARIssuanceHistory, replies: list[SCARReplyVersion], adopted: int | None) -> list[list]:
    rows = []
    versions = {item.version for item in history.versions}
    deliveries = {entry.version: entry for entry in history.deliveries if entry.state == "manual_handover"}
    for issued in history.versions:
        delivery = deliveries.get(issued.version)
        if delivery is None:
            raise ValueError("正式版本缺少转交记录")
        rows.append(["发单", issued.version, _iso(issued.issued_at), str(issued.issued_by),
                     str(delivery.recorded_by), delivery.reference, "人工转交", issued.description,
                     "人工", issued.recipient_name])
    for correction in history.content_revisions:
        if correction.origin == "approved_correction":
            rows.append(["内容更正", correction.version, _iso(correction.approved_at), str(correction.approved_by),
                         None, correction.revision_reason, "已批准", correction.description, None, None])
    states = {"sent": "已发送", "failed": "发送失败", "unknown": "投递待确认", "received": "已收回执", "manual_handover": "人工转交"}
    for delivery in history.deliveries:
        if deliveries.get(delivery.version) == delivery and delivery.version in versions:
            continue
        rows.append(["外发与接收", delivery.version, _iso(delivery.occurred_at or delivery.received_at or delivery.recorded_at),
                     delivery.recipient, str(delivery.recorded_by), delivery.reference,
                     states[delivery.state], None, delivery.channel, None])
    for reply in replies:
        if reply.provenance != "manual_record":
            raise ValueError("正式回复版本缺少收件凭证")
        references = [entry if isinstance(entry, str) else entry.file for entry in reply.evidence_refs]
        status = "采纳" if reply.version == adopted else "退回" if reply.review_feedback else "已登记"
        rows.append(["供应商回复", reply.version, _iso(reply.received_at), reply.supplier_responder,
                     reply.recorded_by_name or str(reply.recorded_by), _join([reply.source_message_id, *references]),
                     status, reply.content, reply.channel, None])
    return rows


def _containment_rows(records: list[SCARContainmentRecord]) -> list[list]:
    rows = []
    for record in records:
        for position, quantity in record.affected_positions.model_dump().items():
            items = [item for item in record.dispositions if item.position == position]
            references = {item.reference for item in items}
            amounts = Counter()
            for item in items:
                amounts[item.result] += item.quantity
            counted = sum(amounts.values())
            rows.append([
                STOCK_NAMES[position], quantity, amounts["conforming"], amounts["scrapped"],
                counted - amounts["conforming"] - amounts["scrapped"],
                None if quantity is None else max(0, quantity - counted), record.responsible_person,
                _iso(record.executed_at), _join([item.reference for item in items] or record.evidence_refs),
                record.lot_no, record.version, record.source_inspection_no,
                _join(proof.receipt_reference for proof in record.confirmed_iqc_dispositions if proof.reference in references),
                "登记的影响范围与 IQC 处置回执" if items and record.complete else "登记的影响范围",
            ])
    return rows


def _action_rows(review: SCARCorrectiveReview | None) -> list[list]:
    if review is None:
        return []
    causes = {cause.cause_id: cause for cause in review.causes}
    evidence = {key: _join(cause.evidence_refs) for key, cause in causes.items()}
    rows = []
    for action in review.actions:
        cause = causes[action.cause_id]
        document_decision = "已批准修订" if action.document_decision == "approved_update" else "评估无需修订"
        rows.append([
            "发生" if cause.kind == "occurrence" else "流出", cause.statement, evidence[action.cause_id],
            action.description, review.owner_names[action.owner_id], _iso(action.completed_on), action.evidence_reference,
            _join([document_decision, action.document_reference, action.document_revision]),
            action.document_approval_reference, review.reviewed_by_name,
        ])
    return rows


def _result_rows(run: SCAREffectiveness | None) -> list[list]:
    if run is None:
        return []
    rows = []
    for batch in run.batches:
        first = batch.first_article
        lines = None
        if first:
            lines = _join(
                f"{measurement.measurement_id} · "
                f"{measurement.measured_value if measurement.measured_value is not None else measurement.attribute_result}"
                for measurement in first.measurements
            )
        rows.append([
            run.plan_version, batch.manufacturing_site, batch.part_revision, batch.lot_no,
            _iso(batch.inspected_on), batch.sample_quantity, batch.out_of_spec_quantity,
            f"{first.item_name} · {first.item_id}" if first else None, batch.inspection_no, lines,
            first.spec_lower if first else None, first.spec_upper if first else None,
            ("合格" if first.passed else "不合格") if first else None,
            "接收" if batch.inspection_result == "accepted" else "拒收", str(batch.judged_by), _iso(batch.judged_at),
            "通过" if run.result == "passed" else "不通过", batch.traceability_reference, "审批人核对",
        ])
    return rows


async def build_report(
    db: AsyncSession, scar: SupplierSCAR, budget: ReportBudget, supplier_no: str, *, can_view_capa: bool,
) -> bytes:
    history = scar_issuance_service.history_for(scar)
    if not history.versions:
        raise ValueError("正式发出并登记转交后才能导出整改报告")
    issued = history.versions[-1]
    if scar.status == "closed" and not history.closures:
        raise ValueError("此历史单缺少正式签核记录，无法导出正式关闭报告")
    closure = history.closures[-1] if scar.status == "closed" else None
    replies = scar_reply_service.reply_history(scar)
    latest = replies[-1].version if replies else None
    version = closure.reply_version if closure else scar_closeout_service.active_evidence_reply(history, latest)
    reopening = history.reopenings[-1] if history.reopenings and not closure else None
    verification = scar_effectiveness_service.verification_history(scar)
    if closure:
        review = next((row for row in history.corrective_reviews if row.version == closure.corrective_review_version), None)
        plan = next((row for row in verification.plans if row.version == closure.verification_plan_version), None)
        selected_versions = set(closure.containment_versions)
        records = [row for row in history.containment_records if row.version in selected_versions]
    else:
        review = scar_closeout_service.current_review(history, version)
        plan = scar_effectiveness_service.current_plan(verification, version)
        records = list({row.lot_no: row for row in history.containment_records}.values())
    run = scar_effectiveness_service.current_effectiveness(verification, version)
    evidence_ids = {record.source_inspection_id for record in records}
    if run:
        evidence_ids.update(batch.inspection_id for batch in run.batches)
    if plan:
        evidence_ids.add(plan.original_inspection_id)
    amended = bool(evidence_ids) and await iqc_inventory_service.has_amended_inspection(db, evidence_ids)
    if closure and not (
        review and plan and records and closure.issued_version == issued.version and run
        and run.result == "passed" and run.plan_version == closure.verification_plan_version
        and version == latest
    ):
        raise ValueError("关闭版本引用的整改证据不完整")
    if closure and amended:
        raise ValueError("原关闭所依据的来料已更正，请先重开并复核")
    adopted = version if closure or (run and run.result == "passed" and not amended) else None
    stages = scar_issuance_service.milestones(history, closure.signed_at if closure else None)
    pending = [f"{STAGE_NAMES[stage.name]}待收件" for stage in stages if stage.received_at is None]
    if not scar_issuance_service.containment_complete(history, datetime.now(UTC)):
        pending.append("遏制证据待核对")
    if review is None:
        pending.append("根因、已实施措施及文件决定待复核")
    if not run or run.result != "passed":
        pending.append("效果验证待通过")
    if amended:
        pending.append("来料更正，关联结果待重新复核")
    if not closure:
        pending.append("后续监视与关闭签核待记录")

    factories = await budget.fetch(db, select(Factory.name).where(Factory.id == scar.factory_id))
    summary = [
        supplier_no, issued.scope.manufacturing_site, factories[0].name if factories else str(scar.factory_id),
        scar.product_line_code, issued.scope.part_no, issued.scope.part_revision, ", ".join(issued.scope.lot_numbers),
        issued.description,
        "已重开" if reopening and scar.status == "in_progress" else "待验证" if amended and scar.status == "verified" else STATUSES[scar.status],
        issued.version, adopted, "是" if history.recurrence else "否",
        closure.signed_by_name if closure else None, _iso(closure.signed_at) if closure else None,
        closure.resolution_summary if closure else None, review.similar_scope_review if review else None,
        closure.monitoring_plan if closure else None, None if closure else _join(pending), closure.version if closure else None,
    ]
    plan_rows = [[
        plan.version, str(plan.approved_by), _iso(plan.approved_at), _iso(plan.start_on), _iso(plan.end_on),
        plan.distinct_lot_count, plan.samples_per_lot, plan.max_out_of_spec_per_lot,
        "是" if plan.requires_first_article else "否", plan.reply_version,
    ]] if plan else []
    table_rows = {
        SUMMARY: [summary],
        REVISIONS: _revision_rows(history, replies, adopted),
        DEADLINES: [[STAGE_NAMES[stage.name], issued.owner_name, _iso(stage.due_at), _iso(stage.received_at),
                    {"awaiting": "待收件", "on_time": "按时", "late": "逾期"}[stage.submission_status],
                    "是" if stage.evidence_pending else None] for stage in stages],
        CONTAINMENT: _containment_rows(records),
        ACTION: _action_rows(review),
        PLAN: plan_rows,
        RESULTS: _result_rows(None if amended else run),
        LINKS: await _source_rows(db, scar, history, issued, closure, budget, can_view_capa=can_view_capa),
        HISTORY: [
            ["签核", entry.version, entry.signed_by_name, _iso(entry.signed_at), entry.resolution_summary, entry.monitoring_plan]
            for entry in history.closures
        ] + [["重开", entry.closure_version, str(entry.reopened_by), _iso(entry.reopened_at), entry.reason, None]
             for entry in history.reopenings],
    }
    sheets = {name: [["SCAR编号", *headers]] for name, headers in HEADERS.items()}
    for name, rows in table_rows.items():
        sheets[name].extend([scar.scar_no, *row] for row in rows)
    # Official evidence uses ISO strings, including offsets and date-only fields.
    return await write_workbook(sheets, date_columns={})
