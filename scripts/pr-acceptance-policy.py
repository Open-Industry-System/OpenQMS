"""Classify immutable GitHub diffs as data. Never execute candidate code."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile
from typing import NamedTuple


class Decision(NamedTuple):
    human: bool
    reason: str

    @property
    def label(self):
        return 'needs-human-acceptance' if self.human else 'auto-acceptance'


TEST = re.compile(
    r'(?:(?:backend/)?tests/.+|frontend/e2e/.+|frontend/src/.+\.(?:test|spec)\.tsx?)\Z'
)
DOC = re.compile(r'(?:(?:docs/.+|README(?:_EN)?|PROGRESS|NOTE|.+/README)\.md)\Z')
# Product acceptance is independent of CI, code review and deployment authorization.
PR_AUTOMATION = re.compile(
    r'(?:\.github/workflows/[\w.-]+\.ya?ml|'
    r'scripts/(?:pr-acceptance-policy|pr-preview-acceptance|oracle-ci-gate|oracle-shared-test)\.py)\Z'
)
OPERATIONS = re.compile(
    r'(?:docker/clamav/clamd\.conf|scripts/deploy-oracle-release\.py)\Z'
)
SPECIAL_PLAN = re.compile(
    r'openqms-preview-fixture:\s*required|\|\s*(?:d4-deliver|d4-revoke|r6-chat-d[45])\s*\|'
)


def changed_lines(file):
    patch = file.get('patch') or ''
    lines = [line for line in patch.split('\n') if line.startswith(('+', '-'))]
    if (not lines or len(lines) != file.get('changes')
            or sum(line.startswith('+') for line in lines) != file.get('additions')):
        return []
    return lines


def input_validation(path, patch, lines):
    """Recognize local conversion fixes, leaving new fields and side effects for review."""
    headers = re.findall(r'^@@ .*? @@(.*)$', patch, re.M)
    if not headers or len(lines) > 60 or any(len(line) > 500 for line in lines):
        return False
    before, after = ('\n'.join(line[1:] for line in lines if line.startswith(sign)) for sign in '-+')
    code = before + '\n' + after
    if re.search(r'\b(?:async|await|def|class|import|yield|global|del|exec|lambda|permission|role|scope)\b|[;@]', code):
        return False
    calls = set(re.findall(r'([.\w]+)\s*\(', code)) - {'if', 'except'}
    if path == 'backend/app/utils/excel.py':
        return (not re.search(r'(?m)^\s*(?:return |raise |if ).*\b(?:True|False)\b', after)
                and all(re.match(r' def coerce_\w+\(', header) for header in headers)
                and bool(calls & {'isinstance', 'from_excel', 'isfinite'})
                and calls <= {'isinstance', 'from_excel', 'isfinite', 'ValueError', 'int', 'float', 'str'})
    if not path.startswith('backend/app/services/') or not all(
            re.match(r' (?:async )?def (?:bulk_)?import_\w+\(', header) for header in headers):
        return False

    def columns(source):
        return set(re.findall(r'row(?:\.get\(|\[)"(\w+)"', source))

    return (bool(columns(before)) and columns(before) == columns(after)
            and re.findall(r'ExcelImportError\(.*', before) == re.findall(r'ExcelImportError\(.*', after)
            and 'errs.append' in calls
            and calls <= {'errs.append', 'ExcelImportError', 'row.get', 'coerce_datetime', 'coerce_int_strict'})


def maintenance(path, file, has_tests):
    if file['status'] != 'modified':
        return None
    lines = changed_lines(file)
    if not lines:
        return None
    if path in {'compose.preview.yml', 'docker-compose.prod.yml'} and all(
            re.fullmatch(r'[+-] +(?:#.*|(?:healthcheck|test|interval|timeout|retries|start_period):.*)', line)
            for line in lines):
        return '容器健康检查'
    if OPERATIONS.fullmatch(path):
        return '部署运维'
    if path == 'frontend/package-lock.json':
        return '依赖锁定'
    if path == 'frontend/package.json' and all(
            re.fullmatch(r'[+-]\s+"[@\w./-]+": "[~^]?\d+\.\d+\.\d+",?', line) for line in lines):
        return '依赖版本'
    if path.startswith('backend/app/') and path.endswith('.py'):
        changes = [line[1:].strip() for line in lines if line[1:].strip()]
        if changes and all(line.startswith('#') for line in changes):
            return '代码注释'
        if has_tests and input_validation(path, file['patch'], lines):
            return '导入数据格式校验'
        if (has_tests and path.startswith(('backend/app/utils/', 'backend/app/services/'))
                and changes and all(re.fullmatch(r'(?:logger|logging)\.(?:info|debug|warning|error|exception)\([^()]+\)', line)
                                    for line in changes)):
            return '日志维护'
    return None


def non_product_change(file):
    path = file['filename']
    if DOC.fullmatch(path):
        return '文档'
    if TEST.fullmatch(path):
        return '测试'
    if PR_AUTOMATION.fullmatch(path) and changed_lines(file) and file['patch'].startswith('@@ '):
        return '持续集成或 PR 验收自动化'
    return None


def human_reason(path):
    if PR_AUTOMATION.fullmatch(path):
        return '工作流或验收脚本差异不完整'
    if path.startswith('frontend/'):
        return '需核对页面展示、交互和功能入口'
    if path.startswith(('backend/app/api/', 'backend/app/schemas/', 'backend/app/state_machines/',
                        'backend/app/core/', 'backend/app/models/', 'backend/alembic')):
        return '接口、数据结构、权限或业务流程可能改变'
    if path.startswith(('backend/app/', 'sdk/')):
        return '无法排除业务功能增删或行为变化'
    return '超出已识别的维护范围'


def classify_files(files):
    has_tests = any(f['filename'].startswith('backend/tests/') and f['status'] in ('added', 'modified')
                    and f.get('additions', 0) > 0 for f in files)
    reasons = set()
    review = {}
    for file in files:
        path = file['filename']
        if file['status'] not in ('modified', 'added', 'removed') or file.get('previous_filename'):
            return Decision(True, '涉及重命名或未知变更类型，需确认原有功能是否保留')
        if reason := non_product_change(file) or maintenance(path, file, has_tests):
            reasons.add(reason)
        else:
            # A path is untrusted Markdown input. Keep only plain filename characters.
            review.setdefault(human_reason(path), re.sub(r'[^\w./-]', '_', path)[:120])
    if review:
        examples = [f'{reason}（`{path}`）' for reason, path in review.items()]
        return Decision(True, '，'.join(examples))
    return Decision(False, '仅涉及' + '、'.join(sorted(reasons)))


MODEL = 'gpt-6.3-astra'
REASONS = {
    'refactor': '内部重构，原有行为保持',
    'performance': '性能优化，原有行为保持',
    'bugfix': '按原业务定义修复缺陷',
    'interaction': '页面展示或交互有变化',
    'feature': '新增用户功能',
    'removal': '移除用户功能',
    'business': '权限或业务流程有变化',
    'uncertain': '无法确认原有行为保持',
}
REVIEWABLE = re.compile(
    r'(?:backend/app/(?:utils|services)/[\w./-]+\.py|'
    r'frontend/src/(?:utils|hooks|components|pages)/[\w./-]+\.tsx?)\Z'
)
SENSITIVE = re.compile(
    r'permission|authorize|access.control|factory.scope|tenant|credential|password|secret|'
    r'api.key|private.key|bearer |sk-[a-zA-Z0-9_-]{16}|token|\brole\b|权限|审批', re.I
)
REVIEW_LIMIT = 120000
NO_OTHER_MATCH = 'removed (主线前端 JS/TS 源码中仅本文件含该文件名主干，未排除动态引用)'


def review_files(files):
    # Decide what can be sent, not whether it changes user-visible behavior.
    # Keep the complete product diff. Never send workflow scripts or PR metadata.
    inputs = []
    for file in files:
        path = file['filename']
        if file['status'] not in ('modified', 'added', 'removed') or file.get('previous_filename'):
            return None
        if non_product_change(file):
            continue
        lines = changed_lines(file)
        if (not REVIEWABLE.fullmatch(path) or not lines or not file['patch'].startswith('@@ ')
                or (file['status'] == 'added' and file['additions'] != len(lines))
                or (file['status'] == 'removed' and file['additions'] != 0)
                or SENSITIVE.search(path) or SENSITIVE.search(file['patch'])):
            return None
        inputs.append(dict(filename=path, status=file['status'], patch=file['patch']))
    if not inputs or len(inputs) > 40 or len(json.dumps(inputs)) > REVIEW_LIMIT:
        return None
    return inputs


def component_context(inputs, main_sha):
    """Report literal references in trusted source, never infer reachability."""
    removed = [f for f in inputs if f['status'] == 'removed'
               and f['filename'].startswith('frontend/src/components/')]
    # Bound the cost for large deletions. Missing context never prevents review.
    if not removed or len(removed) > 5:
        return
    for file in removed:
        path = file['filename']
        name = Path(path).stem
        if not re.fullmatch('[A-Z][A-Za-z0-9_]+', name):
            continue
        try:
            matches = subprocess.run(
                ['git', 'grep', '-i', '-l', '-F', '-e', name, main_sha, '--',
                 'frontend/*.ts', 'frontend/*.tsx', 'frontend/*.js', 'frontend/*.jsx',
                 'frontend/*.mjs', 'frontend/*.cjs'],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=5, check=True,
            ).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            continue
        if matches == [f'{main_sha}:{path}'.encode()]:
            # Preserve the exact patch and its line numbers for evidence checks.
            file['status'] = NO_OTHER_MATCH
            if len(json.dumps(inputs)) > REVIEW_LIMIT:
                file['status'] = 'removed'
                return


def review_key(pr, inputs, main_sha):
    identity = [MODEL, pr['base']['repo']['full_name'], pr['number'],
                main_sha, pr['base']['sha'], pr['head']['sha'], inputs]
    return 'pr-impact-' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def review_decision(answer, inputs):
    if not isinstance(answer, dict) or set(answer) != {'category', 'file', 'line'}:
        raise ValueError('invalid review fields')
    category, path, line = answer['category'], answer['file'], answer['line']
    patch = next((f['patch'] for f in inputs if f['filename'] == path), '')
    lines = patch.split('\n')
    if (not isinstance(category, str) or category not in REASONS or type(line) is not int
            or not 1 <= line <= len(lines) or not lines[line - 1].startswith(('+', '-'))):
        raise ValueError('missing review evidence')
    reason = f'{MODEL} 判断为{REASONS[category]}（`{path}` 差异第 {line} 行）'
    if category not in {'refactor', 'performance', 'bugfix'}:
        return Decision(True, reason)
    # An AI maintenance classification cannot override direct interaction evidence.
    for file in inputs:
        if not file['filename'].startswith('frontend/'):
            continue
        if file['status'] == 'removed':
            return Decision(True, reason + f'。无法排除删除 `{file["filename"]}` 对现有功能的影响')
        if re.search(r'^[+-].*\b(?:on[A-Z]\w*\s*=|navigate\s*\(|addEventListener\s*\()', file['patch'], re.M):
            return Decision(True, reason + f'。`{file["filename"]}` 涉及事件绑定或导航，需人工核对')
    return Decision(False, reason)


def read_review(api, pr, key, main_sha):
    # Only the protected main workflow produces authoritative evidence.
    listing = api.get(f'/actions/artifacts?name={key}&per_page=20')
    for item in sorted(listing['artifacts'], key=lambda item: item['id'], reverse=True):
        if item['name'] != key or item['expired']:
            continue
        reference = item.get('workflow_run') or {}
        if reference.get('head_branch') != 'main' or reference.get('head_sha') != main_sha:
            continue
        run = api.get(f'/actions/runs/{reference["id"]}')
        if (run.get('id') != reference['id'] or run.get('path') != '.github/workflows/oracle-shared-test.yml'
                or run.get('event') != 'workflow_run' or run.get('head_branch') != 'main'
                or run.get('head_sha') != main_sha
                or run['repository']['full_name'] != pr['base']['repo']['full_name']):
            continue
        # The same run checks eligibility immediately after uploading the review.
        if not ((run['status'] == 'completed' and run['conclusion'] == 'success')
                or (run['status'] == 'in_progress' and str(run['id']) == os.getenv('GITHUB_RUN_ID'))):
            continue
        blob = api.get(f'/actions/artifacts/{item["id"]}/zip', raw=True)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entry, = archive.infolist()
            if entry.filename != 'pr-impact.json' or entry.file_size > 4096:
                raise ValueError('invalid review artifact')
            receipt = json.loads(archive.read(entry))
        if receipt.get('key') != key or receipt.get('model') != MODEL:
            raise ValueError('stale review')
        return receipt['answer']
    return None


def classify(api, pr, *, reviewer=None, workflow_sha=None):
    if SPECIAL_PLAN.search(pr.get('body') or ''):
        return Decision(True, '声明了专项种子、D4 或 R6 报告验收')
    count = pr.get('changed_files')
    if type(count) is not int or not 1 <= count <= 300:
        return Decision(True, '文件数量未知或超出完整差异检查范围')
    base, head = pr['base'], pr['head']
    if (head.get('repo') or {}).get('full_name') != base['repo']['full_name']:
        return Decision(True, '外部仓库提交，不能自动免签')
    if not all(re.fullmatch('[0-9a-f]{40}', ref['sha']) for ref in (base, head)):
        raise ValueError('Invalid PR revision')
    # The first page contains up to 300 files irrespective of commits per page.
    comparison = api.get(f'/compare/{base["sha"]}...{head["sha"]}?per_page=1')
    files = comparison.get('files', [])
    if len(files) != count or len({file['filename'] for file in files}) != count:
        return Decision(True, '差异文件列表不完整，无法确认影响范围')
    decision = classify_files(files)
    inputs = review_files(files) if decision.human else None
    if decision.human and not inputs:
        return decision
    login = pr['user']['login']
    if (not re.fullmatch(r'[A-Za-z0-9-]+(?:\[bot\])?', login)
            or api.get(f'/collaborators/{login}/permission')['permission'] not in {'write', 'maintain', 'admin'}):
        return Decision(True, '作者没有仓库写权限，不能自动免签')
    if not inputs:
        return decision
    try:
        main_sha = api.get('/git/ref/heads/main')['object']['sha']
        if not re.fullmatch('[0-9a-f]{40}', main_sha) or (reviewer and workflow_sha != main_sha):
            return Decision(True, '主线版本已变更或无法核实，等待当前版本的 AI 判断')
        component_context(inputs, main_sha)
        key = review_key(pr, inputs, main_sha)
        answer = read_review(api, pr, key, main_sha)
        if (answer is None or answer == {}) and reviewer:
            answer = reviewer(key, inputs)
        if answer is not None:
            result = review_decision(answer, inputs)
            if main_sha != base['sha'] and not result.human:
                return Decision(True, result.reason + '。PR 基线与当前主线不一致，暂不能免签')
            return result
    except (ValueError, TypeError, KeyError, AttributeError, zipfile.BadZipFile):
        return Decision(True, f'{MODEL} 判断不可用或证据无效，保留人工签收')
    return Decision(True, f'尚无 {MODEL} 的可信判断，暂按人工签收处理。{decision.reason}')
