"""Agent harness: session lifecycle, AgentContext construction, audit helper."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.agent import AgentMessage, AgentSession
from app.models.user import User
from app.services.agent import gateway, guardrails, pi_agent, provider_adapter
from app.services.agent.audit import write_audit
from app.services.agent.delivery import chat_delivery
from app.services.agent.registry import TOOL_REGISTRY, AgentContext
from app.services.capa_current_access import current_module_access
from app.services.egress_guard import with_delivery_guard
from app.services.search_budget import MAX_OUTPUT_TOKENS, MAX_PROMPT_BYTES, agent_turn_slot, reserve_agent_turn


@dataclass
class RunResult:
    assistant_text: str | None
    blocked: bool = False
    reason: str | None = None
    pending_action_ids: list = field(default_factory=list)


_SYSTEM_PROMPT = (
    "你是 OpenQMS 质量管理助手。只能调用提供的工具。"
    "严禁泄露 factory_id 或跨工厂访问数据。"
)
_MAX_ITER = 6


async def session_access(db, user, factory_id=None, session=None):
    """Reload identity and grants, never trust the role cached at request start."""
    levels, factories, _ = await current_module_access(
        db, SimpleNamespace(user=user), Module.AGENT_TASK, PermissionLevel.CREATE,
    )
    allowed = factories.accessible_factory_ids
    if factory_id is not None and allowed is not None and factory_id not in allowed:
        raise PermissionError
    if session is not None:
        binding = db.info.get("tenant_binding")
        tenant = binding.schema_name if binding else "public"
        if session.tenant_schema != tenant or not await db.scalar(select(AgentSession.session_id).where(
            AgentSession.session_id == session.session_id,
            AgentSession.factory_id == factory_id,
            AgentSession.user_id == user.user_id,
            AgentSession.tenant_schema == tenant,
            AgentSession.status == "active",
        )):
            raise PermissionError
    return levels, allowed


async def run_message(db, session, user, redis, user_message: str) -> RunResult:
    await session_access(db, user, session.factory_id, session)
    # Charge before Pi startup. Provider/transaction failures do not refund usage.
    async with agent_turn_slot(db, session.tenant_schema, user.user_id):
        result = await _run_admitted(db, session, user, user_message)
    await session_access(db, user, session.factory_id, session)
    return result


async def _run_admitted(db, session, user, user_message: str) -> RunResult:
    ctx = await build_context(db, session, user)

    async def require_session():
        levels, _ = await session_access(db, user, ctx.factory_id, session)
        ctx.permission_levels = levels

    # guardrails: input
    gr = guardrails.check_input(user_message)
    if not gr.ok:
        db.add(AgentMessage(message_id=uuid.uuid4(), session_id=session.session_id,
                            factory_id=session.factory_id, role="user", content=user_message))
        db.add(AgentMessage(message_id=uuid.uuid4(), session_id=session.session_id,
                            factory_id=session.factory_id, role="assistant",
                            content=f"已拒绝：{gr.reason}"))
        await write_audit(db, ctx, "agent_messages", session.session_id, "guardrail_block", None)
        await db.flush()
        return RunResult(assistant_text=None, blocked=True, reason=gr.reason)

    db.add(AgentMessage(message_id=uuid.uuid4(), session_id=session.session_id,
                        factory_id=session.factory_id, role="user", content=user_message))

    pc = replace(await provider_adapter.build_client(db), max_output_tokens=MAX_OUTPUT_TOKENS)
    specs = list(TOOL_REGISTRY.values())
    tools = provider_adapter.tools_schema_for(pc, specs)
    # P0 minimal: system + current user message (short-term history can be prepended in P2)
    messages = [{"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_message}]

    pending = []
    anthropic_results = []

    async def infer(index):
        if index == _MAX_ITER:
            return chat_delivery(None, pending=bool(pending))
        if anthropic_results:
            messages.append({"role": "user", "content": list(anthropic_results)})
            anthropic_results.clear()
        if len(json.dumps([messages, tools], ensure_ascii=False).encode("utf-8")) > MAX_PROMPT_BYTES:
            raise pi_agent.PiUnavailable()
        if index:
            await require_session()
            await reserve_agent_turn(db, ctx.tenant_schema, ctx.user_id)
        turn = await with_delivery_guard(
            require_session, lambda: provider_adapter.chat_with_tools(pc, messages, tools),
        )
        if not turn.tool_calls:
            return chat_delivery(turn.content, pending=bool(pending))
        if pc.provider == "openai":
            messages.append({
                "role": "assistant", "content": turn.content or "",
                "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {
                        "name": c["name"], "arguments": json.dumps(c.get("arguments") or {}),
                    }} for c in turn.tool_calls
                ],
            })
        else:
            messages.append({
                "role": "assistant",
                "content": [{"type": "text", "text": turn.content or ""}] + [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c.get("arguments") or {}}
                    for c in turn.tool_calls
                ],
            })
        # Unknown names must still reach the gateway for rejection and audit.
        return [{"name": "invoke", "call": c} for c in turn.tool_calls]

    async def execute(issued):
        await require_session()
        call = issued["call"]
        result = await gateway.invoke(ctx, call["name"], call.get("arguments") or {})
        if result.status == "pending" and result.action_id:
            pending.append(result.action_id)
        content = json.dumps(result.result if result.result is not None else {"status": result.status})
        if pc.provider == "openai":
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        else:
            anthropic_results.append({"type": "tool_result", "tool_use_id": call["id"], "content": content})
        return False

    delivery = await pi_agent.run_agent(["invoke"], infer, execute, max_turns=_MAX_ITER + 1, timeout=120)

    await require_session()
    # guardrails: output (sanitize before persisting/returning)
    assistant_text = guardrails._redact(delivery.message, ctx.factory_id)

    db.add(AgentMessage(message_id=uuid.uuid4(), session_id=session.session_id,
                        factory_id=session.factory_id, role="assistant", content=assistant_text))
    await db.flush()
    return RunResult(assistant_text=assistant_text, pending_action_ids=pending)


async def create_session(
    db: AsyncSession,
    user: User,
    factory_id: uuid.UUID,
    tenant_schema: str,
    scenario: str,
    related_entity_type: str | None = None,
    related_entity_id: uuid.UUID | None = None,
) -> AgentSession:
    s = AgentSession(
        session_id=uuid.uuid4(),
        user_id=user.user_id,
        factory_id=factory_id,
        tenant_schema=tenant_schema,
        scenario=scenario,
        status="active",
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
        task_state={"todo": []},
    )
    db.add(s)
    await db.flush()
    return s


async def build_context(db: AsyncSession, session: AgentSession, user: User) -> AgentContext:
    levels: dict[Module, PermissionLevel] = {}
    for module in Module:
        levels[module] = await get_user_permission(user, module, db)
    return AgentContext(
        db=db,
        session_id=session.session_id,
        user_id=user.user_id,
        factory_id=session.factory_id,
        tenant_schema=session.tenant_schema,
        permission_levels=levels,
        session=session,
    )
