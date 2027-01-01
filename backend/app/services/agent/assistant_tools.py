"""Discover employee tools for this page. A tool name never grants authority."""
from dataclasses import dataclass

from sqlalchemy import func, select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.models.capa import CAPAEightD
from app.services import capa_entry_switch
from app.services.agent_runtime import model_egress, task_reads, task_service


@dataclass(frozen=True)
class PageTool:
    name: str
    description: str
    # An employee action is an offer, never a model-authorized business write.
    label: str | None = None

    @property
    def param_schema(self):
        # The server binds the question, report and scope. No model-supplied IDs.
        return {"type": "object", "properties": {}, "additionalProperties": False}


SEARCH = PageTool("search_knowledge", "按员工原问题查内部质量记录，返回有依据的回答。")
LOT = PageTool("investigate_lot", "只读核对员工指定的来料批次或已选检验单及相关质量依据。由平台提供选项和证据。")
TASKS = PageTool("open_tasks", "打开本人任务，查看进度、调用记录或继续已有任务。", "打开 Agent 任务")
PREPARE = PageTool("prepare_task", "以当前报告准备自定义调查，供员工选择安装和填写指令。", "前往 Agent 任务设置")
HISTORY = PageTool("show_history", "核对本报告历史根因候选和措施建议。", "查看报告历史建议")
ALTERNATIVE = PageTool("alternative_d4", "员工追问别的根因时，基于获准的 D2、D3 和 FMEA 另提待验证假设，保留已填根因。", "分析其他可能根因")
ANALYSES = {
    "D4_ROOT_CAUSE": (model_egress.D4_PROFILE,
                      PageTool("analyze_d4", "根据当前报告的已授权事实和 FMEA 分析待验证根因。", "分析根因")),
    "D5_CORRECTION": (model_egress.R6_PROFILE,
                      PageTool("suggest_d5", "基于已验证根因和完整来源提出永久纠正措施。", "生成措施建议")),
}


async def available_tools(db, scope, levels, report_id, *, has_embedding, analysis_unavailable):
    """Compose from live grants, never from a client-supplied manifest or tool list."""
    tools = {}
    if has_embedding and levels.get(Module.KNOWLEDGE_GRAPH, 0) >= PermissionLevel.VIEW:
        tools[SEARCH.name] = SEARCH
    if settings.AGENT_TASK_RUNTIME_ENABLED and levels.get(Module.CAPA, 0) >= PermissionLevel.VIEW:
        tools[TASKS.name] = TASKS
    if report_id is None:
        return tools

    await task_service.require_current_capa_view(db, scope, report_id)
    tools[HISTORY.name] = HISTORY
    if TASKS.name not in tools or (await capa_entry_switch.status(db)).state == "draining":
        return tools
    installs = await task_reads.list_installations(db, scope, report_id)
    if not installs["items"]:
        return tools
    tools[PREPARE.name] = PREPARE
    if analysis_unavailable or levels[Module.CAPA] < PermissionLevel.EDIT or not settings.R6_GENERATION_ENABLED:
        return tools
    # A browser can suppress a shortcut (unsaved edits or an active run).
    # Only test presence. Neither the formal text nor a previous candidate
    # belongs in the assistant catalog or the new D4 analysis inputs.
    row = (await db.execute(select(
        CAPAEightD.status, func.nullif(func.btrim(CAPAEightD.d4_root_cause), "").is_not(None).label("has_root"),
    ).where(CAPAEightD.report_id == report_id))).one_or_none()
    if row and row.status in ANALYSES:
        profile, tool = ANALYSES[row.status]
        if profile == model_egress.D4_PROFILE and row.has_root:
            tool = ALTERNATIVE
        allowed = {str(item["installation_id"]) for item in installs["items"]}
        deployments = await model_egress.selectable_deployments(db, scope)
        if any(item["profile"] == profile and str(item["installation_id"]) in allowed for item in deployments):
            tools[tool.name] = tool
    return tools
