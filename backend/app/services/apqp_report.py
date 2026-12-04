from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.schemas.apqp import APQPProjectResponse
from app.services.apqp_service import PHASE_NAMES


def _cell(value: object) -> str:
    return " ".join(str(value if value is not None else "—").splitlines()).replace("|", "｜")


def _fields(values: dict) -> list[str]:
    return [f"- {name}　{_cell(value)}" for name, value in values.items()]


def _table(headers: tuple[str, ...], rows: list[tuple]) -> list[str]:
    return [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows),
    ]


async def render_project_report(db: AsyncSession, project: APQPProjectResponse) -> str:
    factory = await db.get(Factory, project.factory_id)
    product_line = await db.get(ProductLine, project.product_line_code)
    history = project.gate_history or []
    approved = {entry["phase"]: entry for entry in history if entry.get("action") == "approve"}
    phase_rows = [
        (phase, "已批准" if phase in approved else ("待复核" if phase == project.current_phase else "待开始"),
         "、".join(map(str, approved.get(phase, {}).get("references", []))) or None, name)
        for phase, name in PHASE_NAMES.items()
    ]
    review_numbers: dict[int, int] = {}
    history_rows = []
    decisions = {"approve": "批准", "reject": "退回", "conditional": "带条件准备",
                 "resolve_condition": "关闭条件", "approve_gate_zero": "Gate 0 批准", "cancel": "取消"}
    for entry in history:
        phase, action = entry["phase"], entry["action"]
        if action == "submit":
            review_numbers[phase] = review_numbers.get(phase, 0) + 1
        elif action in decisions:
            version = review_numbers.get(phase)
            history_rows.append((phase, f"V{version}" if version else None, decisions[action], entry.get("user_name"),
                                 entry.get("timestamp"), "、".join(map(str, entry.get("references", []))) or None,
                                 entry.get("comments")))

    change = project.change_review or {}
    trial_phase = approved.get(4, {}).get("stage_evidence", {})
    trial = trial_phase.get("trial") or {}
    customer_decision = trial_phase.get("customer_decision") or {}
    launch_phase = approved.get(5, {}).get("stage_evidence") or (project.stage_evidence if project.current_phase == 5 else {}) or {}
    launch = launch_phase.get("safe_launch") or {}
    handoff = launch_phase.get("handoff") or {}
    status = {"active": "进行中", "completed": "已完成", "cancelled": "已取消"}
    conditions = {"open": "待复核", "overdue": "逾期", "closed": "已关闭"}
    return "\n".join([
        "# APQP 阶段结果", "",
        *_fields({"项目编号": project.project_code, "工厂": factory.name if factory else None,
                  "产品线": product_line.name if product_line else project.product_line_code,
                  "零件号": project.part_no, "客户": project.customer_name, "图纸版本": project.drawing_revision,
                  "客户要求版本": project.customer_requirement_version, "当前阶段": project.current_phase,
                  "项目状态": status.get(project.project_status, project.project_status),
                  "报告日期": datetime.now(UTC).date().isoformat()}),
        "", "## 阶段交付物",
        *_table(("阶段", "决定", "已批准引用", "阶段名称"), phase_rows),
        "", "## 评审历史",
        *_table(("阶段", "送审版本", "决定", "评审人", "时间", "证据", "意见"), history_rows),
        "", "## 变更复评",
        *_fields({"变更原因": change.get("reason"), "范围": change.get("process"), "状态": change.get("status")}),
        "", "## 试产和批准",
        *_fields({"试生产批次": trial.get("batch_no"), "合格数量（件）": trial.get("good_quantity"),
                  "统计窗口（小时）": trial.get("window_hours"), "产能门槛（合格件／小时）": trial.get("minimum_good_units_per_hour"),
                  "实测产能（合格件／小时）": trial.get("good_units_per_hour"), "客户决定": customer_decision.get("status"),
                  "客户回执": customer_decision.get("receipt_no"), "批准范围": customer_decision.get("production_scope")}),
        "", "## 条件与任务",
        *_table(("条件", "责任人", "期限", "状态", "允许的工作"), [
            (condition["name"], condition.get("owner_name", condition["owner_id"]), condition["due_at"],
             conditions.get(condition["status"], condition["status"]), "、".join(condition["allowed_work"]))
            for condition in project.review_conditions
        ]),
        "", "## Safe Launch 和移交",
        *_fields({"退出要求（连续合格批次）": launch.get("minimum_consecutive_passing_batches"),
                  "已复核退出批次": "、".join((launch_phase.get("safe_launch_exit") or {}).get("basis_batch_ids") or []) or None,
                  "量产移交": "已接收" if 5 in approved and handoff.get("acceptance") else "待接收",
                  "接收团队": (handoff.get("acceptance") or {}).get("production_team")}),
        "",
    ])
