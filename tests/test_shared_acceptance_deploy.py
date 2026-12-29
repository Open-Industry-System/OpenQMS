import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import runpy
from uuid import uuid4

import pytest


ROOT = Path(__file__).parents[1]
RUNNER = runpy.run_path(str(ROOT / 'scripts/oracle-shared-test.py'))
ACCEPTANCE = RUNNER['ACCEPTANCE']
MAC = ACCEPTANCE['MAC_SHARED_TEST_URL']
PORTAL = ACCEPTANCE['D4_PORTALS'][MAC]
HEAD = 'a' * 40
MERGE = 'b' * 40
LEASE = 'c' * 32
BODY = '''<!-- preview-test-plan:start -->
### 影响范围
合成报告读取与 D4 专用验收。
### 验收步骤
| 编号 | 检查项 | 环境 | 角色 | 场景 | 操作步骤 | 预期结果 |
| --- | --- | --- | --- | --- | --- | --- |
| report-read | 报告读取 | public | viewer | read-only | 打开合成报告 | 读取报告状态 |
<!-- openqms-preview-checkpoint: report-read /capa/sample-45 -->
### 权限与回归
未获得本轮权限的账号不能写入报告。
<!-- preview-test-plan:end -->'''
D4 = BODY.replace('<!-- openqms-preview-checkpoint', '''| body-deliver | 正常交付 | shared | field_qe | d4-deliver | 点击正常交付 | 记录数量增加 |
| body-revoke | 撤权交付 | shared | manager | d4-revoke | 点击撤权交付 | 读取被拒绝 |
<!-- openqms-preview-checkpoint''')
REPORT_ID = ACCEPTANCE['r6_report_id'](LEASE)
R6 = BODY.replace('<!-- openqms-preview-checkpoint', '''| chat-d4 | 聊天确认 | shared | field_qe | r6-chat-d4 | 分析根因 | 确认正式根因 |
| chat-d5 | 聊天采纳 | shared | field_qe | r6-chat-d5 | 生成措施 | 采纳正式措施 |
<!-- openqms-preview-checkpoint: chat-d4 /capa -->
<!-- openqms-preview-checkpoint: chat-d5 /capa -->
<!-- openqms-preview-checkpoint''')


@pytest.mark.parametrize('line', [
    '<!-- openqms-preview-checkpoint: report-read //other.example/x -->',
    '<!-- openqms-preview-checkpoint: report-read /api/users -->',
    '<!-- openqms-preview-checkpoint: report-read /capa/%2e%2e -->',
    '<!-- openqms-preview-checkpoint: unknown /capa -->',
    '<!-- openqms-preview-checkpoint: body-deliver /capa -->',
    '<!-- openqms-preview-checkpoint: report-read /capa -->\n'
    '<!-- openqms-preview-checkpoint: report-read /scars -->',
])
def test_checkpoint_declaration_cannot_redirect_or_replace_a_d4_entry(line):
    original = '<!-- openqms-preview-checkpoint: report-read /capa/sample-45 -->'
    with pytest.raises(ValueError, match='检查点'):
        ACCEPTANCE['parse_plan'](D4.replace(original, line))


def test_declared_checkpoint_must_be_registered_in_head_and_deployed_version():
    pr = {'head': {'sha': HEAD}, 'body': BODY}
    seen = []

    class API:
        def get(self, path):
            seen.append(path)
            router = '<Route path="/capa/:id" element={<Page />} />' if path.endswith(HEAD) else '<Route path="/scars" />'
            return dict(type='file', encoding='base64', content=base64.b64encode(router.encode()).decode())

    with pytest.raises(ValueError, match='report-read：当前版本未注册验收页面'):
        ACCEPTANCE['validate_plan'](API(), pr, merge_sha=MERGE)
    assert seen == [f'/contents/frontend/src/App.tsx?ref={sha}' for sha in (HEAD, MERGE)]


def test_shared_rollout_prepares_and_updates_actual_pr_capabilities(tmp_path, monkeypatch):
    runner = RUNNER['reconcile'].__globals__
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', 'cloudflare')
    plan = ACCEPTANCE['parse_plan'](D4)
    identity = dict(pr=45, head=HEAD, merge=MERGE, plan=plan.digest)
    pr = dict(number=45, body=D4)
    slot = dict(identity, phase='deploying', lease=LEASE, expires_at=None, test_roles=['field_qe', 'manager'])
    later = 2**31
    response = dict(state='blocked', reason='provider-unconfigured')
    published = None
    events = []

    class API:
        repo = 'owner/repo'

    def host(payload):
        action = payload['action']
        if action in ('status', 'tick'):
            return slot.copy()
        if action == 'ready':
            slot['phase'] = 'testing'
            return slot.copy()
        if action == 'prepare-d4':
            assert slot['phase'] == 'testing'
            assert payload == dict(action='prepare-d4', lease=LEASE, roles={
                'd4-deliver': 'field_qe', 'd4-revoke': 'manager',
            })
            events.append('prepare')
            return response
        assert action == 'd4-evidence'
        events.append('read-proofs')
        return {name: dict(sha256='e' * 64, completed_at=later - 15, expires_at=later)
                for name in ('d4-deliver', 'd4-revoke')}

    def endpoint(url, slot, **options):
        if options.get('require_lease'):
            assert url == PORTAL + 'healthz'
            events.append('portal-health')
            return True
        assert options == {'html': True}
        assert url == MAC + '/capa/sample-45'
        return True

    monkeypatch.setitem(runner, 'published_endpoint', endpoint)
    monkeypatch.setitem(runner, 'ACCEPTANCE', {
        **ACCEPTANCE, 'publication': lambda *args, **kw: published,
        'deployment_notice': lambda *args, **kw: None,
        'shared_test_ready_notice': lambda *args, **kw: None,
        'verified_acceptance': lambda *args: False,
    })
    receipt = tmp_path / 'publication.json'
    proofs = tmp_path / 'proofs.json'

    def reconcile():
        RUNNER['reconcile'](API(), lambda: [(identity, 10, pr)], host,
                            lambda *args: events.append('deploy'),
                            lambda *args: events.append('app-health'), receipt, proofs)

    reconcile()
    assert events == ['deploy', 'app-health', 'prepare']
    old = json.loads(receipt.read_text())
    assert old['acceptance_environment'] == {'checkpoints': ['report-read'], 'd4': response}
    assert not proofs.exists()

    published = dict(id=100, shared_test=old)
    response = dict(state='ready', url=PORTAL, expires_at=later, scenarios=['d4-deliver', 'd4-revoke'])
    reconcile()
    new = json.loads(receipt.read_text())
    assert new['acceptance_environment']['d4'] == response
    assert not proofs.exists()

    published = dict(id=101, shared_test=new)
    reconcile()
    assert events[-3:] == ['prepare', 'portal-health', 'read-proofs']
    assert json.loads(proofs.read_text())['deployment_run'] == 101


def test_plain_checkpoint_does_not_trigger_d4_and_a_failed_probe_is_explicit(monkeypatch):
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', 'cloudflare')
    runner = RUNNER['prepare_environment'].__globals__
    monkeypatch.setitem(runner, 'published_endpoint', lambda *args, **kw: False)
    plan = ACCEPTANCE['parse_plan'](BODY)
    result = RUNNER['prepare_environment'](lambda p: pytest.fail('unexpected D4 provisioning'), {}, plan)
    assert result == {'checkpoints': []}
    receipt = dict(url=MAC, acceptance_environment=result)
    assert '检查点' in ACCEPTANCE['shared_preparation_blockers'](plan, receipt)['report-read']


def test_r6_chat_pair_requires_capa_and_field_qe():
    different = R6.replace('chat-d5 /capa', f'chat-d5 /capa/{REPORT_ID}')
    for plan in (different, R6.replace('| r6-chat-d5 |', '| write |'),
                 R6.replace('| field_qe | r6-chat-d5 |', '| manager | r6-chat-d5 |')):
        with pytest.raises(ValueError, match='R6 D4 和 D5'):
            ACCEPTANCE['parse_plan'](plan)


def test_r6_shared_reconcile_rechecks_evidence_before_accepting(tmp_path, monkeypatch):
    runner = RUNNER['reconcile'].__globals__
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', 'cloudflare')
    monkeypatch.setitem(runner, 'published_endpoint', lambda *args, **kwargs: True)
    plan = ACCEPTANCE['parse_plan'](R6)
    identity = dict(pr=46, head=HEAD, merge=MERGE, plan=plan.digest)
    pr = dict(number=46, body=R6)
    slot = dict(identity, phase='testing', lease=LEASE, expires_at=None, test_roles=['field_qe'])
    calls = {stage: dict(attempt_id=str(uuid4()), delivered_id=str(uuid4())) for stage in ('d4', 'd5')}
    evidence = dict(sha256='e' * 64, completed_at=123, report_id=REPORT_ID, egress=calls,
                    model='gpt-6.1-terra', protocol='responses')
    checkpoints = sorted(plan.checkpoints)
    receipt = dict(url=MAC, queue_lease=LEASE, test_roles=['field_qe'],
                   acceptance_environment=dict(checkpoints=checkpoints, r6_chat=evidence))
    assert ACCEPTANCE['shared_blockers'](plan, receipt) == []
    pending = dict(receipt, acceptance_environment=dict(checkpoints=checkpoints))
    assert all('复核' in reason for reason in ACCEPTANCE['shared_blockers'](plan, pending))
    no_calls = dict(receipt, acceptance_environment=dict(checkpoints=checkpoints,
                    r6_chat=dict(evidence, egress={})))
    assert len(ACCEPTANCE['shared_blockers'](plan, no_calls)) == 2
    current = {}
    passed = []

    class API:
        repo = 'owner/repo'

    def host(request):
        if request['action'] == 'r6-chat-evidence':
            return current
        if request['action'] == 'r6-chat-passed':
            passed.append(request)
        return slot

    monkeypatch.setitem(runner, 'ACCEPTANCE', {
        **ACCEPTANCE, 'publication': lambda *args, **kwargs: dict(shared_test=receipt),
        'verified_acceptance': lambda *args: True,
        'shared_test_released_notice': lambda *args: None,
        'shared_test_ready_notice': lambda *args: None,
    })
    publication = tmp_path / 'publication.json'

    def reconcile():
        RUNNER['reconcile'](API(), lambda: [(identity, 10, pr)], host,
                            lambda *args: pytest.fail('unexpected deploy'), lambda *args: None, publication)

    reconcile()
    assert passed == []
    assert json.loads(publication.read_text())['acceptance_environment'] == pending['acceptance_environment']
    current = dict(evidence, sha256='f' * 64)
    reconcile()
    assert passed == []
    current = evidence
    reconcile()
    assert passed == [dict(action='r6-chat-passed', lease=LEASE, eligible=[identity], evidence=evidence, proofs={})]


def test_current_d4_portal_visible_before_browser_receipts_but_command_waits(monkeypatch):
    plan = ACCEPTANCE['parse_plan'](D4)
    now = int(datetime.now(timezone.utc).timestamp())
    d4 = dict(state='ready', url=PORTAL, expires_at=now + 1000, scenarios=['d4-deliver', 'd4-revoke'])
    pr = dict(number=45, state='open', head={'sha': HEAD}, merge_commit_sha=MERGE, body=D4)
    receipt = dict(pr=45, repository='owner/repo', head=HEAD, sha=MERGE, queue_lease=LEASE, url=MAC,
                   plan=plan.digest, test_roles=['field_qe', 'manager'],
                   acceptance_environment=dict(checkpoints=['report-read'], d4=d4))
    run = dict(id=77, shared_test=receipt, repository={'full_name': 'owner/repo'},
               updated_at='2026-11-27T00:00:00Z')

    class API:
        repo = 'owner/repo'
        notices = []

        def pages(self, path):
            return []

        def get(self, path):
            return pr

        def notice(self, number, text):
            self.notices.append(text)

    api = API()
    ACCEPTANCE['shared_test_ready_notice'](api, pr, run, plan.digest)
    notice = api.notices[-1]
    assert '等待验收操作' in notice
    assert f'[`report-read`]({MAC}/capa/sample-45)' in notice
    assert f'[`body-deliver`]({PORTAL})' in notice
    assert '/preview-accept' not in notice

    run['d4_evidence'] = {scenario: dict(sha256='e' * 64, completed_at=now, expires_at=now + 1000)
                          for scenario in d4['scenarios']}
    ACCEPTANCE['shared_test_ready_notice'](api, pr, run, plan.digest)
    assert '/preview-accept' in api.notices[-1]
    receipt['acceptance_environment']['d4'] = dict(state='blocked', reason='portal-unavailable')
    ACCEPTANCE['shared_test_ready_notice'](api, pr, run, plan.digest)
    assert '部分验收受阻' in api.notices[-1] and 'HTTPS 入口' in api.notices[-1]
    assert PORTAL not in api.notices[-1] and '/preview-accept' not in api.notices[-1]


@pytest.mark.parametrize('served_lease,expected', [(LEASE, True), ('d' * 32, False)])
def test_portal_public_health_requires_current_lease_even_for_same_version(monkeypatch, served_lease, expected):
    from contextlib import nullcontext
    from email.message import Message
    from types import SimpleNamespace

    runner = RUNNER['published_endpoint'].__globals__
    url = PORTAL + 'healthz'
    headers = Message()
    headers['X-OpenQMS-Test-PR'] = '45'
    headers['X-OpenQMS-Test-Version'] = MERGE
    headers['X-OpenQMS-Test-Lease'] = served_lease

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == url
            return nullcontext(SimpleNamespace(url=url, status=200, headers=headers))

    monkeypatch.setattr(runner['urllib'].request, 'build_opener', lambda *_: Opener())
    assert RUNNER['published_endpoint'](url, dict(pr=45, merge=MERGE, lease=LEASE), require_lease=True) is expected


def test_r6_report_link_requires_exact_published_lease(monkeypatch):
    from email.message import Message
    from unittest.mock import MagicMock

    runner = RUNNER['prepare_environment'].__globals__
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', 'cloudflare')
    plan = ACCEPTANCE['parse_plan'](R6)
    slot = dict(pr=72, merge=MERGE, lease=LEASE)
    headers = Message()
    headers['X-OpenQMS-Test-PR'] = '72'
    headers['X-OpenQMS-Test-Version'] = MERGE
    headers['Content-Type'] = 'text/html'
    opener = MagicMock()

    def respond(request, timeout):
        response = MagicMock()
        response.__enter__.return_value = response
        response.url, response.status, response.headers = request.full_url, 200, headers
        return response

    opener.open.side_effect = respond
    monkeypatch.setattr(runner['urllib'].request, 'build_opener', lambda *args: opener)
    progress = dict(stage='ready', report_id=REPORT_ID)

    def read():
        return RUNNER['prepare_environment'](lambda req: progress, slot, plan)

    assert 'r6_progress' not in read()
    headers['X-OpenQMS-R6-Lease'] = 'f' * 32
    assert 'r6_progress' not in read()
    headers.replace_header('X-OpenQMS-R6-Lease', LEASE)
    assert read()['r6_progress'] == progress
    assert opener.open.call_args.args[0].full_url == f'{MAC}/capa/{REPORT_ID}'
    progress['report_id'] = str(uuid4())
    assert 'r6_progress' not in read()


def test_r6_refresh_updates_original_notice_and_waits_for_human(tmp_path, monkeypatch):
    monkeypatch.setenv('ORACLE_PREVIEW_SSH_TRANSPORT', 'cloudflare')
    runner = RUNNER['reconcile'].__globals__
    monkeypatch.setitem(runner, 'published_endpoint', lambda *args, **kwargs: True)
    plan = ACCEPTANCE['parse_plan'](R6)
    identity = dict(pr=46, head=HEAD, merge=MERGE, plan=plan.digest)
    slot = dict(identity, phase='testing', lease=LEASE, expires_at=None, test_roles=['field_qe'])
    pr = dict(number=46, state='open', head=dict(sha=HEAD, repo=dict(full_name='owner/repo')),
              merge_commit_sha=MERGE, body=R6, user=dict(login='alice'))
    run = dict(id=100, event='workflow_dispatch', head_branch='main', status='in_progress',
               path='.github/workflows/oracle-shared-test.yml', repository=dict(full_name='owner/repo'),
               updated_at='2026-12-17T01:00:00Z')
    bot = dict(id=77, user=dict(login='github-actions[bot]', type='Bot'), body=ACCEPTANCE['NOTICE'])
    comments = [bot]
    updates = []

    class API:
        repo = 'owner/repo'
        notice = ACCEPTANCE['API'].notice

        def get(self, path):
            if path.startswith('/issues/comments/'):
                return comments[-1]
            return {'': dict(default_branch='main'), '/pulls/46': pr,
                    f'/actions/runs/{run["id"]}': run, '/collaborators/bob/permission': dict(permission='write')}[path]

        def pages(self, path):
            return {'/issues/46/comments': comments, '/issues/46/timeline': []}[path]

    def patch(*args, payload):
        assert args == ('--method', 'PATCH', 'repos/owner/repo/issues/comments/77', '--input', '-')
        bot.update(payload)
        updates.append(bot['body'])

    def host(request):
        if request['action'] == 'status':
            return slot.copy()
        assert request['lease'] == LEASE
        if request['action'] == 'ready':
            return slot.copy()
        assert request['action'] == 'r6-chat-evidence'
        return evidence

    def publication(api, pull, *, queue_lease):
        assert pull == pr and queue_lease == LEASE
        return published

    def publish(receipt):
        monkeypatch.setenv('GITHUB_RUN_ID', str(run['id']))
        ACCEPTANCE['shared_publication_notice'](api, receipt)
        return dict(run, status='completed', conclusion='success', shared_test=receipt)

    def refresh(event):
        RUNNER['refresh_r6'](api, lambda number: [(identity, 10, pr)], host, lambda *args: None, output, event)

    api = API()
    monkeypatch.setitem(API.notice.__globals__, 'gh_api', patch)
    monkeypatch.setitem(runner, 'ACCEPTANCE', dict(ACCEPTANCE, publication=publication))
    output = tmp_path / 'preview-publication.json'
    monkeypatch.setattr(sys, 'argv', ['oracle-shared-test.py', '--receipt', str(output)])
    monkeypatch.setitem(runner, 'GATE', {'GitHub': lambda repo: None})
    monkeypatch.setitem(runner, 'eligible_releases', lambda api, gate, only_pr: [(identity, 10, pr)])
    monkeypatch.setitem(runner, 'public_health', lambda slot: None)
    monkeypatch.setitem(runner, 'queue_call', host)
    monkeypatch.setitem(runner['ACCEPTANCE'], 'API', lambda: api)
    sync = runpy.run_path(str(ROOT / 'deploy/r6-preview/sync.py'))

    def request(path, payload=None):
        if payload is None:
            assert path == f'runs/{published["id"]}'
            return dict(published, repository=dict(full_name=sync['REPO']))
        assert path == 'workflows/oracle-shared-test.yml/dispatches'
        assert payload == {'ref': 'main', 'inputs': {'r6_refresh': event}}
        monkeypatch.setenv('R6_REFRESH', payload['inputs']['r6_refresh'])
        monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
        RUNNER['main']()
        return dict(workflow_run_id=run['id'])

    evidence = dict(report_id=REPORT_ID, stage='ready')
    published = publish(dict(RUNNER['publication_receipt'](api, slot),
                             acceptance_environment=RUNNER['prepare_environment'](host, slot, plan)))
    assert '可以开始验收' in bot['body'] and '/preview-accept' not in bot['body']
    event = RUNNER['r6_event'](slot, evidence)
    refresh(event)
    assert not output.exists()
    calls = {stage: dict(attempt_id=str(uuid4()), delivered_id=str(uuid4())) for stage in ('d4', 'd5')}
    complete = dict(report_id=REPORT_ID, sha256='e' * 64, model='gpt-6.1-terra', protocol='responses',
                    completed_at=ACCEPTANCE['epoch'](run['updated_at']) - 5, egress=calls)
    for evidence, hint in [(dict(report_id=REPORT_ID, stage='confirmed'), '完成独立验证'),
                           (dict(report_id=REPORT_ID, stage='verified'), 'AI 生成措施'),
                           (complete, '凭证已自动生成')]:
        run['id'] += 1
        with pytest.raises((ValueError, RuntimeError)):
            refresh(event)
        assert not output.exists()
        event = RUNNER['r6_event'](slot, evidence)
        sync['deliver'](tmp_path / 'sync.json', event, run['id'] * 100, request)
        receipt = json.loads(output.read_text())
        output.unlink()
        key = 'r6_chat' if evidence == complete else 'r6_progress'
        assert receipt['acceptance_environment'] == {'checkpoints': sorted(plan.checkpoints), key: evidence}
        published = publish(receipt)
        assert hint in bot['body']
        assert ('/preview-accept' in bot['body']) == (evidence == complete)
        refresh(event)
        assert not output.exists()

    assert len(updates) == 4
    command = f'/preview-accept {HEAD} 103 {plan.digest} {LEASE}'
    assert command in bot['body']
    assert not ACCEPTANCE['verified_acceptance'](api, pr, published, plan.digest)
    comments.append(dict(id=88, user=dict(id=53, login='bob', type='User'), created_at='2026-12-17T01:01:00Z',
                         updated_at='2026-12-17T01:01:00Z', issue_url='https://api.github.com/repos/owner/repo/issues/46',
                         body=command + '\nreport-read: 通过\nchat-d4: 通过\nchat-d5: 通过\n已刷新并核对正式根因和措施。'))
    assert ACCEPTANCE['verified_acceptance'](api, pr, published, plan.digest) == comments[-1]

    # Exercise the actual comment entry point. Only the live matching human
    # comment can settle this lease, and only after fresh business checks.
    event_file = tmp_path / 'event.json'
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'issue_comment')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.delenv('R6_REFRESH')
    monkeypatch.setitem(runner, 'deploy', lambda *a: pytest.fail('comment must not deploy'))
    settled = []

    def signoff_host(request):
        action = request['action']
        if action in ('status', 'r6-chat-evidence'):
            return host(request)
        assert action in ('r6-chat-passed', 'release', 'released')
        assert request['lease'] == LEASE
        if action == 'r6-chat-passed':
            assert request['evidence'] == complete
        settled.append(action)
        return dict(slot, phase='releasing', outcome='passed')

    monkeypatch.setitem(runner, 'queue_call', signoff_host)
    monkeypatch.setitem(runner['ACCEPTANCE'], 'shared_test_released_notice', lambda *a: settled.append('notice'))

    def signoff(action='created', number=46, **changes):
        event_file.write_text(json.dumps(dict(action=action, issue=dict(number=number, pull_request={'id': 1}),
                                              sender=comments[-1]['user'], comment=dict(comments[-1], **changes))))
        RUNNER['main']()

    with pytest.raises(ValueError):
        signoff(id=89)
    with pytest.raises(ValueError):
        signoff(number=47)
    with pytest.raises(ValueError):
        signoff(user=dict(login='bot', type='Bot'))
    with pytest.raises(ValueError):
        signoff(action='deleted')
    valid = comments[-1]['body']
    comments[-1]['body'] = valid.replace('chat-d5: 通过', 'chat-d5: 受阻')
    signoff()
    comments[-1]['body'] = valid
    evidence = dict(complete, sha256='a' * 64)
    signoff()
    assert not settled
    evidence = complete
    signoff(action='edited')
    assert settled == ['r6-chat-passed', 'release', 'notice', 'released']

    # If the host can no longer verify the records, withdraw the command and invalidate the prior signature.
    evidence = {}
    run['id'] += 1
    refresh(RUNNER['r6_event'](slot, evidence))
    published = publish(json.loads(output.read_text()))
    assert '部分验收受阻' in bot['body'] and '/preview-accept' not in bot['body']
    assert not ACCEPTANCE['verified_acceptance'](api, pr, published, plan.digest)
