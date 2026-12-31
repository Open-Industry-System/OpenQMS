"""Metadata-only CI approval, including stale or untrusted evidence."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location(
    'acceptance', Path(__file__).resolve().parents[1] / 'scripts/pr-preview-acceptance.py',
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

BASE, HEAD, MERGE, BASE_TREE, TREE = (char * 40 for char in 'abcde')
PR = 71
RUN = 84
REVIEW = 90
REPO = {'full_name': 'Open-Industry-System/OpenQMS', 'id': 1264706707}


def user(number):
    return {'id': number, 'login': f'user-{number}', 'type': 'User'}


def ref(sha, name):
    return {'sha': sha, 'ref': name, 'repo': REPO.copy()}


class API:
    repo = REPO['full_name']

    def __init__(self):
        self.pr = dict(number=PR, id=191, state='open', draft=False, body='', user=user(1),
                       base=ref(BASE, 'main'), head=ref(HEAD, 'ci'), merge_commit_sha=MERGE,
                       changed_files=len(m.CI_SIGNOFF_FILES), auto_merge=None)
        self.binding = dict(repository=REPO['id'], pr=PR, base=BASE, head=HEAD, merge=MERGE, run=RUN, attempt=1)
        self.signoff = self.binding | {
            'environment': 'disposable unprivileged runner',
            'checks': {key: dict(command='pytest -q tests/test_ci.py', result='4 passed', exit_code=0)
                       for key in m.CI_SIGNOFF_CHECKS},
        }
        self.reviews = [dict(id=REVIEW, node_id='PRR_test', user=user(7), state='APPROVED', commit_id=HEAD,
                             submitted_at='2026-12-31T10:06:00Z', body=self.body())]
        self.permissions = dict(user=user(7), permission='write', role_name='maintain')
        self.other_permissions = {}
        self.author_permission = dict(user=user(1), permission='write', role_name='write')
        self.run = dict(id=RUN, head_sha=HEAD, run_attempt=1, name='Test OpenQMS',
                        path='.github/workflows/test.yml', workflow_id=295249457, event='pull_request',
                        status='completed', conclusion='success', run_number=7, repository=REPO.copy(),
                        run_started_at='2026-12-31T10:00:00Z', updated_at='2026-12-31T10:05:01Z',
                        head_repository=REPO.copy(), actor=user(4), triggering_actor=user(5),
                        pull_requests=[{key: deepcopy(self.pr[key]) for key in ('id', 'number', 'base', 'head')}])
        self.jobs = [dict(name=name, status='completed', conclusion='success', head_sha=HEAD,
                          run_attempt=1, run_id=RUN, started_at='2026-12-31T10:00:01Z',
                          completed_at='2026-12-31T10:05:00Z')
                     for name in sorted(m.CI_SIGNOFF_JOBS)]
        self.execution = deepcopy(self.run)
        self.comparison = dict(
            merge_base_commit={'sha': BASE}, status='ahead', ahead_by=1, total_commits=1,
            commits=[dict(sha=HEAD, parents=[{'sha': BASE}], author=user(2), committer=user(3),
                          commit=dict(message='CI only', tree={'sha': TREE}))],
        )
        roots = {BASE: BASE_TREE, HEAD: TREE}
        self.commits = {sha: dict(sha=sha, tree={'sha': root}) for sha, root in roots.items()}
        self.trees = {sha: dict(sha=root, truncated=False, tree=[dict(
            path='backend/app/main.py', sha='f' * 40, mode='100644', type='blob',
        )]) for sha, root in roots.items()}
        for path, blobs in m.CI_SIGNOFF_FILES.items():
            for sha, blob in zip((BASE, HEAD), blobs):
                if blob:
                    self.trees[sha]['tree'].append(dict(path=path, sha=blob, mode='100644', type='blob'))
        self.actual_merge = dict(sha=MERGE, tree={'sha': TREE}, parents=[{'sha': BASE}, {'sha': HEAD}])
        self.extra_prs = []
        self.timeline = []
        self.statuses = {}
        self.writes = []
        self.stage = None
        self.fail_success_write = False
        self.stale_status_read = None
        self.review_reads = 0
        self.run_reads = 0
        self.pr_reads = 0
        self.original_reviews = []

    def body(self):
        return 'openqms-ci-signoff-v1\n' + json.dumps(self.signoff)

    def get(self, path, **kwargs):
        responses = {
            f'/pulls/{PR}': self.pr,
            '/git/ref/heads/main': {'object': {'sha': BASE}},
            f'/git/ref/pull/{PR}/merge': {'object': {'sha': MERGE}},
            f'/git/commits/{BASE}': self.commits[BASE],
            f'/git/commits/{HEAD}': self.commits[HEAD],
            f'/git/commits/{MERGE}': self.actual_merge,
            f'/compare/{BASE}...{HEAD}?per_page=100': self.comparison,
            f'/commits/{HEAD}/pulls?per_page=100': [self.pr, *self.extra_prs],
            f'/actions/runs/{RUN}': self.run,
            f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100': {
                'total_count': 1, 'workflow_runs': [self.run],
            },
            f'/actions/runs/{RUN}/attempts/{self.run["run_attempt"]}': self.execution,
            f'/actions/runs/{RUN}/attempts/{self.run["run_attempt"]}/jobs?per_page=100': {
                'total_count': len(self.jobs), 'jobs': self.jobs,
            },
            f'/git/trees/{BASE_TREE}?recursive=1': self.trees[BASE],
            f'/git/trees/{TREE}?recursive=1': self.trees[HEAD],
        }
        if path == f'/pulls/{PR}':
            self.pr_reads += 1
            if (self.pr_reads, self.stage) in {(2, 'auto-merge-before-checks'), (3, 'auto-merge-at-write')}:
                return deepcopy(self.pr) | {'auto_merge': {'merge_method': 'SQUASH'}}
            if self.pr_reads == 3 and self.stage == 'unknown-auto-merge-at-write':
                return {key: value for key, value in deepcopy(self.pr).items() if key != 'auto_merge'}
        if path == f'/pulls/{PR}/reviews?per_page=100':
            self.review_reads += 1
            if self.review_reads == 2 and self.stage == 'withdraw-at-write':
                return [self.reviews[0] | {'state': 'DISMISSED'}]
            return deepcopy(self.reviews)
        if path.startswith('/actions/workflows/test.yml/runs?'):
            self.run_reads += 1
            if self.run_reads == 2 and self.stage == 'rerun-at-write':
                return {'total_count': 1, 'workflow_runs': [
                    self.run | {'run_attempt': 2, 'status': 'in_progress', 'conclusion': None},
                ]}
        if path == '/git/ref/heads/main' and self.stage == 'base-at-write' and self.review_reads >= 2:
            return {'object': {'sha': 'f' * 40}}
        if path == '/collaborators/user-1/permission':
            return deepcopy(self.author_permission)
        if path.startswith('/collaborators/'):
            return deepcopy(self.other_permissions.get(path, self.permissions))
        return deepcopy(responses[path])

    def latest_statuses(self, sha, **kwargs):
        assert sha == HEAD
        if self.stale_status_read:
            stale, self.stale_status_read = self.stale_status_read, None
            return stale
        return deepcopy(self.statuses)

    def pages(self, path):
        assert path == f'/issues/{PR}/timeline'
        return deepcopy(self.timeline)

    def original_ci_review(self, review):
        self.original_reviews.append(review['id'])
        return self.stage != 'edited'

    def status(self, sha, context, state, message, **kwargs):
        assert sha == HEAD
        self.writes.append((context, state, message))
        self.statuses[context] = dict(
            creator=dict(login='github-actions[bot]', type='Bot'),
            target_url=f'https://github.com/{self.repo}/actions/runs/100',
            state=state, description=message,
        )
        if self.fail_success_write and context == m.ACCEPT and state == 'success':
            self.stale_status_read = deepcopy(self.statuses)
            self.stale_status_read[context]['state'] = 'pending'
            raise OSError('simulated ambiguous success write')


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv('OPENQMS_ACCEPTANCE_SHA', BASE)
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    return API()


def test_pinned_ci_approval_publishes_only_the_existing_required_statuses(api):
    m.reconcile_rows(api, [deepcopy(api.pr)], [])
    assert api.statuses[m.PLAN]['state'] == api.statuses[m.ACCEPT]['state'] == 'success'
    assert set(api.statuses) == {m.PLAN, m.ACCEPT}
    assert f'CI {RUN}/1 · 审查 {REVIEW}' in api.statuses[m.ACCEPT]['description']
    assert api.review_reads == 2
    assert api.original_reviews == [REVIEW, REVIEW]


def successful_rerun(api):
    api.run.update(run_attempt=2, run_started_at='2026-12-31T10:10:00Z', updated_at='2026-12-31T10:15:01Z')
    api.execution = api.run | {'updated_at': '2026-12-31T10:15:02Z'}
    for job in api.jobs:
        job.update(run_attempt=2, started_at='2026-12-31T10:10:01Z', completed_at='2026-12-31T10:15:00Z')
    api.signoff['attempt'] = 2
    api.reviews[0].update(body=api.body(), submitted_at='2026-12-31T10:16:00Z')


def test_every_required_job_in_the_new_attempt_window_can_be_signed(api):
    successful_rerun(api)
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    assert f'CI {RUN}/2' in api.statuses[m.ACCEPT]['description']


@pytest.mark.parametrize(('target', 'field', 'value'), [
    ('job', 'started_at', '2026-12-31T10:00:01Z'),
    ('job', 'completed_at', '2026-12-31T10:09:59Z'),
    ('job', 'completed_at', '2026-12-31T10:15:03Z'),
    ('job', 'started_at', None),
    ('job', 'completed_at', None),
    ('job', 'completed_at', 'not-a-date'),
    ('execution', 'id', RUN + 1),
    ('execution', 'run_attempt', 1),
    ('execution', 'head_sha', BASE),
    ('execution', 'run_started_at', '2026-12-31T10:00:00Z'),
    ('execution', 'updated_at', '2026-12-31T10:09:59Z'),
    ('execution', 'run_started_at', None),
    ('execution', 'updated_at', None),
    ('run', 'run_started_at', None),
])
def test_unproven_required_job_execution_revokes_old_success(api, target, field, value):
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    successful_rerun(api)
    metadata = api.jobs[0] if target == 'job' else getattr(api, target)
    if value is None:
        del metadata[field]
    else:
        metadata[field] = value
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


def test_inherited_job_relabelled_with_the_current_attempt_cannot_be_signed(api):
    inherited = deepcopy(api.jobs[0])
    successful_rerun(api)
    api.jobs[0] = inherited | {'run_attempt': 2}
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


@pytest.mark.parametrize('mode', ['enabled', 'unknown', 'auto-merge-before-checks', 'auto-merge-at-write',
                                  'unknown-auto-merge-at-write'])
def test_automatic_merge_risk_withdraws_old_success_without_fallback(api, monkeypatch, mode):
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    api.pr_reads = 0
    if mode == 'enabled':
        api.pr['auto_merge'] = {'merge_method': 'SQUASH'}
    elif mode == 'unknown':
        del api.pr['auto_merge']
    else:
        api.stage = mode

    def unexpected_classification(*args, **kwargs):
        pytest.fail('CI signoff must not fall back to the product classifier')

    monkeypatch.setattr(m, 'classify', unexpected_classification)
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'
    assert '关闭自动合并' in api.statuses[m.ACCEPT]['description']


def test_automatic_merge_known_disabled_can_be_signed_after_being_blocked(api):
    api.pr['auto_merge'] = {'merge_method': 'SQUASH'}
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'
    api.pr['auto_merge'] = None
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'


@pytest.mark.parametrize('unavailable', [False, True])
def test_review_selection_skips_confirmed_edit_only(api, monkeypatch, unavailable):
    reviewer = user(8)
    api.other_permissions['/collaborators/user-8/permission'] = dict(
        user=reviewer, permission='admin', role_name='admin',
    )
    original = api.reviews[0] | {'id': REVIEW + 1, 'user': reviewer, 'node_id': 'PRR_second'}
    api.reviews.append(original)

    def original_review(review):
        api.original_reviews.append(review['id'])
        if review['id'] == REVIEW and unavailable:
            raise ValueError('missing edit metadata')
        return review['id'] == original['id']

    monkeypatch.setattr(api, 'original_ci_review', original_review)
    m.reconcile_rows(api, [api.pr], [])
    if unavailable:
        assert api.statuses[m.ACCEPT]['state'] == 'pending'
        assert api.original_reviews == [REVIEW]
    else:
        assert api.statuses[m.ACCEPT]['state'] == 'success'
        assert f'审查 {REVIEW + 1}' in api.statuses[m.ACCEPT]['description']
        assert api.original_reviews == [REVIEW, REVIEW + 1, REVIEW + 1]


def test_newer_edited_approval_does_not_reinstate_previous_review(api, monkeypatch):
    api.reviews.append(api.reviews[0] | {'id': REVIEW + 1, 'node_id': 'PRR_newer'})
    monkeypatch.setattr(api, 'original_ci_review', lambda review: review['id'] == REVIEW)
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


def test_review_edited_after_selection_remains_pending(api, monkeypatch):
    results = iter((True, False))
    monkeypatch.setattr(api, 'original_ci_review', lambda review: next(results))
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


def test_review_api_failure_revokes_old_success(api, monkeypatch):
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'

    def unavailable(review):
        raise OSError('review metadata unavailable')

    monkeypatch.setattr(api, 'original_ci_review', unavailable)
    with pytest.raises(OSError, match='review metadata unavailable'):
        m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


@pytest.mark.parametrize('defect', [
    'no-review', 'dismissed', 'newer-changes-requested', 'withdraw-at-write', 'rerun-at-write', 'base-at-write',
    'permission-lost', 'author-permission-lost', 'edited',
    'author', 'commit-author', 'committer', 'actor', 'rerun-actor', 'unattributed-commit', 'coauthor',
    'wrong-run', 'wrong-base', 'wrong-head', 'wrong-merge', 'wrong-pr', 'wrong-repository',
    'old-attempt', 'old-review', 'bad-evidence', 'rerun', 'wrong-workflow', 'old-job', 'missing-job',
    'foreign-run', 'missing-pr-binding', 'changed-merge-tree', 'compared-and-merged-wrong-root',
    'wrong-merge-parents', 'wrong-merge-identity', 'duplicate-head', 'truncated-reviews', 'reopened',
])
def test_stale_missing_or_nonindependent_evidence_revokes_old_success(api, defect):
    m.reconcile_rows(api, [deepcopy(api.pr)], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    api.review_reads = 0
    api.run_reads = 0
    review = api.reviews[0]
    if defect == 'no-review':
        api.reviews.clear()
    elif defect == 'dismissed':
        review['state'] = 'DISMISSED'
    elif defect == 'newer-changes-requested':
        api.reviews.append(review | {'id': REVIEW + 1, 'state': 'CHANGES_REQUESTED'})
    elif defect.endswith('-at-write'):
        api.stage = defect
    elif defect == 'permission-lost':
        api.permissions.update(permission='write', role_name='write')
    elif defect == 'author-permission-lost':
        api.author_permission.update(permission='read', role_name='read')
    elif defect == 'edited':
        api.stage = defect
    elif defect in ('author', 'commit-author', 'committer', 'actor', 'rerun-actor'):
        number = ('author', 'commit-author', 'committer', 'actor', 'rerun-actor').index(defect) + 1
        review['user'] = api.permissions['user'] = user(number)
    elif defect == 'unattributed-commit':
        api.comparison['commits'][0]['author'] = None
    elif defect == 'coauthor':
        api.comparison['commits'][0]['commit']['message'] += '\nCo-authored-by: Someone'
    elif defect in ('wrong-run', 'wrong-base', 'wrong-head', 'wrong-merge', 'wrong-pr', 'wrong-repository', 'old-attempt'):
        key = defect.split('-')[1] if defect != 'old-attempt' else 'attempt'
        api.signoff[key] = 0
        review['body'] = api.body()
    elif defect == 'old-review':
        review['submitted_at'] = '2026-12-31T10:04:00Z'
    elif defect == 'bad-evidence':
        api.signoff['checks']['base']['exit_code'] = 1
        review['body'] = api.body()
    elif defect == 'rerun':
        api.run.update(status='in_progress', conclusion=None, run_attempt=2)
    elif defect == 'wrong-workflow':
        api.run['workflow_id'] += 1
    elif defect == 'old-job':
        api.jobs[0]['run_attempt'] = 0
    elif defect == 'missing-job':
        api.jobs.pop()
    elif defect == 'foreign-run':
        api.run['head_repository']['id'] += 1
    elif defect == 'missing-pr-binding':
        api.run['pull_requests'] = []
    elif defect == 'changed-merge-tree':
        api.actual_merge['tree']['sha'] = BASE
    elif defect == 'compared-and-merged-wrong-root':
        api.comparison['commits'][0]['commit']['tree']['sha'] = BASE_TREE
        api.actual_merge['tree']['sha'] = BASE_TREE
    elif defect == 'wrong-merge-parents':
        api.actual_merge['parents'].reverse()
    elif defect == 'wrong-merge-identity':
        api.actual_merge['sha'] = HEAD
    elif defect == 'duplicate-head':
        api.extra_prs.append(api.pr | {'id': 192})
    elif defect == 'truncated-reviews':
        api.reviews = [review | {'id': number} for number in range(100)]
    elif defect == 'reopened':
        api.timeline = [{'event': 'reopened', 'created_at': '2026-12-31T10:05:02Z'}]
    m.reconcile_rows(api, [deepcopy(api.pr)], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


@pytest.mark.parametrize('defect', ['mixed', 'governance', 'mode', 'bytes', 'fixture', 'foreign-pr'])
def test_only_reviewed_tree_enters_ci_signoff(api, monkeypatch, defect):
    if defect == 'mixed':
        api.trees[HEAD]['tree'][0]['sha'] = HEAD
    elif defect == 'governance':
        api.trees[HEAD]['tree'].append(dict(path='scripts/pr-preview-acceptance.py', sha=HEAD,
                                          mode='100644', type='blob'))
    elif defect == 'mode':
        api.trees[HEAD]['tree'][-1].update(mode='120000')
    elif defect == 'bytes':
        api.trees[HEAD]['tree'][-1].update(sha=BASE)
    elif defect == 'fixture':
        api.pr['body'] = '<!-- openqms-preview-fixture: required -->'
    elif defect == 'foreign-pr':
        api.pr['head']['repo']['id'] += 1
    else:
        raise AssertionError(defect)
    routed = []
    monkeypatch.setattr(m, 'classify', lambda *args, **kwargs: m.POLICY['Decision'](True, 'business'))
    monkeypatch.setattr(m, 'reconcile', lambda _api, pr, _summary: routed.append(pr['number']))
    api.notice = lambda *args, **kwargs: None
    api.classification_label = lambda *args: None
    m.reconcile_rows(api, [api.pr], [])
    assert routed == [PR]
    assert api.review_reads == 0
    assert api.statuses[m.PLAN]['state'] == 'pending'
    assert m.ACCEPT not in api.statuses


def test_ambiguous_success_write_reuses_existing_pending_recovery(api):
    api.fail_success_write = True
    with pytest.raises(OSError, match='ambiguous'):
        m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


@pytest.mark.parametrize('side', [BASE, HEAD], ids=['base', 'head'])
@pytest.mark.parametrize(('source', 'field', 'value'), [
    ('commits', 'sha', '0' * 40),
    ('commits', 'sha', None),
    ('commits', 'tree', None),
    ('commits', 'tree', {'sha': 'malformed'}),
    ('trees', 'sha', '0' * 40),
    ('trees', 'sha', None),
    ('trees', 'tree', None),
    ('trees', 'truncated', True),
])
def test_invalid_commit_or_tree_revokes_old_success(api, side, source, field, value):
    m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    payload = getattr(api, source)[side]
    if value is None:
        del payload[field]
    else:
        payload[field] = value
    with pytest.raises(RuntimeError, match='协调失败'):
        m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


def test_tree_response_must_match_the_requested_root_not_the_commit(api):
    api.trees[HEAD]['sha'] = HEAD
    with pytest.raises(ValueError, match='缺少完整树'):
        m.ci_signoff_scope(api, api.pr, BASE)


def test_unavailable_status_service_requires_manual_merge_hold(api, monkeypatch):
    m.reconcile_rows(api, [api.pr], [])
    api.reviews.clear()

    def unavailable(*args, **kwargs):
        raise OSError('status service unavailable')

    monkeypatch.setattr(api, 'status', unavailable)
    summary = []
    with pytest.raises(OSError, match='status service unavailable'):
        m.reconcile_rows(api, [api.pr], summary)
    assert api.statuses[m.ACCEPT]['state'] == 'success'
    assert any('需人工阻止合并' in line for line in summary)


@pytest.mark.parametrize('change', ['none', 'edited', 'other-body', 'missing', 'errors', 'editor-without-time'])
def test_original_ci_review_checks_authenticated_unedited_body(api, monkeypatch, change):
    review = api.reviews[0]
    node = dict(id=review['node_id'], body=review['body'], state='APPROVED', lastEditedAt=None, editor=None)
    response = {'data': {'node': node}}
    if change == 'edited':
        node['lastEditedAt'] = review['submitted_at']
    elif change == 'other-body':
        node['body'] = 'different'
    elif change == 'missing':
        del node['lastEditedAt']
    elif change == 'errors':
        response['errors'] = [{'message': 'query incomplete'}]
    elif change == 'editor-without-time':
        node['editor'] = {'login': 'user-7'}
    monkeypatch.setattr(m, 'gh_api', lambda *args: SimpleNamespace(stdout=json.dumps(response)))
    if change in {'none', 'edited'}:
        assert m.API.original_ci_review(None, review) is (change == 'none')
    else:
        with pytest.raises(ValueError, match='评审'):
            m.API.original_ci_review(None, review)
