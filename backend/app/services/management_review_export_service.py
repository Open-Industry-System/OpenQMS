"""Export a selected signed review and its frozen evidence as an Excel workbook."""

from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import case, select

from app.models.management_review import ManagementReview
from app.models.management_review_report import ReviewReport
from app.services.excel_jobs import write_workbook
from app.services.report_budget import ReportBudget, too_large
from app.utils.excel import MAX_EXPORT_ROWS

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


async def review_scope(db, review_id, budget: ReportBudget):
    # saved_scope falls back to the data package only for a missing workflow key.
    workflow = ManagementReview.workflow_data
    codes = case(
        (workflow.op("?")("product_line_codes"), workflow["product_line_codes"]),
        else_=ManagementReview.data_package["scope"]["product_line_codes"],
    ).label("codes")
    rows = await budget.fetch(db, select(
        ManagementReview.doc_no, ManagementReview.factory_id, ManagementReview.product_line_code, codes,
    ).where(ManagementReview.review_id == review_id), json_paths={"codes": ["$[*]"]})
    if not rows:
        return None
    row = rows[0]
    return ManagementReview(doc_no=row.doc_no, factory_id=row.factory_id, product_line_code=row.product_line_code,
                            workflow_data={"product_line_codes": row.codes})


async def signed_version(db, review_id, version_no, budget: ReportBudget):
    signed = select(ReviewReport.report_id).where(
        ReviewReport.review_id == review_id, ReviewReport.finalized_at.is_not(None), ReviewReport.finalized_by.is_not(None),
    )
    if version_no is not None:
        signed = signed.where(ReviewReport.version_no == version_no)
    latest = signed.order_by(ReviewReport.version_no.desc()).limit(1).scalar_subquery()
    rows = await budget.fetch(db, select(
        ReviewReport.report_id, ReviewReport.version_no, ReviewReport.finalized_at, ReviewReport.finalized_by,
        ReviewReport.content, ReviewReport.snapshot,
    ).where(ReviewReport.report_id == latest), json_paths={
        "content": ["$.sections[*]", "$.sections[*].data_snapshot.items[*]", "$.conclusions[*]",
                    "$.conclusions[*].source_ids[*]", "$.decisions[*]", "$.decisions[*].source_ids[*]"],
        "snapshot": ["$.scope.product_line_codes[*]", "$.outputs[*]", "$.outputs[*].verification_history[*]",
                     "$.outputs[*].verification_history[*].records[*]"],
    })
    return rows[0] if rows else None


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
    seen = set()
    for section in content.get("sections", []):
        base = section.get("data_snapshot")
        if not isinstance(base, dict):
            continue
        candidates = base.get("items") or [base]
        for source in candidates:
            identifier = source.get("doc_no") or source.get("source_id") or source.get("source_ref") or source.get("record_id") or section["key"]
            if identifier in seen:
                raise ValueError("正式报告存在重复输入标识")
            seen.add(identifier)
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


async def build_workbook(version):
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
    by_category = {}
    for action in actions:
        verified = "、".join(
            row["reference"] for attempt in action.get("verification_history", []) if attempt["outcome"] == "passed"
            for row in attempt["records"] if row.get("reference")
        ) or action.get("verification_notes")
        by_category.setdefault(action["category"], []).append((action, verified))
    # A decision may repeat a category and expand to one decision/action pair per match.
    total = 2 + len(source_rows) + len(conclusions) + sum(
        max(1, 2 * len(by_category.get(decision["category"], ()))) for decision in decisions
    )
    if total > MAX_EXPORT_ROWS:
        raise too_large()
    sheets = {name: [labels] for name, labels in HEADERS.items()}
    factory, line = scope["factory_id"], "、".join(lines)
    snapshot = package["snapshot_id"]
    finalized_at = version.finalized_at.replace(tzinfo=None)
    chair = str(version.finalized_by)
    sheets["评审"].append([
        evidence["review_number"], version.version_no, snapshot, factory, line,
        date.fromisoformat(package["period_start"]), date.fromisoformat(package["period_end"]),
        datetime.fromisoformat(package["as_of"]).replace(tzinfo=None), finalized_at, chair, minutes,
    ])
    sheets["签核"].append([
        version.version_no, snapshot, chair, finalized_at, f"正式签发记录 {version.report_id}",
    ])
    for source in source_rows:
        sheets["输入"].append([
            source["id"], source["title"], snapshot, factory, line, source["state"], amount(source["numerator"]),
            amount(source["denominator"]), source["unit"], amount(source["value"]), source["basis"], source["reference"], source["note"],
        ])
    for conclusion in conclusions:
        sheets["结论"].append([
            CONCLUSIONS[conclusion["topic"]], conclusion["finding"], referenced_input(conclusion, available),
        ])
    linked_actions = set()
    for index, decision in enumerate(decisions, 1):
        category = decision["category"]
        matching = by_category.get(category, ())
        if decision.get("action_required") and not matching:
            raise ValueError("所选版本缺少决定对应的实际行动")
        source = referenced_input(decision, available)
        if not matching:
            sheets["决定"].append([f"D-{index}", DECISIONS[category], decision["reason"], source, None])
        for action, verified in matching:
            action_id = action["output_id"]
            method = action.get("verification_method") or decision.get("verification_method")
            if not all((method, action.get("responsible_id"), action.get("due_date"))):
                raise ValueError("选定版本的行动缺少责任人、期限或验证方法")
            linked_actions.add(action_id)
            sheets["决定"].append([f"D-{index}-{action_id}", DECISIONS[category], decision["reason"], source, action_id])
            sheets["行动"].append([
                action_id, factory, line, action["responsible_id"], date.fromisoformat(action["due_date"]), method,
                STATUS[action["status"]], verified,
            ])
    if linked_actions != {row["output_id"] for row in actions}:
        raise ValueError("所选版本的行动与正式决定不一致")
    return await write_workbook(sheets, date_columns={"评审": [5, 6, 7, 8], "行动": [4], "签核": [3]})
