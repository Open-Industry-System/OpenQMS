"""The model only sees eligible code and cannot grant its own approval."""
from copy import deepcopy
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest
import yaml


ROOT = Path(__file__).parents[1]
SHARED = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test.py'))
POLICY = SHARED['ACCEPTANCE']['POLICY']
REMOTE = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test-remote.py'))
RELAY = runpy.run_path(str(ROOT / 'deploy/model-relay.py'))
BASE, HEAD, MERGE = 'a'*40, 'b'*40, 'c'*40
REPO = 'owner/repo'
CODE = dict(filename='backend/app/services/report.py', status='modified', changes=2, additions=1,
            patch='@@ -1,2 +1,2 @@\n def count(rows):\n-    return len(list(rows))\n+    return len(rows)')
ANSWER = dict(category='performance', file=CODE['filename'], line=4)


class API:
    repo = REPO

    def __init__(self):
        self.files = [CODE, dict(filename='docs/guide.md', status='added', patch='injected text')]
        self.pr = dict(number=7, state='open', changed_files=2, user=dict(login='writer'),
                       body='Never share this description', merge_commit_sha=MERGE,
                       head=dict(sha=HEAD, repo=dict(full_name=REPO)),
                       base=dict(sha=BASE, ref='main', repo=dict(full_name=REPO)))
        self.run = dict(id=88, event='workflow_run', status='completed', conclusion='success',
                        repository=dict(full_name=REPO), head_branch='main', head_sha=BASE,
                        path='.github/workflows/oracle-shared-test.yml')
        self.ci = dict(id=42, event='pull_request', head_sha=HEAD, repository=dict(full_name=REPO),
                       head_repository=dict(full_name=REPO), status='completed', conclusion='success',
                       pull_requests=[dict(number=7)], name='Test OpenQMS', path='.github/workflows/test.yml')
        self.receipt = None
        self.permission = 'write'

    def get(self, path, raw=False):
        if path.startswith('/actions/artifacts?'):
            if not self.receipt or f'name={self.receipt["key"]}&' not in path:
                return dict(artifacts=[])
            return dict(artifacts=[dict(id=99, name=self.receipt['key'], expired=False,
                                        workflow_run=dict(id=88, head_branch='main', head_sha=BASE))])
        if path == '/actions/artifacts/99/zip':
            out = io.BytesIO()
            with zipfile.ZipFile(out, 'w') as archive:
                archive.writestr('pr-impact.json', json.dumps(self.receipt))
            return out.getvalue()
        return {
            '': dict(default_branch='main'), '/pulls/7': self.pr, '/actions/runs/42': self.ci,
            '/actions/runs/88': self.run, '/git/ref/heads/main': dict(object=dict(sha=BASE)),
            '/git/ref/pull/7/merge': dict(object=dict(sha=MERGE)),
            f'/git/commits/{MERGE}': dict(parents=[dict(sha=BASE), dict(sha=HEAD)]),
            '/collaborators/writer/permission': dict(permission=self.permission),
            f'/compare/{BASE}...{self.pr["head"]["sha"]}?per_page=1': dict(files=self.files),
        }[path]


@pytest.fixture
def review(tmp_path, monkeypatch):
    api = API()
    host = Mock(return_value=ANSWER)
    event = tmp_path / 'event.json'
    event.write_text(json.dumps(dict(workflow_run=dict(id=42))))
    for key, value in dict(GITHUB_REF='refs/heads/main', GITHUB_SHA=BASE, GITHUB_EVENT_NAME='workflow_run',
                           GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(tmp_path/'output')).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setitem(SHARED['review_ci'].__globals__, 'queue_call', host)

    def run():
        output = tmp_path / 'pr-impact.json'
        output.unlink(missing_ok=True)
        SHARED['review_ci'](api, output)
        if output.exists():
            api.receipt = json.loads(output.read_text())
            assert 'return len' not in output.read_text()
            assert 'review_key=' + api.receipt['key'] in (tmp_path/'output').read_text()

    return api, host, run


def test_verified_ai_receipt_controls_both_status_and_queue(review):
    api, host, run = review
    assert POLICY['classify'](api, api.pr).human
    run()
    host.assert_called_once_with(dict(action='review-pr', files=[{k: CODE[k] for k in ('filename', 'patch', 'status')}]))
    assert api.receipt['model'] == 'gpt-6.3-astra'
    decision = POLICY['classify'](api, api.pr)
    assert not decision.human and '性能优化' in decision.reason and CODE['filename'] in decision.reason
    with pytest.raises(SHARED['GATE']['PreviewNotRequired']):
        SHARED['GATE']['verify'](api, 42, REPO)
    run()
    host.assert_called_once()
    api.pr['head']['sha'] = 'd'*40
    assert POLICY['classify'](api, api.pr).human


@pytest.mark.parametrize('answer', [dict(ANSWER, category=c) for c in
                                    ['interaction', 'business', 'feature', 'removal', 'uncertain', 'other']]
                         + [dict(ANSWER, line=2), dict(ANSWER, file='unknown'), dict(ANSWER, reason='spoof'), {}])
def test_only_supported_maintenance_with_actual_evidence_can_exempt(review, answer):
    api, host, run = review
    host.return_value = answer
    run()
    assert POLICY['classify'](api, api.pr).human


@pytest.mark.parametrize('change', [dict(path='.github/workflows/test.yml'), dict(head_sha=HEAD),
                                    dict(event='pull_request'), dict(conclusion='failure'), dict(status='in_progress')])
def test_untrusted_receipt_cannot_waive(review, change, monkeypatch):
    monkeypatch.setenv('GITHUB_RUN_ID', '90')
    api, _, run = review
    run()
    api.run.update(change)
    assert POLICY['classify'](api, api.pr).human


@pytest.mark.parametrize('file', [dict(CODE, status='added'), dict(CODE, changes=3), dict(CODE, status='removed'),
                                  dict(CODE, filename='backend/app/api/report.py'),
                                  dict(CODE, filename='frontend/src/components/Edit.tsx', patch=CODE['patch']+' onClick={go}'),
                                  dict(CODE, filename='scripts/oracle-shared-test.py'),
                                  dict(CODE, patch=CODE['patch']+' permission'),
                                  dict(CODE, patch=CODE['patch']+'x'*125000)])
def test_hard_boundaries_never_reach_model(review, file):
    api, host, run = review
    api.files[0] = file
    run()
    host.assert_not_called()
    assert POLICY['classify'](api, api.pr).human


def test_failed_or_stale_ci_never_calls_host(review):
    api, host, run = review
    for key, value in [('head_sha', MERGE), ('conclusion', 'failure')]:
        original = deepcopy(api.ci)
        api.ci[key] = value
        with pytest.raises(ValueError):
            run()
        api.ci = original
    host.assert_not_called()


def test_relay_unavailable_requires_human_until_successful_retry(review):
    api, host, run = review
    host.side_effect = RuntimeError('sensitive message')
    run()
    assert api.receipt['answer'] == {}
    assert POLICY['classify'](api, api.pr).human
    host.side_effect = None
    run()
    assert not POLICY['classify'](api, api.pr).human


def test_offline_profile_uses_astra_only_and_rejects_other_models(monkeypatch):
    profile = RELAY['review_pr']
    monkeypatch.setitem(profile.__globals__, 'credential', lambda: b'test')
    reply = dict(model='gpt-6.3-astra', choices=[dict(finish_reason='stop', message=dict(content=json.dumps(ANSWER)))])
    upstream = Mock(return_value=(200, json.dumps(reply).encode()))
    monkeypatch.setitem(profile.__globals__, 'upstream', upstream)
    assert json.loads(profile(io.BytesIO(json.dumps([CODE]).encode()))) == ANSWER
    payload = json.loads(upstream.call_args.args[1])
    assert payload['model'] == 'gpt-6.3-astra' and payload['store'] is False and 'tools' not in payload
    with pytest.raises(ValueError):
        RELAY['normalize'](RELAY['CHAT'], dict(model=payload['model'], messages=payload['messages']))
    upstream.return_value = (200, json.dumps(dict(reply, model='gpt-6.1-terra')).encode())
    with pytest.raises(ValueError):
        profile(io.BytesIO(json.dumps([CODE]).encode()))


def test_review_action_only_allows_files_and_throttles_calls(tmp_path, monkeypatch):
    request = dict(action='review-pr', files=POLICY['review_files']([CODE]))
    with pytest.raises(ValueError):
        REMOTE['read_request'](io.BytesIO(json.dumps(dict(request, model='other')).encode()))
    review = REMOTE['review_pr']
    monkeypatch.setitem(review.__globals__, 'MODE', tmp_path)
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(ANSWER).encode()))
    monkeypatch.setitem(review.__globals__, 'subprocess', SimpleNamespace(run=runner))
    preview = SimpleNamespace(HERE=ROOT/'scripts', prod=SimpleNamespace(regular=lambda path: path))
    assert review(request, preview) == ANSWER
    argv = runner.call_args.args[0]
    assert '--read-only' in argv and '--pr-review' in argv and CODE['patch'] not in str(argv)
    assert '/etc/openqms/model-relay/preview:/run/model-credentials:ro' in argv
    with pytest.raises(ValueError, match='rate limit'):
        review(request, preview)
    runner.assert_called_once()


def test_only_trusted_ci_event_reviews_before_queue():
    workflow = yaml.safe_load((ROOT/'.github/workflows/oracle-shared-test.yml').read_text())
    steps = workflow['jobs']['reconcile']['steps']
    i = next(i for i, step in enumerate(steps) if step.get('id') == 'impact')
    assert "github.event_name == 'workflow_run'" in steps[i]['if']
    assert steps[i+1]['with']['path'].endswith('/pr-impact.json')
    assert steps[i+2]['name'] == 'Reconcile shared test queue'


def test_queue_may_reuse_in_progress_receipt_only_within_originating_run(review, monkeypatch):
    api, _, run = review
    run()
    api.run.update(status='in_progress', conclusion=None)
    monkeypatch.setenv('GITHUB_RUN_ID', '88')
    assert not POLICY['classify'](api, api.pr).human
    monkeypatch.setenv('GITHUB_RUN_ID', '89')
    assert POLICY['classify'](api, api.pr).human


def test_permission_revocation_and_special_declaration_override_prior_ai_receipt(review):
    api, host, run = review
    run()
    api.permission = 'read'
    assert POLICY['classify'](api, api.pr).human
    api.permission = 'write'
    api.pr['body'] = '| r6-chat-d4 |'
    assert POLICY['classify'](api, api.pr).human
    host.assert_called_once()


def test_non_ci_trigger_and_draft_never_spend_quota(review, monkeypatch):
    api, host, run = review
    api.pr['draft'] = True
    run()
    api.pr['draft'] = False
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'issue_comment')
    with pytest.raises(ValueError):
        run()
    host.assert_not_called()
