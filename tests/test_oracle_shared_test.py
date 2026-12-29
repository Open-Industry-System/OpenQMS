import json
from pathlib import Path
import runpy
import sys

import pytest


ROOT = Path(__file__).parents[1]
client = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test.py'))
core = runpy.run_path(str(ROOT / 'scripts/shared-test-queue.py'))


class API:
    repo = 'owner/OpenQMS'

    def get(self, path):
        return {'number': int(path.rsplit('/', 1)[-1])}

    def notice(self, number, text):
        assert text == f'ready {number}'


def fixture_row(pr):
    return (
        {'pr': pr, 'head': 'a' * 40, 'merge': 'b' * 40, 'plan': 'c' * 64},
        100 + pr, {'number': pr},
    )


@pytest.mark.parametrize(('value', 'retry'), [('0', None), ('0.0', None), ('45', 45), ('45.0', 45)])
def test_dispatch_pr_number_preserves_reconcile_or_retry(monkeypatch, tmp_path, value, retry):
    main = client['main']
    functions = main.__globals__
    calls = []
    output = tmp_path / 'publication.json'
    monkeypatch.setattr(sys, 'argv', ['oracle-shared-test.py', '--retry-pr', value, '--receipt', str(output)])
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setitem(functions, 'ACCEPTANCE', {'API': API})
    monkeypatch.setitem(functions, 'GATE', {'GitHub': lambda repo: None})
    monkeypatch.setitem(functions, 'eligible_releases', lambda api, gate: [fixture_row(45)])
    monkeypatch.setitem(functions, 'queue_call', lambda payload: calls.append(payload))
    monkeypatch.setitem(functions, 'reconcile', lambda *args: calls.append(args[5]))
    main()
    expected = [] if retry is None else [{'action': 'retry', 'release': fixture_row(retry)[0]}]
    assert calls == expected + [output]


@pytest.mark.parametrize('value', ['0.1', '45.5', '1e0', '-1', '1000000000'])
def test_dispatch_rejects_invalid_pr_number_before_contacting_queue(monkeypatch, value):
    main = client['main']
    monkeypatch.setattr(sys, 'argv', ['oracle-shared-test.py', '--retry-pr', value])
    monkeypatch.setitem(main.__globals__, 'ACCEPTANCE', {'API': lambda: pytest.fail('external API was called')})
    with pytest.raises(SystemExit, match='2'):
        main()


@pytest.mark.parametrize('transport,origin', [('', 'ORACLE_TEST_URL'), ('cloudflare', 'MAC_TEST_URL')])
def test_existing_prs_have_one_slot_and_confirmation_releases_before_next(tmp_path, monkeypatch, transport, origin):
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', transport)
    queue = core['Queue'](tmp_path / 'queue.sqlite')
    events = []
    published = {}
    confirmed = set()
    next_candidates = [fixture_row(46), fixture_row(45)]
    now = 200
    queue_client = client['reconcile'].__globals__
    monkeypatch.setattr(queue_client['time'], 'time', lambda: now)

    def host(request):
        action = request['action']
        if action == 'tick':
            return queue.tick(request['eligible'])
        if action == 'status':
            with queue.transaction() as conn:
                return queue.describe(queue.slot(conn))
        if action == 'release':
            events.append(('clean', request['lease']))
            return {}
        if action == 'released':
            return queue.acknowledge(request['lease'], action)
        slot = queue.acknowledge(request['lease'], action,
                                 eligible=request.get('eligible'))
        return dict(slot, test_roles=['field_qe', 'manager']) if action == 'ready' else slot

    callbacks = {
        **client['ACCEPTANCE'],
        'parse_plan': lambda body: client['ACCEPTANCE']['AcceptancePlan']('c' * 64, (), False, False, {}),
        'deployment_notice': lambda api, pr, *args, **kwargs: events.append(('start', pr)),
        'publication': lambda api, pr, queue_lease: published.get(queue_lease),
        'shared_test_ready_notice': lambda api, pr, run, plan: api.notice(pr['number'], f'ready {pr["number"]}'),
        'verified_acceptance': lambda api, pr, run, plan: pr['number'] in confirmed,
        'shared_test_released_notice': lambda api, slot: events.append(('retired', slot['pr'])),
    }
    monkeypatch.setitem(queue_client, 'ACCEPTANCE', callbacks)
    receipt = tmp_path / 'evidence.json'

    def reconcile():
        client['reconcile'](
            API(), lambda: next_candidates, host,
            lambda slot, ci: events.append(('deploy', slot['pr'], ci)),
            lambda slot: events.append(('health', slot['pr'])), receipt,
        )

    reconcile()
    first = json.loads(receipt.read_text())
    assert first['pr'] == 45
    assert first['sha'] == next_candidates[1][0]['merge']
    assert first['url'] == client[origin]
    assert events == [('start', 45), ('deploy', 45, 145), ('health', 45)]
    published[first['queue_lease']] = {'id': 12, 'shared_test': first}

    reconcile()
    assert events[3:] == [('health', 45)]
    confirmed.add(45)
    reconcile()
    assert events[4:] == [
        ('health', 45), ('clean', first['queue_lease']), ('retired', 45),
        ('start', 46), ('deploy', 46, 146), ('health', 46),
    ]
    assert json.loads(receipt.read_text())['pr'] == 46


def test_only_preview_commands_can_include_shared_lease(tmp_path):
    release = client['RELEASE']
    key = tmp_path / 'key'
    key.write_text('fictional')
    key.chmod(0o600)
    cfg = dict(RELEASE_SHA='a' * 40, RELEASE_KIND='preview',
               ORACLE_SSH_TARGET='openqms-deploy@oracle.example', ORACLE_SSH_KEY=str(key),
               ORACLE_KNOWN_HOSTS=str(key), ORACLE_REVALIDATE_CMD='true', PREVIEW_PR='45',
               ORACLE_SHARED_TEST_LEASE='b' * 32)
    context = release['validate'](cfg)
    context.update(manifest_hash='c' * 64, controller_hash='d' * 64)
    assert release['remote_command'](context, 'lock')[:5] == [
        'preview', 'leased', 'b' * 32, 'lock', '45',
    ]
    with pytest.raises(ValueError, match='invalid shared test'):
        release['validate'](dict(cfg, RELEASE_KIND='production'))


def test_production_waits_for_shared_host_lock_but_not_auth_errors(monkeypatch):
    release = client['RELEASE']
    wait = release['wait_for_lease']
    functions = wait.__globals__
    calls = []

    def acquire(context):
        calls.append(context['RELEASE_KIND'])
        if len(calls) == 1:
            raise release['LeaseBusy']('locked')
        return object()

    monkeypatch.setenv('ORACLE_WAIT_FOR_DEPLOY_LEASE', 'true')
    monkeypatch.setitem(functions, 'acquire_lease', acquire)
    monkeypatch.setattr(functions['time'], 'sleep', lambda _: None)
    assert wait({'RELEASE_KIND': 'production'})
    assert calls == ['production', 'production']

    def reject(context):
        raise ValueError('authorization rejected')

    monkeypatch.setitem(functions, 'acquire_lease', reject)
    with pytest.raises(ValueError, match='authorization rejected'):
        wait({'RELEASE_KIND': 'production'})


@pytest.mark.parametrize('transport,origin', [('', 'ORACLE_TEST_URL'), ('cloudflare', 'MAC_TEST_URL')])
def test_fixed_health_rejects_success_from_wrong_pr_or_origin(monkeypatch, transport, origin):
    from contextlib import nullcontext
    from io import BytesIO

    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', transport)
    slot = {'pr': 45, 'merge': 'a' * 40}
    response = BytesIO(b'{"status":"ok"}')
    health_url = client[origin] + '/api/health'
    response.url = health_url
    response.headers = {
        'X-OpenQMS-Test-PR': '46',
        'X-OpenQMS-Test-Version': slot['merge'],
    }
    def open_health(request, timeout):
        assert request.full_url == health_url
        assert request.get_header('User-agent') == 'OpenQMS-Preview-Health/1.0'
        return nullcontext(response)

    monkeypatch.setattr(client['urllib'].request, 'urlopen', open_health)
    with pytest.raises(RuntimeError, match='version|health'):
        client['public_health'](slot)
    response.headers['X-OpenQMS-Test-PR'] = '45'
    response.url = 'https://unrelated.example/api/health'
    with pytest.raises(RuntimeError, match='health'):
        client['public_health'](slot)
    response.url = health_url
    client['public_health'](slot)


def test_candidate_fetch_uses_scoped_git_https_basic_auth(monkeypatch):
    import base64

    monkeypatch.setenv('GH_TOKEN', 'test-placeholder-token')
    calls = []
    monkeypatch.setattr(client['subprocess'], 'run', lambda args, **params: calls.append((args, params)))
    slot = dict(fixture_row(45)[0], lease='d' * 32)
    client['deploy'](slot, 145)

    fetch, release = calls
    assert fetch[0] == ['git', 'fetch', '--no-tags', 'origin', slot['merge']]
    assert 'test-placeholder-token' not in ' '.join(fetch[0])
    environment = fetch[1]['env']
    assert environment['GIT_CONFIG_KEY_0'] == 'http.https://github.com/.extraheader'
    scheme, encoded = environment['GIT_CONFIG_VALUE_0'].removeprefix('AUTHORIZATION: ').split()
    assert scheme == 'basic'
    assert base64.b64decode(encoded).decode() == 'x-access-token:test-placeholder-token'
    assert environment['GIT_TERMINAL_PROMPT'] == '0'
    assert 'GIT_CONFIG_VALUE_0' not in release[1]['env']
    assert release[1]['env']['ORACLE_SHARED_TEST_LEASE'] == slot['lease']


def test_first_certificate_activation_allows_bounded_https_retry(monkeypatch):
    from contextlib import nullcontext
    from io import BytesIO
    from urllib.error import URLError

    monkeypatch.delenv('ORACLE_PREVIEW_SSH_TRANSPORT', raising=False)
    slot = {'pr': 45, 'merge': 'a' * 40}
    response = BytesIO(b'{"status":"ok"}')
    response.url = client['ORACLE_TEST_URL'] + '/api/health'
    response.headers = {'X-OpenQMS-Test-PR': '45', 'X-OpenQMS-Test-Version': slot['merge']}
    requests = iter([URLError('TLS not yet available'), response])
    waits = []

    def open_url(*args, **kwargs):
        value = next(requests)
        if isinstance(value, Exception):
            raise value
        return nullcontext(value)

    monkeypatch.setattr(client['urllib'].request, 'urlopen', open_url)
    monkeypatch.setattr(client['time'], 'sleep', waits.append)
    client['public_health'](slot)
    assert waits == [3]


@pytest.mark.parametrize('permission, comment_patch, allowed', [
    ('admin', {}, True),
    ('maintain', {}, True),
    ('write', {}, False),
    ('read', {}, False),
    ('admin', {'body': '/test-switch 45'}, False),
    ('admin', {'issue_url': 'https://api.github.com/repos/owner/OpenQMS/issues/45'}, False),
    ('admin', {'user': {'login': 'ci-bot', 'type': 'Bot'}}, False),
])
def test_switch_command_revalidates_live_comment_and_author(permission, comment_patch, allowed):
    class GitHub:
        repo = 'owner/OpenQMS'

        def get(self, path):
            if path == '/issues/comments/81':
                return dict({'id': 81, 'body': '/test-switch',
                             'issue_url': 'https://api.github.com/repos/owner/OpenQMS/issues/48',
                             'user': {'id': 12, 'login': 'reviewer', 'type': 'User'},
                             'created_at': '2026-12-23T00:00:00Z', 'updated_at': '2026-12-23T00:00:00Z'}, **comment_patch)
            assert path == '/collaborators/reviewer/permission'
            return {'permission': permission}

    event = {'action': 'created', 'issue': {'number': 48, 'pull_request': {'url': 'PR'}},
             'sender': {'id': 12, 'login': 'reviewer', 'type': 'User'},
             'comment': {'id': 81, 'body': '/test-switch', 'user': {'id': 12, 'login': 'reviewer', 'type': 'User'},
                         'created_at': '2026-12-23T00:00:00Z', 'updated_at': '2026-12-23T00:00:00Z'}}
    if allowed:
        assert client['authorize_comment'](GitHub(), event) == (48, 81, True)
    else:
        with pytest.raises(ValueError):
            client['authorize_comment'](GitHub(), event)


def test_new_merge_of_same_pr_releases_old_lease_before_publishing(tmp_path, monkeypatch):
    queue = core['Queue'](tmp_path / 'queue.sqlite')
    old, _, _ = fixture_row(46)
    old_slot = queue.tick([old])
    queue.acknowledge(old_slot['lease'], 'ready', eligible=[old])
    latest = dict(old, head='d' * 40, merge='e' * 40)
    events = []
    public_merge = old['merge']
    queue_client = client['reconcile'].__globals__
    monkeypatch.setitem(queue_client, 'ACCEPTANCE', {
        **client['ACCEPTANCE'],
        'parse_plan': lambda _: client['ACCEPTANCE']['AcceptancePlan'](old['plan'], (), False, False, {}),
        'publication': lambda api, pr, queue_lease: None,
        'deployment_notice': lambda api, pr, sha, *args, **kw: events.append(('start', sha)),
        'shared_test_released_notice': lambda api, slot: events.append(('release-notice', slot['lease'])),
    })

    def host(request):
        action = request['action']
        if action == 'status':
            with queue.transaction() as conn:
                return queue.describe(queue.slot(conn))
        if action == 'tick':
            return queue.tick(request['eligible'])
        if action == 'release':
            events.append(('cleanup', request['lease']))
            return {}
        if action == 'ready':
            current = host({'action': 'status'})
            if current['phase'] == 'testing':
                return dict(current, test_roles=[])
        slot = queue.acknowledge(request['lease'], action, eligible=request.get('eligible'))
        return dict(slot, test_roles=[]) if action == 'ready' else slot

    def deploy(slot, ci):
        events.append(('deploy', slot['merge'], ci))

    def check_health(slot):
        events.append(('health', slot['merge']))
        if slot['merge'] != public_merge:
            raise RuntimeError('fixed test URL health verification failed')

    receipt = tmp_path / 'publication.json'

    def reconcile():
        client['reconcile'](API(), lambda: [(latest, 146, {'number': 46})], host,
                            deploy, check_health, receipt)

    with pytest.raises(RuntimeError, match='fixed test URL'):
        reconcile()
    assert not receipt.exists()
    assert events == [('cleanup', old_slot['lease']), ('release-notice', old_slot['lease']),
                      ('start', latest['merge']), ('deploy', latest['merge'], 146), ('health', latest['merge'])]

    public_merge = latest['merge']
    reconcile()
    published = json.loads(receipt.read_text())
    assert published['pr'] == 46
    assert published['head'] == latest['head'] and published['sha'] == latest['merge']
    assert published['queue_lease'] != old_slot['lease']
    assert events[-1] == ('health', latest['merge'])


@pytest.mark.parametrize(('action', 'signals', 'expected'), [
    ('status', {}, []),  # Older host or ample space.
    ('status', {'low_disk_mib': 0}, ['0 MiB']),
    ('ready', {'low_disk_mib': 4095}, ['4095 MiB']),
    ('released', {'cache_prune_failed': True, 'disk_check_failed': True},
     ['磁盘检查失败', '缓存回收失败']),
    ('status', {'low_disk_mib': 'secret\n::error::injected'}, []),
])
def test_queue_disk_signals_only_emit_sanitized_warnings(monkeypatch, capsys, action, signals, expected):
    from subprocess import CompletedProcess

    reply = {'phase': 'testing', 'lease': 'a' * 32}
    result = CompletedProcess([], 0, stdout=json.dumps({**reply, **signals}).encode(),
                              stderr=b'private host error')
    monkeypatch.setitem(client['RELEASE'], 'validate', lambda _: {'ORACLE_SSH_TARGET': 'host'})
    monkeypatch.setitem(client['RELEASE'], 'ssh_args', lambda _: ['ssh'])
    monkeypatch.setattr(client['subprocess'], 'run', lambda *args, **kwargs: result)
    assert client['queue_call']({'action': action}) == reply
    output = capsys.readouterr()
    assert not output.err
    assert 'private' not in output.out and 'secret' not in output.out and '::error::' not in output.out
    warnings = output.out.splitlines()
    assert len(warnings) == len(expected)
    for line, part in zip(warnings, expected, strict=True):
        assert line.startswith('::warning::') and part in line


def test_shared_queue_skips_auto_pr_even_with_a_plan_and_older_ci_runs(monkeypatch):
    from unittest.mock import Mock

    api = Mock(repo='owner/OpenQMS')
    api.pages.return_value = [dict(number=7), dict(number=8)]
    def get(path):
        if path == '':
            return dict(default_branch='main')
        if path.startswith('/pulls/'):
            return dict(number=int(path.split('/')[-1]), state='open', body='valid plan',
                        head=dict(sha='a'*40, repo=dict(full_name=api.repo)), merge_commit_sha='b'*40)
        return dict(workflow_runs=[dict(id=42), dict(id=41)])

    api.get.side_effect = get
    verify = Mock(side_effect=[client['GATE']['PreviewNotRequired']('仅涉及文档'),
                               dict(kind='preview', pr=8, sha='b'*40)])
    monkeypatch.setitem(client['GATE'], 'verify', verify)
    monkeypatch.setitem(client['ACCEPTANCE'], 'test_plan', lambda body: 'digest')
    rows = client['eligible_releases'](api, Mock())
    assert [(slot['pr'], run_id) for slot, run_id, _ in rows] == [(8, 42)]
    assert verify.call_count == 2
