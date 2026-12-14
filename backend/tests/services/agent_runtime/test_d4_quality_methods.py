"""Offline contracts at the D4 model boundary, without a provider or database."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services.agent_runtime import d4_candidate_workflow as workflow
from app.services.agent_runtime import message_delivery_policy as policy


async def test_d4_alternative_turn_delivers_method_and_only_bounded_inputs(monkeypatch):
    revision = f'{policy.D4_START_MESSAGE}:revise:alternative,verify'
    actor = uuid4()
    current = SimpleNamespace(
        task=SimpleNamespace(task_id=uuid4(), executor_user_id=actor),
        trial=SimpleNamespace(profile=policy.D4_PROFILE),
        run=SimpleNamespace(accepted_message_seq=1),
    )
    row = SimpleNamespace(content=revision, sequence=1, author_id=actor, sensitivity='restricted')
    db = SimpleNamespace(scalar=AsyncMock(return_value=revision), scalars=AsyncMock(return_value=[row]))
    model = workflow.model_workflow
    context = {'d2': '孔径超差', 'd3': '隔离批次', 'fmea': {'type': 'FailureCause', 'name': '定位偏移'}}
    snapshot = SimpleNamespace(context=context, signature='signed')
    state = model.Round(snapshot=snapshot)
    monkeypatch.setattr(model, '_round', lambda identity: state)
    monkeypatch.setattr(model.runtime_access, 'require_delivery', lambda *args, **kwargs: None)
    monkeypatch.setattr(model.runtime_messages, 'require_accepted_prefix', AsyncMock())
    monkeypatch.setattr(workflow.candidates, 'current_inputs', AsyncMock(return_value=current))
    monkeypatch.setattr(workflow.candidates, 'bounded_messages', AsyncMock(return_value=None))
    send = AsyncMock(return_value={'content': '', 'tool_calls': []})
    monkeypatch.setattr(workflow, 'send_context', send)

    await workflow.next_turn(db, current, 0)

    system, inputs, request = send.await_args.kwargs['messages']
    assert system['role'] == 'system'
    for term in ('read_inputs', 'D2/D3', 'FMEA', '6M', '5Why', 'stop', 'supporting', 'opposing',
                 'missing_information', 'independent verification'):
        assert term in system['content']
    assert json.loads(inputs['content']) == context
    assert revision not in request['content']
    assert 'different causal mechanism' in request['content']
    assert 'do not invent' in request['content']
    assert 'verify the hypothesis' in request['content']


def test_alternative_stays_profile_and_sequence_bound():
    revision = f'{policy.D4_START_MESSAGE}:revise:alternative'
    for content, profile, sequence in (
        (revision + ',old candidate text', policy.D4_PROFILE, 1),
        (revision, policy.D4_PROFILE, 2),
        (revision, policy.R6_PROFILE, 1),
    ):
        with pytest.raises(ValueError, match='Revision intent unavailable'):
            policy.revision_instructions(content, profile, sequence=sequence)
    d5 = policy.revision_instructions(f'{policy.START_MESSAGE}:revise:alternative', policy.R6_PROFILE)
    assert 'corrective approach' in d5[0]
    assert '6M' not in d5[0]
