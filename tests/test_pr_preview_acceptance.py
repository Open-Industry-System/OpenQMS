import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('acceptance', Path(__file__).parents[1] / 'scripts/pr-preview-acceptance.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
BODY = '''<!-- preview-test-plan:start -->
### 影响范围
质量报告列表与 Viewer 只读权限。
### 验收步骤
| 检查项 | 操作步骤 | 预期结果 |
| --- | --- | --- |
| 列表筛选 | Viewer 登录后筛选报告状态 | 仅显示符合状态的报告 |
### 权限与回归
使用 Viewer 尝试修改，预期拒绝；刷新后筛选结果一致。
<!-- preview-test-plan:end -->'''


def test_valid_plan_digest_changes_with_plan_but_not_description():
    assert m.test_plan(BODY) == m.test_plan('改动说明\n' + BODY)
    assert m.test_plan(BODY) != m.test_plan(BODY.replace('刷新后', '重新登录后'))


@pytest.mark.parametrize('body', [None, '', BODY.replace('Viewer', '请填写'), BODY.replace('列表筛选', 'TODO'), BODY.replace('操作步骤', '预期结果'), BODY.replace('### 权限与回归', '### 其他内容'), BODY.replace('Viewer 登录后筛选报告状态', ''), BODY + BODY, BODY.replace('| 列表筛选 | Viewer 登录后筛选报告状态 | 仅显示符合状态的报告 |', '')])
def test_invalid_plans(body):
    with pytest.raises(ValueError):
        m.test_plan(body)


def comment(**changes):
    result = dict(user=dict(login='alice', type='User'), body='/preview-accept abc 1 digest\n实际通过，截图在报告附件中。', created_at='2026-11-16T01:01:00Z')
    result.update(changes)
    return result


def test_human_confirmation_current_and_author_policy():
    args = ('/preview-accept abc 1 digest', '2026-11-16T01:00:00Z', 'alice', 'write')
    assert m.accepted(comment(), *args)
    assert not m.accepted(comment(), *args, independent=True)
    assert m.accepted(comment(user=dict(login='bob', type='User')), *args, independent=True)


@pytest.mark.parametrize('change,permission', [({'user': dict(login='bot', type='Bot')}, 'admin'), ({}, 'read'), ({'created_at': '2026-11-16T00:00:00Z'}, 'write'), ({'body': '/preview-accept abc 1 digest'}, 'write'), ({'body': '/preview-accept old 1 digest\n实际通过，截图在附件中'}, 'write'), ({'body': '> /preview-accept abc 1 digest\n实际通过，截图在附件中'}, 'write')])
def test_false_confirmations(change, permission):
    assert not m.accepted(comment(**change), '/preview-accept abc 1 digest', '2026-11-16T01:00:00Z', 'alice', permission)


def test_deleted_confirmation_and_changed_plan_revoke_success():
    class Fake:
        repo = 'owner/repo'
        def __init__(self):
            self.statuses = []
            self.comments = []
        def notice(self, *args, **kwargs):
            pass
        def status(self, sha, context, state, description):
            self.statuses.append((context, state))
        def pages(self, path):
            return [] if path.endswith('/timeline') else self.comments
        def get(self, path):
            if '/permission' in path:
                return {'permission': 'write'}
            return pr
    pr = dict(number=7, state='open', head={'sha': 'a'*40}, merge_commit_sha='b'*40, user={'login': 'alice'}, body=BODY)
    api = Fake()
    original = m.publication
    m.publication = lambda *_: dict(id=42, repository={'full_name': 'owner/repo'}, updated_at='2026-11-16T01:00:00Z')
    try:
        cmd = f'/preview-accept {"a"*40} 42 {m.test_plan(BODY)}'
        api.comments = [comment(body=cmd + '\n所有测试通过，具体结果见截图链接。')]
        m.reconcile(api, pr, [])
        assert api.statuses[-1] == (m.ACCEPT, 'success')
        api.comments = []
        m.reconcile(api, pr, [])
        assert api.statuses[-1] == (m.ACCEPT, 'pending')
        assert (m.PLAN, 'success') in api.statuses[-3:]
        api.comments = [comment(body=cmd + '\n所有测试通过，具体结果见截图链接。')]
        pr['body'] = BODY.replace('刷新后', '重新登录后')
        m.reconcile(api, pr, [])
        assert (m.ACCEPT, 'pending') in api.statuses[-3:]
        assert api.statuses[-1] != (m.ACCEPT, 'success')
    finally:
        m.publication = original


def test_publication_requires_trusted_success_and_exact_merge(monkeypatch):
    import io
    import json
    import zipfile
    pr = dict(number=7, head={'sha': 'a'*40}, merge_commit_sha='b'*40)
    receipt = dict(repository='owner/repo', pr=7, head='a'*40, sha='b'*40)
    run = dict(id=42, event='workflow_run', head_branch='main', path='.github/workflows/oracle-deploy.yml')
    class Fake:
        repo = 'owner/repo'
        def get(self, path, raw=False):
            if not path:
                return {'default_branch': 'main'}
            if path.startswith('/actions/workflows/'):
                return {'workflow_runs': [run]}
            if path.endswith('/zip'):
                out = io.BytesIO()
                with zipfile.ZipFile(out, 'w') as archive:
                    archive.writestr('preview-publication.json', json.dumps(receipt))
                return out.getvalue()
            return {'total_count': 1, 'artifacts': [dict(id=9, name='preview-publication', expired=False)]}
    assert m.publication(Fake(), pr) == run
    receipt['sha'] = 'c'*40
    assert m.publication(Fake(), pr) is None
    receipt['sha'] = 'b'*40
    run['head_branch'] = 'feature'
    assert m.publication(Fake(), pr) is None


def test_reopened_pr_cannot_reuse_deleted_preview(monkeypatch):
    class Fake:
        repo = 'owner/repo'
        def __init__(self):
            self.statuses = []
        def notice(self, *args, **kwargs):
            pass
        def status(self, sha, context, state, message):
            self.statuses.append((context, state))
        def pages(self, path):
            if path.endswith('/comments'):
                return []
            assert path.endswith('/timeline')
            return [dict(event='reopened', created_at='2026-11-16T02:00:00Z')]
    monkeypatch.setattr(m, 'publication', lambda *_: dict(id=42, repository={'full_name': 'owner/repo'}, updated_at='2026-11-16T01:00:00Z'))
    pr = dict(number=7, head={'sha': 'a'*40}, body=BODY)
    api = Fake()
    summary = []
    m.reconcile(api, pr, summary)
    assert all(state != 'success' for context, state in api.statuses if context == m.ACCEPT)
    assert '等待' in summary[0]


def test_notification_upsert_only_owns_bot_comment(monkeypatch):
    import json
    import subprocess
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    api = m.API()
    comments = [dict(id=1, body=m.NOTICE + '\nforged', user=dict(login='alice', type='User'))]
    monkeypatch.setattr(api, 'pages', lambda _: comments)
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda args, **kw: calls.append((args, json.loads(kw['input']))))
    body = m.NOTICE + '\nready'
    api.notice(7, body)
    assert 'POST' in calls[-1][0]
    assert calls[-1][1] == {'body': body}
    comments.append(dict(id=2, body=body, user=dict(login='github-actions[bot]', type='Bot')))
    api.notice(7, body)
    assert len(calls) == 1  # No edit and no recursive event for unchanged notices.
    api.notice(7, body + '\nupdated')
    assert 'PATCH' in calls[-1][0] and calls[-1][0][-3].endswith('/issues/comments/2')
    comments.append(dict(id=3, body=body, user=dict(login='github-actions[bot]', type='Bot')))
    with pytest.raises(ValueError, match='Duplicate'):
        api.notice(7, body)


def test_no_waiting_comment_before_first_publication(monkeypatch):
    import subprocess
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    api = m.API()
    monkeypatch.setattr(api, 'pages', lambda _: [])
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected comment'))
    api.notice(7, 'pending', create=False)


@pytest.mark.parametrize('merged', [False, True])
def test_cleanup_success_informs_merged_and_closed_prs(monkeypatch, merged):
    class Fake:
        repo = 'owner/repo'
        def get(self, path):
            return dict(state='closed', merged=merged)
        def notice(self, number, body):
            self.body = body
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = Fake()
    m.cleanup_notice(api, 7, 'success')
    assert '预览资源已释放' in api.body and '测试地址已停用' in api.body
    assert '/actions/runs/42' in api.body
    m.cleanup_notice(api, 7, 'failure')
    assert '清理未完成' in api.body and '不能确认资源已释放' in api.body
    api.get = lambda _: dict(state='open')
    with pytest.raises(ValueError, match='reopened'):
        m.cleanup_notice(api, 7, 'success')


def test_notification_and_cleanup_workflow_security():
    root = Path(__file__).parents[1]
    notification = (root / '.github/workflows/pr-preview-acceptance.yml').read_text()
    cleanup = (root / '.github/workflows/oracle-preview-cleanup.yml').read_text()
    assert "github.event.sender.login != 'github-actions[bot]'" in notification
    assert 'types: [closed]' in cleanup
    assert 'ORACLE_AUTODEPLOY_ENABLED' not in cleanup
    assert 'always() && steps.cleanup.outcome' in cleanup
    assert cleanup.index('deploy-oracle-preview.py --cleanup') < cleanup.index('--cleanup-result')


def test_automatic_notice_lifecycle_never_reports_old_success_during_new_deploy(monkeypatch):
    monkeypatch.setenv('GITHUB_RUN_ID', '77')
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    sha = 'a' * 40
    merge = 'b' * 40
    pr = dict(number=7, state='open', merge_commit_sha=merge, head=dict(sha=sha, repo=dict(full_name='owner/repo')), body=BODY, user=dict(login='alice'))
    run = dict(id=77, status='in_progress', conclusion=None, path='.github/workflows/oracle-deploy.yml', event='workflow_run', updated_at='2026-11-17T01:00:00Z', repository=dict(full_name='owner/repo'))
    class Fake:
        repo = 'owner/repo'
        def __init__(self):
            self.body = None
            self.changes = []
        def get(self, path):
            if '/actions/runs/' in path:
                return run
            return pr
        def pages(self, path):
            if path.endswith('/comments') and self.body:
                return [dict(body=self.body, user=dict(login='github-actions[bot]', type='Bot'))]
            return []
        def notice(self, number, body, **kw):
            self.body = body
            self.changes.append(body)
        def status(self, *args):
            pass
    api = Fake()
    m.deployment_notice(api, 7, merge, 'started')
    assert '正在部署' in api.body and '/actions/runs/77' in api.body
    initial = api.body
    # No success artifact is consulted while a newer deployment is in progress.
    monkeypatch.setattr(m, 'publication', lambda *_: pytest.fail('old receipt used during deploy'))
    m.reconcile(api, pr, [])
    assert api.body == initial
    run.update(status='completed', conclusion='failure')
    m.reconcile(api, pr, [])
    assert '部署未完成' in api.body and '已就绪' not in api.body
    run.update(conclusion='success')
    monkeypatch.setattr(m, 'publication', lambda *_: run)
    m.reconcile(api, pr, [])
    assert '测试环境已就绪' in api.body and '/preview-accept' in api.body
    # A stale failure from an old merge cannot overwrite current readiness.
    m.deployment_notice(api, 7, 'c'*40, 'failure')
    assert '测试环境已就绪' in api.body
    pr['state'] = 'closed'
    m.cleanup_notice(api, 7, 'success')
    released = api.body
    assert '资源已释放' in released
    m.deployment_notice(api, 7, merge, 'failure')
    assert api.body == released


def test_deployment_begin_and_failure_are_wired_around_secret_use():
    workflow = (Path(__file__).parents[1] / '.github/workflows/oracle-deploy.yml').read_text()
    assert workflow.index('Restore trusted source before') < workflow.index('--deployment-result started')
    assert workflow.index('--deployment-result started') < workflow.index('Prepare pinned SSH identity')
    assert workflow.index('Remove runner credentials') < workflow.index('--deployment-result failure')
    assert "steps.preview-start.outcome == 'success'" in workflow


@pytest.mark.parametrize('name', ['pr-preview-acceptance', 'oracle-deploy', 'oracle-preview-cleanup'])
def test_pr_notification_permissions(name):
    from yaml import safe_load
    config = safe_load((Path(__file__).parents[1] / f'.github/workflows/{name}.yml').read_text())
    permissions = config['jobs']['deploy']['permissions'] if name == 'oracle-deploy' else config['permissions']
    if name == 'pr-preview-acceptance':
        assert permissions == {}
        permissions = config['jobs']['reconcile']['permissions']
    assert permissions['pull-requests'] == 'write'
    assert permissions['issues'] == 'read'
    assert permissions['contents'] == 'read'
    if name == 'oracle-deploy':
        assert config['permissions']['pull-requests'] == 'read'


@pytest.mark.parametrize(('body', 'expected'), [(BODY, 'success'), ('', 'failure')])
def test_metadata_error_preserves_plan_result_and_blocks_acceptance(monkeypatch, tmp_path, body, expected):
    from unittest.mock import Mock
    import sys

    pr = dict(number=42, head={'sha': 'a' * 40}, body=body, state='open',
              base={'ref': 'main', 'sha': 'b' * 40})
    api = Mock(repo='owner/repo')
    api.get.return_value = pr
    api.latest_statuses.return_value = {}
    api.pages.side_effect = [[pr], PermissionError('metadata unavailable')]
    api.notice.side_effect = [None, PermissionError('metadata unavailable')]
    monkeypatch.setattr(m, 'API', lambda: api)
    monkeypatch.setattr(sys, 'argv', ['pr-preview-acceptance.py'])
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(tmp_path / 'summary'))
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')

    with pytest.raises(RuntimeError, match='协调失败'):
        m.main()

    states = {context: state for (_, context, state, _), _kwargs in api.status.call_args_list}
    assert states == {m.PLAN: expected, m.ACCEPT: 'pending'}
    assert 'metadata unavailable' in (tmp_path / 'summary').read_text()


SHARED_BODY = BODY.replace(
    '| 检查项 | 操作步骤 | 预期结果 |',
    '| 编号 | 检查项 | 环境 | 角色 | 场景 | 操作步骤 | 预期结果 |',
).replace('| --- | --- | --- |', '| --- | --- | --- | --- | --- | --- | --- |').replace(
    '| 列表筛选 |', '| report-read | 列表筛选 | public | viewer | read-only |',
)


@pytest.fixture
def shared_receipt_api():
    import io
    import json
    import zipfile

    repo = 'owner/repo'
    pr = dict(number=45, state='open', head={'sha': 'a'*40, 'repo': {'full_name': repo}},
              merge_commit_sha='b'*40, body=SHARED_BODY, user={'login': 'alice'})
    run = dict(id=42, event='schedule', head_branch='main', status='completed',
               conclusion='success', path='.github/workflows/oracle-shared-test.yml',
               repository={'full_name': repo}, updated_at='2026-11-16T01:00:00Z')
    receipt = dict(repository=repo, pr=pr['number'], head=pr['head']['sha'],
                   sha=pr['merge_commit_sha'], queue_lease='c'*32, plan=m.test_plan(SHARED_BODY),
                   expires_at=m.epoch('2026-11-16T03:00:00Z'))

    class Fake:
        def __init__(self):
            self.repo = repo
            self.receipt = receipt
            self.run = run
            self.pr = pr
            self.comments = []
            self.timeline = []
            self.notices = []
            self.statuses = []

        def shared_get(self, path, raw=False):
            return self.get(path, raw)

        def get(self, path, raw=False):
            if path == '':
                return {'default_branch': 'main'}
            if path == '/actions/artifacts?name=shared-test-publication&per_page=100&page=1':
                return {'artifacts': [dict(id=9, name='shared-test-publication', expired=False,
                                            workflow_run={'id': 42, 'head_branch': 'main'})]}
            if path == '/actions/artifacts/9/zip':
                assert raw
                output = io.BytesIO()
                with zipfile.ZipFile(output, 'w') as archive:
                    archive.writestr('preview-publication.json', json.dumps(self.receipt))
                return output.getvalue()
            if path == '/actions/runs/42':
                return self.run
            if path == '/collaborators/alice/permission':
                return {'permission': 'write'}
            if path == '/pulls/45':
                return self.pr
            pytest.fail(f'unexpected API request: {path}')

        def pages(self, path):
            if path == '/issues/45/comments':
                return self.comments
            if path == '/issues/45/timeline':
                return self.timeline
            pytest.fail(f'unexpected API request: {path}')

        def notice(self, number, body, create=True, *, replace_if=None):
            assert number == 45
            if replace_if is not None and not any(replace_if(text) for text in m.bot_notices(self, number)):
                return
            self.notices.append(body)
            self.comments = [c for c in self.comments if c['user']['login'] != 'github-actions[bot]']
            self.comments.append(dict(user=dict(login='github-actions[bot]', type='Bot'), body=body))

        def status(self, sha, context, state, description):
            assert sha == self.pr['head']['sha']
            self.statuses.append((context, state))

    return Fake()


def test_shared_history_reused_across_prs_but_not_across_runs(monkeypatch, shared_receipt_api):
    from collections import Counter

    source = shared_receipt_api
    monkeypatch.setenv('GITHUB_REPOSITORY', source.repo)
    calls = Counter()

    def get(path, raw=False):
        calls[path] += 1
        return source.get(path, raw)

    api = m.API()
    monkeypatch.setattr(api, 'get', get)
    lease = source.receipt['queue_lease']
    listing = '/actions/artifacts?name=shared-test-publication&per_page=100&page=1'
    other = dict(source.pr, number=46)
    assert m.publication(api, other, queue_lease=lease) is None
    assert m.publication(api, source.pr, queue_lease=lease)['shared_test'] == source.receipt
    assert m.publication(api, source.pr, queue_lease='d' * 32) is None
    changed = dict(source.pr, body=SHARED_BODY.replace('刷新后', '重新登录后'))
    assert m.publication(api, changed, queue_lease=lease) is None
    assert calls == Counter(['', listing, '/actions/runs/42', '/actions/artifacts/9/zip'])

    # A live deployment check must still query GitHub even for a known run ID.
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    marker = m.deployment_marker(source.pr['head']['sha'], 42)
    monkeypatch.setattr(m, 'bot_notices', lambda *_: [marker])
    assert m.latest_notified_deployment(api, source.pr)['id'] == 42
    assert calls['/actions/runs/42'] == 2

    fresh = m.API()
    monkeypatch.setattr(fresh, 'get', get)
    source.receipt['queue_lease'] = 'd' * 32
    assert m.publication(fresh, source.pr, queue_lease=lease) is None
    assert calls[listing] == calls['/actions/artifacts/9/zip'] == 2


def test_shared_history_does_not_retain_failed_or_oversized_downloads(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    api = m.API()
    path = '/actions/artifacts/9/zip'
    get = Mock(side_effect=[OSError('download failed'), b'x' * 9000, b'retried'])
    monkeypatch.setattr(api, 'get', get)
    with pytest.raises(OSError):
        api.shared_get(path, raw=True)
    assert len(api.shared_get(path, raw=True)) == 9000
    assert api.shared_get(path, raw=True) == b'retried'


def test_rate_limit_retries_only_rejected_requests(monkeypatch):
    import subprocess
    import time
    from unittest.mock import Mock

    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_SERVER_URL', 'https://github.com')
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    limited = subprocess.CalledProcessError(1, 'gh', stderr=b'gh: API rate limit exceeded for installation. (HTTP 403)')
    denied = subprocess.CalledProcessError(1, 'gh', stderr=b'gh: Resource not accessible (HTTP 403)')
    run = Mock(side_effect=[limited, subprocess.CompletedProcess([], 0, b'{}'), limited, None, denied])
    sleep = Mock()
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(time, 'sleep', sleep)
    api = m.API()
    assert api.get('/pulls/45') == {}
    api.status('a' * 40, m.ACCEPT, 'pending', '检查中')
    assert run.call_args_list[2] == run.call_args_list[3]
    with pytest.raises(subprocess.CalledProcessError):
        api.get('/pulls/46')
    assert run.call_count == 5
    assert sleep.call_count == 2


def test_persistent_rate_limit_stops_reconciliation(monkeypatch):
    import subprocess
    import sys
    import time
    from unittest.mock import Mock

    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setattr(sys, 'argv', ['pr-preview-acceptance.py'])
    monkeypatch.setattr(m.API, 'pages', lambda *_: [dict(number=n, head={'sha': 'a' * 40}) for n in (45, 46)])
    status = Mock()
    monkeypatch.setattr(m.API, 'status', status)
    monkeypatch.setattr(m, 'route_acceptance', lambda api, pr, summary: api.get('/actions/runs/42'))
    run = Mock(side_effect=subprocess.CalledProcessError(1, 'gh', stderr=b'gh: Too Many Requests (HTTP 429)'))
    sleep = Mock()
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(time, 'sleep', sleep)
    with pytest.raises(m.RateLimitExceeded):
        m.main()
    assert run.call_count == 3
    assert [args[0] for args, _ in sleep.call_args_list] == [60, 120]
    status.assert_not_called()


@pytest.mark.parametrize('event', ['schedule', 'workflow_dispatch', 'workflow_run'])
def test_shared_publication_is_bound_to_current_plan_and_lease(shared_receipt_api, event):
    api = shared_receipt_api
    api.run['event'] = event
    receipt = api.receipt
    assert m.publication(api, api.pr, queue_lease=receipt['queue_lease'])['shared_test'] == receipt
    assert m.publication(api, api.pr, queue_lease='d'*32) is None
    api.pr['body'] = SHARED_BODY.replace('刷新后', '重新登录后')
    assert m.publication(api, api.pr, queue_lease=receipt['queue_lease']) is None


@pytest.mark.parametrize('change', [
    {'event': 'pull_request'}, {'head_branch': 'feature'}, {'conclusion': 'failure'},
    {'status': 'in_progress'}, {'path': '.github/workflows/oracle-deploy.yml'},
])
def test_shared_publication_requires_approved_workflow_run(shared_receipt_api, change):
    api = shared_receipt_api
    api.run.update(change)
    assert m.publication(api, api.pr, queue_lease=api.receipt['queue_lease']) is None


def test_shared_publication_requires_recognized_test_site(shared_receipt_api):
    api = shared_receipt_api
    api.receipt['url'] = 'https://unrelated.example'
    with pytest.raises(ValueError, match='Invalid shared test publication URL'):
        m.publication(api, api.pr, queue_lease=api.receipt['queue_lease'])


def test_shared_acceptance_rejects_stale_lease_and_accepts_after_legacy_deadline(shared_receipt_api):
    api = shared_receipt_api
    receipt = api.receipt
    run = m.publication(api, api.pr, queue_lease=receipt['queue_lease'])
    command = m.acceptance_command(api.pr, run, receipt['plan'])
    assert command.endswith(' ' + receipt['queue_lease'])
    stale = command.rsplit(' ', 1)[0] + ' ' + 'd'*32
    api.comments = [comment(body=stale + '\nreport-read: 通过\n操作与报告状态均符合预期。')]
    assert m.verified_acceptance(api, api.pr, run, receipt['plan']) is None
    api.comments = [comment(body=command + '\nreport-read: 通过\n操作与报告状态均符合预期。')]
    assert m.verified_acceptance(api, api.pr, run, receipt['plan']) == api.comments[0]
    api.comments[0]['updated_at'] = '2026-11-16T03:00:00Z'
    assert m.verified_acceptance(api, api.pr, run, receipt['plan']) == api.comments[0]
    assert m.verified_acceptance(api, api.pr, run, receipt['plan'],
                                 released_at=m.epoch('2026-11-16T02:59:00Z')) is None


def test_shared_release_keeps_timely_confirmation_without_republishing_url(monkeypatch, shared_receipt_api):
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    api = shared_receipt_api
    receipt = api.receipt
    run = m.publication(api, api.pr)
    command = m.acceptance_command(api.pr, run, receipt['plan'])
    api.comments = [comment(body=command + '\nreport-read: 通过\n操作与报告状态均符合预期。')]
    slot = dict(pr=api.pr['number'], head=receipt['head'], merge=receipt['sha'],
                plan=receipt['plan'], lease=receipt['queue_lease'], outcome='passed')
    m.shared_test_released_notice(api, slot)
    m.shared_test_released_notice(api, slot)
    assert len(api.notices) == 1
    assert m.SHARED_TEST_URL not in api.notices[0]
    assert '共享测试位已清理' in api.notices[0]
    m.reconcile(api, api.pr, [])
    assert api.statuses[-1] == (m.ACCEPT, 'success')
    assert len(api.notices) == 1
    api.comments = [c for c in api.comments if c['user']['type'] == 'Bot']
    m.reconcile(api, api.pr, [])
    assert dict(api.statuses)[m.ACCEPT] == 'pending'
    assert len(api.notices) == 1


@pytest.mark.parametrize('repo,run_id,has_log', [
    ('owner/repo', '42', True),
    ('other/repo', '42', False),
    ('owner/repo', '42) [untrusted](https://example.invalid', False),
    ('owner/repo', None, False),
])
def test_shared_deploy_failure_notice_distinguishes_failed_release(monkeypatch, shared_receipt_api,
                                                                repo, run_id, has_log):
    monkeypatch.setenv('GITHUB_REPOSITORY', repo)
    if run_id is None:
        monkeypatch.delenv('GITHUB_RUN_ID', raising=False)
    else:
        monkeypatch.setenv('GITHUB_RUN_ID', run_id)
    api = shared_receipt_api
    receipt = api.receipt
    slot = dict(pr=api.pr['number'], head=receipt['head'], merge=receipt['sha'],
                plan=receipt['plan'], lease=receipt['queue_lease'], outcome='deploy-failed')
    m.shared_test_released_notice(api, slot)
    m.shared_test_released_notice(api, slot)
    assert len(api.notices) == 1
    body = api.notices[0]
    assert '### 共享测试部署失败' in body
    assert '当前版本没有可用于验收的测试环境' in body
    assert '共享测试位已清理' not in body
    assert m.SHARED_TEST_URL not in body
    assert ('[工作流日志]' in body) is has_log
    if has_log:
        assert '[工作流日志](https://github.com/owner/repo/actions/runs/42)' in body
    assert m.shared_release_marker(api, api.pr, receipt['plan'])['outcome'] == 'deploy-failed'


def test_shared_url_only_appears_in_ready_notice(monkeypatch, shared_receipt_api):
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = shared_receipt_api
    run = m.publication(api, api.pr, shared=True)
    m.deployment_notice(api, api.pr['number'], api.receipt['sha'], 'started', shared=True)
    assert m.SHARED_TEST_URL not in api.notices[-1]
    body = m.ready_notice(api.pr, run, api.receipt['plan'])
    assert m.SHARED_TEST_URL in body and 'PR #45' in body
    assert api.receipt['queue_lease'] in body
    assert '等待人工验收' in body and '本轮验收截止' not in body
    assert 'report-read: <通过、失败或受阻>' in body


@pytest.mark.parametrize('origin', [m.SHARED_TEST_URL, m.MAC_SHARED_TEST_URL])
def test_shared_publication_updates_comment_in_the_deploy_run(monkeypatch, shared_receipt_api, origin):
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = shared_receipt_api
    if origin == m.MAC_SHARED_TEST_URL:
        api.receipt['url'] = origin
    api.run.update(status='in_progress', conclusion=None)
    m.deployment_notice(api, api.pr['number'], api.receipt['sha'], 'started', shared=True)
    assert m.publication(api, api.pr, shared=True) is None

    m.shared_publication_notice(api, api.receipt)

    assert len(api.notices) == 2
    assert '### 测试环境已就绪' in api.notices[-1]
    assert origin in api.notices[-1]
    assert f'/preview-accept {api.receipt["head"]} 42 {api.receipt["plan"]} {api.receipt["queue_lease"]}' in api.notices[-1]
    assert m.publication(api, api.pr, shared=True) is None


@pytest.mark.parametrize('change', ['head', 'merge', 'plan', 'retired', 'failed', 'other-workflow'])
def test_shared_publication_notice_refuses_invalid_release(monkeypatch, shared_receipt_api, change):
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = shared_receipt_api
    api.run.update(status='in_progress', conclusion=None)
    receipt = api.receipt.copy()
    m.deployment_notice(api, api.pr['number'], receipt['sha'], 'started', shared=True)
    if change == 'head':
        api.pr['head']['sha'] = 'd' * 40
    elif change == 'merge':
        api.pr['merge_commit_sha'] = 'd' * 40
    elif change == 'plan':
        api.pr['body'] = SHARED_BODY.replace('刷新后', '重新登录后')
    elif change == 'retired':
        m.shared_test_released_notice(api, dict(pr=receipt['pr'], head=receipt['head'],
                                               merge=receipt['sha'], plan=receipt['plan'],
                                               lease=receipt['queue_lease'], outcome='switched'))
    elif change == 'failed':
        api.run.update(status='completed', conclusion='failure')
    elif change == 'other-workflow':
        api.run['path'] = '.github/workflows/oracle-deploy.yml'

    count = len(api.notices)
    if change in {'failed', 'other-workflow'}:
        with pytest.raises(ValueError, match='notification source'):
            m.shared_publication_notice(api, receipt)
    else:
        m.shared_publication_notice(api, receipt)
    assert len(api.notices) == count
    assert m.SHARED_TEST_URL not in api.notices[-1]


@pytest.mark.parametrize('ending', ['closed', 'updated'])
def test_shared_release_removes_link_when_pr_is_closed_or_updated(shared_receipt_api, ending):
    import time

    api = shared_receipt_api
    receipt = api.receipt
    receipt['expires_at'] = int(time.time()) + 3600
    run = m.publication(api, api.pr, shared=True)
    m.shared_test_ready_notice(api, api.pr, run, receipt['plan'])
    assert m.SHARED_TEST_URL in api.notices[-1]

    if ending == 'closed':
        api.pr['state'] = 'closed'
    else:
        api.pr['head']['sha'] = 'd'*40
    api.pr['merge_commit_sha'] = 'e'*40  # A merge can replace the synthetic merge SHA.
    retired = dict(pr=api.pr['number'], head=receipt['head'], merge=receipt['sha'],
                   plan=receipt['plan'], lease=receipt['queue_lease'], outcome='superseded')
    m.shared_test_released_notice(api, {**retired, 'lease': 'f'*32})
    assert len(api.notices) == 1  # The old route can only be retired by its own lease.
    m.shared_test_released_notice(api, retired)
    assert '共享测试位已清理' in api.notices[-1]
    assert m.SHARED_TEST_URL not in api.notices[-1]
    assert '本轮验收已完成' not in api.notices[-1]


def test_shared_reconcile_never_writes_comments(monkeypatch, shared_receipt_api):
    import time

    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = shared_receipt_api
    api.receipt['expires_at'] = int(time.time()) + 3600
    m.deployment_notice(api, api.pr['number'], api.receipt['sha'], 'started', shared=True)
    for conclusion in ['success', 'failure']:
        api.run['conclusion'] = conclusion
        m.reconcile(api, api.pr, [])
    api.pr['body'] = ''
    m.reconcile(api, api.pr, [])
    assert len(api.notices) == 1  # Only the queue's initial deployment notice.


def test_shared_acceptance_rejects_release_before_reopen(shared_receipt_api):
    api = shared_receipt_api
    receipt = api.receipt
    run = m.publication(api, api.pr, queue_lease=receipt['queue_lease'])
    command = m.acceptance_command(api.pr, run, receipt['plan'])
    api.timeline = [dict(event='reopened', created_at='2026-11-16T01:01:15Z')]
    api.comments = [comment(body=command + '\nreport-read: 通过\n操作与报告状态均符合预期。',
                            created_at='2026-11-16T01:01:30Z')]
    assert m.verified_acceptance(api, api.pr, run, receipt['plan']) is None


def test_shared_d4_does_not_accept_viewer_or_provisioned_role_as_runtime_evidence():
    d4 = SHARED_BODY.replace('| report-read | 列表筛选 | public | viewer | read-only |',
                            '| body-deliver | 正常正文交付 | shared | field_qe | d4-deliver |')
    plan = m.parse_plan(d4)
    assert m.shared_blockers(plan, {'test_roles': ['field_qe', 'manager']}) == [
        'body-deliver：需要经核验的 Linux receiver 及浏览器交付回执',
    ]
    assert m.shared_blockers(m.parse_plan(SHARED_BODY), {}) == []
    assert m.shared_blockers(m.parse_plan(BODY), {})


def test_write_case_needs_issued_role():
    body = SHARED_BODY.replace('| public | viewer | read-only |',
                               '| shared | field_qe | write |')
    plan = m.parse_plan(body)
    assert m.shared_blockers(plan, {'test_roles': ['manager']})
    assert not m.shared_blockers(plan, {'test_roles': ['field_qe']})


def test_d4_acceptance_requires_trusted_current_artifact_and_timely_human_comment(shared_receipt_api, monkeypatch):
    import io
    import json
    import zipfile

    api = shared_receipt_api
    api.pr['body'] = SHARED_BODY.replace('| report-read | 列表筛选 | public | viewer | read-only |',
                                       '| body-deliver | 正常正文交付 | shared | field_qe | d4-deliver |')
    receipt = api.receipt
    receipt.update(plan=m.test_plan(api.pr['body']), test_roles=['field_qe'])
    proof_time = m.epoch('2026-11-16T01:01:00Z')
    expiry = m.epoch('2026-11-16T02:00:00Z')
    proofs = {'d4-deliver': dict(sha256='a' * 64, completed_at=proof_time, expires_at=expiry)}
    envelope = dict(receipt, proofs=proofs, deployment_run=42)
    evidence_run = dict(api.run, id=43, updated_at='2026-11-16T01:02:00Z')
    original_get = api.get

    def get(path, raw=False):
        if path == '/actions/artifacts?name=shared-test-d4-evidence&per_page=100&page=1':
            return {'artifacts': [dict(id=10, name=m.D4_ARTIFACT, expired=False,
                                        workflow_run={'id': 43, 'head_branch': 'main'})]}
        if path == '/actions/runs/43':
            return evidence_run
        if path == '/actions/artifacts/10/zip':
            output = io.BytesIO()
            with zipfile.ZipFile(output, 'w') as archive:
                archive.writestr('d4-evidence.json', json.dumps(envelope))
            return output.getvalue()
        return original_get(path, raw)

    monkeypatch.setattr(api, 'get', get)

    def publication():
        return m.publication(api, api.pr, queue_lease=receipt['queue_lease'])

    run = publication()
    assert run['d4_evidence'] == proofs
    command = m.acceptance_command(api.pr, run, receipt['plan'])
    api.comments = [comment(body=command + '\nbody-deliver: 通过\n观察到本轮正文回执。',
                            created_at='2026-11-16T01:01:30Z')]
    assert m.verified_acceptance(api, api.pr, run, receipt['plan'], released_at=expiry - 1)
    api.comments[0]['created_at'] = '2026-11-16T01:00:30Z'
    assert not m.verified_acceptance(api, api.pr, run, receipt['plan'], released_at=expiry - 1)
    assert m.shared_blockers(m.parse_plan(api.pr['body']), receipt, proofs, now=expiry)

    envelope['url'] = m.MAC_SHARED_TEST_URL
    assert publication()['d4_evidence'] == {}
    del envelope['url']
    for field, value in [('queue_lease', 'd' * 32), ('sha', 'f' * 40), ('head', 'f' * 40),
                         ('plan', 'f' * 64), ('deployment_run', 9)]:
        original = envelope[field]
        envelope[field] = value
        assert publication()['d4_evidence'] == {}
        envelope[field] = original
    evidence_run['event'] = 'pull_request'
    assert publication()['d4_evidence'] == {}


def test_new_lease_can_publish_after_previous_deployment_failure(shared_receipt_api):
    import time

    api = shared_receipt_api
    receipt = api.receipt
    receipt['expires_at'] = int(time.time()) + 3600
    run = m.publication(api, api.pr, shared=True)
    previous_lease = 'f' * 32
    identity = m.shared_identity(receipt['head'], receipt['sha'], receipt['plan'], previous_lease)
    after_release = m.epoch(run['updated_at']) - 10
    api.comments = [dict(user=dict(login='github-actions[bot]', type='Bot'),
                         body=m.NOTICE + f'\n<!-- openqms-shared-test-release:{identity}:deploy-failed:{after_release} -->')]
    m.shared_test_ready_notice(api, api.pr, run, receipt['plan'])
    assert m.SHARED_TEST_URL in api.notices[-1]


@pytest.mark.parametrize('result', ['report-read:通过', 'report-read：通过', '  report-read ： 通过  '])
def test_shared_acceptance_allows_crlf_chinese_colons_and_whitespace(shared_receipt_api, result):
    api = shared_receipt_api
    run = m.publication(api, api.pr, shared=True)
    command = m.acceptance_command(api.pr, run, api.receipt['plan'])
    api.comments = [comment(body='  ' + command.replace(' ', '  ') + '  \r\n' + result
                            + '\r\n刷新后报告仍可读取。\r\n')]
    assert m.verified_acceptance(api, api.pr, run, api.receipt['plan']) == api.comments[0]


@pytest.mark.parametrize('result,reason', [
    ('report-read: <通过、失败或受阻>', '缺少验收结果 report-read'),
    ('ci-home: 通过', '缺少验收结果 report-read。计划没有这些验收项 ci-home'),
    ('report-read：受阻', '验收项未通过 report-read（受阻）'),
    ('report-read: 通过\r\nreport-read：失败', '验收项重复 report-read。验收项未通过 report-read（失败）'),
])
def test_current_result_explains_rejection_without_accepting_it(shared_receipt_api, result, reason):
    api = shared_receipt_api
    run = m.publication(api, api.pr, shared=True)
    digest = api.receipt['plan']
    cmd = m.acceptance_command(api.pr, run, digest)
    api.comments = [comment(body=f'{cmd}\r\n{result}\r\n实际验收结果见说明。')]
    assert m.acceptance_result(api, api.pr, run, digest) == (None, reason)


def test_reconcile_reports_wrong_lease_and_real_item_in_template(shared_receipt_api, monkeypatch):
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    api = shared_receipt_api
    run = m.publication(api, api.pr, shared=True)
    command = m.acceptance_command(api.pr, run, api.receipt['plan'])
    api.comments = [comment(body=command.rsplit(' ', 1)[0] + ' ' + 'd'*32
                            + '\nreport-read: 通过\n实际验收记录已上传。')]
    checks = []
    monkeypatch.setattr(api, 'status', lambda _, context, state, description: checks.append((context, state, description)))
    summary = []
    m.reconcile(api, api.pr, summary)
    assert checks[-1][:2] == (m.ACCEPT, 'pending')
    assert '测试轮次不匹配' in checks[-1][2]
    assert any('report-read: <通过、失败或受阻>' in entry for entry in summary)


FIXTURE_DECLARATION = '<!-- openqms-preview-fixture: required -->'
PLAN_WITH_FIXTURE = BODY.replace('### 影响范围', f'### 影响范围\n{FIXTURE_DECLARATION}')


@pytest.mark.parametrize('body', [
    PLAN_WITH_FIXTURE.replace('required', 'yes'),
    PLAN_WITH_FIXTURE.replace(FIXTURE_DECLARATION, f'{FIXTURE_DECLARATION}\n{FIXTURE_DECLARATION}'),
    BODY.replace('### 权限与回归', f'### 权限与回归\n{FIXTURE_DECLARATION}'),
])
def test_fixture_declaration_must_be_single_and_under_scope(body):
    with pytest.raises(ValueError, match='声明专项测试数据'):
        m.parse_plan(body)


def test_optional_fixture_uses_existing_plan_without_api_calls():
    assert m.validate_plan(None, {'body': BODY}) == m.test_plan(BODY)
    explicit = PLAN_WITH_FIXTURE.replace('required', 'none')
    assert m.validate_plan(None, {'body': explicit}) == m.test_plan(explicit)
    assert m.test_plan(PLAN_WITH_FIXTURE) != m.test_plan(explicit)


def test_missing_current_pr_fixture_fails_plan_status(monkeypatch):
    head = 'a' * 40
    pr = dict(number=7, head={'sha': head}, merge_commit_sha='b' * 40, body=PLAN_WITH_FIXTURE)
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')

    class Fake:
        repo = 'owner/OpenQMS'

        def __init__(self):
            self.statuses = []

        def get(self, path):
            assert path == f'/git/trees/{head}?recursive=1'
            # A different PR's fixture must not satisfy this PR's plan.
            return {'truncated': False, 'tree': [{'path': 'backend/app/preview_fixtures/pr_8.py'}]}

        def pages(self, path):
            assert path == '/issues/7/comments'
            return []

        def status(self, sha, context, state, message):
            self.statuses.append((sha, context, state, message))

    api = Fake()
    m.reconcile(api, pr, [])
    sha, context, state, message = api.statuses[-1]
    assert (sha, context, state) == (head, m.PLAN, 'failure')
    assert '缺少专项种子文件 backend/app/preview_fixtures/pr_7.py' in message


@pytest.mark.parametrize('change', ['new-head', 'new-merge', 'new-plan', 'invalid-plan'])
def test_shared_reconcile_replaces_old_ready_notice_with_waiting(monkeypatch, shared_receipt_api, change):
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    api = shared_receipt_api
    digest = api.receipt['plan']
    m.shared_test_ready_notice(api, api.pr, m.publication(api, api.pr), digest)
    assert '/preview-accept' in api.notices[-1]

    if change == 'new-head':
        api.pr['head']['sha'] = 'd' * 40
        api.pr['merge_commit_sha'] = 'e' * 40
    elif change == 'new-merge':
        api.pr['merge_commit_sha'] = 'e' * 40
    elif change == 'new-plan':
        api.pr['body'] = SHARED_BODY.replace('刷新后', '重新登录后')
    else:
        api.pr['body'] = 'missing plan'

    summary = []
    m.reconcile(api, api.pr, summary)
    assert len(api.notices) == 2
    waiting = api.notices[-1]
    assert '等待 CI 与预览部署' in waiting
    assert api.pr['head']['sha'] in waiting
    assert '/preview-accept' not in waiting
    assert '测试环境已就绪' not in waiting
    assert 'check' in waiting
    assert dict(api.statuses)[m.ACCEPT] == 'pending'

    m.reconcile(api, api.pr, [])
    assert len(api.notices) == 2

    if change == 'new-head':
        api.receipt.update(head=api.pr['head']['sha'], sha=api.pr['merge_commit_sha'], queue_lease='f' * 32)
        m.shared_test_ready_notice(api, api.pr, m.publication(api, api.pr), digest)
        notice = api.notices[-1]
        assert '测试环境已就绪' in notice
        assert '/preview-accept ' + api.pr['head']['sha'] in notice
        assert 'f' * 32 in notice


def test_waiting_update_does_not_replace_a_concurrent_ready_comment(monkeypatch, shared_receipt_api):
    api = shared_receipt_api
    digest = api.receipt['plan']
    old = m.ready_notice(api.pr, m.publication(api, api.pr, shared=True), digest)
    api.pr['head']['sha'] = 'd' * 40
    api.pr['merge_commit_sha'] = 'e' * 40
    api.receipt.update(head=api.pr['head']['sha'], sha=api.pr['merge_commit_sha'], queue_lease='f' * 32)
    new = m.ready_notice(api.pr, m.publication(api, api.pr, shared=True), digest)

    def bot_comment(body):
        return dict(id=8, user=dict(login='github-actions[bot]', type='Bot'), body=body)

    pages = iter([[bot_comment(old)], [bot_comment(new)]])
    monkeypatch.setenv('GITHUB_REPOSITORY', api.repo)
    real_api = m.API()
    monkeypatch.setattr(real_api, 'pages', lambda _: next(pages))
    monkeypatch.setattr(m.subprocess, 'run', lambda *args, **kw: pytest.fail('unexpected comment write'))

    m.invalidate_shared_notice(real_api, api.pr, digest, 'waiting')


def test_waiting_update_does_not_replace_current_deployment(monkeypatch, shared_receipt_api):
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_RUN_ID', '42')
    api = shared_receipt_api
    api.run['status'] = 'in_progress'
    m.deployment_notice(api, api.pr['number'], api.pr['merge_commit_sha'], 'started', shared=True)
    m.reconcile(api, api.pr, [])
    assert len(api.notices) == 1
    assert '测试环境正在部署' in api.notices[0]


def test_r6_web_progress_requires_complete_current_evidence_then_human_signature(shared_receipt_api):
    from uuid import uuid4

    api = shared_receipt_api
    api.pr['body'] = SHARED_BODY.replace('### 权限与回归', '''| chat-d4 | 聊天确认 | shared | field_qe | r6-chat-d4 | 分析根因 | 确认正式根因 |
| chat-d5 | 聊天采纳 | shared | field_qe | r6-chat-d5 | 生成措施 | 采纳正式措施 |
<!-- openqms-preview-checkpoint: chat-d4 /capa -->
<!-- openqms-preview-checkpoint: chat-d5 /capa -->
### 权限与回归''')
    digest = m.test_plan(api.pr['body'])
    lease = api.receipt['queue_lease']
    report = m.r6_report_id(lease)
    env = dict(checkpoints=['chat-d4', 'chat-d5'])
    api.receipt.update(plan=digest, url=m.MAC_SHARED_TEST_URL, test_roles=['field_qe'], acceptance_environment=env)

    def notice():
        run = m.publication(api, api.pr, queue_lease=lease)
        m.shared_test_ready_notice(api, api.pr, run, digest)
        return run, api.notices[-1]

    run, text = notice()
    assert '部分验收受阻' in text and '/preview-accept' not in text
    body = m.acceptance_command(api.pr, run, digest) + '\nreport-read: 通过\nchat-d4: 通过\nchat-d5: 通过\n已刷新并核对正式根因和措施。'
    for stage, hint in [('ready', '🟢 可以开始验收'), ('confirmed', '完成独立验证'), ('verified', 'AI 生成措施')]:
        env['r6_progress'] = dict(report_id=report, stage=stage)
        run, text = notice()
        assert hint in text and text.count(f'/capa/{report}') == 3
        assert 'demo-engineer' in text and '私密链接' not in text and 'r6-staff' not in text
        assert f'[打开 8D 报告，体验 AI 根因分析与措施生成]({m.MAC_SHARED_TEST_URL}/capa/{report})' in text
        assert '受阻' not in text and '/preview-accept' not in text
        api.comments = [comment(body=body)]
        assert not m.verified_acceptance(api, api.pr, run, digest)

    api.receipt['test_roles'] = []
    assert '部分验收受阻' in notice()[1]
    api.receipt['test_roles'] = ['field_qe']
    for bad in (dict(report_id=str(uuid4()), stage='ready'), dict(report_id=report, stage='complete')):
        env['r6_progress'] = bad
        with pytest.raises(ValueError, match='Invalid R6'):
            notice()
    env['r6_progress'] = dict(report_id=report, stage='verified')
    calls = {stage: dict(attempt_id=str(uuid4()), delivered_id=str(uuid4())) for stage in ('d4', 'd5')}
    env['r6_chat'] = dict(report_id=report, completed_at=m.epoch(api.run['updated_at']) - 5,
                          sha256='e' * 64, model='gpt-6.1-terra', protocol='responses', egress=calls)
    with pytest.raises(ValueError, match='Invalid shared'):
        notice()
    del env['r6_progress']
    api.comments = []
    run, text = notice()
    assert '凭证已自动生成' in text and '/preview-accept' in text
    assert not m.verified_acceptance(api, api.pr, run, digest)
    api.comments = [comment(body=body, user=dict(login='helper', type='Bot'))]
    assert not m.verified_acceptance(api, api.pr, run, digest)
    api.comments = [comment(body=body, created_at='2026-11-16T00:59:00Z')]
    assert not m.verified_acceptance(api, api.pr, run, digest)
    api.comments = [comment(body=body)]
    assert m.verified_acceptance(api, api.pr, run, digest)
    env['r6_chat']['report_id'] = str(uuid4())
    with pytest.raises(ValueError, match='Invalid R6'):
        notice()


def change(filename, patch='+new', status='modified'):
    additions = sum(row.startswith('+') for row in patch.splitlines())
    deletions = sum(row.startswith('-') for row in patch.splitlines())
    return dict(filename=filename, patch=patch, status=status, additions=additions, changes=additions+deletions)


def candidate(files, **updates):
    from unittest.mock import Mock
    repo = dict(full_name='owner/repo')
    pr = dict(number=7, head=dict(sha='a'*40, repo=repo), base=dict(sha='b'*40, ref='main', repo=repo),
              user=dict(login='alice'), state='open', labels=[], changed_files=len(files), body='')
    pr.update(updates)
    api = Mock(repo='owner/repo')
    responses = {
        '/pulls/7': pr,
        '/git/ref/heads/main': dict(object=dict(sha='b'*40)),
        '/compare/' + 'b'*40 + '...' + 'a'*40 + '?per_page=1': dict(files=files),
        '/collaborators/alice/permission': dict(permission='write'),
    }
    api.get.side_effect = lambda path: dict(artifacts=[]) if path.startswith('/actions/artifacts?') else responses[path]
    return api, pr


@pytest.mark.parametrize('path', ['frontend/src/pages/Editor.tsx', 'frontend/src/pages/Editor.css',
                                  'backend/app/api/export.py', 'backend/app/state_machines/capa.py',
                                  'backend/app/services/roles.py', '.github/workflows/unknown.sh',
                                  'scripts/pr-acceptance-policy.py.bak', 'unknown.bin'])
def test_mixed_pr_requires_human_even_with_auto_label(path, monkeypatch):
    monkeypatch.delenv('ORACLE_SHARED_TEST_ENABLED', raising=False)
    api, pr = candidate([change('scripts/pr-acceptance-policy.py', '@@ -1 +1 @@\n-old\n+new'),
                         change(path, '@@ -1 +0,0 @@\n-old', status='removed')], labels=[dict(name='auto-acceptance')])
    m.route_acceptance(api, pr, [])
    assert api.classification_label.call_args.args[1].label == 'needs-human-acceptance'
    assert path in api.notice.call_args_list[0].args[1]
    assert {args[1]: args[2] for args, kwargs in api.status.call_args_list} == {m.PLAN: 'failure', m.ACCEPT: 'pending'}


@pytest.mark.parametrize('body', ['', BODY, '请填写'])
def test_auto_path_never_needs_plan_or_deployment(body, monkeypatch):
    monkeypatch.setenv('ORACLE_SHARED_TEST_ENABLED', 'true')
    api, pr = candidate([change('.github/workflows/old.yml', '@@ -1 +0,0 @@\n-old', status='removed'),
                         change('docs/guide.md'), change('backend/tests/test_input.py'),
                         change('frontend/src/pages/Editor.test.tsx'), change('docker/clamav/clamd.conf')], body=body)
    summary = []
    m.route_acceptance(api, pr, summary)
    decision = api.classification_label.call_args.args[1]
    assert decision.label == 'auto-acceptance'
    assert '部署运维' in decision.reason and '文档' in decision.reason and '测试' in decision.reason
    assert decision.reason in summary[0] and decision.reason in api.notice.call_args_list[0].args[1]
    assert {args[1]: args[2] for args, kwargs in api.status.call_args_list} == {m.PLAN: 'success', m.ACCEPT: 'success'}
    api.pages.assert_not_called()


@pytest.mark.parametrize('body', ['| r6-chat-d4 |', '| d4-revoke |', '<!-- openqms-preview-fixture: required -->'])
def test_special_acceptance_cannot_be_waived(body):
    api, pr = candidate([change('README.md')], body=body)
    assert m.classify(api, pr).human


def test_truncated_or_untrusted_change_never_exempts():
    for count in (0, 2, 301):
        api, pr = candidate([change('README.md')], changed_files=count)
        assert m.classify(api, pr).human
    api, pr = candidate([change('README.md', status='renamed')])
    assert m.classify(api, pr).human
    api, pr = candidate([change('README.md')])
    api.get.side_effect = [dict(files=[change('README.md')]), dict(permission='read')]
    assert m.classify(api, pr).human
    pr['head']['repo'] = dict(full_name='fork/repo')
    assert m.classify(api, pr).human


def test_existing_parser_fix_requires_complete_patch_and_tests():
    parser = change('backend/app/utils/excel.py', '''@@ -1,2 +1,4 @@ def coerce_int(value):
+    if isinstance(value, bool):
+        raise ValueError("需要整数")''')
    test = change('backend/tests/test_import.py')
    api, pr = candidate([parser, test])
    assert not m.classify(api, pr).human
    for files in ([parser], [dict(parser, changes=3), test], [dict(parser, patch=parser['patch']+'\n+    db.save()', changes=3, additions=3), test]):
        api, pr = candidate(files)
        assert m.classify(api, pr).human


def test_changed_head_during_classification_cannot_pass():
    files = [change('README.md')]
    api, pr = candidate(files)
    api.get.side_effect = [pr, dict(files=files), dict(permission='write'), dict(pr, head=dict(sha='c'*40))]
    m.route_acceptance(api, pr, [])
    assert all(args[2] == 'pending' for args, kwargs in api.status.call_args_list)


def test_classification_label_replaces_only_owned_label_and_is_idempotent(monkeypatch):
    from unittest.mock import Mock
    fake, pr = candidate([change('README.md')], labels=[dict(name='needs-human-acceptance'), dict(name='bug')])
    decision = m.classify(fake, pr)
    monkeypatch.setenv('GITHUB_REPOSITORY', fake.repo)
    api = m.API()
    monkeypatch.setattr(api, 'pages', lambda path: [])
    write = Mock()
    monkeypatch.setattr(m, 'gh_api', write)
    api.classification_label(pr, decision)
    delete, create, add = write.call_args_list
    assert delete.args[1:] == ('DELETE', 'repos/owner/repo/issues/7/labels/needs-human-acceptance')
    assert create.kwargs['payload']['name'] == 'auto-acceptance'
    assert add.kwargs['payload'] == {'labels': ['auto-acceptance']}
    pr['labels'][0]['name'] = 'auto-acceptance'
    api.classification_label(pr, decision)
    assert write.call_count == 3


def test_import_fix_with_unchanged_columns_and_errors_but_not_new_import_fields():
    patch = '''@@ -1,4 +1,5 @@ async def bulk_import_samples(
-    if not row.get("date"):
-        errs.append(ExcelImportError(row_no, "date", "日期缺失"))
+    raw = row.get("date")
+    if raw is None:
+        errs.append(ExcelImportError(row_no, "date", "日期缺失"))'''
    for extra, human in [('', False), ('\n+    x = row.get("new_field")', True), ('\n+    await save(row)', True)]:
        files = [change('backend/app/services/spc_service.py', patch + extra),
                 change('backend/tests/test_import.py'), change('frontend/package.json', '+  "react": "19.1.0",')]
        api, pr = candidate(files)
        assert m.classify(api, pr).human == human


def test_classification_notice_updates_one_bot_comment_without_touching_preview(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    api = m.API()
    original = [dict(id=i, user=dict(type='Bot', login='github-actions[bot]'), body=marker)
                for i, marker in enumerate([m.NOTICE, m.CLASSIFICATION], 1)]
    monkeypatch.setattr(api, 'pages', lambda path: original)
    write = Mock()
    monkeypatch.setattr(m, 'gh_api', write)
    updated = m.CLASSIFICATION + '\n需要人工签收'
    api.notice(7, updated, marker=m.CLASSIFICATION)
    assert write.call_args.args[1:3] == ('PATCH', 'repos/owner/repo/issues/comments/2')
    original[1]['body'] = updated
    api.notice(7, updated, marker=m.CLASSIFICATION)
    assert write.call_count == 1


def test_compose_healthcheck_can_skip_but_feature_toggle_needs_preview():
    for patch, human in [('+    healthcheck:\n+      timeout: 5s', False),
                         ('+    healthcheck:\n+    ENABLE_EXPORT: true', True)]:
        api, pr = candidate([change('compose.preview.yml', patch)])
        assert m.classify(api, pr).human == human
