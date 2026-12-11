"""A healthy generic preview cannot enroll an old lease or broaden model access."""
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
HOST = runpy.run_path(str(ROOT/'scripts/oracle-r6-preview.py'))
RELAY = runpy.run_path(str(ROOT/'deploy/r6-preview/relay.py'))
PREVIEW = runpy.run_path(str(ROOT/'scripts/oracle-preview-remote.py'))
SHA, HEAD, PLAN, OLD, NEW = 'a'*40, 'b'*40, 'c'*64, '1'*32, '2'*32
PINS = dict(artifact='/app/examples/d5_proposal_agent.py',interpreter='/usr/local/bin/python3.11',
            **{k:'7'*64 for k in ('artifact_sha256','interpreter_sha256','launcher_sha256','linux_runner_sha256')})
CANDIDATE = dict(pr=46,sha=SHA,head=HEAD,plan=PLAN,previous_lease=OLD,
                 expires_at=3600,upstream_address='192.0.2.1',pins=PINS)
SLOT = dict(pr=46,phase='deploying',lease=NEW,head=HEAD,merge=SHA,plan=PLAN)


def test_only_new_exact_candidate_may_enroll():
    HOST['validate'](CANDIDATE, SLOT, 46, SHA, NEW, 1)


@pytest.mark.parametrize('changes', [
    {'phase':'testing'}, {'phase':'releasing'}, {'head':'d'*40}, {'merge':'0'*40},
    {'plan':'e'*64}, {'pr':47}, {'lease':OLD},
])
def test_current_active_or_changed_release_cannot_enroll(changes):
    slot = dict(SLOT, **changes)
    with pytest.raises(ValueError):
        HOST['validate'](CANDIDATE, slot, 46, SHA, slot['lease'], 1)


def test_same_pr_can_start_a_new_lease_after_cleanup_preserving_old_metadata(tmp_path, monkeypatch):
    release = SimpleNamespace(pr='46', project=tmp_path, shared_lease=NEW)
    metadata = tmp_path / 'current-release.json'
    metadata.write_text(json.dumps(dict(sha=SHA, shared_lease=OLD)))
    original_lstat = Path.lstat
    def host_lstat(path):
        info = original_lstat(path)
        if path == metadata:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink, st_size=info.st_size)
        return info
    monkeypatch.setattr(Path, 'lstat', host_lstat)
    HOST['require_fresh_project'](release, set)
    with pytest.raises(ValueError, match='cleared'):
        HOST['require_fresh_project'](release, lambda: {'46'})
    (tmp_path / 'preview.env').touch()
    with pytest.raises(ValueError, match='cleared'):
        HOST['require_fresh_project'](release, set)
    (tmp_path / 'preview.env').unlink()
    metadata.write_text(json.dumps(dict(sha=SHA, shared_lease=NEW)))
    with pytest.raises(ValueError, match='existing lease'):
        HOST['require_fresh_project'](release, set)


def test_relay_probe_requires_an_answer_from_the_listener(tmp_path, monkeypatch):
    socket_path = tmp_path / 'relay.sock'
    stream = MagicMock()
    stream.__enter__.return_value = stream
    stream.connect.side_effect = ConnectionRefusedError
    monkeypatch.setattr(HOST['relay_available'].__globals__['socket'], 'socket', lambda *_: stream)
    assert not HOST['relay_available'](socket_path)
    stream.connect.side_effect = None
    answer = stream.makefile.return_value.__enter__.return_value
    answer.readline.return_value = b'HTTP/1.0 503 Service Unavailable\r\n'
    assert not HOST['relay_available'](socket_path)
    answer.readline.return_value = b'HTTP/1.0 200 OK\r\n'
    assert HOST['relay_available'](socket_path)


def test_inactive_relay_is_cleaned_before_restart_and_probed(tmp_path, monkeypatch):
    globals_ = HOST['start_relay'].__globals__
    events = []
    def systemctl(args, **_):
        events.append(args[1])
        return SimpleNamespace(stdout='inactive')
    monkeypatch.setattr(globals_['subprocess'], 'run', systemctl)
    monkeypatch.setitem(globals_, 'remove_stale_socket', lambda _: events.append('clean'))
    monkeypatch.setitem(globals_, 'relay_available', lambda _: events.append('probe') or True)
    HOST['start_relay'](tmp_path, NEW)
    assert events == ['show', 'clean', 'start', 'probe']


def test_backup_issues_grant_before_provision_and_build_reuses_it(tmp_path, monkeypatch):
    methods = PREVIEW['PreviewRelease']
    globals_ = methods.backup.__globals__
    issued = tmp_path / 'grant.json'
    env = tmp_path / 'preview.env'
    events = []
    release = SimpleNamespace(pr='46', project=tmp_path, shared_lease=NEW, verify=Mock())
    def prepare(subject, active):
        if not issued.exists():
            HOST['require_fresh_project'](subject, active)
            issued.touch()
            events.append('issue')
    def provision():
        assert issued.exists()
        env.touch()
        events.append('provision')
    release.provision = provision
    monkeypatch.setattr(globals_['r6'], 'prepare', prepare)
    monkeypatch.setattr(globals_['helper'], 'active_prs', set)
    class BuildBoundary(Exception):
        pass
    def docker_boundary(_):
        raise BuildBoundary
    monkeypatch.setattr(globals_['prod'], 'digest', docker_boundary)
    methods.backup(release)
    methods.backup(release)
    with pytest.raises(BuildBoundary):
        methods.build(release)
    assert events == ['issue', 'provision', 'provision', 'provision']


def test_only_one_off_enrollment_can_write_the_single_policy_mount(tmp_path, monkeypatch):
    release = PREVIEW['PreviewRelease'](46, SHA, PLAN, PLAN, shared_lease=NEW)
    release.control = ROOT
    release.verify = Mock()
    release.assert_images = Mock()
    release.settings = Mock(return_value={})
    expected = dict(backend='backend-image', web='web-image')
    r6 = PREVIEW['r6']
    monkeypatch.setattr(r6, 'grant', lambda _: (tmp_path, dict(CANDIDATE, expires_at=2**32)))
    monkeypatch.setattr(r6, 'private_text', lambda _: 'test-only')
    monkeypatch.setattr(r6, 'start_relay', Mock())
    monkeypatch.setenv('R6_POLICY_ACCESS', 'rw')
    calls = []

    def run(argv, **kwargs):
        if argv[:2] == ['docker', 'inspect']:
            return SimpleNamespace(returncode=1)  # --rm already cleaned up
        calls.append((argv, kwargs['env']))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(PREVIEW['subprocess'], 'run', run)
    release.migrate(expected)
    r6.enroll(release, expected, {})
    release.preflight(expected)
    calls.append(release.compose_command(['up', '-d', 'backend'], expected))
    assert [env['R6_POLICY_ACCESS'] for _, env in calls] == ['ro', 'rw', 'ro', 'ro']
    overlay = ROOT / 'deploy/r6-preview/compose.yml'
    mounts = yaml.safe_load(overlay.read_text())['services']['backend']['volumes']
    assert [m for m in mounts if ':/run/openqms-r6-acceptance:' in m] == [
        '${R6_DIRECTORY:?}/policies:/run/openqms-r6-acceptance:${R6_POLICY_ACCESS:-ro}']
    for argv, env in calls:
        assert str(overlay) in argv and '--volume' not in argv and '-v' not in argv
        assert env['R6_DIRECTORY'] == str(tmp_path)

    monkeypatch.setattr(r6, 'grant', lambda _: None)
    with pytest.raises(ValueError, match='approved lease'):
        release.app_command(expected, 'python', enroll=True)
    assert len(calls) == 4


def test_r6_rollout_requires_a_healthy_loopback_in_the_exact_backend_namespace(monkeypatch):
    verify = PREVIEW['PreviewRelease'].assert_application_running
    globals_ = verify.__globals__
    expected = dict(backend='backend-image', web='web-image')
    def container(service, image):
        return {'Name': f'/openqms-pr-46-{service}-1', 'Id': service,
                'Image': image, 'State': {'Running': True},
                'Config': {'Labels': {'openqms.preview.pr': '46', 'com.docker.compose.project': 'openqms-pr-46',
                                      'com.docker.compose.service': service}}}
    backend = container('backend', expected['backend'])
    policy = dict(Type='bind', Source='/lease/policies', Destination='/run/openqms-r6-acceptance', RW=False)
    backend['Mounts'] = [policy]
    rows = [backend, container('graph-worker', expected['backend']), container('web', expected['web'])]
    forwarder = container('r6-loopback', 'loopback-image')
    forwarder['Config']['Image'] = HOST['LOOPBACK_IMAGE']
    forwarder['HostConfig'] = {'NetworkMode': 'container:backend'}
    forwarder['State']['Health'] = {'Status': 'unhealthy'}
    rows.append(forwarder)
    monkeypatch.setattr(globals_['helper'], 'resources', lambda *_: rows)
    monkeypatch.setattr(globals_['r6'], 'grant', lambda _: (Path('/lease'), {}))
    release = SimpleNamespace(pr='46')
    with pytest.raises(ValueError, match='loopback unavailable'):
        verify(release, expected)
    forwarder['State']['Health']['Status'] = 'healthy'
    forwarder['HostConfig']['NetworkMode'] = 'container:someone-else'
    with pytest.raises(ValueError, match='loopback unavailable'):
        verify(release, expected)
    forwarder['HostConfig']['NetworkMode'] = 'container:' + backend['Id']
    verify(release, expected)
    for mounts in ([], [dict(policy, RW=True)], [dict(policy, Source='/old/policies')],
                   [policy, dict(policy, Destination='/other', RW=True)]):
        backend['Mounts'] = mounts
        with pytest.raises(ValueError, match='read-only lease mount'):
            verify(release, expected)


def request():
    return dict(model='gpt-6.1-terra', input=[{'role':'user','content':'synthetic'}],
                tools=[dict(type='function', name=n, description='', parameters={}, strict=False)
                       for n in sorted(RELAY['TOOLS'][0])], store=False, include=['reasoning.encrypted_content'],
                reasoning={'effort':'medium'},text={'verbosity':'medium'})


def test_relay_only_for_stateless_approved_model_with_local_tools():
    result = json.loads(RELAY['request_body'](request()))
    assert result == dict(request(),max_output_tokens=8192)


@pytest.mark.parametrize('changes', [
    {'store':True}, {'model':'different'}, {'previous_response_id':'stored'},
    {'tools':[{'type':'web_search'}]}, {'tools':[]},
    {'input':[{'role':'user','content':[{'type':'input_file','file_id':'other'}]}]},
    {'input':[{'type':'item_reference','id':'other'}]},
])
def test_rejects_unapproved_model_features_before_forwarding(changes):
    with pytest.raises(ValueError):
        RELAY['request_body'](dict(request(), **changes))
