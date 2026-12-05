"""Export a selected signed review and its frozen evidence as an Excel workbook."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from app.utils.excel import HEADER_ALIGN, HEADER_FILL, HEADER_FONT, auto_width, create_workbook, workbook_to_bytes

HEADERS = {
    "评审": ["评审编号", "报告版本", "数据版本", "工厂", "产品线", "起始日期", "结束日期", "截止时间", "定稿时间", "主持人", "会议纪要"],
    "输入": ["输入编号", "项目", "数据版本", "工厂", "产品线", "数据状态", "分子", "分母", "单位", "实际值", "口径", "来源及版本", "备注"],
    "结论": ["议题", "结论", "输入编号"],
    "决定": ["决定编号", "类别", "决定内容", "输入编号", "行动编号"],
    "行动": ["行动编号", "工厂", "产品线", "责任人", "期限", "验证方法", "状态", "验证依据"],
    "签核": ["报告版本", "数据版本", "签核人", "签核时间", "签核依据"],
}
CONCLUSIONS = {"suitability": "适宜性", "adequacy": "充分性", "effectiveness": "有效性"}
DECISIONS = {"improvement_opportunity": "改进机会", "system_change": "体系变更", "resource_need": "资源需求"}
STATUS = {"pending": "待执行", "in_progress": "执行中", "completed": "完成待验证", "verified": "已验证"}
STATES = {"available": "已有数据", "partial": "部分数据", "pending": "查不到", "unavailable": "查不到", "not_applicable": "不适用"}


def literal_row(sheet, row):
    sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in row])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def amount(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else str(value)
    except (InvalidOperation, ValueError):
        return str(value)


def source_description(value, identity):
    ref = value.get("source_ref") or value.get("doc_no") or value.get("source_id") or identity
    version = value.get("source_version") or value.get("goal_version")
    return f"{ref} · V{version}" if version is not None else ref


def input_rows(content):
    rows = []
    for section in content.get("sections", []):
        base = section.get("data_snapshot")
        if not isinstance(base, dict):
            continue
        candidates = base.get("items") or [base]
        for source in candidates:
            identifier = source.get("doc_no") or source.get("source_id") or source.get("source_ref") or source.get("record_id") or section["key"]
            if any(row["id"] == identifier for row in rows):
                raise ValueError("正式报告存在重复输入标识")
            value = source.get("actual_value", source.get("value"))
            if value is None:
                value = source.get("night", source.get("total_findings"))
            if value is None and section["key"] == "product_conformity" and source.get("iqc_first_pass_batches"):
                source = source["iqc_first_pass_batches"]
                value = source.get("actual_value")
            numerator = source.get("numerator")
            denominator = source.get("denominator")
            unit = source.get("unit") or "项"
            basis = source.get("metric_basis") or source.get("basis")
            state = source.get("state") or ("available" if value is not None else "unavailable")
            if unit in {"%", "PPM"} and (numerator is None or denominator is None or not basis):
                state = "partial" if value is not None else "unavailable"
                value = None
            if state in {"unavailable", "not_applicable", "pending"}:
                numerator = denominator = value = None
            rows.append({
                "id": identifier, "title": section["title"], "state": STATES.get(state, "查不到"),
                "numerator": numerator, "denominator": denominator, "value": value, "unit": unit,
                "basis": basis or section.get("manual_text") or section.get("base_text"),
                "reference": source_description(source, identifier),
                "note": source.get("reason") or source.get("coverage") or ("当前签发材料无完整记录" if state != "available" else None),
            })
    return rows


def referenced_input(record, available):
    reference = next((key for key in record.get("source_ids", []) if key in available), None)
    if reference is None:
        raise ValueError("正式签发结论或决定缺少可核对的输入")
    return reference


def build_workbook(version):
    evidence = version.snapshot or {}
    package = evidence.get("data_package") or {}
    scope = evidence.get("scope") or {}
    lines = scope.get("product_line_codes") or []
    content = version.content
    minutes = content.get("meeting_minutes") or evidence.get("meeting_minutes")
    if not all((minutes, package.get("snapshot_id"), package.get("period_start"), package.get("period_end"),
                package.get("as_of"), scope.get("factory_id"), lines, version.finalized_at, version.finalized_by)):
        raise ValueError("所选版本缺少冻结的期间、厂线、会议纪要或正式签核")
    source_rows = input_rows(content)
    available = {row["id"] for row in source_rows}
    actions = evidence.get("outputs", [])
    conclusions = content.get("conclusions") or []
    decisions = content.get("decisions") or []
    if {row.get("topic") for row in conclusions} != CONCLUSIONS.keys() or {row.get("category") for row in decisions} != DECISIONS.keys():
        raise ValueError("所选版本缺少体系结论或三类决定")
    book, summary = create_workbook("评审", HEADERS["评审"])
    sheets = {"评审": summary}
    for name, labels in HEADERS.items():
        if name == "评审":
            continue
        sheet = book.create_sheet(name)
        sheet.append(labels)
        for cell in sheet[1]:
            cell.font, cell.fill, cell.alignment = HEADER_FONT, HEADER_FILL, HEADER_ALIGN
        sheets[name] = sheet
    factory, line = scope["factory_id"], "、".join(lines)
    snapshot = package["snapshot_id"]
    finalized_at = version.finalized_at.replace(tzinfo=None)
    chair = str(version.finalized_by)
    literal_row(summary, [
        evidence["review_number"], version.version_no, snapshot, factory, line,
        date.fromisoformat(package["period_start"]), date.fromisoformat(package["period_end"]),
        datetime.fromisoformat(package["as_of"]).replace(tzinfo=None), finalized_at, chair, minutes,
    ])
    literal_row(sheets["签核"], [
        version.version_no, snapshot, chair, finalized_at, f"正式签发记录 {version.report_id}",
    ])
    for source in source_rows:
        literal_row(sheets["输入"], [
            source["id"], source["title"], snapshot, factory, line, source["state"], amount(source["numerator"]),
            amount(source["denominator"]), source["unit"], amount(source["value"]), source["basis"], source["reference"], source["note"],
        ])
    for conclusion in conclusions:
        literal_row(sheets["结论"], [
            CONCLUSIONS[conclusion["topic"]], conclusion["finding"], referenced_input(conclusion, available),
        ])
    linked_actions = set()
    for index, decision in enumerate(decisions, 1):
        category = decision["category"]
        matching = [row for row in actions if row["category"] == category]
        if decision.get("action_required") and not matching:
            raise ValueError("所选版本缺少决定对应的实际行动")
        source = referenced_input(decision, available)
        if not matching:
            literal_row(sheets["决定"], [f"D-{index}", DECISIONS[category], decision["reason"], source, None])
        for action in matching:
            action_id = action["output_id"]
            method = action.get("verification_method") or decision.get("verification_method")
            if not all((method, action.get("responsible_id"), action.get("due_date"))):
                raise ValueError("选定版本的行动缺少责任人、期限或验证方法")
            linked_actions.add(action_id)
            literal_row(sheets["决定"], [f"D-{index}-{action_id}", DECISIONS[category], decision["reason"], source, action_id])
            verified = "、".join(
                row["reference"] for attempt in action.get("verification_history", []) if attempt["outcome"] == "passed"
                for row in attempt["records"] if row.get("reference")
            ) or action.get("verification_notes")
            literal_row(sheets["行动"], [
                action_id, factory, line, action["responsible_id"], date.fromisoformat(action["due_date"]), method,
                STATUS[action["status"]], verified,
            ])
    if linked_actions != {row["output_id"] for row in actions}:
        raise ValueError("所选版本的行动与正式决定不一致")
    for sheet in sheets.values():
        auto_width(sheet)
    return workbook_to_bytes(book)
