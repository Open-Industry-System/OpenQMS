import uuid
from collections import defaultdict
from datetime import date, datetime
from unicodedata import normalize

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrMeasurement, GrrResult, GrrStudy
from app.models.spc import InspectionCharacteristic
from app.services.gauge_service import validate_gauge_for_use

ACCEPTABLE_CONCLUSIONS = ("可接受", "acceptable")


async def _generate_study_no(db: AsyncSession) -> str:
    now = datetime.now()
    pattern = f"GRR-{now.year}"
    result = await db.execute(
        select(func.count()).where(GrrStudy.study_no.like(f"{pattern}-%"))
    )
    count = result.scalar() or 0
    return f"{pattern}-{count + 1:03d}"


async def list_studies(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    gauge_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
) -> tuple[list[GrrStudy], int]:
    query = select(GrrStudy)
    count_query = select(func.count()).select_from(GrrStudy)
    if status:
        query = query.where(GrrStudy.status == status)
        count_query = count_query.where(GrrStudy.status == status)
    if gauge_id:
        query = query.where(GrrStudy.gauge_id == gauge_id)
        count_query = count_query.where(GrrStudy.gauge_id == gauge_id)
    if factory_id:
        query = query.where(GrrStudy.factory_id == factory_id)
        count_query = count_query.where(GrrStudy.factory_id == factory_id)
    if allowed_product_line_codes:
        query = query.where(GrrStudy.product_line_code.in_(allowed_product_line_codes))
        count_query = count_query.where(GrrStudy.product_line_code.in_(allowed_product_line_codes))
    query = query.order_by(GrrStudy.created_at.desc()).offset(
        (page - 1) * page_size
    ).limit(page_size)
    items = (await db.execute(query)).scalars().all()
    total = (await db.execute(count_query)).scalar() or 0
    return list(items), total


async def get_study(db: AsyncSession, study_id: uuid.UUID, *, for_update: bool = False) -> GrrStudy | None:
    return await db.get(GrrStudy, study_id, with_for_update=for_update, populate_existing=for_update)


def require_editable(study: GrrStudy) -> None:
    if study.status == "completed":
        raise ValueError("已完成的 GR&R 研究保留原数据和结论，请新建研究进行复评。")


async def resolve_study_product_line(
    db: AsyncSession, factory_id: uuid.UUID, product_line: str | None,
    gauge_id: uuid.UUID | None, chart_id: uuid.UUID | None, characteristic_name: str,
) -> str | None:
    if gauge_id:
        gauge = await db.get(Gauge, gauge_id)
        if (
            gauge is None or gauge.factory_id != factory_id
            or (product_line and gauge.product_line_code not in (None, product_line))
        ):
            raise ValueError("量具不适用于研究的工厂及产品线。")
        product_line = product_line or gauge.product_line_code
    if chart_id:
        chart = await db.get(InspectionCharacteristic, chart_id)
        if (
            chart is None or chart.factory_id != factory_id
            or (product_line and chart.product_line != product_line)
            or chart.characteristic_name.strip() != characteristic_name.strip()
        ):
            raise ValueError("SPC 控制图的工厂、产品线或特性与研究不匹配。")
        product_line = chart.product_line
    return product_line


async def _check_calibration_evidence(db: AsyncSession, study: GrrStudy) -> None:
    if not study.gauge_id:
        raise ValueError("确认 GR&R 前必须关联有效量具及其校准证据。")
    await resolve_study_product_line(
        db, study.factory_id, study.product_line_code, study.gauge_id,
        study.spc_characteristic_id, study.characteristic_name,
    )
    await validate_gauge_for_use(db, study.gauge_id)
    entries = list(await db.scalars(select(GaugeCalibration).where(
        GaugeCalibration.gauge_id == study.gauge_id,
        GaugeCalibration.factory_id == study.factory_id,
        GaugeCalibration.calibration_date <= date.today(),
    ).order_by(GaugeCalibration.calibration_date.desc(), GaugeCalibration.created_at.desc())))
    if not entries or entries[0].result != "pass" or not entries[0].certificate_no:
        raise ValueError("确认 GR&R 前需要最新的合格校准证书。")
    study_date = study.study_date or study.created_at.date()
    if any(entry.result == "fail" and entry.calibration_date >= study_date for entry in entries):
        raise ValueError("研究后出现量具校准失败，请复核影响并重新开展研究。")


async def create_study(
    db: AsyncSession,
    title: str,
    method: str,
    gauge_id: uuid.UUID | None,
    characteristic_name: str,
    user_id: uuid.UUID,
    **kwargs,
) -> GrrStudy:
    if gauge_id:
        await validate_gauge_for_use(db, gauge_id)
    study_no = await _generate_study_no(db)
    study_id = uuid.uuid4()
    study = GrrStudy(
        study_id=study_id,
        study_no=study_no,
        title=title,
        method=method,
        gauge_id=gauge_id,
        characteristic_name=characteristic_name,
        created_by=user_id,
        **kwargs,
    )
    db.add(study)
    db.add(
        AuditLog(
            table_name="grr_studies",
            record_id=study_id,
            action="CREATE",
            changed_fields={
                "study_no": study_no,
                "title": title,
                "method": method,
            },
            operated_by=user_id,
        )
    )
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to create GRR study: {e}")
    await db.refresh(study)
    return study


async def update_study(
    db: AsyncSession, study: GrrStudy, user_id: uuid.UUID, **kwargs
) -> GrrStudy:
    require_editable(study)
    kwargs["product_line_code"] = await resolve_study_product_line(
        db, study.factory_id, study.product_line_code,
        kwargs.get("gauge_id") or study.gauge_id,
        kwargs.get("spc_characteristic_id") or study.spc_characteristic_id,
        kwargs.get("characteristic_name") or study.characteristic_name,
    )
    changed = {}
    for key, new_val in kwargs.items():
        if key in ("user_id",):
            continue
        old_val = getattr(study, key, None)
        if new_val is not None and new_val != old_val:
            changed[key] = {
                "before": str(old_val) if old_val is not None else None,
                "after": str(new_val) if new_val is not None else None,
            }
            setattr(study, key, new_val)
    if not changed:
        return study
    if changed.keys() - {"title"}:
        result = await get_result(db, study.study_id)
        if result:
            await db.delete(result)
    db.add(
        AuditLog(
            table_name="grr_studies",
            record_id=study.study_id,
            action="UPDATE",
            changed_fields=changed,
            operated_by=user_id,
        )
    )
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to update GRR study: {e}")
    await db.refresh(study)
    return study


async def delete_study(
    db: AsyncSession, study: GrrStudy, user_id: uuid.UUID
) -> None:
    require_editable(study)
    db.add(
        AuditLog(
            table_name="grr_studies",
            record_id=study.study_id,
            action="DELETE",
            changed_fields={
                "study_no": study.study_no,
                "title": study.title,
            },
            operated_by=user_id,
        )
    )
    await db.delete(study)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to delete GRR study: {e}")


async def upsert_measurements(
    db: AsyncSession, study_id: uuid.UUID, measurements: list[dict]
) -> list[GrrMeasurement]:
    study = await get_study(db, study_id, for_update=True)
    if not study:
        raise ValueError("GRR study not found")
    require_editable(study)
    keys = set()
    study_unit = normalize("NFKC", study.unit or "").strip()
    for row in measurements:
        evaluator, part, trial = row["appraiser_name"], row["part_no"], row["trial_no"]
        if not evaluator.strip() or not part.strip() or not 1 <= trial <= study.trial_count:
            raise ValueError("请核对测量人员、样件和测量轮次。")
        key = (evaluator, part, trial)
        if key in keys:
            raise ValueError("同一测量人员、样件及轮次不能重复录入。")
        keys.add(key)
        if row.get("unit") and normalize("NFKC", row["unit"]).strip() != study_unit:
            raise ValueError("读数单位与 GR&R 研究单位不一致。")
    study.status = "ongoing"
    result = await get_result(db, study_id)
    if result:
        await db.delete(result)
    existing = (
        await db.execute(
            select(GrrMeasurement).where(GrrMeasurement.study_id == study_id)
        )
    ).scalars().all()
    for m in existing:
        await db.delete(m)
    new_items = []
    for d in measurements:
        new_items.append(
            GrrMeasurement(
                study_id=study_id,
                appraiser_name=d["appraiser_name"],
                part_no=d["part_no"],
                trial_no=d["trial_no"],
                value=d["value"],
                factory_id=study.factory_id,
            )
        )
    for item in new_items:
        db.add(item)
    await db.commit()
    return new_items


def validate_crossed_design(study: GrrStudy, measurements: list[GrrMeasurement]) -> None:
    cells = defaultdict(set)
    for measurement in measurements:
        cells[(measurement.appraiser_name, measurement.part_no)].add(measurement.trial_no)
    evaluators = {evaluator for evaluator, _ in cells}
    parts = {part for _, part in cells}
    trials = set(range(1, study.trial_count + 1))
    expected_rows = study.appraiser_count * study.part_count * study.trial_count
    if (
        not trials or len(measurements) != expected_rows
        or len(evaluators) != study.appraiser_count or len(parts) != study.part_count
        or any(cells.get((evaluator, part)) != trials for evaluator in evaluators for part in parts)
    ):
        raise ValueError("GR&R 交叉试验数据不完整，请补齐每位人员对所有样件的测量轮次。")


async def get_measurements(
    db: AsyncSession, study_id: uuid.UUID
) -> list[GrrMeasurement]:
    result = await db.execute(
        select(GrrMeasurement)
        .where(GrrMeasurement.study_id == study_id)
        .order_by(
            GrrMeasurement.appraiser_name,
            GrrMeasurement.part_no,
            GrrMeasurement.trial_no,
        )
    )
    return list(result.scalars().all())


async def get_result(db: AsyncSession, study_id: uuid.UUID) -> GrrResult | None:
    result = await db.execute(
        select(GrrResult).where(GrrResult.study_id == study_id)
    )
    return result.scalar_one_or_none()


async def save_result(db: AsyncSession, result: GrrResult) -> GrrResult:
    existing = await get_result(db, result.study_id)
    if existing:
        await db.delete(existing)
        await db.flush()
    db.add(result)
    await db.commit()
    await db.refresh(result)
    return result


async def complete_study(
    db: AsyncSession, study: GrrStudy, user_id: uuid.UUID, accepted: bool
) -> GrrStudy:
    require_editable(study)
    result = await get_result(db, study.study_id)
    if not result:
        raise ValueError("Please compute results before completing the study.")
    if accepted:
        if result.conclusion == "条件接受":
            raise ValueError("条件接受需要记录适用范围、限制和复评条件。")
        if result.conclusion not in ACCEPTABLE_CONCLUSIONS:
            raise ValueError("该研究结果不可接受。")
        await _check_calibration_evidence(db, study)
    study.status = "completed"
    study.accepted_by = user_id if accepted else None
    db.add(
        AuditLog(
            table_name="grr_studies",
            record_id=study.study_id,
            action="TRANSITION",
            changed_fields={"status": "completed"},
            operated_by=user_id,
        )
    )
    await db.commit()
    await db.refresh(study)
    return study
