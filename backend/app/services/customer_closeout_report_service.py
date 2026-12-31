from datetime import datetime

from sqlalchemy import select

from app.core.factory_scope import apply_scope_filter
from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.customer_quality import Customer, CustomerComplaint, RMARecord
from app.models.user import User
from app.services import complaint_evidence_service, customer_quality_service, rma_evidence_service
from app.services.excel_jobs import write_workbook
from app.services.report_budget import ReportBudget

# Strict descent counts each item once, including serials, receipt units and reply history.
ARRAY_ITEMS = 'strict $.** ? (@.type() == "array")[*]'
WORKFLOW = {"workflow_evidence": [ARRAY_ITEMS]}

HEADERS = {
    "结案": (
        "单号", "类型", "状态", "客户编号", "客户地点", "工厂", "产品线", "料号", "版本", "制造批",
        "客诉单号", "RMA单号", "原始反馈", "反馈证据", "疑似数量", "确认不合格数",
        "最终回复版本", "客户确认要求", "客户确认凭证", "客户确认时间",
        "实收数量", "送检数量", "处置数量", "责任", "整改要求", "结案人", "结案时间", "结案依据",
    ),
    "影响产品": ("序列号", "制造批", "判定", "确认依据", "发运单号"),
    "客户回复": ("版本", "类型", "回复内容", "交付状态", "实际收件方", "发出时间", "交付凭证"),
    "退货授权": ("RMA单号", "申请数量", "批准数量", "批准序列号", "批准人", "授权凭证"),
    "实收": ("序列号", "制造批", "实收时间", "签收人", "签收凭证", "收货范围", "异常依据"),
    "分析和责任": ("序列号", "检验方法", "试验记录", "检验人员", "分析结论", "责任", "归责依据", "批准人", "批准时间"),
    "处置": ("序列号", "处置决定", "批准凭证", "执行人", "执行时间", "执行凭证"),
    "关联整改": ("类型", "单号", "问题来源", "当时状态"),
}
RESPONSIBILITY = {"internal": "自制", "supplier": "供应商", "transport": "运输", "customer_misuse": "客户使用", "unknown": "待定"}
METHOD = {"scrap": "报废", "retain_sample": "留样", "return_to_customer": "退回客户", "rework": "返修", "replace": "更换"}
OUTCOME = {"reproduced": "已复现", "no_fault_found": "未发现故障", "insufficient_data": "数据不足"}
STAGE = {"acknowledgement": "接收确认", "preliminary": "初步回复", "final": "最终答复"}
DELIVERY = {"draft": "草稿", "sent": "已发出", "delivered": "已发出", "returned_mail": "失败", "delivery_unknown": "待核实"}


async def report_record(db, scope, budget: ReportBudget, model, identifier):
    key = model.complaint_id if model is CustomerComplaint else model.rma_id
    query = apply_scope_filter(
        select(model).where(key == identifier), model, Module.CUSTOMER_QUALITY, scope.factory_scope,
        scope.effective_factory_id, scope.pl_scope, scope.user, db,
    )
    records = await budget.fetch(db, query, json_paths=WORKFLOW)
    return records[0][0] if records else None


async def _archived_facts(db, budget, primary, complaint, rma, customer, number, kind):
    record_id = primary.complaint_id if kind == "客诉" else primary.rma_id
    evidence = await budget.fetch(db, select(AuditLog.changed_fields).where(
        AuditLog.table_name == primary.__tablename__, AuditLog.record_id == record_id,
        AuditLog.factory_id == primary.factory_id, AuditLog.operated_by.is_not(None),
        AuditLog.action == "CLOSEOUT_EVIDENCE_RECORDED",
    ), json_paths={"changed_fields": [ARRAY_ITEMS]})
    rows = {}
    for event in evidence:
        payload = event.changed_fields or {}
        category, facts = payload.get("category"), payload.get("records")
        if category not in HEADERS or category in rows or not isinstance(facts, list) or any(
            not isinstance(fact, dict) for fact in facts
        ):
            raise ValueError("历史结案凭证不完整或存在重复分类")
        rows[category] = facts
    if not rows:
        return None
    if rows.keys() != HEADERS.keys() or len(rows["结案"]) != 1:
        raise ValueError("历史结案凭证不完整")
    summary = rows["结案"][0]
    expected = {
        "类型": kind, "单号": number, "状态": "已关闭", "客户编号": customer.customer_code,
        "工厂": str(primary.factory_id), "产品线": primary.product_line_code, "料号": primary.product_id,
        "制造批": primary.batch_no, "客诉单号": complaint.complaint_no if complaint else None,
        "RMA单号": rma.rma_no if rma else None,
    }
    if any(summary.get(field) != value for field, value in expected.items()) or (
        datetime.fromisoformat(summary.get("结案时间") or "") != primary.closed_at
    ):
        raise ValueError("历史结案凭证与正式单据范围不符")
    return rows


async def _current_facts(db, budget, primary, complaint, rma, customer, number, kind):
    cq = complaint_evidence_service.workflow(complaint) if complaint else None
    returns = rma_evidence_service.workflow(rma) if rma else None
    cq_close = cq.closure_history[-1] if cq and cq.closure_history else None
    return_close = returns.closure if returns else None
    closure = cq_close if kind == "客诉" else return_close
    if closure is None or cq and (not cq_close or not cq.intake.sources or cq.impact_confirmation is None):
        raise ValueError("缺少可独立核对的正式结案、原始反馈或影响产品证据")
    if returns and (not return_close or not returns.authorization or not returns.receipts or returns.legacy_unit):
        raise ValueError("缺少可独立核对的授权、实际实收或逐件处置凭证")
    revision = cq.intake.product_revision if cq else returns.product_revision
    site = cq.intake.customer_site if cq else returns.customer_site
    if not (primary.product_id and primary.batch_no and revision and site):
        raise ValueError("正式结案文件缺少产品版本、批次或客户地点")
    if cq and sorted(item.version for item in cq.reply_history) != list(range(1, len(cq.reply_history) + 1)):
        raise ValueError("结案文件缺少完整回复版本")
    if cq and returns and return_close.approved_at > cq_close.closed_at and kind == "客诉":
        raise ValueError("关联退货结案晚于投诉结案")
    if cq and kind == "RMA" and cq_close.closed_at > return_close.approved_at:
        # The RMA may close before its complaint, so the report must not include later complaint evidence.
        if any(item.delivered_at and item.delivered_at > return_close.approved_at for item in cq.reply_history):
            raise ValueError("关联客诉含有退货结案之后形成的回复证据")
    signer = closure.closed_by if kind == "客诉" else closure.approved_by
    identifiers = {signer}
    if returns:
        identifiers.add(returns.authorization.approved_by)
        identifiers.update(item.received_by for item in returns.receipts)
        identifiers.update(item.analyst_id for item in returns.analysis_records)
        identifiers.update(item.approved_by for item in returns.responsibility_decisions)
        identifiers.update(item.executed_by for item in returns.dispositions)
    users = {identifier: str(identifier) for identifier in identifiers}
    for person in await budget.fetch(db, select(User.user_id, User.display_name, User.username).where(
        User.user_id.in_(identifiers),
    )):
        users[person.user_id] = person.display_name or person.username
    rows = {sheet: [] for sheet in HEADERS}
    confirmation = cq_close.customer_confirmation if cq_close else None
    confirmation_fact = next(
        (item for item in reversed(cq.closure_evidence) if confirmation and confirmation.status == "accepted"
         and item.kind == "customer_confirmation" and item.status == "accepted"
         and item.reply_version == confirmation.reply_version and item.reference == confirmation.reference), None,
    ) if cq else None
    responsible = RESPONSIBILITY.get(rma.responsibility, "待定") if rma else "待定"
    summary = {
        "单号": number, "类型": kind, "状态": "已关闭", "客户编号": customer.customer_code, "客户地点": site,
        "工厂": str(primary.factory_id), "产品线": primary.product_line_code, "料号": primary.product_id,
        "版本": revision, "制造批": primary.batch_no, "客诉单号": complaint.complaint_no if complaint else None,
        "RMA单号": rma.rma_no if rma else None,
        "原始反馈": (cq.original_defect or complaint.defect_desc) if cq else rma.defect_type,
        "反馈证据": cq.intake.sources[0].reference if cq else None,
        "疑似数量": (cq.reported_quantity if cq.reported_quantity is not None else complaint.impact_qty) if cq else rma.return_qty,
        "确认不合格数": len(cq.impact_confirmation.serial_numbers) if cq else return_close.received_qty,
        "最终回复版本": cq_close.final_reply.version if cq_close else None,
        "客户确认要求": "要求" if confirmation_fact else "无需",
        "客户确认凭证": confirmation_fact.reference if confirmation_fact else None,
        "客户确认时间": confirmation_fact.recorded_at if confirmation_fact else None,
        "实收数量": return_close.received_qty if returns else 0, "送检数量": return_close.received_qty if returns else 0,
        "处置数量": return_close.disposed_qty if returns else 0, "责任": responsible,
        "整改要求": "需要" if cq_close and cq_close.corrective_evidence.status == "verified" and complaint.capa_ref_id else "无需",
        "结案人": users[signer],
        "结案时间": primary.closed_at, "结案依据": closure.closure_basis if kind == "客诉" else closure.conclusion,
    }
    rows["结案"].append(summary)
    if cq:
        impact = cq.impact_confirmation
        accepted_serials = {unit.serial_number for receipt in returns.receipts for unit in receipt.units if unit.accepted} if returns else set()
        if set(impact.serial_numbers) != set(impact.shipments) or not accepted_serials <= set(impact.serial_numbers):
            raise ValueError("影响产品须保留逐件发运证据，并覆盖本案授权内的实收")
        rows["影响产品"] = [{"序列号": serial, "制造批": primary.batch_no, "判定": "确认不合格",
                           "确认依据": impact.evidence_reference, "发运单号": str(impact.shipments[serial])} for serial in impact.serial_numbers]
        rows["客户回复"] = [{
            "版本": reply.version, "类型": STAGE[reply.stage], "回复内容": reply.text,
            "交付状态": DELIVERY[reply.delivery_status] if reply.delivery_status != "sent" or reply.delivered_at else "待核实",
            "实际收件方": customer.customer_code if reply.delivery_reference else None,
            "发出时间": reply.delivered_at, "交付凭证": reply.delivery_reference,
        } for reply in cq.reply_history]
        if complaint.capa_ref_id:
            correctives = await budget.fetch(db, select(
                CAPAEightD.factory_id, CAPAEightD.product_line_code, CAPAEightD.document_no,
            ).where(CAPAEightD.report_id == complaint.capa_ref_id))
            corrective = correctives[0] if correctives else None
            if corrective is None or (corrective.factory_id, corrective.product_line_code) != (primary.factory_id, primary.product_line_code):
                raise ValueError("关联整改超出结案范围")
            rows["关联整改"].append({"类型": "8D", "单号": corrective.document_no, "问题来源": complaint.complaint_no,
                               "当时状态": cq_close.corrective_evidence.status})
    if returns:
        _return_facts(rows, rma, returns, return_close, users)
    return rows


def _return_facts(rows, rma, history, closure, users):
    authorization = history.authorization
    rows["退货授权"].append({
        "RMA单号": rma.rma_no, "申请数量": rma.return_qty, "批准数量": authorization.authorized_qty,
        "批准序列号": ",".join(authorization.serial_numbers), "批准人": users[authorization.approved_by],
        "授权凭证": str(authorization.authorization_id),
    })
    for receipt in history.receipts:
        for unit in receipt.units:
            rows["实收"].append({
                "序列号": unit.serial_number, "制造批": receipt.batch_no or authorization.batch_no if unit.accepted else receipt.batch_no,
                "实收时间": receipt.received_at, "签收人": users[receipt.received_by],
                "签收凭证": receipt.receipt_reference, "收货范围": "授权范围" if unit.accepted else "异常收货",
                "异常依据": unit.exception_reason,
            })
    decision_ids, analysis_ids = set(closure.responsibility_decision_ids), set(closure.analysis_ids)
    decisions = {serial: row for row in history.responsibility_decisions
                 if row.decision_id in decision_ids for serial in row.serial_numbers}
    analyses = {serial: row for row in history.analysis_records if row.analysis_id in analysis_ids
                for serial in row.serial_numbers}
    # A single analysis or decision may cover many serials. Share its text until encoding.
    trials = {row.analysis_id: f"{row.evidence_reference} · {row.condition} · {' / '.join(row.raw_values)}"
              for row in history.analysis_records if row.analysis_id in analysis_ids}
    reasons = {row.decision_id: f"{row.evidence_reference} · {row.evidence}"
               for row in history.responsibility_decisions if row.decision_id in decision_ids}
    for serial, analysis in analyses.items():
        decision = decisions.get(serial)
        if decision is None or decision.responsibility != rma.responsibility:
            raise ValueError("结案文件无法将逐件责任与正式结论对账")
        rows["分析和责任"].append({
            "序列号": serial, "检验方法": analysis.method,
            "试验记录": trials[analysis.analysis_id],
            "检验人员": users[analysis.analyst_id], "分析结论": OUTCOME[analysis.outcome],
            "责任": RESPONSIBILITY[decision.responsibility], "归责依据": reasons[decision.decision_id],
            "批准人": users[decision.approved_by], "批准时间": decision.approved_at,
        })
    for disposition in history.dispositions:
        for serial in disposition.serial_numbers:
            rows["处置"].append({
                "序列号": serial, "处置决定": METHOD[disposition.method], "批准凭证": disposition.decision_reference,
                "执行人": users[disposition.executed_by], "执行时间": disposition.executed_at,
                "执行凭证": disposition.execution_reference,
            })


async def _workbook(rows):
    # Archived and live reports both preserve the timezone in ISO timestamp strings.
    sheets = {name: [list(headers)] for name, headers in HEADERS.items()}
    for name, headers in HEADERS.items():
        for row in rows[name]:
            values = []
            for field in headers:
                value = row.get(field)
                if isinstance(value, datetime):
                    value = value.isoformat()
                if not isinstance(value, (str, int, float, bool, type(None))):
                    raise ValueError("结案文件含有不可导出的凭证值")
                values.append(value)
            sheets[name].append(values)
    return await write_workbook(sheets, date_columns={})


async def export_closeout(db, primary, scope, budget: ReportBudget):
    if primary.status != "closed" or primary.closed_at is None:
        raise ValueError("仅已正式结案的单据可导出结案文件")
    if isinstance(primary, CustomerComplaint):
        kind, number, complaint = "客诉", primary.complaint_no, primary
        candidates = await budget.fetch(db, select(RMARecord).where(
            RMARecord.complaint_id == primary.complaint_id,
        ), json_paths=WORKFLOW)
        if len(candidates) > 1:
            raise ValueError("这张客诉关联多张退货单，当前结案文件无法完整核对")
        rma = candidates[0][0] if candidates else None
    else:
        kind, number, rma = "RMA", primary.rma_no, primary
        candidates = await budget.fetch(db, select(CustomerComplaint).where(
            CustomerComplaint.complaint_id == rma.complaint_id,
        ), json_paths=WORKFLOW) if rma.complaint_id else []
        complaint = candidates[0][0] if candidates else None
    related = rma if isinstance(primary, CustomerComplaint) else complaint
    if related is not None and (related.factory_id, related.product_line_code, related.customer_id, related.product_id,
                                related.batch_no) != (
        primary.factory_id, primary.product_line_code, primary.customer_id, primary.product_id, primary.batch_no,
    ):
        raise ValueError("结案文件含有超出本单范围的关联对象")
    customers = await budget.fetch(db, select(Customer.factory_id, Customer.customer_code).where(
        Customer.customer_id == primary.customer_id,
    ))
    customer = customers[0] if customers else None
    if customer is None or customer.factory_id != primary.factory_id:
        raise ValueError("结案客户与工厂范围不一致")
    formal = (complaint_evidence_service.workflow(primary).closure_history if kind == "客诉"
              else rma_evidence_service.workflow(primary).closure)
    if formal:
        rows = await _current_facts(db, budget, primary, complaint, rma, customer, number, kind)
    else:
        rows = await _archived_facts(db, budget, primary, complaint, rma, customer, number, kind)
        if rows is None:
            raise ValueError("缺少已归档的正式结案凭证")
    # Redacting an official workbook would leave an incomplete evidence set.
    sources = {"8D": Module.CAPA, "FMEA": Module.FMEA}
    modules = {sources[item["类型"]] for item in rows["关联整改"] if item.get("类型") in sources}
    await customer_quality_service.require_link_access(
        db, scope, primary.factory_id, primary.product_line_code, modules, level=PermissionLevel.VIEW,
    )
    return number, await _workbook(rows)
