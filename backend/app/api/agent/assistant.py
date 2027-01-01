"""Page assistant. D4/D5 task creation remains a separate employee action."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.search import _get_search_service
from app.core.deps import RequestScope, get_request_scope
from app.core.tenant import tenant_schema
from app.schemas.agent import AssistantQuestion, AssistantReply, LotCheck
from app.services.agent import assistant, assistant_lot
from app.services.agent.assistant_capacity import AssistantBusy
from app.services.agent.pi_agent import PiUnavailable
from app.services.agent.provider_adapter import ProviderNotConfiguredError
from app.services.egress_guard import GuardedProviderError
from app.services.search_service import SearchService

router = APIRouter()


@router.post("/assistant/lot/check", status_code=204)
async def check_lot(
    body: LotCheck, request: Request, response: Response,
    scope: RequestScope = Depends(get_request_scope),
    search: SearchService = Depends(_get_search_service),
):
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    try:
        await assistant_lot.verify(search.db, scope, tenant_schema(request), body.report_id, body.receipt, lock=True)
    except (PermissionError, LookupError):
        raise HTTPException(403, "请重新查询当前批次", headers=headers) from None


@router.post("/assistant", response_model=AssistantReply)
async def chat(
    body: AssistantQuestion, request: Request, response: Response,
    scope: RequestScope = Depends(get_request_scope),
    search: SearchService = Depends(_get_search_service),
):
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    try:
        return await assistant.answer(body, scope, search, tenant_schema(request))
    except AssistantBusy as exc:
        raise HTTPException(429, "AI 助手繁忙，请稍后重试", headers={**headers, "Retry-After": str(getattr(exc, "retry_after", 5))}) from None
    except (PermissionError, LookupError):
        raise HTTPException(403, "当前对话或资料不可用", headers=headers) from None
    except (PiUnavailable, ProviderNotConfiguredError, GuardedProviderError, TimeoutError):
        raise HTTPException(503, "AI 助手暂不可用", headers=headers) from None
