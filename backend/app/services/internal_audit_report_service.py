"""Build the offline evidence workbook for a signed internal audit."""

import json
import re

from sqlalchemy import select

from app.models.audit_finding import AuditFinding
from app.models.audit_program import AuditProgram
from app.models.capa import CAPAEightD
from app.services import internal_audit_service as internal
from app.services.audit_report import AuditWorkbook, factory_label
from app.services.excel_jobs import write_workbook

HEADERS = {
    "审核": ["审核编号", "年度方案", "工厂", "产品线", "审核类型", "审核日期", "准则版本", "当前报告版本",
           "签发人", "签发日期", "接收管理者", "截止日期", "状态", "计划覆盖数", "结案人", "结案日期"],
    "覆盖": ["过程", "班次", "工厂", "产品线", "结果", "原始证据", "未覆盖原因", "补审责任人", "补审期限"],
    "发现项": ["编号", "等级", "要求", "现场事实", "工厂", "产品线", "责任人", "期限", "整改措施", "状态", "关联8D", "验证要求次数"],
    "验证": ["发现项", "原始证据", "工厂", "产品线", "班次", "样本编号", "实际结果", "验证人", "日期", "结论"],
    "历史": ["报告版本", "签发人", "签发日期", "变更原因", "签发记录"],
    "验证尝试": ["发现项", "验证编号", "验证人", "日期", "结论", "执行凭据", "测量原始记录", "验证准则", "放行互锁检查"],
}
TYPES = {"system": "体系审核", "process": "制造过程审核", "product": "产品审核"}
FINDING_TYPES = {"major_nc": "重大不符合", "minor_nc": "一般不符合", "observation": "观察项", "ofi": "改进机会"}
FINDING_STATES = {"open": "待处理", "in_progress": "整改中", "closed": "已关闭"}


PLAN_PATHS = {"internal_audit_data": [
    "$.reports[*]", "$.reports[*].recipient_ids[*]", "$.reports[*].actual_scope[*]",
    "$.reports[*].uncovered_scope[*]", "$.reports[*].findings_snapshot[*]",
    "$.reports[*].checklist[*]", "$.reports[*].checklist[*].samples[*]",
    "$.reports[*].checklist[*].samples[*].evidence_refs[*]",
]}
FINDING_PATHS = {"internal_audit_data": ["$.verifications[*]", "$.verifications[*].records[*]"]}


def finding_number(finding):
    legacy = re.match(r"(IA-[A-Z]+\d+)(?=\s)", finding["description"])
    return finding.get("finding_no") or (legacy.group(1) if legacy else finding["finding_id"])


def evidence_by_scope(report):
    references = {}
    for row in report["checklist"]:
        scope = internal.scope_key(row)
        if not all(scope):
            continue
        actual = references.setdefault(scope, [])
        if isinstance(row.get("evidence"), str) and row["evidence"].strip():
            actual.append(row["evidence"])
        for sample in row.get("samples", []):
            actual.extend(sample.get("evidence_refs", []))
    return references


async def build_report(db, plan, budget):
    signed = internal.latest_published_report(plan)
    if not signed:
        raise ValueError("审核报告签发后可导出正式证据")
    data = plan.internal_audit_data or {}
    if plan.status == "completed" and data.get("closed_report_version") != signed["version"]:
        raise ValueError("缺少可核对的结案报告版本")
    factory_name = await factory_label(db, budget, plan.factory_id)
    programs = await budget.fetch(db, select(AuditProgram.program_no, AuditProgram.audit_type).where(
        AuditProgram.program_id == plan.program_id,
    ))
    if not programs:
        raise ValueError("未找到对应的年度方案")
    program = programs[0]
    line_code = plan.product_line_code
    rows = await budget.fetch(db, select(
        AuditFinding.finding_id, AuditFinding.internal_audit_data, AuditFinding.due_date,
        AuditFinding.corrective_action, AuditFinding.status, AuditFinding.capa_ref_id,
    ).where(
        AuditFinding.audit_id == plan.audit_id, AuditFinding.factory_id == plan.factory_id,
    ), json_paths=FINDING_PATHS)
    findings = {str(row.finding_id): row for row in rows}
    capa_ids = {row.capa_ref_id for row in findings.values() if row.capa_ref_id}
    capa_labels = {}
    if capa_ids:
        capas = await budget.fetch(db, select(CAPAEightD.report_id, CAPAEightD.document_no).where(
            CAPAEightD.report_id.in_(capa_ids), CAPAEightD.factory_id == plan.factory_id,
            CAPAEightD.product_line_code == line_code,
        ))
        capa_labels = {row.report_id: row.document_no for row in capas}
    actual = signed["actual_scope"]
    missing = signed["uncovered_scope"]
    coverage_references = evidence_by_scope(signed)
    deadlines = [plan.planned_date.isoformat(), *(row["follow_up_due_date"] for row in missing)]
    deadlines.extend(row.due_date.isoformat() for row in findings.values() if row.due_date)
    book = AuditWorkbook(HEADERS)
    book.append("审核", [
        plan.plan_no, program.program_no, factory_name, line_code, TYPES[program.audit_type], plan.actual_date,
        signed["criteria_version"], signed["version"], signed["published_by"], signed["published_at"],
        "、".join(signed["recipient_ids"]), max(deadlines),
        "已结案" if plan.status == "completed" else "已签发待整改", len(actual) + len(missing),
        data.get("closed_by"), data.get("closed_at"),
    ])
    for row in actual:
        references = coverage_references.get(internal.scope_key(row), [])
        book.append("覆盖", [
            row["process_code"], row["shift"], factory_name, line_code, "已审核",
            "、".join(dict.fromkeys(references)), None, None, None,
        ])
    for row in missing:
        book.append("覆盖", [
            row["process_code"], row["shift"], factory_name, line_code, "未覆盖", None,
            row["reason"], row["follow_up_owner_id"], row["follow_up_due_date"],
        ])
    for snapshot in signed["findings_snapshot"]:
        finding = findings.get(snapshot["finding_id"])
        if finding is None:
            raise ValueError("签发报告的发现项已缺失")
        number = finding_number(snapshot)
        evidence = finding.internal_audit_data or {}
        attempts = evidence.get("verifications", [])
        latest = attempts[-1] if attempts else {}
        book.append("发现项", [
            number, FINDING_TYPES[snapshot["finding_type"]], snapshot["clause_ref"], snapshot["description"],
            factory_name, line_code, evidence.get("assignee_id"), finding.due_date,
            finding.corrective_action, FINDING_STATES.get(finding.status, finding.status),
            capa_labels.get(finding.capa_ref_id), latest.get("criteria", {}).get("minimum_changeovers"),
        ])
        for attempt in attempts:
            book.append("验证尝试", [
                number, attempt["verification_id"], attempt["verified_by"], attempt["verified_at"], attempt["result"],
                *(json.dumps(attempt[key], ensure_ascii=False) for key in (
                    "implementation", "records", "criteria", "release_block_check",
                )),
            ])
        for record in latest.get("records", []):
            proof = [record.get(key) for key in ("reference", "shift", "changeover_id", "outer_diameter_mm", "measured_at")]
            if any(value is None or value == "" for value in proof):
                continue
            reference, shift, sample_no, result, effective_at = proof
            book.append("验证", [
                number, reference, factory_name, line_code, shift, sample_no, result,
                latest["verified_by"], effective_at, "通过" if latest["result"] == "passed" else "未通过",
            ])
    for report in internal.reports(plan):
        if report["status"] != "published":
            continue
        book.append("历史", [
            report["version"], report["published_by"], report["published_at"],
            report.get("change_reason") or "首次签发", "接收管理者：" + "、".join(report["recipient_ids"]),
        ])
    return await write_workbook(book.sheets, date_columns={"审核": [5], "发现项": [7]})
