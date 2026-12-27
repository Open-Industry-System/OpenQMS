"""Shared preview gate, using a private slot and an in-process Actions transport."""
import json
import os
from pathlib import Path
import re
import runpy
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import yaml

ROOT = Path(__file__).parents[1]
SYNC = runpy.run_path(str(ROOT / 'deploy/r6-preview/sync.py'))
RUNNER = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test.py'))
QUEUE = runpy.run_path(str(ROOT / 'scripts/shared-test-queue.py'))['Queue']
RELEASE = dict(pr=46, head='1' * 40, merge='2' * 40, plan='3' * 64)


def job(run_id, conclusion='success'):
    return dict(id=run_id, path='.github/workflows/oracle-shared-test.yml', event='workflow_dispatch',
                head_branch='main', repository=dict(full_name=SYNC['REPO']),
                status='completed' if conclusion else 'in_progress', conclusion=conclusion)


def test_approved_write_wakes_verifier_without_sending_business_data(tmp_path, monkeypatch):
    queue = QUEUE(tmp_path / 'queue.sqlite3')
    lease = queue.tick([RELEASE])['lease']
    slot = queue.acknowledge(lease, 'ready', [RELEASE])
    directory = tmp_path / 'r6' / lease
    directory.mkdir(parents=True)
    (directory / 'grant.json').touch()
    evidence = dict(stage='ready', report_id='not-in-payload')
    remote = SimpleNamespace(
        MODE=tmp_path, LEASE=re.compile('[0-9a-f]{32}'), state_database=lambda: queue.database,
        owned_route=Mock(), exists=lambda path: True, r6_chat_evidence=Mock(return_value=evidence))
    preview = SimpleNamespace(helper=SimpleNamespace(ROUTES=tmp_path, mac_shared_profile=lambda: True))
    request = Mock(return_value={'workflow_run_id': 42})
    observe = SYNC['observe']
    monkeypatch.setitem(observe.__globals__, 'deliver', lambda *args: SYNC['deliver'](*args, request=request))
    assert observe(remote, QUEUE, preview) == 46
    request.assert_not_called()  # The write might have rolled back.
    evidence.update(stage='confirmed')
    # File protection must not depend on the service manager's umask.
    previous = os.umask(0o022)
    try:
        assert observe(remote, QUEUE, preview) == 46
    finally:
        os.umask(previous)
    event = RUNNER['r6_event'](slot, evidence)
    request.assert_called_once_with('workflows/oracle-shared-test.yml/dispatches',
                                    {'ref': 'main', 'inputs': {'r6_refresh': event}})
    assert re.fullmatch('[0-9a-f]{64}', event)
    assert (directory / 'sync.json').stat().st_mode & 0o077 == 0
    for key in (*RELEASE, 'lease'):
        assert RUNNER['r6_event'](dict(slot, **{key: 'changed'}), evidence) != event
    request.reset_mock()

    def switch(*args):
        queue.acknowledge(lease, 'failed', [RELEASE])
        return dict(evidence, stage='verified')

    remote.r6_chat_evidence.side_effect = switch
    assert observe(remote, QUEUE, preview) is None
    assert observe(remote, QUEUE, preview) is None
    request.assert_not_called()


def test_dispatch_survives_restart_and_only_acks_successful_bot_update(tmp_path):
    path = tmp_path / 'sync.json'
    api = Mock(side_effect=[TimeoutError(), {'workflow_run_id': 30}, job(30, None), job(30, 'failure'),
                            {'workflow_run_id': 31}, job(31), {'workflow_run_id': 32}])
    with pytest.raises(TimeoutError):
        SYNC['deliver'](path, 'A', 0, api)
    SYNC['deliver'](path, 'A', 30, api)
    assert api.call_count == 1
    SYNC['deliver'](path, 'A', 60, api)
    SYNC['deliver'](path, 'A', 90, api)
    assert 'ack' not in json.loads(path.read_text())
    SYNC['deliver'](path, 'A', 130, api)
    assert api.call_count == 4
    assert 'ack' not in json.loads(path.read_text())
    SYNC['deliver'](path, 'A', 180, api)
    SYNC['deliver'](path, 'A', 200, api)
    SYNC['deliver'](path, 'A', 600, api)
    assert api.call_count == 6 and json.loads(path.read_text()) == {'ack': 'A'}
    SYNC['deliver'](path, 'B', 601, api)
    assert json.loads(path.read_text())['sent'] == 'B'


def test_newest_committed_state_is_not_lost_while_dispatch_pending(tmp_path):
    path = tmp_path / 'sync.json'
    api = Mock(side_effect=[{'workflow_run_id': 1}, job(1, None), job(1), {'workflow_run_id': 2},
                            dict(job(2), head_branch='untrusted')])
    for event, now in [('confirmed', 1), ('verified', 10), ('complete', 20)]:
        SYNC['deliver'](path, event, now, api)
    assert [c.args[1]['inputs']['r6_refresh'] for c in api.call_args_list if len(c.args) == 2] == [
        'confirmed', 'complete']
    with pytest.raises(ValueError, match='identity'):
        SYNC['deliver'](path, 'complete', 30, api)
    assert 'ack' not in json.loads(path.read_text())


def test_gateway_wakeup_and_silent_fallback(monkeypatch):
    waiter = SYNC['wait_for_write']
    docker = Mock()
    stream = docker.return_value
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock(return_value=False)
    stream.stdout.readline.return_value = SYNC['SIGNAL']
    monkeypatch.setattr(SYNC['subprocess'], 'Popen', docker)
    monkeypatch.setattr(SYNC['select'], 'select', Mock(side_effect=[([stream.stdout], [], []), ([], [], [])]))
    sleep = Mock()
    monkeypatch.setattr(SYNC['time'], 'sleep', sleep)
    waiter(46)
    assert docker.call_args.args[0][-1] == 'openqms-pr-46-r6-access-1'
    sleep.assert_called_once_with(3)
    waiter(46)
    assert stream.kill.call_count == 2 and stream.stdout.readline.call_count == 1
    assert SYNC['select'].select.call_args.args[-1] == 60


def test_refresh_dispatch_never_runs_queue_or_retries_a_deployment(tmp_path, monkeypatch):
    main = RUNNER['main']
    refresh = Mock()
    monkeypatch.setitem(main.__globals__, 'refresh_r6', refresh)
    monkeypatch.setitem(main.__globals__, 'reconcile', lambda *a: pytest.fail('must not tick or release'))
    monkeypatch.setitem(main.__globals__, 'queue_call', lambda *a: pytest.fail('must not retry'))
    monkeypatch.setenv('GITHUB_REPOSITORY', SYNC['REPO'])
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('R6_REFRESH', 'a' * 64)
    monkeypatch.setattr('sys.argv', ['script', '--receipt', str(tmp_path / 'new.json')])
    main()
    assert refresh.call_args.args[-1] == 'a' * 64
    monkeypatch.setattr('sys.argv', ['script', '--receipt', str(tmp_path / 'new.json'), '--retry-pr', '46'])
    with pytest.raises(SystemExit):
        main()
    assert refresh.call_count == 1


def test_sync_is_installed_and_comment_failure_cannot_ack_refresh():
    unit = (ROOT / 'deploy/r6-preview/openqms-r6-sync.service').read_text()
    installer = (ROOT / 'deploy/r6-preview/install-relay.sh').read_text()
    assert 'LoadCredential=dispatch:' in unit and 'Restart=always' in unit
    assert 'systemctl enable openqms-r6-sync.service' in installer
    assert 'github-dispatch' not in (ROOT / 'deploy/r6-preview/compose.yml').read_text()
    workflow = yaml.safe_load((ROOT / '.github/workflows/oracle-shared-test.yml').read_text())
    triggers = workflow[True]
    assert triggers['workflow_dispatch']['inputs']['r6_refresh']['type'] == 'string'
    assert triggers['schedule']
    assert triggers['issue_comment']['types'] == ['created', 'edited']
    assert workflow['concurrency']['queue'] == 'max'
    assert "contains(github.event.comment.body, '/preview-accept')" in workflow['jobs']['comment-preflight']['if']
    assert "github.event.comment.user.type == 'User'" in workflow['jobs']['comment-preflight']['if']
    steps = workflow['jobs']['reconcile']['steps']
    reconcile = next(s for s in steps if s.get('name') == 'Reconcile shared test queue')
    assert reconcile['env']['R6_REFRESH'] == '${{ inputs.r6_refresh }}'
    notification = next(s for s in steps if '--shared-publication-notice' in s.get('run', ''))
    assert notification['continue-on-error'] == "${{ inputs.r6_refresh == '' }}"


def test_dispatch_transport_only_sends_credential_to_github(tmp_path, monkeypatch):
    monkeypatch.setenv('CREDENTIALS_DIRECTORY', str(tmp_path))
    (tmp_path / 'dispatch').write_text('test-only-credential\n')
    https = MagicMock()
    monkeypatch.setattr(SYNC['http'].client, 'HTTPSConnection', https)
    conn = https.return_value
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"workflow_run_id": 42}'
    SYNC['deliver'](tmp_path / 'sync.json', 'b' * 64, 0)
    https.assert_called_once_with('api.github.com', timeout=15)
    call = conn.request.call_args
    assert call.args == ('POST', f'/repos/{SYNC["REPO"]}/actions/workflows/oracle-shared-test.yml/dispatches')
    assert call.kwargs['headers']['Authorization'] == 'Bearer test-only-credential'
    assert json.loads(call.kwargs['body']) == dict(ref='main', inputs=dict(r6_refresh='b' * 64))
    assert 'credential' not in (tmp_path / 'sync.json').read_text()
    response.status = 307
    with pytest.raises(RuntimeError, match='GitHub HTTP 307'):
        SYNC['deliver'](tmp_path / 'sync.json', 'b' * 64, 1)
    assert conn.request.call_args.args == ('GET', f'/repos/{SYNC["REPO"]}/actions/runs/42')
    assert conn.close.call_count == conn.request.call_count == 2
