"""Exercise status publication with an isolated GitHub API."""
from copy import deepcopy
import subprocess
from unittest.mock import Mock

import pytest

from test_pr_preview_acceptance import BODY, m


def pull(number=107):
    return dict(number=number, node_id=f'PR_{number}', state='open', draft=False, body=BODY,
                head=dict(sha=f'{number:040x}'), base=dict(ref='main', sha='b' * 40),
                merge_commit_sha='c' * 40, user=dict(login='writer'))


def status(context, state, description, creator='github-actions[bot]'):
    return dict(context=context, state=state, description=description,
                creator=dict(login=creator, type='Bot'),
                target_url='https://github.com/owner/repo/actions/runs/19')


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_RUN_ID', '20')
    return Mock(spec=m.API, repo='owner/repo')


@pytest.mark.parametrize('creator,description,writes', [
    ('github-actions[bot]', '已通过', 0),
    ('other[bot]', '已通过', 1),
    ('github-actions[bot]', '旧的说明', 1),
])
def test_final_status_deduplicates_only_the_latest_matching_actions_status(api, creator, description, writes):
    pr = pull()
    sha = pr['head']['sha']
    api.get.return_value = deepcopy(pr)
    api.latest_statuses.return_value = {m.ACCEPT: status(m.ACCEPT, 'success', description, creator)}
    batch = m.StatusBatch(api, pr)
    batch.status(sha, m.ACCEPT, 'pending', '正在核验')
    batch.status(sha, m.ACCEPT, 'success', '已通过')
    batch.flush([])
    assert api.status.call_count == writes
    if writes:
        api.status.assert_called_once_with(sha, m.ACCEPT, 'success', '已通过')


def test_older_success_cannot_hide_its_newer_revocation(monkeypatch):
    api = m.API.__new__(m.API)
    get = Mock(return_value=[
        status(m.ACCEPT, 'pending', '回执已撤销'),
        status(m.ACCEPT, 'success', '已通过'),
        status(m.PLAN, 'success', '计划通过'),
    ])
    monkeypatch.setattr(api, 'get', get)
    assert api.latest_statuses('a' * 40)[m.ACCEPT]['state'] == 'pending'


@pytest.mark.parametrize('expired', [True, False])
def test_rechecks_receipt_before_reusing_success(api, monkeypatch, expired):
    pr = pull()
    api.get.return_value = deepcopy(pr)
    api.latest_statuses.return_value = {
        m.ACCEPT: status(m.ACCEPT, 'success', '有写权限的人工已确认当前提交、部署和验收计划'),
        m.PLAN: status(m.PLAN, 'success', '验收计划齐全，专项种子文件（如需）已核对'),
    }
    monkeypatch.delenv('ORACLE_SHARED_TEST_ENABLED', raising=False)
    monkeypatch.setattr(m, 'latest_notified_deployment', lambda *_: None)
    # publication() returns None for expired or unreadable releases.
    publication = Mock(return_value=None if expired else {'id': 42})
    monkeypatch.setattr(m, 'publication', publication)
    monkeypatch.setattr(m, 'deployment_after_reopen', lambda *_: True)
    monkeypatch.setattr(m, 'ready_notice', lambda *_: 'ready')
    monkeypatch.setattr(m, 'acceptance_template', lambda *_: 'actual template')
    monkeypatch.setattr(m, 'acceptance_result', lambda *_: (True, 'current approval'))
    batch = m.StatusBatch(api, pr)
    m.reconcile(batch, pr, [])
    batch.flush([])
    publication.assert_called_once()
    if expired:
        api.status.assert_called_once_with(pr['head']['sha'], m.ACCEPT, 'pending', '等待当前预览部署和人工验收')
    else:
        api.status.assert_not_called()


def test_pr_changed_during_calculation_requires_fresh_success(api):
    pr = pull()
    api.get.return_value = dict(pr, body='new plan')
    api.latest_statuses.return_value = {}
    batch = m.StatusBatch(api, pr)
    batch.status(pr['head']['sha'], m.ACCEPT, 'success', '已通过')
    batch.flush([])
    assert {call.args[1:3] for call in api.status.call_args_list} == {(m.PLAN, 'pending'), (m.ACCEPT, 'pending')}


def test_publish_blocking_state_before_new_success(api):
    pr = pull()
    api.get.return_value = pr
    api.latest_statuses.return_value = {
        m.PLAN: status(m.PLAN, 'pending', '原计划已失效'),
        m.ACCEPT: status(m.ACCEPT, 'success', '上一轮已签收'),
    }
    batch = m.StatusBatch(api, pr)
    batch.status(pr['head']['sha'], m.PLAN, 'success', '新计划已核对')
    batch.status(pr['head']['sha'], m.ACCEPT, 'pending', '等待本轮签收')
    batch.flush([])
    assert [call.args[1:3] for call in api.status.call_args_list] == [(m.ACCEPT, 'pending'), (m.PLAN, 'success')]


@pytest.mark.parametrize('message,is_quota', [
    (b'gh: Validation failed: This SHA and context has reached the maximum number of statuses. (Validation Failed)', True),
    (b'gh: Validation failed: No commit found for SHA (Validation Failed)', False),
    (b'gh: Resource not accessible (HTTP 403)', False),
])
def test_quota_is_distinguished_from_other_status_failures(monkeypatch, message, is_quota):
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    monkeypatch.setenv('GITHUB_RUN_ID', '20')
    write = Mock(side_effect=subprocess.CalledProcessError(1, 'gh', stderr=message))
    monkeypatch.setattr(m, 'gh_api', write)
    with pytest.raises(m.StatusQuotaExceeded if is_quota else subprocess.CalledProcessError):
        m.API().status('a' * 40, m.ACCEPT, 'pending', '等待')
    write.assert_called_once()


@pytest.mark.parametrize('old_state,needs_hold', [('success', True), ('pending', False), ('failure', False)])
def test_quota_preserves_block_and_continues_to_next_pr(api, monkeypatch, old_state, needs_hold):
    blocked, next_pr = pull(54), pull(107)
    blocked_sha, next_sha = (pr['head']['sha'] for pr in (blocked, next_pr))
    api.get.side_effect = lambda path: deepcopy({'/pulls/54': blocked, '/pulls/107': next_pr}[path])
    api.latest_statuses.side_effect = lambda sha: (
        {m.ACCEPT: status(m.ACCEPT, old_state, '旧状态')} if sha == blocked_sha else {}
    )
    api.status.side_effect = [m.StatusQuotaExceeded(m.ACCEPT), None]
    api.hold_draft.return_value = '草稿已阻止合并'
    monkeypatch.setattr(m, 'route_acceptance', lambda batch, pr, summary: batch.status(
        pr['head']['sha'], m.ACCEPT, 'pending', '等待新回执',
    ))
    summary = []
    m.reconcile_rows(api, (blocked, next_pr), summary)
    assert [call.args[0] for call in api.status.call_args_list] == [blocked_sha, next_sha]
    assert 'PR #54' in summary[0] and blocked_sha in summary[0] and m.ACCEPT in summary[0]
    if needs_hold:
        api.hold_draft.assert_called_once_with(blocked, blocked_sha)
    else:
        api.hold_draft.assert_not_called()


def test_failed_draft_fallback_continues_but_fails_the_job(api, monkeypatch):
    blocked, next_pr = pull(54), pull(107)
    api.get.side_effect = [blocked, next_pr]
    api.latest_statuses.return_value = {m.ACCEPT: status(m.ACCEPT, 'success', '旧成功')}
    api.status.side_effect = [m.StatusQuotaExceeded(m.ACCEPT), None]
    api.hold_draft.side_effect = ValueError('没有转换权限')
    monkeypatch.setattr(m, 'route_acceptance', lambda batch, pr, summary: batch.status(
        pr['head']['sha'], m.ACCEPT, 'pending', '等待新回执',
    ))
    summary = []
    with pytest.raises(RuntimeError, match='协调失败'):
        m.reconcile_rows(api, (blocked, next_pr), summary)
    assert api.status.call_count == 2
    assert '无法确认合并已阻塞' in summary[0]


def test_draft_hold_checks_same_head_and_confirms_the_transition(monkeypatch):
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    api = m.API()
    pr = pull()
    other = dict(pr, head={'sha': 'f' * 40})
    get = Mock(side_effect=[other, pr, dict(pr, draft=True)])
    monkeypatch.setattr(api, 'get', get)
    write = Mock()
    monkeypatch.setattr(m, 'gh_api', write)
    assert '更新提交' in api.hold_draft(pr, pr['head']['sha'])
    write.assert_not_called()
    assert '草稿已阻止合并' in api.hold_draft(pr, pr['head']['sha'])
    assert write.call_args.kwargs['payload']['variables'] == {'id': pr['node_id']}
