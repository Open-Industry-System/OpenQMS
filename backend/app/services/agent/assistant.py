"""Pi page conversation. No raw page data or implicit approval of model actions."""
import time
from uuid import uuid4

from app.core.deps import RequestScope
from app.core.permissions import Module, PermissionLevel
from app.schemas.agent import AssistantQuestion, AssistantReply
from app.schemas.search import QARequest
from app.services.agent import assistant_lot, guardrails, pi_agent, provider_adapter
from app.services.agent.assistant_capacity import inference_slot
from app.services.agent.assistant_tools import LOT, SEARCH, available_tools
from app.services.agent.audit import write_audit_raw
from app.services.agent.delivery import chat_delivery
from app.services.agent_runtime import task_service
from app.services.capa_current_access import current_module_access
from app.services.egress_guard import with_delivery_guard
from app.services.search_budget import reserve_knowledge
from app.services.search_service import SearchService

_PROMPT = (
    "你是 OpenQMS 质量助手。用中文简洁回答，先说结论，再分点说明。"
    "根据员工目标选择所需工具，可组合多个不同工具。一般方法问题直接回答，不必调用工具。"
    "没有页面正文，不要编造记录。内部案例只能通过提供的检索工具获取。"
    "报告操作仅提供下一步入口，须员工点击确认。不得声称已执行、修改或审批。"
)


async def answer(body: AssistantQuestion, scope: RequestScope, search: SearchService, tenant: str) -> AssistantReply:
    db = search.db
    start = time.monotonic()
    result = None
    selected = []
    lookup = assistant_lot.identify(body.question)
    if not guardrails.check_input(body.question).ok or (body.lot_choice and not body.lot_receipt):
        raise PermissionError

    async def require_chat():
        levels, factories, _ = await current_module_access(db, scope, Module.AGENT_TASK, PermissionLevel.CREATE)
        if (scope.effective_factory_id is not None and factories.accessible_factory_ids is not None
                and scope.effective_factory_id not in factories.accessible_factory_ids):
            raise PermissionError
        if lookup or body.lot_receipt:
            if levels.get(Module.IQC, 0) < PermissionLevel.VIEW:
                raise PermissionError
            if body.report_id:
                await task_service.require_current_capa_view(db, scope, body.report_id)
        return levels

    async def discover():
        levels = await require_chat()
        if lookup or body.lot_receipt:
            return {LOT.name: LOT}
        return await available_tools(db, scope, levels, body.report_id,
                                     has_embedding=bool(search.embedding),
                                     analysis_unavailable=body.analysis_unavailable)

    catalog = await discover()
    page = "8D 报告" if body.report_id else body.page or "通用对话"

    async def infer(index):
        # Pi dispatches the entire plan sequentially. Answers and citations
        # return directly to the employee, never back into the generic model.
        if index:
            labels = "、".join(catalog[name].label for name in selected if catalog[name].label)
            text = result.answer if result else (f"建议下一步{labels}。请选择要执行的操作。" if labels else None)
            return chat_delivery(text, pending=bool(labels))
        client = await provider_adapter.build_client(db)
        tools = provider_adapter.tools_schema_for(client, catalog.values())
        prompt = _PROMPT + "当前页面类型：" + page
        if lookup:
            prompt += "员工发起或继续批次调查。请调用 investigate_lot，一次即可。不得自行回答记录内容。"
        question = lookup.model_question(body.question) if lookup else body.question
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": question}]
        turn = await with_delivery_guard(require_chat, lambda: provider_adapter.chat_with_tools(client, messages, tools))
        if turn.tool_calls:
            names = [call.get("name") for call in turn.tool_calls]
            if (any(not isinstance(name, str) or name not in catalog for name in names)
                    or len(set(names)) != len(names) or any(call.get("arguments") != {} for call in turn.tool_calls)):
                raise PermissionError
            return [{"name": name} for name in names]
        if lookup:
            return chat_delivery("本轮未取得检验依据，请明确批号或检验单号再查询。", pending=True)
        return chat_delivery(turn.content)

    async def execute(call):
        nonlocal result
        name = call["name"]
        if name not in await discover():
            raise PermissionError
        if name == LOT.name:
            result = await assistant_lot.investigate(db, scope, tenant, body.report_id, lookup, body.question)
        elif name == SEARCH.name:
            # Pi already holds the shared concurrency slot.
            await reserve_knowledge(db, tenant, scope.user.user_id, answer=True)
            response = await with_delivery_guard(require_chat, lambda: search.authorized_ask(
                QARequest(question=body.question), scope, tenant,
            ))
            result = AssistantReply(**response.model_dump())
        selected.append(name)
        return False

    async with inference_slot(db.bind, tenant, scope.user.user_id):
        if body.lot_receipt:
            previous = await assistant_lot.verify(
                db, scope, tenant, body.report_id, body.lot_receipt, body.lot_choice,
            )
            if body.lot_choice and lookup:
                raise PermissionError
            lookup = lookup or previous
        delivery = await pi_agent.run_agent(list(catalog), infer, execute, max_turns=2, timeout=120)
    actions = [name for name in selected if catalog[name].label]
    if result is None:
        result = AssistantReply(answer=guardrails._redact(delivery.message, scope.effective_factory_id),
                                sources=[], llm_available=True, query_time_ms=0)
    else:
        result.answer = delivery.message
    await write_audit_raw(db, user_id=scope.user.user_id, factory_id=scope.effective_factory_id,
                          tenant_schema=tenant, table_name="agent_assistant", record_id=uuid4(),
                          action="assistant_reply", new_values={"tools": selected})
    await db.commit()
    if not set(selected).issubset(await discover()):
        raise PermissionError
    if SEARCH.name in selected:
        await search.require_knowledge(scope)
        await search.require_current_capa_sources(scope.user, result.sources)
    if body.lot_receipt:
        await assistant_lot.verify(db, scope, tenant, body.report_id, body.lot_receipt, body.lot_choice, lock=True)
    if result.investigation:
        await assistant_lot.verify(db, scope, tenant, body.report_id, result.investigation.receipt, lock=True)
    result.actions = actions
    result.query_time_ms = int((time.monotonic() - start) * 1000)
    return result
