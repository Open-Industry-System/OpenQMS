"""Default-off, target-bound task creation and instruction queue APIs."""
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from app.schemas.capa_d5_staff import D5BatchWithdraw
from uuid import UUID
import logging
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.deps import RequestScope, get_request_scope
from app.database import get_db
from app.schemas.agent_control import (TaskControl, TaskControlOut, ActivityHTTPQuery, ActivityPage,
    InstallationDirectoryQuery, InstallationDirectory, AvailabilityQuery, RuntimeAvailability, TaskCapabilityDirectory)
from app.schemas import pfmea_control_draft as control
from app.services.agent_runtime import pfmea_control_drafts
from app.schemas.agent_runtime import RuntimeResultOut, ReadonlyCheckpointView
from app.schemas.agent_iqc_evidence import EvidenceOptions, EvidenceQuery, EvidenceStart
from app.services.agent_runtime import iqc_evidence
from app.schemas.agent_d4_recovery import D4RecoveryCreate, D4RecoveryView
from app.schemas.investigation_draft import InvestigationCreate, InvestigationDecision, InvestigationList, InvestigationOut
from app.services.agent_runtime import investigation_drafts
from app.schemas.agent_task import (
    DraftRequestCreate, DraftRequestDecision, DraftRequestList, DraftRequestOut, SetApprovalMode,
    PFMEADraftCreate, PFMEADraftList, PFMEADraftOut, ResultShareCreate, ResultShareList, ResultShareOut,
    SCARDraftBatch, SCARDraftCreate, SCARDraftList, SCARDraftOut, SCARDraftPreview, SCARDraftSource,
    TaskCreate, TaskList, TaskMessageAccepted, TaskMessageCreate, TaskOut,
)
from app.services.agent_runtime.message_limits import MessageBusy, TaskMessageLimit
from app.services.agent_runtime import draft_requests, message_queue, pfmea_drafts, result_shares, task_service, readonly_delivery, scar_drafts, task_controls, checkpoint_service, task_reads, d4_recovery, control_authority_fence
from app.services.capa_review_guard import ReviewedContentLocked



class _RecoveryAccessLogFilter(logging.Filter):
    """Do not log unvalidated identifiers or query strings on recovery routes."""
    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path = unquote(urlsplit(args[2]).path)
            if path.startswith('/api/agent/tasks/') and '/d4-recovery-checkpoints' in path:
                record.args = (*args[:2], '/api/agent/tasks/{task_id}/d4-recovery-checkpoints', *args[3:])
        return True


_access_logger = logging.getLogger('uvicorn.access')
if not any(isinstance(item, _RecoveryAccessLogFilter) for item in _access_logger.filters):
    _access_logger.addFilter(_RecoveryAccessLogFilter())


def require_task_runtime() -> None:
    if not settings.AGENT_TASK_RUNTIME_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


def runtime_error(exc: Exception) -> HTTPException:
    """Translate business errors without echoing database/driver details."""
    if isinstance(exc, TaskMessageLimit):
        return HTTPException(status_code=409, detail="TASK_MESSAGE_LIMIT")
    if isinstance(exc, MessageBusy):
        return HTTPException(status_code=429, detail="TASK_MESSAGE_BUSY", headers={"Retry-After": "60"})
    if isinstance(exc, task_service.TaskCreationLimit):
        return HTTPException(status_code=429, detail="TASK_CREATION_LIMIT")
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="Access denied")
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail="Not Found")
    return HTTPException(status_code=409, detail="Operation conflicts with current state")


router = APIRouter(prefix="/api/agent/tasks", tags=["agent-tasks"],
    dependencies=[Depends(require_task_runtime)])


def _recovery_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail='Invalid request') from None


@router.post('/{task_id}/d4-recovery-checkpoints', response_model=D4RecoveryView)
async def create_d4_recovery_checkpoint(task_id: str, request: Request,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    identifier = _recovery_uuid(task_id)
    try:
        body = D4RecoveryCreate.model_validate(await request.json())
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail='Invalid request') from None
    try:
        return await d4_recovery.create_checkpoint(db, scope, identifier, body.run_id, body.expected_epoch)
    except control_authority_fence.ControlFenceBusy:
        raise HTTPException(status_code=503, detail='Recovery unavailable') from None
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get('/{task_id}/d4-recovery-checkpoints/{checkpoint_id}', response_model=D4RecoveryView)
async def get_d4_recovery_checkpoint(task_id: str, checkpoint_id: str,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    identifier, checkpoint = _recovery_uuid(task_id), _recovery_uuid(checkpoint_id)
    try:
        return await d4_recovery.get_checkpoint(db, scope, identifier, checkpoint)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(body: TaskCreate, scope: RequestScope = Depends(get_request_scope),
                      db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.create_task(db, scope, body.report_id, body.installation_id,
            body.request_key, body.initial_text, approval_mode=body.approval_mode, derived_source_scope=body.derived_source_scope, model_deployment_id=body.model_deployment_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/iqc-evidence/options", response_model=EvidenceOptions)
async def iqc_options(body: EvidenceQuery, response: Response, scope: RequestScope = Depends(get_request_scope),
                      db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    try:
        return await iqc_evidence.options(db, scope, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/iqc-evidence", response_model=TaskOut, status_code=201)
async def start_iqc_evidence(body: EvidenceStart, scope: RequestScope = Depends(get_request_scope),
                             db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.create_task(db, scope, body.report_id, body.installation_id,
            str(body.request_key), iqc_evidence.INSTRUCTION, review=body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("", response_model=TaskList)
async def list_tasks(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                     scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.list_for_initiator(db, scope, page, page_size)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/availability", response_model=RuntimeAvailability)
async def availability(query: AvailabilityQuery = Query(), scope: RequestScope = Depends(get_request_scope)):
    return {"enabled": True}


@router.get("/installations", response_model=InstallationDirectory)
async def installations(query: InstallationDirectoryQuery = Query(),
                         scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await task_reads.list_installations(db, scope, query.report_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/activity", response_model=ActivityPage)
async def activity(task_id: UUID, query: ActivityHTTPQuery = Query(),
                   scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await task_reads.get_activity(db, scope, task_id, **query.model_dump())
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/capabilities", response_model=TaskCapabilityDirectory)
async def capabilities(task_id: UUID, scope: RequestScope = Depends(get_request_scope),
                       db: AsyncSession = Depends(get_db)):
    try:
        return await task_reads.list_task_capabilities(db, scope, task_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(task_id: UUID, scope: RequestScope = Depends(get_request_scope),
                   db: AsyncSession = Depends(get_db)):
    try:
        return await task_service.get_task_for_view(db, scope, task_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.put("/{task_id}/approval-mode", response_model=TaskOut)
async def set_approval_mode(task_id: UUID, body: SetApprovalMode,
                            scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await draft_requests.set_approval_mode(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/investigation-drafts", response_model=InvestigationList)
async def list_investigations(task_id: UUID, page: int = Query(1, ge=1), page_size: int = Query(5, ge=1, le=10),
                              scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await investigation_drafts.list_drafts(db, scope, task_id, page, page_size)
    except (PermissionError, LookupError, ValueError, control_authority_fence.ControlFenceBusy) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/investigation-drafts", response_model=InvestigationOut, status_code=201)
async def request_investigation(task_id: UUID, body: InvestigationCreate,
                                scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await investigation_drafts.request_draft(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError, control_authority_fence.ControlFenceBusy) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/investigation-drafts/{draft_id}/decision", response_model=InvestigationOut)
async def decide_investigation(task_id: UUID, draft_id: UUID, body: InvestigationDecision,
                               scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await investigation_drafts.decide(db, scope, task_id, draft_id, body)
    except (PermissionError, LookupError, ValueError, control_authority_fence.ControlFenceBusy) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/draft-requests", response_model=DraftRequestList)
async def list_draft_requests(task_id: UUID, page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=50),
                              scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await draft_requests.list_drafts(db, scope, task_id, page, page_size)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/draft-requests", response_model=DraftRequestOut, status_code=201)
async def request_draft(task_id: UUID, body: DraftRequestCreate,
                        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await draft_requests.request_draft(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError, ReviewedContentLocked) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/draft-requests/{request_id}/decision", response_model=DraftRequestOut)
async def decide_draft(task_id: UUID, request_id: UUID, body: DraftRequestDecision,
                       scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await draft_requests.decide_draft(db, scope, task_id, request_id, body)
    except (PermissionError, LookupError, ValueError, ReviewedContentLocked) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/scar-drafts", response_model=SCARDraftList)
async def list_scar_drafts(task_id: UUID, scope: RequestScope = Depends(get_request_scope),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await scar_drafts.list_drafts(db, scope, task_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/scar-drafts/batches", response_model=list[SCARDraftBatch])
async def list_scar_batches(task_id: UUID, result_id: UUID, scope: RequestScope = Depends(get_request_scope),
                            db: AsyncSession = Depends(get_db)):
    try:
        return await scar_drafts.list_batches(db, scope, task_id, result_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/scar-drafts/preview", response_model=SCARDraftPreview)
async def preview_scar_draft(task_id: UUID, body: SCARDraftSource, scope: RequestScope = Depends(get_request_scope),
                             db: AsyncSession = Depends(get_db)):
    try:
        return await scar_drafts.preview_draft(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/scar-drafts", response_model=SCARDraftOut, status_code=201)
async def request_scar_draft(task_id: UUID, body: SCARDraftCreate, scope: RequestScope = Depends(get_request_scope),
                             db: AsyncSession = Depends(get_db)):
    try:
        return await scar_drafts.request_draft(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/scar-drafts/{draft_id}/decision", response_model=SCARDraftOut)
async def decide_scar_draft(task_id: UUID, draft_id: UUID, body: DraftRequestDecision,
                            scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await scar_drafts.decide_draft(db, scope, task_id, draft_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


async def _control_review(db, scope, task_id, body):
    try:
        return await pfmea_control_drafts.review(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError, control_authority_fence.ControlFenceBusy) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/pfmea-control-drafts/choices", response_model=control.Choices)
async def choices_pfmea_control(task_id: UUID, body: control.Source,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    return await _control_review(db, scope, task_id, body)


@router.post("/{task_id}/pfmea-control-drafts/preview", response_model=control.Preview)
async def preview_pfmea_control(task_id: UUID, body: control.Proposal,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    return await _control_review(db, scope, task_id, body)


@router.post("/{task_id}/pfmea-control-drafts/save", response_model=control.Saved)
async def save_pfmea_control(task_id: UUID, body: control.Confirmation,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    return await _control_review(db, scope, task_id, body)


@router.get("/{task_id}/pfmea-revision-drafts", response_model=PFMEADraftList)
async def list_pfmea_revision_drafts(task_id: UUID, scope: RequestScope = Depends(get_request_scope),
                                     db: AsyncSession = Depends(get_db)):
    try:
        return await pfmea_drafts.list_drafts(db, scope, task_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/pfmea-revision-drafts", response_model=PFMEADraftOut, status_code=201)
async def request_pfmea_revision_draft(task_id: UUID, body: PFMEADraftCreate,
                                       scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await pfmea_drafts.request_draft(db, scope, task_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/pfmea-revision-drafts/{draft_id}/decision", response_model=PFMEADraftOut)
async def decide_pfmea_revision_draft(task_id: UUID, draft_id: UUID, body: DraftRequestDecision,
                                      scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await pfmea_drafts.decide_draft(db, scope, task_id, draft_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/messages", response_model=TaskMessageAccepted, status_code=202)
async def append_message(task_id: UUID, body: TaskMessageCreate,
                         scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        task = await task_service.get_task_for_view(db, scope, task_id)
        return await message_queue.append_task_message(db, task, scope, body.content, body.idempotency_key)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/results/{result_id}", response_model=RuntimeResultOut)
async def get_result(task_id: UUID, result_id: UUID,
                     scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.get_result_for_view(db, scope, task_id, result_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/shared-results/{share_id}", response_model=RuntimeResultOut)
async def get_shared_result(share_id: UUID, scope: RequestScope = Depends(get_request_scope),
                            db: AsyncSession = Depends(get_db)):
    try:
        return await result_shares.get_shared_result(db, scope, share_id)
    except (PermissionError, LookupError, ValueError):
        raise HTTPException(status_code=404, detail="Not Found") from None


@router.get("/{task_id}/results/{result_id}/shares", response_model=ResultShareList)
async def list_result_shares(task_id: UUID, result_id: UUID, scope: RequestScope = Depends(get_request_scope),
                             db: AsyncSession = Depends(get_db)):
    try:
        return await result_shares.list_shares(db, scope, task_id, result_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/results/{result_id}/shares", response_model=ResultShareOut, status_code=201)
async def share_result(task_id: UUID, result_id: UUID, body: ResultShareCreate,
                       scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await result_shares.share_result(db, scope, task_id, result_id, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.delete("/{task_id}/results/{result_id}/shares/{share_id}", status_code=204)
async def revoke_result_share(task_id: UUID, result_id: UUID, share_id: UUID,
                              scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        await result_shares.revoke_share(db, scope, task_id, result_id, share_id)
        return Response(status_code=204)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/{task_id}/control", response_model=TaskControlOut)
async def control_task(task_id: UUID, body: TaskControl,
                       scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        return await task_controls.control_task(db, scope, task_id, body)
    except control_authority_fence.ControlFenceBusy:
        raise HTTPException(status_code=503, detail='Recovery unavailable') from None
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/{task_id}/checkpoints/{checkpoint_id}", response_model=ReadonlyCheckpointView)
async def get_checkpoint(task_id: UUID, checkpoint_id: UUID,
                         scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    try:
        task = await task_service.get_task_for_view(db, scope, task_id)
        if await d4_recovery.is_text_task(db, task):
            raise LookupError('Checkpoint not found')
        return await checkpoint_service.get_checkpoint_for_view(db, scope, task_id, checkpoint_id)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None




@router.get('/{task_id}/d5-checkpoints')
async def list_d5_checkpoints(task_id: UUID, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    headers = {'Cache-Control': 'no-store'}
    try:
        result = await task_controls.d5_checkpoint_history(db, scope, task_id, page=page, page_size=page_size)
    except (PermissionError, LookupError):
        await db.rollback()
        raise HTTPException(status_code=404, detail='D5 checkpoint unavailable', headers=headers) from None
    return JSONResponse(jsonable_encoder(result), headers=headers)


@router.get('/{task_id}/d5-checkpoints/{checkpoint_id}/proposals')
async def d5_checkpoint_proposals(task_id: UUID, checkpoint_id: UUID,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    headers = {'Cache-Control': 'no-store'}
    try:
        result = await task_controls.d5_checkpoint_candidates(db, scope, task_id, checkpoint_id)
    except (PermissionError, LookupError):
        await db.rollback()
        raise HTTPException(status_code=404, detail='D5 checkpoint unavailable', headers=headers) from None
    return JSONResponse(jsonable_encoder(result), headers=headers)


@router.post('/{task_id}/d5-checkpoints/{checkpoint_id}/proposals/withdraw')
async def withdraw_d5_checkpoint_proposals(task_id: UUID, checkpoint_id: UUID, body: D5BatchWithdraw,
        scope: RequestScope = Depends(get_request_scope), db: AsyncSession = Depends(get_db)):
    result = await task_controls.withdraw_d5_after_checkpoint(db, scope, task_id, checkpoint_id,
        proposal_ids=body.proposal_ids, operation_key=body.operation_key, reason=body.reason)
    return JSONResponse(jsonable_encoder(result), headers={'Cache-Control': 'no-store'})


@router.post('/{task_id}/launch')
async def launch_model_task(task_id: UUID, scope: RequestScope=Depends(get_request_scope), db: AsyncSession=Depends(get_db)):
    from app.services.agent.assistant_capacity import AssistantBusy
    from app.services.agent_runtime import r5_executor
    try:
        result = await r5_executor.managed_run(db, scope, task_id)
        return JSONResponse(jsonable_encoder(result), headers={'Cache-Control':'no-store'})
    except AssistantBusy:
        await db.rollback()
        raise HTTPException(status_code=429, detail='MODEL_LAUNCH_BUSY',
                            headers={'Retry-After': '5', 'Cache-Control': 'no-store'}) from None
    except (PermissionError, LookupError, ValueError):
        await db.rollback()
        raise HTTPException(status_code=403,detail='Model launch unavailable',headers={'Cache-Control':'no-store'}) from None


@router.get('/{task_id}/workflow')
async def model_workflow_status(task_id: UUID, scope: RequestScope=Depends(get_request_scope), db: AsyncSession=Depends(get_db)):
    from app.services.agent_runtime import model_workflow
    try:
        result=await model_workflow.status(db,scope,task_id)
        return JSONResponse(jsonable_encoder(result),headers={'Cache-Control':'no-store'})
    except model_workflow.StatusBusy:
        await db.rollback()
        raise HTTPException(status_code=503, detail='Workflow update in progress',
                            headers={'Cache-Control': 'no-store', 'Retry-After': '1'}) from None
    except (PermissionError, LookupError, ValueError):
        await db.rollback()
        raise HTTPException(status_code=403,detail='Model workflow unavailable',headers={'Cache-Control':'no-store'}) from None


from app.schemas.agent_d4_candidate import D4BatchWithdraw

@router.post('/{task_id}/d4-checkpoints/{checkpoint_id}/candidates/withdraw')
async def withdraw_d4_checkpoint_candidates(task_id: UUID, checkpoint_id: UUID, body: D4BatchWithdraw,
        scope: RequestScope=Depends(get_request_scope),db: AsyncSession=Depends(get_db)):
    from app.services.agent_runtime.d4_candidate_checkpoints import withdraw_after_checkpoint
    result=await withdraw_after_checkpoint(db,scope,task_id,checkpoint_id,body)
    return JSONResponse(jsonable_encoder(result),headers={'Cache-Control':'no-store'})


@router.get('/{task_id}/d4-checkpoints')
async def list_d4_candidate_checkpoints(task_id:UUID,page:int=Query(1,ge=1),page_size:int=Query(20,ge=1,le=100),
        scope:RequestScope=Depends(get_request_scope),db:AsyncSession=Depends(get_db)):
    from app.services.agent_runtime.d4_candidate_checkpoints import history
    try:
        result=await history(db,scope,task_id,page=page,page_size=page_size)
        return JSONResponse(jsonable_encoder(result),headers={'Cache-Control':'no-store'})
    except (PermissionError,LookupError,ValueError) as error:
        raise runtime_error(error) from None


@router.get('/{task_id}/d4-checkpoints/{checkpoint_id}/candidates')
async def list_d4_checkpoint_candidates(task_id:UUID,checkpoint_id:UUID,
        scope:RequestScope=Depends(get_request_scope),db:AsyncSession=Depends(get_db)):
    from app.services.agent_runtime.d4_candidate_checkpoints import checkpoint_candidates
    try:
        result=await checkpoint_candidates(db,scope,task_id,checkpoint_id)
        return JSONResponse(jsonable_encoder(result),headers={'Cache-Control':'no-store'})
    except (PermissionError,LookupError,ValueError) as error:
        raise runtime_error(error) from None
