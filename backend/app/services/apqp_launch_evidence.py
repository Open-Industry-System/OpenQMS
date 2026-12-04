"""Verify APQP trial and launch evidence against the underlying records."""

import math
import uuid
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.apqp import APQPProject
from app.models.control_plan_version import ControlPlanVersion
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrResult, GrrStudy
from app.models.mes import MESProductionOrder, MESScrapRecord
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch
from app.models.supplier import SupplierPPAPElement, SupplierPPAPSubmission
from app.models.user import User
from app.services import spc_service
from app.services.apqp_participants import active_participant


def _uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


async def _record(db: AsyncSession, model, value):
    identifier = _uuid(value)
    return await db.get(model, identifier) if identifier else None


def _fields(data, *names: str) -> bool:
    return isinstance(data, dict) and all(data.get(name) for name in names)


def _same_scope(project: APQPProject, record, line_field: str = "product_line_code") -> bool:
    return bool(record and record.factory_id == project.factory_id
                and getattr(record, line_field) == project.product_line_code)


def _check_project_scope(project: APQPProject, scope: dict) -> None:
    context = project.plan_data or {}
    field_names = {"part_no": "零件", "drawing_revision": "图纸版本", "manufacturing_site": "制造地点"}
    for key, label in field_names.items():
        if not _fields(scope, key) or (context.get(key) and scope[key] != context[key]):
            raise ValueError(f"证据的{label}须与项目范围一致")


async def _verified_trial(db: AsyncSession, project: APQPProject, scope: dict, trial: dict) -> tuple[MESProductionOrder, dict]:
    if not _fields(trial, "order_id", "batch_no", "drawing_revision", "required_process_route", "required_tool_id",
                   "minimum_good_units_per_hour", "sample_ids"):
        raise ValueError("缺少真实试产工单、批次、工装或产能准则")
    order = await _record(db, MESProductionOrder, trial["order_id"])
    if not _same_scope(project, order) or order.product_model != scope["part_no"]:
        raise ValueError("试产工单与工厂、产品线或零件范围不符")
    raw = order.mes_raw_data or {}
    if (order.status != "completed" or raw.get("run_kind") != "production_trial"
            or raw.get("batch_no") != trial["batch_no"] or not order.started_at or not order.completed_at):
        raise ValueError("须关联已完成的真实试产批次")
    minutes = (order.completed_at - order.started_at).total_seconds() / 60
    if (minutes <= 0 or raw.get("drawing_revision") != scope["drawing_revision"]
            or trial["drawing_revision"] != scope["drawing_revision"] or raw.get("sample_ids") != trial["sample_ids"]
            or order.process_route != trial["required_process_route"]):
        raise ValueError("试产范围、图纸或样品追溯记录与要求不符")
    if raw.get("tool_id") != trial["required_tool_id"]:
        raise ValueError("试产实际工装与要求不符")
    scrap = (await db.scalars(select(MESScrapRecord).where(
        MESScrapRecord.order_id == order.order_id, MESScrapRecord.connection_id == order.connection_id,
        MESScrapRecord.factory_id == project.factory_id, MESScrapRecord.product_line_code == project.product_line_code,
        MESScrapRecord.recorded_at.between(order.started_at, order.completed_at),
    ))).all()
    actual = order.actual_qty or 0
    if actual <= 0 or not scrap or any(item.total_qty != actual or item.defect_qty < 0 for item in scrap):
        raise ValueError("试产批次缺少一致的总产量和报废记录")
    good = actual - sum(item.defect_qty for item in scrap)
    rate = good * 60 / minutes
    target = trial["minimum_good_units_per_hour"]
    if type(target) not in (float, int) or not math.isfinite(target) or target <= 0 or good < 0 or rate < target:
        raise ValueError("试产产能未达到项目合格件产能门槛")
    return order, trial | {"good_quantity": good, "window_hours": minutes / 60, "good_units_per_hour": rate}


async def _active_factory_user(db: AsyncSession, project: APQPProject, user_id) -> User | None:
    identifier = _uuid(user_id)
    return await active_participant(db, identifier, project.factory_id, project.product_line_code) if identifier else None


async def _customer_release(db: AsyncSession, project: APQPProject, scope: dict, evidence: dict, batch_no: str) -> str:
    version = evidence.get("customer_requirements_version")
    project_version = (project.plan_data or {}).get("customer_requirement_version")
    if not version or (project_version and project_version != version):
        raise ValueError("请提供本项目受控客户要求版本")
    if evidence.get("customer_approval_required") is False:
        release = evidence.get("internal_release")
        if (not _fields(release, "criterion_version", "evidence_id", "approved_by", "approved_at")
                or release["criterion_version"] != version
                or any(release.get(key) != scope[key] for key in ("part_no", "drawing_revision", "manufacturing_site"))
                or not await _active_factory_user(db, project, release["approved_by"])):
            raise ValueError("缺少本项目范围的受控内部批准")
        _timestamp(release["approved_at"], "内部批准时间")
        return release["evidence_id"]
    decision = evidence.get("customer_decision")
    submission = await _record(db, SupplierPPAPSubmission, project.ppap_submission_id)
    if (evidence.get("customer_approval_required") is not True or not _same_scope(project, submission)
            or submission.status != "approved" or not submission.approved_by or not submission.approved_at
            or not _fields(decision, "receipt_no", "production_scope")
            or decision.get("status") != "approved"
            or _uuid(decision.get("submission_id")) != submission.submission_id
            or decision.get("submission_revision") != submission.revision):
        raise ValueError("须关联当前 PPAP 版本的客户正式批准和回执")
    if decision.get("customer_name") != project.customer_name or submission.customer_name != project.customer_name:
        raise ValueError("PPAP 客户与项目客户不一致")
    if decision.get("part_no") != scope["part_no"] or submission.part_no != scope["part_no"]:
        raise ValueError("PPAP 批准的零件与项目范围不一致")
    if decision.get("drawing_revision") != scope["drawing_revision"] or submission.drawing_revision != scope["drawing_revision"]:
        raise ValueError("PPAP 批准的图纸版本不一致")
    if decision.get("manufacturing_site") != scope["manufacturing_site"]:
        raise ValueError("PPAP 批准的制造地点不一致")
    if submission.trial_batch_no != batch_no or submission.customer_requirement_version != version:
        raise ValueError("PPAP 试产批次或客户要求版本不一致")
    if submission.review_data is not None:
        official = submission.review_data.get("customer_decision") or {}
        if (official.get("status") != "approved" or official.get("revision") != submission.revision
                or not official.get("receipt_reference") or not official.get("recorded_by")
                or any(official.get(key) != decision.get(key) for key in (
                    "receipt_no", "production_scope", "customer_name", "part_no", "drawing_revision", "manufacturing_site"
                ))):
            raise ValueError("PPAP 客户正式批准必须来自已登记的客户决定")
        return f"{submission.ppap_no} V{submission.revision} 正式批准"
    receipt = await _record(db, SupplierPPAPElement, decision.get("evidence_id"))
    if (not receipt or receipt.submission_id != submission.submission_id or receipt.element_no not in (3, 99)
            or receipt.status != "approved" or not receipt.reviewed_by or not receipt.reviewed_at
            or not (receipt.file_url or receipt.evidence_filename) or receipt.source_version != decision["receipt_no"]
            or receipt.evidence_revision != submission.revision):
        raise ValueError("PPAP 客户正式批准缺少当前版本已审核的回执")
    return f"{submission.ppap_no} V{submission.revision} 正式批准"


async def _verified_msa(db: AsyncSession, project: APQPProject, msa: dict, trial: MESProductionOrder) -> GrrStudy:
    if not _fields(msa, "study_id", "gauge_id", "operation", "characteristic_id", "method", "unit", "expiry_date"):
        raise ValueError("缺少对应特性的量具和 MSA 记录")
    gauge = await _record(db, Gauge, msa["gauge_id"])
    study = await _record(db, GrrStudy, msa["study_id"])
    if not _same_scope(project, gauge) or not _same_scope(project, study) or study.gauge_id != gauge.gauge_id:
        raise ValueError("量具与 MSA 研究不在同一项目范围")
    result = await db.scalar(select(GrrResult).where(GrrResult.study_id == study.study_id, GrrResult.factory_id == project.factory_id))
    used_at = trial.completed_at.date()
    calibration = await db.scalar(select(GaugeCalibration).where(
        GaugeCalibration.gauge_id == gauge.gauge_id, GaugeCalibration.factory_id == project.factory_id,
        GaugeCalibration.calibration_date <= trial.started_at.date(),
    ).order_by(GaugeCalibration.calibration_date.desc(), GaugeCalibration.created_at.desc()).limit(1))
    if (gauge.status != "active" or not calibration or calibration.result not in {"pass", "passed"}
            or not calibration.next_calibration_date or calibration.next_calibration_date < used_at):
        raise ValueError("量具校准在试产时失效或过期")
    if (not result or result.conclusion not in {"acceptable", "可接受"} or not study.accepted_by
            or study.status not in {"completed", "accepted"} or not study.study_date or study.study_date > used_at
            or study.unit != msa["unit"]):
        raise ValueError("MSA 必须提供有效且已接受的量测结论")
    try:
        valid_until = date.fromisoformat(msa["expiry_date"])
    except (ValueError, TypeError):
        raise ValueError("MSA 缺少有效日期") from None
    if valid_until < used_at or valid_until > calibration.next_calibration_date:
        raise ValueError("MSA 有效期已过期或超过量具校准期")
    return study


def _chart_matches(chart: InspectionCharacteristic, operation: str, characteristic: str) -> bool:
    return (chart.process_name.split(" ", 1)[0] == operation
            and chart.characteristic_name.split(" ", 1)[0] == characteristic)


async def _sample(db: AsyncSession, project: APQPProject, evidence: dict, trial: MESProductionOrder) -> tuple[InspectionCharacteristic, SampleBatch]:
    chart = await _record(db, InspectionCharacteristic, evidence.get("spc_characteristic_id"))
    batch = await _record(db, SampleBatch, evidence.get("batch_id"))
    if (not _same_scope(project, chart, "product_line") or not batch or batch.ic_id != chart.ic_id
            or batch.factory_id != project.factory_id or batch.is_locked
            or batch.batch_no != evidence.get("batch_no") or batch.batch_no != trial.mes_raw_data["batch_no"]
            or not trial.started_at <= batch.sampled_at <= trial.completed_at
            or not _chart_matches(chart, evidence.get("operation"), evidence.get("characteristic_id"))):
        raise ValueError("SPC 测量记录与试产批次、工序或特性不一致")
    return chart, batch


async def _capability(db: AsyncSession, project: APQPProject, evidence: dict, msa: dict,
                      study: GrrStudy, trial: MESProductionOrder, plan: ControlPlanVersion) -> dict:
    chart, batch = await _sample(db, project, evidence, trial)
    if (study.spc_characteristic_id != chart.ic_id or evidence.get("operation") != msa["operation"]
            or evidence.get("characteristic_id") != msa["characteristic_id"] or chart.unit != msa["unit"]
            or msa["method"] != next((i.get("evaluation_method") for i in plan.items_snapshot
                                      if i.get("step_no") == msa["operation"] and i.get("characteristic_no") == msa["characteristic_id"]), None)):
        raise ValueError("SPC 与 MSA 未覆盖同一控制计划工序特性")
    limit = await _record(db, ControlLimitSnapshot, evidence.get("control_limit_version_id"))
    result = await spc_service.calculate_capability(db, chart.ic_id)
    criterion = result.get("criterion") or {}
    groups = await spc_service.active_sample_groups(db, chart.ic_id)
    if not groups:
        raise ValueError("初始过程能力待评估，缺少计量样本")
    sample_records = (await db.scalars(select(SampleBatch).where(SampleBatch.batch_id.in_(groups)))).all()
    if (not limit or not limit.is_locked or not limit.is_active or limit.ic_id != chart.ic_id
            or limit.factory_id != project.factory_id or limit.control_plan_version_id != str(plan.version_id)
            or result["source"]["limit_snapshot_id"] != limit.snapshot_id
            or any(row.batch_no != batch.batch_no or not trial.started_at <= row.sampled_at <= trial.completed_at for row in sample_records)
            or not criterion.get("index") or criterion.get("version") != evidence.get("criterion_version")
            or evidence.get("status") != "accepted" or result["status"] != "达标"):
        raise ValueError("初始过程能力待评估或未达到适用的 SPC 准则")
    index = criterion["index"]
    return evidence | {"capability_index": index.upper(), "value": result[index],
                       "spec_upper": float(chart.spec_upper) if chart.spec_upper is not None else None}


async def _attribute(db: AsyncSession, project: APQPProject, evidence: dict, trial: MESProductionOrder) -> dict:
    chart, batch = await _sample(db, project, evidence, trial)
    criterion = chart.capability_criterion or {}
    if (chart.chart_type not in {"p", "np"} or not batch.inspected_count or batch.defect_count != 0
            or criterion.get("method") != "batch_conformance" or criterion.get("version") != evidence.get("criterion_version")
            or not criterion.get("customer_authorization") or criterion.get("customer_authorization") != evidence.get("customer_authorization")):
        raise ValueError("计数特性缺少经授权的批次符合性依据")
    return {key: value for key, value in evidence.items() if key not in {"capability_index", "value"}} | {
        "inspected_count": batch.inspected_count, "nonconforming_count": batch.defect_count,
    }


async def _product_result(db: AsyncSession, project: APQPProject, evidence: dict, scope: dict,
                          trial: MESProductionOrder, element_no: int, label: str) -> str:
    result = await _record(db, SupplierPPAPElement, evidence.get("evidence_id"))
    submission = await _record(db, SupplierPPAPSubmission, result.submission_id) if result else None
    if (not _same_scope(project, submission) or submission.part_no != scope["part_no"]
            or submission.customer_name != project.customer_name or submission.trial_batch_no != trial.mes_raw_data["batch_no"]
            or submission.drawing_revision != scope["drawing_revision"] or evidence.get("drawing_revision") != scope["drawing_revision"]
            or result.element_no != element_no or result.status != "approved" or evidence.get("status") != "accepted"
            or not (result.file_url or result.evidence_filename) or result.evidence_revision != submission.revision):
        raise ValueError(f"缺少当前试产批次和图纸版本已批准的{label}结果")
    return result.source_version or result.element_name


async def verify_trial(db: AsyncSession, project: APQPProject, evidence: dict,
                       plan: ControlPlanVersion, references: list) -> None:
    scope = evidence.get("project_scope") or {}
    _check_project_scope(project, scope)
    if plan.header_snapshot.get("part_no") != scope["part_no"] or plan.header_snapshot.get("drawing_rev") != scope["drawing_revision"]:
        raise ValueError("控制计划的零件与图纸版本和试产不一致")
    if str(plan.version_id) != evidence.get("control_plan_version_id"):
        raise ValueError("缺少适用的已批准控制计划版本")
    trial, evidence["trial"] = await _verified_trial(db, project, scope, evidence.get("trial"))
    release = await _customer_release(db, project, scope, evidence, trial.mes_raw_data["batch_no"])
    msa = evidence.get("msa") or {}
    study = await _verified_msa(db, project, msa, trial)
    evidence["initial_capability"] = await _capability(db, project, evidence.get("initial_capability") or {}, msa, study, trial, plan)
    if evidence.get("attribute_conformance"):
        evidence["attribute_conformance"] = await _attribute(db, project, evidence["attribute_conformance"], trial)
    references.extend([trial.mes_raw_data["batch_no"], study.study_no, release])
    for key, no, label in (("dimensional_report", 9, "尺寸"), ("performance_report", 10, "性能")):
        references.append(await _product_result(db, project, evidence.get(key) or {}, scope, trial, no, label))


def _timestamp(value, label: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.utcoffset() is not None:
            return timestamp
    except (ValueError, TypeError):
        pass
    raise ValueError(f"{label}须包含有效时间和时区")


async def _safe_launch(db: AsyncSession, project: APQPProject, launch: dict) -> dict | None:
    if launch.get("required") is False and _fields(launch, "approved_applicability_reference"):
        return None
    minimum, observations = launch.get("minimum_consecutive_passing_batches"), launch.get("observations")
    if (launch.get("required") is not True or not _fields(launch, "approved_plan_reference")
            or type(minimum) is not int or minimum <= 0 or not isinstance(observations, list) or len(observations) < minimum):
        raise ValueError("Safe Launch 加强控制缺少足够的连续批次记录")
    ids = [_uuid(item.get("batch_id")) if isinstance(item, dict) else None for item in observations]
    if None in ids or len(set(ids)) != len(ids):
        raise ValueError("Safe Launch 批次记录缺失或重复")
    first = await db.get(SampleBatch, ids[0])
    chart = await _record(db, InspectionCharacteristic, first.ic_id) if first else None
    if not _same_scope(project, chart, "product_line") or chart.chart_type not in {"p", "np"}:
        raise ValueError("Safe Launch 需引用适用工序的计数监控记录")
    batches = (await db.scalars(select(SampleBatch).where(
        SampleBatch.ic_id == chart.ic_id, SampleBatch.factory_id == project.factory_id,
        SampleBatch.sampled_at >= first.sampled_at, SampleBatch.is_locked.is_(False),
    ).order_by(SampleBatch.sampled_at, SampleBatch.created_at, SampleBatch.batch_id))).all()
    if [batch.batch_id for batch in batches] != ids:
        raise ValueError("Safe Launch 批次须连续且包括最新记录")
    failures = [index for index, batch in enumerate(batches) if not batch.inspected_count or batch.defect_count != 0]
    last_failure = failures[-1] if failures else -1
    if len(batches) - last_failure - 1 < minimum:
        raise ValueError("Safe Launch 缺少规定数量的连续合格批次")
    if failures and (not _fields(launch, "corrective_action", "recovery_evidence", "recovery_verified_by")
                     or _uuid(launch.get("recovered_after_batch_id")) != batches[last_failure].batch_id
                     or not await _active_factory_user(db, project, launch["recovery_verified_by"])):
        raise ValueError("Safe Launch 失败批次需要处置及独立恢复验证")
    if launch.get("customer_confirmation_required") and not _fields(launch.get("customer_confirmation"), "reference", "received_at"):
        raise ValueError("缺少客户确认的 Safe Launch 退出记录")
    return {"basis_batch_ids": [str(batch.batch_id) for batch in batches[-minimum:]],
            "basis_batch_numbers": [batch.batch_no for batch in batches[-minimum:]]}


async def verify_launch(db: AsyncSession, project: APQPProject, evidence: dict,
                        plan: ControlPlanVersion, references: list) -> None:
    launch = evidence.get("safe_launch") or {}
    exit_record = await _safe_launch(db, project, launch)
    handoff = evidence.get("handoff") or {}
    _check_project_scope(project, handoff)
    if (str(plan.version_id) != handoff.get("production_control_plan_version_id")
            or plan.header_snapshot.get("drawing_rev") != handoff["drawing_revision"]
            or plan.header_snapshot.get("part_no") != handoff["part_no"]
            or plan.header_snapshot.get("phase") != "production"):
        raise ValueError("移交须使用当前批准的量产控制计划版本")
    if not _fields(handoff, "work_instructions_version", "reaction_plan_version", "traceability_reference", "training_record"):
        raise ValueError("缺少量产移交所需的受控工作资料")
    acceptance = handoff.get("acceptance")
    if (not _fields(acceptance, "receiver_id", "received_at", "production_team")
            or not await _active_factory_user(db, project, acceptance["receiver_id"])):
        raise ValueError("量产移交缺少生产团队接收确认")
    _timestamp(acceptance["received_at"], "移交接收时间")
    if any(risk.get("status") != "closed" for risk in handoff.get("open_blocking_risks", [])):
        raise ValueError("存在尚未关闭的量产阻断风险")
    for action in handoff.get("transferred_actions", []):
        if (not _fields(action, "reference", "task_link", "owner_id", "due_date")
                or not await _active_factory_user(db, project, action["owner_id"])):
            raise ValueError("交接任务缺少可追溯任务、责任人或期限")
    metrics = handoff.get("launch_metrics")
    if not isinstance(metrics, list) or not metrics or any(not _fields(metric, "name", "source") or "measure" not in metric for metric in metrics):
        raise ValueError("量产指标缺少可追溯的数据来源")
    evidence.pop("safe_launch_exit", None)
    if exit_record:
        evidence["safe_launch_exit"] = exit_record
        references.extend(exit_record["basis_batch_numbers"])
    references.append(handoff["work_instructions_version"])
