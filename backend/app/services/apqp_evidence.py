"""Resolve and validate the evidence that APQP reviews can authorize."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.apqp import APQPProject
from app.models.control_plan_version import ControlPlanVersion
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.supplier import SupplierPPAPSubmission
from app.services import apqp_launch_evidence


PLANNING_ITEMS = {
    "customer_requirements": "已评审客户要求", "quality_target": "质量目标", "delivery_target": "交付目标",
    "feasibility": "可行性评审", "special_characteristic_source": "特殊特性来源", "initial_bom": "初始物料清单",
    "initial_flow": "初始流程", "risk_owner": "风险责任人", "supplier_risk": "供应商风险措施",
}
TRIAL_READINESS = {
    "process_flow": "受控流程图", "work_instruction": "作业指导书", "tooling_readiness": "工装验证",
    "operator_training": "人员培训", "traceability_check": "批次追溯", "supplier_readiness": "供应商试产准备",
    "error_proofing": "防错验证", "measurement_plan": "量测方案",
}


def evidence_for(project: APQPProject, phase: int) -> dict:
    return (project.plan_data or {}).get("phase_evidence", {}).get(str(phase)) or {}


def uses_structured_workflow(project: APQPProject) -> bool:
    return bool((project.plan_data or {}).keys() - {"review_conditions", "change_review"})


def require_evidence(values: dict, required: dict[str, str]) -> None:
    missing = []
    for key, label in required.items():
        value = values.get(key)
        if (not value or (isinstance(value, str) and not value.strip())
                or (isinstance(value, dict) and value.get("status") in {"not_applicable", "failed", "pending"})):
            missing.append(label)
    if missing:
        raise ValueError(f"评审缺少适用证据：{'、'.join(missing)}")


def validate_planning(project: APQPProject, evidence: dict) -> None:
    context = project.plan_data or {}
    gate_zero = context.get("gate_zero") or {}
    if context.get("gate_zero_required") and gate_zero.get("status") != "approved":
        raise ValueError("项目要求 Gate 0，须完成领导评审后送审")
    if context.get("gate_zero_required") is False and gate_zero:
        require_evidence(gate_zero, {"reason": "Gate 0 不适用原因", "basis": "Gate 0 不适用依据"})
    require_evidence(context | {"customer": project.customer_name, "target_sop": project.target_sop_date}, {
        "part_no": "零件号", "drawing_revision": "图纸版本", "manufacturing_site": "制造地点",
        "customer": "客户", "customer_requirement_version": "客户要求版本", "project_owner_id": "项目负责人",
        "target_sop": "目标投产日",
    })
    require_evidence(evidence, PLANNING_ITEMS)
    if evidence["customer_requirements"] != context["customer_requirement_version"]:
        raise ValueError("阶段策划引用的客户要求版本与项目范围不一致")


def _drawing(graph: dict) -> str | None:
    return graph.get("drawing_revision") or (graph.get("metadata") or {}).get("drawing_revision")


async def released_fmea(db: AsyncSession, project: APQPProject, doc_id: uuid.UUID | None, kind: str,
                        expected_version: str | None = None, drawing: str | None = None) -> tuple[FMEADocument, FMEAVersion]:
    doc = await db.get(FMEADocument, doc_id) if doc_id else None
    if not doc or doc.fmea_type.upper() != kind:
        raise ValueError(f"须关联适用的 {kind}")
    if doc.factory_id != project.factory_id or doc.product_line_code != project.product_line_code:
        raise ValueError(f"{kind} 来源工厂或产品线不一致")
    version = await db.scalar(select(FMEAVersion).where(FMEAVersion.fmea_id == doc.fmea_id,
        FMEAVersion.change_type == "approve", FMEAVersion.factory_id == project.factory_id,
    ).order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc()).limit(1))
    if not version:
        raise ValueError(f"{kind} 未批准，不能作为评审依据")
    if expected_version and str(version.version_id) != expected_version:
        raise ValueError(f"{kind} 已有其他批准版本，请核对后重新送审")
    if drawing and _drawing(version.snapshot) != drawing:
        raise ValueError(f"{kind} 的批准图纸版次与项目不一致")
    return doc, version


async def released_control_plan(db: AsyncSession, project: APQPProject, expected_version: str | None,
                                drawing: str | None = None) -> ControlPlanVersion:
    version = await db.scalar(select(ControlPlanVersion).where(ControlPlanVersion.cp_id == project.control_plan_id,
        ControlPlanVersion.change_type == "approve", ControlPlanVersion.factory_id == project.factory_id,
    ).order_by(ControlPlanVersion.major_no.desc(), ControlPlanVersion.minor_no.desc()).limit(1))
    if not version:
        raise ValueError("控制计划未批准，不能作为评审依据")
    header = version.header_snapshot
    if header.get("product_line_code") != project.product_line_code:
        raise ValueError("控制计划产品线与项目不一致")
    if expected_version and str(version.version_id) != expected_version:
        raise ValueError("控制计划已存在其他批准版本，请重新核对")
    if drawing and header.get("drawing_rev") != drawing:
        raise ValueError("控制计划图纸版次与项目不一致")
    return version


def _label(code: str, version) -> str:
    number = f"{version.major_no}.{version.minor_no}" if version.minor_no else str(version.major_no)
    return f"{code} V{number}"


async def validate_design(db: AsyncSession, project: APQPProject, evidence: dict, versions: dict, references: list) -> None:
    drawing = (project.plan_data or {}).get("drawing_revision")
    responsibility = evidence.get("design_responsibility")
    if responsibility == "customer":
        require_evidence(evidence, {"dfmea_applicability": "客户设计责任", "controlled_design_reference": "受控设计引用", "interface_review": "接口评审"})
        references.append(evidence["controlled_design_reference"])
    else:
        doc, version = await released_fmea(db, project, project.dfmea_id, "DFMEA", evidence.get("dfmea_version_id"), drawing)
        versions["dfmea"] = str(version.version_id)
        references.append(_label(doc.document_no, version))
    if drawing:
        references.insert(0, f"图纸 {drawing}")

    if uses_structured_workflow(project):
        report = evidence.get("prototype_validation") or {}
        if not report or report.get("leak_test") != "passed" or not report.get("report"):
            raise ValueError("样件须有对应图纸、通过的气密验证和报告编号")
        if drawing and report.get("drawing") != drawing:
            raise ValueError("气密样件验证使用了不适用的图纸版本")
        references.append(report["report"])


async def validate_process(db: AsyncSession, project: APQPProject, evidence: dict, versions: dict, references: list) -> None:
    drawing = (project.plan_data or {}).get("drawing_revision")
    doc, pfmea = await released_fmea(db, project, project.pfmea_id, "PFMEA", evidence.get("pfmea_version_id"), drawing)
    plan = await released_control_plan(db, project, evidence.get("control_plan_version_id"), drawing)
    if plan.source_fmea_version_id != pfmea.version_id:
        raise ValueError("控制计划的 PFMEA 来源版本与项目评审不一致")
    versions.update(pfmea=str(pfmea.version_id), control_plan=str(plan.version_id))
    references += [_label(doc.document_no, pfmea), _label(plan.header_snapshot.get("document_no", str(plan.cp_id)), plan)]
    if not uses_structured_workflow(project):
        return
    require_evidence(evidence, TRIAL_READINESS | {"operation": "覆盖工序", "special_characteristic_ids": "特殊特性清单"})
    items = {item.get("characteristic_no"): item for item in plan.items_snapshot if item.get("step_no") == evidence["operation"]}
    for identifier in evidence["special_characteristic_ids"]:
        if identifier not in items or not items[identifier].get("special_class"):
            raise ValueError(f"控制计划漏掉关键工序的特殊特性 {identifier}")
    measurement = evidence["measurement_plan"]
    item = items.get(measurement.get("characteristic")) or {}
    if not item or measurement.get("method") != item.get("evaluation_method") or (
        "塞规" in (measurement.get("method") or "") and "计量" in (measurement.get("study") or "")
    ):
        raise ValueError("试产量测方法和能力研究须对应控制计划的量测特性")
    references.insert(0, evidence["process_flow"])


async def verify_stage(db: AsyncSession, project: APQPProject) -> dict:
    phase = project.current_phase
    evidence = dict(evidence_for(project, phase))
    versions: dict = {}
    references: list = []
    if phase == 1 and uses_structured_workflow(project):
        validate_planning(project, evidence)
        references += [evidence["customer_requirements"], evidence["feasibility"]]
    elif phase == 2 and (uses_structured_workflow(project) or project.dfmea_id):
        await validate_design(db, project, evidence, versions, references)
    elif phase == 3 and uses_structured_workflow(project):
        await validate_process(db, project, evidence, versions, references)
    elif phase in {4, 5} and uses_structured_workflow(project):
        plan = await released_control_plan(db, project, None)
        versions["control_plan"] = str(plan.version_id)
        references.append(_label(plan.header_snapshot.get("document_no", str(plan.cp_id)), plan))
        if phase == 4:
            await apqp_launch_evidence.verify_trial(db, project, evidence, plan, references)
        else:
            await apqp_launch_evidence.verify_launch(db, project, evidence, plan, references)
    elif phase == 4 and project.ppap_submission_id:
        submission = await db.get(SupplierPPAPSubmission, project.ppap_submission_id)
        receipt = ((submission.review_data if submission else None) or {}).get("customer_decision") or {}
        if (not submission or submission.status != "approved" or submission.factory_id != project.factory_id
                or submission.product_line_code != project.product_line_code or submission.customer_name != project.customer_name
                or receipt.get("status") != "approved" or receipt.get("revision") != submission.revision):
            raise ValueError("第四阶段须取得本项目与提交版本对应的 PPAP 客户正式批准")
        versions["ppap"] = str(submission.submission_id)
    return {"stage_evidence": evidence, "evidence_versions": versions, "references": references}
