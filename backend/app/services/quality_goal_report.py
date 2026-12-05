"""Render the authorized, confirmed quality-goal evidence as a workbook."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.user import User
from app.services.quality_goal_results import follow_up_for, stored_results
from app.services.quality_goal_service import goal_versions, parse_target


REPORT_HEADERS = {
    "目标": ("目标编号", "版本", "工厂", "产品线", "指标", "公式", "单位", "方向", "目标值", "生效月", "失效月", "责任人"),
    "实绩": ("目标编号", "周期", "版本", "工厂", "产品线", "截止时间", "生成时间", "分子", "分母", "实际值", "结果"),
    "来源": ("目标编号", "周期", "来源编号", "工厂", "产品线", "分子", "分母", "纳入", "说明"),
    "行动": ("目标编号", "周期", "行动编号", "工厂", "产品线", "责任人", "期限", "措施", "状态"),
    "历史": ("目标编号", "版本", "事件", "操作人", "时间", "依据"),
}

RESULT_STATUS = {"achieved": "达标", "not_achieved": "未达标", "data_pending": "数据待确认", "no_activity": "无业务量"}
ACTION_STATUS = {"open": "待处理", "plan_pending": "待审批", "executing": "执行中",
                 "awaiting_verification": "待验证", "verified": "已验证", "returned": "已退回"}


def _excel_time(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp).astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)


def _file(rows: dict) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for title, headings in REPORT_HEADERS.items():
        sheet = book.create_sheet(title)
        sheet.append(headings)
        sheet.freeze_panes = "A2"
        for values in rows[title]:
            row = sheet.max_row + 1
            for index, value in enumerate(values, 1):
                if isinstance(value, str):
                    sheet.cell(row, index, ILLEGAL_CHARACTERS_RE.sub("", value)).data_type = "s"
                else:
                    sheet.cell(row, index, value)
    content = BytesIO()
    book.save(content)
    book.close()
    return content.getvalue()


async def render_confirmed_result(
    db: AsyncSession, goal: QualityGoal, period: str, allowed_lines: list[str] | None, permitted_modules: set[str],
) -> bytes:
    result = next((entry for entry in reversed(stored_results(goal, period)) if entry["confirmed"]), None)
    if not result:
        raise ValueError("该统计期间尚无已确认实绩")
    sources = result["sources"]
    if (any(row["module"] not in permitted_modules for row in sources)
            or (allowed_lines is not None and any(row["product_line_code"] not in allowed_lines for row in sources))):
        raise PermissionError("导出来源证据需要源单据和产品线的读取权限")
    version = next((item for item in goal_versions(goal) if item["version"] == result["target_version"]), None)
    if not version or not version["approved_by"] or not version["approved_at"]:
        raise ValueError("所选目标版本缺少批准记录")
    threshold, operation = parse_target(version["target_value"])
    if threshold is None:
        raise ValueError("所选目标版本缺少明确阈值")
    factory = await db.get(Factory, goal.factory_id)
    lines = {row["product_line_code"] for row in sources}
    if goal.product_line_code:
        lines.add(goal.product_line_code)
    province = dict((await db.execute(select(ProductLine.code, ProductLine.name).where(
        ProductLine.factory_id == goal.factory_id, ProductLine.code.in_(lines),
    ))).all())
    if not factory or lines - province.keys():
        raise ValueError("来源的工厂和产品线资料不完整")
    line_name = province[goal.product_line_code] if goal.product_line_code else "工厂汇总"
    action = follow_up_for(goal, period)
    user_ids = {version["owner_id"], version["approved_by"], result["confirmed_by"]}
    if action:
        user_ids.add(action["assignee_id"])
    accounts = {
        str(user.user_id): user.display_name or user.username for user in await db.scalars(
            select(User).where(User.user_id.in_([uuid.UUID(item) for item in user_ids]))
        )
    }
    required = user_ids - accounts.keys()
    if required or (result["status"] == "not_achieved" and not action):
        raise ValueError("签核或跟进责任资料不完整")
    effective_from = (version.get("effective_from") or version["approved_at"])[:7]
    effective_to = version.get("effective_to")
    if effective_from > period:
        raise ValueError("目标版本批准时间晚于该统计期间")
    rows = {
        "目标": [(goal.doc_no, version["version"], factory.name, line_name, goal.name,
                 version.get("data_source_formula") or "受控实绩证据", version["unit"],
                 "≤" if operation == "at_most" else "≥", threshold, effective_from, effective_to[:7] if effective_to else None,
                 accounts[version["owner_id"]])],
        "实绩": [(goal.doc_no, period, version["version"], factory.name, line_name,
                 _excel_time(result["as_of"]), _excel_time(result["confirmed_at"]), result["numerator"], result["denominator"],
                 Decimal(result["actual_value"]) if result["actual_value"] is not None else None, RESULT_STATUS[result["status"]])],
        "来源": [
            (goal.doc_no, period, row.get("source_number") or row["record_id"], factory.name, province[row["product_line_code"]],
             row["numerator"], row["denominator"], "是" if row["included_in_numerator"] or row["included_in_denominator"] else "否",
             row.get("exclusion_reason") or row.get("judgment") or "本期正式来源")
            for row in sources
        ],
        "行动": [] if not action else [
            (goal.doc_no, period, action["task_id"], factory.name, line_name, accounts[action["assignee_id"]],
             date.fromisoformat(action["due_date"]), action["measures"], ACTION_STATUS[action["status"]]),
        ],
        "历史": [
            (goal.doc_no, version["version"], "目标批准", accounts[version["approved_by"]], _excel_time(version["approved_at"]),
             f"{goal.doc_no} V{version['version']}"),
            (goal.doc_no, version["version"], "实绩确认", accounts[result["confirmed_by"]], _excel_time(result["confirmed_at"]), result["result_id"]),
        ],
    }
    return _file(rows)
