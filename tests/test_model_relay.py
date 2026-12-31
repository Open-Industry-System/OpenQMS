"""Exercise the public-demo model boundary without using paid quota."""
from http import client
import json
from pathlib import Path
import runpy
import threading
from unittest.mock import MagicMock, Mock

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
RELAY = runpy.run_path(str(ROOT / 'deploy/model-relay.py'))
PROD = runpy.run_path(str(ROOT / 'scripts/oracle-production-remote.py'))
PREVIEW = runpy.run_path(str(ROOT / 'scripts/oracle-preview-remote.py'))
TOKEN = b'1' * 64
KEY = b'test-only-upstream-credential'
CHAT = dict(model='gpt-6.1-terra', messages=[dict(role='user', content='Reply OK')])


@pytest.fixture
def gateway(monkeypatch):
    state = RELAY['Handler'].do_POST.__globals__
    monkeypatch.setitem(state, 'credential', lambda: KEY)
    upstream = Mock(return_value=(200, b'{"ok":true}'))
    monkeypatch.setitem(state, 'upstream', upstream)
    with RELAY['Gateway'](('127.0.0.1', 0), TOKEN) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()

        def post(body, path=RELAY['CHAT'], token=TOKEN, headers=None):
            conn = client.HTTPConnection(*server.server_address, timeout=2)
            try:
                conn.request('POST', path, json.dumps(body),
                             {'Content-Type': 'application/json', 'Authorization': b'Bearer ' + token, **(headers or {})})
                with conn.getresponse() as result:
                    return result.status, result.read()
            finally:
                conn.close()

        try:
            yield post, upstream
        finally:
            server.shutdown()
            thread.join()


def test_scoped_relay_allows_sdk_payloads_and_reserves_attempts(gateway):
    post, upstream = gateway
    assert post(dict(CHAT, response_format={'type': 'json_object'}))[0] == 200
    body = json.loads(upstream.call_args.args[1])
    assert body['store'] is False and body['max_completion_tokens'] == 4096
    assert upstream.call_args.args[2] == KEY
    tools = [{'type': 'function', 'function': {'name': 'lookup'}}]
    assert post(dict(CHAT, tools=tools))[0] == 200
    embedding = dict(model='text-embedding-3-small', input=['synthetic'], encoding_format='base64')
    assert post(embedding, RELAY['EMBED'])[0] == 200
    upstream.side_effect = OSError(KEY)
    for _ in range(17):
        assert post(CHAT) == (502, b'{}')
    assert post(CHAT)[0] == 429
    assert upstream.call_count == 20


def test_terra_tool_turn_accepts_only_the_pinned_reasoning_setting(gateway):
    post, upstream = gateway
    tools = [{'type': 'function', 'function': {'name': 'lookup'}}]
    assert post(dict(CHAT, tools=tools, reasoning_effort='none'))[0] == 200
    assert json.loads(upstream.call_args.args[1])['reasoning_effort'] == 'none'
    assert post(dict(CHAT, tools=tools, reasoning_effort='high'))[0] == 400
    upstream.assert_called_once()


def test_bad_requests_and_missing_credentials_never_reach_provider(gateway, monkeypatch, capsys):
    post, upstream = gateway
    assert post(CHAT, token=b'wrong')[0] == 401
    assert post(CHAT, '/v1/responses')[0] == 404
    for invalid in (dict(CHAT, model='unapproved'), dict(CHAT, store=True),
                    dict(CHAT, tools=[{'type': 'web_search'}]), dict(CHAT, messages=[]),
                    dict(CHAT, base_url='https://invalid.example')):
        assert post(invalid)[0] == 400
    assert post(dict(model='text-embedding-3-small', input=['x'], dimensions=64), RELAY['EMBED'])[0] == 400
    state = RELAY['Handler'].do_POST.__globals__
    monkeypatch.setitem(state, 'credential', Mock(side_effect=FileNotFoundError(KEY)))
    assert post(CHAT) == (503, b'{}')
    upstream.assert_not_called()
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('status', [200, 302, 401, 429])
def test_no_upstream_credentials_returned_even_on_echo_or_redirect(monkeypatch, status):
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = status
    response.read.return_value = KEY
    https = Mock(return_value=connection)
    monkeypatch.setattr(client, 'HTTPSConnection', https)
    result = RELAY['upstream'](RELAY['CHAT'], b'{}', KEY)
    assert result == (429 if status == 429 else 502, b'{}')
    https.assert_called_once_with('api.openai.com', timeout=35)
    connection.request.assert_called_once()
    connection.close.assert_called_once()


def test_preview_replaces_ambient_settings_and_scopes_to_release(tmp_path, monkeypatch):
    release = PREVIEW['PreviewRelease'](46, 'a'*40, 'b'*64, 'c'*64)
    release.project = tmp_path
    release.control = ROOT
    release.verify = Mock()
    monkeypatch.setenv('LLM_API_KEY', 'must-stay-off-app')
    monkeypatch.setenv('MODEL_RELAY_PATH', '/untrusted')
    settings = tmp_path / 'preview.env'
    settings.write_text('PREVIEW_DB_PORT=25432\n' + ''.join(
        f'{name}={"d"*64}\n' for name in ('SECRET_KEY', 'NEO4J_PASSWORD', 'POSTGRES_PASSWORD', 'REDIS_PASSWORD')))
    settings.chmod(0o600)
    edge = {'Name': '/openqms-web-1', 'State': {'Running': True},
            'NetworkSettings': {'Networks': {'openqms-preview-edge': {'IPAddress': '10.203.101.2'}}}}
    monkeypatch.setattr(PREVIEW['prod'], 'run', Mock(return_value=Mock(stdout=json.dumps([edge]))))
    _, env = release.compose_command(['config'])
    assert env['MODEL_RELAY_PATH'] == str(ROOT / 'deploy/model-relay.py')
    assert env['MODEL_RELAY_TOKEN'] == PROD['model_token']('d'*64, 'preview')
    assert env['MODEL_RELAY_TOKEN'] != PROD['model_token']('d'*64, 'production')
    assert 'LLM_API_KEY' not in env
    settings.write_text(settings.read_text().replace('SECRET_KEY='+'d'*64, 'SECRET_KEY='+'e'*64))
    assert env['MODEL_RELAY_TOKEN'] != release.compose_command(['config'])[1]['MODEL_RELAY_TOKEN']


@pytest.mark.parametrize('file,scope', [('compose.preview.yml', 'preview'), ('docker-compose.prod.yml', 'production')])
def test_only_trusted_relay_can_read_environment_key(file, scope):
    config = yaml.safe_load((ROOT / file).read_text())
    services = config['services']
    relay = services['model-relay']
    assert '@sha256:' in relay['image'] and not relay.get('ports')
    assert relay['read_only'] and relay['cap_drop'] == ['ALL']
    assert f'/etc/openqms/model-relay/{scope}:/run/model-credentials:ro' in relay['volumes']
    assert config['networks']['model']['internal']
    assert {n for n, svc in services.items() if 'model' in svc['networks']} == {'model-relay', 'backend'}
    assert {n for n, svc in services.items() if 'model_egress' in svc['networks']} == {'model-relay'}
    assert {n for n, svc in services.items() if '/etc/openqms/model-relay/' in str(svc)} == {'model-relay'}
    assert {n for n, svc in services.items() if 'MODEL_RELAY_TOKEN' in str(svc)} == {'backend', 'model-relay'}
    assert config['networks']['scan']['internal']
    assert {n for n, svc in services.items() if 'scan' in svc['networks']} == {'clamav', 'backend'}
    assert {n for n, svc in services.items() if 'scan_updates' in svc['networks']} == {'clamav'}
    assert not services['clamav'].get('ports')
    app = services['backend']['environment']
    assert app['AGENT_TASK_ATTACHMENT_CLAMAV_HOST'] == 'clamav'
    assert app['AI_RELAY_ONLY'] == 'true'
    assert 'AI_CONFIG_ENCRYPTION_KEY' not in app
    assert app['LLM_BASE_URL'] == app['EMBEDDING_BASE_URL'] == 'http://model-relay:18564/v1'
    assert app['LLM_API_KEY'] == app['EMBEDDING_API_KEY'] == relay['environment']['MODEL_RELAY_TOKEN']
    if scope == 'preview':
        for item in (relay, config['networks']['model'], config['networks']['model_egress']):
            assert item['labels']['openqms.preview.pr'] == '${PR_NUMBER}'


def test_read_only_key_rotation_and_unsafe_files(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import os

    path = tmp_path / 'openai.key'
    credential = RELAY['credential']
    monkeypatch.setitem(credential.__globals__, 'KEY', path)
    with pytest.raises(FileNotFoundError):
        credential()
    path.write_bytes(KEY)
    original = os.fstat

    def metadata(fd):
        info = original(fd)
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink, st_size=info.st_size)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, 'fstat', metadata)
        path.chmod(0o644)
        with pytest.raises(ValueError):
            credential()
        path.chmod(0o600)
        assert credential() == KEY
        replacement = tmp_path / 'replacement'
        replacement.write_bytes(KEY + b'-rotated\n')
        replacement.chmod(0o400)
        replacement.replace(path)
        assert credential() == KEY + b'-rotated'
        path.rename(replacement)
        path.symlink_to(replacement)
        with pytest.raises(OSError):
            credential()


def test_background_embedding_quota_preserves_interactive_calls(gateway, monkeypatch):
    post, upstream = gateway
    now = [100.]
    clock = Mock()
    clock.monotonic.side_effect = lambda: now[0]
    monkeypatch.setitem(RELAY['Gateway'].reserve.__globals__, 'time', clock)
    payload = dict(model='text-embedding-3-small', input=['synthetic'])
    worker = {'X-OpenQMS-Background': '1'}
    for _ in range(8):
        assert post(payload, RELAY['EMBED'], headers=worker)[0] == 200
    assert post(payload, RELAY['EMBED'], headers=worker)[0] == 429
    for _ in range(6):
        assert post(payload, RELAY['EMBED'])[0] == 200
    assert post(payload, RELAY['EMBED'])[0] == 429
    for _ in range(6):
        assert post(CHAT)[0] == 200
    assert post(CHAT)[0] == 429
    assert upstream.call_count == 20
    now[0] += 60
    assert post(payload, RELAY['EMBED'], headers=worker)[0] == 200
