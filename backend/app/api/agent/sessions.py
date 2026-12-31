"""Agent session endpoints — create + list."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope, get_db, get_request_scope
from app.core.factory_scope import check_factory_access
from app.core.tenant import tenant_schema
from app.models.agent import AgentSession
from app.schemas.agent import SessionCreate, SessionOut
from app.services.agent import harness
from app.services.search_budget import KnowledgeBusy, reserve_session_creation

router = APIRouter(prefix="/sessions", tags=["agent-sessions"])


async def _require_access(db, scope, session=None):
    try:
        _, factories = await harness.session_access(db, scope.user, scope.effective_factory_id, session)
        return factories
    except PermissionError:
        raise HTTPException(403, "无权访问助手会话") from None


@router.post("", response_model=SessionOut, status_code=201)
async def create_session(
    req: SessionCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    factory_id = scope.effective_factory_id
    if factory_id is None:
        raise HTTPException(status_code=400, detail="无法确定工厂")
    check_factory_access(factory_id, scope)
    await _require_access(db, scope)
    try:
        await reserve_session_creation(db, tenant_schema(request), scope.user.user_id)
    except KnowledgeBusy as exc:
        raise HTTPException(429, "新建会话数量已达上限", headers={"Retry-After": str(exc.retry_after)}) from None
    session = await harness.create_session(
        db,
        scope.user,
        factory_id,
        tenant_schema(request),
        req.scenario,
        req.related_entity_type,
        req.related_entity_id,
    )
    await _require_access(db, scope, session)
    await db.commit()
    await _require_access(db, scope, session)
    return SessionOut.model_validate(session)


@router.get("", response_model=list[SessionOut])
async def list_sessions(
    request: Request,
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    factory_id = scope.effective_factory_id
    factories = await _require_access(db, scope)
    stmt = select(AgentSession).where(
        AgentSession.user_id == scope.user.user_id,
        AgentSession.tenant_schema == tenant_schema(request),
    )
    if factory_id is not None:
        stmt = stmt.where(AgentSession.factory_id == factory_id)
    if factories is not None:
        stmt = stmt.where(AgentSession.factory_id.in_(factories))
    stmt = stmt.order_by(AgentSession.created_at.desc(), AgentSession.session_id).limit(limit).offset(offset)
    sessions = (await db.scalars(stmt)).all()
    current = await _require_access(db, scope)
    return [SessionOut.model_validate(s) for s in sessions if current is None or s.factory_id in current]
