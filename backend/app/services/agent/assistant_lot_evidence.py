"""Bounded employee-facing projections. No inspection, graph or plan goes to a model."""
from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite

from sqlalchemy import Text, case, cast, func, select

from app.core.fmea_limits import MAX_GRAPH_BYTES, check_graph_limits
from app.core.permissions import Module
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.supplier import Supplier
from app.services.iqc_amendment_service import latest_defect_quantity
from app.services.iqc_inspection_service import (
    FACTORY_ZONE,
    formal_abnormal_receipt_conditions,
    judgment_window_conditions,
)

RESULTS = {"accepted": "接收", "rejected": "拒收", "concession": "让步接收", "pending": "待判定"}


async def latest_amendments(read, inspections):
    # Formal corrections are append-only and do not change the IQC header.
    # Bind each latest event to the receipt, including corrections back to the original quantity.
    event = IqcInventoryEvent
    latest = select(event.event_id).where(
        event.inspection_id.in_([i.inspection_id for i in inspections]), event.kind == "amendment",
    ).distinct(event.inspection_id).order_by(event.inspection_id, event.sequence.desc())
    rows = await read.rows(select(
        event.event_id, event.inspection_id, event.sequence, event.payload, event.created_at,
    ).where(event.event_id.in_(latest)).order_by(event.inspection_id), len(inspections))
    return {row.inspection_id: row for row in rows}


def inspection_text(row, amendment):
    result = (RESULTS.get(row.inspection_result, row.inspection_result)
              if row.status in ("judged", "closed", "completed") else "尚未正式判定")
    try:
        quantity = latest_defect_quantity(row, [amendment] if amendment else [])
        if type(quantity) is not int or not row.sample_qty or not 0 <= quantity <= row.sample_qty:
            raise ValueError
        quantities = f"抽检 {row.sample_qty} 件，记录不合格 {quantity} 件"
        if amendment:
            if amendment.payload["request"]["affected_lot"] != row.lot_no:
                raise ValueError
            quantities += f"（更正 v{amendment.payload['revision']}，放行影响需复核）"
    except (KeyError, TypeError, ValueError):
        quantities = "样本件数与更正记录待核对"
    return f"{row.lot_no or '批号待核对'} · {row.part_no or '料号待核对'} · {quantities} · {result}"


def _value(value):
    if value is not None:
        try:
            number = float(value)
            if isfinite(number):
                return number
        except (TypeError, ValueError, OverflowError):
            pass
    return None


async def measurements(read, row):
    item, sample = IqcInspectionItem, IqcItemMeasurement
    items = await read.rows(select(
        item.item_id, item.item_name, item.inspect_type, item.spec_lower, item.spec_upper,
        item.spec_unit, item.result, item.defect_qty,
    ).where(item.inspection_id == row.inspection_id, item.factory_id == row.factory_id)
        .order_by(item.sort_order, item.item_id), 20)
    if not items:
        return []
    normalized = sample.evidence["normalized_value"].astext
    samples = await read.rows(select(
        sample.item_id, sample.measurement_id, sample.sequence_no, sample.measured_value,
        sample.attribute_result, case((func.length(normalized) > 100, "invalid"), else_=normalized).label("normalized"),
    ).where(sample.item_id.in_([i.item_id for i in items]), sample.factory_id == row.factory_id)
        .order_by(sample.item_id, sample.sequence_no, sample.measurement_id), 1000)
    grouped = defaultdict(list)
    for s in samples:
        grouped[s.item_id].append(s)
    lines = []
    for i in items:
        unit = i.spec_unit or ""
        low, high = _value(i.spec_lower), _value(i.spec_upper)
        limits = [f"下限 {low:g}{unit}"] if low is not None else []
        if high is not None:
            limits.append(f"上限 {high:g}{unit}")
        values, below, above = [], 0, 0
        for s in grouped[i.item_id]:
            value = _value(s.normalized if s.normalized is not None else s.measured_value)
            if i.inspect_type == "variable" and value is not None:
                below += int(low is not None and value < low)
                above += int(high is not None and value > high)
                values.append(f"#{s.sequence_no} {value}{unit}")
            elif s.attribute_result in ("pass", "fail"):
                values.append(f"#{s.sequence_no} " + ("不合格" if s.attribute_result == "fail" else "合格"))
        if below:
            limits.append(f"{below} 次低于下限")
        if above:
            limits.append(f"{above} 次高于上限")
        limits.append("、".join(values[:8]) + (" 等" if len(values) > 8 else "") if values else "无有效实测值")
        lines.append(f"{i.item_name} · " + "，".join(limits))
    return lines


async def supplier_history(read, row):
    if not read.allowed(Module.SUPPLIER):
        return
    s = Supplier
    supplier = await read.rows(select(s.supplier_id, s.supplier_no, s.updated_at).where(
        s.supplier_id == row.supplier_id, s.factory_id == row.factory_id, s.product_scope == row.product_line_code,
    ), 1)
    if not supplier:
        return
    supplier = supplier[0]
    i = IqcInspection
    today = datetime.now(FACTORY_ZONE)
    history = []
    if row.part_no and row.part_no.strip():
        history = await read.rows(select(
            i.inspection_id, i.inspection_no, i.lot_no, i.part_no, i.sample_qty, i.defect_qty,
            i.status, i.inspection_result, i.judged_at, i.updated_at,
        ).where(
            i.factory_id == row.factory_id, i.product_line_code == row.product_line_code,
            i.supplier_id == row.supplier_id, i.part_no == row.part_no, func.upper(i.lot_no) != row.lot_no.upper(),
            *formal_abnormal_receipt_conditions(),
            *judgment_window_conditions(today.date() - timedelta(days=89), today.date(), today),
        ).order_by(i.judged_at.desc(), i.inspection_id), 10)
    count = f"{len(history)}" if len(history) < 10 else "至少 10"
    summary = (f"近 90 天同料号其他批次正式异常 {count} 单" if row.part_no and row.part_no.strip()
               else "缺少料号，无法核对同类来料历史")
    read.add("supplier", supplier.supplier_id, supplier.supplier_no, supplier.updated_at, summary)
    amendments = await latest_amendments(read, history) if history else {}
    for past in history:
        day = past.judged_at.astimezone(FACTORY_ZONE).date()
        amendment = amendments.get(past.inspection_id)
        read.add("iqc", past.inspection_id, past.inspection_no,
                 amendment.created_at if amendment else past.updated_at, f"{day} · {inspection_text(past, amendment)}")
    return summary


def _chains(graph):
    try:
        check_graph_limits(graph)
    except (ValueError, TypeError, RecursionError):
        return []
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    chains = []
    for edge in graph.get("edges", []):
        if edge.get("type") != "CAUSE_OF":
            continue
        cause, mode = nodes.get(edge["source"], {}), nodes.get(edge["target"], {})
        if cause.get("type") != "FailureCause" or mode.get("type") != "FailureMode":
            continue
        if all(isinstance(node.get("name"), str) and node["name"].strip() for node in (cause, mode)):
            chains.append(f"{mode['name'][:120]} ← {cause['name'][:120]}")
    return chains


async def _published_version(read, doc, factory_id):
    v = FMEAVersion
    approved = (v.factory_id == factory_id, v.fmea_id == doc.fmea_id,
                v.change_type == "approve", v.major_no >= 1, v.minor_no == 0)
    latest = select(func.max(v.major_no)).where(*approved).correlate(None).scalar_subquery()
    rows = await read.rows(select(
        v.version_id, v.major_no, (v.snapshot == FMEADocument.graph_data).label("matches"),
    ).join(FMEADocument, FMEADocument.fmea_id == v.fmea_id)
        .where(*approved, v.major_no == latest).order_by(v.version_id), 2)
    if not rows:
        # Historical approved documents without snapshots only have their header version.
        return None, doc.version
    if len(rows) != 1 or not rows[0].matches:
        return None, None
    return rows[0].version_id, rows[0].major_no


async def failure_controls(read, row, supplier):
    """Use a direct IQC→8D→PFMEA reference or an exact part→CP→PFMEA path."""
    fmea_ids = set()
    if read.allowed(Module.CAPA) and read.allowed(Module.FMEA):
        c = CAPAEightD
        linked = c.report_id == row.linked_capa_id
        if not row.linked_capa_id and row.part_no and row.part_no.strip() and supplier:
            linked = ((c.gate_evidence["lot_no"].astext == row.lot_no)
                      & (c.gate_evidence["part_no"].astext == row.part_no)
                      & (c.supplier_id == row.supplier_id))
        reports = await read.rows(select(c.report_id, c.document_no, c.fmea_ref_id, c.updated_at).where(
            linked, c.factory_id == row.factory_id, c.product_line_code == row.product_line_code,
            c.fmea_ref_id.is_not(None),
        ).order_by(c.report_id), 5)
        reports = [report for report in reports if await read.can_reference(report.report_id)]
        fmea_ids.update(report.fmea_ref_id for report in reports)
    else:
        reports = []

    cp, item = ControlPlan, ControlPlanItem
    plans = []
    if read.allowed(Module.PLANNING):
        match = cp.fmea_ref_id.in_(fmea_ids)
        if row.part_no and row.part_no.strip():
            match = match | (cp.part_no == row.part_no)
        plans = await read.rows(select(
            cp.cp_id, cp.document_no, cp.version, cp.lock_version, cp.updated_at, cp.part_no,
            cp.fmea_ref_id, cp.source_fmea_version_id,
        ).where(cp.factory_id == row.factory_id, cp.product_line_code == row.product_line_code,
                cp.status == "approved", cp.sync_pending.is_(False), match)
            .order_by(cp.cp_id), 5)
        fmea_ids.update(p.fmea_ref_id for p in plans if p.fmea_ref_id)

    current = {}
    published = {}
    if read.allowed(Module.FMEA) and fmea_ids:
        f = FMEADocument
        documents = await read.rows(select(
            f.fmea_id, f.document_no, f.version, f.lock_version, f.updated_at, f.graph_data,
        ).where(f.fmea_id.in_(fmea_ids), f.factory_id == row.factory_id,
                f.product_line_code == row.product_line_code, f.fmea_type == "PFMEA",
                f.status == "approved", func.octet_length(cast(f.graph_data, Text)) <= MAX_GRAPH_BYTES)
            .order_by(f.fmea_id), 10)
        for doc in documents:
            version_id, number = await _published_version(read, doc, row.factory_id)
            if number is not None:
                current[doc.fmea_id] = doc
                published[doc.fmea_id] = (version_id, number)

    linked = set()
    for report in reports:
        if report.fmea_ref_id not in current:
            continue
        linked.add(report.fmea_ref_id)
        read.add("capa", report.report_id, report.document_no, report.updated_at,
                 f"关联 8D · 引用 {current[report.fmea_ref_id].document_no}")
    for plan in plans:
        if plan.source_fmea_version_id and (
            plan.fmea_ref_id not in published or published[plan.fmea_ref_id][0] != plan.source_fmea_version_id
        ):
            continue
        if plan.fmea_ref_id:
            if plan.fmea_ref_id not in current:
                continue
            linked.add(plan.fmea_ref_id)
        rows = await read.rows(select(
            item.item_id, item.step_no, item.process_name, item.product_characteristic, item.process_characteristic,
            item.control_method, item.reaction_plan,
        ).where(item.cp_id == plan.cp_id, item.factory_id == row.factory_id)
            .order_by(item.sort_order, item.item_id), 20)
        details = [f"{i.step_no or ''} {i.process_name or ''} {i.product_characteristic or i.process_characteristic or ''}"
                   f" · 控制方法 {i.control_method or '待核对'} · 反应计划 {i.reaction_plan or '待核对'}"
                   for i in rows if i.control_method or i.reaction_plan]
        relation = f"料号 {plan.part_no}" if plan.part_no and plan.part_no == row.part_no else "经关联 8D 的 PFMEA"
        if plan.fmea_ref_id:
            relation += f" · 引用 {current[plan.fmea_ref_id].document_no}"
        read.add("control_plan", plan.cp_id, f"{plan.document_no} v{plan.version}", plan.updated_at,
                 "\n".join([relation, *details]))
    for key in sorted(linked):
        doc = current[key]
        chains = _chains(doc.graph_data)
        if chains:
            read.add("fmea", doc.fmea_id, f"{doc.document_no} v{published[key][1]}", doc.updated_at,
                     "失效模式 ← 潜在原因（文件线索，需验证）\n" + "\n".join(chains[:10])
                     + ("\n仅列前 10 条，详见原单。" if len(chains) > 10 else ""))
