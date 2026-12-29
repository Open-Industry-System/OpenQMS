from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from app.core.permissions import Module
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.capa_d3 import CapaD3Execution, CapaD3ImpactReport, CapaD3ImportRun
from app.models.control_plan import ControlPlan
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.user import User
from app.services.capa_current_access import current_capa_access, require_capa_source_access
from app.services.capa_gate_evidence import records, require_effectiveness
from app.services.excel_jobs import write_workbook
from app.services.report_budget import ReportBudget, too_large
from app.utils.excel import MAX_EXPORT_ROWS

HEADERS = {
    "结案": ("8D单号", "工厂", "产品线", "料号", "料号版本", "异常批次", "结案状态", "关闭版本", "审批人",
           "审批日期", "生成日期", "要求独立批次", "每批样本量", "每批允许超差件数"),
    "阶段": ("阶段", "摘要"),
    "遏制": ("批次", "工厂", "产品线", "隔离量", "分选合格量", "报废量", "剩余隔离量", "凭据"),
    "根因": ("编号", "类型", "结论", "验证结果", "凭据"),
    "措施": ("编号", "根因编号", "措施", "责任人", "实施日期", "凭据"),
    "验证": ("制造批次", "工厂", "产品线", "料号版本", "日期", "样本量", "超差数",
           "首件外径mm", "下限mm", "上限mm", "凭据"),
    "关联": ("类型", "单号", "版本", "状态"),
}


async def reserve_report(db, report_id, budget: ReportBudget):
    # Metadata authorization has already succeeded. Hold the parent stable until
    # _evidence_capa rechecks access and loads the budgeted document.
    parent = select(CAPAEightD.report_id).where(CAPAEightD.report_id == report_id).with_for_update(read=True)
    if await db.scalar(parent) is None:
        raise LookupError("8D report not found")
    await budget.reserve(db, select(CAPAEightD).where(CAPAEightD.report_id == report_id), json_paths={
        "d1_team": ["$[*]"],
        "gate_evidence": ["$.corrective_actions[*]", "$.effectiveness_verifications[*]",
                          "$.effectiveness_verifications[*].lots[*]",
                          "$.effectiveness_verifications[*].implementation_references[*]"],
    })


async def build_workbook(db, capa, *, scope, budget: ReportBudget) -> bytes:
    if capa.status not in {"D8_CLOSURE", "ARCHIVED"}:
        raise ValueError("正式证据包只适用于已结案的 8D")
    latest = select(AuditLog.log_id).where(
        AuditLog.table_name == "capa_eightd", AuditLog.action == "D8_APPROVED", AuditLog.record_id == capa.report_id,
    ).order_by(AuditLog.operated_at.desc()).limit(1).scalar_subquery()
    approvals = await budget.fetch(db, select(AuditLog.changed_fields, AuditLog.operated_by, AuditLog.operated_at)
                                   .where(AuditLog.log_id == latest), json_paths={"changed_fields": ["$.documents[*]"]})
    approval = approvals[0] if approvals else None
    if not approval or not capa.lot_no or not capa.part_no or not capa.part_revision:
        raise ValueError("缺少结案审批、批次、零件或图纸版本")
    signed = approval.changed_fields or {}
    version = signed.get("closure_version")
    approver = (await db.execute(select(User.display_name, User.username)
                                 .where(User.user_id == approval.operated_by))).one_or_none()
    if not version or not approver:
        raise ValueError("缺少正式关闭版本或审批人")

    factory_name = await db.scalar(select(Factory.name).where(Factory.id == capa.factory_id)) or str(capa.factory_id)
    line_name = await db.scalar(select(ProductLine.name).where(ProductLine.code == capa.product_line_code)) or capa.product_line_code
    verification = require_effectiveness(capa)
    criteria = verification["criteria"]
    approved_at = signed.get("approved_at") or approval.operated_at.date().isoformat()
    closure = (
        capa.document_no, factory_name, line_name, capa.part_no, capa.part_revision, capa.lot_no, "已关闭",
        f"V{version}" if isinstance(version, int) else version,
        approver.display_name or approver.username, datetime.fromisoformat(approved_at).replace(tzinfo=None), datetime.now(UTC).date(),
        criteria["minimum_lots"], criteria["minimum_sample_per_lot"], criteria["max_nonconforming_per_lot"],
    )
    team = "、".join(f"{item.get('name') or item.get('display_name') or item.get('user_id', '')} {item.get('role', '')}".strip()
                    for item in (capa.d1_team or []) if isinstance(item, dict))
    from app.services.capa_d5_measures import manual_d5_text
    stages = [team, capa.d2_description, capa.d3_interim, capa.d4_root_cause, capa.d5_correction or manual_d5_text(capa),
              capa.d6_verification, capa.d7_prevention, signed.get("conclusion") or capa.d8_closure]
    if not all(stages):
        raise ValueError("已结案 8D 的阶段摘要不完整")

    evidence_rows = await budget.fetch(db, select(
        CapaD3Execution.created_at, CapaD3Execution.execution_id, CapaD3Execution.evidence_refs,
    ).join(
        CapaD3ImpactReport, CapaD3ImpactReport.report_id == CapaD3Execution.report_id,
    ).join(CapaD3ImportRun, CapaD3ImportRun.run_id == CapaD3ImpactReport.run_id).where(
        CapaD3ImportRun.capa_id == capa.report_id, CapaD3ImportRun.factory_id == capa.factory_id,
        CapaD3ImportRun.is_current.is_(True), CapaD3ImpactReport.is_current.is_(True),
        CapaD3Execution.result_status == "completed",
    ), json_paths={"evidence_refs": ["$[*]"]})
    containment = {}
    for evidence in sorted(evidence_rows, key=lambda row: (row.created_at, row.execution_id)):
        for ref in evidence.evidence_refs or []:
            lot, isolated, conforming, scrapped = (
                ref.get(key) for key in ("lot_no", "isolated_qty", "sorted_conforming", "scrapped")
            )
            receipt = ref.get("url") or ref.get("reference")
            if lot and receipt and all(type(number) is int and number >= 0 for number in (isolated, conforming, scrapped)):
                if isolated >= conforming + scrapped:
                    containment[lot] = (lot, factory_name, line_name, isolated, conforming, scrapped,
                                        isolated - conforming - scrapped, receipt)
    if capa.lot_no not in containment:
        raise ValueError("缺少异常批次的实际遏制数量与凭据")

    causes = {}
    passed_kinds = set()
    cause_rows = await budget.fetch(db, select(
        CapaRootCauseVerification.created_at, CapaRootCauseVerification.verification_id,
        CapaRootCauseVerification.evidence_attachments, CapaRootCauseVerification.conclusion,
        CapaRootCauseVerification.root_cause_text,
    ).where(
        CapaRootCauseVerification.capa_id == capa.report_id,
        CapaRootCauseVerification.factory_id == capa.factory_id,
    ), json_paths={"evidence_attachments": ["$[*]"]})
    for cause in sorted(cause_rows, key=lambda row: (row.created_at, row.verification_id)):
        proofs = cause.evidence_attachments or []
        kind = next((item["cause_type"] for item in proofs if item.get("cause_type") in {"occurrence", "escape"}), None)
        receipt = "、".join(str(item.get("reference") or item.get("url")) for item in proofs
                            if item.get("reference") or item.get("url"))
        if not kind or not receipt:
            continue
        label = {"passed": "通过", "failed": "不通过", "pending": "待验证"}[cause.conclusion]
        cause_id = str(cause.verification_id)
        causes[cause_id] = (cause_id, {"occurrence": "发生", "escape": "漏检"}[kind], cause.root_cause_text, label, receipt)
        if cause.conclusion == "passed":
            passed_kinds.add(kind)
    if passed_kinds != {"occurrence", "escape"}:
        raise ValueError("缺少已核实的发生和漏检根因及原始凭据")

    actions = []
    corrective = records(capa, "corrective_actions")
    if any(action.get("measure_id") for action in corrective):
        raise PermissionError("D5_FULL_MATERIAL_UNAVAILABLE")
    owner_ids = {UUID(action["owner_id"]) for action in corrective}
    owners = {row.user_id: row.display_name or row.username for row in await budget.fetch(
        db, select(User.user_id, User.display_name, User.username).where(User.user_id.in_(owner_ids)),
    )}
    receipts = "、".join(verification["implementation_references"])
    for action in corrective:
        owner_id = UUID(action["owner_id"])
        if owner_id in owners:
            actions.append((action["action_id"], action["verification_id"], action["description"],
                            owners[owner_id], verification["implemented_at"][:10], receipts))
    passed_ids = {key for key, cause in causes.items() if cause[3] == "通过"}
    if not actions or {action[1] for action in actions} != passed_ids:
        raise ValueError("已实施纠正措施与正式验证的根因不对应")

    measurements = [
        (lot["lot_no"], factory_name, line_name, lot["spec_revision"], lot["measured_at"][:10], lot["sample_qty"],
         lot["nonconforming_qty"], lot["first_article_diameter_mm"], criteria["diameter_lower_mm"],
         criteria["diameter_upper_mm"], lot["reference"])
        for lot in verification["lots"]
    ]
    links = await _approved_links(db, capa, scope, signed.get("documents", []), budget)

    row_groups = {
        "结案": [closure], "阶段": [(f"D{number}", text) for number, text in enumerate(stages, 1)],
        "遏制": containment.values(), "根因": causes.values(), "措施": actions, "验证": measurements, "关联": links,
    }
    if sum(map(len, row_groups.values())) > MAX_EXPORT_ROWS:
        raise too_large()
    sheets = {name: [list(HEADERS[name]), *map(list, values)] for name, values in row_groups.items()}
    output = await write_workbook(sheets, date_columns={"结案": [9, 10], "措施": [4], "验证": [4]})
    if links != await _approved_links(db, capa, scope, signed.get("documents", []), budget):
        raise PermissionError("Evidence export document scope changed")
    return output


async def _approved_links(db, capa, scope, documents, budget):
    access = await current_capa_access(db, scope)
    parents = {}
    for is_plan, model, ident in (
        (True, ControlPlan, ControlPlan.cp_id), (False, FMEADocument, FMEADocument.fmea_id),
    ):
        ids = {UUID(doc["doc_id"]) for doc in documents if (doc["doc_type"] == "control_plan") == is_plan}
        if ids:
            rows = await budget.fetch(db, select(
                ident.label("document_id"), model.factory_id, model.product_line_code, model.document_no,
            ).where(ident.in_(ids)))
            parents.update({(is_plan, row.document_id): row for row in rows})
    links = []
    for doc in documents:
        is_plan = doc["doc_type"] == "control_plan"
        module = Module.PLANNING if is_plan else Module.FMEA
        parent = parents.get((is_plan, UUID(doc["doc_id"])))
        require_capa_source_access(*access, module, parent, capa)
        links.append(("控制计划" if is_plan else "FMEA", parent.document_no, doc["version_after_id"], "结案时已审核"))
    if access != await current_capa_access(db, scope):
        raise PermissionError("Evidence export authority changed")
    return links
