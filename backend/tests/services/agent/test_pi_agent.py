"""Real Pi dependency and the platform trust boundary, without provider access."""
import asyncio
import json

import pytest

from app.services.agent import pi_agent
from app.services.agent.delivery import Delivery

pytestmark = pytest.mark.asyncio


async def test_real_pi_dispatches_ordered_calls_and_waits_without_receiving_provider_data(monkeypatch):
    frames, events = [], []
    original = asyncio.create_subprocess_exec

    async def inspect(*args, **kwargs):
        assert kwargs['env'] == {}
        assert '--permission' in args
        child = await original(*args, **kwargs)
        write = child.stdin.write

        def record(data):
            frames.append(json.loads(data))
            write(data)

        child.stdin.write = record
        return child

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', inspect)
    calls = [{'name': 'ask', 'id': 'private-id', 'arguments': {'text': 'private-input'}},
             {'name': 'save', 'id': 'private-write'}]

    async def infer(index):
        events.append(index)
        return calls if index == 0 else Delivery('answer', 'private-reply')

    async def execute(call):
        events.append(call['id'])
        return len(events) == 2

    result = await pi_agent.run_agent(['ask', 'save'], infer, execute, max_turns=2, timeout=10)
    assert result == Delivery('answer', 'private-reply')
    assert events == [0, 'private-id', 'private-id', 'private-write', 1]
    assert 'private' not in json.dumps(frames)
    assert [item['name'] for item in frames[1]['calls']] == ['ask', 'save']
    assert frames[2:] == [{'waiting': True}, {'waiting': False}, {'waiting': False}, {'calls': []}]


async def test_missing_pi_stops_before_model_or_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(pi_agent, 'ROOT', tmp_path)

    async def forbidden(*_):
        pytest.fail('must not fall back to a local agent loop')

    with pytest.raises(pi_agent.PiUnavailable):
        await pi_agent.run_agent([], forbidden, forbidden, max_turns=1, timeout=5)


async def test_pi_does_not_continue_after_tool_denied():
    events = []

    async def infer(index):
        events.append(index)
        return [{'name': 'read'}, {'name': 'save'}]

    async def deny(call):
        events.append(call['name'])
        raise PermissionError('revoked')

    with pytest.raises(PermissionError):
        await pi_agent.run_agent(['read', 'save'], infer, deny, max_turns=2, timeout=5)
    assert events == [0, 'read']


async def test_pi_rejects_excess_turn_before_provider():
    events = []

    async def infer(index):
        events.append(index)
        return [{'name': 'read'}]

    async def execute(call):
        return False

    with pytest.raises(pi_agent.PiUnavailable):
        await pi_agent.run_agent(['read'], infer, execute, max_turns=1, timeout=5)
    assert events == [0]


@pytest.mark.parametrize('failure', [PermissionError, OSError])
async def test_capa_pi_permission_loss_never_retries_but_lost_receipt_keeps_id(monkeypatch, failure):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.agent_runtime import model_workflow, pi_workflow

    workflow = SimpleNamespace(pi_started=False, turns={}, calls={}, deadline=time.monotonic() + 10)
    identity = SimpleNamespace(trial=SimpleNamespace(profile=pi_workflow.model_egress.R6_PROFILE),
                               _token='private-token', binding=object())
    monkeypatch.setattr(model_workflow, '_round', lambda _: workflow)
    monkeypatch.setattr(pi_workflow.runtime_access, 'verify_runtime_identity', AsyncMock(return_value=identity))
    turns = AsyncMock(side_effect=[
        {'tool_calls': [{'id': 'original', 'name': 'save_proposal'}]}, {'tool_calls': []},
    ])
    monkeypatch.setattr(model_workflow, 'next_turn', turns)
    save = AsyncMock(side_effect=[failure('denied or lost'), {'status': 'saved'}])
    monkeypatch.setattr(model_workflow, 'execute_tool', save)
    db = AsyncMock()
    if failure is PermissionError:
        with pytest.raises(PermissionError):
            await pi_workflow.run(db, identity)
        assert turns.await_count == save.await_count == 1
    else:
        assert await pi_workflow.run(db, identity) == {'status': 'completed'}
        assert [record.args[2].call_id for record in save.await_args_list] == ['original', 'original']
    with pytest.raises(PermissionError):
        await pi_workflow.run(db, identity)
