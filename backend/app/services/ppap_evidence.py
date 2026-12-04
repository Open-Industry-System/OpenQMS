"""Validate the production evidence attached to a PPAP material."""

import math
import uuid
from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bias import BiasStudy
from app.models.control_plan_version import ControlPlanVersion
from app.models.fmea_version import FMEAVersion
from app.models.gauge import Gauge
from app.models.mes import MESProductionOrder
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch
from app.models.supplier import SupplierPPAPElement, SupplierPPAPSubmission


async def _record(db: AsyncSession, model, identifier):
    try:
        key = uuid.UUID(str(identifier))
    except (TypeError, ValueError):
        return None
    return await db.get(model, key)


def _scope(ppap: SupplierPPAPSubmission, record, line: str = "product_line_code") -> bool:
    return bool(record and record.factory_id == ppap.factory_id and getattr(record, line) == ppap.product_line_code)


def _required(values: dict, keys: tuple[str, ...], label: str) -> None:
    if any(not values.get(key) for key in keys):
        raise ValueError(f"{label}缺少受控证据字段")


def validate_waiver(ppap: SupplierPPAPSubmission, element: SupplierPPAPElement, waiver: dict | None) -> None:
    if not waiver:
        raise ValueError("客户要求的材料必须附有客户豁免凭证")
    _required(waiver, ("reference", "customer_name", "authorized_by", "part_no", "drawing_revision", "scope", "valid_until"), "客户豁免")
    if waiver["drawing_revision"] != ppap.drawing_revision:
        raise ValueError("客户豁免的图纸版本不一致")
    if (waiver["customer_name"] != ppap.customer_name or waiver["part_no"] != ppap.part_no
            or waiver["scope"] != element.element_name.split(" (", 1)[0]):
        raise ValueError("客户豁免与客户、零件及材料范围不一致")
    try:
        expires = date.fromisoformat(waiver["valid_until"])
    except (TypeError, ValueError):
        raise ValueError("客户豁免缺少有效日期") from None
    if expires < datetime.now(UTC).date():
        raise ValueError("客户豁免已过期")


async def _production_samples(db: AsyncSession, ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    if evidence.get("sample_origin") != "production":
        raise ValueError("样件必须来自量产条件下的真实试生产")
    order = await _record(db, MESProductionOrder, evidence.get("order_id"))
    if not _scope(ppap, order) or order.product_model != ppap.part_no or order.order_no != evidence.get("batch_no") or order.status != "completed":
        raise ValueError("生产样件与完成的试产工单或批次不一致")
    production = (ppap.review_data or {}).get("manufacturing_scope") or {}
    raw = order.mes_raw_data or {}
    tool = raw.get("tool") or raw.get("tool_id")
    if not tool or evidence.get("tool") != tool or (production.get("tool") and tool != production["tool"]):
        raise ValueError("试产工装不一致")
    cavities, required = evidence.get("cavities"), production.get("cavities") or raw.get("cavities")
    if not isinstance(cavities, list) or not required or any(value not in cavities or value not in (raw.get("cavities") or []) for value in required):
        raise ValueError("试产样件没有覆盖所有量产型腔")
    if order.actual_qty is None or order.actual_qty <= 0 or evidence.get("actual_qty") != order.actual_qty:
        raise ValueError("试产样件的产量与工单实际数量不一致")
    if (evidence.get("process_version") != order.process_route
            or evidence.get("manufacturing_site") != (ppap.review_data or {}).get("manufacturing_site")
            or not isinstance(evidence.get("sample_ids"), list) or not evidence["sample_ids"]):
        raise ValueError("试产工艺、制造地点或样件追溯不一致")


async def _plan(db: AsyncSession, ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    version = await _record(db, ControlPlanVersion, evidence.get("control_plan_version_id"))
    if not version or version.factory_id != ppap.factory_id or version.change_type != "approve":
        raise ValueError("控制计划仍为草稿或待评审，不能作为证据")
    header = version.header_snapshot
    if (header.get("drawing_rev") != ppap.drawing_revision or header.get("part_no") != ppap.part_no
            or header.get("product_line_code") != ppap.product_line_code):
        raise ValueError("控制计划图纸或零件范围不一致")
    pfmea = await _record(db, FMEAVersion, evidence.get("pfmea_version_id"))
    if not pfmea or version.source_fmea_version_id != pfmea.version_id or pfmea.change_type != "approve":
        raise ValueError("控制计划与批准的 PFMEA 来源版本不一致")
    requested = evidence.get("characteristic_ids")
    available = {item["characteristic_no"] for item in version.items_snapshot if item.get("step_no") == evidence.get("operation") and item.get("characteristic_no")}
    if not isinstance(requested, list) or not requested or any(item not in available for item in requested):
        raise ValueError("控制计划证据缺少所引用的工序特性")


async def _msa(db: AsyncSession, ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    study = await _record(db, BiasStudy, evidence.get("study_id"))
    gauge = await _record(db, Gauge, evidence.get("gauge_id"))
    if not _scope(ppap, gauge) or not _scope(ppap, study) or study.gauge_id != gauge.gauge_id:
        raise ValueError("量具或量测研究范围不一致")
    try:
        evaluated_at = (ppap.submission_date or datetime.now(UTC).date())
        valid = gauge.next_calibration_date and gauge.next_calibration_date >= evaluated_at
    except (TypeError, ValueError):
        valid = False
    if gauge.status != "active" or not valid:
        raise ValueError("试产量具校准失效")
    if (not study.accepted_by or study.status not in {"accepted", "completed"} or evidence.get("status") != "accepted"
            or evidence.get("unit") != study.unit or not evidence.get("method") or "通止" in evidence["method"]):
        raise ValueError("量测方法或研究结论与计量特性不一致")


async def _process_study(db: AsyncSession, ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    if evidence.get("customer_authorization"):
        _required(evidence, ("characteristic_id", "batch_no", "criterion_version", "criterion", "inspected_count"), "计数符合性")
        if type(evidence["inspected_count"]) is not int or evidence["inspected_count"] <= 0 or evidence.get("nonconforming_count") != 0:
            raise ValueError("须有适用的计数符合性结果")
        return
    chart = await _record(db, InspectionCharacteristic, evidence.get("spc_characteristic_id"))
    batch = await _record(db, SampleBatch, evidence.get("batch_id"))
    limit = await _record(db, ControlLimitSnapshot, evidence.get("control_limit_version_id"))
    if (not _scope(ppap, chart, "product_line") or not batch or batch.ic_id != chart.ic_id or batch.factory_id != ppap.factory_id
            or batch.batch_no != evidence.get("batch_no") or batch.is_locked
            or (ppap.trial_batch_no and ppap.trial_batch_no != batch.batch_no)):
        raise ValueError("能力研究必须引用本次试产批次的有效样本")
    try:
        start, end = [datetime.fromisoformat(stamp) for stamp in evidence["sample_window"]]
        window_matches = start <= batch.sampled_at <= end
    except (KeyError, TypeError, ValueError):
        window_matches = False
    if not window_matches:
        raise ValueError("能力研究样本不在已声明的试产窗口")
    if (not limit or limit.ic_id != chart.ic_id or limit.factory_id != ppap.factory_id or not limit.is_locked
            or evidence.get("status") != "accepted"):
        raise ValueError("初始过程能力待评估或尚未采用冻结控制限")


def _measurements(ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    if evidence.get("drawing_revision") != ppap.drawing_revision:
        raise ValueError("尺寸报告的图纸版本不一致")
    rows = evidence.get("measurements")
    if not isinstance(rows, list) or not rows:
        raise ValueError("尺寸报告缺少逐个样件的实际测量")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("尺寸数据格式不正确")
        _required(row, ("dimension", "sample_id", "unit", "limits"), "尺寸报告")
        limits, value = row["limits"], row.get("value")
        if (not isinstance(limits, list) or len(limits) != 2
                or not all(type(item) in (int, float) and math.isfinite(item) for item in [*limits, value])):
            raise ValueError("尺寸报告缺少数值或规格界限")
        if not limits[0] <= value <= limits[1]:
            raise ValueError("尺寸实测有超限样件")


async def _purchased(db: AsyncSession, ppap: SupplierPPAPSubmission, evidence: dict) -> None:
    approved = await _record(db, SupplierPPAPSubmission, evidence.get("approval_id"))
    if (evidence.get("record_type") != "ppap" or not _scope(ppap, approved) or not approved.approved_by
            or approved.status != "approved" or approved.submission_direction != "inbound"
            or str(approved.supplier_id) != evidence.get("supplier_id") or approved.part_no != evidence.get("part_no")
            or approved.drawing_revision != evidence.get("drawing_revision")):
        raise ValueError("外购件必须关联适用供应商与零件的正式批准")


async def validate_material(db: AsyncSession, ppap: SupplierPPAPSubmission, element: SupplierPPAPElement, evidence: dict) -> None:
    if element.element_no == 14:
        await _production_samples(db, ppap, evidence)
    elif element.element_no == 7:
        await _plan(db, ppap, evidence)
    elif element.element_no == 8:
        await _msa(db, ppap, evidence)
    elif element.element_no == 11:
        await _process_study(db, ppap, evidence)
    elif element.element_no == 9:
        _measurements(ppap, evidence)
    elif element.element_no == 10:
        _required(evidence, ("method", "report_no", "laboratory", "specification_version", "sample_id"), "性能报告")
        if not isinstance(evidence.get("lab_scope"), list) or evidence["method"] not in evidence["lab_scope"]:
            raise ValueError("实验室资质不覆盖该性能试验方法")
    elif element.element_no == 16 and evidence.get("approval_id"):
        await _purchased(db, ppap, evidence)
