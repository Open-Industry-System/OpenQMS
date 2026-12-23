"""Host credential approval is independent of the tenant administrator."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import sys
from uuid import uuid4

import pytest

from app.models.agent_model_deployment import AgentTaskModelBinding
from app.models.agent_task import AgentTask
from app.models.user import User
from app.services.agent import provider_adapter
from app.services.agent_runtime import model_egress, r5_executor
from tests.services.agent_runtime.test_r5_model_binding import _model_http_witness


@pytest.mark.requires_db
@pytest.mark.asyncio
async def test_only_host_approved_recipient_can_obtain_a_credential(committed_runtime, monkeypatch):
    runtime = committed_runtime
    witness = await _model_http_witness()
    try:
        target = dict(credential_ref='r5-env:R5_MODEL_CREDENTIAL_SYNTHETIC', kind='local',
            provider='openai', api_protocol='chat_completions', model='synthetic',
            base_url=f'http://127.0.0.1:{witness.a.server_port}/v1', allowed_addresses=['127.0.0.1'])
        other_url = f'http://127.0.0.1:{witness.b.server_port}/v1'
        recipient = r5_executor.ApprovedRecipient(**target)
        pilot = r5_executor.ControlledPilot(r5_executor.ExecutorApproval.approve(__file__, sys.executable),
            runtime.binding.tenant_id, runtime.binding.generation, runtime.plugin_id, 0, '1.0.0',
            8000, datetime.now(UTC) + timedelta(minutes=5), model_recipients=(recipient,))
        monkeypatch.setenv('R5_MODEL_CREDENTIAL_SYNTHETIC', 'synthetic-no-real-credential')
        resolved = []

        def resolve(approved):
            resolved.append(approved)
            assert approved is recipient
            return r5_executor.resolve_credential(approved)

        async with runtime.factory(binding=runtime.binding) as db:
            db.info.update(r5_controlled_pilot=pilot, r5_credential_resolver=resolve)
            admin = await db.get(User, runtime.user_id)
            task = await db.get(AgentTask, runtime.task_id)
            request = dict(name='Synthetic', version='1', **target)
            with monkeypatch.context() as blocked:
                blocked.setattr(model_egress, '_addresses', lambda _: pytest.fail('DNS before approval'))
                for change in (dict(base_url=other_url), dict(base_url=target['base_url']+'/other'),
                        dict(model='other'), dict(api_protocol='responses'), dict(kind='cloud'),
                        dict(credential_ref='r5-env:R5_MODEL_CREDENTIAL_OTHER'), dict(allowed_addresses=['::1'])):
                    with pytest.raises(PermissionError):
                        await model_egress.register_deployment(db, admin, request | change)
                for change in (dict(tenant_id=uuid4()), dict(tenant_generation=runtime.binding.generation+1),
                               dict(installation_id=uuid4()), dict(model_recipients=())):
                    db.info['r5_controlled_pilot'] = replace(pilot, **change)
                    with pytest.raises(PermissionError):
                        await model_egress.register_deployment(db, admin, request, installation_id=runtime.plugin_id)
            db.info['r5_controlled_pilot'] = pilot
            row = await model_egress.register_deployment(db, admin, request)
            db.add(AgentTaskModelBinding(task_id=task.task_id, deployment_id=row.deployment_id,
                                         config_hmac=row.config_hmac))
            await db.commit()
            for allowed in ((), (recipient.model_copy(update={'base_url': other_url}),), (recipient, recipient)):
                db.info['r5_controlled_pilot'] = replace(pilot, model_recipients=allowed)
                with pytest.raises(PermissionError):
                    await model_egress.delivery_client(db, task, row.deployment_id)
            db.info['r5_controlled_pilot'] = pilot
            with pytest.raises(PermissionError):
                await model_egress.delivery_client(db, task, uuid4())
            assert not resolved and not witness.a.bodies and not witness.b.bodies
            client = await model_egress.delivery_client(db, task, row.deployment_id)
            try:
                turn = await provider_adapter.chat_with_tools(client, [{'role':'user','content':'synthetic'}], [])
                assert turn.content == 'synthetic D5'
                assert resolved == [recipient] and len(witness.a.bodies) == 1 and not witness.b.bodies
            finally:
                await client.client.close()
    finally:
        for server, thread in zip((witness.a, witness.b), witness.threads):
            server.shutdown()
            server.server_close()
            thread.join()


def test_private_policy_parses_only_complete_pinned_recipients(tmp_path, monkeypatch):
    import json
    from app.services.agent_runtime import controlled_policies, linux_executor

    # This test exercises private policy parsing, not kernel sandbox support.
    monkeypatch.setattr(linux_executor, 'verify_sandbox', lambda *_: None)
    approval = r5_executor.ExecutorApproval.approve(__file__, sys.executable)
    linux = approval.linux_runner_sha256 is not None
    pilot = dict(schema_version=3 if linux else 2, profile=model_egress.D4_PROFILE,
        **{k: str(v) for k, v in vars(approval).items() if v is not None},
        tenant_id=str(uuid4()), tenant_generation=1, installation_id=str(uuid4()),
        plugin_version='1', credential_epoch=0, platform_port=8080,
        expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
    recipient = dict(provider='openai', model='synthetic', api_protocol='responses', kind='local',
        credential_ref='r5-env:R5_MODEL_CREDENTIAL_SYNTHETIC', base_url='http://127.0.0.1:1/v1',
        allowed_addresses=['127.0.0.1'])
    path = tmp_path / 'policy.json'
    tmp_path.chmod(0o700)
    path.touch(mode=0o600)

    def load(**updates):
        path.write_text(json.dumps(pilot | updates))
        return controlled_policies.load_controlled_policies(path, enabled=True,
            runtime_enabled=True, tenant_mode='dev')

    assert load().model_recipients == ()
    approved = load(model_recipients=[recipient])
    assert approved.model_recipients == (r5_executor.ApprovedRecipient(**recipient),)
    for invalid in (dict(credential_ref='other'), dict(api_protocol=None), dict(secret='synthetic'),
                    dict(provider='other'), dict(allowed_addresses=[])):
        assert load(model_recipients=[recipient | invalid]) is None
    with pytest.raises(PermissionError):
        r5_executor.resolve_credential(recipient['credential_ref'])
