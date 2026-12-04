"""Default-off plugin runtime endpoints; business admission belongs to services."""
from app.schemas.capa_d5_staff import D5CheckpointCreate
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from app.services.agent_runtime import d5_commands
from app.schemas.agent_d5_command import D5Command
from app.services.capa_review_guard import ReviewedContentLocked

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.agent_tasks import require_task_runtime, runtime_error
from app.database import get_db
from app.schemas.agent_control import RuntimeFinish, RuntimeFinishOut
from app.schemas.agent_runtime import EvidenceCapabilityID, EvidenceQuery, ReadonlyCheckpointCreate, ReadonlyCheckpointOut, MessageHistoryHTTPQuery, MessageHistoryOut
from app.schemas.agent_runtime import MessageAck, MessageAckOut, MessageBatch, MessageClaim, RunClaim, RunClaimOut, RuntimeCapabilities, CapaContextQuery, RuntimeEventCreate, RuntimeEventOut, RuntimeResultCreate, RuntimeResultOut
from app.services.agent_runtime import run_dispatch, runtime_access, runtime_messages, readonly_delivery, task_controls, checkpoint_service, d4_text_delivery

from app.services.agent_runtime import model_egress

router = APIRouter(prefix="/api/agent/runtime", tags=["agent-runtime"],
    dependencies=[Depends(require_task_runtime)])


async def get_runtime_identity(request: Request, db: AsyncSession = Depends(get_db)):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid run credential")
    try:
        return await runtime_access.verify_runtime_identity(db, header[7:],
            getattr(request.state, "tenant_binding", None))
    except PermissionError:
        raise HTTPException(status_code=401, detail="Invalid run credential") from None


@router.post("/claim", response_model=RunClaimOut)
async def claim(body: RunClaim, request: Request, db: AsyncSession = Depends(get_db)):
    try:
        return await run_dispatch.claim_run(db, getattr(request.state, "tenant_binding", None),
            body.installation_id, body.secret, body.request_key)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/capabilities", response_model=RuntimeCapabilities)
async def capabilities(identity=Depends(get_runtime_identity), db: AsyncSession = Depends(get_db)):
    try:
        return await runtime_access.get_capabilities(db, identity)
    except PermissionError:
        raise HTTPException(status_code=401, detail="Invalid run credential") from None


@router.post("/messages/claim", response_model=MessageBatch)
async def claim_messages(body: MessageClaim, identity=Depends(get_runtime_identity),
                         db: AsyncSession = Depends(get_db)):
    try:
        return await runtime_messages.claim_messages(db, identity, body.limit)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/messages/ack", response_model=MessageAckOut)
async def ack_messages(body: MessageAck, identity=Depends(get_runtime_identity),
                       db: AsyncSession = Depends(get_db)):
    try:
        return await runtime_messages.ack_messages(db, identity, body.batch_id, body.through_sequence)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/capa/context")
async def capa_context(query: CapaContextQuery = Query(), identity=Depends(get_runtime_identity),
                       db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.get_capa_context(db, identity, query.report_id, query.view)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/capa/d4/root-cause-text")
async def d4_root_cause_text(identity=Depends(get_runtime_identity), db: AsyncSession = Depends(get_db)):
    try:
        return await d4_text_delivery.get_d4_root_cause_text(db, identity)
    except (PermissionError, LookupError, ValueError):
        await db.rollback()
        raise HTTPException(status_code=403, detail="Source unavailable") from None
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=503, detail="Delivery unavailable") from None


@router.get("/evidence/{capability}/sources")
async def evidence_sources(capability: EvidenceCapabilityID, identity=Depends(get_runtime_identity),
                           db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.list_evidence_objects(db, identity, capability)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/evidence/{capability}")
async def evidence_context(capability: EvidenceCapabilityID, query: EvidenceQuery = Query(),
                           identity=Depends(get_runtime_identity), db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.get_evidence_context(db, identity, capability, query.object_id, query.lookup)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/events", response_model=RuntimeEventOut)
async def record_event(body: RuntimeEventCreate, identity=Depends(get_runtime_identity),
                       db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.record_event(db, identity, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/results", response_model=RuntimeResultOut)
async def save_result(body: RuntimeResultCreate, identity=Depends(get_runtime_identity),
                      db: AsyncSession = Depends(get_db)):
    try:
        return await readonly_delivery.save_result(db, identity, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/finish", response_model=RuntimeFinishOut)
async def finish(body: RuntimeFinish, identity=Depends(get_runtime_identity),
                  db: AsyncSession = Depends(get_db)):
    try:
        return await task_controls.finish_run(db, identity, body.status)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/checkpoints", response_model=ReadonlyCheckpointOut)
async def save_checkpoint(body: ReadonlyCheckpointCreate, identity=Depends(get_runtime_identity),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await checkpoint_service.save_checkpoint(db, identity, body)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.get("/messages/history", response_model=MessageHistoryOut)
async def message_history(query: MessageHistoryHTTPQuery = Query(), identity=Depends(get_runtime_identity),
                          db: AsyncSession = Depends(get_db)):
    try:
        return await runtime_messages.get_message_history(db, identity, query.after_sequence, query.limit)
    except (PermissionError, LookupError, ValueError) as exc:
        raise runtime_error(exc) from None


@router.post("/capa/d5/proposals")
async def d5_proposal_command(body: D5Command, identity=Depends(get_runtime_identity),
                              db: AsyncSession = Depends(get_db)):
    try:
        result = await d5_commands.save_proposal(db, identity, body)
        return JSONResponse(jsonable_encoder(result), headers={'Cache-Control': 'no-store'})
    except PermissionError:
        await db.rollback()
        raise HTTPException(status_code=403, detail='D5 command unavailable', headers={'Cache-Control': 'no-store'}) from None
    except (ValueError, ReviewedContentLocked):
        await db.rollback()
        raise HTTPException(status_code=409, detail='D5 command conflict', headers={'Cache-Control': 'no-store'}) from None
    except DBAPIError:
        await db.rollback()
        raise HTTPException(status_code=409, detail='D5 command retry required', headers={'Cache-Control': 'no-store'}) from None




@router.post('/capa/d5/checkpoints')
async def save_d5_checkpoint(body: D5CheckpointCreate, identity=Depends(get_runtime_identity),
        db: AsyncSession = Depends(get_db)):
    headers = {'Cache-Control': 'no-store'}
    try:
        result = await checkpoint_service.save_d5_checkpoint(db, identity)
        return JSONResponse(jsonable_encoder(result), headers=headers)
    except (PermissionError, LookupError):
        await db.rollback()
        raise HTTPException(status_code=403, detail='D5 checkpoint unavailable', headers=headers) from None
    except (ValueError, DBAPIError):
        await db.rollback()
        raise HTTPException(status_code=409, detail='D5 checkpoint conflict', headers=headers) from None


@router.post('/model/infer')
async def model_inference(body: model_egress.InferenceRequest, identity=Depends(get_runtime_identity), db: AsyncSession = Depends(get_db)):
    try:
        return await model_egress.infer(db, identity, body)
    except (PermissionError, LookupError, ValueError):
        await db.rollback()
        raise HTTPException(status_code=403, detail='Model deployment unavailable') from None


from app.services.agent_runtime import model_workflow


@router.post('/model/tools')
async def model_tool(body: model_workflow.ToolRequest, identity=Depends(get_runtime_identity), db: AsyncSession=Depends(get_db)):
    try:
        result = await model_workflow.execute_tool(db, identity, body)
        return JSONResponse(jsonable_encoder(result), headers={'Cache-Control':'no-store'})
    except (PermissionError, LookupError, ValueError, ReviewedContentLocked):
        await db.rollback()
        raise HTTPException(status_code=403, detail='Model tool unavailable', headers={'Cache-Control':'no-store'}) from None
    except (DBAPIError, OSError):
        await db.rollback()
        raise HTTPException(status_code=409, detail='Retry original issued tool ID', headers={'Cache-Control':'no-store'}) from None
