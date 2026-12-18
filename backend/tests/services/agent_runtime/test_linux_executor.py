"""Linux process isolation and one-endpoint relay checks with synthetic data."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import sys
from threading import Thread
from uuid import uuid4

import pytest

from app.services.agent_runtime import linux_executor, r5_executor


def test_linux_relay_rejects_unapproved_origin_and_route():
    for request in (b'["model/infer", {"operation":"workflow"}]', b'["model/tools", {"call_id":"legacy"}]'):
        with pytest.raises(PermissionError):
            linux_executor._forward(request, 8000, {}, 0)
    with pytest.raises(PermissionError):
        linux_executor._config(b'{"api_origin":"http://localhost:8000"}', 8000)
    with pytest.raises(PermissionError):
        linux_executor._forward(b'["../metadata", {}]', 8000, {}, 0)


@pytest.fixture
def relay_witness():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, self.headers['Authorization'], self.headers['X-Tenant-ID'], body))
            self.send_response(200)
            self.end_headers()
            reply = {'messages/claim': {'messages': []}, 'model/infer': {'status': 'completed'}}.get(
                self.path.removeprefix('/api/agent/runtime/'), {})
            self.wfile.write(json.dumps(reply).encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield httpd.server_port, calls
        finally:
            httpd.shutdown()
            thread.join()


@pytest.mark.skipif(
    platform.system() != 'Linux' or os.getenv('OPENQMS_LINUX_EXECUTOR_WITNESS') != '1',
    reason='Requires an opted-in Linux kernel sandbox',
)
def test_real_linux_worker_permissions_and_platform_relay(tmp_path, relay_witness, monkeypatch):
    port, calls = relay_witness
    monkeypatch.setenv('R5_MODEL_CREDENTIAL_SECRET_WITNESS', 'synthetic-parent-value')
    secret_file = tmp_path / 'synthetic-private-file'
    secret_file.write_text('protected')
    request = json.dumps({'api_origin': f'http://127.0.0.1:{port}',
                          'token': 'synthetic-platform-token', 'tenant_slug': 'synthetic-tenant'}).encode()

    def run(artifact, *, d4=False):
        payload = json.loads(request)
        if d4:
            payload['profile'] = 'model_d4_candidate_v1'
        approval = r5_executor.ExecutorApproval.approve(artifact, sys.executable)
        return r5_executor.run_controlled(approval, platform_port=port, request=json.dumps(payload).encode(), timeout=5)

    pinned_worker = Path(__file__).resolve().parents[3] / 'examples' / 'd5_proposal_agent.py'
    approval = r5_executor.ExecutorApproval.approve(pinned_worker, sys.executable)
    policy = {
        **{name: str(value) for name, value in vars(approval).items()},
        'schema_version': 3,
        'profile': 'model_d4_candidate_v1',
        'tenant_id': str(uuid4()),
        'tenant_generation': 1,
        'installation_id': str(uuid4()),
        'credential_epoch': 0,
        'plugin_version': 'r6-linux-test',
        'platform_port': port,
        'expires_at': (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    }
    assert r5_executor.parse_controlled_pilot({**policy, 'schema_version': 2}) is None
    assert r5_executor.parse_controlled_pilot(policy).approval == approval
    changed_broker = tmp_path / 'changed_broker.py'
    changed_broker.write_bytes(r5_executor.LINUX_BROKER.read_bytes() + b'\n# changed')
    with monkeypatch.context() as patch:
        patch.setattr(r5_executor, 'LINUX_BROKER', changed_broker)
        assert r5_executor.parse_controlled_pilot(policy) is None
    r5_executor_approval = replace(approval, linux_runner_sha256='0' * 64)
    with pytest.raises(PermissionError):
        r5_executor.run_controlled(r5_executor_approval, platform_port=port, request=request)

    assert run(pinned_worker).returncode == 0
    assert calls[1][-1] == {'operation': 'agent'}
    assert [call[0] for call in calls] == ['/api/agent/runtime/' + route
                                         for route in ('messages/claim', 'model/infer', 'finish')]
    assert all(call[1:3] == ('Bearer synthetic-platform-token', 'synthetic-tenant') for call in calls)

    assert run(pinned_worker, d4=True).returncode == 0
    assert [call[0] for call in calls[3:]] == ['/api/agent/runtime/' + route for route in (
        'messages/claim', 'model/infer', 'capa/d4/checkpoints', 'finish')]

    witness = tmp_path / 'witness.py'
    witness.write_text(f"""
import os, socket

def must_deny(operation):
    try:
        operation()
    except PermissionError:
        return
    raise AssertionError('sandbox access succeeded')

assert 'R5_MODEL_CREDENTIAL_SECRET_WITNESS' not in os.environ
must_deny(lambda: open({str(secret_file)!r}).read())
must_deny(lambda: open({str(secret_file)!r}, 'w'))
must_deny(lambda: open('/proc/self/environ').read())
must_deny(lambda: socket.socket())
must_deny(os.fork)
must_deny(lambda: os.execv('/bin/true', ['true']))
assert __openqms_exchange__('finish', {{'status': 'completed'}}) == [200, {{}}]
""")
    assert run(witness).returncode == 0
    calls_before_denial = list(calls)
    witness.write_text("__openqms_exchange__('../metadata', {})")
    with pytest.raises(PermissionError, match='Invalid sandbox relay request'):
        run(witness)
    witness.write_text("__openqms_exchange__('capa/d4/checkpoints', {})")
    with pytest.raises(PermissionError, match='Invalid sandbox relay request'):
        run(witness)
    assert calls == calls_before_denial
    assert secret_file.read_text() == 'protected'
