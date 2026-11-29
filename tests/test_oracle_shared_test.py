import json
from pathlib import Path
import runpy
import sys

import pytest
import yaml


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


@pytest.mark.parametrize('transport,origin', [('', 'ORACLE_TEST_URL'), ('cloudflare', 'MAC_TEST_URL')])
@pytest.mark.parametrize('acceptance_event,fail_cleanup', [(None, False), ((45, 81), False), ((45, 81), True)])
def test_existing_prs_have_one_slot_and_confirmation_releases_before_next(
        tmp_path, monkeypatch, transport, origin, acceptance_event, fail_cleanup):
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
        nonlocal fail_cleanup
        action = request['action']
        if action == 'tick':
            return queue.tick(request['eligible'])
        if action == 'status':
            with queue.transaction() as conn:
                return queue.describe(queue.slot(conn))
        if action == 'release':
            if fail_cleanup:
                fail_cleanup = False
                events.append(('cleanup-failed', request['lease']))
                raise RuntimeError('host cleanup failed')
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
        'verified_acceptance': lambda api, pr, run, plan: {'id': 81} if pr['number'] in confirmed else None,
        'shared_test_released_notice': lambda api, slot: events.append(('retired', slot['pr'])),
    }
    monkeypatch.setitem(queue_client, 'ACCEPTANCE', callbacks)
    receipt = tmp_path / 'evidence.json'

    def reconcile(event=None):
        client['reconcile'](
            API(), lambda: next_candidates, host,
            lambda slot, ci: events.append(('deploy', slot['pr'], ci)),
            lambda slot: events.append(('health', slot['pr'])), receipt, acceptance_event=event,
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
    reconcile((45, 81))  # A command with no verified confirmation cannot release or deploy.
    assert len(events) == 4
    confirmed.add(45)
    reconcile((46, 81))  # An event on another PR cannot release this slot.
    reconcile((45, 82))  # An unrelated or stale comment cannot use a different comment's proof.
    assert len(events) == 4
    preceding = [('health', 45)]
    if fail_cleanup:
        with pytest.raises(RuntimeError, match='host cleanup failed'):
            reconcile(acceptance_event)
        preceding.append(('cleanup-failed', first['queue_lease']))
        assert events[4:] == preceding  # No released notice is written before host cleanup succeeds.
        assert host({'action': 'status'})['phase'] == 'releasing'
    reconcile(acceptance_event)
    assert events[4:] == preceding + [
        ('clean', first['queue_lease']), ('retired', 45),
        ('start', 46), ('deploy', 46, 146), ('health', 46),
    ]
    assert json.loads(receipt.read_text())['pr'] == 46
    reconcile((45, 81))
    assert events[-1] == ('health', 46)  # A duplicate delivery cannot release the new slot.


@pytest.mark.parametrize('action, user_type, body, expected', [
    ('created', 'User', '/preview-accept binding\nreport-read: 通过', (65, 81)),
    ('edited', 'User', '更新\r\n```\r\n /preview-accept binding\r\n```', (65, 81)),
    ('edited', 'User', 'Removed /preview-accept from this comment', None),
    ('deleted', 'User', '/preview-accept binding', None),
    ('created', 'Bot', '/preview-accept binding', None),
])
def test_queue_routes_only_acceptance_comment_events(tmp_path, monkeypatch, action, user_type, body, expected):
    workflow = yaml.load((ROOT / '.github/workflows/oracle-shared-test.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['issue_comment']['types'] == ['created', 'edited']
    assert "contains(github.event.comment.body, '/preview-accept')" in workflow['jobs']['reconcile']['if']
    assert workflow['jobs']['reconcile']['concurrency']['queue'] == 'max'
    event_path = tmp_path / 'event.json'
    event_path.write_text(json.dumps({
        'action': action, 'issue': {'number': 65, 'pull_request': {'url': 'PR'}},
        'comment': {'id': 81, 'body': body, 'user': {'type': user_type}},
    }))
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'issue_comment')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_path))
    monkeypatch.setattr(sys, 'argv', ['queue', '--receipt', str(tmp_path / 'receipt.json')])
    main = client['main']
    functions = main.__globals__
    monkeypatch.setitem(client['ACCEPTANCE'], 'API', API)
    monkeypatch.setitem(client['GATE'], 'GitHub', lambda repo: None)
    calls = []
    monkeypatch.setitem(functions, 'reconcile', lambda *args, acceptance_event: calls.append(acceptance_event))
    main()
    assert calls == ([expected] if expected else [])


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
                             'user': {'login': 'reviewer', 'type': 'User'}}, **comment_patch)
            assert path == '/collaborators/reviewer/permission'
            return {'permission': permission}

    event = {'action': 'created', 'issue': {'number': 48, 'pull_request': {'url': 'PR'}},
             'comment': {'id': 81, 'body': '/test-switch'}}
    if allowed:
        assert client['switch_comment'](GitHub(), event) == (48, 81)
    else:
        with pytest.raises(ValueError):
            client['switch_comment'](GitHub(), event)
