"""A healthy generic preview cannot enroll an old lease or broaden model access."""
from io import BytesIO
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
    monkeypatch.setattr(r6, 'private_text', lambda path: 'test-only' if path.name == 'client' else path.read_text())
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
    browser = dict(R6_REPORT_ID='report', R6_BROWSER_EXPIRES='3600')
    monkeypatch.setattr(globals_['r6'], 'browser_inputs', lambda *_: browser)
    release = SimpleNamespace(pr='46', control=ROOT, shared_lease=NEW)
    web = rows[2]
    web['Mounts'] = [dict(Type='bind', Source=str(ROOT / 'deploy/r6-preview/Caddyfile'),
                           Destination='/etc/caddy/Caddyfile', RW=False)]
    with pytest.raises(ValueError, match='browser gate'):
        verify(release, expected)
    web['Config']['Env'] = [f'{k}={v}' for k,v in dict(browser, R6_LEASE=NEW, R6_TENANT='r6-'+NEW).items()]
    with pytest.raises(ValueError, match='identity check missing'):
        verify(release, expected)
    access = container('r6-access', 'access-image')
    access['Config'].update(Image=HOST['LOOPBACK_IMAGE'], Env=['R6_TENANT=r6-' + NEW])
    access['NetworkSettings'] = {'Networks': {'openqms-pr-46_private': {}}}
    access['Mounts'] = [dict(Type='bind', Source=str(ROOT / 'deploy/r6-preview/access.py'),
                             Destination='/run/r6-access.py', RW=False)]
    rows.append(access)
    with pytest.raises(ValueError, match='identity check unavailable'):
        verify(release, expected)
    access['State']['Health'] = {'Status': 'healthy'}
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


def test_demo_credentials_match_login_build_and_old_employee_input_is_rejected(monkeypatch):
    import sys
    enroll = runpy.run_path(str(ROOT / 'deploy/r6-acceptance/enroll.py'))
    initializer = str(ROOT / 'scripts/oracle-preview-initialize.py')
    monkeypatch.setitem(enroll['demo_accounts'].__globals__, 'INITIALIZER', initializer)
    public = runpy.run_path(initializer)
    accounts = [public['PUBLIC_VIEWER'], *public['public_demo_accounts']()]
    assert {a['username']: a['password'] for a in accounts} == {
        key: pair[1] for key, pair in enroll['demo_accounts']().items()}
    release = SimpleNamespace(shared_lease=NEW, app_command=Mock())
    g = HOST['enroll'].__globals__
    monkeypatch.setitem(g, 'grant', lambda _: (Path('/lease'), CANDIDATE))
    monkeypatch.setitem(g, 'start_relay', Mock())
    monkeypatch.setattr(g['time'], 'time', lambda: 1)
    HOST['enroll'](release, {}, {'engineer': 'a'*48, 'manager': 'b'*48})
    payload = json.loads(release.app_command.call_args.kwargs['input_data'])
    assert not any('employee' in key or 'browser' in key for key in payload)
    check = enroll['checked_request']
    monkeypatch.setitem(check.__globals__, 'sys', SimpleNamespace(platform='linux', executable=sys.executable))
    monkeypatch.setitem(check.__globals__, 'os', SimpleNamespace(getuid=lambda: 2002, getgid=lambda: 2002))
    env = dict(OPENQMS_R6_ACCEPTANCE_LEASE=NEW, TENANT_MODE='dev',
               AGENT_TASK_RUNTIME_ENABLED='true', AGENT_R5_CONTROLLED_ENABLED='true',
               AGENT_R5_CONTROLLED_POLICY_FILE=str(enroll['POLICY']),
               DATABASE_URL='postgresql+asyncpg://qms@db/qms_preview')
    for pins in payload['artifacts'].values():
        pins['interpreter'] = str(Path(sys.executable).resolve())
    assert check(payload, env, now=1) == payload
    with pytest.raises(ValueError):
        check(dict(payload, employee_password='c'*48), env, now=1)
    with pytest.raises(ValueError):
        check(dict(payload, shared_passwords=dict.fromkeys(('engineer', 'manager'), 'a'*48)), env, now=1)


def test_browser_approval_rotates_with_lease_and_only_reaches_web(tmp_path, monkeypatch):
    g = HOST['browser_inputs'].__globals__
    monkeypatch.setitem(g, 'private_text', lambda p: p.read_text())
    previous = None
    for lease in (OLD, NEW):
        root = tmp_path / lease
        root.mkdir()
        current = HOST['browser_inputs'](root, CANDIDATE)
        assert current == {'R6_REPORT_ID': runpy.run_path(str(ROOT / 'scripts/pr-preview-acceptance.py'))['r6_report_id'](lease),
                           'R6_BROWSER_EXPIRES': str(CANDIDATE['expires_at'])}
        assert not list(root.iterdir())
        # Existing leases can still be verified and cleaned up without reissuing them.
        host = ('test-openqms.smartindustry.world' if Path('/etc/openqms/mac-shared-test').exists()
                else 'test.preview.openqms.smartindustry.world')
        HOST['write_private'](root / 'browser-link', f'https://{host}/__r6/open#' + lease[0]*48)
        HOST['write_private'](root / 'browser-session', 'x'*48)
        assert not (root / 'employee').exists()
        assert (root / 'browser-link').stat().st_mode & 0o777 == 0o600
        values = HOST['browser_inputs'](root, CANDIDATE)
        assert values['R6_BROWSER_GRANT'] != previous
        previous = values['R6_BROWSER_GRANT']
        assert values['R6_BROWSER_SESSION'] != previous
        assert (root / 'browser-link').read_text().endswith('/__r6/open#' + previous)
        assert values['R6_BROWSER_EXPIRES'] == str(CANDIDATE['expires_at'])
        services = yaml.safe_load((ROOT / 'deploy/r6-preview/compose.yml').read_text())['services']
        assert 'R6_BROWSER_GRANT' not in str(services) and 'R6_BROWSER_SESSION' not in str(services)
        for key in current:
            assert [k for k, service in services.items() if key in str(service)] == ['web']
        (root / 'browser-session').write_text(previous)
        with pytest.raises(ValueError):
            HOST['browser_inputs'](root, CANDIDATE)
        (root / 'employee').touch()
        with pytest.raises(ValueError, match='mixed'):
            HOST['browser_inputs'](root, CANDIDATE)
        monkeypatch.setitem(g, 'lease_dir', lambda _: root)
        monkeypatch.setitem(g, 'private_dir', lambda _: None)
        monkeypatch.setitem(g, 'remove_stale_socket', Mock())
        monkeypatch.setitem(g, 'subprocess', Mock())
        (root / 'grant.json').touch()
        HOST['end_lease'](lease)
        assert list(root.iterdir()) == [root / 'grant.json']


@pytest.mark.parametrize('user,role,active,status,engineer,fmea_reader', [
    ('demo-engineer', 'field_qe', True, 200, True, True),
    ('viewer', 'viewer', True, 200, False, True),
    ('viewer', 'viewer', False, 200, False, False),
    ('viewer', 'viewer', True, 401, False, False),
    ('viewer', 'field_qe', True, 200, False, False),
    ('other', 'viewer', True, 200, False, False),
    ('demo-manager', 'manager', True, 200, False, False),
    ('engineer', 'field_qe', True, 200, False, False),
    ('demo-engineer', 'manager', True, 200, False, False),
    ('demo-engineer', 'field_qe', False, 200, False, False),
    ('demo-engineer', 'field_qe', True, 401, False, False),
])
@pytest.mark.parametrize('viewer_read', [False, True])
def test_access_requires_current_demo_identity(monkeypatch, user, role, active, status,
                                               engineer, fmea_reader, viewer_read):
    access = runpy.run_path(str(ROOT / 'deploy/r6-preview/access.py'))
    connection = MagicMock()
    monkeypatch.setattr(access['client'], 'HTTPConnection', connection)
    assert not access['authorized']('', 'r6-' + NEW, viewer_read=viewer_read)
    connection.assert_not_called()
    response = connection.return_value.getresponse.return_value.__enter__.return_value
    response.status = status
    response.read.return_value = json.dumps(dict(username=user, role_key=role, is_active=active))
    allowed = fmea_reader if viewer_read else engineer
    assert access['authorized']('Bearer synthetic', 'r6-' + NEW, viewer_read=viewer_read) is allowed
    connection.return_value.request.assert_called_once_with(
        'GET', '/api/auth/me', headers={'Authorization': 'Bearer synthetic', 'X-Tenant-ID': 'r6-' + NEW})
    connection.return_value.close.assert_called_once()


REPORT_PATH = '/api/capa/12345678-1234-1234-1234-123456789abc'
FMEA_PATH = REPORT_PATH.replace('/capa/', '/fmea/')


@pytest.mark.parametrize('method,uri,allowed', [
    ('GET', '/api/fmea?page=1&page_size=20', True),
    ('GET', FMEA_PATH, True),
    ('GET', FMEA_PATH + '/severity-warnings', True),
    ('GET', FMEA_PATH + '/versions', False),
    ('GET', '/api/fmea/other', False),
    ('GET', '/api/agent/tasks?next=/api/fmea', False),
    ('POST', '/api/agent/assistant', False),
    ('PUT', FMEA_PATH, False),
    ('POST', REPORT_PATH + '/d4-candidates', False),
    ('GET', '/api/fmea\r\nX-Forwarded-Uri: /api/agent/tasks', False),
])
def test_viewer_only_reads_fmea_table(monkeypatch, method, uri, allowed):
    output = check_forward_auth(monkeypatch, method, uri, allowed=allowed, viewer=True)
    output.write.assert_not_called()


def check_forward_auth(monkeypatch, method, uri, *, allowed=True, output_error=None, viewer=False):
    access = runpy.run_path(str(ROOT / 'deploy/r6-preview/access.py'))
    handler = access['Check']
    connection = MagicMock()
    monkeypatch.setattr(access['client'], 'HTTPConnection', connection)
    response = connection.return_value.getresponse.return_value.__enter__.return_value
    response.status = 200 if viewer or allowed else 401
    username, role = ('viewer', 'viewer') if viewer else ('demo-engineer', 'field_qe')
    response.read.return_value = json.dumps(dict(username=username, role_key=role, is_active=True))
    output = Mock()
    output.flush.side_effect = output_error
    monkeypatch.setitem(handler.do_GET.__globals__, 'sys', SimpleNamespace(stdout=output))
    request = Mock()
    request.makefile.return_value = BytesIO((
        'GET /authorize HTTP/1.0\r\nAuthorization: Bearer synthetic\r\n'
        f'X-Forwarded-Method: {method}\r\nX-Forwarded-Uri: {uri}\r\n\r\n'
    ).encode())
    handler(request, ('127.0.0.1', 12345), SimpleNamespace(tenant='r6-' + NEW))
    assert request.sendall.call_args.args[0].startswith(b'HTTP/1.0 204' if allowed else b'HTTP/1.0 403')
    return output


@pytest.mark.parametrize('method,suffix', [
    ('POST', '/d4-candidates?secret=hidden'), ('PUT', ''), ('PATCH', '?key=private'),
    ('DELETE', '/d5-measures/42'),
])
def test_forward_auth_emits_only_fixed_write_hint(monkeypatch, capsys, method, suffix):
    output = check_forward_auth(monkeypatch, method, REPORT_PATH + suffix)
    output.write.assert_called_once_with('openqms-r6-write\n')
    output.flush.assert_called_once_with()
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('method,uri,allowed', [
    ('POST', REPORT_PATH, False), ('GET', REPORT_PATH, True), ('HEAD', REPORT_PATH, True),
    ('POST', '/api/agent/assistant', True), ('POST', '/api/capa', True),
    ('PUT', '/api/capa/' + '-' * 36, True), ('DELETE', REPORT_PATH + 'extra', True),
    ('POST', REPORT_PATH + '\r\nX-Forwarded-Uri: /other', True),
])
def test_forward_auth_silent_without_authorized_report_write(monkeypatch, capsys, method, uri, allowed):
    output = check_forward_auth(monkeypatch, method, uri, allowed=allowed)
    output.write.assert_not_called()
    assert capsys.readouterr() == ('', '')


def test_forward_auth_survives_broken_write_hint_stream(monkeypatch):
    output = check_forward_auth(monkeypatch, 'POST', REPORT_PATH, output_error=BrokenPipeError())
    output.flush.assert_called_once_with()
