"""Poll a managed Pi run from an employee request while the provider is busy."""
import asyncio

import pytest
from sqlalchemy import select, update

from app.models.agent_model_deployment import AgentModelDeployment
from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_task import AgentRun, AgentTask
from app.models.audit import AuditLog
from app.models.role import RolePermission
from app.services.agent_runtime.model_egress import PinnedTransport
from tests.e2e.test_r5_model_agent import _managed_claim, call, scripted_model
from tests.services.agent_runtime.d4_fixture_support import prepared_local_trial, prepared_text_trial  # noqa: F401
from tests.services.agent_runtime.test_r5_model_binding import r5_case  # noqa: F401
from tests.services.agent_runtime.test_r6_d4_candidates import d4_case  # noqa: F401
from tests.services.agent_runtime.test_r6_d4_delivery import r6_delivery  # noqa: F401
from tests.services.agent_runtime.test_r6_revision_feedback import D4_START, D5_START, acknowledge_start

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


@pytest.mark.parametrize('revoke', [None, 'fmea', 'pause'])
async def test_d4_progress(d4_case, monkeypatch, revoke):  # noqa: F811 (imported pytest fixture)
    await _check_progress(d4_case, monkeypatch, D4_START, 'read_inputs', revoke)


@pytest.mark.parametrize('revoke', [None, 'capa', 'deployment', 'restore'])
async def test_d5_progress(r6_delivery, monkeypatch, revoke):  # noqa: F811 (imported pytest fixture)
    await _check_progress(r6_delivery, monkeypatch, D5_START, 'read_d4', revoke)


async def _check_progress(c, monkeypatch, marker, read, revoke):
    c.create_body['initial_text'] = marker
    await _managed_claim(c)
    await acknowledge_start(c, marker)
    explanation = '请交叉复测量具并核对定位销磨损记录'
    scripted_model(c, [call(read), {'content': explanation}])
    entered, release = asyncio.Event(), asyncio.Event()
    # Pause during the actual request while the provider response is in flight.
    method = 'handle_async_request'
    original = getattr(PinnedTransport, method)

    async def slow_turn(*args, **kwargs):
        result = await original(*args, **kwargs)
        if len(c.witness.a.bodies) == 2:
            entered.set()
            try:
                await asyncio.wait_for(release.wait(), timeout=45)
            except TimeoutError:
                pytest.fail('Provider barrier expired before the employee poll completed')
        return result

    monkeypatch.setattr(PinnedTransport, method, slow_turn)
    headers = {'Authorization': 'Bearer ' + c.token}
    url = f'/api/agent/tasks/{c.task_id}/workflow'
    inference = asyncio.create_task(c.client.post(
        '/api/agent/runtime/model/infer', json={'operation': 'agent'}, headers=headers))
    try:
        await asyncio.wait_for(entered.wait(), timeout=45)
        async with c.session() as db:
            # A real independent transaction can acquire every shared write
            # fence while the SDK still awaits a response, even on this task.
            for column, value in (
                (AgentPluginInstallation.installation_id, c.r5_id),
                (AgentTask.task_id, c.task_id), (AgentRun.run_id, c.run_id),
                (AgentModelDeployment.deployment_id, c.model_id),
            ):
                assert await db.scalar(select(column).where(column == value).with_for_update(nowait=True))
        # Release the probe's own locks before history takes its final
        # authorization fence. The provider remains paused throughout.
        assert not inference.done()
        history = await asyncio.wait_for(c.client.get(
            '/api/agent/runtime/messages/history', headers=headers), timeout=5)
        assert history.status_code == 200, history.text
        assert history.json()['complete']
        progress = await asyncio.wait_for(c.client.get(url), timeout=10)
        assert progress.status_code == 200, progress.text
        assert progress.headers['cache-control'] == 'no-store'
        assert progress.json() == {'status': 'running', 'question': None, 'checkpoint_id': None}
        if revoke == 'pause':
            paused = await asyncio.wait_for(c.client.post(f'/api/agent/tasks/{c.task_id}/control', json={
                'action': 'pause', 'run_id': str(c.run_id), 'expected_epoch': c.epoch,
                'idempotency_key': 'pause-during-egress',
            }), timeout=5)
            assert paused.status_code == 200, paused.text
        elif revoke == 'deployment':
            disabled = await asyncio.wait_for(c.admin.post(f'/api/agent/models/{c.model_id}/revoke'), timeout=5)
            assert disabled.status_code == 200, disabled.text
        elif revoke == 'restore':
            # A revoke/restore cycle invalidates the old attempt even if
            # ordinary permission checks would once again succeed.
            async with c.session() as db:
                role_id = c.role_id
                permission = RolePermission.permission_level
                stmt = update(RolePermission).where(RolePermission.role_id == role_id,
                                                    RolePermission.module == 'capa')
                original_level = await db.scalar(select(permission).where(
                    RolePermission.role_id == role_id, RolePermission.module == 'capa'))
                await db.execute(stmt.values(permission_level=0))
                await db.commit()
                await db.execute(stmt.values(permission_level=original_level))
                await db.commit()
        elif revoke:
            async with asyncio.timeout(3), c.session() as db:
                await db.execute(update(RolePermission).where(
                    RolePermission.role_id == c.role_id, RolePermission.module == revoke,
                ).values(permission_level=0))
                await db.commit()
            denied = await asyncio.wait_for(c.client.get(url), timeout=10)
            assert denied.status_code == 403, denied.text
            assert denied.headers['cache-control'] == 'no-store'
            assert denied.json() == {'detail': 'Model workflow unavailable'}
        assert not inference.done()
    finally:
        release.set()
        response = await inference
    if revoke:
        assert response.status_code == 403 and explanation not in response.text
        async with c.session() as db:
            actions = list(await db.scalars(select(AuditLog.action).where(
                AuditLog.action.in_(['MODEL_EGRESS_ATTEMPT', 'MODEL_EGRESS_COMPLETED']))))
            assert actions.count('MODEL_EGRESS_ATTEMPT') == 2
            assert actions.count('MODEL_EGRESS_COMPLETED') == 1
        return
    assert response.json() == {'status': 'completed'}, response.text
    finished = await c.client.post('/api/agent/runtime/finish', json={'status': 'completed'}, headers=headers)
    assert finished.status_code == 200, finished.text
    result = await c.client.get(url)
    assert result.status_code == 200, result.text
    assert result.json()['status'] == 'completed'
    assert result.json()['delivery'] == {'kind': 'answer', 'message': explanation}


async def test_status_during_installation_change_returns_retry(r6_delivery):  # noqa: F811
    c = r6_delivery
    await _managed_claim(c)
    url = f'/api/agent/tasks/{c.task_id}/workflow'
    async with c.session() as db:
        await db.scalar(select(AgentPluginInstallation).where(
            AgentPluginInstallation.installation_id == c.r5_id).with_for_update())
        response = await asyncio.wait_for(c.client.get(url), timeout=5)
        assert response.status_code == 503
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['retry-after'] == '1'
    assert (await c.client.get(url)).status_code == 200
