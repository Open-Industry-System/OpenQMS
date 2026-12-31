"""Agent message endpoint — synchronous agent loop."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_db, get_request_scope
from app.core.factory_scope import check_factory_access
from app.models.agent import AgentSession
from app.schemas.agent import MessageCreate, MessageOut
from app.services.agent import harness
from app.services.agent.assistant_capacity import AssistantBusy
from app.services.agent.pi_agent import PiUnavailable
from app.services.agent.provider_adapter import ProviderNotConfiguredError
from app.services.egress_guard import GuardedProviderError

router = APIRouter(prefix="/sessions", tags=["agent-messages"])


@router.post("/{session_id}/messages", response_model=MessageOut)
async def post_message(
    session_id: uuid.UUID,
    req: MessageCreate,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    result = await db.execute(
        select(AgentSession).where(AgentSession.session_id == session_id)
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    check_factory_access(session.factory_id, scope)
    if scope.effective_factory_id is not None and scope.effective_factory_id != session.factory_id:
        raise HTTPException(403, "无权访问助手会话")
    if session.user_id != scope.user.user_id:
        raise HTTPException(status_code=403, detail="无权操作他人会话")
    try:
        run_result = await harness.run_message(
            db, session, scope.user, redis=None, user_message=req.content
        )
        await db.commit()
        await harness.session_access(db, scope.user, session.factory_id, session)
    except PermissionError:
        raise HTTPException(403, "无权访问助手会话", headers={"Cache-Control": "no-store"}) from None
    except AssistantBusy as exc:
        raise HTTPException(429, "AI 助手繁忙，请稍后重试", headers={
            "Cache-Control": "no-store", "Retry-After": str(getattr(exc, "retry_after", 5)),
        }) from None
    except (PiUnavailable, TimeoutError, ProviderNotConfiguredError, GuardedProviderError):
        await db.rollback()
        raise HTTPException(status_code=503, detail="AI 助手暂不可用") from None
    return MessageOut(
        assistant_text=run_result.assistant_text,
        blocked=run_result.blocked,
        reason=run_result.reason,
    )
