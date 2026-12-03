import re
from datetime import UTC, date, datetime
from decimal import Decimal
from math import isfinite
from unicodedata import normalize

from sqlalchemy import func, or_, select

from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrResult, GrrStudy
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inspection_template import IqcTemplateItem
from app.schemas.iqc import IqcJudgmentMeasurementEvidence, IqcMeasurementGaugeOption
from app.services.gauge_service import validate_gauge_for_use
from app.services.grr_service import ACCEPTABLE_CONCLUSIONS


LENGTH_IN_MM = {"μm": Decimal("0.001"), "mm": Decimal(1), "cm": Decimal(10), "m": Decimal(1000), "in": Decimal("25.4")}
NUMBER = r"[+\-]?\d+(?:\.\d+)?"
GAUGE_RANGE = re.compile(rf"^\s*({NUMBER})\s*(?:-|–|—|~|至)\s*({NUMBER})\s*(\S+)\s*$")


def _unit(value: str) -> str:
    return normalize("NFKC", value).strip().casefold()


def _convert(value: Decimal, from_unit: str, to_unit: str) -> Decimal:
    source, target = _unit(from_unit), _unit(to_unit)
    if source == target:
        return value
    if source not in LENGTH_IN_MM or target not in LENGTH_IN_MM:
        raise ValueError("实测单位不能换算为规格单位")
    return value * LENGTH_IN_MM[source] / LENGTH_IN_MM[target]


def within_spec(value: Decimal, item: IqcInspectionItem) -> bool:
    return (item.spec_lower is None or value >= Decimal(str(item.spec_lower))) and (
        item.spec_upper is None or value <= Decimal(str(item.spec_upper))
    )


def effective_value(measurement: IqcItemMeasurement) -> float | None:
    if measurement.evidence and measurement.evidence.get("normalized_value") is not None:
        return measurement.evidence["normalized_value"]
    return measurement.measured_value


def failed_sample(measurement: IqcItemMeasurement, item: IqcInspectionItem) -> bool:
    if measurement.attribute_result == "fail":
        return True
    value = effective_value(measurement)
    return item.inspect_type == "variable" and value is not None and (
        not isfinite(value) or not within_spec(Decimal(str(value)), item)
    )


async def measurement_gauges(db, inspection: IqcInspection, search: str | None) -> list[IqcMeasurementGaugeOption]:
    query = select(Gauge.gauge_id, Gauge.gauge_no, Gauge.name).where(
        Gauge.factory_id == inspection.factory_id, Gauge.status == "active",
        or_(Gauge.product_line_code.is_(None), Gauge.product_line_code == inspection.product_line_code),
        or_(Gauge.next_calibration_date.is_(None), Gauge.next_calibration_date >= date.today()),
    )
    if search:
        query = query.where(or_(Gauge.gauge_no.ilike(f"%{search}%"), Gauge.name.ilike(f"%{search}%")))
    return [IqcMeasurementGaugeOption(**row) for row in (
        await db.execute(query.order_by(Gauge.gauge_no, Gauge.gauge_id).limit(100))
    ).mappings()]


async def _recorded_gauge(db, inspection, gauge_id, measured_at):
    gauge = await db.get(Gauge, gauge_id)
    if gauge is None or gauge.factory_id != inspection.factory_id or (
        gauge.product_line_code is not None and gauge.product_line_code != inspection.product_line_code
    ):
        raise ValueError("量具不存在或超出本厂线范围")
    await validate_gauge_for_use(db, gauge_id)
    calibration = await db.scalar(select(GaugeCalibration).where(
        GaugeCalibration.gauge_id == gauge_id, GaugeCalibration.factory_id == inspection.factory_id,
        GaugeCalibration.calibration_date <= measured_at.date(),
    ).order_by(GaugeCalibration.calibration_date.desc(), GaugeCalibration.created_at.desc(), GaugeCalibration.calibration_id.desc()).limit(1))
    if calibration is None or calibration.result != "pass" or not (calibration.certificate_no or "").strip():
        raise ValueError("量具缺少在实测日期有效的校准合格凭证")
    expiries = [expiry for expiry in (calibration.next_calibration_date, gauge.next_calibration_date) if expiry is not None]
    if not expiries or min(expiries) < measured_at.date():
        raise ValueError("量具的校准在实测时已过期或无法核实有效期")
    match = GAUGE_RANGE.fullmatch(normalize("NFKC", gauge.measuring_range or ""))
    if not match:
        raise ValueError("量具缺少可核对的上下量程与单位")
    return gauge, calibration, min(expiries), match.groups()


async def _verified_msa(db, inspection, item, gauge_id, certificate_id, spec_unit, measured_at):
    if certificate_id is None:
        raise ValueError("本项须关联已批准且适用的 MSA 证据")
    accepted = await db.execute(select(GrrStudy, GrrResult).join(GrrResult, GrrResult.study_id == GrrStudy.study_id).where(
        or_(GrrStudy.study_id == certificate_id, GrrResult.result_id == certificate_id),
        GrrStudy.gauge_id == gauge_id, GrrStudy.factory_id == inspection.factory_id, GrrResult.factory_id == inspection.factory_id,
        or_(GrrStudy.product_line_code.is_(None), GrrStudy.product_line_code == inspection.product_line_code),
        GrrStudy.status == "completed", GrrStudy.accepted_by.is_not(None), GrrResult.conclusion.in_(ACCEPTABLE_CONCLUSIONS),
        GrrResult.created_at <= measured_at, or_(GrrStudy.study_date.is_(None), GrrStudy.study_date <= measured_at.date()),
        ~select(GaugeCalibration.calibration_id).where(
            GaugeCalibration.gauge_id == gauge_id, GaugeCalibration.factory_id == inspection.factory_id,
            GaugeCalibration.result == "fail", GaugeCalibration.calibration_date <= measured_at.date(),
            GaugeCalibration.calibration_date >= func.coalesce(GrrStudy.study_date, func.date(GrrStudy.created_at)),
        ).exists(),
    ))
    row = accepted.first()
    if row is None:
        raise ValueError("本项须关联已批准且适用的 MSA 证据")
    study, result = row
    if (_unit(study.unit or "") != _unit(spec_unit) or study.characteristic_name.strip() != item.item_name.strip()
            or study.tolerance_lower != item.spec_lower or study.tolerance_upper != item.spec_upper):
        raise ValueError("MSA 证据与本项的特性、单位或规格限不一致")
    return result.result_id


async def record_measurements(db, inspection, item, measurements, user_id) -> list[IqcItemMeasurement]:
    now = datetime.now(UTC)
    samples = []
    for values in measurements:
        metadata = {key: values[key] for key in ("sample_id", "position", "defects") if values.get(key)}
        metadata.update({"recorded_at": now.isoformat(), "recorded_by": str(user_id)})
        value = values.get("measured_value")
        result = values.get("attribute_result")
        gauge_id, raw_unit = values.get("gauge_id"), values.get("unit")
        required, msa_id = values.get("requires_msa", False), values.get("msa_certificate_id")
        if item.inspect_type == "variable":
            if value is None or not isfinite(value):
                raise ValueError(f"检验项 {item.item_name} 缺少有效实测读数")
            normalized = Decimal(str(value))
            if gauge_id is not None:
                gauge, calibration, expiry, (minimum, maximum, gauge_unit) = await _recorded_gauge(db, inspection, gauge_id, now)
                raw_unit = raw_unit or gauge_unit
                in_gauge_units = _convert(normalized, raw_unit, gauge_unit)
                if not Decimal(minimum) <= in_gauge_units <= Decimal(maximum):
                    raise ValueError("实测读数超过量具校准量程")
                spec_unit = item.spec_unit
                if not spec_unit and item.template_item_id:
                    template_item = await db.get(IqcTemplateItem, item.template_item_id)
                    if (template_item and template_item.factory_id == inspection.factory_id
                            and template_item.template_id == inspection.template_id
                            and (template_item.spec_lower, template_item.spec_upper) == (item.spec_lower, item.spec_upper)):
                        spec_unit = template_item.unit
                if not spec_unit or (item.spec_lower is None and item.spec_upper is None):
                    raise ValueError("计量项缺少已核实的规格单位或规格限")
                normalized = _convert(normalized, raw_unit, spec_unit)
                if not isfinite(float(normalized)):
                    raise ValueError("实测换算结果无法记录")
                msa_result_id = await _verified_msa(db, inspection, item, gauge_id, msa_id, spec_unit, now) if required or msa_id else None
                metadata.update({
                    "unit": raw_unit, "normalized_unit": spec_unit, "normalized_value": float(normalized),
                    "gauge_id": str(gauge_id), "gauge_no": gauge.gauge_no, "calibration_id": str(calibration.calibration_id),
                    "calibration_reference": calibration.certificate_no, "calibration_valid_until": expiry.isoformat(),
                    "requires_msa": required, "msa_certificate_id": str(msa_id) if msa_id else None,
                    "msa_result_id": str(msa_result_id) if msa_result_id else None,
                })
            elif raw_unit or required or msa_id:
                raise ValueError("具名单位或 MSA 的实测记录必须关联实际使用的量具")
            result = "pass" if within_spec(normalized, item) else "fail"
        elif gauge_id or raw_unit or required or msa_id:
            raise ValueError("量具或 MSA 凭证只能关联实际计量项")
        elif metadata.get("defects"):
            result = "fail"
        if result not in {"pass", "fail"}:
            raise ValueError(f"检验项 {item.item_name} 缺少样件判定")
        samples.append(IqcItemMeasurement(
            item_id=item.item_id, factory_id=inspection.factory_id, sequence_no=values.get("sequence_no", 1),
            measured_value=value, attribute_result=result, remark=values.get("remark"), evidence=metadata,
        ))
    return samples


def validate_measurement_evidence(inspection: IqcInspection, declarations: list[IqcJudgmentMeasurementEvidence]) -> None:
    items = {item.item_id: item for item in inspection.items}
    seen = set()
    for declaration in declarations:
        item = items.get(declaration.item_id)
        if item is None or item.inspect_type != "variable" or not item.measurements or declaration.item_id in seen:
            raise ValueError("量具或 MSA 证据须对应本检验单实际记录的计量项")
        seen.add(declaration.item_id)
        for row in item.measurements:
            recorded = row.evidence or {}
            if (recorded.get("gauge_id") != str(declaration.gauge_id) or not recorded.get("calibration_id")
                    or recorded.get("normalized_value") is None):
                raise ValueError("正式判定引用的量具须与实测时使用并记录的量具一致")
            if declaration.requires_msa or declaration.msa_certificate_id:
                if (declaration.msa_certificate_id is None or not recorded.get("msa_result_id")
                        or recorded.get("msa_certificate_id") != str(declaration.msa_certificate_id)):
                    raise ValueError("正式判定引用的 MSA 须与有效实测记录一致")
