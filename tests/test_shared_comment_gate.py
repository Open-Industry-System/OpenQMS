"""Only the current, authorized PR comment can reach the protected queue."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
MAIN = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test.py'))['main']
COMMAND = f"/preview-accept {'a' * 40} 101 {'b' * 64} {'c' * 32}\nChecked the report."


def test_comment_admission_precedes_environment_and_private_transport():
    jobs = yaml.safe_load((ROOT / '.github/workflows/oracle-shared-test.yml').read_text())['jobs']
    check = jobs['comment-preflight']
    assert 'environment' not in check and check['runs-on'] == 'ubuntu-24.04'
    assert set(check['permissions'].values()) == {'read'}
    assert not any(word in str(check) for word in ('secrets.', 'tailscale', 'cloudflared', 'ssh-key'))
    checkout, verify, confirm = check['steps']
    assert checkout['with'] == {'ref': 'refs/heads/main', 'persist-credentials': False}
    assert '--check-comment' in verify['run']
    assert confirm['run'].index('--check-comment') < confirm['run'].index('authorized=true')
    assert check['outputs']['authorized'] == '${{ steps.confirm.outputs.authorized }}'
    job = jobs['reconcile']
    assert job['needs'] == 'comment-preflight'
    condition = ' '.join(job['if'].split())
    assert "!cancelled()" in condition
    assert "github.event_name != 'issue_comment' && needs.comment-preflight.result == 'skipped'" in condition
    assert ("github.event_name == 'issue_comment' && needs.comment-preflight.result == 'success' && "
            "needs.comment-preflight.outputs.authorized == 'true'") in condition
    steps = job['steps']
    i = next(i for i, step in enumerate(steps) if '--check-comment' in step.get('run', ''))
    assert steps[i]['if'] == "github.event_name == 'issue_comment'"
    assert not any(word in str(steps[:i+1]) for word in ('secrets.', 'tailscale', 'cloudflared'))


class GitHub:
    repo = 'owner/OpenQMS'
    permission = 'write'

    def __init__(self):
        self.comment = dict(
            id=88, body=COMMAND, user=dict(login='qa', type='User', id=15),
            issue_url=f'https://api.github.com/repos/{self.repo}/issues/9',
            created_at='2026-12-23T00:00:00Z', updated_at='2026-12-23T00:01:00Z',
        )

    def get(self, path):
        if path == '/issues/comments/88':
            if self.comment is None:
                raise RuntimeError('comment deleted')
            return deepcopy(self.comment)
        assert path == '/collaborators/qa/permission'
        return dict(permission=self.permission)


@pytest.fixture
def gate(tmp_path, monkeypatch):
    api = GitHub()
    runner = MAIN.__globals__
    event = tmp_path / 'event.json'
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'issue_comment')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.delenv('R6_REFRESH', raising=False)
    monkeypatch.setitem(runner['ACCEPTANCE'], 'API', lambda: api)
    monkeypatch.setitem(runner, 'GATE', {'GitHub': lambda repo: None})
    monkeypatch.setitem(runner, 'queue_call', lambda req: pytest.fail('unexpected host request'))
    monkeypatch.setitem(runner, 'eligible_releases', lambda *a, **kw: pytest.fail('unexpected CI lookup'))

    def check(action=None, *, queue=False):
        if action:
            event.write_text(json.dumps(dict(action=action, issue=dict(number=9, pull_request={'id': 7}),
                                             sender=api.comment['user'], comment=api.comment)))
        args = ['--receipt', str(tmp_path / 'receipt.json')] if queue else ['--check-comment']
        monkeypatch.setattr(sys, 'argv', ['oracle-shared-test.py', *args])
        MAIN()

    return api, check


@pytest.mark.parametrize('action', ['created', 'edited'])
@pytest.mark.parametrize('permission', ['none', 'read', 'triage', 'write', 'maintain', 'admin'])
def test_comment_preflight_permission(gate, action, permission):
    api, check = gate
    api.permission = permission
    if permission in {'write', 'maintain', 'admin'}:
        check(action)
    else:
        with pytest.raises(ValueError, match='permission'):
            check(action)


@pytest.mark.parametrize('change', ['removed', 'author', 'body', 'updated_at', 'permission'])
def test_comment_changed_between_checks(gate, change):
    api, check = gate
    check('created')
    if change == 'removed':
        api.comment = None
    elif change == 'author':
        api.comment['user']['id'] += 1
    elif change == 'body':
        api.comment['body'] += ' Extra text'
    elif change == 'updated_at':
        api.comment['updated_at'] = '2026-12-23T00:02:00Z'
    else:
        api.permission = 'read'
    with pytest.raises((RuntimeError, ValueError)):
        check()
    with pytest.raises((RuntimeError, ValueError)):
        check(queue=True)


@pytest.mark.parametrize('body', ['/preview-accept', 'quoted ' + COMMAND, COMMAND + '\n/test-switch', '/test-switch'])
def test_malformed_or_edited_switch_does_not_admit(gate, body):
    api, check = gate
    api.comment['body'] = body
    api.permission = 'admin'
    with pytest.raises(ValueError):
        check('edited')


@pytest.mark.parametrize('body', [COMMAND, '/test-switch'])
def test_permission_revoked_during_ci_lookup_stops_before_first_host_request(gate, monkeypatch, body):
    api, check = gate
    api.comment['body'] = body
    api.permission = 'admin'
    check('created')

    def lookup(*args, **kwargs):
        api.permission = 'read'
        return [({'pr': 9}, 101, {})]

    monkeypatch.setitem(MAIN.__globals__, 'eligible_releases', lookup)
    with pytest.raises(ValueError, match='permission'):
        check(queue=True)
