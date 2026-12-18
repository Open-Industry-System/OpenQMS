"""Cross-module delivery contract. Real Pi, synthetic provider and authorized tools."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.agent import pi_agent
from app.services.agent.delivery import Delivery, task_delivery
from app.services.agent_runtime import message_delivery_policy as policy
from app.services.agent_runtime import d4_candidate_workflow, model_egress, model_workflow, pi_workflow


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', [[], Delivery('failed'), Delivery('answer', ' '), Delivery('no_result')])
async def test_a_plugin_cannot_treat_a_bare_pi_stop_as_delivery(stop):
    with pytest.raises(pi_agent.PiUnavailable):
        await pi_agent.run_agent([], AsyncMock(return_value=stop), AsyncMock(), max_turns=1, timeout=10)


@pytest.mark.parametrize('body', [' ', 'null', '[]', '{}', '""', '{"kind":"proposal","message":"done"}'])
def test_no_empty_or_self_attested_proposals(body):
    assert not task_delivery(body, saved=False).valid


@pytest.mark.asyncio
@pytest.mark.parametrize('profile,read,save', [
    (model_egress.D4_PROFILE, 'read_inputs', 'save_candidate'),
    (model_egress.R6_PROFILE, 'read_d4', 'save_proposal'),
])
@pytest.mark.parametrize('last,expected', [
    ('初步分析，须独立核对', 'answer'),
    ('{"kind":"no_result","message":"请补充测量记录"}', 'no_result'),
    ('已保存两条建议', 'answer'),
    ('', 'failed'),
    (None, 'proposal'),
])
async def test_identical_turns_have_identical_outcomes(monkeypatch, profile, read, save, last, expected):
    state = model_workflow.Round()
    identity = SimpleNamespace(trial=SimpleNamespace(profile=profile), _token='local-test', binding=object())
    monkeypatch.setattr(model_workflow, '_round', lambda _: state)
    monkeypatch.setattr(pi_workflow.runtime_access, 'verify_runtime_identity', AsyncMock(return_value=identity))
    provider = d4_candidate_workflow if profile == model_egress.D4_PROFILE else model_workflow
    turns = [{'tool_calls': [{'id': 'read', 'name': read}], 'content': 'progress only'}]
    receipts = [{'status': 'read'}]
    if expected == 'proposal':
        turns.append({'tool_calls': [{'id': 'write', 'name': save}]})
        receipts.append({'status': 'saved'})
    turns.append({'tool_calls': [], 'content': last})
    monkeypatch.setattr(provider, 'next_turn', AsyncMock(side_effect=turns))
    execute = AsyncMock(side_effect=receipts)
    monkeypatch.setattr(model_workflow, 'execute_tool', execute)
    if expected == 'failed':
        with pytest.raises(PermissionError):
            await pi_workflow.run(AsyncMock(), identity)
        assert state.delivery is None
    else:
        # No provider body in the response crossing the executor boundary.
        assert await pi_workflow.run(AsyncMock(), identity) == {'status': 'completed'}
        assert state.delivery.kind == expected
        if expected == 'answer':
            assert state.delivery.message == last
        elif expected == 'no_result':
            assert state.delivery.message == '请补充测量记录'
    assert execute.await_count == len(receipts)


@pytest.mark.asyncio
@pytest.mark.parametrize("alternative", [False, True])
async def test_d4_tool_delivers_method_and_only_bounded_inputs(monkeypatch, alternative):
    revision = policy.D4_START_MESSAGE + (':revise:alternative,verify' if alternative else '')
    actor = uuid4()
    current = SimpleNamespace(
        task=SimpleNamespace(task_id=uuid4(), executor_user_id=actor),
        trial=SimpleNamespace(profile=policy.D4_PROFILE),
        run=SimpleNamespace(accepted_message_seq=1),
    )
    row = SimpleNamespace(content=revision, sequence=1, author_id=actor, sensitivity='restricted')
    db = SimpleNamespace(scalar=AsyncMock(return_value=revision), scalars=AsyncMock(side_effect=[[row], []]))
    workflow = d4_candidate_workflow
    model = model_workflow
    context = {'d2': '孔径超差', 'd3': '隔离批次', 'fmea': {'type': 'FailureCause', 'name': '定位偏移'}}
    snapshot = SimpleNamespace(context=context, signature='signed')
    state = model.Round()
    monkeypatch.setattr(model, '_round', lambda identity: state)
    monkeypatch.setattr(model.runtime_access, 'require_delivery', lambda *args, **kwargs: None)
    monkeypatch.setattr(model.runtime_messages, 'require_accepted_prefix', AsyncMock())
    monkeypatch.setattr(workflow.candidates, 'current_inputs', AsyncMock(return_value=current))
    monkeypatch.setattr(workflow.candidates, 'bounded_messages', AsyncMock(return_value=None))
    monkeypatch.setattr(workflow.candidates, 'build_context', AsyncMock(return_value=snapshot))
    db.commit = AsyncMock()
    send = AsyncMock(side_effect=[
        {'content': '', 'tool_calls': [{'name': 'read_inputs', 'id': 'read', 'arguments': {}}]},
        {'content': '核对量具', 'tool_calls': []},
    ])
    monkeypatch.setattr(workflow, 'send_context', send)

    first = await workflow.next_turn(db, current, 0)
    assert '孔径超差' not in str(send.await_args.kwargs['messages'])
    opaque = await workflow.execute_tool(db, current, model.ToolRequest(call_id=first['tool_calls'][0]['id']))
    assert opaque == {'status': 'prepared'}
    await workflow.next_turn(db, current, 1)
    system, request, call, inputs = send.await_args.kwargs['messages']
    assert inputs['role'] == 'tool' and inputs['tool_call_id'] == call['tool_calls'][0]['id']
    assert system['role'] == 'system'
    for term in ('read_inputs', 'D2/D3', 'FMEA', '6M', '5Why', 'stop', 'supporting', 'opposing',
                 'missing_information', 'independent verification'):
        assert term in system['content']
    assert json.loads(inputs['content']) == {'status': 'read', 'context': context}
    assert 'save_candidate' in request['content']
    if not alternative:
        assert 'different causal mechanism' not in request['content']
        return
    assert revision not in request['content']
    assert 'different causal mechanism' in request['content']
    assert 'do not invent' in request['content']
    assert 'verify the hypothesis' in request['content']
