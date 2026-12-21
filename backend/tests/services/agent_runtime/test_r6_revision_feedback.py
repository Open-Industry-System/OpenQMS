"""Test R6 revisions against real task, source, model transport and save boundaries."""
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.agent_task import AgentTask, AgentTaskMessage
from app.models.capa_d5_proposal import CapaD5Proposal, CapaD5ProposalSource
from app.models.capa_r6 import CapaD4Candidate
from tests.e2e.test_r5_model_agent import _managed_claim, call, execute, scripted_model, workflow_call
from tests.services.agent_runtime.test_r5_model_binding import d4_text_local_trial, owned_local_trial, r5_case  # noqa: F401
from tests.services.agent_runtime.test_r6_d4_candidates import d4_case, deliver, save  # noqa: F401
from tests.services.agent_runtime.test_r6_d4_delivery import r6_delivery  # noqa: F401

pytestmark = [pytest.mark.ci_r5_native, pytest.mark.requires_db, pytest.mark.asyncio]

D4_START = 'analyze_d4_candidate_v1'
D5_START = 'deliver_d4_root_cause_candidate_v1'


async def acknowledge_start(c, expected):
    headers = {'Authorization': 'Bearer ' + c.token}
    batch = await c.client.post('/api/agent/runtime/messages/claim', json={'limit': 1}, headers=headers)
    assert batch.status_code == 200, batch.text
    assert [message['content'] for message in batch.json()['messages']] == [expected]
    ack = await c.client.post('/api/agent/runtime/messages/ack', headers=headers, json={
        'batch_id': batch.json()['batch_id'], 'through_sequence': 1,
    })
    assert ack.status_code == 200, ack.text


async def test_d4_regenerates_from_authorized_inputs_in_a_new_task(d4_case):
    c = d4_case
    await deliver(c)
    original = await save(c, 'ordinary-d4')
    assert original.status_code == 200, original.text
    original_task = c.task_id
    await acknowledge_start(c, D4_START)
    finished = await c.client.post('/api/agent/runtime/finish', json={'status': 'completed'},
        headers={'Authorization': 'Bearer ' + c.token})
    assert finished.status_code == 200, finished.text
    c.witness.a.bodies.clear()

    revision = f'{D4_START}:revise:concise,verify'
    c.create_body = dict(c.create_body, request_key=uuid4().hex, initial_text=revision)
    await _managed_claim(c)
    assert c.task_id != original_task
    replay = await c.client.post('/api/agent/tasks', json=c.create_body)
    assert replay.status_code == 201 and replay.json()['task_id'] == str(c.task_id), replay.text
    conflict = await c.client.post('/api/agent/tasks',
        json=c.create_body | {'initial_text': f'{D4_START}:revise:detail'})
    assert conflict.status_code == 409, conflict.text
    headers = {'Authorization': 'Bearer ' + c.token}
    one_shot = await c.client.post('/api/agent/runtime/model/infer', json={'operation': 'propose_d4'}, headers=headers)
    assert one_shot.status_code == 403, one_shot.text
    unacknowledged = await c.client.post('/api/agent/runtime/model/infer', json={'operation': 'workflow'}, headers=headers)
    assert unacknowledged.status_code == 403, unacknowledged.text
    assert c.witness.a.bodies == []

    await acknowledge_start(c, revision)
    new_text = '检查定位销磨损并验证孔径变化'
    scripted_model(c, [call('read_inputs'), call('save_candidate', {'text': new_text}, 'save'),
                       {'content': 'private provider response'}])
    inference = '/api/agent/runtime/model/infer'
    completed = await c.client.post(inference, json={'operation': 'agent'}, headers=headers)
    assert completed.status_code == 200 and completed.json() == {'status': 'completed'}
    for operation in ('workflow', 'agent', 'propose_d4'):
        denied = await c.client.post(inference, json={'operation': operation}, headers=headers)
        assert denied.status_code == 403
    first_body, second_body, _ = c.witness.a.bodies
    first_prompt = next(message['content'] for message in first_body['messages'] if message['role'] == 'user')
    assert 'Use concise wording' in first_prompt
    assert 'verify the hypothesis' in first_prompt
    assert revision not in first_prompt
    assert '待验证：定位销磨损' not in json.dumps(second_body, ensure_ascii=False)
    assert '孔径测量超出上限' in json.dumps(second_body, ensure_ascii=False)
    assert c.witness.b.bodies == []
    async with c.session() as db:
        rows = {item.task_id: item for item in await db.scalars(select(CapaD4Candidate))}
        assert set(rows) == {original_task, c.task_id}
        assert rows[original_task].state == rows[c.task_id].state == 'pending'
        assert rows[original_task].original_text == '待验证：定位销磨损'
        assert rows[c.task_id].original_text == new_text


async def test_alternative_after_confirmation_keeps_formal_root_private_and_unchanged(d4_case):
    from app.api.capa_r6 import router
    from app.models.capa import CAPAEightD

    c = d4_case
    c.app.include_router(router)
    await deliver(c)
    saved = await save(c, 'original')
    assert saved.status_code == 200
    await acknowledge_start(c, D4_START)
    finished = await c.client.post('/api/agent/runtime/finish', json={'status': 'completed'},
        headers={'Authorization': 'Bearer ' + c.token})
    assert finished.status_code == 200
    url = f'/api/capa/{c.report_id}/d4-candidates'
    item, = (await c.admin.get(url)).json()['items']
    edited = '受限正式根因，员工修改后确认'
    confirmation = await c.admin.post(f"{url}/{item['candidate_id']}/confirm", json={
        'operation_key': 'confirm-first', 'final_text': edited,
        'expected_candidate_version': item['version'], 'expected_material_version': item['material_version'],
    })
    assert confirmation.status_code == 200, confirmation.text
    c.witness.a.bodies.clear()
    revision = f'{D4_START}:revise:alternative'
    c.create_body = dict(c.create_body, request_key=uuid4().hex, initial_text=revision)
    await _managed_claim(c)
    await acknowledge_start(c, revision)
    hypothesis = '量具偏差是否导致读数偏大，需交叉复测'
    scripted_model(c, [call('read_inputs'), call('save_candidate', {'text': hypothesis}, 'other'),
                       {'content': 'done'}])
    result = await c.client.post('/api/agent/runtime/model/infer', json={'operation': 'agent'},
        headers={'Authorization': 'Bearer ' + c.token})
    assert result.status_code == 200 and result.json()['status'] == 'completed', result.text
    outbound = json.dumps(c.witness.a.bodies, ensure_ascii=False)
    assert 'different causal mechanism' in outbound and '5Why' in outbound
    assert edited not in outbound and item['original_text'] not in outbound
    async with c.session() as db:
        assert (await db.get(CAPAEightD, c.report_id)).d4_root_cause == edited
        rows = await db.scalars(select(CapaD4Candidate).where(CapaD4Candidate.report_id == c.report_id))
        assert {r.original_text: r.state for r in rows} == {item['original_text']: 'adopted', hypothesis: 'pending'}


async def test_d5_binds_current_source_checks_confirmation_and_saves_two_proposals(r6_delivery):
    c = r6_delivery
    revision = f'{D5_START}:revise:actionable,prevention'
    c.create_body = dict(c.create_body, request_key=uuid4().hex, initial_text=revision)
    del c.create_body['derived_source_scope']
    wrong_source = await c.client.post('/api/agent/tasks', json=c.create_body | {
        'derived_source_scope': dict(c.source_scope, fmea_id=str(uuid4())),
    })
    assert wrong_source.status_code in {403, 404}, wrong_source.text
    await _managed_claim(c)
    headers = {'Authorization': 'Bearer ' + c.token}
    one_shot = await c.client.post('/api/agent/runtime/model/infer', json={}, headers=headers)
    assert one_shot.status_code == 403, one_shot.text
    await acknowledge_start(c, revision)

    values = ['按批复测定位销磨损', '建立定位销更换标准']
    save_calls = [call('save_proposal', {'text': value}, f'save-{index}')['tool_calls'][0]
                  for index, value in enumerate(values)]
    scripted_model(c, [
        call('read_d4'),
        call('request_supplement', {'question': '是否只使用当前已授权来源？'}, 'question'),
        {'content': None, 'tool_calls': save_calls},
    ])
    first = await workflow_call(c)
    read = await execute(c, first['tool_calls'][0]['id'])
    assert read.status_code == 200 and read.json()['status'] == 'read', read.text
    second = await workflow_call(c, 1)
    before_confirmation = await c.client.post('/api/agent/runtime/capa/d5/proposals',
        json={'command_key': 'before-confirmation', 'text': 'should never save'}, headers=headers)
    assert before_confirmation.status_code == 403, before_confirmation.text
    question_id = second['tool_calls'][0]['id']
    waiting = await execute(c, question_id)
    assert waiting.status_code == 200 and waiting.json() == {'status': 'waiting'}, waiting.text

    workflow = await c.client.get(f'/api/agent/tasks/{c.task_id}/workflow')
    assert workflow.json()['question'] == '是否只使用当前已授权来源？'
    assert workflow.json()['checkpoint_id']
    for content in [
        '自由文本不应当作为新来源',
        '{"intent":"continue_d5","additional_context":"none","additional_context":"secret"}',
        '{"intent":"continue_d4","additional_context":"none"}',
        revision,
    ]:
        rejected = await c.client.post(f'/api/agent/tasks/{c.task_id}/messages',
            json={'idempotency_key': uuid4().hex, 'content': content})
        assert rejected.status_code in {403, 409}, rejected.text
    confirmation = await c.client.post(f'/api/agent/tasks/{c.task_id}/messages', json={
        'idempotency_key': 'confirm-current-source',
        'content': '{"intent":"continue_d5","additional_context":"none"}',
    })
    assert confirmation.status_code == 202, confirmation.text
    accepted = await execute(c, question_id)
    assert accepted.status_code == 200 and accepted.json()['accepted_sequence'] == 2, accepted.text
    third = await workflow_call(c, 2)
    for proposal in third['tool_calls']:
        saved = await execute(c, proposal['id'])
        assert saved.status_code == 200, saved.text

    prompt = next(message['content'] for message in c.witness.a.bodies[0]['messages'] if message['role'] == 'user')
    assert all(phrase in prompt for phrase in ('concrete next actions', 'prevent recurrence', 'request_supplement',
        'additional_context none', 'exactly two'))
    assert revision not in prompt and c.witness.b.bodies == []
    async with c.session() as db:
        proposals = list(await db.scalars(select(CapaD5Proposal).where(CapaD5Proposal.task_id == c.task_id)))
        assert {proposal.original_text for proposal in proposals} == set(values)
        assert all(proposal.state == 'pending' for proposal in proposals)
        for proposal in proposals:
            source = await db.scalar(select(CapaD5ProposalSource).where(
                CapaD5ProposalSource.proposal_id == proposal.proposal_id))
            assert (source.fmea_id, source.node_id) == (c.fmea_id, 'cause-A')
        contents = list(await db.scalars(select(AgentTaskMessage.content).where(
            AgentTaskMessage.task_id == c.task_id).order_by(AgentTaskMessage.sequence)))
        assert contents == [revision, '{"intent":"continue_d5","additional_context":"none"}']


async def test_task_creation_rejects_malformed_and_wrong_profile_revision_requests(d4_case):
    c = d4_case
    for content in [
        f'{D5_START}:revise:concise', f'{D4_START}:revise:', f'{D4_START}:revise:verify,verify',
        f'{D4_START}:revise:concise,detail', f'{D4_START}:revise:bullets,simple,verify,risk,evidence',
        f'{D4_START}:revise:verify, risk', f'{D4_START}:revise:verify\n自由文本',
        f'{D4_START}:revise:other', f' {D4_START.upper()}:revise:verify',
    ]:
        response = await c.client.post('/api/agent/tasks', json=c.create_body | {'initial_text': content})
        assert response.status_code == 409, response.text
    async with c.session() as db:
        assert await db.scalar(select(AgentTask).where(AgentTask.request_key == c.create_body['request_key'])) is None


async def test_old_r5_model_cannot_use_r6_revision_protocol(r5_case):
    c = r5_case
    revision = await c.client.post('/api/agent/tasks', json=c.create_body | {'initial_text': f'{D5_START}:revise:risk'})
    assert revision.status_code == 409, revision.text
    ordinary = await c.client.post('/api/agent/tasks', json=c.create_body)
    assert ordinary.status_code == 201 and ordinary.json()['status'] == 'ready', ordinary.text


async def test_d4_explanation_requires_current_sources(d4_case):  # noqa: F811 (imported pytest fixture)
    await _check_explanation('d4', d4_case)


async def test_d5_explanation_requires_current_sources(r6_delivery):  # noqa: F811 (imported pytest fixture)
    await _check_explanation('d5', r6_delivery)


async def _check_explanation(profile, c):
    from sqlalchemy import update
    from app.models.agent_runtime_event import AgentResult
    from app.models.audit import AuditLog
    from app.models.role import RolePermission
    from app.services.agent_runtime import model_workflow

    marker = D4_START if profile == 'd4' else D5_START
    c.create_body = dict(c.create_body, initial_text=marker)
    await _managed_claim(c)
    await acknowledge_start(c, marker)
    headers = {'Authorization': 'Bearer ' + c.token}
    finish = '/api/agent/runtime/finish'
    # Just acknowledging a request cannot fulfil it.
    premature = await c.client.post(finish, json={'status': 'completed'}, headers=headers)
    assert premature.status_code == 409
    explanation = '请交叉复测量具并核对定位销磨损记录'
    expected = {'kind': 'no_result' if profile == 'd4' else 'answer', 'message': explanation}
    scripted_model(c, [
        call('read_inputs' if profile == 'd4' else 'read_d4'),
        {'content': json.dumps(expected, ensure_ascii=False) if profile == 'd4' else explanation},
    ])
    inferred = await c.client.post('/api/agent/runtime/model/infer', json={'operation': 'agent'}, headers=headers)
    assert inferred.json() == {'status': 'completed'}
    finished = await c.client.post(finish, json={'status': 'completed'}, headers=headers)
    assert finished.status_code == 200, finished.text
    for key in list(model_workflow._rounds):
        if key[1] == c.run_id:
            model_workflow._expire(key)
    url = f'/api/agent/tasks/{c.task_id}/workflow'
    answer = await c.client.get(url)
    assert answer.status_code == 200 and answer.json()['delivery'] == expected, answer.text
    assert answer.headers['cache-control'] == 'no-store'
    async with c.session() as db:
        assert not await db.scalar(select(CapaD4Candidate).where(CapaD4Candidate.task_id == c.task_id))
        assert not await db.scalar(select(CapaD5Proposal).where(CapaD5Proposal.task_id == c.task_id))
        result = await db.scalar(select(AgentResult).where(AgentResult.task_id == c.task_id))
        assert result.data_class == 'restricted'
        audit = await db.scalar(select(AuditLog).where(AuditLog.action == 'FINISH_AGENT_RUN',
                                                       AuditLog.record_id == result.run_id))
        assert audit.changed_fields['delivery_kind'] == expected['kind']
        assert explanation not in str(audit.changed_fields)
        await db.execute(update(RolePermission).where(RolePermission.role_id == c.role_id,
                         RolePermission.module == 'fmea').values(permission_level=0))
        await db.commit()
    denied = await c.client.get(url)
    assert denied.status_code == 403 and explanation not in denied.text
