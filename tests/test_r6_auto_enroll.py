"""Deployment host checks for CI-selected shared R6 previews."""
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = runpy.run_path(str(ROOT / 'scripts/oracle-preview-remote.py'))
R6 = PREVIEW['r6']
INTENT = dict(pr=46, head='b'*40, merge='a'*40, plan='c'*64, lease='1'*32)
IMAGE = 'sha256:' + 'f'*64
NOW = 1700000000
EXECUTOR = b'approved executor'
SHA = hashlib.sha256(EXECUTOR)
PINS = dict(artifact='/app/examples/d5_proposal_agent.py', interpreter='/usr/local/bin/python3.11',
            artifact_sha256=SHA.hexdigest(), interpreter_sha256=SHA.hexdigest(), launcher_sha256=SHA.hexdigest(),
            linux_runner_sha256=hashlib.sha256(b'openqms-r6-linux-executor-v1\0' + SHA.digest()*2).hexdigest())
POLICY = dict(pr=46, plan=INTENT['plan'], expires_at=NOW + 90*86400, upstream_address='192.0.2.1', pins=PINS)


@pytest.fixture
def host(tmp_path, monkeypatch):
    queue = tmp_path / 'queue'
    policies = tmp_path / 'policies'
    candidates = tmp_path / 'candidates'
    for directory in (queue, queue / 'r6-required', policies, candidates):
        directory.mkdir(mode=0o700)
    monkeypatch.setattr(R6, 'QUEUE', queue)
    monkeypatch.setattr(R6, 'CANDIDATES', candidates)
    monkeypatch.setattr(R6, 'POLICIES', policies)
    monkeypatch.setattr(R6, 'time', SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(R6, 'pwd', SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=99, pw_gid=99)))
    monkeypatch.setattr(R6, 'grp', SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=2002)))
    # Emulate the host service identities without needing a privileged test runner.
    def root_owned(info):
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=info.st_mode, st_size=info.st_size, st_nlink=info.st_nlink)
    lstat = Path.lstat
    monkeypatch.setattr(Path, 'lstat', lambda p: root_owned(lstat(p)) if p.is_relative_to(tmp_path) else lstat(p))
    host_os = SimpleNamespace(**vars(os))
    host_os.fstat = lambda fd: root_owned(os.fstat(fd))
    host_os.chown = Mock()
    monkeypatch.setattr(R6, 'os', host_os)
    with sqlite3.connect(queue / 'queue.sqlite3') as db:
        db.execute('CREATE TABLE slot(singleton, release, phase, lease)')
        db.execute("INSERT INTO slot VALUES(1, ?, 'deploying', ?)", (json.dumps(INTENT), INTENT['lease']))
    release = PREVIEW['PreviewRelease'](46, INTENT['merge'], 'a'*64, 'b'*64, shared_lease=INTENT['lease'])
    release.project = tmp_path / 'project'
    release.source = tmp_path / 'source'
    release.control = ROOT
    intent = queue / 'r6-required' / (INTENT['lease'] + '.json')
    policy = policies / '46.json'
    R6.write_private(intent, json.dumps(INTENT))
    R6.write_private(policy, json.dumps(POLICY))
    return SimpleNamespace(release=release, policy=policy, intent=intent,
                           manual=candidates / (release.sha + '.json'), root=R6.lease_dir(release.shared_lease))


def test_ordinary_release_ignores_standing_policy(host):
    host.intent.unlink()
    R6.prepare(host.release, set)
    assert R6.compose_inputs(host.release, IMAGE) == ([], {})
    assert not host.root.exists()


def test_required_lease_cannot_fall_back_or_reuse_an_incomplete_grant(host):
    host.policy.unlink()
    with pytest.raises(ValueError, match='approval missing'):
        R6.prepare(host.release, set)
    with pytest.raises(ValueError, match='grant missing'):
        R6.compose_inputs(host.release, IMAGE)
    assert not host.root.exists()


@pytest.mark.parametrize('override', [
    dict(pr=45), dict(plan='0'*64), dict(expires_at=NOW), dict(expires_at=3.14),
    dict(upstream_address='example.test'), dict(pins=dict(PINS, launcher_sha256='')),
    dict(pins=dict(PINS, interpreter='/bin/sh')), dict(credential='invalid'),
])
def test_policy_is_bound_to_exact_pr_plan_and_approved_fields(host, override):
    host.policy.write_text(json.dumps(dict(POLICY, **override)))
    with pytest.raises(ValueError):
        R6.prepare(host.release, set)
    assert not host.root.exists()


@pytest.mark.parametrize('change', ['permissive', 'linked', 'duplicate', 'changed-head', 'testing'])
def test_invalid_intent_or_ineligible_lease_cannot_enroll(host, change):
    if change == 'permissive':
        host.policy.chmod(0o644)
    elif change == 'linked':
        os.link(host.intent, host.manual)
    elif change == 'duplicate':
        host.policy.write_text('{"plan":"other",' + host.policy.read_text()[1:])
    elif change == 'changed-head':
        host.intent.write_text(json.dumps(dict(INTENT, head='e'*40)))
    else:
        with sqlite3.connect(R6.QUEUE / 'queue.sqlite3') as db:
            db.execute("UPDATE slot SET phase='testing'")
    with pytest.raises(ValueError):
        R6.prepare(host.release, set)
    assert not host.root.exists()


def test_retry_reuses_grant_client_and_spent_budget_without_renewing(host):
    R6.prepare(host.release, set)
    root, approval = R6.grant(host.release)
    assert approval == dict(POLICY, head=INTENT['head'], sha=INTENT['merge'], lease=INTENT['lease'],
                            expires_at=NOW + 72*3600)
    client = (root / 'client').read_text()
    (root / 'budget').write_text('spent')
    R6.time.time = lambda: NOW + 200
    R6.prepare(host.release, set)
    assert R6.grant(host.release) == (root, approval)
    assert (root / 'client').read_text() == client and (root / 'budget').read_text() == 'spent'
    host.policy.write_text(json.dumps(dict(POLICY, pins=dict(PINS, artifact_sha256='d'*64))))
    with pytest.raises(ValueError, match='grant differs'):
        R6.prepare(host.release, set)
    host.intent.unlink()
    with pytest.raises(ValueError):
        R6.grant(host.release)


def test_next_push_gets_a_fresh_bound_grant_without_manual_approval(host):
    R6.prepare(host.release, set)
    previous, old = R6.grant(host.release)
    new = dict(INTENT, head='2'*40, merge='3'*40, lease='4'*32)
    with sqlite3.connect(R6.QUEUE / 'queue.sqlite3') as db:
        db.execute('UPDATE slot SET release=?, lease=?', (json.dumps(new), new['lease']))
    R6.write_private(host.intent.with_name(new['lease'] + '.json'), json.dumps(new))
    release = PREVIEW['PreviewRelease'](46, new['merge'], 'a'*64, 'b'*64, shared_lease=new['lease'])
    release.project = host.release.project
    R6.prepare(release, set)
    current, issued = R6.grant(release)
    assert issued == dict(old, head=new['head'], sha=new['merge'], lease=new['lease'])
    assert current != previous and (current / 'client').read_bytes() != (previous / 'client').read_bytes()
    assert not list(R6.CANDIDATES.iterdir())


@pytest.mark.parametrize('mode', ['manual', 'both', 'conflict'])
def test_manual_candidate_compatibility_and_stricter_expiry(host, mode):
    manual = dict(POLICY, expires_at=NOW + 3600, previous_lease='9'*32, head=INTENT['head'], sha=INTENT['merge'])
    R6.write_private(host.manual, json.dumps(manual))
    if mode == 'manual':
        host.policy.unlink()
    if mode == 'conflict':
        host.policy.write_text(json.dumps(dict(POLICY, upstream_address='192.0.2.5')))
        with pytest.raises(ValueError, match='conflicting'):
            R6.prepare(host.release, set)
        return
    R6.prepare(host.release, set)
    _, grant = R6.grant(host.release)
    assert grant['expires_at'] == manual['expires_at']
    if mode == 'manual':
        assert grant == manual


@pytest.mark.parametrize('bad', [None, 'linux_worker.py', 'linux_executor.py', 'python3.11', 'r5_executor.py',
                                 'd5_proposal_agent.py', 'agent.mjs', 'symlink', 'witness', 'sandbox'])
def test_image_is_checked_offline_before_credential_free_runtime_probe(host, monkeypatch, bad):
    R6.prepare(host.release, set)
    if bad != 'witness':
        monkeypatch.setattr(R6, 'LINUX_WITNESS_SHA256', hashlib.sha256(EXECUTOR).hexdigest())
    source = host.release.source / 'backend'
    for path in ('pi-agent/agent.mjs', 'tests/services/agent_runtime/test_linux_executor.py'):
        (source / path).parent.mkdir(parents=True)
        (source / path).write_bytes(EXECUTOR)
    calls = []

    def docker(args, **kw):
        calls.append(args[1])
        if args[1] == 'create':
            assert IMAGE in args and '--read-only' in args and args[args.index('--network') + 1] == 'none'
            assert not {'--env', '-e', '--mount', '--volume', '-v'} & set(args)
            compile(args[-1], 'runtime-probe', 'exec')
            return SimpleNamespace(stdout='2'*64)
        if args[1] == 'cp':
            name = Path(args[2]).name
            with tarfile.open(fileobj=kw['stdout'], mode='w') as archive:
                item = tarfile.TarInfo(name)
                if bad == 'symlink':
                    item.type = tarfile.SYMTYPE
                data = b'wrong' if name == bad else EXECUTOR
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        if args[1] == 'start':
            assert kw['input'] == EXECUTOR and kw['check'] and kw['timeout'] <= 60
            if bad == 'sandbox':
                raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(R6, 'subprocess', SimpleNamespace(run=docker, DEVNULL=subprocess.DEVNULL))
    if bad:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            R6.verify_image(host.release, IMAGE)
        assert ('start' in calls) == (bad == 'sandbox')
        assert not (host.root / 'verified-backend').exists()
    else:
        R6.verify_image(host.release, IMAGE)
        assert calls[-2:] == ['start', 'rm']
        assert R6.compose_inputs(host.release, IMAGE)[1]['R6_LEASE'] == INTENT['lease']
        with pytest.raises(ValueError, match='verified backend'):
            R6.compose_inputs(host.release, 'sha256:' + '9'*64)
    assert calls[-1] == 'rm'


@pytest.mark.parametrize('bad', [None, 'missing', 'pin', 'expiry', 'tenant', 'recipient'])
def test_both_policy_entries_must_match_before_relay_starts(host, monkeypatch, bad):
    R6.prepare(host.release, set)
    _, approval = R6.grant(host.release)
    tenant = str(uuid4())
    entries = [dict(PINS, profile=profile, plugin_version=version, tenant_generation=1, tenant_id=tenant,
                    installation_id=str(uuid4()), schema_version=3, credential_epoch=0, platform_port=8000,
                    model_recipients=[dict(R6.MODEL_RECIPIENT)],
                    expires_at=datetime.fromtimestamp(approval['expires_at'], timezone.utc).isoformat())
               for profile, version in R6.PROFILES.items()]
    if bad == 'missing':
        entries.pop()
    elif bad == 'recipient':
        entries[0]['model_recipients'][0]['base_url'] = 'http://127.0.0.1:1/v1'
    elif bad:
        key = {'pin':'linux_runner_sha256', 'expiry':'expires_at', 'tenant':'tenant_id'}[bad]
        entries[0][key] = 'other'
    original = R6.private_text
    monkeypatch.setattr(R6, 'private_text', lambda path, owner=0:
                        json.dumps(dict(schema_version=4, entries=entries)) if owner == 2002 else original(path))
    monkeypatch.setattr(R6, 'start_relay', Mock())
    monkeypatch.setattr(R6, 'check_responses', Mock())
    host.release.app_command = Mock()
    if bad:
        with pytest.raises(ValueError):
            R6.enroll(host.release, {}, {})
        R6.start_relay.assert_not_called()
    else:
        R6.enroll(host.release, {}, {})
        R6.start_relay.assert_called_once_with(host.root, INTENT['lease'])
        R6.check_responses.assert_called_once_with(host.root)


@pytest.mark.parametrize('change', [None, 'disabled', 'other-lease', 'dead-socket', 'missing-key', 'writable'])
def test_running_ai_uses_current_socket_and_ready_trusted_model_relay(host, monkeypatch, change):
    import yaml

    R6.prepare(host.release, set)
    root, approval = R6.grant(host.release)
    R6.write_private(root / 'verified-backend', IMAGE)
    client = R6.private_text(root / 'client')
    monkeypatch.setattr(R6, 'check_policies', Mock())
    monkeypatch.setattr(R6, 'relay_available', lambda path: change != 'dead-socket')
    host.release.settings = lambda: dict(MODEL_RELAY_TOKEN='test-token')
    compose = (ROOT / 'compose.preview.yml').read_text().replace('${MODEL_RELAY_TOKEN:?}', 'test-token')
    overlay = ((ROOT / 'deploy/r6-preview/compose.yml').read_text()
               .replace('${R6_LEASE:?}', INTENT['lease']).replace('${R6_CLIENT_TOKEN:?}', client))
    env = yaml.safe_load(compose)['services']['backend']['environment']
    env.update(yaml.safe_load(overlay)['services']['backend']['environment'])
    if change == 'disabled':
        env['R6_GENERATION_ENABLED'] = 'false'
    backend = dict(Config=dict(User='2002:2002', Env=[f'{k}={v}' for k, v in env.items()]), Image=IMAGE)

    def mount(source, destination):
        return dict(Type='bind', RW=False, Source=str(source), Destination=destination)

    socket = mount((root.parent if change == 'other-lease' else root) / 'socket', '/run/r6-socket')
    forwarder = dict(Mounts=[socket, mount(ROOT / 'deploy/r6-preview/loopback.py', '/run/loopback.py')])
    labels = {'openqms.preview.pr':'46', 'com.docker.compose.project':'openqms-pr-46',
              'com.docker.compose.service':'model-relay'}
    key = mount('/etc/openqms/model-relay/preview', '/run/model-credentials')
    key['RW'] = change == 'writable'
    model = dict(Id='relay', Config=dict(Labels=labels, Image=R6.LOOPBACK_IMAGE, Env=['MODEL_RELAY_TOKEN=test-token']),
                 State=dict(Health=dict(Status='healthy')),
                 Mounts=[key, mount(ROOT / 'deploy/model-relay.py', '/run/model-relay.py')])
    run = Mock(side_effect=subprocess.CalledProcessError(1, 'exec') if change == 'missing-key' else None)
    monkeypatch.setattr(subprocess, 'run', run)
    if change:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            host.release.assert_r6_runtime(root, approval, backend, forwarder, [model])
    else:
        host.release.assert_r6_runtime(root, approval, backend, forwarder, [model])
        argv = run.call_args.args[0]
        assert argv[:3] == ['docker', 'exec', 'relay'] and '/readyz' in argv[-1]
        assert 'test-token' not in str(argv) and client not in str(argv)


@pytest.mark.parametrize('failure', [None, 'd4', 'd5', 'empty'])
def test_only_synthetic_probes_use_both_lease_tool_sets(monkeypatch, failure):
    from threading import Thread
    import tempfile

    relay = runpy.run_path(str(ROOT / 'deploy/r6-preview/relay.py'))
    requests = []

    class Probe(relay['Relay']):
        def do_POST(self):
            assert self.path == '/v1/responses' and self.headers['Authorization'] == 'Bearer fixture'
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            relay['request_body'](body)
            assert len(body['input']) == 1 and 'Health check only' in body['input'][0]['content']
            requests.append({tool['name'] for tool in body['tools']})
            if failure == ('d4' if len(requests) == 1 else 'd5'):
                return self.reply(503)
            message = dict(type='message', content=[dict(type='output_text', text='OK')])
            output = [] if failure == 'empty' else [message]
            self.reply(200, json.dumps(dict(status='completed', output=output)).encode())

    monkeypatch.setattr(R6, 'private_text', lambda path: 'fixture')
    with tempfile.TemporaryDirectory(dir='/tmp') as folder:
        root = Path(folder)
        (root / 'socket').mkdir()
        with relay['UnixHTTP'](str(root / 'socket/responses.sock'), Probe) as server:
            thread = Thread(target=server.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                if failure:
                    with pytest.raises(ValueError, match='R6 Responses'):
                        R6.check_responses(root)
                else:
                    R6.check_responses(root)
            finally:
                server.shutdown()
                thread.join()
    assert requests == list(relay['TOOLS'])[:1 if failure in ('d4', 'empty') else 2]
