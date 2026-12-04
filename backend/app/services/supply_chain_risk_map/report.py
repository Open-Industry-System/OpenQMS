"""Export the recorded monthly risk assessment and its independently readable evidence."""

from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.supplier import SupplierSCAR
from app.utils.excel import append_row, auto_width, create_workbook, workbook_to_bytes

IDENTIFIER = "风险记录编号"
REPORT = ["供应商编号", "制造地点", "收货工厂", "产品线", "物料版本", "统计开始", "统计结束",
          "规则版本", "综合评分", "风险等级", "数据状态", "处置状态"]
METRICS = ["指标", "状态", "数值", "分子", "分母", "来源", "来源单据", "缺项原因"]
RULES = ["规则", "指标", "规则版本", "比较", "阈值", "结果", "触发原因"]
ACTIONS = ["任务编号", "负责人", "期限", "复核人", "关闭时间", "关闭依据", "SCAR 编号", "8D 编号"]


def _metric_row(label: str, dimension: dict, *, ppm: bool) -> list:
    evidence = dimension.get("evidence", {})
    value = dimension.get("raw_value")
    source_rows = dimension.get("source_record_numbers", [])
    numerical = (
        (evidence.get("defect_qty"), evidence.get("receipt_qty")) if ppm
        else (evidence.get("on_time_lines"), evidence.get("due_lines"))
    )
    if value is not None and numerical[0] is not None and numerical[1] and source_rows:
        return [label, "完整", round(value, 2), *numerical, dimension.get("source"), " / ".join(source_rows), None]
    status = "无业务" if evidence.get("status") == "no_activity" else "待核对"
    reason = "统计期内无对应业务" if status == "无业务" else "缺少可复算的来源明细"
    return [label, status, None, None, None, dimension.get("source") or "missing", " / ".join(source_rows) or None, reason]


async def build_workbook(db, heatmap, records) -> bytes:
    workbook, summary = create_workbook("风险记录", [IDENTIFIER, *REPORT])
    metrics = workbook.create_sheet("指标证据")
    metrics.append([IDENTIFIER, *METRICS])
    rules = workbook.create_sheet("规则明细")
    rules.append([IDENTIFIER, *RULES])
    actions = workbook.create_sheet("处置记录")
    actions.append([IDENTIFIER, *ACTIONS])

    for snapshot, supplier, alert in records:
        dims = snapshot.dimensions or {}
        recorded = dims.get("_assessment") or {}
        outcomes = recorded.get("rule_results")
        if not supplier or not outcomes:
            continue
        ref = str(snapshot.snapshot_id)
        scope = recorded.get("supply_scope") or {}
        factory = await db.get(Factory, supplier.factory_id)
        line = await db.get(ProductLine, snapshot.product_line_code) if snapshot.product_line_code else None
        part_and_rev = " ".join(filter(None, (scope.get("part_no"), scope.get("part_revision"))))
        ppm = _metric_row("PPM", dims.get("ppm_value", {}), ppm=True)
        delivery = _metric_row("交付准时率", dims.get("erp_on_time_rate", {}), ppm=False)
        status = "完整" if all(row[1] in {"完整", "无业务"} for row in (ppm, delivery)) else "待核对"
        handling = "无需处置" if not alert else "已关闭" if alert.status == "closed" else (
            "已排除" if alert.status == "ignored" else "处理中"
        )
        summary.append([
            ref, supplier.supplier_no, scope.get("manufacturing_site") or "待核对",
            factory.name if factory else "待核对", line.name if line else "待核对", part_and_rev or "待核对",
            recorded["start_date"], recorded["end_date"], recorded["rule_version"],
            snapshot.risk_score if status == "完整" else None,
            {"low": "低", "medium": "中", "high": "高", "critical": "极高"}.get(snapshot.risk_level),
            status, handling,
        ])
        metrics.append([ref, *ppm])
        metrics.append([ref, *delivery])
        for outcome in outcomes:
            rule_id = outcome["rule_id"]
            metric, comparison = {
                "R01": ("PPM", ">"), "R06": ("交付准时率", "<"),
            }.get(rule_id, ("", ""))
            threshold = outcome.get("evidence", {}).get("threshold")
            if rule_id == "R06" and threshold is not None:
                threshold *= 100
            has_metric = not metric or (ppm if rule_id == "R01" else delivery)[2] is not None
            result = "待核对" if not has_metric else ("命中" if outcome["triggered"] else "未命中")
            rules.append([ref, rule_id, metric, recorded["rule_version"], comparison, threshold, result, outcome["detail"]])
        if alert:
            workflow = alert.workflow_data or {}
            closure = workflow.get("closure_evidence") or {}
            scar = await db.get(SupplierSCAR, alert.linked_scar_id) if alert.linked_scar_id else None
            capa = await db.get(CAPAEightD, alert.linked_capa_id) if alert.linked_capa_id else None
            actions.append([
                ref, str(alert.alert_id), workflow.get("assignee_id") or (str(alert.handled_by) if alert.handled_by else None),
                workflow.get("due_at"), closure.get("reviewed_by"), closure.get("reviewed_at"),
                closure.get("decision_note"), scar.scar_no if scar else None, capa.document_no if capa else None,
            ])

    heat = workbook.create_sheet("风险热力图")
    append_row(heat, ["供应商", *[col.label for col in heatmap.columns], *[col.label + "(来源)" for col in heatmap.columns]])
    for row in heatmap.rows:
        heat.append([row.supplier_name, *[cell.value for cell in row.cells], *[cell.source for cell in row.cells]])
    for sheet in workbook:
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
        if sheet != summary:
            auto_width(sheet)
    return workbook_to_bytes(workbook)
