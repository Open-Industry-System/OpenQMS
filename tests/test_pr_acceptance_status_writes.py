"""Exercise status publication with an isolated GitHub API."""
from copy import deepcopy
import json
import subprocess
import sys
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


@pytest.fixture
def live_statuses(monkeypatch, tmp_path):
    pr = pull()
    pr['head']['repo'] = pr['base']['repo'] = {'full_name': 'owner/repo'}
    pr['user']['login'] = 'writer'
    pr['changed_files'] = 1
    sha = pr['head']['sha']
    states = {m.PLAN: 'success', m.ACCEPT: 'success'}
    timeline = []
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_RUN_ID', '20')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary'))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(tmp_path / 'event.json'))
    monkeypatch.setattr(sys, 'argv', ['pr-preview-acceptance.py'])
    monkeypatch.setattr(m.time, 'sleep', lambda *_: None)

    def main(name, event, *, failure=429, fail_at=None, fail_write=False, preceding=()):
        monkeypatch.setenv('GITHUB_EVENT_NAME', name)
        if name == 'issue_comment':
            writer = dict(type='User', login='writer', id=100)
            event.update(sender=writer)
            event['comment'].update(user=writer, id=81)
        (tmp_path / 'event.json').write_text(json.dumps({'repository': {'full_name': 'owner/repo'}, **event}))
        heads = {row['head']['sha']: {m.PLAN: 'success', m.ACCEPT: 'success'} for row in preceding}
        heads[sha] = states

        def gh(args, *, input, **_):
            path = args[4] if args[2:4] == ['--method', 'POST'] else args[2]
            if '/statuses/' in path:
                payload = json.loads(input)
                timeline.append(('write', payload['context'], payload['state']))
                if fail_write:
                    raise subprocess.CalledProcessError(1, args, stderr=b'gh: Too Many Requests (HTTP 429)')
                heads[path.rsplit('/', 1)[-1]][payload['context']] = payload['state']
                return subprocess.CompletedProcess(args, 0, b'', b'')
            if '/commits/' in path and '/statuses?' in path:
                head = path.split('/commits/')[1].split('/')[0]
                return subprocess.CompletedProcess(args, 0, json.dumps([
                    status(context, state, '上一轮成功') for context, state in heads[head].items()
                ]).encode(), b'')
            if fail_at is not None and fail_at in path:
                timeline.append(('read-fail', path, states[m.ACCEPT]))
                if failure == 'interrupt':
                    raise KeyboardInterrupt()
                raise subprocess.CalledProcessError(1, args, stderr=f'gh: API failed (HTTP {failure})'.encode())
            if path.endswith('/collaborators/writer/permission'):
                result = {'permission': 'write'}
            elif path.endswith('/actions/runs/20'):
                result = {'created_at': m.time.strftime('%Y-%m-%dT%H:%M:%SZ', m.time.gmtime())}
            elif path.startswith('repos/owner/repo/pulls?'):
                assert name not in ('issue_comment', 'pull_request_target')
                result = [*preceding, pr]
            elif path.endswith('/pulls/107'):
                result = pr
            else:
                raise AssertionError(path)
            return subprocess.CompletedProcess(args, 0, json.dumps(result).encode(), b'')

        monkeypatch.setattr(subprocess, 'run', gh)
        m.main()

    return pr, states, timeline, main


@pytest.mark.parametrize('kind,failure', [
    ('plan-edit', 429), ('comment-delete', 429), ('comment-edit', 'interrupt'), ('plan-edit', 403),
])
def test_webhook_revokes_old_success_before_evidence_read(live_statuses, monkeypatch, kind, failure):
    pr, states, timeline, main = live_statuses
    if kind == 'plan-edit':
        pr['body'] = BODY.replace('刷新后', '重新登录后')
        event = dict(action='edited', pull_request=pr, changes=dict(body={'from': BODY}))
        # The new plan or its associated preview cannot yet be validated.
        fail_at = '/compare/'
        name = 'pull_request_target'
    else:
        previous = f'/preview-accept {pr["head"]["sha"]} 42 {m.test_plan(BODY)}\n此前签收通过'
        event = {
            'action': 'edited' if kind == 'comment-edit' else 'deleted',
            'issue': {'number': 107, 'pull_request': {}},
            'comment': {'body': '已撤回签收' if kind == 'comment-edit' else previous},
            'changes': {'body': {'from': previous}} if kind == 'comment-edit' else {},
        }
        name = 'issue_comment'
        fail_at = '/issues/107/comments'
        monkeypatch.setattr(m, 'classify', lambda *_: m.POLICY['Decision'](True, 'manual'))
        monkeypatch.setattr(m.API, 'classification_label', lambda *_: None)
    with pytest.raises({429: m.RateLimitExceeded, 403: RuntimeError, 'interrupt': KeyboardInterrupt}[failure]):
        main(name, event, failure=failure, fail_at=fail_at)
    assert states[m.ACCEPT] == 'pending'
    assert {state for phase, _, state in timeline if phase == 'read-fail'} == {'pending'}


def test_plan_change_revokes_before_target_refresh(live_statuses):
    pr, states, timeline, main = live_statuses
    pr['body'] = BODY.replace('刷新后', '重新登录后')
    event = dict(action='edited', pull_request=pr, changes=dict(body={'from': BODY}))
    with pytest.raises(m.RateLimitExceeded):
        main('pull_request_target', event, fail_at='/pulls/107')
    assert states[m.ACCEPT] == 'pending'
    assert timeline[0] == ('write', m.ACCEPT, 'pending')


def test_scheduled_read_rate_limit_revokes_when_write_is_available(live_statuses):
    _, states, timeline, main = live_statuses
    with pytest.raises(m.RateLimitExceeded):
        main('workflow_dispatch', {}, fail_at='/compare/')
    assert states[m.ACCEPT] == 'pending'
    assert timeline[-1] == ('write', m.ACCEPT, 'pending')


@pytest.mark.parametrize('kind', ['title-only', 'same-plan', 'different-head-comment'])
def test_no_evidence_change_does_not_force_status_write(live_statuses, kind):
    pr, states, timeline, main = live_statuses
    if kind == 'title-only':
        name = 'pull_request_target'
        event = dict(action='edited', pull_request=pr, changes=dict(title={'from': '旧标题'}))
    elif kind == 'same-plan':
        name = 'pull_request_target'
        pr['body'] = '新增说明\n' + BODY
        event = dict(action='edited', pull_request=pr, changes=dict(body={'from': BODY}))
    else:
        name = 'issue_comment'
        event = dict(action='deleted', issue={'number': 107, 'pull_request': {}},
                     comment={'body': f'/preview-accept {"f" * 40} 42 {m.test_plan(BODY)}'})
    with pytest.raises(m.RateLimitExceeded):
        main(name, event, fail_at='/pulls/107')
    assert states == {m.PLAN: 'success', m.ACCEPT: 'success'}
    assert all(phase != 'write' for phase, _, _ in timeline)


def test_complete_write_outage_reports_stale_status_without_trying_to_grant_success(live_statuses, tmp_path):
    pr, states, timeline, main = live_statuses
    pr['body'] = BODY.replace('刷新后', '重新登录后')
    event = dict(action='edited', pull_request=pr, changes=dict(body={'from': BODY}))
    with pytest.raises(m.RateLimitExceeded):
        main('pull_request_target', event, fail_at='/pulls/107', fail_write=True)
    assert states[m.ACCEPT] == 'success'
    assert timeline and all(entry == ('write', m.ACCEPT, 'pending') for entry in timeline)
    assert '需人工阻止合并' in (tmp_path / 'summary').read_text()


def test_comment_head_unavailable_never_uses_sha_from_comment(live_statuses, tmp_path):
    _, _, timeline, main = live_statuses
    event = dict(action='deleted', issue={'number': 107, 'pull_request': {}},
                 comment={'body': f'/preview-accept {"a" * 40} 42 {m.test_plan(BODY)}'})
    with pytest.raises(m.RateLimitExceeded):
        main('issue_comment', event, fail_at='/pulls/107')
    assert all(phase != 'write' for phase, _, _ in timeline)
    assert '无法读取受信当前提交' in (tmp_path / 'summary').read_text()


@pytest.mark.parametrize('failure', [429, 'interrupt'])
def test_aborted_full_scan_revokes_later_unchecked_success(live_statuses, failure):
    pr, states, timeline, main = live_statuses
    first = dict(pr, number=61, head=dict(pr['head'], sha='d' * 40))
    # The invalidation event did not reach this run. The later PR still holds
    # both successes, but its changed plan has not been checked.
    pr['body'] = BODY.replace('刷新后', '重新登录后')
    with pytest.raises(m.RateLimitExceeded if failure == 429 else KeyboardInterrupt):
        main('workflow_dispatch', {}, failure=failure, fail_at='/pulls/61', preceding=[first])
    assert states[m.ACCEPT] == 'pending'
    assert ('write', m.ACCEPT, 'pending') in timeline


def test_aborted_full_scan_does_not_repeat_writes_for_already_blocked_heads(live_statuses):
    pr, states, timeline, main = live_statuses
    first = dict(pr, number=61, head=dict(pr['head'], sha='d' * 40))
    states[m.ACCEPT] = 'pending'
    with pytest.raises(m.RateLimitExceeded):
        main('workflow_dispatch', {}, fail_at='/pulls/61', preceding=[first])
    assert [entry for entry in timeline if entry[0] == 'write'] == [('write', m.ACCEPT, 'pending')]


def test_aborted_full_scan_reports_unchecked_heads_when_writes_also_rate_limit(live_statuses, tmp_path):
    pr, states, timeline, main = live_statuses
    first = dict(pr, number=61, head=dict(pr['head'], sha='d' * 40))
    with pytest.raises(m.RateLimitExceeded):
        main('workflow_dispatch', {}, fail_at='/pulls/61', preceding=[first], fail_write=True)
    assert states[m.ACCEPT] == 'success'
    assert [entry for entry in timeline if entry[0] == 'write'] == [('write', m.ACCEPT, 'pending')]
    assert '#61, #107 的旧验收' in (tmp_path / 'summary').read_text()


@pytest.mark.parametrize('kind', ['plan-edit', 'comment-delete'])
def test_known_invalidation_only_reconciles_target_and_is_not_written_twice(live_statuses, kind):
    pr, states, timeline, main = live_statuses
    first = dict(pr, number=61, head=dict(pr['head'], sha='d' * 40))
    if kind == 'plan-edit':
        pr['body'] = BODY.replace('刷新后', '重新登录后')
        name = 'pull_request_target'
        event = dict(action='edited', pull_request=pr, changes=dict(body={'from': BODY}))
    else:
        name = 'issue_comment'
        event = dict(action='deleted', issue={'number': 107, 'pull_request': {}},
                     comment={'body': f'/preview-accept {pr["head"]["sha"]} 42 {m.test_plan(BODY)}'})
    with pytest.raises(m.RateLimitExceeded):
        main(name, event, fail_at='/compare/', preceding=[first])
    assert states[m.ACCEPT] == 'pending'
    assert {state for phase, _, state in timeline if phase == 'read-fail'} == {'pending'}
    assert [phase for phase, *_ in timeline] == ['write', 'read-fail', 'read-fail', 'read-fail']


@pytest.fixture
def signature_event(api):
    pr = pull()
    pr['head']['repo'] = pr['base']['repo'] = {'full_name': api.repo}
    actor = dict(login='writer', id=48, type='User')
    comment = dict(id=9, user=actor, created_at='2026-12-31T01:00:00Z', updated_at='2026-12-31T01:00:00Z',
                   issue_url=f'https://api.github.com/repos/{api.repo}/issues/107',
                   body=f'/preview-accept {pr["head"]["sha"]} 42 {m.test_plan(BODY)}\n实际测试结果均符合预期')
    event = dict(action='created', repository=pr['base']['repo'], issue=dict(number=107, pull_request={}),
                 comment=comment, sender=actor)
    records = {'/pulls/107': pr, '/issues/comments/9': deepcopy(comment),
               '/collaborators/writer/permission': {'permission': 'write'},
               '/actions/runs/20': {'created_at': m.time.strftime('%Y-%m-%dT%H:%M:%SZ', m.time.gmtime())}}
    api.get.side_effect = lambda path, **kwargs: records[path]
    return event, records


@pytest.mark.parametrize('reason', ['ordinary', 'format', 'issue', 'non-writer', 'bot',
                                    'wrong-pr', 'changed', 'wrong-head', 'stale'])
def test_rejected_comment_never_reconciles_or_lists_prs(api, signature_event, monkeypatch, reason):
    event, records = signature_event
    if reason == 'ordinary':
        event['comment']['body'] = '一般讨论'
    elif reason == 'format':
        event['comment']['body'] = '/preview-accept something'
    elif reason == 'issue':
        del event['issue']['pull_request']
    elif reason == 'non-writer':
        records['/collaborators/writer/permission']['permission'] = 'read'
    elif reason == 'bot':
        event['sender']['type'] = 'Bot'
    elif reason == 'wrong-pr':
        records['/issues/comments/9']['issue_url'] += '2'
    elif reason == 'changed':
        records['/issues/comments/9']['body'] = 'edited'
    elif reason == 'wrong-head':
        records['/pulls/107']['head']['sha'] = 'a' * 40
    else:
        records['/actions/runs/20']['created_at'] = '2001-01-01T00:00:00Z'
    reconcile = Mock()
    monkeypatch.setattr(m, 'reconcile_rows', reconcile)
    m.reconcile_event(api, 'issue_comment', event, [])
    reconcile.assert_not_called()
    api.pages.assert_not_called()
    api.status.assert_not_called()
    if reason in {'ordinary', 'format', 'issue', 'bot'}:
        api.get.assert_not_called()


def test_comment_preflight_read_only_and_permission_rechecked(api, signature_event, monkeypatch, tmp_path):
    event, records = signature_event
    source, output = tmp_path / 'event.json', tmp_path / 'output'
    source.write_text(json.dumps(event))
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'issue_comment')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(source))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setattr(m, 'API', lambda: api)
    monkeypatch.setattr(sys, 'argv', ['pr-preview-acceptance.py', '--check-comment'])
    reconcile = Mock()
    monkeypatch.setattr(m, 'reconcile_rows', reconcile)
    m.main()
    assert output.read_text() == 'authorized=true\n'
    reconcile.assert_not_called()
    api.status.assert_not_called()
    monkeypatch.setattr(sys, 'argv', ['pr-preview-acceptance.py'])
    records['/collaborators/writer/permission']['permission'] = 'read'
    m.main()
    reconcile.assert_not_called()
    records['/collaborators/writer/permission']['permission'] = 'write'
    m.main()
    reconcile.assert_called_once_with(api, [records['/pulls/107']], [], None)
    api.pages.assert_not_called()


def test_late_withdrawal_only_invalidates_old_signature(api, signature_event, monkeypatch):
    event, records = signature_event
    event.update(action='edited', changes={'body': {'from': event['comment']['body']}})
    event['comment']['body'] = '已撤回'
    records['/actions/runs/20']['created_at'] = '2001-01-01T00:00:00Z'
    reconcile = Mock()
    monkeypatch.setattr(m, 'reconcile_rows', reconcile)
    m.reconcile_event(api, 'issue_comment', event, [])
    reconcile.assert_not_called()
    api.status.assert_called_once()
    assert api.status.call_args.args[:3] == (records['/pulls/107']['head']['sha'], m.ACCEPT, 'pending')
