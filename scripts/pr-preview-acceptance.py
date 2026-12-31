#!/usr/bin/env python3
"""Trusted metadata-only PR plan and human preview acceptance statuses."""
import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import io
from itertools import chain
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from typing import NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5
import zipfile

POLICY = runpy.run_path(str(Path(__file__).with_name('pr-acceptance-policy.py')))
CI_GATE = runpy.run_path(str(Path(__file__).with_name('oracle-ci-gate.py')))
classify = POLICY['classify']
CLASSIFICATION = '<!-- openqms-pr-classification -->'
PLAN = 'PR test plan'
ACCEPT = 'Preview human acceptance'
START = '<!-- preview-test-plan:start -->'
END = '<!-- preview-test-plan:end -->'
NOTICE = '<!-- openqms-preview-notice -->'
DEPLOYMENT_MARKER = re.compile(r'<!-- openqms-preview-deployment:([0-9a-f]{40}):([1-9][0-9]*) -->')
SHARED_ACTIVE_MARKER = re.compile(
    r'<!-- openqms-shared-test-active:([0-9a-f]{40}):([0-9a-f]{40}):'
    r'([0-9a-f]{64}):[0-9a-f]{32} -->'
)
PREVIEW_WORKFLOW = 'oracle-deploy.yml'
SHARED_TEST_WORKFLOW = 'oracle-shared-test.yml'
SHARED_TEST_URL = 'https://test.preview.openqms.smartindustry.world'
MAC_SHARED_TEST_URL = 'https://test-openqms.smartindustry.world'
SHARED_TEST_ARTIFACT = 'shared-test-publication'
D4_ARTIFACT = 'shared-test-d4-evidence'
D4_PORTALS = {
    SHARED_TEST_URL: 'https://d4.preview.openqms.smartindustry.world/',
    MAC_SHARED_TEST_URL: 'https://d4-test-openqms.smartindustry.world/',
}
D4_BLOCKED = {
    'controller-unavailable': '共享测试主机尚未安装验收部署控制器，平台维护人员需要同步受信主线',
    'provider-unavailable': '共享测试主机尚未安装 D4 服务，平台维护人员需要安装受审服务包',
    'provider-unconfigured': 'D4 服务尚未配置本机入口和已审核运行包',
    'runtime-unavailable': '共享测试主机缺少已审核的 Linux 接收程序或镜像',
    'role-unavailable': '本轮缺少验收计划要求的业务账号',
    'provider-failed': 'D4 服务发放异常，请查看共享测试工作流',
    'allocation-failed': '本轮合成任务或专用运行资源发放失败',
    'allocation-expired': '本轮 D4 专用账号和任务已到期，需重新发放',
    'portal-unavailable': '本轮 D4 HTTPS 入口尚未通过版本和连通性检查',
}


def shared_test_enabled():
    return os.environ.get('ORACLE_SHARED_TEST_ENABLED') == 'true'


def shared_test_url(receipt):
    url = receipt.get('url', SHARED_TEST_URL)
    if url not in (SHARED_TEST_URL, MAC_SHARED_TEST_URL):
        raise ValueError('Invalid shared test publication URL')
    return url


def preview_url(number, shared):
    return shared_test_url(shared) if shared else f'https://pr-{number}.preview.openqms.smartindustry.world'


def accepts_workflow_source(run, workflow):
    events = {'workflow_run', 'schedule', 'workflow_dispatch', 'issue_comment'} if workflow == SHARED_TEST_WORKFLOW else {'workflow_run'}
    return run.get('path') == f'.github/workflows/{workflow}' and run.get('event') in events


def epoch(value):
    return int(datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp())


LEGACY_HEADER = ('检查项', '操作步骤', '预期结果')
ITEM_HEADER = ('编号', '检查项', '环境', '角色', '场景', '操作步骤', '预期结果')
PUBLIC_SCENARIOS = {'read-only'}
D4_SCENARIOS = {'d4-deliver', 'd4-revoke'}
R6_CHAT_SCENARIOS = {'r6-chat-d4', 'r6-chat-d5'}
SHARED_SCENARIOS = {'write'} | D4_SCENARIOS | R6_CHAT_SCENARIOS
CHECKPOINT = re.compile(
    r'<!-- openqms-preview-checkpoint: ([a-z][a-z0-9-]{0,39}) (/[A-Za-z0-9/_-]{1,160}) -->'
)
FIXTURE_DECLARATION = re.compile(r'<!-- openqms-preview-fixture: (none|required) -->')
RESULT_LINE = re.compile(r'([a-z][a-z0-9-]{0,39})\s*[:：]\s*(通过|失败|受阻)')
REPORT_ID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'


class AcceptanceItem(NamedTuple):
    id: str
    title: str
    environment: str
    role: str
    scenario: str


class AcceptancePlan(NamedTuple):
    digest: str
    items: tuple[AcceptanceItem, ...]
    classified: bool
    fixture_required: bool
    checkpoints: dict[str, str]


def parse_plan(body):
    if not isinstance(body, str) or body.count(START) != 1 or body.count(END) != 1:
        raise ValueError('补充 PR 描述中的预览验收计划（使用 PR 模板）')
    plan = body.split(START)[1].split(END)[0].strip()
    if END not in body.split(START)[1] or re.search(r'请填写|待补充|(?i:\bTODO\b|\bTBD\b)', plan):
        raise ValueError('请用具体检查项替换验收计划占位内容')
    sections = re.split(r'^### (影响范围|验收步骤|权限与回归)\s*$', plan, flags=re.M)
    if len(sections) != 7 or sections[1::2] != ['影响范围', '验收步骤', '权限与回归']:
        raise ValueError('验收计划须包含影响范围、验收步骤、权限与回归')
    declarations = FIXTURE_DECLARATION.findall(sections[2])
    if plan.count('<!-- openqms-preview-fixture') != len(declarations) or len(declarations) > 1:
        raise ValueError('请在影响范围内使用 PR 模板声明专项测试数据，且只声明一次')
    fixture_required = declarations == ['required']
    scope = FIXTURE_DECLARATION.sub('', sections[2])
    if len(scope.strip()) < 8 or len(sections[6].strip()) < 8:
        raise ValueError('影响范围和权限与回归须说明具体检查内容')
    rows = [
        tuple(cell.strip() for cell in line.strip().strip('|').split('|'))
        for line in sections[4].splitlines() if line.strip().startswith('|')
    ]
    if len(rows) < 3 or len(rows) > 22 or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError('验收步骤须有完整表格和 1 至 20 条验收项')
    if rows[0] not in {LEGACY_HEADER, ITEM_HEADER}:
        raise ValueError('验收表格列名不正确')
    if not all(re.fullmatch(r':?-{3,}:?', cell) for cell in rows[1]):
        raise ValueError('验收表格分隔行不正确')
    if any(len(cell) < 2 for row in rows[2:] for cell in (row[-2], row[-1])):
        raise ValueError('每条验收步骤都须填写操作和预期结果')
    checkpoint_rows = CHECKPOINT.findall(sections[4])
    checkpoints = dict(checkpoint_rows)
    if (plan.count('<!-- openqms-preview-checkpoint') != len(checkpoint_rows)
            or len(checkpoints) != len(checkpoint_rows)
            or any('//' in path or path.startswith(('/api/', '/assets/'))
                   or path in ('/api', '/assets') for path in checkpoints.values())):
        raise ValueError('验收检查点须使用唯一编号和本站页面路径，例如 /supply-chain-risk-map')

    digest = hashlib.sha256(plan.encode()).hexdigest()
    if rows[0] == LEGACY_HEADER:
        if any(len(row[0]) < 2 for row in rows[2:]):
            raise ValueError('每条验收步骤都须填写检查项')
        if checkpoints:
            raise ValueError('声明验收检查点前，须使用带编号、环境和角色的验收表格')
        return AcceptancePlan(digest, (), False, fixture_required, {})

    items = []
    ids = set()
    for item_id, title, environment, role, scenario, _, _ in rows[2:]:
        if not re.fullmatch(r'[a-z][a-z0-9-]{0,39}', item_id) or item_id in ids or len(title) < 2:
            raise ValueError('验收项编号须为唯一的小写短标识，且须填写检查项名称')
        if environment == 'public' and role == 'viewer' and scenario in PUBLIC_SCENARIOS:
            pass
        elif environment == 'shared' and role in {'field_qe', 'manager'} and scenario in SHARED_SCENARIOS:
            pass
        else:
            raise ValueError('验收项环境、角色和场景不匹配，请使用 PR 模板中的组合')
        ids.add(item_id)
        items.append(AcceptanceItem(item_id, title, environment, role, scenario))
    if checkpoints.keys() - ids or any(
            item.id in checkpoints and item.scenario in D4_SCENARIOS for item in items):
        raise ValueError('检查点须对应计划中的非 D4 项目，D4 入口由部署流程分配')
    d4 = [item.scenario for item in items if item.scenario in D4_SCENARIOS]
    if len(d4) != len(set(d4)):
        raise ValueError('每个 D4 场景须在验收计划中唯一声明')
    r6_chat = [item for item in items if item.scenario in R6_CHAT_SCENARIOS]
    if r6_chat and (len(r6_chat) != 2 or {item.scenario for item in r6_chat} != R6_CHAT_SCENARIOS
                    or any(item.role != 'field_qe' or checkpoints.get(item.id) != '/capa' for item in r6_chat)):
        raise ValueError('R6 D4 和 D5 聊天须各声明一次，并使用现场质量工程师和 /capa 检查点')
    return AcceptancePlan(digest, tuple(items), True, fixture_required, checkpoints)


def test_plan(body):
    # The existing deploy authorization continues to accept valid legacy plans.
    # Human acceptance separately requires every item to declare its environment.
    return parse_plan(body).digest


def validate_checkpoint_routes(api, checkpoints, sha):
    if not re.fullmatch('[0-9a-f]{40}', sha or ''):
        raise ValueError('验收检查点缺少有效提交版本')
    entry = api.get(f'/contents/frontend/src/App.tsx?ref={sha}')
    try:
        if entry.get('type') != 'file' or entry.get('encoding') != 'base64':
            raise ValueError('invalid router metadata')
        router = base64.b64decode(entry['content']).decode()
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('无法读取当前版本的页面路由，验收检查点受阻') from error
    routes = [
        route.strip('/').split('/')
        for route in re.findall(r'<Route\s+path="(/[^"]*)"', router)
    ]
    for item, path in checkpoints.items():
        segments = path.strip('/').split('/')
        if not any(len(route) == len(segments)
                   and all(expected.startswith(':') or expected == actual
                           for expected, actual in zip(route, segments)) for route in routes):
            raise ValueError(f'{item}：当前版本未注册验收页面 {path}')


def validate_plan(api, pr, *, merge_sha=None):
    plan = parse_plan(pr.get('body'))
    if plan.checkpoints:
        validate_checkpoint_routes(api, plan.checkpoints, pr['head']['sha'])
        if merge_sha is not None and merge_sha != pr['head']['sha']:
            validate_checkpoint_routes(api, plan.checkpoints, merge_sha)
    if not plan.fixture_required:
        return plan.digest

    number = pr['number']
    if type(number) is not int or number <= 0:
        raise ValueError('专项测试数据缺少有效 PR 编号')
    path = f'backend/app/preview_fixtures/pr_{number}.py'

    def fixture_blob(sha, version):
        if not re.fullmatch('[0-9a-f]{40}', sha or ''):
            raise ValueError('专项测试数据缺少有效提交版本')
        listing = api.get(f'/git/trees/{sha}?recursive=1')
        if listing.get('truncated') is not False:
            raise ValueError('GitHub 文件列表不完整，无法确认专项测试数据')
        for entry in listing['tree']:
            if (entry['path'] == path and entry['type'] == 'blob'
                    and entry['mode'] in {'100644', '100755'} and entry['size'] > 0):
                return entry['sha']
        raise ValueError(f'{version}缺少专项种子文件 {path}')

    head_blob = fixture_blob(pr['head']['sha'], '当前 PR 提交')
    if merge_sha is not None and fixture_blob(merge_sha, '待部署版本') != head_blob:
        raise ValueError(f'待部署版本的专项种子与当前 PR 不一致：{path}')
    return plan.digest


def confirmation_commands(lines):
    return {' '.join(parts) for line in lines if (parts := line.split()) and parts[0] == '/preview-accept'}


def confirmation_rejection(comment, command, deployment_time, author, permission, independent):
    user = comment.get('user') or {}
    if user.get('type') != 'User' or permission not in {'write', 'maintain', 'admin'}:
        return '评论人需要仓库写权限'
    if independent and user.get('login') == author:
        return '本轮需要 PR 作者之外的验收人员确认'
    lines = (comment.get('body') or '').splitlines()
    if command not in confirmation_commands(lines):
        return '验收命令与当前提交、计划或测试轮次不匹配'
    if comment['created_at'] < deployment_time:
        return '评论早于本轮部署，请提交一条新评论'
    if len('\n'.join(line for line in lines if ' '.join(line.split()) != command).strip()) < 8:
        return '请补充实际测试结果或截图链接'
    return None


def accepted(comment, command, deployment_time, author, permission, independent=False):
    return confirmation_rejection(comment, command, deployment_time, author, permission, independent) is None


class RateLimitExceeded(RuntimeError):
    pass


class StatusQuotaExceeded(RuntimeError):
    pass


RECHECK_ACCEPTANCE = '验收证据需要重新核验'


def gh_api(*args, payload=None, retry=True):
    # Retry only explicit refusals, never an ambiguous write failure.
    delays = (60, 120, None) if retry else (None,)
    for delay in delays:
        try:
            return subprocess.run(
                ['gh', 'api', *args], check=True, stderr=subprocess.PIPE,
                input=json.dumps(payload).encode() if payload is not None else None,
                stdout=subprocess.PIPE if payload is None else subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as error:
            message = (error.stderr or b'').decode(errors='replace').strip()
            print(message, file=sys.stderr, flush=True)
            if not re.search(r'API rate limit exceeded|secondary rate limit|HTTP 429', message, re.I):
                raise
            if delay is None:
                raise RateLimitExceeded('GitHub API rate limit persisted after two retries' if retry
                                        else 'GitHub API rate limited the recovery request') from error
            print(f'GitHub API rate limited, retrying in {delay}s', file=sys.stderr, flush=True)
            time.sleep(delay)


class API:
    def __init__(self):
        self.repo = os.environ['GITHUB_REPOSITORY']
        self._shared_history = {}
        self._labels = None

    def shared_get(self, path, raw=False):
        # One reconciliation only. Live deployment, PR and permission checks use get().
        key = (path, raw)
        if key not in self._shared_history:
            result = self.get(path, raw=raw)
            if raw and len(result) > 8192:  # Receipts contain at most 4 KiB plus ZIP overhead.
                return result
            self._shared_history[key] = result
        return self._shared_history[key]

    def get(self, path, raw=False, *, retry=True):
        options = {} if retry else {'retry': False}
        result = gh_api(f'repos/{self.repo}{path}', **options).stdout
        if len(result) > 4 * 1024 * 1024:
            raise ValueError('GitHub response too large')
        return result if raw else json.loads(result)

    def original_ci_review(self, review):
        # REST supplies the live review state but omits edit metadata.
        node_id = review.get('node_id')
        if not re.fullmatch(r'[A-Za-z0-9_+/=-]{1,200}', node_id or ''):
            raise ValueError('CI 签收缺少评审对象标识')
        query = ('query($id: ID!) { node(id: $id) { ... on PullRequestReview '
                 '{ id body state lastEditedAt editor { login } } } }')
        result = gh_api('graphql', '-f', f'query={query}', '-f', f'id={node_id}')
        payload = json.loads(result.stdout)
        node = (payload.get('data') or {}).get('node')
        if (payload.get('errors') or not isinstance(node, dict)
                or node.keys() != {'id', 'body', 'state', 'lastEditedAt', 'editor'}
                or (node['id'], node['body'], node['state']) != (node_id, review['body'], 'APPROVED')):
            raise ValueError('CI 签收无法确认原始评审')
        if node['lastEditedAt'] is not None:
            epoch(node['lastEditedAt'])
            return False
        if node['editor'] is not None:
            raise ValueError('CI 签收的评审编辑记录不完整')
        return True

    def pages(self, path):
        out = []
        for page in range(1, 11):
            batch = self.get(f'{path}{"&" if "?" in path else "?"}per_page=100&page={page}')
            out.extend(batch)
            if len(batch) < 100:
                return out
        raise ValueError('Too many metadata pages; refusing incomplete authorization')

    def status(self, sha, context, state, message, *, retry=True):
        payload = dict(state=state, context=context, description=message[:140],
                       target_url=os.environ['GITHUB_SERVER_URL']+'/'+self.repo+'/actions/runs/'+os.environ['GITHUB_RUN_ID'])
        try:
            options = {} if retry else {'retry': False}
            gh_api('--method', 'POST', f'repos/{self.repo}/statuses/{sha}', '--input', '-', payload=payload, **options)
        except subprocess.CalledProcessError as error:
            if b'This SHA and context has reached the maximum number of statuses.' in (error.stderr or b''):
                raise StatusQuotaExceeded(context) from error
            raise

    def latest_statuses(self, sha, *, retry=True):
        latest = {}
        # Use the status history because the combined endpoint omits creator.
        options = {} if retry else {'retry': False}
        for status in self.get(f'/commits/{sha}/statuses?per_page=100', **options):
            if status['context'] in (PLAN, ACCEPT):
                latest.setdefault(status['context'], status)
        return latest

    def hold_draft(self, row, sha):
        """Block an exhausted head whose old successful status cannot be revoked."""
        path = f'/pulls/{row["number"]}'
        pr = self.get(path)
        if pr['state'] != 'open' or pr['head']['sha'] != sha or pr['base']['ref'] != 'main':
            return 'PR 已关闭、改换目标或更新提交'
        if not pr['draft']:
            gh_api('--method', 'POST', 'graphql', '--input', '-', payload={
                'query': '''mutation($id: ID!) {
                  convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { isDraft } }
                }''',
                'variables': {'id': pr['node_id']},
            })
            pr = self.get(path)
            if not pr['draft']:
                raise ValueError('无法确认 PR 已转为草稿，需立即人工核对旧成功状态')
        return '草稿已阻止合并，需更新提交后再请求验收'

    def classification_label(self, pr, decision):
        colors = {'auto-acceptance': '2DA44E', 'needs-human-acceptance': 'FBCA04'}
        wanted = decision.label
        current = {label['name'] for label in pr['labels']}
        path = f'repos/{self.repo}/issues/{pr["number"]}/labels'
        for stale in current.intersection(colors) - {wanted}:
            gh_api('--method', 'DELETE', f'{path}/{stale}')
        if wanted not in current:
            if self._labels is None:
                self._labels = {label['name'] for label in self.pages('/labels')}
            if wanted not in self._labels:
                gh_api('--method', 'POST', f'repos/{self.repo}/labels', '--input', '-',
                       payload=dict(name=wanted, color=colors[wanted]))
                self._labels.add(wanted)
            gh_api('--method', 'POST', path, '--input', '-', payload=dict(labels=[wanted]))

    def notice(self, number, body, create=True, *, replace_if=None, marker=NOTICE):
        comments = self.pages(f'/issues/{number}/comments')
        owned = [c for c in comments if c.get('user', {}).get('login') == 'github-actions[bot]'
                 and c.get('user', {}).get('type') == 'Bot' and (c.get('body') or '').startswith(marker)]
        if len(owned) > 1:
            raise ValueError('Duplicate preview notices; refusing ambiguous update')
        if owned and owned[0]['body'] == body:
            return
        if not owned and not create:
            return
        if replace_if is not None and (not owned or not replace_if(owned[0]['body'])):
            return
        path = f'/issues/comments/{owned[0]["id"]}' if owned else f'/issues/{number}/comments'
        method = 'PATCH' if owned else 'POST'
        gh_api('--method', method, f'repos/{self.repo}{path}', '--input', '-', payload=dict(body=body))


def deployment_marker(sha, run_id):
    return f'<!-- openqms-preview-deployment:{sha}:{run_id} -->'


def deployment_notice(api, number, sha, result, *, shared=False):
    pr = api.get(f'/pulls/{number}')
    if (pr['state'] != 'open' or pr['merge_commit_sha'] != sha
            or pr['head']['repo']['full_name'] != api.repo):
        return  # A stale job must not overwrite a new version or released notice.
    run_id = int(os.environ['GITHUB_RUN_ID'])
    url = f'https://github.com/{api.repo}/actions/runs/{run_id}'
    phase = '测试环境正在部署' if result == 'started' else '测试环境部署未完成'
    detail = ('CI 已通过，正在构建、迁移并验证预览环境。地址尚未就绪，请等待完成通知。'
              if result == 'started' else '部署失败或取消，当前版本不能用于验收。请查看发布记录中的失败步骤。')
    address = '' if shared else f'预期地址：{preview_url(number, False)}\n\n'
    api.notice(number, f'{NOTICE}\n{deployment_marker(pr["head"]["sha"], run_id)}\n'
               f'### {phase}\n\n{detail}\n\n'
               f'{address}'
               f'当前提交：`{pr["head"]["sha"]}`\n\n[发布记录]({url})')


def deployment_notice_from_run(api, pr, run):
    sha = pr['head']['sha']
    url = f'https://github.com/{api.repo}/actions/runs/{run["id"]}'
    shared = accepts_workflow_source(run, SHARED_TEST_WORKFLOW)
    address = '' if shared else f'\n\n预期地址：{preview_url(pr["number"], False)}'
    api.notice(pr['number'], f'{NOTICE}\n{deployment_marker(sha, run["id"])}\n'
               '### 测试环境部署未完成\n\n部署失败或取消，当前版本不能用于验收。'
               f'{address}'
               f'\n\n[发布记录]({url})')


def bot_notices(api, number):
    return [
        c['body'] for c in api.pages(f'/issues/{number}/comments')
        if c.get('user', {}).get('login') == 'github-actions[bot]'
        and c.get('user', {}).get('type') == 'Bot' and (c.get('body') or '').startswith(NOTICE)
    ]


def latest_notified_deployment(api, pr):
    workflow = SHARED_TEST_WORKFLOW if shared_test_enabled() else PREVIEW_WORKFLOW
    other = PREVIEW_WORKFLOW if shared_test_enabled() else SHARED_TEST_WORKFLOW
    for body in bot_notices(api, pr['number']):
        match = DEPLOYMENT_MARKER.search(body)
        if match and match[1] == pr['head']['sha']:
            run = api.get(f'/actions/runs/{match[2]}')
            if accepts_workflow_source(run, other):
                return None  # A notification from the previous mode cannot establish readiness.
            if not accepts_workflow_source(run, workflow):
                raise ValueError('Invalid deployment notification source')
            return run
    return None


def acceptance_command(pr, run, digest):
    command = f'/preview-accept {pr["head"]["sha"]} {run["id"]} {digest}'
    if receipt := run.get('shared_test'):
        command += ' ' + receipt['queue_lease']
    return command


def acceptance_template(pr, run, digest):
    lines = [acceptance_command(pr, run, digest)]
    if run.get('shared_test'):
        lines.extend(f'{item.id}: <通过、失败或受阻>' for item in parse_plan(pr.get('body')).items)
    return '\n'.join(lines)


def shared_identity(head, merge, plan, lease):
    return ':'.join((head, merge, plan, lease))


def ready_notice(pr, run, digest):
    number = pr['number']
    sha = pr['head']['sha']
    shared = run.get('shared_test')
    url = preview_url(number, shared)
    template = acceptance_template(pr, run, digest)
    if shared:
        validity = f'共享测试位当前用于 PR #{number}，等待人工验收。\n\n'
        if (shared.get('acceptance_environment') or {}).get('r6_chat'):
            validity = f'PR #{number} 的 R6 聊天验收凭证已自动生成，等待人工签收。\n\n'
        ending = '验收后会清理测试资源并切换至下一项。'
        identity = shared_identity(sha, shared['sha'], digest, shared['queue_lease'])
        marker = f'<!-- openqms-shared-test-active:{identity} -->\n'
    else:
        validity = marker = ''
        ending = '更新提交或验收计划后需重新确认。合并或关闭 PR 后，预览资源会自动释放。'
    return (f'{NOTICE}\n{deployment_marker(sha, run["id"])}\n{marker}### 测试环境已就绪\n\n'
            f'{validity}- 测试地址：{url}\n- 当前提交：`{sha}`\n'
            f'- 实际部署版本：`{pr["merge_commit_sha"]}`\n'
            f'- [发布记录](https://github.com/{run["repository"]["full_name"]}/actions/runs/{run["id"]})\n\n'
            f'完成 PR 中的验收步骤后，复制下面的模板到一条新评论，填写各项结果，并附实际测试说明或截图。\n\n'
            f'```text\n{template}\n```\n\n'
            f'验收状态和未通过原因会显示在 PR 检查中。 [验收检查](https://github.com/{run["repository"]["full_name"]}/pull/{number}/checks)\n\n'
            f'{ending}')


def cleanup_notice(api, number, result):
    pr = api.get(f'/pulls/{number}')
    if pr['state'] != 'closed':
        raise ValueError('PR reopened; refusing stale cleanup notification')
    if result == 'success':
        text = '预览资源已释放\n\nPR 已合并或关闭。预览路由、容器、数据卷、私网及预览 secret 文件的清理流程已完成，测试地址已停用。生产环境与共享基础设施保留。'
    else:
        text = '预览资源清理未完成\n\n自动清理失败或中断，请检查清理工作流并重试；当前不能确认资源已释放。'
    run_url = os.environ['GITHUB_SERVER_URL']+'/'+api.repo+'/actions/runs/'+os.environ['GITHUB_RUN_ID']
    api.notice(number, f'{NOTICE}\n### {text}\n\n[清理记录]({run_url})')


def publication_receipt(get, artifact, filename='preview-publication.json'):
    data = get(f'/actions/artifacts/{artifact["id"]}/zip', raw=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != filename or entries[0].file_size > 4096:
            raise ValueError('Invalid publication receipt')
        receipt = json.loads(archive.read(entries[0]))
        if not isinstance(receipt, dict):
            raise ValueError('Invalid publication receipt')
        return receipt


def receipt_matches(api, pr, receipt):
    return (type(receipt.get('pr')) is int and receipt['pr'] == pr['number']
            and receipt.get('head') == pr['head']['sha']
            and receipt.get('sha') == pr['merge_commit_sha']
            and receipt.get('repository') == api.repo)


def shared_artifacts(api, name):
    default = api.shared_get('')['default_branch']
    for page in range(1, 11):
        response = api.shared_get(f'/actions/artifacts?name={name}&per_page=100&page={page}')
        artifacts = response['artifacts']
        for artifact in artifacts:
            if artifact['name'] != name or artifact['expired']:
                continue
            reference = artifact.get('workflow_run') or {}
            run_id = reference.get('id')
            if (reference.get('head_branch') != default or type(run_id) is not int or run_id <= 0):
                continue
            run = api.shared_get(f'/actions/runs/{run_id}')
            if (accepts_workflow_source(run, SHARED_TEST_WORKFLOW) and run['head_branch'] == default
                    and run.get('conclusion') == 'success' and run.get('status') == 'completed'
                    and run.get('repository', {}).get('full_name') == api.repo):
                yield run, artifact
        if len(artifacts) < 100:
            return
    raise ValueError('Too many shared test artifacts')


def d4_roles(plan):
    return {item.scenario: item.role for item in plan.items if item.scenario in D4_SCENARIOS}


def d4_scenarios(plan):
    return set(d4_roles(plan))


def r6_chat_required(plan):
    return any(item.scenario in R6_CHAT_SCENARIOS for item in plan.items)


def r6_report_id(lease):
    return str(uuid5(NAMESPACE_URL, f'openqms.test/r6/r6-{lease}/8d'))


R6_STEPS = {
    'ready': ('点击「AI 分析根因」，核对候选并填入 D4', '等待 D4 根因确认和验证'),
    'confirmed': ('已确认根因，请在报告中完成独立验证', '等待 D4 验证'),
    'verified': ('已确认并验证根因', '进入 D5，点击「AI 生成措施」并采纳一项'),
}


def valid_r6_progress(progress):
    return (isinstance(progress, dict) and set(progress) == {'report_id', 'stage'}
            and isinstance(progress['stage'], str) and progress['stage'] in R6_STEPS
            and isinstance(progress['report_id'], str) and bool(re.fullmatch(REPORT_ID, progress['report_id'])))


def valid_r6_chat_evidence(evidence):
    if (not isinstance(evidence, dict)
            or set(evidence) != {'sha256', 'completed_at', 'report_id', 'model', 'protocol', 'egress'}
            or evidence['model'] != 'gpt-6.1-terra' or evidence['protocol'] != 'responses'):
        return False
    egress = evidence['egress']
    if (not isinstance(egress, dict) or set(egress) != {'d4', 'd5'}
            or any(not isinstance(row, dict) or set(row) != {'attempt_id', 'delivered_id'}
                   for row in egress.values())):
        return False
    ids = [evidence['report_id'], *egress['d4'].values(), *egress['d5'].values()]
    return (all(isinstance(value, str) and re.fullmatch(REPORT_ID, value) and UUID(value).int for value in ids)
            and len(set(ids)) == len(ids)
            and isinstance(evidence['sha256'], str)
            and re.fullmatch(r'[0-9a-f]{64}', evidence['sha256']) is not None
            and type(evidence['completed_at']) is int and evidence['completed_at'] > 0)


def valid_d4_preparation(d4, expected, origin):
    if not isinstance(d4, dict):
        return False
    if d4.get('state') == 'blocked':
        return (set(d4) == {'state', 'reason'} and isinstance(d4['reason'], str)
                and d4['reason'] in D4_BLOCKED)
    return (set(d4) == {'state', 'url', 'expires_at', 'scenarios'}
            and d4['state'] == 'ready' and d4['url'] == D4_PORTALS[origin]
            and type(d4['expires_at']) is int and 0 < d4['expires_at'] < 2**32
            and d4['scenarios'] == sorted(expected))


def valid_d4_evidence(proofs):
    return (isinstance(proofs, dict) and set(proofs) <= {'d4-deliver', 'd4-revoke'}
            and all(isinstance(proof, dict) and set(proof) == {'sha256', 'completed_at', 'expires_at'}
                    and isinstance(proof['sha256'], str) and re.fullmatch(r'[0-9a-f]{64}', proof['sha256'])
                    and type(proof['completed_at']) is int and type(proof['expires_at']) is int
                    and 0 < proof['completed_at'] < proof['expires_at']
                    for proof in proofs.values()))


def shared_d4_evidence(api, receipt, deployment, required):
    identity = ('repository', 'pr', 'head', 'sha', 'queue_lease', 'plan', 'expires_at')
    for run, artifact in shared_artifacts(api, D4_ARTIFACT):
        evidence = publication_receipt(api.shared_get, artifact, 'd4-evidence.json')
        if (evidence.get('deployment_run') != deployment['id']
                or any(evidence.get(key) != receipt[key] for key in identity)
                or shared_test_url(evidence) != shared_test_url(receipt)):
            continue
        proofs = evidence.get('proofs')
        d4 = receipt.get('acceptance_environment', {}).get('d4')
        # A human can operate the portal as soon as publication posts the link,
        # before that Actions run completes. Match the issued window as well.
        since = epoch(deployment['updated_at'])
        if d4 and d4['state'] == 'ready':
            since = d4['expires_at'] - 3600
        if (not valid_d4_evidence(proofs) or not required <= proofs.keys()
                or any(proof['completed_at'] < since or proof['completed_at'] > epoch(run['updated_at'])
                       or (d4 and proof['expires_at'] != d4.get('expires_at')) for proof in proofs.values())):
            continue
        return proofs
    return {}


def shared_publication(api, pr, queue_lease):
    # Successful polls without a deployment do not count toward discovery.
    plan = parse_plan(pr.get('body'))
    for run, artifact in shared_artifacts(api, SHARED_TEST_ARTIFACT):
        receipt = publication_receipt(api.shared_get, artifact)
        if not receipt_matches(api, pr, receipt):
            continue
        lease = receipt.get('queue_lease')
        expires = receipt.get('expires_at')
        if (not isinstance(lease, str) or not re.fullmatch(r'[0-9a-f]{32}', lease)
                or (expires is not None and (type(expires) is not int or not 0 < expires < 2**32))):
            raise ValueError('Invalid shared test lease receipt')
        if receipt.get('plan') == plan.digest and (queue_lease is None or lease == queue_lease):
            origin = shared_test_url(receipt)
            if (environment := receipt.get('acceptance_environment')) is not None:
                checkpoints = environment.get('checkpoints') if isinstance(environment, dict) else None
                required = d4_scenarios(plan)
                expected = {'checkpoints'} | ({'d4'} if required else set())
                if r6_chat_required(plan) and isinstance(environment, dict):
                    if 'r6_chat' in environment:
                        expected.add('r6_chat')
                        evidence = environment['r6_chat']
                        if (not valid_r6_chat_evidence(evidence) or evidence['report_id'] != r6_report_id(lease)
                                or evidence['completed_at'] > epoch(run['updated_at'])):
                            raise ValueError('Invalid R6 chat evidence')
                    elif 'r6_progress' in environment:
                        expected.add('r6_progress')
                        progress = environment['r6_progress']
                        if not valid_r6_progress(progress) or progress['report_id'] != r6_report_id(lease):
                            raise ValueError('Invalid R6 chat progress')
                if (not isinstance(environment, dict) or not isinstance(checkpoints, list)
                        or any(not isinstance(item, str) or item not in plan.checkpoints for item in checkpoints)
                        or len(checkpoints) != len(set(checkpoints))
                        or set(environment) != expected
                        or (required and not valid_d4_preparation(environment.get('d4'), required, origin))):
                    raise ValueError('Invalid shared acceptance environment receipt')
            # Proofs can only come from the separately named trusted workflow artifact.
            d4 = (receipt.get('acceptance_environment') or {}).get('d4')
            if (required := d4_scenarios(plan)) and (not d4 or d4['state'] == 'ready'):
                run = dict(run, d4_evidence=shared_d4_evidence(api, receipt, run, required))
            return dict(run, shared_test=receipt)
    return None


def publication(api, pr, *, queue_lease=None, shared=None):
    # Only main's successful trusted deployment workflow may attest publication.
    if shared is None:
        shared = queue_lease is not None or shared_test_enabled()
    if shared:
        return shared_publication(api, pr, queue_lease)
    runs = api.get(f'/actions/workflows/{PREVIEW_WORKFLOW}/runs?status=success&per_page=100')['workflow_runs']
    default = api.get('')['default_branch']
    for run in runs:
        if run.get('head_branch') != default or not accepts_workflow_source(run, PREVIEW_WORKFLOW):
            continue
        artifacts = api.get(f'/actions/runs/{run["id"]}/artifacts?per_page=100')
        if artifacts['total_count'] > 100:
            raise ValueError('Too many publication artifacts')
        matches = [a for a in artifacts['artifacts'] if a['name'] == 'preview-publication' and not a['expired']]
        if len(matches) == 1 and receipt_matches(api, pr, publication_receipt(api.get, matches[0])):
            return run
    return None


def same_release(current, pr, digest):
    return (current['state'] == 'open'
            and current['head']['sha'] == pr['head']['sha']
            and current['merge_commit_sha'] == pr['merge_commit_sha']
            and test_plan(current.get('body')) == digest)


def deployment_after_reopen(api, pr, run):
    lifecycle = [event['created_at'] for event in api.pages(f'/issues/{pr["number"]}/timeline')
                 if event.get('event') in {'closed', 'reopened'}]
    return not lifecycle or run['updated_at'] > max(lifecycle)


def result_rejection(items, lines):
    expected = [item.id for item in items]
    matches = [match.groups() for line in lines if (match := RESULT_LINE.fullmatch(line.strip()))]
    counts = Counter(item for item, _ in matches)
    missing = [item for item in expected if item not in counts]
    unexpected = sorted(counts.keys() - set(expected))
    duplicates = [item for item in expected if counts[item] > 1]
    failures = [f'{item}（{result}）' for item, result in matches if item in expected and result != '通过']
    reasons = [label + ' ' + '、'.join(values) for label, values in (
        ('缺少验收结果', missing), ('计划没有这些验收项', unexpected),
        ('验收项重复', duplicates), ('验收项未通过', failures),
    ) if values]
    return '。'.join(reasons) or None


def acceptance_result(api, pr, run, digest, *, released_at=None):
    command = acceptance_command(pr, run, digest)
    independent = os.environ.get('REQUIRE_INDEPENDENT_REVIEWER') == 'true'
    shared = run.get('shared_test')
    items = ()
    proofs = run.get('d4_evidence', {})
    if shared:
        plan = parse_plan(pr.get('body'))
        if shared['plan'] != digest:
            return None, '验收计划已更新，等待当前计划的发布回执'
        if blockers := shared_blockers(plan, shared, proofs):
            return None, '。'.join(blockers)
        r6_chat = (shared.get('acceptance_environment') or {}).get('r6_chat') if r6_chat_required(plan) else None
        if not deployment_after_reopen(api, pr, run):
            return None, 'PR 已重新打开，等待本轮预览部署'
        items = plan.items
        if proofs and released_at is None and any(
                int(datetime.now(timezone.utc).timestamp()) >= proof['expires_at'] for proof in proofs.values()):
            return None, '本轮 D4 专用验收回执已到期'
    latest_rejection = None
    for comment in reversed(api.pages(f'/issues/{pr["number"]}/comments')):
        user = comment.get('user') or {}
        login = user.get('login', '')
        if user.get('type') != 'User' or not re.fullmatch(r'[A-Za-z0-9-]+', login):
            continue
        lines = (comment.get('body') or '').splitlines()
        commands = confirmation_commands(lines)
        if not commands:
            continue
        if command not in commands:
            latest_rejection = latest_rejection or '验收命令与当前提交、计划或测试轮次不匹配，请复制本轮模板'
            continue
        if shared:
            last_edit = epoch(comment.get('updated_at') or comment['created_at'])
            if r6_chat and epoch(comment['created_at']) < r6_chat['completed_at']:
                latest_rejection = latest_rejection or '评论必须在本轮 R6 聊天业务复核完成后提交'
                continue
            if proofs and any(
                    epoch(comment['created_at']) < proof['completed_at'] or last_edit >= proof['expires_at']
                    for proof in proofs.values()):
                latest_rejection = latest_rejection or '评论必须在本轮 D4 回执生成后、有效期内提交'
                continue
            if released_at is not None and last_edit >= released_at:
                latest_rejection = latest_rejection or '评论在本轮测试位回收后提交或修改'
                continue
        if items and (reason := result_rejection(items, lines)):
            latest_rejection = latest_rejection or reason
            continue
        permission = api.get(f'/collaborators/{login}/permission')['permission']
        reason = confirmation_rejection(comment, command, run['updated_at'], pr['user']['login'],
                                        permission, independent)
        if reason:
            latest_rejection = latest_rejection or reason
            continue
        if not same_release(api.get(f'/pulls/{pr["number"]}'), pr, digest):
            raise ValueError('PR changed during acceptance; rerun required')
        return comment, None
    return None, latest_rejection or '等待有写权限的验收人员提交本轮验收评论'


def verified_acceptance(api, pr, run, digest, *, released_at=None):
    comment, _ = acceptance_result(api, pr, run, digest, released_at=released_at)
    return comment


def shared_preparation_blockers(plan, receipt, *, now=None):
    if not plan.classified:
        return {'plan': '计划需要逐项声明环境、角色和场景'}
    issued_roles = receipt.get('test_roles', [])
    if (not isinstance(issued_roles, list)
            or any(role not in ('field_qe', 'manager') for role in issued_roles)):
        issued_roles = []
    environment = receipt.get('acceptance_environment') or {}
    d4 = environment.get('d4')
    chat, progress = environment.get('r6_chat'), environment.get('r6_progress')
    report = r6_report_id(receipt.get('queue_lease'))
    valid_chat = ('r6_progress' not in environment and valid_r6_chat_evidence(chat)
                  and chat['report_id'] == report)
    valid_progress = ('r6_chat' not in environment and valid_r6_progress(progress)
                      and progress['report_id'] == report)
    blockers = {}
    for item in plan.items:
        if item.environment == 'shared' and item.role not in issued_roles:
            blockers[item.id] = '需要发放本轮合成业务账号'
        elif item.id in plan.checkpoints and item.id not in environment.get('checkpoints', ()):
            blockers[item.id] = '本轮验收检查点尚未通过页面和版本检查'
        elif item.scenario in R6_CHAT_SCENARIOS and not (valid_chat or valid_progress):
            blockers[item.id] = '本轮报告或模型授权未通过复核，请检查共享站配置和租约'
        elif item.scenario in D4_SCENARIOS and d4:
            if d4['state'] == 'blocked':
                blockers[item.id] = D4_BLOCKED[d4['reason']]
            elif now is not None and now >= d4['expires_at']:
                blockers[item.id] = D4_BLOCKED['allocation-expired']
    return blockers


def shared_blockers(plan, receipt, proofs=None, *, now=None):
    blockers = shared_preparation_blockers(plan, receipt, now=now)
    proofs = proofs if proofs and valid_d4_evidence(proofs) else {}
    environment = receipt.get('acceptance_environment') or {}
    for item in plan.items:
        if item.scenario in R6_CHAT_SCENARIOS and item.id not in blockers and 'r6_progress' in environment:
            stage = environment['r6_progress']['stage']
            if stage != 'verified' or item.scenario == 'r6-chat-d5':
                blockers[item.id] = R6_STEPS[stage][0 if item.scenario == 'r6-chat-d4' else 1]
        if item.id in blockers or item.scenario not in D4_SCENARIOS:
            continue
        proof = proofs.get(item.scenario)
        if proof is None or (now is not None and now >= proof['expires_at']):
            blockers[item.id] = ('等待验收人员在专用网页操作并生成回执' if environment.get('d4')
                                 else '需要经核验的 Linux receiver 及浏览器交付回执')
    return [f'{item}：{reason}' for item, reason in blockers.items()]


def shared_checkpoint_lines(plan, receipt, proofs=None, *, now):
    blocked = shared_preparation_blockers(plan, receipt, now=now)
    environment = receipt.get('acceptance_environment') or {}
    d4 = environment.get('d4')
    origin = shared_test_url(receipt)
    lines = []
    for item in plan.items:
        if reason := blocked.get(item.id):
            lines.append(f'- `{item.id}` · 受阻 · {reason}')
            continue
        if item.scenario in D4_SCENARIOS and not d4:
            state = '已收到操作回执' if item.scenario in (proofs or {}) else '受阻 · 尚无本轮 D4 入口发放记录'
            lines.append(f'- `{item.id}` · {state}')
            continue
        url = d4['url'] if item.scenario in D4_SCENARIOS else origin + plan.checkpoints.get(item.id, '/')
        state = '可以开始验收'
        if item.scenario in (proofs or {}):
            state = '已收到操作回执'
        if item.scenario in R6_CHAT_SCENARIOS:
            record = environment.get('r6_chat') or environment['r6_progress']
            url = f'{origin}/capa/{record["report_id"]}'
            if 'r6_chat' in environment:
                state = '已核验，等待人工签收'
            else:
                steps = R6_STEPS[record['stage']]
                state = steps[0 if item.scenario == 'r6-chat-d4' else 1]
        lines.append(f'- [`{item.id}`]({url}) · `{item.role}` · {state}')
    return '\n'.join(lines)


def shared_test_ready_notice(api, pr, run, digest):
    receipt = run['shared_test']
    if (not receipt_matches(api, pr, receipt) or receipt['plan'] != digest
            or not deployment_after_reopen(api, pr, run)
            or not same_release(api.get(f'/pulls/{pr["number"]}'), pr, digest)):
        return
    if retired := shared_release_marker(api, pr, digest):
        if (retired['lease'] == receipt['queue_lease']
                or epoch(run['updated_at']) <= retired['released_at']):
            return  # A poll cannot put a retired lease or older publication back.
    plan = parse_plan(pr.get('body'))
    now = int(datetime.now(timezone.utc).timestamp())
    proofs = run.get('d4_evidence')
    blockers = shared_blockers(plan, receipt, proofs, now=now)
    prepared = receipt.get('acceptance_environment')
    if not blockers:
        notice = ready_notice(pr, run, digest)
    else:
        marker = shared_identity(receipt['head'], receipt['sha'], digest, receipt['queue_lease'])
        environment_blocked = shared_preparation_blockers(plan, receipt, now=now)
        waiting_for_browser = prepared and not environment_blocked
        title = '测试环境已就绪，等待验收操作' if waiting_for_browser else '测试站点已就绪，部分验收受阻'
        if waiting_for_browser and prepared.get('r6_progress'):
            title = '🟢 可以开始验收' if prepared['r6_progress']['stage'] == 'ready' else '验收进行中'
            url = f'{shared_test_url(receipt).rstrip("/")}/capa/{prepared["r6_progress"]["report_id"]}'
            details = (f'[打开 8D 报告，体验 AI 根因分析与措施生成]({url})。选择质量工程师 `demo-engineer` 登录，'
                       '在同一份合成报告中完成操作。'
                       '以下是上次核验的进度。确认并验证 D4 根因、采纳 D5 措施后，系统会自动核验并在本评论补上签收指令。')
        elif waiting_for_browser:
            details = '完成专用网页上的操作后，机器人会补上本轮验收命令。'
        else:
            details = '' if prepared else '\n'.join(f'- {blocker}' for blocker in blockers)
        notice = (f'{NOTICE}\n{deployment_marker(receipt["head"], run["id"])}\n'
                  f'<!-- openqms-shared-test-active:{marker} -->\n'
                  f'### PR #{pr["number"]} {title}\n\n'
                  f'{shared_test_url(receipt)} · 当前版本 `{receipt["sha"]}`')
        if details:
            notice += f'\n\n{details}'
    if plan.classified and (prepared or not blockers):
        notice += '\n\n' + shared_checkpoint_lines(plan, receipt, proofs, now=now)
    api.notice(pr['number'], notice)
    return True


def shared_publication_notice(api, receipt):
    # Called by the serialized shared-test job after it uploads its own receipt.
    # Acceptance still discovers receipts only from completed, successful runs.
    run_id = int(os.environ['GITHUB_RUN_ID'])
    run = api.get(f'/actions/runs/{run_id}')
    if (run['id'] != run_id or run['status'] != 'in_progress'
            or not accepts_workflow_source(run, SHARED_TEST_WORKFLOW)
            or run['head_branch'] != api.get('')['default_branch']
            or run['repository']['full_name'] != api.repo):
        raise ValueError('Invalid shared test publication notification source')
    pr = api.get(f'/pulls/{receipt["pr"]}')
    updated = shared_test_ready_notice(api, pr, dict(run, shared_test=receipt), receipt['plan'])
    if os.environ.get('R6_REFRESH') and not updated:
        raise ValueError('R6 refresh notification no longer matches this publication')


def shared_test_released_notice(api, slot):
    identity = shared_identity(slot['head'], slot['merge'], slot['plan'], slot['lease'])
    notices = bot_notices(api, slot['pr'])
    if any(f'<!-- openqms-shared-test-release:{identity}:' in body for body in notices):
        return  # Retry must preserve the original cutoff for comments.
    matches_active = any(f'<!-- openqms-shared-test-active:{identity} -->' in body for body in notices)
    if not matches_active:
        if any('<!-- openqms-shared-test-active:' in body for body in notices):
            return  # The comment is already for another lease.
        pr = api.get(f'/pulls/{slot["pr"]}')
        if pr['head']['sha'] != slot['head'] or pr['merge_commit_sha'] != slot['merge']:
            return
        try:
            if test_plan(pr.get('body')) != slot['plan']:
                return
        except ValueError:
            return
    cutoff = int(datetime.now(timezone.utc).timestamp())
    marker = f'<!-- openqms-shared-test-release:{identity}:{slot["outcome"]}:{cutoff} -->'
    if slot['outcome'] == 'deploy-failed':
        heading = '共享测试部署失败'
        detail = '本轮部署失败，当前版本没有可用于验收的测试环境。失败资源已回收，修复后可重试。'
        run_id = os.environ.get('GITHUB_RUN_ID', '')
        repo = os.environ.get('GITHUB_REPOSITORY', '')
        if (repo == api.repo and re.fullmatch(r'[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9_.-]+', repo)
                and re.fullmatch(r'[1-9][0-9]*', run_id)):
            detail += f'\n\n[工作流日志](https://github.com/{repo}/actions/runs/{run_id})'
    else:
        heading = '共享测试位已清理'
        if slot['outcome'] == 'switched':
            detail = '管理员切换了测试位，本 PR 可在后续轮次继续验收。'
        else:
            detail = '本轮验收已完成。' if slot['outcome'] == 'passed' else '本轮测试位已结束，人工验收检查仍需通过。'
        detail += '固定测试地址将用于队列中的下一项。'
    api.notice(slot['pr'], f'{NOTICE}\n{marker}\n### {heading}\n\n{detail}\n\n版本：`{slot["head"]}`')


def shared_release_marker(api, pr, digest):
    for body in bot_notices(api, pr['number']):
        match = re.search(
            r'<!-- openqms-shared-test-release:([0-9a-f]{40}):([0-9a-f]{40}):([0-9a-f]{64}):'
            r'([0-9a-f]{32}):(passed|failed|deploy-failed|expired|superseded|switched):([0-9]+) -->',
            body,
        )
        if match and match.group(1, 2, 3) == (pr['head']['sha'], pr['merge_commit_sha'], digest):
            return {'lease': match[4], 'outcome': match[5], 'released_at': int(match[6])}
    return None


def invalidate_shared_notice(api, pr, digest, waiting):
    number = pr['number']
    head = pr['head']['sha']
    merge = pr['merge_commit_sha']

    def superseded(body):
        if active := SHARED_ACTIVE_MARKER.search(body):
            return active[1] != head or (merge is not None and active[2] != merge) or active[3] != digest
        if deployment := DEPLOYMENT_MARKER.search(body):
            return deployment[1] != head
        return False

    if not any(superseded(body) for body in bot_notices(api, number)):
        return

    def replace(body):
        # Re-read the bot comment and PR before replacing them: publication
        # may have advanced while this reconciliation was reading metadata.
        if not superseded(body):
            return False
        current = api.get(f'/pulls/{number}')
        return (current['state'] == 'open'
                and current['head']['sha'] == head
                and current['merge_commit_sha'] == merge
                and current.get('body') == pr.get('body'))

    api.notice(number, waiting, create=False, replace_if=replace)


CI_SIGNOFF_REPOSITORY = 'Open-Industry-System/OpenQMS'
CI_SIGNOFF_REPOSITORY_ID = 1264706707
CI_SIGNOFF_WORKFLOW_ID = 295249457
# Exact ordinary blobs reviewed at 62085298. Updating the envelope requires
# a separate change on trusted main, including when a rebase changes a blob.
CI_SIGNOFF_FILES = {
    'backend/tests/ci/fmea_impact_gates.py': (None, 'aef0418119f9233f418490d98f873d2fbff95418'),
    'backend/tests/ci/r5_required.py': (
        '191ef8a1852ff42945ef73df461ba2de3f93cc90', 'd66db1a03d65e6910d055294c86594b74c234350',
    ),
    'backend/tests/ci/test_backend_group_evidence.py': (
        'f24f10556d633d12708f0f021f514dff6da51072', 'e25b3291278bb8a7d33f691b03e86b8a6d60ac5e',
    ),
    'backend/tests/ci/test_layer_selection.py': (
        'cc61472c7485c084ce395bb464d3b1c66a3c601a', 'e9022a94462e87e511868386a25294a0f7d16ce6',
    ),
    'docs/e2e.md': ('d2eb716a375b4a3678a3705530a21b6221a902db', 'c09d6d2e8dfcc998863577b76553e88b284b4235'),
    'scripts/module_gates.py': ('45e6c5203974ed10e489f4387c9107d6bffb706f', 'de29a5de206f599292ed5fbff08a50a6a97f5c39'),
    'tests/test_fmea_impact_gate_selection.py': (None, '51c60ba3dbf963228dba983df075f2789aff80b1'),
}
CI_SIGNOFF_JOBS = {
    *CI_GATE['BACKEND_AUTO_JOBS'], *CI_GATE['RECEIPT_JOBS'],
    'backend-route', 'oracle-automation-checks',
    *(f'sdk-checks ({version})' for version in ('3.11', '3.12', '3.13')),
}
CI_SIGNOFF_CHECKS = ('base', 'candidate', 'composition', 'negative-cases')


def ci_commit_root(commit, commit_sha):
    if commit.get('sha') != commit_sha:
        raise ValueError('CI 签收的提交身份不符')
    tree = commit.get('tree')
    root = tree.get('sha') if isinstance(tree, dict) else None
    if not isinstance(root, str) or not re.fullmatch('[0-9a-f]{40}', root):
        raise ValueError('CI 签收缺少有效的提交根树')
    return root


def ci_leaf_tree(api, root):
    response = api.get(f'/git/trees/{root}?recursive=1')
    files = {}
    paths = set()
    if response.get('sha') != root or response.get('truncated') is not False or not response.get('tree'):
        raise ValueError('CI 签收缺少完整树')
    for item in response['tree']:
        path, mode, kind, oid = (item[key] for key in ('path', 'mode', 'type', 'sha'))
        if path in paths or not re.fullmatch('[0-9a-f]{40}', oid):
            raise ValueError('CI 签收的树条目无效')
        paths.add(path)
        if (mode, kind) != ('040000', 'tree'):
            files[path] = (mode, kind, oid)
    return files


def ci_signoff_scope(api, pr, workflow_sha):
    """Return the admitted head root for independent CI signoff, if any."""
    if (api.repo != CI_SIGNOFF_REPOSITORY or pr.get('changed_files') != len(CI_SIGNOFF_FILES)
            or not current_repository_head(pr, api.repo)
            or POLICY['SPECIAL_PLAN'].search(pr.get('body') or '')):
        return None
    base, head = pr['base'], pr['head']
    if (not re.fullmatch('[0-9a-f]{40}', workflow_sha or '') or base['sha'] != workflow_sha
            or any((ref.get('repo') or {}).get('id') != CI_SIGNOFF_REPOSITORY_ID for ref in (base, head))):
        return None
    # Use explicit tree objects for the diff and bind the admitted root to the merge check.
    base_root, head_root = (ci_commit_root(api.get(f'/git/commits/{sha}'), sha)
                            for sha in (base['sha'], head['sha']))
    before, after = (ci_leaf_tree(api, root) for root in (base_root, head_root))
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    if changed == CI_SIGNOFF_FILES.keys() and all(
        before.get(path) == (('100644', 'blob', old) if old else None)
        and after.get(path) == ('100644', 'blob', new)
        for path, (old, new) in CI_SIGNOFF_FILES.items()
    ):
        return head_root
    return None


def ci_user(user):
    if (not isinstance(user, dict) or user.get('type') != 'User'
            or type(user.get('id')) is not int or user['id'] < 1
            or not re.fullmatch('[A-Za-z0-9-]+', user.get('login') or '')):
        raise ValueError('CI 签收缺少可核验的 GitHub 用户')
    return user['id'], user['login'].lower()


def ci_commit_participants(api, base, head):
    result = api.get(f'/compare/{base}...{head}?per_page=100')
    commits = result['commits']
    if (result['merge_base_commit']['sha'] != base or result['status'] != 'ahead'
            or not 0 < len(commits) == result['ahead_by'] == result['total_commits'] < 100):
        raise ValueError('CI 签收需要完整且基于当前主线的提交历史')
    parent = base
    participants = set()
    seen = {base}
    for commit in commits:
        if ([entry['sha'] for entry in commit['parents']] != [parent]
                or not re.fullmatch('[0-9a-f]{40}', commit['sha']) or commit['sha'] in seen
                or re.search(r'^\s*co-authored-by\s*:', commit['commit']['message'], re.I | re.M)):
            raise ValueError('CI 签收需要可核验的线性提交和参与者')
        parent = commit['sha']
        seen.add(parent)
        participants.update(ci_user(commit[role]) for role in ('author', 'committer'))
    if parent != head:
        raise ValueError('CI 签收提交历史与 head 不符')
    return participants, commits[-1]['commit']['tree']['sha']


def ci_signoff_run(api, pr):
    base, head = (pr[side]['sha'] for side in ('base', 'head'))
    latest = CI_GATE['latest_pr_ci'](api, head)
    run_id, attempt = latest['id'], latest['run_attempt']
    if any(type(value) is not int or value < 1 for value in (run_id, attempt)):
        raise ValueError('CI 签收缺少运行或尝试编号')
    run = api.get(f'/actions/runs/{run_id}')
    CI_GATE['validate_run'](run, api.repo)
    linked = run['pull_requests']
    if (run['id'] != run_id or run['run_attempt'] != attempt or run['head_sha'] != head
            or run['workflow_id'] != CI_SIGNOFF_WORKFLOW_ID or run['event'] != 'pull_request'
            or any(run[key]['id'] != CI_SIGNOFF_REPOSITORY_ID for key in ('repository', 'head_repository'))
            or len(linked) != 1 or linked[0]['id'] != pr['id'] or linked[0]['number'] != pr['number']
            or any(linked[0][side]['sha'] != sha or linked[0][side]['repo']['id'] != CI_SIGNOFF_REPOSITORY_ID
                   or linked[0][side]['ref'] != pr[side]['ref'] for side, sha in (('base', base), ('head', head)))):
        raise ValueError('CI 运行与当前 PR、主线或尝试不符')
    attempt_path = f'/actions/runs/{run_id}/attempts/{attempt}'
    execution = api.get(attempt_path)
    CI_GATE['validate_run'](execution, api.repo)
    if any(execution[key] != run[key] for key in (
            'id', 'run_attempt', 'workflow_id', 'head_sha', 'event', 'run_started_at')):
        raise ValueError('CI 签收的尝试元数据与运行不符')
    attempt_start = epoch(execution['run_started_at'])
    attempt_end = epoch(execution['updated_at'])
    if attempt_end < attempt_start:
        raise ValueError('CI 签收的尝试时间无效')
    jobs = api.get(f'{attempt_path}/jobs?per_page=100')
    if jobs['total_count'] != len(jobs['jobs']) or len(jobs['jobs']) >= 100:
        raise ValueError('CI 签收缺少完整作业')
    required = [job for job in jobs['jobs'] if job['name'] in CI_SIGNOFF_JOBS]
    if ({job['name'] for job in required} != CI_SIGNOFF_JOBS or len(required) != len(CI_SIGNOFF_JOBS)
            or any((job['status'], job['conclusion'], job['head_sha'], job['run_id'], job['run_attempt'])
                   != ('completed', 'success', head, run_id, attempt) for job in required)):
        raise ValueError('本轮必需 CI 作业尚未完整成功')
    # GitHub can relabel inherited jobs with the current attempt number.
    windows = [(epoch(job['started_at']), epoch(job['completed_at'])) for job in required]
    if any(not attempt_start <= start <= end <= attempt_end for start, end in windows):
        raise ValueError('必需 CI 作业不在本次尝试的实际执行时间内')
    return run, max(end for _, end in windows)


def ci_verification(body, binding):
    if not isinstance(body, str) or not body.startswith('openqms-ci-signoff-v1\n') or len(body) > 12000:
        return False
    def unique_fields(fields):
        result = dict(fields)
        if len(result) != len(fields):
            raise ValueError('duplicate verification field')
        return result

    try:
        evidence = json.loads(body.split('\n', 1)[1], object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return False
    if not isinstance(evidence, dict):
        return False
    checks = evidence.pop('checks', None)
    environment = evidence.pop('environment', None)
    # Require the version and check descriptions in the authenticated review,
    # without fetching reviewer-supplied URLs or trusting candidate artifacts.
    return (evidence.keys() == binding.keys()
            and all(type(evidence[key]) is type(value) and evidence[key] == value
                    for key, value in binding.items())
            and isinstance(environment, str) and bool(environment.strip())
            and isinstance(checks, dict) and checks.keys() == set(CI_SIGNOFF_CHECKS)
            and all(isinstance(check, dict) and check.keys() == {'command', 'exit_code', 'result'}
                    and type(check['exit_code']) is int and check['exit_code'] == 0
                    and all(isinstance(check[key], str) and check[key].strip() for key in ('command', 'result'))
                    for check in checks.values()))


def ci_signoff_permission(api, user):
    identity, login = ci_user(user)
    permission = api.get(f'/collaborators/{login}/permission')
    if ci_user(permission['user']) != (identity, login):
        raise ValueError('CI 签收权限与用户不符')
    level = permission['permission']
    return 'maintain' if level == 'write' and permission.get('role_name') == 'maintain' else level


def ci_latest_reviews(api, number):
    reviews = api.get(f'/pulls/{number}/reviews?per_page=100')
    if (not isinstance(reviews, list) or len(reviews) >= 100
            or any(type(row.get('id')) is not int or row['id'] < 1 for row in reviews)
            or len({review['id'] for review in reviews}) != len(reviews)):
        raise ValueError('CI 签收审查记录不完整')
    latest = {}
    for review in reviews:
        if review['state'] in {'APPROVED', 'DISMISSED', 'CHANGES_REQUESTED'}:
            latest[ci_user(review['user'])[0]] = review
    if any(review['state'] == 'CHANGES_REQUESTED' for review in latest.values()):
        raise ValueError('CI 签收有待处理的修改请求')
    return latest


class CIManualMergeRequired(ValueError):
    pass


def require_ci_manual_merge(pr):
    if 'auto_merge' not in pr or pr['auto_merge'] is not None:
        raise CIManualMergeRequired('CI 签收需要确认 PR 已关闭自动合并')


def verified_ci_signoff(api, pr, workflow_sha, admitted_head_root):
    require_ci_manual_merge(pr)
    number, head, base = pr['number'], pr['head']['sha'], pr['base']['sha']
    merge = pr.get('merge_commit_sha')
    if (pr.get('draft') is not False or not re.fullmatch('[0-9a-f]{40}', merge or '')
            or api.get('/git/ref/heads/main')['object']['sha'] != base or base != workflow_sha):
        raise ValueError('等待当前主线及可签收的合并版本')
    if api.get(f'/git/ref/pull/{number}/merge')['object']['sha'] != merge:
        raise ValueError('当前合并引用已变更')
    if ci_signoff_permission(api, pr['user']) not in {'write', 'maintain', 'admin'}:
        raise ValueError('CI 签收需要 PR 作者当前有仓库写权限')
    participants, compared_head_root = ci_commit_participants(api, base, head)
    combined = api.get(f'/git/commits/{merge}')
    if (compared_head_root != admitted_head_root or ci_commit_root(combined, merge) != admitted_head_root
            or [entry['sha'] for entry in combined['parents']] != [base, head]):
        raise ValueError('合并树未绑定当前已审查差异')
    related = api.get(f'/commits/{head}/pulls?per_page=100')
    if (len(related) >= 100 or [row['id'] for row in related if current_repository_head(row, api.repo)
                                and row['head']['sha'] == head] != [pr['id']]):
        raise ValueError('当前 head 没有唯一的同仓库开放 PR')
    run, completed = ci_signoff_run(api, pr)
    if not deployment_after_reopen(api, pr, run):
        raise ValueError('等待 PR 重新打开后的 CI')
    participants.update(ci_user(user) for user in (pr['user'], run['actor'], run['triggering_actor']))
    excluded_ids, excluded_logins = (set(values) for values in zip(*participants))
    binding = dict(repository=CI_SIGNOFF_REPOSITORY_ID, pr=number, base=base, head=head, merge=merge,
                   run=run['id'], attempt=run['run_attempt'])
    for review in ci_latest_reviews(api, number).values():
        reviewer, login = ci_user(review['user'])
        if (review['state'] != 'APPROVED' or reviewer in excluded_ids or login in excluded_logins
                or review['commit_id'] != head or epoch(review['submitted_at']) < completed
                or not ci_verification(review.get('body'), binding)):
            continue
        if (ci_signoff_permission(api, review['user']) in {'admin', 'maintain'}
                and api.original_ci_review(review)):
            return binding, review
    raise ValueError('等待独立维护者签收当前 CI 尝试及隔离验证')


def recheck_ci_signoff(api, pr, binding, review):
    number = pr['number']
    latest = CI_GATE['latest_pr_ci'](api, binding['head'])
    reviewer, _ = ci_user(review['user'])
    updated_review = ci_latest_reviews(api, number).get(reviewer)
    if ((latest['id'], latest['run_attempt'], latest['status'], latest['conclusion'])
            != (binding['run'], binding['attempt'], 'completed', 'success')
            or updated_review != review
            or not api.original_ci_review(updated_review)
            or ci_signoff_permission(api, pr['user']) not in {'write', 'admin', 'maintain'}
            or ci_signoff_permission(api, updated_review['user']) not in {'admin', 'maintain'}
            or api.get('/git/ref/heads/main')['object']['sha'] != binding['base']
            or api.get(f'/git/ref/pull/{number}/merge')['object']['sha'] != binding['merge']):
        raise ValueError('CI 签收证据已变化，等待重新核验')
    current = api.get(f'/pulls/{number}')
    require_ci_manual_merge(current)
    if (not current_repository_head(current, api.repo)
            or any(current[key] != pr[key] for key in ('id', 'draft', 'body', 'merge_commit_sha'))
            or ci_user(current['user']) != ci_user(pr['user'])
            or any(current[side][key] != pr[side][key] for side in ('base', 'head') for key in ('sha', 'ref'))
            or any(current[side]['repo']['id'] != CI_SIGNOFF_REPOSITORY_ID for side in ('base', 'head'))):
        raise ValueError('CI 签收证据已变化，等待重新核验')


def route_acceptance(api, row, summary):
    number, sha = row['number'], row['head']['sha']
    api.status(sha, PLAN, 'pending', '正在检查 PR 影响范围')
    pr = api.get(f'/pulls/{number}')
    if pr['state'] != 'open' or pr['base']['ref'] != 'main' or pr['head']['sha'] != sha:
        return
    workflow_sha = os.getenv('OPENQMS_ACCEPTANCE_SHA')
    if head_root := ci_signoff_scope(api, pr, workflow_sha):
        api.ci_signoff = (pr, workflow_sha, head_root)
        api.status(sha, PLAN, 'success', '已登记固定 CI 差异与隔离验证要求')
        api.status(sha, ACCEPT, 'pending', '等待独立维护者签收')
        summary.append(f'PR #{number} · 固定 CI 差异需独立维护者签收')
        return
    decision = classify(api, pr, workflow_sha=workflow_sha) if workflow_sha else classify(api, pr)
    title = '需要人工签收' if decision.human else '无需人工签收'
    detail = ('请填写预览验收计划，部署就绪后按本轮指引签收。' if decision.human else
              '无需填写预览验收计划或排队部署。仍需通过所有必需的 CI 检查。')
    ci = None
    if gate := decision.backend_ci:
        api.status(sha, ACCEPT, 'pending', '等待核对当前提交的 CI 与针对性回归门禁')
        try:
            ci = CI_GATE['verify_backend_acceptance'](api, pr, workflow_sha=workflow_sha, gate=gate)
        except CI_GATE['MissingBackendRegression'] as error:
            decision = POLICY['Decision'](True, str(error))
            title = '需要人工签收'
            detail = '请填写预览验收计划，部署就绪后按本轮指引签收。'
        except ValueError as error:
            summary.append(f'PR #{number} 等待自动验收 · {error}')
            title = '等待 CI 证据后自动验收'
            detail = '无需填写预览验收计划或排队部署。等待当前提交的 CI 与门禁回执。'
        else:
            run_id, attempt, _ = ci
            detail = f'CI 运行 {run_id} 第 {attempt} 次及门禁通过，由工作流自动验收。无需人工签收或排队部署。'
    api.classification_label(pr, decision)
    api.notice(number, f'{CLASSIFICATION}\n### {title} · `{decision.label}`\n\n'
               f'{decision.reason}。{detail}\n\n提交 `{sha}`', marker=CLASSIFICATION)
    summary.append(f'PR #{number} · {title} · {decision.reason}')
    if decision.human:
        reconcile(api, pr, summary)
        return
    if not decision.backend_ci:
        api.status(sha, ACCEPT, 'pending', '正在复核免签版本')
    api.notice(number, f'{NOTICE}\n本轮无需预览签收，旧的验收命令已失效。', create=False)
    if decision.backend_ci and ci is None:
        return
    current = api.get(f'/pulls/{number}')
    if (current['state'] != 'open' or current['head']['sha'] != sha
            or current['base']['sha'] != pr['base']['sha'] or current['base']['ref'] != 'main'
            or current.get('body') != pr.get('body')):
        return
    if ci:
        if (current.get('draft') or current.get('merge_commit_sha') != ci[2]
                or api.get('/git/ref/heads/main')['object']['sha'] != workflow_sha):
            return
        latest = CI_GATE['latest_pr_ci'](api, sha)
        if (latest['id'], latest['run_attempt'], latest['status'], latest['conclusion']) != (
                ci[0], ci[1], 'completed', 'success'):
            return
    api.status(sha, PLAN, 'success', '无需人工验收计划')
    reason = 'CI 与门禁通过，已自动验收' if ci else '无需人工签收'
    api.status(sha, ACCEPT, 'success', f'{reason} · {decision.reason}')


class StatusBatch:
    """Collect final intents. Prior GitHub statuses never stand in for evidence."""
    def __init__(self, api, row):
        self.api = api
        self.row = row
        self.sha = row['head']['sha']
        self.intents = {}
        self.ci_signoff = None

    def __getattr__(self, name):
        return getattr(self.api, name)

    def status(self, sha, context, state, message):
        if sha != self.sha or context not in (PLAN, ACCEPT):
            raise ValueError('status does not belong to the PR under reconciliation')
        self.intents[context] = (state, message[:140])

    def actions_status(self, status):
        creator = status.get('creator') or {}
        target = f'{os.environ["GITHUB_SERVER_URL"]}/{self.api.repo}/actions/runs/'
        return (creator.get('login') == 'github-actions[bot]' and creator.get('type') == 'Bot'
                and re.fullmatch(re.escape(target) + r'[0-9]+', status.get('target_url') or ''))

    def write_status(self, context, state, message, summary, *, retry=True):
        options = {} if retry else {'retry': False}
        try:
            self.api.status(self.sha, context, state, message, **options)
        except StatusQuotaExceeded:
            # Only the specific stage quota permits the existing draft hold.
            now = self.api.latest_statuses(self.sha, **options).get(context, {})
            diagnostic = f'PR #{self.row["number"]} · `{self.sha}` · {context} 达到 GitHub 状态写入上限'
            try:
                blocked = ('当前检查仍阻塞，需更新提交后重试'
                           if self.actions_status(now) and now.get('state') in {'pending', 'failure', 'error'}
                           else self.api.hold_draft(self.row, self.sha))
            except (ValueError, subprocess.CalledProcessError) as error:
                warning = f'{diagnostic}。无法确认合并已阻塞，需立即人工核对旧成功状态（{type(error).__name__}）'
                print(warning, file=sys.stderr, flush=True)
                summary.append(warning)
                return False
            warning = f'{diagnostic}。{blocked}'
            print(f'::warning::{warning}', flush=True)
            summary.append(warning)
            return None
        return True

    def revoke_acceptance(self, summary, *, retry=True):
        # Do not depend on metadata reads to persist the blocking state.
        try:
            result = self.write_status(ACCEPT, 'pending', RECHECK_ACCEPTANCE, summary, retry=retry)
        except (ValueError, OSError, subprocess.CalledProcessError, RateLimitExceeded, KeyboardInterrupt) as error:
            warning = (f'PR #{self.row["number"]} · `{self.sha}` 无法确认旧验收已撤销，'
                       f'需人工阻止合并（{type(error).__name__}）')
            print(warning, file=sys.stderr, flush=True)
            summary.append(warning)
            raise
        if result is False:
            raise RuntimeError('无法确认旧验收已被阻塞，请查看工作流摘要')

    def flush(self, summary):
        if not self.intents:
            return
        current = self.api.get(f'/pulls/{self.row["number"]}')
        if (current['state'] != 'open' or current['head']['sha'] != self.sha
                or current['base']['ref'] != 'main'):
            return
        if any(state == 'success' for state, _ in self.intents.values()):
            changed = (current['base']['sha'] != self.row['base']['sha'] or any(
                current.get(key) != self.row.get(key) for key in ('body', 'merge_commit_sha', 'draft')
            ))
            if changed:
                self.intents = dict.fromkeys((PLAN, ACCEPT), ('pending', 'PR 已变化，等待重新核验'))
                self.ci_signoff = None
        latest = self.api.latest_statuses(self.sha)
        # Revoke stale success before publishing a different passing check.
        for context, (state, message) in sorted(self.intents.items(), key=lambda item: item[1][0] == 'success'):
            if context == ACCEPT and self.ci_signoff:
                pr, workflow_sha, head_root = self.ci_signoff
                try:
                    require_ci_manual_merge(current)
                    binding, review = verified_ci_signoff(self.api, pr, workflow_sha, head_root)
                    recheck_ci_signoff(self.api, pr, binding, review)
                except CIManualMergeRequired as error:
                    state, message = 'pending', str(error)
                    summary.append(f'PR #{pr["number"]} · {message}')
                except (ValueError, KeyError, TypeError, AttributeError):
                    state, message = 'pending', '等待当前版本的独立维护者签收与隔离证据'
                    summary.append(f'PR #{pr["number"]} · 当前 CI 签收证据未通过复核')
                else:
                    state = 'success'
                    message = f'独立维护者已签收 · CI {binding["run"]}/{binding["attempt"]} · 审查 {review["id"]}'
            observed = latest.get(context, {})
            if (self.actions_status(observed)
                    and (observed.get('state'), observed.get('description')) == (state, message)):
                continue
            try:
                result = self.write_status(context, state, message, summary)
            except (RateLimitExceeded, ValueError, OSError, subprocess.CalledProcessError):
                if self.ci_signoff and context == ACCEPT and state == 'success':
                    # A failed response can hide a committed success. Revoke
                    # it without relying on an eventually consistent read.
                    self.revoke_acceptance(summary, retry=False)
                raise
            if result is not True:
                return result
        return True


def current_repository_head(pr, repository):
    base = pr.get('base') or {}
    head = pr.get('head') or {}
    return (pr.get('state') == 'open' and base.get('ref') == 'main'
            and (base.get('repo') or {}).get('full_name') == repository
            and (head.get('repo') or {}).get('full_name') == repository
            and re.fullmatch('[0-9a-f]{40}', head.get('sha') or ''))


def plan_signal(body):
    try:
        digest = test_plan(body)
    except ValueError:
        digest = None
    return digest, bool(POLICY['SPECIAL_PLAN'].search(body or ''))


ACCEPT_COMMAND = re.compile(r'/preview-accept ([0-9a-f]{40}) [1-9][0-9]* ([0-9a-f]{64})(?: [0-9a-f]{32})?')


def comment_target(api, event, summary):
    """Read-only admission. An edited or deleted signature may need a hold
    even when a newer edit has already replaced the live comment.
    """
    issue, comment = event.get('issue') or {}, event.get('comment') or {}
    number, comment_id = issue.get('number'), comment.get('id')
    author, sender = comment.get('user') or {}, event.get('sender') or {}
    action = event.get('action')
    if (event.get('repository', {}).get('full_name') != api.repo
            or action not in {'created', 'edited', 'deleted'} or 'pull_request' not in issue
            or type(number) is not int or not 0 < number < 10**9
            or type(comment_id) is not int or not 0 < comment_id < 2**63
            or author.get('type') != 'User' or sender.get('type') != 'User'
            or not re.fullmatch(r'[A-Za-z0-9-]+', sender.get('login') or '')):
        return None
    body = comment.get('body') or ''
    prior = ((event.get('changes') or {}).get('body') or {}).get('from') or ''
    before = body if action == 'deleted' else prior if action == 'edited' else ''
    after = '' if action == 'deleted' else body

    def signatures(text):
        return {match.groups() for line in confirmation_commands(text.splitlines())
                if (match := ACCEPT_COMMAND.fullmatch(line))}

    removed, current = signatures(before), signatures(after)
    if not (removed or current):
        return None
    permission = api.get(f'/collaborators/{sender["login"]}/permission', retry=False)
    if permission.get('permission') not in {'write', 'maintain', 'admin'}:
        return None
    try:
        pr = api.get(f'/pulls/{number}', retry=False)
    except (ValueError, subprocess.CalledProcessError, RateLimitExceeded, KeyboardInterrupt):
        warning = f'PR #{number} 无法读取受信当前提交以撤销旧验收，需人工阻止合并'
        print(warning, file=sys.stderr, flush=True)
        summary.append(warning)
        raise
    if pr.get('number') != number or not current_repository_head(pr, api.repo):
        return None
    signature = pr['head']['sha'], plan_signal(pr.get('body'))[0]
    revoke = signature in removed
    if not revoke:
        if (signature not in current or not author.get('id') or author['id'] != sender.get('id')
                or author.get('login') != sender.get('login')):
            return None
        live = api.get(f'/issues/comments/{comment_id}', retry=False)
        if (live.get('issue_url') != f'https://api.github.com/repos/{api.repo}/issues/{number}'
                or any(not comment.get(k) or live.get(k) != comment[k]
                       for k in ('id', 'body', 'created_at', 'updated_at'))
                or (live.get('user') or {}).get('id') != author['id']):
            return None
    return pr, revoke


def stale_comment_run(api):
    run = api.get(f'/actions/runs/{int(os.environ["GITHUB_RUN_ID"])}', retry=False)
    return not 0 <= time.time() - epoch(run['created_at']) < 900


def reconcile_event(api, name, event, summary):
    """Never enumerate other PRs for a comment or PR event."""
    if event.get('repository', {}).get('full_name') != api.repo:
        return
    if name == 'issue_comment':
        target = comment_target(api, event, summary)
        if not target:
            return
        pr, revoke = target
    else:
        pr = event['pull_request']
        if not current_repository_head(pr, api.repo):
            return
        changes = event.get('changes') or {}
        revoke = event['action'] == 'reopened' or (event['action'] == 'edited' and (
            'base' in changes or ('body' in changes
            and plan_signal(changes['body'].get('from')) != plan_signal(pr.get('body')))))
    revoked = None
    if revoke:
        StatusBatch(api, pr).revoke_acceptance(summary)
        revoked = pr['number'], pr['head']['sha']
    if name == 'issue_comment':
        if stale_comment_run(api):
            return  # Late delivery may withdraw evidence but cannot grant approval.
    else:
        current = api.get(f'/pulls/{pr["number"]}')
        if not current_repository_head(current, api.repo) or current['head']['sha'] != pr['head']['sha']:
            return
        pr = current
    reconcile_rows(api, [pr], summary, revoked)


def hold_unchecked(api, rows, summary, revoked):
    # A full scan can be our next chance to observe a missed event. On abort,
    # don't leave unchecked heads green merely because their turn never came.
    unverified = (pr for pr in rows if current_repository_head(pr, api.repo)
                  and (pr['number'], pr['head']['sha']) != revoked)
    for pr in unverified:
        batch = StatusBatch(api, pr)
        try:
            observed = api.latest_statuses(batch.sha, retry=False).get(ACCEPT, {})
        except (RateLimitExceeded, ValueError, OSError, subprocess.CalledProcessError):
            # A read can be throttled even when the status write still works.
            observed = {}
        if batch.actions_status(observed) and observed.get('state') in {'pending', 'failure', 'error'}:
            continue
        try:
            batch.revoke_acceptance(summary, retry=False)
        except (RateLimitExceeded, KeyboardInterrupt):
            remaining = [f'#{pr["number"]}', *(f'#{row["number"]}' for row in unverified)]
            warning = f'无法在批次中断后阻塞 {", ".join(remaining)} 的旧验收，需人工阻止合并'
            print(warning, file=sys.stderr, flush=True)
            summary.append(warning)
            return
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError):
            continue  # revoke_acceptance logged the failed hold; the run still fails.


def reconcile_rows(api, rows, summary, revoked=None):
    failures = False
    rows = iter(rows)
    for pr in rows:
        batch = StatusBatch(api, pr)
        try:
            route_acceptance(batch, pr, summary)
        except (RateLimitExceeded, KeyboardInterrupt):
            hold_unchecked(api, chain((pr,), rows), summary, revoked)
            raise
        except Exception as error:
            # Keep a separately validated plan. A partial calculation cannot
            # publish acceptance success.
            pending = ('pending', '预览元数据检查异常，请查看工作流日志后重新核验')
            batch.intents.setdefault(PLAN, pending)
            batch.intents[ACCEPT] = pending
            diagnostic = f'PR #{pr["number"]}: {type(error).__name__}: {error}'
            print(diagnostic, file=sys.stderr, flush=True)
            summary.append(diagnostic)
            failures = True
        try:
            if batch.flush(summary) is False:
                failures = True
        except (RateLimitExceeded, KeyboardInterrupt, ValueError, OSError, subprocess.CalledProcessError):
            hold_unchecked(api, chain((pr,), rows), summary, revoked)
            raise
    if failures:
        raise RuntimeError('一个或多个 PR 的验收协调失败，请查看工作流摘要')


def reconcile(api, pr, summary):
    sha = pr['head']['sha']
    api.status(sha, ACCEPT, 'pending', '等待当前预览部署和人工验收')
    shared = shared_test_enabled()
    waiting = f'{NOTICE}\n### 等待 CI 与预览部署\n\n当前提交：`{sha}`。预览尚未就绪，请等待发布完成。\n\n'
    if shared:
        waiting += ('上一轮验收已失效。共享测试位部署当前版本后，'
                    '本评论会显示测试地址和新的验收命令。\n\n')
    else:
        waiting += f'预期地址：{preview_url(pr["number"], False)}\n\n'
    waiting += f'[CI 检查](https://github.com/{api.repo}/pull/{pr["number"]}/checks)'
    try:
        digest = validate_plan(api, pr)
    except ValueError as error:
        api.status(sha, PLAN, 'failure', str(error))
        summary.append(f'PR #{pr["number"]}: {error}')
        if shared:
            invalidate_shared_notice(api, pr, None, waiting)
        else:
            api.notice(pr['number'], waiting)
        return
    api.status(sha, PLAN, 'success', '验收计划齐全，专项种子文件（如需）已核对')
    if not shared and r6_chat_required(parse_plan(pr.get('body'))):
        reason = 'R6 聊天验收需要绑定租约的共享测试环境'
        api.status(sha, ACCEPT, 'pending', reason)
        summary.append(f'PR #{pr["number"]}: {reason}')
        return
    if shared:
        invalidate_shared_notice(api, pr, digest, waiting)
    if shared and (released := shared_release_marker(api, pr, digest)):
        reason = '本轮测试位已清理，等待重新部署后验收'
        if released['outcome'] == 'passed':
            run = publication(api, pr, queue_lease=released['lease'])
            reason = '本轮测试位已清理，当前缺少有效发布回执'
            if run:
                accepted_comment, reason = acceptance_result(api, pr, run, digest,
                                                             released_at=released['released_at'])
                if accepted_comment:
                    api.status(sha, ACCEPT, 'success', '有写权限的人工已确认本轮共享测试')
                    return
        api.status(sha, ACCEPT, 'pending', reason)
        summary.append(f'PR #{pr["number"]}: {reason}')
        return
    active = latest_notified_deployment(api, pr)
    if active is not None and active['status'] != 'completed':
        api.status(sha, ACCEPT, 'pending', '当前预览正在部署，请查看 PR 发布通知')
        summary.append(f'PR #{pr["number"]}: 部署进行中，请查看 PR 通知中的发布记录。')
        return
    if active is not None and active['conclusion'] != 'success':
        if not shared:
            deployment_notice_from_run(api, pr, active)
        api.status(sha, ACCEPT, 'pending', '当前预览部署失败或取消，请查看 PR 发布记录')
        summary.append(f'PR #{pr["number"]}: 部署失败或取消，请查看 PR 通知。')
        return
    run = publication(api, pr)
    if active is not None and (run is None or run['id'] != active['id']):
        run = None
    if run is not None and not deployment_after_reopen(api, pr, run):
        run = None
    if run is None:
        if not shared:
            api.notice(pr['number'], waiting)
        summary.append(f'PR #{pr["number"]}: 等待当前提交预览发布成功。')
        return
    if not same_release(api.get(f'/pulls/{pr["number"]}'), pr, digest):
        raise ValueError('PR changed before publication notification')
    receipt = run.get('shared_test')
    if receipt:
        plan = parse_plan(pr.get('body'))
        now = int(datetime.now(timezone.utc).timestamp())
        if blockers := shared_blockers(plan, receipt, run.get('d4_evidence'), now=now):
            prepared = receipt.get('acceptance_environment') and not shared_preparation_blockers(plan, receipt, now=now)
            status = '验收入口已就绪，等待浏览器操作回执' if prepared else '本轮共享测试缺少必要验收能力'
            api.status(sha, ACCEPT, 'pending', status)
            summary.append(f'PR #{pr["number"]} {status}：' + '、'.join(blockers))
            return
    if not shared:
        api.notice(pr['number'], ready_notice(pr, run, digest))
    template = acceptance_template(pr, run, digest)
    url = preview_url(pr['number'], receipt)
    summary.append(f'PR #{pr["number"]}: {url}\n\n逐项测试后填写并提交以下模板，附上实际测试说明或截图。\n\n```text\n{template}\n```')
    accepted_comment, reason = acceptance_result(api, pr, run, digest)
    if accepted_comment and not run.get('d4_evidence') and not (receipt and r6_chat_required(plan)):
        api.status(sha, ACCEPT, 'success', '有写权限的人工已确认当前提交、部署和验收计划')
        return
    if accepted_comment:
        reason = '等待共享测试控制器签收当前回执并确认资源清理'
    api.status(sha, ACCEPT, 'pending', reason)
    summary.append(f'PR #{pr["number"]} 验收待通过：{reason}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-comment', action='store_true')
    parser.add_argument('--deployment-pr', type=int)
    parser.add_argument('--deployment-sha')
    parser.add_argument('--deployment-result', choices=['started', 'failure', 'cancelled'])
    parser.add_argument('--shared-test', action='store_true')
    parser.add_argument('--shared-publication-notice', type=Path)
    parser.add_argument('--cleanup-pr', type=int)
    parser.add_argument('--cleanup-result', choices=['success', 'failure', 'cancelled'])
    args = parser.parse_args()
    api = API()
    if args.check_comment:
        if os.environ['GITHUB_EVENT_NAME'] != 'issue_comment':
            parser.error('expected an issue_comment event')
        target = comment_target(api, json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()), [])
        if target and (target[1] or not stale_comment_run(api)):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write('authorized=true\n')
        return
    if args.shared_publication_notice is not None:
        shared_publication_notice(api, json.loads(args.shared_publication_notice.read_text()))
        return
    if args.deployment_pr is not None:
        if args.deployment_pr <= 0 or not re.fullmatch(r'[0-9a-f]{40}', args.deployment_sha or '') or args.deployment_result is None:
            parser.error('positive PR, exact SHA and deployment outcome required')
        deployment_notice(api, args.deployment_pr, args.deployment_sha, args.deployment_result, shared=args.shared_test)
        return
    if args.cleanup_pr is not None:
        if args.cleanup_pr <= 0 or args.cleanup_result is None:
            parser.error('positive PR and cleanup outcome required')
        cleanup_notice(api, args.cleanup_pr, args.cleanup_result)
        return
    summary = []
    ci_head = None
    if os.getenv('GITHUB_EVENT_NAME') == 'workflow_run':
        run = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())['workflow_run']
        if run['name'] == 'Test OpenQMS':
            if run['event'] != 'pull_request':
                return
            ci_head = run['head_sha']
    try:
        event_name = os.getenv('GITHUB_EVENT_NAME')
        if event_name in {'pull_request_target', 'issue_comment'}:
            reconcile_event(api, event_name, json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()), summary)
            return
        try:
            rows = api.pages('/pulls?state=open&base=main')
        except (RateLimitExceeded, KeyboardInterrupt, ValueError, OSError, subprocess.CalledProcessError):
            warning = '无法获取完整的开放 PR 列表，需人工核查尚未复核的旧验收状态'
            print(warning, file=sys.stderr, flush=True)
            summary.append(warning)
            raise
        reconcile_rows(api, (pr for pr in rows if ci_head is None or pr['head']['sha'] == ci_head), summary)
    finally:
        if summary:
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
                out.write('\n\n'.join(summary))


if __name__ == '__main__':
    main()
