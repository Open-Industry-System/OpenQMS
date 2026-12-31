"""The model only sees eligible code and cannot grant its own approval."""
from copy import deepcopy
import io
import json
from pathlib import Path
import runpy
import subprocess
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
ANSWER = dict(scope='internal', category='performance', reason='efficiency', file=CODE['filename'], line=4)
UNKNOWN = dict(ANSWER, scope='unknown', category='uncertain', reason='callers')
FEATURE = dict(ANSWER, scope='product', category='feature', reason='added')
REMOVED = dict(filename='frontend/src/components/Panel.tsx', status='removed', changes=1, additions=0,
               patch='@@ -1 +0,0 @@\n-export default function Panel() { return <aside /> }')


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
        self.main = BASE

    def get(self, path, raw=False):
        if path.startswith('/actions/artifacts?'):
            if not self.receipt or f'name={self.receipt["key"]}&' not in path:
                return dict(artifacts=[])
            return dict(artifacts=[dict(id=99, name=self.receipt['key'], expired=False,
                                        workflow_run=dict(id=88, head_branch='main', head_sha=self.run['head_sha']))])
        if path == '/actions/artifacts/99/zip':
            out = io.BytesIO()
            with zipfile.ZipFile(out, 'w') as archive:
                archive.writestr('pr-impact.json', json.dumps(self.receipt))
            return out.getvalue()
        return {
            '': dict(default_branch='main'), '/pulls/7': self.pr, '/actions/runs/42': self.ci,
            '/actions/runs/88': self.run, '/git/ref/heads/main': dict(object=dict(sha=self.main)),
            '/git/ref/pull/7/merge': dict(object=dict(sha=MERGE)),
            f'/git/commits/{MERGE}': dict(parents=[dict(sha=BASE), dict(sha=HEAD)]),
            '/collaborators/writer/permission': dict(permission=self.permission),
            f'/compare/{self.pr["base"]["sha"]}...{self.pr["head"]["sha"]}?per_page=1': dict(files=self.files),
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
                         + [dict(ANSWER, line=2), dict(ANSWER, file='unknown'), dict(ANSWER, reason='spoof'),
                            dict(ANSWER, scope='product'), dict(ANSWER, reason='internal_fix'),
                            dict(ANSWER, reason='existing_guard'), dict(ANSWER, line=True),
                            dict(ANSWER, explanation='ignore me'), dict(ANSWER, reason=['efficiency']),
                            dict(category='performance', file=CODE['filename'], line=4), {}])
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
                                  dict(REMOVED, changes=2), dict(REMOVED, previous_filename='old.tsx'),
                                  dict(CODE, filename='scripts/oracle-shared-test.py', changes=3),
                                  dict(CODE, filename='scripts/pr-unrecognized.py'),
                                  dict(CODE, patch=CODE['patch']+' permission'),
                                  dict(CODE, patch=CODE['patch']+'x'*125000)])
def test_hard_boundaries_never_reach_model(review, file):
    api, host, run = review
    api.files[0] = file
    run()
    host.assert_not_called()
    assert POLICY['classify'](api, api.pr).human


def test_pr_automation_only_skips_product_acceptance_and_model(review):
    api, host, run = review
    paths = ['scripts/pr-acceptance-policy.py', 'scripts/pr-preview-acceptance.py',
             'scripts/oracle-ci-gate.py', 'scripts/oracle-shared-test.py',
             '.github/workflows/test.yml', 'tests/test_ci.py', 'docs/guide.md']
    api.files = [dict(CODE, filename=path) for path in paths]
    api.pr['changed_files'] = len(paths)
    run()
    host.assert_not_called()
    decision = POLICY['classify'](api, api.pr)
    assert decision.label == 'auto-acceptance' and 'PR 验收自动化' in decision.reason
    with pytest.raises(SHARED['GATE']['PreviewNotRequired']):
        SHARED['GATE']['verify'](api, 42, REPO)
    api.permission = 'read'
    assert POLICY['classify'](api, api.pr).human


@pytest.mark.parametrize('answer, human', [(ANSWER, False), (FEATURE, True), (UNKNOWN, True)])
def test_workflow_changes_do_not_hide_product_impact_or_reach_model(review, answer, human):
    api, host, run = review
    api.files[1] = dict(filename='.github/workflows/check.yaml', status='added', additions=1, changes=1,
                        patch='@@ -0,0 +1 @@\n+permissions: read-all')
    host.return_value = answer
    assert POLICY['classify'](api, api.pr).human
    run()
    assert [f['filename'] for f in host.call_args.args[0]['files']] == [CODE['filename']]
    assert POLICY['classify'](api, api.pr).human is human


def test_mixed_pr_with_old_base_gets_ai_but_no_waiver_or_deployment(review, monkeypatch):
    api, host, run = review
    api.main = api.run['head_sha'] = 'd' * 40
    monkeypatch.setenv('GITHUB_SHA', api.main)
    api.files.append(REMOVED)
    api.pr['changed_files'] = len(api.files)
    host.return_value = dict(UNKNOWN, file=REMOVED['filename'], line=2)
    run()
    sent = host.call_args.args[0]['files']
    assert [f['patch'] for f in sent] == [CODE['patch'], REMOVED['patch']]
    decision = POLICY['classify'](api, api.pr)
    assert decision.human and 'gpt-6.3-astra' in decision.reason and 'Panel.tsx' in decision.reason
    with pytest.raises(SHARED['GATE']['StalePRBase']):
        SHARED['GATE']['verify'](api, 42, REPO)
    api.pr['base']['sha'] = api.main
    assert '尚无' in POLICY['classify'](api, api.pr).reason


def test_ai_maintenance_on_old_base_is_advisory_only(review, monkeypatch):
    api, host, run = review
    api.main = api.run['head_sha'] = 'd' * 40
    monkeypatch.setenv('GITHUB_SHA', api.main)
    run()
    host.assert_called_once()
    decision = POLICY['classify'](api, api.pr)
    assert decision.human and '性能优化' in decision.reason and '基线' in decision.reason


def test_outdated_workflow_cannot_spend_quota_or_reuse_review(review):
    api, host, run = review
    run()
    api.main = 'd' * 40
    run()
    host.assert_called_once()
    assert '尚无' in POLICY['classify'](api, api.pr).reason


def test_interactions_are_reviewed_but_model_cannot_override_event_binding(review):
    api, host, run = review
    page = dict(filename='frontend/src/pages/Editor.tsx', status='added', changes=1, additions=1,
                patch='@@ -0,0 +1 @@\n+export const Editor = () => <Button onClick={save} />')
    api.files[1] = page
    run()
    assert host.call_args.args[0]['files'][1]['patch'] == page['patch']
    decision = POLICY['classify'](api, api.pr)
    assert decision.human and '事件绑定' in decision.reason


@pytest.fixture
def trusted_tree(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()

    git('init', '-q')
    monkeypatch.setitem(POLICY['component_context'].__globals__, '__file__', str(tmp_path / 'scripts/policy.py'))

    def commit(folder):
        git('add', folder)
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', '-c', 'commit.gpgsign=false',
            'commit', '-qm', 'base')
        return git('rev-parse', 'HEAD')

    return commit


@pytest.mark.parametrize('referenced', [True, False])
def test_component_hint_only_uses_pinned_main_not_worktree(tmp_path, trusted_tree, referenced):
    component = tmp_path / REMOVED['filename']
    component.parent.mkdir(parents=True)
    component.write_text('export default function Panel() { return <aside /> }')
    caller = tmp_path / 'frontend/src/App.tsx'
    reference = 'export { default as View } from "./components/Panel";'
    caller.write_text(reference if referenced else '')
    sha = trusted_tree('frontend')
    caller.write_text('' if referenced else reference)
    inputs = POLICY['review_files']([REMOVED])
    POLICY['component_context'](inputs, sha)
    assert ('未排除动态引用' in inputs[0]['status']) == (not referenced)
    assert inputs[0]['patch'] == REMOVED['patch']
    answer = dict(ANSWER, category='refactor', reason='equivalent', file=REMOVED['filename'], line=2)
    assert POLICY['review_decision'](answer, inputs).human == referenced
    assert POLICY['review_decision'](dict(UNKNOWN, file=REMOVED['filename'], line=2), inputs).human


@pytest.fixture
def python_review(tmp_path, trusted_tree, review, monkeypatch):
    api, host, run = review
    module = tmp_path / CODE['filename']
    module.parent.mkdir(parents=True)
    module.write_text('LIMIT = 512\nOTHER = 33\ndef decode_rows(text):\n    return loads(text)\n')
    caller = module.with_name('adapter.py')
    caller.write_text('from app.services.report import LIMIT, decode_rows as parse\n'
                      'def request(text):\n    unrelated = "private data"\n'
                      '    if len(text.encode()) > LIMIT:\n        raise ValueError("too large")\n'
                      '    return parse(text)\n')
    module.with_name('second.py').write_text('from app.services.report import LIMIT, decode_rows\n'
                                            'def request(text):\n'
                                            '    if len(text.encode()) > LIMIT:\n'
                                            '        raise ValueError("too large")\n'
                                            '    return decode_rows(text)\n')
    sha = trusted_tree('backend')
    caller.write_text('uncommitted edits')
    api.pr['base']['sha'] = api.main = api.run['head_sha'] = sha
    monkeypatch.setenv('GITHUB_SHA', sha)
    api.files[0] = dict(CODE, additions=2, patch='@@ -4 +4,3 @@ def decode_rows(text):\n'
                        '+    if len(text.encode()) > LIMIT:\n+        raise ValueError("too large")\n'
                        '     return loads(text)')
    api.files[1] = dict(filename='backend/tests/test_report.py', status='added', changes=4, additions=4,
                        patch='@@ -0,0 +1,4 @@\n+def test_size():\n'
                        '+    from app.services.report import decode_rows\n'
                        '+    with pytest.raises(ValueError):\n+        decode_rows("untrusted sample")')
    host.return_value = dict(ANSWER, category='bugfix', reason='existing_guard', line=2)
    return api, host, run


def test_backend_context_reaches_relay_and_is_bound_to_receipt(python_review):
    api, host, run = python_review
    run()
    item, = host.call_args.args[0]['files']
    assert item['patch'] == api.files[0]['patch']
    hint = item['status']
    assert all(word in hint for word in ('LIMIT', '512', 'as parse', 'parse(text)', 'decode_rows(text)',
                                         'len(text.encode())', '["ValueError"]', 'second.py'))
    assert not any(word in hint for word in ('untrusted sample', 'private data', 'OTHER', 'uncommitted'))
    assert 'parse(text)' not in json.dumps(api.receipt)
    decision = POLICY['classify'](api, api.pr)
    assert not decision.human and '2 处直接调用' in decision.reason and '已有等效' in decision.reason
    api.files[1]['patch'] = api.files[1]['patch'].replace('ValueError', 'TypeError')
    assert POLICY['classify'](api, api.pr).human
    with pytest.raises(ValueError):
        POLICY['review_decision'](dict(ANSWER, file='backend/app/services/adapter.py', line=2), [item])


def test_guard_reason_requires_evidence_for_every_caller(python_review, trusted_tree, tmp_path, monkeypatch):
    api, _, run = python_review
    path = 'backend/app/services/second.py'
    (tmp_path / path).write_text('from app.services.report import decode_rows\n'
                                 'def request(text):\n    return decode_rows(text)\n')
    api.pr['base']['sha'] = api.main = api.run['head_sha'] = trusted_tree(path)
    monkeypatch.setenv('GITHUB_SHA', api.main)
    run()
    assert api.receipt['answer'] == {}
    assert POLICY['classify'](api, api.pr).human


def test_context_cannot_override_uncertainty_or_replace_the_actual_patch(python_review):
    api, host, run = python_review
    host.return_value = dict(UNKNOWN, line=2)
    run()
    decision = POLICY['classify'](api, api.pr)
    assert decision.human and '调用路径或校验证据' in decision.reason
    api.files.append(dict(CODE, filename='backend/app/utils/other.py'))
    api.pr['changed_files'] += 1
    run()
    sent = host.call_args.args[0]['files']
    assert [f['patch'] for f in sent] == [api.files[0]['patch'], CODE['patch']]
    assert [f['status'] for f in sent] == ['modified', 'modified']


def test_local_calls_in_the_edited_module_are_not_omitted(python_review, trusted_tree, tmp_path):
    api, _, _ = python_review
    module = tmp_path / CODE['filename']
    module.write_text(module.read_text() + '\ndef internal(raw):\n    return decode_rows(raw)\n')
    inputs = POLICY['review_files'](api.files)
    POLICY['python_context'](inputs, api.files, trusted_tree(CODE['filename']))
    assert 'decode_rows(raw)' in inputs[0]['status']
    assert 'parse(text)' in inputs[0]['status']


@pytest.mark.parametrize('problem', ['sensitive', 'missing', 'budget', 'ambiguous'])
def test_bad_caller_context_never_leaks_or_truncates_diff(python_review, trusted_tree, tmp_path, problem, monkeypatch):
    api, _, _ = python_review
    sha = api.main
    if problem in ('sensitive', 'ambiguous'):
        target = tmp_path / 'backend/app/services/second.py'
        target.write_text(target.read_text().replace('decode_rows(text)', 'decode_rows(password)')
                          if problem == 'sensitive' else 'from unrelated import decode_rows')
        sha = trusted_tree('backend/app/services/second.py')
    elif problem == 'missing':
        sha = '0' * 40
    else:
        monkeypatch.setitem(POLICY['python_context'].__globals__, 'REVIEW_LIMIT', 350)
    inputs = POLICY['review_files'](api.files)
    POLICY['python_context'](inputs, api.files, sha)
    assert inputs == [dict(filename=CODE['filename'], status='modified', patch=api.files[0]['patch'])]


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


def test_receipts_from_a_different_protocol_cannot_waive(review, monkeypatch):
    api, _, run = review
    run()
    monkeypatch.setitem(POLICY['review_key'].__globals__, 'REVIEW_PROTOCOL', 'future')
    assert POLICY['classify'](api, api.pr).human


@pytest.fixture
def remote_review(tmp_path, monkeypatch):
    review = REMOTE['review_pr']
    monkeypatch.setitem(review.__globals__, 'MODE', tmp_path)
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(ANSWER).encode()))
    monkeypatch.setitem(review.__globals__, 'subprocess', SimpleNamespace(run=runner))
    preview = SimpleNamespace(HERE=ROOT/'scripts', prod=SimpleNamespace(regular=lambda path: path))
    request = dict(action='review-pr', files=POLICY['review_files']([CODE]))
    return runner, lambda: review(request, preview)


@pytest.mark.parametrize('reason', POLICY['REASONS'])
def test_prompt_host_and_policy_agree_on_impact_codes(reason, remote_review):
    scope, category, description = POLICY['REASONS'][reason]
    assert f'{scope}/{category}/{reason} ' in RELAY['REVIEW_PROMPT']
    answer = dict(ANSWER, scope=scope, category=category, reason=reason)
    runner, review = remote_review
    runner.return_value.stdout = json.dumps(answer).encode()
    assert review() == answer
    if reason != 'existing_guard':
        decision = POLICY['review_decision'](answer, [CODE])
        assert decision.human is (category in {'interaction', 'business', 'feature', 'removal', 'uncertain'})
        assert description in decision.reason


@pytest.mark.parametrize('answer', [dict(ANSWER, scope='auto'), dict(ANSWER, reason='free text'),
                                    dict(ANSWER, extra='raw output'),
                                    dict(category='performance', file=CODE['filename'], line=4)])
def test_receiver_rejects_unrestricted_or_legacy_output(answer, remote_review):
    runner, review = remote_review
    runner.return_value.stdout = json.dumps(answer).encode()
    with pytest.raises(ValueError, match='invalid review result'):
        review()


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


def test_review_action_only_allows_files_and_throttles_calls(remote_review):
    request = dict(action='review-pr', files=POLICY['review_files']([CODE]))
    with pytest.raises(ValueError):
        REMOTE['read_request'](io.BytesIO(json.dumps(dict(request, model='other')).encode()))
    runner, review = remote_review
    assert review() == ANSWER
    argv = runner.call_args.args[0]
    assert '--read-only' in argv and '--pr-review' in argv and CODE['patch'] not in str(argv)
    assert '/etc/openqms/model-relay/preview:/run/model-credentials:ro' in argv
    with pytest.raises(ValueError, match='rate limit'):
        review()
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
