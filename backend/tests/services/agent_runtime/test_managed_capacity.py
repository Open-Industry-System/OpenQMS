"""Managed launches share the page assistant budget, including interrupted requests."""
import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.agent_tasks import launch_model_task
from app.config import settings
from app.core.tenant_transaction import TenantBinding
from app.services.agent.assistant_capacity import AssistantBusy, inference_slot
from app.services.agent_runtime import model_workflow, pi_workflow, r5_executor


def actor():
    return SimpleNamespace(user=SimpleNamespace(user_id=uuid4()))


@pytest.mark.asyncio
async def test_managed_burst_denied_before_claim_without_attachments(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_TASK_ATTACHMENTS_ENABLED", False)
    managed = AsyncMock(return_value={'status': 'executed'})
    monkeypatch.setattr(r5_executor, '_managed_run', managed)
    owner, peer = actor(), actor()
    tenant = TenantBinding(uuid4(), 'tenant_a', 1, 'business')
    other = TenantBinding(uuid4(), 'tenant_b', 1, 'business')

    async def deny(binding, scope):
        async with AsyncSession(db.bind, info={'tenant_binding': binding}) as session:
            with pytest.raises(HTTPException) as rejected:
                await launch_model_task(uuid4(), scope, session)
            assert rejected.value.status_code == 429
            assert rejected.value.headers['Cache-Control'] == 'no-store'
            assert rejected.value.headers['Retry-After'] == '5'

    async with AsyncExitStack() as leases:
        await leases.enter_async_context(inference_slot(db.bind, tenant.schema_name, owner.user.user_id))
        await asyncio.gather(*(deny(tenant, owner) for _ in range(12)))
        await leases.enter_async_context(inference_slot(db.bind, tenant.schema_name, uuid4()))
        await deny(tenant, peer)
        for _ in range(2):
            await leases.enter_async_context(inference_slot(db.bind, 'tenant_c', uuid4()))
        await deny(other, peer)
        managed.assert_not_awaited()
        assert not r5_executor._launches
    async with AsyncSession(db.bind, info={'tenant_binding': tenant}) as session:
        result = await launch_model_task(uuid4(), owner, session)
        assert result.status_code == 200
    managed.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_retains_slot_until_controlled_and_pi_drained(db, monkeypatch):
    owner = actor()
    tenant = TenantBinding(uuid4(), 'tenant_a', 1, 'business')
    started, worker_exit = threading.Event(), threading.Event()
    drained = asyncio.Event()
    state = model_workflow.Round()
    entered, allow_finish = asyncio.Event(), asyncio.Event()
    identity = SimpleNamespace(trial=SimpleNamespace(profile=pi_workflow.model_egress.R6_PROFILE),
                               _token='synthetic', binding=tenant)

    async def turn(*args):
        entered.set()
        await allow_finish.wait()
        return {'content': 'synthetic answer', 'tool_calls': []}

    monkeypatch.setattr(model_workflow, '_round', lambda _: state)
    monkeypatch.setattr(pi_workflow.runtime_access, 'verify_runtime_identity', AsyncMock(return_value=identity))
    monkeypatch.setattr(model_workflow, 'next_turn', turn)

    def controlled(*args, **kwargs):
        started.set()
        assert worker_exit.wait(timeout=20)

    original_expire = model_workflow._expire

    def expire(key):
        original_expire(key)
        drained.set()

    async def drive(*args, **kwargs):
        await r5_executor._wait_for_workers(
            r5_executor._execute_and_reap(None, 0, b'', (tenant.tenant_id, uuid4(), 1), state))

    monkeypatch.setattr(r5_executor, 'run_controlled', controlled)
    monkeypatch.setattr(r5_executor, '_managed_run', drive)
    monkeypatch.setattr(model_workflow, '_expire', expire)
    async with AsyncSession(db.bind, info={'tenant_binding': tenant}) as session:
        task = asyncio.create_task(r5_executor.managed_run(session, owner, uuid4()))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            pi = asyncio.create_task(pi_workflow.run(AsyncMock(), identity))
            await asyncio.wait_for(entered.wait(), 10)
            task.cancel()
            with pytest.raises(AssistantBusy):
                await r5_executor.managed_run(session, owner, uuid4())
            worker_exit.set()
            await asyncio.wait_for(drained.wait(), 5)
            task.cancel()
            with pytest.raises(AssistantBusy):
                await r5_executor.managed_run(session, owner, uuid4())
            assert not task.done()
        finally:
            worker_exit.set()
            allow_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert pi.done() and pi.result() == {'status': 'completed'}
    async with inference_slot(db.bind, tenant.schema_name, owner.user.user_id):
        assert not r5_executor._launches


@pytest.mark.asyncio
async def test_round_replay_cache_is_bounded_without_evicting_live_tokens(monkeypatch):
    wf = model_workflow
    monkeypatch.setattr(wf, '_rounds', {})
    monkeypatch.setattr(wf, '_expired', {})
    monkeypatch.setattr(wf, 'MAX_ROUND_KEYS', 8)
    clock = SimpleNamespace(now=101.0)
    monkeypatch.setattr(wf, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    identity = SimpleNamespace(binding=SimpleNamespace(tenant_id=uuid4()), _token='test-only',
        run=SimpleNamespace(run_id=uuid4(), lease_epoch=1, lease_expires_at=datetime.now(UTC)+timedelta(minutes=5)))
    for _ in range(20):
        for _ in range(wf.MAX_ROUND_KEYS):
            identity.run.run_id = uuid4()
            state = wf.begin_round(identity)
            wf._expire(wf._key(identity))
            assert state.timer.cancelled() and not state.token
            with pytest.raises(PermissionError):
                wf.begin_round(identity)
        assert len(wf._expired) == wf.MAX_ROUND_KEYS
        identity.run.run_id = uuid4()
        with pytest.raises(PermissionError):
            wf.begin_round(identity)
        clock.now += settings.AGENT_RUN_TOKEN_TTL_MINUTES * 60 + 1
    identity.run.lease_expires_at = datetime.now(UTC)-timedelta(seconds=1)
    with pytest.raises(PermissionError):
        wf.begin_round(identity)
    assert not wf._expired and not wf._rounds
