import uuid
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.bias import BiasMeasurement, BiasResult, BiasStudy
from app.models.gauge import Gauge, GaugeCalibration
from app.models.spc import InspectionCharacteristic
from app.services.gauge_service import validate_gauge_for_use
from app.services.spc_service import get_spc_measurements_for_msa


async def _generate_study_no(db: AsyncSession) -> str:
    now = datetime.now()
    pattern = f"BIAS-{now.year}"
    result = await db.execute(
        select(func.count()).where(BiasStudy.study_no.like(f"{pattern}-%"))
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
) -> tuple[list[BiasStudy], int]:
    query = select(BiasStudy)
    count_query = select(func.count()).select_from(BiasStudy)
    if status:
        query = query.where(BiasStudy.status == status)
        count_query = count_query.where(BiasStudy.status == status)
    if gauge_id:
        query = query.where(BiasStudy.gauge_id == gauge_id)
        count_query = count_query.where(BiasStudy.gauge_id == gauge_id)
    if factory_id:
        query = query.where(BiasStudy.factory_id == factory_id)
        count_query = count_query.where(BiasStudy.factory_id == factory_id)
    if allowed_product_line_codes:
        query = query.where(BiasStudy.product_line_code.in_(allowed_product_line_codes))
        count_query = count_query.where(BiasStudy.product_line_code.in_(allowed_product_line_codes))
    query = query.order_by(BiasStudy.created_at.desc()).offset(
        (page - 1) * page_size
    ).limit(page_size)
    items = (await db.execute(query)).scalars().all()
    total = (await db.execute(count_query)).scalar() or 0
    return list(items), total


async def get_study(db: AsyncSession, study_id: uuid.UUID, *, for_update: bool = False) -> BiasStudy | None:
    return await db.get(BiasStudy, study_id, with_for_update=for_update, populate_existing=for_update)


def require_editable(study: BiasStudy) -> None:
    if study.status not in {"draft", "ongoing"}:
        raise ValueError("待复核或已完成的偏倚研究保留原始数据和计算结果。")


async def require_scoped_sources(
    db: AsyncSession, factory_id: uuid.UUID, product_line: str | None,
    gauge_id: uuid.UUID | None, chart_id: uuid.UUID | None,
) -> None:
    if gauge_id:
        gauge = await db.get(Gauge, gauge_id)
        if gauge is None or gauge.factory_id != factory_id or (
            gauge.product_line_code is not None and gauge.product_line_code != product_line
        ):
            raise ValueError("量具不在偏倚研究的工厂和产品线范围内。")
    if chart_id:
        chart = await db.get(InspectionCharacteristic, chart_id)
        if chart is None or chart.factory_id != factory_id or chart.product_line != product_line:
            raise ValueError("SPC 控制图不在偏倚研究的工厂和产品线范围内。")


async def create_study(
    db: AsyncSession,
    title: str,
    gauge_id: uuid.UUID | None,
    characteristic_name: str,
    user_id: uuid.UUID,
    **kwargs,
) -> BiasStudy:
    await require_scoped_sources(db, kwargs["factory_id"], kwargs.get("product_line_code"), gauge_id, kwargs.get("spc_characteristic_id"))
    if gauge_id:
        await validate_gauge_for_use(db, gauge_id)
    study_no = await _generate_study_no(db)
    study_id = uuid.uuid4()
    study = BiasStudy(
        study_id=study_id,
        study_no=study_no,
        title=title,
        gauge_id=gauge_id,
        characteristic_name=characteristic_name,
        created_by=user_id,
        **kwargs,
    )
    db.add(study)
    db.add(
        AuditLog(
            table_name="bias_studies",
            record_id=study_id,
            action="CREATE",
            changed_fields={"study_no": study_no, "title": title},
            operated_by=user_id,
        )
    )
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to create bias study: {e}")
    await db.refresh(study)
    return study


async def update_study(
    db: AsyncSession, study: BiasStudy, user_id: uuid.UUID, **kwargs
) -> BiasStudy:
    require_editable(study)
    await require_scoped_sources(
        db, study.factory_id, study.product_line_code,
        kwargs.get("gauge_id") or study.gauge_id,
        kwargs.get("spc_characteristic_id") or study.spc_characteristic_id,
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
        await _clear_result(db, study.study_id)
    db.add(
        AuditLog(
            table_name="bias_studies",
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
        raise ValueError(f"failed to update bias study: {e}")
    await db.refresh(study)
    return study


async def delete_study(
    db: AsyncSession, study: BiasStudy, user_id: uuid.UUID
) -> None:
    require_editable(study)
    db.add(
        AuditLog(
            table_name="bias_studies",
            record_id=study.study_id,
            action="DELETE",
            changed_fields={"study_no": study.study_no, "title": study.title},
            operated_by=user_id,
        )
    )
    await db.delete(study)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to delete bias study: {e}")


async def upsert_measurements(
    db: AsyncSession, study_id: uuid.UUID, measurements: list[dict]
) -> list[BiasMeasurement]:
    study = await get_study(db, study_id, for_update=True)
    if not study:
        raise ValueError("bias study not found")
    require_editable(study)
    sequences = {item["sequence_no"] for item in measurements}
    if len(sequences) != len(measurements) or any(number < 1 for number in sequences):
        raise ValueError("偏倚研究的读数序号须为唯一正整数。")
    study.status = "ongoing"
    await _clear_result(db, study_id)
    existing = (
        await db.execute(
            select(BiasMeasurement).where(BiasMeasurement.study_id == study_id)
        )
    ).scalars().all()
    for m in existing:
        await db.delete(m)
    new_items = []
    for d in measurements:
        new_items.append(
            BiasMeasurement(
                study_id=study_id,
                value=d["value"],
                sequence_no=d["sequence_no"],
                factory_id=study.factory_id,
            )
        )
    for item in new_items:
        db.add(item)
    await db.commit()
    return new_items


async def get_measurements(
    db: AsyncSession, study_id: uuid.UUID
) -> list[BiasMeasurement]:
    result = await db.execute(
        select(BiasMeasurement)
        .where(BiasMeasurement.study_id == study_id)
        .order_by(BiasMeasurement.sequence_no)
    )
    return list(result.scalars().all())


async def get_result(db: AsyncSession, study_id: uuid.UUID) -> BiasResult | None:
    result = await db.execute(
        select(BiasResult).where(BiasResult.study_id == study_id)
    )
    return result.scalar_one_or_none()


async def _clear_result(db: AsyncSession, study_id: uuid.UUID) -> None:
    existing = await get_result(db, study_id)
    if existing:
        await db.delete(existing)


async def save_result(db: AsyncSession, result: BiasResult, user_id: uuid.UUID) -> BiasResult:
    existing = await get_result(db, result.study_id)
    if existing:
        await db.delete(existing)
        await db.flush()
    db.add(result)
    await db.flush()
    db.add(AuditLog(
        table_name="bias_results", record_id=result.result_id, action="COMPUTE",
        changed_fields={"rule": "BIAS-R1", "method": "Student t, two-sided 95%"},
        operated_by=user_id, factory_id=result.factory_id,
    ))
    await db.commit()
    await db.refresh(result)
    return result


async def submit_for_review(db: AsyncSession, study: BiasStudy, user_id: uuid.UUID) -> BiasStudy:
    require_editable(study)
    result = await get_result(db, study.study_id)
    if result is None:
        raise ValueError("完成偏倚计算后才能提交复核。")
    study.status = "review"
    db.add(AuditLog(
        table_name="bias_studies", record_id=study.study_id, action="SUBMIT_REVIEW",
        changed_fields={"status": "review", "result_id": str(result.result_id)},
        operated_by=user_id, factory_id=study.factory_id,
    ))
    await db.commit()
    await db.refresh(study)
    return study


async def complete_study(
    db: AsyncSession, study: BiasStudy, user_id: uuid.UUID, accepted: bool, reference_record: str | None = None,
) -> BiasStudy:
    if study.status != "review":
        raise ValueError("只有已提交复核的偏倚研究可以确认结论。")
    result = await get_result(db, study.study_id)
    if result is None:
        raise ValueError("研究缺少提交复核时的计算结果。")
    evidence = {"status": "completed", "accepted": accepted, "result_id": str(result.result_id)}
    if accepted:
        if result.conclusion != "可接受":
            raise ValueError("该计算结果尚未达到偏倚研究的可接受条件。")
        if not reference_record or not (study.unit or "").strip() or not study.gauge_id:
            raise ValueError("确认通过须有参考值溯源记录、单位及量具。")
        gauge = await db.get(Gauge, study.gauge_id, with_for_update=True)
        if gauge is None:
            raise ValueError("用于确认的量具不存在。")
        await require_scoped_sources(db, study.factory_id, study.product_line_code, study.gauge_id, study.spc_characteristic_id)
        await validate_gauge_for_use(db, study.gauge_id)
        calibration = await db.scalar(select(GaugeCalibration).where(
            GaugeCalibration.gauge_id == gauge.gauge_id,
            GaugeCalibration.factory_id == study.factory_id,
            GaugeCalibration.calibration_date <= date.today(),
        ).order_by(GaugeCalibration.calibration_date.desc(), GaugeCalibration.created_at.desc()).limit(1))
        if calibration is None or calibration.result != "pass" or not (calibration.certificate_no or "").strip() or (
            calibration.next_calibration_date is not None and calibration.next_calibration_date < date.today()
        ):
            raise ValueError("确认通过须有量具的有效校准证书。")
        evidence.update({
            "reference_record": reference_record, "gauge_no": gauge.gauge_no,
            "calibration_id": str(calibration.calibration_id), "certificate_no": calibration.certificate_no,
        })
    study.status = "completed"
    study.accepted_by = user_id if accepted else None
    db.add(
        AuditLog(
            table_name="bias_studies",
            record_id=study.study_id,
            action="REVIEW_BIAS",
            changed_fields={**evidence, "reviewed_at": datetime.now(UTC).isoformat()},
            operated_by=user_id,
            factory_id=study.factory_id,
        )
    )
    await db.commit()
    await db.refresh(study)
    return study


async def populate_measurements_from_spc(
    db: AsyncSession,
    study_id: uuid.UUID,
    user_id: uuid.UUID,
    limit: int | None = None,
) -> list[BiasMeasurement]:
    """Auto-populate bias study measurements from linked SPC characteristic data.

    Uses the study's spc_characteristic_id to extract SampleValue data
    and create BiasMeasurement records. Existing measurements are replaced.
    """
    study = await get_study(db, study_id, for_update=True)
    if not study:
        raise ValueError("bias study not found")
    if not study.spc_characteristic_id:
        raise ValueError("study has no linked SPC characteristic")
    require_editable(study)
    await require_scoped_sources(db, study.factory_id, study.product_line_code, study.gauge_id, study.spc_characteristic_id)

    # Extract SPC sample measurements
    spc_data = await get_spc_measurements_for_msa(
        db, study.spc_characteristic_id, limit=limit
    )
    if not spc_data:
        raise ValueError("no SPC sample data found for the linked characteristic")

    # Clear existing measurements
    existing = (
        await db.execute(
            select(BiasMeasurement).where(BiasMeasurement.study_id == study_id)
        )
    ).scalars().all()
    for m in existing:
        await db.delete(m)
    await _clear_result(db, study_id)

    # Create new measurements from SPC data
    new_items = []
    for i, spc_measurement in enumerate(spc_data):
        new_items.append(
            BiasMeasurement(
                study_id=study_id,
                value=spc_measurement["value"],
                sequence_no=i + 1,
                factory_id=study.factory_id,
            )
        )
    for item in new_items:
        db.add(item)

    study.status = "ongoing"
    db.add(AuditLog(
        table_name="bias_studies",
        record_id=study_id,
        action="POPULATE_FROM_SPC",
        changed_fields={
            "spc_characteristic_id": str(study.spc_characteristic_id),
            "measurement_count": len(new_items),
        },
        operated_by=user_id,
    ))
    await db.commit()
    return new_items
