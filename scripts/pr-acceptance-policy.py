"""Classify immutable GitHub diffs as data. Never execute candidate code."""
import re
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
# These are infrastructure assets, not the workflows that authorize publication.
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


def human_reason(path):
    if path.startswith(('.github/', 'scripts/pr-', 'scripts/oracle-ci-gate', 'scripts/oracle-shared-test.py')):
        return '工作流、验收或发布控制逻辑变更'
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
        if DOC.fullmatch(path):
            reasons.add('文档')
        elif TEST.fullmatch(path):
            reasons.add('测试')
        elif reason := maintenance(path, file, has_tests):
            reasons.add(reason)
        else:
            # A path is untrusted Markdown input. Keep only plain filename characters.
            review.setdefault(human_reason(path), re.sub(r'[^\w./-]', '_', path)[:120])
    if review:
        examples = [f'{reason}（`{path}`）' for reason, path in review.items()]
        return Decision(True, '，'.join(examples))
    return Decision(False, '仅涉及' + '、'.join(sorted(reasons)))


def classify(api, pr):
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
    if not decision.human:
        login = pr['user']['login']
        if (not re.fullmatch(r'[A-Za-z0-9-]+(?:\[bot\])?', login)
                or api.get(f'/collaborators/{login}/permission')['permission'] not in {'write', 'maintain', 'admin'}):
            return Decision(True, '作者没有仓库写权限，不能自动免签')
    return decision
