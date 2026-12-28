from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.authorized_upload import UPLOAD_SCHEMA, read_authorized_upload, reserve_upload
from app.core.deps import RequestScope, get_request_scope
from app.core.factory_scope import (
    check_factory_access,
    check_product_line_access,
    is_factory_visible,
    resolve_create_factory_id,
    validate_factory_invariant,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.spc import SampleBatch, SampleValue, SPCAlarm
from app.schemas.spc import ControlLimitSnapshotOut
from app.services import spc_report_service, spc_service

router = APIRouter(prefix="/api/spc", tags=["SPC"])


def _check_factory_access(entity, scope: RequestScope):
    if not is_factory_visible(entity.factory_id, scope):
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    if hasattr(entity, "product_line"):
        check_product_line_access(entity.product_line, scope)


async def _scoped_alarm(db: AsyncSession, alarm_id: UUID, scope: RequestScope):
    alarm = await db.get(SPCAlarm, alarm_id)
    if alarm is None:
        raise HTTPException(status_code=404, detail="Alarm not found")
    _check_factory_access(alarm, scope)
    chart = await spc_service.get_inspection_characteristic(db, alarm.ic_id)
    if chart is None or chart.factory_id != alarm.factory_id:
        raise HTTPException(status_code=404, detail="Alarm not found")
    _check_factory_access(chart, scope)
    return alarm, chart


# ============ Inspection Characteristics ============

@router.get("/measurement-sources")
async def list_measurement_sources(
    product_line: str = Query(..., min_length=1, max_length=50),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    for module in (Module.SPC, Module.PLANNING):
        if await get_user_permission(scope.user, module, db) < PermissionLevel.VIEW:
            raise HTTPException(403, "需要 SPC 与策划模块的查看权限")
    check_product_line_access(product_line, scope)
    factory_id = await resolve_create_factory_id(db, scope, product_line_code=product_line)
    check_factory_access(factory_id, scope)
    return await spc_service.list_approved_measurement_sources(db, factory_id, product_line)


@router.post("/inspection-characteristics", response_model=schemas.spc.InspectionCharacteristicOut)
async def create_ic(
    data: schemas.spc.InspectionCharacteristicCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    try:
        check_product_line_access(data.product_line, scope)
        factory_id = await resolve_create_factory_id(db, scope, product_line_code=data.product_line)
        check_factory_access(factory_id, scope)
        ic = await spc_service.create_inspection_characteristic(db, scope.user.user_id, data.model_dump(), factory_id=factory_id)
        await validate_factory_invariant(ic, db)
        await db.refresh(ic)
        return ic
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/inspection-characteristics", response_model=schemas.spc.InspectionCharacteristicListResponse)
async def list_ics(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    product_line: Optional[str] = None,
    process_name: Optional[str] = None,
    abnormal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")

    # Product line scope early return
    if scope.pl_scope.mode == "NONE":
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    items, total = await spc_service.list_inspection_characteristics(
        db, page=page, page_size=page_size, product_line=product_line, process_name=process_name,
        abnormal=abnormal,
        factory_id=scope.effective_factory_id,
        allowed_product_line_codes=scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None,
        allowed_factory_ids=scope.factory_scope.accessible_factory_ids,
    )
    return {
        "items": [schemas.spc.InspectionCharacteristicOut.model_validate(ic) for ic in items],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/inspection-characteristics/{ic_id}", response_model=schemas.spc.InspectionCharacteristicOut)
async def get_ic(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    return ic


@router.put("/inspection-characteristics/{ic_id}", response_model=schemas.spc.InspectionCharacteristicOut)
async def update_ic(
    ic_id: UUID,
    data: schemas.spc.InspectionCharacteristicUpdate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    changes = data.model_dump(exclude_unset=True)
    if "control_limits_locked" in changes:
        if level < PermissionLevel.APPROVE:
            raise HTTPException(status_code=403, detail="需要 SPC 模块的批准权限")
        if changes.pop("control_limits_locked") != ic.control_limits_locked:
            raise HTTPException(status_code=409, detail="请使用控制限的锁定或解锁操作。")
    try:
        ic = await spc_service.update_inspection_characteristic(
            db, scope.user.user_id, ic_id, changes,
        )
        return ic
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/inspection-characteristics/{ic_id}")
async def delete_ic(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        await spc_service.delete_inspection_characteristic(db, scope.user.user_id, ic_id)
        return {"message": "Deleted successfully"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/inspection-characteristics/{ic_id}/lock-limits")
async def lock_limits(
    ic_id: UUID,
    locked: bool = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 SPC 模块的批准权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        ic = await spc_service.lock_unlock_control_limits(db, scope.user.user_id, ic_id, locked)
        return ic
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ============ Samples ============

async def _sample_out(db: AsyncSession, batch: SampleBatch) -> schemas.spc.SampleBatchOut:
    values = await db.scalars(sa_select(SampleValue.value).where(
        SampleValue.batch_id == batch.batch_id,
    ).order_by(SampleValue.sequence_no))
    return schemas.spc.SampleBatchOut(
        batch_id=batch.batch_id, ic_id=batch.ic_id, batch_no=batch.batch_no, sampled_at=batch.sampled_at,
        subgroup_size=batch.subgroup_size, inspected_count=batch.inspected_count, defect_count=batch.defect_count,
        sample_record_id=batch.sample_record_id, created_at=batch.created_at, replaces_batch_id=batch.replaces_batch_id,
        values=[float(value) for value in values],
    )


@router.post("/inspection-characteristics/{ic_id}/samples", response_model=schemas.spc.SampleBatchOut)
async def add_samples(
    ic_id: UUID,
    data: schemas.spc.SampleBatchCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        batch = await spc_service.add_sample_batch(db, scope.user.user_id, ic_id, data.model_dump())
        return await _sample_out(db, batch)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/inspection-characteristics/{ic_id}/samples/{batch_id:uuid}")
async def get_sample(ic_id: UUID, batch_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 SPC 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if ic is None:
        raise HTTPException(404, "检验特性不存在")
    _check_factory_access(ic, scope)
    batch = await spc_service.fetch_sample_batch(db, ic, batch_id)
    if batch is None:
        raise HTTPException(404, "原始样本不存在")
    return await _sample_out(db, batch)


@router.post("/inspection-characteristics/{ic_id}/samples/{batch_id}/corrections")
async def correct_sample(
    ic_id: UUID, batch_id: UUID, data: schemas.spc.SPCCorrection,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.EDIT:
        raise HTTPException(403, "需要 SPC 模块的 EDIT 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if ic is None:
        raise HTTPException(404, "检验特性不存在")
    _check_factory_access(ic, scope)
    try:
        batch = await spc_service.correct_sample_batch(db, ic, batch_id, scope.user.user_id, data.model_dump())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _sample_out(db, batch)


@router.post("/inspection-characteristics/{ic_id}/samples/import", openapi_extra=UPLOAD_SCHEMA)
async def import_samples(
    ic_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(reserve_upload),
):
    from dataclasses import asdict

    from fastapi.responses import JSONResponse

    from app.services.excel_jobs import parse_upload
    from app.utils.excel import ExcelParseError

    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")

    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="inspection characteristic not found")
    _check_factory_access(ic, scope)

    raw = (await read_authorized_upload(request)).data

    if ic.chart_type in ("p", "np", "c", "u"):
        header_mapping = {"批次号*": "batch_no", "采样时间*": "sampled_at", "检验数": "inspected_count", "缺陷数": "defect_count"}
    else:
        header_mapping = {"批次号*": "batch_no", "采样时间*": "sampled_at"}
        for i in range(1, ic.subgroup_size + 1):
            header_mapping[f"样本值{i}"] = f"value_{i}"
    header_mapping.update({"采样记录标识": "sample_record_id", "单位": "unit", "设备": "equipment"})

    try:
        rows = await parse_upload(scope.user.user_id, raw, header_mapping, required_headers=["批次号*", "采样时间*"])
    except ExcelParseError as e:
        return JSONResponse(status_code=422, content={"imported_count": 0, "errors": [{"row": 0, "field": "", "message": str(e)}]})

    result = await spc_service.bulk_import_samples(db, ic, rows, scope.user.user_id)
    if result.errors:
        return JSONResponse(status_code=422, content={"imported_count": 0, "errors": [asdict(e) for e in result.errors]})
    return {"imported_count": result.imported_count, "errors": []}


@router.get("/inspection-characteristics/{ic_id}/samples/import-template")
async def download_sample_import_template(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    from app.utils.excel import create_template, excel_response

    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")

    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)

    if ic.chart_type in ("p", "np", "c", "u"):
        headers = ["批次号*", "采样时间*", "检验数", "缺陷数"]
        example = ["B001", "2026-05-28 10:00", "100", "3"]
    else:
        headers = ["批次号*", "采样时间*"] + [f"样本值{i}" for i in range(1, ic.subgroup_size + 1)]
        example = ["B001", "2026-05-28 10:00"] + ["10.5"] * ic.subgroup_size

    template_bytes = create_template(headers, "样本导入模板", example)
    filename = f"spc_samples_{ic.chart_type}_template.xlsx"
    return excel_response(template_bytes, filename)


@router.get("/inspection-characteristics/{ic_id}/chart-data")
async def get_chart_data(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        return await spc_service.get_chart_data(db, ic_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/inspection-characteristics/{ic_id}/capability", response_model=schemas.spc.CapabilityResponse)
async def get_capability(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        return await spc_service.calculate_capability(db, ic_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/inspection-characteristics/{ic_id}/report")
async def export_spc_report(ic_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 SPC 模块的 VIEW 权限")
    chart = await spc_service.get_inspection_characteristic(db, ic_id)
    if chart is None:
        raise HTTPException(404, "检验特性不存在")
    _check_factory_access(chart, scope)
    try:
        report = await spc_report_service.render_monitoring_report(db, ic_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(report, media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="spc-{ic_id}.md"'})


# ============ Alarms ============

async def _require_fmea_view(db, scope):
    if await get_user_permission(scope.user, Module.FMEA, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 FMEA 模块的 VIEW 权限")


async def _alarm_views(db, scope, ic, alarms):
    # Risk details are served only by the dedicated, permission-checked route.
    # Retain the list's confirmed indicator for viewers of that source.
    ids = {a.confirmed_fmea_id for a in alarms if a.confirmed_fmea_id}
    visible = set()
    if ids and await get_user_permission(scope.user, Module.FMEA, db) >= PermissionLevel.VIEW:
        visible = await spc_service.chart_fmea_ids(db, ic, ids)
    items = []
    for alarm in alarms:
        item = schemas.spc.SPCAlarmOut.model_validate(alarm)
        item.fmea_recommendations = None
        item.linked_fmea_node_id = None
        if alarm.confirmed_fmea_id not in visible:
            item.confirmed_fmea_id = item.confirmed_fmea_node_id = None
        items.append(item)
    return items


@router.get("/inspection-characteristics/{ic_id}/alarms", response_model=schemas.spc.SPCAlarmListResponse)
async def list_ic_alarms(
    ic_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    items, total = await spc_service.list_alarms(db, ic_id=ic_id, page=page, page_size=page_size)
    return {
        "items": await _alarm_views(db, scope, ic, items),
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/alarms/{alarm_id}/acknowledge", response_model=schemas.spc.SPCAlarmOut)
async def acknowledge_alarm(
    alarm_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    _, chart = await _scoped_alarm(db, alarm_id, scope)
    try:
        alarm = await spc_service.acknowledge_alarm(db, scope.user.user_id, alarm_id)
        return (await _alarm_views(db, scope, chart, [alarm]))[0]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/alarms/{alarm_id}/create-capa")
async def create_capa_from_alarm(
    alarm_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 CREATE 权限")
    if await get_user_permission(scope.user, Module.CAPA, db) < PermissionLevel.CREATE:
        raise HTTPException(status_code=403, detail="需要 CAPA 模块的 CREATE 权限")
    alarm, _ = await _scoped_alarm(db, alarm_id, scope)
    if alarm.confirmed_fmea_id or alarm.confirmed_fmea_node_id:
        await _require_fmea_view(db, scope)
    try:
        capa = await spc_service.create_capa_from_alarm(db, scope.user.user_id, alarm_id)
        return {"capa_id": capa.report_id, "document_number": capa.document_no}
    except PermissionError as exc:
        raise HTTPException(403, "无权关联 FMEA") from exc
    except LookupError as exc:
        raise HTTPException(404, "目标 FMEA 不存在") from exc
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/alarms/{alarm_id}/reaction")
async def get_alarm_reaction(alarm_id: UUID, db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope)):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.VIEW:
        raise HTTPException(403, "需要 SPC 模块的 VIEW 权限")
    alarm, chart = await _scoped_alarm(db, alarm_id, scope)
    batch = await spc_service.fetch_sample_batch(db, chart, alarm.batch_id) if alarm.batch_id else None
    return {
        "alarm": (await _alarm_views(db, scope, chart, [alarm]))[0],
        "plans": alarm.reaction["plans"] if alarm.reaction else await spc_service.published_alarm_reaction_plans(db, chart),
        "batch_no": batch.batch_no if batch else None,
    }


@router.post("/alarms/{alarm_id}/reaction", response_model=schemas.spc.SPCAlarmOut)
async def record_alarm_reaction(
    alarm_id: UUID, request: schemas.spc.SPCReactionRequest,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.EDIT:
        raise HTTPException(403, "需要 SPC 模块的 EDIT 权限")
    _, chart = await _scoped_alarm(db, alarm_id, scope)
    try:
        alarm = await spc_service.record_alarm_reaction(db, alarm_id, scope.user.user_id, request)
        return (await _alarm_views(db, scope, chart, [alarm]))[0]
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/alarms/{alarm_id}/close", response_model=schemas.spc.SPCAlarmOut)
async def close_alarm(
    alarm_id: UUID, request: schemas.spc.SPCAlarmReview,
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.APPROVE:
        raise HTTPException(403, "需要 SPC 模块的批准权限")
    _, chart = await _scoped_alarm(db, alarm_id, scope)
    try:
        alarm = await spc_service.review_alarm_reaction(db, alarm_id, scope.user.user_id, request)
        return (await _alarm_views(db, scope, chart, [alarm]))[0]
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# ============ FMEA Match Recommendations ============

@router.get("/alarms/{alarm_id}/fmea-recommendations", response_model=schemas.spc.FMEAMatchResponse)
async def get_fmea_recommendations(
    alarm_id: UUID,
    force: bool = Query(False, description="强制重新匹配，忽略缓存"),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """获取 SPC 告警的 FMEA 失效模式推荐。"""
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    await _require_fmea_view(db, scope)
    alarm, ic = await _scoped_alarm(db, alarm_id, scope)

    if alarm.fmea_recommendations is not None and not force:
        recommendations = await spc_service.score_fmea_matches(db, ic, alarm.fmea_recommendations)
    else:
        recommendations = await spc_service.match_fmea_for_alarm(db, alarm)

    await _require_fmea_view(db, scope)
    recommendations = await spc_service.current_alarm_recommendations(db, ic, recommendations)
    confirmed = alarm.confirmed_fmea_id
    if confirmed and confirmed not in await spc_service.chart_fmea_ids(db, ic, {confirmed}):
        confirmed = None
    return {
        "alarm_id": str(alarm_id),
        "ic_code": ic.ic_code,
        "process_name": ic.process_name,
        "characteristic_name": ic.characteristic_name,
        "recommendations": recommendations,
        "has_confirmed": bool(confirmed and alarm.confirmed_fmea_node_id),
        "confirmed_fmea_id": str(confirmed) if confirmed else None,
        "confirmed_fmea_node_id": alarm.confirmed_fmea_node_id if confirmed else None,
        "confirmed_fmea_version_id": await spc_service.confirmed_alarm_fmea_version(db, alarm) if confirmed else None,
    }


@router.post("/alarms/{alarm_id}/confirm-fmea")
async def confirm_fmea_association(
    alarm_id: UUID,
    req: schemas.spc.ConfirmFMEARequest,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    """用户确认 FMEA 关联。"""
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 EDIT 权限")
    await _require_fmea_view(db, scope)
    _, ic = await _scoped_alarm(db, alarm_id, scope)
    try:
        await spc_service.confirm_alarm_fmea(db, alarm_id, ic, scope.user.user_id, req.fmea_id, req.node_id)
    except PermissionError as exc:
        raise HTTPException(403, "无权关联 FMEA") from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"success": True}


# ============ Control Limit Snapshots ============

@router.get(
    "/inspection-characteristics/{ic_id}/snapshots",
    response_model=List[ControlLimitSnapshotOut],
)
async def get_snapshots(
    ic_id: UUID,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 spc 模块的 VIEW 权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        return await spc_service.list_snapshots(db, ic_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch(
    "/inspection-characteristics/{ic_id}/snapshots/{snapshot_id}/activate",
    response_model=ControlLimitSnapshotOut,
)
async def activate_snapshot(
    ic_id: UUID,
    snapshot_id: UUID,
    change_reason: str = Query(..., min_length=1, max_length=500),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    level = await get_user_permission(scope.user, Module.SPC, db)
    if level < PermissionLevel.APPROVE:
        raise HTTPException(status_code=403, detail="需要 SPC 模块的批准权限")
    ic = await spc_service.get_inspection_characteristic(db, ic_id)
    if not ic:
        raise HTTPException(status_code=404, detail="Inspection characteristic not found")
    _check_factory_access(ic, scope)
    try:
        return await spc_service.activate_snapshot(db, scope.user.user_id, ic_id, snapshot_id, change_reason)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ============ External Ingestion ============

@router.post("/spc-data-ingestion")
async def ingest_data(
    data: schemas.spc.ExternalDataIngestion,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.SPC, db) < PermissionLevel.EDIT:
        raise HTTPException(403, "需要 SPC 模块的 EDIT 权限")
    try:
        batch = await spc_service.ingest_external_data(db, scope, data)
        return {"batch_id": batch.batch_id, "message": "Data ingested successfully"}
    except LookupError as exc:
        raise HTTPException(404, "检验特性不存在") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
