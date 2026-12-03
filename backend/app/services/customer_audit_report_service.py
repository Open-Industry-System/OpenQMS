import re
import uuid

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.factory import Factory
from app.models.user import User
from app.utils.excel import HEADER_ALIGN, HEADER_FILL, HEADER_FONT, auto_width, create_workbook, workbook_to_bytes

HEADERS = {
    "审核": ["审核编号", "客户", "工厂", "产品线", "审核日期", "准则版本", "实际范围", "结论", "当前报告版本", "结案编号", "审批人", "结案日期"],
    "报告": ["版本", "文件", "客户结论", "实际范围"],
    "发现项": ["编号", "级别", "条款", "事实", "责任人", "期限", "整改措施", "验证结论", "状态", "当前证据版本"],
    "证据": ["发现项", "版本", "工厂", "产品线", "类型", "凭据"],
    "客户回复": ["发现项", "证据版本", "客户", "决定", "确认人", "日期", "凭据"],
    "关联": ["发现项", "类型", "编号", "版本", "状态"],
}
CONCLUSIONS = {"findings_issued": "要求整改", "limited_scope": "审核范围受限", "no_findings": "零发现"}
DECISIONS = {
    "report_received": "签收报告", "final_report_accepted": "确认整场结案",
    "plan_accepted": "认可整改方案", "supplement_required": "要求补件",
    "corrective_action_accepted": "确认整改完成",
}
FINDING_TYPES = {"major_nc": "重大不符合", "minor_nc": "一般不符合", "observation": "观察项", "ofi": "改进机会"}
FINDING_STATUSES = {"open": "待处理", "in_progress": "整改中", "closed": "已关闭"}


def _append(sheet, values):
    sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in values])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def _filename(attachment):
    return attachment.get("file_name") or attachment.get("reference") or attachment.get("file_url")


def _replies_text(reply):
    return "、".join(filter(None, [
        *(_filename(row) for row in reply.get("attachments", [])), *reply.get("missing_evidence", []),
    ])) or None


def _finding_code(finding):
    if finding.customer_finding_no:
        return finding.customer_finding_no
    legacy = re.match(r"([A-Z]\d+)(?=\s|/)", finding.description)
    return legacy.group(1) if legacy else str(finding.finding_id)


async def build_customer_audit_report(db: AsyncSession, plan: AuditPlan) -> bytes:
    if plan.status != "completed":
        raise ValueError("正式审核证据包须在结案后下载")
    factory = await db.get(Factory, plan.factory_id)
    factory_label = factory.name if factory else str(plan.factory_id)
    data = plan.customer_audit_data or {}
    reports = data.get("reports", [])
    latest = reports[-1] if reports else {}
    closure = data.get("closure") or {}
    findings = list(await db.scalars(select(AuditFinding).where(
        AuditFinding.audit_id == plan.audit_id, AuditFinding.factory_id == plan.factory_id,
    ).order_by(AuditFinding.created_at, AuditFinding.finding_id)))

    actors = [closure.get("approved_by"), *((row.customer_audit_data or {}).get("assignee_id") for row in findings)]
    identities = {uuid.UUID(value) for value in actors if value}
    users = await db.scalars(select(User).where(User.user_id.in_(identities))) if identities else []
    names = {str(user.user_id): user.display_name or user.username for user in users}

    book, summary = create_workbook("审核", HEADERS["审核"])
    sheets = {"审核": summary}
    for sheet_name, headings in HEADERS.items():
        if sheet_name == "审核":
            continue
        sheet = book.create_sheet(sheet_name)
        sheet.append(headings)
        for cell in sheet[1]:
            cell.font, cell.fill, cell.alignment = HEADER_FONT, HEADER_FILL, HEADER_ALIGN
        sheets[sheet_name] = sheet

    _append(summary, [
        plan.plan_no, plan.customer_name, factory_label, plan.product_line_code, plan.actual_date,
        plan.audit_criteria, latest.get("actual_scope") or plan.audit_scope,
        CONCLUSIONS.get(latest.get("customer_conclusion")), latest.get("version"), closure.get("number"),
        names.get(closure.get("approved_by"), closure.get("approved_by")), closure.get("closed_at"),
    ])
    for report in reports:
        _append(sheets["报告"], [
            report["version"], _filename(report["attachment"]),
            CONCLUSIONS.get(report["customer_conclusion"], report["customer_conclusion"]), report["actual_scope"],
        ])
    for reply in data.get("report_confirmations", []):
        if reply["decision"] in {"report_received", "final_report_accepted"}:
            _append(sheets["客户回复"], [
                None, None, plan.customer_name, DECISIONS[reply["decision"]], reply.get("confirmer_name"),
                reply["confirmation_date"], _replies_text(reply),
            ])

    for finding in findings:
        entry = finding.customer_audit_data or {}
        number = _finding_code(finding)
        owner = entry.get("assignee_id")
        status = FINDING_STATUSES.get(finding.status, finding.status)
        if finding.status == "closed" and finding.finding_type in {"observation", "ofi"} and (
            (entry.get("disposition") or {}).get("evaluation") or finding.correction
        ):
            status = "已评估"
        _append(sheets["发现项"], [
            number, FINDING_TYPES.get(finding.finding_type, finding.finding_type), finding.clause_ref, finding.description,
            names.get(owner, owner), finding.due_date, finding.corrective_action,
            {"passed": "通过", "failed": "未通过"}.get(entry.get("effectiveness_status")),
            status, entry.get("current_submitted_version"),
        ])
        work_references = {
            row["reference"] for row in (entry.get("remediation") or {}).get("implementation_evidence", [])
            if isinstance(row, dict) and row.get("reference")
        }
        verification_references = {
            row["record_reference"]: row
            for attempt in entry.get("verifications", []) for row in attempt["records"]
        }
        for submission in entry.get("submissions", []):
            for reference in submission["evidence_references"]:
                evidence_type = "提交证据"
                detail = reference
                if reference in work_references:
                    evidence_type = "整改执行"
                elif record := verification_references.get(reference):
                    evidence_type = "有效性验证"
                    detail = f"{reference} / {record['changeover_id']} / {record['outer_diameter_mm']} mm"
                _append(sheets["证据"], [
                    number, submission["version"], factory_label, plan.product_line_code, evidence_type, detail,
                ])
        for reply in entry.get("confirmation_history", []):
            _append(sheets["客户回复"], [
                number, reply.get("evidence_version"), plan.customer_name, DECISIONS.get(reply["decision"], reply["decision"]),
                reply.get("confirmer_name"), reply.get("confirmation_date"), _replies_text(reply),
            ])
        for link in entry.get("links", []):
            capa = link["kind"] == "capa"
            _append(sheets["关联"], [
                number, "8D" if capa else "控制计划", link["document_no"],
                "D8" if capa and link["requirement_satisfied"] else link.get("revision"),
                ("已关闭" if capa else "已生效") if link["requirement_satisfied"] else "待核对",
            ])

    for sheet in sheets.values():
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        auto_width(sheet)
    return workbook_to_bytes(book)
