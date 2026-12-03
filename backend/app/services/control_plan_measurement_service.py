"""Resolve measurement evidence for control-plan rows within their plan scope."""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING
from unicodedata import normalize

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrResult, GrrStudy
from app.models.spc import InspectionCharacteristic
from app.models.special_characteristic import SpecialCharacteristic
from app.services.grr_service import ACCEPTABLE_CONCLUSIONS
if TYPE_CHECKING:
    from app.services.cp_validation.rule_engine import ValidationFinding


MEASUREMENT_LINK_FIELDS = ("gauge_id", "spc_chart_id")
_UNIT_SUFFIX = re.compile(r"\d\s*([a-zA-Zμ°%][a-zA-Zμ0-9°%·/^-]*)\s*$")


def _unit(value: str | None) -> str:
    return normalize("NFKC", value or "").strip()


def specification_unit(specification: str | None) -> str | None:
    match = _UNIT_SUFFIX.search(_unit(specification))
    return match[1] if match else None


def _characteristics(item: ControlPlanItem) -> set[str]:
    return {
        value.strip()
        for value in (item.product_characteristic, item.process_characteristic)
        if value and value.strip()
    }


async def _scoped_charts(
    db: AsyncSession, cp: ControlPlan, product_line: str, ids: set[uuid.UUID],
) -> dict[uuid.UUID, InspectionCharacteristic]:
    if not ids:
        return {}
    charts = await db.scalars(select(InspectionCharacteristic).where(
        InspectionCharacteristic.ic_id.in_(ids),
        InspectionCharacteristic.factory_id == cp.factory_id,
        InspectionCharacteristic.product_line == product_line,
    ))
    return {chart.ic_id: chart for chart in charts}


async def check_measurement_links(
    db: AsyncSession,
    cp: ControlPlan,
    product_line: str,
    links: list[dict[str, uuid.UUID | None]],
) -> None:
    invalid = await unavailable_measurement_links(db, cp, product_line, links)
    if invalid["gauge_id"]:
        raise ValueError("量具不存在或不适用于控制计划的工厂及产品线。")
    if invalid["spc_chart_id"]:
        raise ValueError("SPC 控制图不存在或不适用于控制计划的工厂及产品线。")


async def unavailable_measurement_links(
    db: AsyncSession,
    cp: ControlPlan,
    product_line: str,
    links: list[dict[str, uuid.UUID | None]],
) -> dict[str, set[uuid.UUID]]:
    gauge_ids = {row["gauge_id"] for row in links if row["gauge_id"] is not None}
    if gauge_ids:
        gauges = await db.scalars(select(Gauge.gauge_id).where(
            Gauge.gauge_id.in_(gauge_ids),
            Gauge.factory_id == cp.factory_id,
            or_(Gauge.product_line_code.is_(None), Gauge.product_line_code == product_line),
        ))
        gauge_ids -= set(gauges)

    chart_ids = {row["spc_chart_id"] for row in links if row["spc_chart_id"] is not None}
    chart_ids.difference_update(await _scoped_charts(db, cp, product_line, chart_ids))
    return {"gauge_id": gauge_ids, "spc_chart_id": chart_ids}


async def measure_plan_evidence(
    db: AsyncSession, cp: ControlPlan, items: list[ControlPlanItem],
) -> tuple[dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]], list[ValidationFinding], list[str]]:
    """Return matching study/result IDs, review findings, and release blockers."""
    from app.services.cp_validation.rule_engine import ValidationFinding

    if not items:
        return {}, [], []

    traces = await db.execute(select(
        SpecialCharacteristic.cp_item_id, SpecialCharacteristic.msa_study_id,
    ).where(
        SpecialCharacteristic.cp_item_id.in_([item.item_id for item in items]),
        SpecialCharacteristic.factory_id == cp.factory_id,
        SpecialCharacteristic.product_line_code == cp.product_line_code,
    ))
    linked_studies = defaultdict(set)
    for item_id, study_id in traces:
        linked_studies[item_id].add(study_id)

    charts = await _scoped_charts(db, cp, cp.product_line_code, {
        item.spc_chart_id for item in items if item.spc_chart_id is not None
    })
    studies_by_gauge = defaultdict(list)
    gauge_ids = {item.gauge_id for item in items if item.gauge_id is not None}
    if gauge_ids:
        calibration_failed_after_study = select(GaugeCalibration.calibration_id).where(
            GaugeCalibration.gauge_id == GrrStudy.gauge_id,
            GaugeCalibration.factory_id == cp.factory_id,
            GaugeCalibration.result == "fail",
            GaugeCalibration.calibration_date >= func.coalesce(GrrStudy.study_date, func.date(GrrStudy.created_at)),
            GaugeCalibration.calibration_date <= date.today(),
        ).exists()
        studies = await db.execute(select(GrrStudy, GrrResult.result_id).join(
            Gauge, Gauge.gauge_id == GrrStudy.gauge_id,
        ).join(GrrResult, GrrResult.study_id == GrrStudy.study_id).where(
            GrrStudy.gauge_id.in_(gauge_ids),
            Gauge.factory_id == cp.factory_id,
            or_(Gauge.product_line_code.is_(None), Gauge.product_line_code == cp.product_line_code),
            Gauge.status == "active",
            or_(Gauge.next_calibration_date.is_(None), Gauge.next_calibration_date >= date.today()),
            GrrStudy.factory_id == cp.factory_id,
            or_(GrrStudy.product_line_code.is_(None), GrrStudy.product_line_code == cp.product_line_code),
            GrrResult.factory_id == cp.factory_id,
            GrrStudy.status == "completed",
            GrrStudy.accepted_by.is_not(None),
            GrrResult.conclusion.in_(ACCEPTABLE_CONCLUSIONS),
            ~calibration_failed_after_study,
        ).order_by(GrrResult.created_at.desc(), GrrResult.result_id.desc()))
        for study, result_id in studies:
            studies_by_gauge[study.gauge_id].append((study, result_id))

    evidence, findings, blockers = {}, [], []
    for item in items:
        names = _characteristics(item)
        unit = specification_unit(item.specification_tolerance)
        study_ids = linked_studies.get(item.item_id, set())
        required = bool(study_ids) and (unit is not None or study_ids != {None})
        declared_studies = study_ids - {None}
        label = item.characteristic_no or item.step_no or str(item.item_id)
        chart = charts.get(item.spc_chart_id)
        chart_matches = chart is not None and chart.characteristic_name.strip() in names
        if item.spc_chart_id and not chart_matches:
            findings.append(ValidationFinding(
                rule_id="R006", severity="warning", category="consistency",
                title="SPC 控制图与控制项不匹配",
                description=f"请核对控制项 {label} 的特性、工厂、产品线及控制图的数据来源。",
                stable_key=str(item.item_id), key_content="spc_context_mismatch", item_id=str(item.item_id),
            ))
        if chart_matches:
            names = {chart.characteristic_name.strip()}
        if unit and (item.spc_chart_id is None or chart_matches):
            for study, result_id in studies_by_gauge[item.gauge_id]:
                if (
                    (not declared_studies or study.study_id in declared_studies)
                    and study.characteristic_name.strip() in names
                    and _unit(study.unit) == unit
                    and (study.spc_characteristic_id is None or study.spc_characteristic_id == item.spc_chart_id)
                ):
                    evidence[item.item_id] = (study.study_id, result_id)
                    break
        if (item.gauge_id or required) and item.item_id not in evidence:
            message = f"控制项 {label} 缺少已确认的 MSA 研究。请核对量具、特性、单位和适用范围。"
            findings.append(ValidationFinding(
                rule_id="R005", severity="error" if required else "warning", category="completeness",
                title="MSA 测量能力证据待补", description=message,
                stable_key=str(item.item_id), key_content="msa_evidence_pending", item_id=str(item.item_id),
            ))
            if required:
                blockers.append(message)

    return evidence, findings, blockers
