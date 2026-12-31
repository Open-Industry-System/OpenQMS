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

BASE, HEAD, MERGE, TREE = (char * 40 for char in 'abcd')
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
                       changed_files=len(m.CI_SIGNOFF_FILES))
        self.binding = dict(repository=REPO['id'], pr=PR, base=BASE, head=HEAD, merge=MERGE, run=RUN, attempt=1)
        self.signoff = self.binding | {
            'environment': 'disposable unprivileged runner',
            'checks': {key: dict(command='pytest -q tests/test_ci.py', result='4 passed', exit_code=0)
                       for key in m.CI_SIGNOFF_CHECKS},
        }
        self.reviews = [dict(id=REVIEW, node_id='PRR_test', user=user(7), state='APPROVED', commit_id=HEAD,
                             submitted_at='2026-12-31T10:06:00Z', body=self.body())]
        self.permissions = dict(user=user(7), permission='write', role_name='maintain')
        self.author_permission = dict(user=user(1), permission='write', role_name='write')
        self.run = dict(id=RUN, head_sha=HEAD, run_attempt=1, name='Test OpenQMS',
                        path='.github/workflows/test.yml', workflow_id=295249457, event='pull_request',
                        status='completed', conclusion='success', run_number=7, repository=REPO.copy(),
                        updated_at='2026-12-31T10:05:01Z',
                        head_repository=REPO.copy(), actor=user(4), triggering_actor=user(5),
                        pull_requests=[{key: deepcopy(self.pr[key]) for key in ('id', 'number', 'base', 'head')}])
        self.jobs = [dict(name=name, status='completed', conclusion='success', head_sha=HEAD,
                          run_attempt=1, run_id=RUN, completed_at='2026-12-31T10:05:00Z')
                     for name in sorted(m.CI_SIGNOFF_JOBS)]
        self.comparison = dict(
            merge_base_commit={'sha': BASE}, status='ahead', ahead_by=1, total_commits=1,
            commits=[dict(sha=HEAD, parents=[{'sha': BASE}], author=user(2), committer=user(3),
                          commit=dict(message='CI only', tree={'sha': TREE}))],
        )
        self.trees = {sha: dict(sha=sha, truncated=False, tree=[dict(
            path='backend/app/main.py', sha='e' * 40, mode='100644', type='blob',
        )]) for sha in (BASE, HEAD)}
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

    def body(self):
        return 'openqms-ci-signoff-v1\n' + json.dumps(self.signoff)

    def get(self, path, **kwargs):
        responses = {
            f'/pulls/{PR}': self.pr,
            '/git/ref/heads/main': {'object': {'sha': BASE}},
            f'/git/ref/pull/{PR}/merge': {'object': {'sha': MERGE}},
            f'/git/commits/{MERGE}': self.actual_merge,
            f'/compare/{BASE}...{HEAD}?per_page=100': self.comparison,
            f'/commits/{HEAD}/pulls?per_page=100': [self.pr, *self.extra_prs],
            f'/actions/runs/{RUN}': self.run,
            f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100': {
                'total_count': 1, 'workflow_runs': [self.run],
            },
            f'/actions/runs/{RUN}/attempts/1/jobs?per_page=100': {'total_count': len(self.jobs), 'jobs': self.jobs},
            f'/git/trees/{BASE}?recursive=1': self.trees[BASE],
            f'/git/trees/{HEAD}?recursive=1': self.trees[HEAD],
        }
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
            return deepcopy(self.permissions)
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


@pytest.mark.parametrize('defect', [
    'no-review', 'dismissed', 'newer-changes-requested', 'withdraw-at-write', 'rerun-at-write', 'base-at-write',
    'permission-lost', 'author-permission-lost', 'edited',
    'author', 'commit-author', 'committer', 'actor', 'rerun-actor', 'unattributed-commit', 'coauthor',
    'wrong-run', 'wrong-base', 'wrong-head', 'wrong-merge', 'wrong-pr', 'wrong-repository',
    'old-attempt', 'old-review', 'bad-evidence', 'rerun', 'wrong-workflow', 'old-job', 'missing-job',
    'foreign-run', 'missing-pr-binding', 'changed-merge-tree', 'duplicate-head', 'truncated-reviews', 'reopened',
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


def test_incomplete_tree_revokes_old_success(api):
    m.reconcile_rows(api, [api.pr], [])
    api.trees[HEAD]['truncated'] = True
    with pytest.raises(RuntimeError, match='协调失败'):
        m.reconcile_rows(api, [api.pr], [])
    assert api.statuses[m.ACCEPT]['state'] == 'pending'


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


@pytest.mark.parametrize('change', ['none', 'edited', 'other-body', 'missing', 'errors'])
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
    monkeypatch.setattr(m, 'gh_api', lambda *args: SimpleNamespace(stdout=json.dumps(response)))
    assert m.API.original_ci_review(None, review) is (change == 'none')
