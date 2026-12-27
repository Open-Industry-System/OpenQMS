import re
from math import isfinite

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_template import IqcTemplateItem
from app.models.supplier import Supplier
from app.services.iqc_inspection_service import get_inspection
from app.services.iqc_template_service import template_for_inspection
from app.services.iqc_inventory_service import confirmed_legacy_receipts, inventory_events, received_part_revision
from app.services.iqc_measurement_service import effective_value, failed_sample
from app.utils.excel import HEADER_ALIGN, HEADER_FILL, HEADER_FONT, auto_width, create_workbook, workbook_to_bytes

REPORT = "检验报告"
ITEMS = "检验项目"
MEASUREMENTS = "样件实测"
EVENTS = "判定与处置"
HEADERS = {
    REPORT: ["检验单号", "供应商编号", "制造地点", "接收工厂", "产品线", "采购行", "收货单", "制造批", "子批",
             "料号", "物料版本", "收货数量", "标准版本", "模板版本", "检验水平", "抽样状态", "样本量字码",
             "计划样本数", "实检样本数", "样本不合格件数", "整批不合格确认状态", "整批已确认不合格件数",
             "原判定", "当前判定", "原检验单号", "AQL", "接收数 Ac", "拒收数 Re"],
    ITEMS: ["检验单号", "项目编号", "项目名称", "检验类型", "方法", "单位", "规格下限", "规格上限", "样本数",
            "接收数 Ac", "拒收数 Re"],
    MEASUREMENTS: ["检验单号", "项目编号", "样件编号", "来源收货单", "制造批", "记录编号", "实测值", "结果",
                   "量具", "校准证据", "校准有效期", "检验员", "检验时间", "记录备注", "原始读数",
                   "原始单位", "规格单位", "样件位置", "缺陷代码", "MSA 凭证"],
    EVENTS: ["检验单号", "处置编号", "事件", "制造批", "子批", "数量", "执行人", "时间", "依据", "单据或回执"],
}
DECISIONS = {"accepted": "接收", "rejected": "拒收", "concession": "让步接收"}
RECEIPT_EVENTS = {"iqc.hold.confirmed": "隔离", "iqc.release.confirmed": "正式放行",
                  "iqc.concession_release.confirmed": "让步放行"}
RECORDED_GAUGE = re.compile(r"(?:^|[，,；;\n])\s*量具\s*[:：]?\s*([^\s，,；;]+)")
RECORDED_SPECIMEN = re.compile(r"(?:^|[，,；;\n])\s*样件(?:编号)?\s*[:：]?\s*([^\s，,；;]+)")


def _append_row(sheet, values):
    sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in values])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def _marked_value(pattern, remark):
    match = pattern.search(remark or "")
    return match.group(1) if match else None


async def _disposition_rows(db: AsyncSession, inspection: IqcInspection, original_decision: str):
    rows = [[
        inspection.inspection_no, str(inspection.inspection_id), "正式判定", inspection.lot_no, None,
        inspection.lot_qty, str(inspection.judged_by) if inspection.judged_by else None,
        inspection.judged_at.isoformat() if inspection.judged_at else None, original_decision,
        inspection.inspection_no,
    ]]
    if inspection.inspection_result == "concession":
        audits = await db.scalars(
            select(AuditLog)
            .where(
                AuditLog.table_name == "iqc_inspections",
                AuditLog.record_id == inspection.inspection_id,
                AuditLog.changed_fields["inspection_result"]["after"].astext == "concession",
            )
            .order_by(AuditLog.operated_at)
        )
        for audit in audits:
            rows.append([
                inspection.inspection_no, str(audit.log_id), "让步决定", inspection.lot_no, None, None,
                str(audit.operated_by) if audit.operated_by else None,
                audit.operated_at.isoformat(), audit.changed_fields.get("reason"), inspection.inspection_no,
            ])
    receipts = await confirmed_legacy_receipts(db, inspection)
    exported = set()
    inventory = await inventory_events(db, inspection)
    by_id = {event.event_id: event for event in inventory}
    for event in inventory:
        detail = event.payload
        parent = by_id.get(event.related_event_id)
        inventory_type = None
        reason = detail.get("reason")
        reference = detail.get("reference") or detail.get("event_id") or detail.get("delivery_reference")
        quantity = detail.get("quantity") or detail.get("release_quantity")
        if event.kind == "release":
            inventory_type = "正式放行" if detail["execution_mode"] == "local" else "放行请求"
            reason = "仓库执行确认" if detail["execution_mode"] == "local" else "等待 ERP 回执"
            if detail.get("authorization_id"):
                inventory_type = "让步放行" if detail["execution_mode"] == "local" else "让步放行请求"
                reference = detail["authorization_id"]
        elif event.kind == "concession":
            inventory_type = "让步授权"
            quantity = detail["approved_quantity"]
            reason = "\n".join([
                detail["reason"], f"风险评估 {detail['risk_assessment']}", f"用途 {detail['purpose']}",
                f"物料版本 {detail['part_revision']}", f"有效期至 {detail['valid_until']}",
                f"实物标识 {detail['marking_reference']}", f"适用客户 {detail.get('customer_reference') or '—'}",
            ])
            reference = detail.get("customer_approval_reference") or str(event.event_id)
        elif event.kind == "amendment":
            inventory_type = "授权更正"
            amendment = detail["request"]
            corrected = amendment["change"]["sample_defect_qty"]
            reason = f"样本不合格件数 {corrected['before']} → {corrected['after']}\n{amendment['reason']}"
            reference = amendment["evidence_ref"]
        elif event.kind == "impact_review":
            inventory_type = "影响复核任务"
            reason = "已关联的下游记录待复核"
            reference = str(event.event_id)
        elif event.kind == "hold":
            inventory_type = "隔离请求"
        elif event.kind == "disposition":
            inventory_type = "处置申请"
        elif event.kind == "reinspection_transfer":
            inventory_type = "复检子批交接"
        elif event.kind == "notice":
            inventory_type = "客户通知"
            reason = detail["shipment_number"]
        elif event.kind == "receipt" and parent is not None:
            if detail["status"] == "succeeded":
                inventory_type = "正式放行" if parent.kind == "release" else "处置已执行"
                if parent.kind == "release" and parent.payload.get("authorization_id"):
                    inventory_type = "让步放行"
            else:
                inventory_type = "回执超时" if detail["status"] == "timeout" else "回执失败"
            reason = "ERP 回执" if parent.kind == "release" else "处置执行回执"
            if detail.get("event_id"):
                exported.add(detail["event_id"])
        if inventory_type:
            rows.append([
                inspection.inspection_no, str(event.event_id), inventory_type, inspection.lot_no, detail.get("child_lot_no"),
                quantity, str(event.operated_by), event.created_at.isoformat(), reason,
                reference or str(event.event_id),
            ])
    for receipt in receipts:
        payload = receipt.payload
        receipt_no = payload["event_id"]
        quantity = payload["quantity"]
        if receipt_no in exported:
            continue
        exported.add(receipt_no)
        actor_id = payload.get("actor_id")
        rows.append([
            inspection.inspection_no, str(receipt.outbox_id), RECEIPT_EVENTS[receipt.event_type], inspection.lot_no,
            None, quantity, actor_id if isinstance(actor_id, str) else None,
            receipt.sent_at.isoformat(), "ERP 回执确认", receipt_no,
        ])
    return rows


async def build_inspection_report(db: AsyncSession, inspection: IqcInspection) -> bytes:
    """Export recorded inspection evidence, retaining empty cells for unavailable data."""
    if inspection.inspection_result not in DECISIONS or inspection.status not in {"judged", "closed", "completed"}:
        raise ValueError("检验单完成正式判定后才能下载报告")

    records = [inspection]
    parent_no = None
    if inspection.parent_inspection_id:
        parent = await get_inspection(db, inspection.parent_inspection_id)
        reinspection = (inspection.workflow_data or {}).get("reinspection", {}).get("request", {})
        source_lot = reinspection.get("source_lot_no", inspection.lot_no)
        if (
            parent and parent.factory_id == inspection.factory_id
            and parent.product_line_code == inspection.product_line_code and parent.lot_no == source_lot
            and parent.supplier_id == inspection.supplier_id and parent.material_id == inspection.material_id
            and parent.inspection_result in {"rejected", "concession"}
        ):
            records.append(parent)
            parent_no = parent.inspection_no

    book, summary_sheet = create_workbook(REPORT, HEADERS[REPORT])
    sheets = {REPORT: summary_sheet}
    for name in (ITEMS, MEASUREMENTS, EVENTS):
        sheet = book.create_sheet(name)
        for column, title in enumerate(HEADERS[name], start=1):
            cell = sheet.cell(1, column, title)
            cell.font = HEADER_FONT
            cell.fill = HEADER_FILL
            cell.alignment = HEADER_ALIGN
        sheets[name] = sheet

    factory = await db.get(Factory, inspection.factory_id)
    supplier = await db.get(Supplier, inspection.supplier_id)
    supplier_no = supplier.supplier_no if supplier and supplier.factory_id == inspection.factory_id else None
    for record in records:
        workflow = record.workflow_data or {}
        receipt = workflow.get("receipt_source", {})
        reinspection = workflow.get("reinspection", {}).get("request", {})
        sampling = workflow.get("sampling_plan", {})
        frozen_plan = workflow.get("inspection_plan", {})
        purchase_ref = f"{receipt['purchase_order_no']} / {receipt['purchase_order_line']}" if receipt else None
        receipt_ref = f"{receipt['receipt_no']} / {receipt['receipt_line']}" if receipt else None
        template_items: dict = {}
        template_version = frozen_plan.get("approved_reference")
        frozen_items = {item["item_id"]: item for item in frozen_plan.get("required_items", [])}
        if record.template_id:
            template = await template_for_inspection(db, material_id=record.material_id,
                factory_id=record.factory_id, product_line_code=record.product_line_code,
                template_id=record.template_id, active=False)
            if template:
                template_version = template_version or f"{template.template_name} V{template.version}"
                template_items = {item.item_id: item for item in template.items}

        original_decision = DECISIONS["rejected"] if record.inspection_result == "concession" else DECISIONS[record.inspection_result]
        _append_row(sheets[REPORT], [
            record.inspection_no, supplier_no,
            receipt.get("supplier_site"), factory.name if factory else None, record.product_line_code,
            purchase_ref, receipt_ref, reinspection.get("source_lot_no", record.lot_no), reinspection.get("lot_no"),
            record.part_no, record.part_revision or await received_part_revision(db, record), record.lot_qty,
            record.sampling_standard, template_version, record.inspection_level,
            "全数检验" if sampling.get("full_inspection") else sampling.get("table"),
            sampling.get("resolved_code_letter", record.code_letter),
            sampling.get("sample_size", record.sample_qty), workflow.get("judgment_sample_qty"), record.defect_qty, "待确认", None,
            original_decision, DECISIONS[record.inspection_result], parent_no if record is inspection else None,
            record.aql_level, record.accept_number, record.reject_number,
        ])
        items = [item for item in record.items if item.factory_id == record.factory_id]
        for item in sorted(items, key=lambda row: (row.sort_order, row.item_id)):
            template_item: IqcTemplateItem | None = template_items.get(item.template_item_id)
            frozen_item = frozen_items.get(str(item.template_item_id))
            item_id = str(item.item_id)
            variable = item.inspect_type == "variable"
            _append_row(sheets[ITEMS], [
                record.inspection_no, item_id, item.item_name, "计量" if variable else "计数",
                frozen_item.get("inspection_method") if frozen_item else template_item.inspection_method if template_item else None,
                item.spec_unit or (template_item.unit if template_item else None),
                item.spec_lower, item.spec_upper, item.sample_size, item.accept_no, item.reject_no,
            ])
            measurements = [row for row in item.measurements if row.factory_id == record.factory_id]
            for measurement in sorted(measurements, key=lambda row: (row.sequence_no, row.measurement_id)):
                evidence = measurement.evidence or {}
                value = effective_value(measurement)
                result = {"pass": "合格", "fail": "不合格"}.get(measurement.attribute_result)
                if variable and value is not None and isfinite(value) and (item.spec_lower is not None or item.spec_upper is not None):
                    result = "不合格" if failed_sample(measurement, item) else "合格"
                _append_row(sheets[MEASUREMENTS], [
                    record.inspection_no, item_id,
                    evidence.get("sample_id") or _marked_value(RECORDED_SPECIMEN, measurement.remark) or measurement.sequence_no,
                    receipt_ref, record.lot_no, str(measurement.measurement_id), value, result,
                    evidence.get("gauge_no") or _marked_value(RECORDED_GAUGE, measurement.remark),
                    evidence.get("calibration_reference"), evidence.get("calibration_valid_until"),
                    evidence.get("recorded_by") or (str(record.inspected_by) if record.inspected_by else None),
                    evidence.get("recorded_at"), measurement.remark, measurement.measured_value, evidence.get("unit"),
                    evidence.get("normalized_unit"), evidence.get("position"),
                    "、".join(defect["code"] for defect in evidence.get("defects", [])) or None,
                    evidence.get("msa_certificate_id"),
                ])
        for row in await _disposition_rows(db, record, original_decision):
            _append_row(sheets[EVENTS], row)

    for sheet in sheets.values():
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        auto_width(sheet)
    return workbook_to_bytes(book)
