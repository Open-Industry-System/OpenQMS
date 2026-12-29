"""Resolve controlled Pi results under the task lock, independently of the child.

Proposals stay in CAPA. Explanations use a private restricted AgentResult, sealed
against the exact run and its delivery receipts. They have no generic projection
receipts, activity pointer or share grant. Only the owner workflow can read them.
"""
import hmac
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import select

from app.models.agent_d5_basis import AgentD5BasisReceipt
from app.models.agent_d5_command import AgentD5Command
from app.models.agent_runtime_event import AgentResult
from app.models.capa_d5_proposal import CapaD5Proposal
from app.models.capa_r6 import AgentD4InputReceipt, CapaD4Candidate
from app.services.agent import guardrails
from app.services.agent.delivery import Delivery
from app.services.agent_runtime import model_egress, model_workflow
from app.services.agent_runtime.d4_text_delivery import _digest

_KEY = 'openqms.pi.delivery.v1'
_PROFILES = {model_egress.D4_PROFILE, model_egress.R6_PROFILE, model_egress.R5_PROFILE}
_UNAVAILABLE = 'Task delivery unavailable'


async def _saved(db, task, run, profile):
    if profile == model_egress.D4_PROFILE:
        query = select(CapaD4Candidate.candidate_id).where(
            CapaD4Candidate.task_id == task.task_id, CapaD4Candidate.run_id == run.run_id,
            CapaD4Candidate.report_id == task.target_capa_id)
    else:
        query = select(CapaD5Proposal.proposal_id).join(AgentD5Command,
            AgentD5Command.command_id == CapaD5Proposal.command_id).where(
            AgentD5Command.run_id == run.run_id, AgentD5Command.task_id == task.task_id,
            CapaD5Proposal.task_id == task.task_id, CapaD5Proposal.report_id == task.target_capa_id,
            CapaD5Proposal.proposal_id == AgentD5Command.proposal_id)
    return await db.scalar(query.limit(1)) is not None


async def _bindings(db, task, run, profile, epoch):
    model = AgentD4InputReceipt if profile == model_egress.D4_PROFILE else AgentD5BasisReceipt
    rows = list(await db.scalars(select(model).where(model.run_id == run.run_id)
        .order_by(model.receipt_id).execution_options(populate_existing=True)))
    binding = db.info['tenant_binding']
    if any(row.task_id != task.task_id or row.report_id != task.target_capa_id
           or row.lease_epoch != epoch or row.tenant_generation != binding.generation for row in rows):
        raise PermissionError(_UNAVAILABLE)
    pins = dict(tenant=str(binding.tenant_id), generation=binding.generation, profile=profile,
                actor=str(task.executor_user_id), task=str(task.task_id), run=str(run.run_id),
                report=str(task.target_capa_id), epoch=epoch, receipts=[str(r.receipt_id) for r in rows])
    return rows, pins


async def prepare_finish(db, current):
    """No caller-supplied status, text or checkpoint can stand in for a result."""
    profile = current.trial.profile if current.trial else None
    if profile not in _PROFILES:
        return None
    task, run = current.task, current.run
    state = model_workflow._rounds.get(model_workflow._key(current))
    if state is None or not state.pi_started:
        # Older SDK clients may deliver directly through a checked write.
        if await _saved(db, task, run, profile):
            return Delivery('proposal')
        if profile != model_egress.R5_PROFILE:
            raise ValueError(_UNAVAILABLE)
        # Legacy one-shot R5 clients returned their own answer. Require actual
        # delivered evidence instead of treating message ACK as a result.
        receipts, _ = await _bindings(db, task, run, profile, run.lease_epoch)
        if not receipts:
            raise ValueError(_UNAVAILABLE)
        outcome = Delivery('no_result', '旧版任务已读取依据，没有保存待审建议。')
    else:
        state = model_workflow._round(current)
        outcome = state.delivery
        if (outcome is None or state.question or state.uncertain_id or state.accepted != run.accepted_message_seq
                or any('result' not in call for call in state.calls.values())):
            raise ValueError(_UNAVAILABLE)
        if await _saved(db, task, run, profile):
            return Delivery('proposal')
    if outcome.kind not in ('answer', 'no_result') or not outcome.message:
        raise ValueError(_UNAVAILABLE)
    rows, pins = await _bindings(db, task, run, profile, run.lease_epoch)
    if not rows:
        # Never release a model body when there is no verified source chain.
        outcome = Delivery('no_result', '未取得可用于分析的依据，请核对报告资料和来源后重试。')
    else:
        if profile == model_egress.D4_PROFILE:
            from app.services.capa_d4_candidates import receipt_sources
            for row in rows:
                await receipt_sources(db, row, actor_id=task.executor_user_id, task=task, fresh=True)
        else:
            from app.services.capa_d5_proposals import delivered_sources
            await delivered_sources(db, current)
        outcome = Delivery(outcome.kind, guardrails._redact(outcome.message, task.factory_id)[:4000])
    payload = outcome.public()
    db.add(AgentResult(task_id=task.task_id, run_id=run.run_id, idempotency_key=_KEY,
        data_class='restricted', payload={**payload, 'seal': _digest(_KEY, [pins, payload])}))
    return outcome


async def _check_sources(db, scope, task, profile, rows):
    from app.services.agent_runtime.task_service import require_current_capa_view
    from app.services.capa_d4_candidates import receipt_sources
    from app.services.capa_d5_measures import _basis_current
    from app.services.capa_d5_proposals import _receipt_payload
    from app.services.capa_r6_delivery import validate_root_delivery_binding

    tenant = db.info['tenant_binding'].tenant_id
    target = await require_current_capa_view(db, scope, task.target_capa_id)
    for row in rows:
        if profile == model_egress.D4_PROFILE:
            await receipt_sources(db, row, actor_id=scope.user.user_id, task=task, fresh=True)
            continue
        if not hmac.compare_digest(row.basis_hmac, _digest(
                'openqms.d5.delivered-basis.v1', _receipt_payload(row, tenant))):
            raise PermissionError(_UNAVAILABLE)
        await validate_root_delivery_binding(db, row, tenant, scope=scope, fresh=True)
        sources = [SimpleNamespace(**(item | {'fmea_id': UUID(item['fmea_id'])})) for item in row.sources]
        if not sources or not await _basis_current(db, scope, target, row, sources):
            raise PermissionError(_UNAVAILABLE)


async def terminal_delivery(db, scope, task):
    from app.services.agent_runtime import task_controls, task_service

    if task.status == 'failed':
        return Delivery('failed', '分析未能完成，请先核对历史建议，再重试。')
    if task.status != 'completed':
        return None
    profile = task.model_deployment['profile']
    run = await task_controls._current_run(db, task.task_id)
    if profile not in _PROFILES or run is None or run.status != 'completed':
        return None
    if await _saved(db, task, run, profile):
        return Delivery('proposal')
    result = await db.scalar(select(AgentResult).where(AgentResult.task_id == task.task_id,
        AgentResult.run_id == run.run_id, AgentResult.idempotency_key == _KEY))
    if result is None:
        return Delivery('no_result', '本次任务未留下可核对的结果，可重新分析。')
    rows, pins = await _bindings(db, task, run, profile, run.lease_epoch - 1)
    payload = dict(result.payload)
    seal = payload.pop('seal', None)
    if (result.data_class != 'restricted' or not isinstance(seal, str)
            or not hmac.compare_digest(seal, _digest(_KEY, [pins, payload]))):
        raise PermissionError(_UNAVAILABLE)
    await _check_sources(db, scope, task, profile, rows)
    await task_service.get_task_for_view(db, scope, task.task_id)
    return Delivery(**payload)
