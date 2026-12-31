"""Classify immutable GitHub diffs as data. Never execute candidate code."""
import ast
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile
from typing import NamedTuple


class BackendGate(NamedTuple):
    test_path: str
    test_id: str
    cases: int


class Decision(NamedTuple):
    human: bool
    reason: str
    backend_ci: BackendGate | None = None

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

# Contains reviewed call sites and test ownership. A candidate cannot alter the
# registry, the evidence producer or any code outside this rule's exact files.
BOUNDARIES = json.loads(Path(__file__).with_name('backend-auto-acceptance.json').read_text())


def tree_files(api, sha):
    tree = api.get(f'/git/trees/{sha}?recursive=1')
    if tree.get('truncated') is not False:
        raise ValueError('incomplete Git tree')
    return {entry['path']: entry for entry in tree['tree']}


def python_blob(api, entry):
    sha = entry['sha']
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise ValueError('invalid blob revision')
    blob = api.get(f'/git/blobs/{sha}')
    if blob['encoding'] != 'base64' or not 0 < blob['size'] <= 64 * 1024 or blob['sha'] != sha:
        raise ValueError('invalid Python source blob')
    content = base64.b64decode(blob['content'].replace('\n', ''), validate=True)
    if len(content) != blob['size']:
        raise ValueError('incomplete Python source blob')
    return content.decode('utf-8')


def string_boundary_fix(before, after, name, rule):
    """Insert a type guard after the known empty-input return."""
    functions = [node for node in ast.parse(before).body if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(functions) != 1:
        return False
    function, = functions
    body = function.body[1:] if ast.get_docstring(function) is not None else function.body
    if not body or not isinstance(body[0], ast.If):
        return False
    argument = rule['argument']
    args = function.args.args
    if not args or args[0].arg != argument:
        return False
    check = body[0]
    lines = before.splitlines(keepends=True)
    start, end = check.lineno - 1, check.end_lineno
    guard = f'    if not isinstance({argument}, str):\n        {rule["raise"]}\n'
    if rule['empty'] == 'falsy':
        empty = f'    if not {argument}:\n        return []\n'
        if ''.join(lines[start:end]) != empty:
            return False
        return after == ''.join(lines[:end]) + guard + ''.join(lines[end:])
    if rule['empty'] != 'none-or-blank' or len(body) < 2:
        return False

    none = f'    if {argument} is None:\n        return default\n'
    blank = f'    if {argument}.strip() == "":\n        return default\n'
    combined = f'    if {argument} is None or {argument}.strip() == "":\n        return default\n'
    conversion = body[1]
    if ''.join(lines[start:end]) == none and len(body) > 2 and isinstance(conversion, ast.If):
        end = conversion.end_lineno
        conversion = body[2]
    if ''.join(lines[start:end]) not in (combined, none + blank):
        return False
    # The migration and application copy must reuse the existing conversion error.
    if not isinstance(conversion, ast.Try) or len(conversion.handlers) != 1:
        return False
    handler, = conversion.handlers
    expected = ast.parse(rule['raise']).body[0]
    if len(handler.body) != 1 or ast.dump(handler.body[0]) != ast.dump(expected):
        return False
    return after == ''.join(lines[:start]) + none + guard + blank + ''.join(lines[end:])


def regression_functions(source, test_class):
    body = ast.parse(source).body
    if test_class:
        classes = [node for node in body if isinstance(node, ast.ClassDef) and node.name == test_class]
        if len(classes) != 1:
            raise ValueError('unknown regression test class')
        body = classes[0].body
    return [node for node in body if isinstance(node, ast.FunctionDef)]


def regression_test(before, after, rule):
    """Return the exact test identity and number of cases CI must observe."""
    pytest_import = 'import pytest\n\n'
    if after.startswith(pytest_import) and not before.startswith(pytest_import):
        after = after.removeprefix(pytest_import)
    test_class = rule['test_class']
    old = {node.name for node in regression_functions(before, test_class)}
    added = [node for node in regression_functions(after, test_class) if node.name not in old]
    if len(added) != 1:
        return None
    actual, = added
    test_name = actual.name
    if not re.fullmatch(r'test_[a-zA-Z0-9_]+', test_name) or len(actual.decorator_list) != 1:
        return None
    decorator, = actual.decorator_list
    if not isinstance(decorator, ast.Call) or len(decorator.args) != 2:
        return None
    values = decorator.args[1]
    if not isinstance(values, ast.List) or not 5 <= len(values.elts) <= 12:
        return None
    samples = ast.literal_eval(values)
    if {type(value) for value in samples} != {bool, int, float, list, dict}:
        return None
    if rule['empty'] == 'falsy' and not all(samples):
        return None
    if rule['empty'] == 'none-or-blank' and {value for value in samples if type(value) is bool} != {True, False}:
        return None
    lines = after.splitlines(keepends=True)
    start, end = actual.decorator_list[0].lineno - 1, actual.end_lineno
    # A separator added with the method can precede or follow it. Module
    # functions normally use two blank lines and class methods one.
    spans = [(start, end)]
    for blanks in (1, 2):
        if lines[start - blanks:start] == ['\n'] * blanks:
            spans.append((start - blanks, end))
        if lines[end:end + blanks] == ['\n'] * blanks:
            spans.append((start, end + blanks))
    if not any(''.join(lines[:first] + lines[last:]) == before for first, last in spans):
        return None
    actual.name = 'test_inputs'
    decorator.args[1] = ast.List(elts=[], ctx=ast.Load())
    if ast.get_docstring(actual) is not None:
        actual.body.pop(0)
    params = 'self, raw' if test_class else 'raw'
    parser = next(iter(rule['functions'].values()))
    expected = ast.parse(f'''
@pytest.mark.parametrize("raw", [])
def test_inputs({params}):
    with pytest.raises({rule['exception']}, match={rule['match']!r}):
        {parser}(raw)
''').body[0]
    if ast.dump(actual) != ast.dump(expected):
        return None
    test_path = rule['test_path']
    test_id = '::'.join(part for part in (test_path, test_class, test_name) if part)
    return BackendGate(test_path, test_id, len(samples))


def backend_boundary_fix(api, files, base, head, rule):
    paths = {file['filename']: file for file in files}
    test_path = f'backend/{rule["test_path"]}'
    required = {*rule['functions'], test_path}
    if not required <= paths.keys() or any(
            path not in required and (not DOC.fullmatch(path) or path.startswith(('frontend/', 'deploy/')))
            for path in paths):
        return None
    if any(file['status'] not in ('added', 'modified') or file.get('previous_filename')
           or not changed_lines(file) for file in files):
        return None
    if any(paths[path]['status'] != 'modified' for path in required):
        return None

    before, after = tree_files(api, base), tree_files(api, head)
    # Check the complete tree changes, including file modes and gitlinks that
    # textual patches cannot represent. Only ordinary files may participate.
    if {path for path in before.keys() | after.keys()
            if before.get(path) != after.get(path)
            and any(entry and entry['type'] != 'tree' for entry in (before.get(path), after.get(path)))} != paths.keys():
        return None
    for path, file in paths.items():
        if (path in before) != (file['status'] == 'modified'):
            return None
        entries = [before[path], after[path]] if path in before else [after[path]]
        if any((entry['mode'], entry['type']) != ('100644', 'blob') for entry in entries):
            return None

    def sources(path):
        return python_blob(api, before[path]), python_blob(api, after[path])

    if not all(string_boundary_fix(*sources(path), name, rule) for path, name in rule['functions'].items()):
        return None
    return regression_test(*sources(test_path), rule)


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
REVIEW_PROTOCOL = 'product-impact-v2'
# Only these combinations may reach the receipt and the public PR comment.
REASONS = {
    'ui_change': ('product', 'interaction', '页面展示、操作或导航有变化'),
    'feedback': ('product', 'interaction', '用户可见的错误反馈或提示有变化'),
    'added': ('product', 'feature', '新增用户功能'),
    'removed': ('product', 'removal', '移除用户功能'),
    'rule_change': ('product', 'business', '权限、业务流程、规则或业务结果有变化'),
    'equivalent': ('internal', 'refactor', '内部重构，产品行为保持不变'),
    'efficiency': ('internal', 'performance', '性能优化，产品结果保持不变'),
    'existing_guard': ('internal', 'bugfix', '内部补充校验，已知生产调用方已有等效或更严格的检查'),
    'internal_fix': ('internal', 'bugfix', '内部缺陷修复，用户可见行为保持不变'),
    'callers': ('unknown', 'uncertain', '缺少判断用户影响所需的调用路径或校验证据'),
    'contract': ('unknown', 'uncertain', '无法确认业务契约或结果是否变化'),
    'visibility': ('unknown', 'uncertain', '无法确认页面或错误反馈是否变化'),
    'injection': ('unknown', 'uncertain', '检测到提示注入，无法可靠判断用户影响'),
}
CONTEXT_PREFIX = 'modified · 只读参考资料（非变更，不能引用为证据行）'
CALLERS = '主线 backend/app 直接调用及紧邻的异常检查（静态检索，不覆盖动态调用）'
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


def added_exception_tests(files, module, name):
    """Report structure only, never test text, values, or a claim that CI ran it."""
    exceptions = set()
    for file in files:
        if not file['filename'].startswith('backend/tests/') or not file['filename'].endswith('.py'):
            continue
        added = '\n'.join(row[1:] for row in changed_lines(file) if row.startswith('+'))
        if name not in added or len(added) > 4096 or SENSITIVE.search(added):
            continue
        try:
            tree = ast.parse(added)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for test in tree.body:
            if not isinstance(test, ast.FunctionDef) or not test.name.startswith('test_'):
                continue
            if not any(isinstance(i, ast.ImportFrom) and i.module == module and not i.level
                       and any(a.name == name and not a.asname for a in i.names) for i in test.body):
                continue
            for stmt in test.body:
                match stmt:
                    case ast.With(
                        items=[ast.withitem(context_expr=ast.Call(
                            func=ast.Attribute(value=ast.Name(id='pytest'), attr='raises'),
                            args=[ast.Name(id=exception)],
                        ))],
                        body=[ast.Expr(value=ast.Call(func=ast.Name(id=called)))],
                    ) if called == name and exception in {'ValueError', 'TypeError', 'OverflowError', 'RuntimeError'}:
                        exceptions.add(exception)
    return sorted(exceptions)


def caller_evidence(tree, filename, module, name, *, local):
    """Extract calls and adjacent guards, excluding unrelated lines, comments and function bodies."""
    imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and not n.level and n.module == module]
    aliases = {name} if local else {a.asname or name for n in imports for a in n.names if a.name == name}
    if not aliases:
        return []
    guards = {}
    for parent in ast.walk(tree):
        body = getattr(parent, 'body', None)
        if not isinstance(body, list):
            continue
        for guard, stmt in zip(body, body[1:]):
            if (isinstance(guard, ast.If) and not guard.orelse and len(guard.body) == 1
                    and isinstance(guard.body[0], ast.Raise) and isinstance(stmt, ast.Return)):
                guards[stmt.value] = guard
    calls = []
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in aliases:
            calls.append(dict(path=filename, line=call.lineno, imports=[ast.unparse(n) for n in imports],
                              guard=ast.unparse(guards[call]) if call in guards else None,
                              call=ast.unparse(call)))
    return calls


def python_context(inputs, files, main_sha):
    """Enrich a single Python edit from the immutable main tree, never a PR checkout."""
    if len(inputs) != 1 or inputs[0]['status'] != 'modified':
        return
    item, = inputs
    path, patch = item['filename'], item['patch']
    headers = re.findall(r'^@@ .*? @@(.*)$', patch, re.M)
    if not path.endswith('.py') or len(headers) != 1:
        return
    match = re.match(r' (?:async )?def ([A-Za-z_]\w{2,80})\(', headers[0])
    if not match:
        return
    name = match[1]
    module = path.removeprefix('backend/')[:-3].replace('/', '.')

    def git(*args):
        return subprocess.run(['git', *args], cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, check=True, timeout=5).stdout.decode('utf-8')

    try:
        matches = git('grep', '-l', '-F', '-e', name, main_sha, '--', 'backend/app/*.py')
        paths = sorted(row.removeprefix(main_sha + ':') for row in matches.splitlines())
        if path not in paths or len(paths) > 6:
            return
        constants, callers = {}, []
        for filename in paths:
            if not REVIEWABLE.fullmatch(filename) or SENSITIVE.search(filename):
                return
            source = git('show', f'{main_sha}:{filename}')
            if len(source) > 65536:
                return
            tree = ast.parse(source)
            if filename == path:
                if not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
                           for n in tree.body):
                    return
                for n in tree.body:
                    if (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                            and n.targets[0].id.isupper() and n.targets[0].id in patch
                            and isinstance(n.value, ast.Constant) and type(n.value.value) is int):
                        constants[n.targets[0].id] = n.value.value
            calls = caller_evidence(tree, filename, module, name, local=filename == path)
            if (not calls and filename != path) or len(callers) + len(calls) > 8:
                return
            callers.extend(calls)
        if not callers:
            return
        context = json.dumps({'主线函数': f'{module}.{name}', '主线整数常量': constants,
                              CALLERS: callers,
                              '新增直接调用测试的预期异常（不代表执行结果）': added_exception_tests(files, module, name)},
                             ensure_ascii=False, sort_keys=True)
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError, RecursionError):
        return
    if SENSITIVE.search(context) or len(context.encode()) > 6000:
        return
    # The relay accepts three string fields. Keep patch evidence and numbering intact.
    enriched = dict(item, status=CONTEXT_PREFIX + context)
    if len(json.dumps([enriched])) <= REVIEW_LIMIT:
        inputs[0] = enriched


def review_key(pr, inputs, main_sha):
    identity = [REVIEW_PROTOCOL, MODEL, pr['base']['repo']['full_name'], pr['number'],
                main_sha, pr['base']['sha'], pr['head']['sha'], inputs]
    return 'pr-impact-' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def review_decision(answer, inputs):
    if not isinstance(answer, dict) or set(answer) != {'scope', 'category', 'reason', 'file', 'line'}:
        raise ValueError('invalid review fields')
    code, path, line = answer['reason'], answer['file'], answer['line']
    if not isinstance(code, str) or code not in REASONS:
        raise ValueError('invalid review reason')
    scope, category, description = REASONS[code]
    if (answer['scope'], answer['category']) != (scope, category):
        raise ValueError('inconsistent review result')
    item = next((f for f in inputs if f['filename'] == path), None)
    lines = item['patch'].split('\n') if item else []
    if type(line) is not int or not 1 <= line <= len(lines) or not lines[line - 1].startswith(('+', '-')):
        raise ValueError('missing review evidence')
    if code == 'existing_guard':
        status = item['status']
        if len(inputs) != 1 or not status.startswith(CONTEXT_PREFIX):
            raise ValueError('missing caller context')
        callers = json.loads(status.removeprefix(CONTEXT_PREFIX))[CALLERS]
        if not callers or not all(call['guard'] for call in callers):
            raise ValueError('missing caller guards')
        description += f'，覆盖检索到的 {len(callers)} 处直接调用'
    reason = f'{MODEL} 判断为{description}（`{path}` 差异第 {line} 行）'
    if scope != 'internal':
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
    # Ambiguous or mixed edits to an enrolled boundary must not fall through
    # to the less restrictive legacy maintenance and model classifiers.
    touched = {path for file in files for path in (file['filename'], file.get('previous_filename'))}
    boundaries = [rule for rule in BOUNDARIES.values() if touched.intersection(rule['functions'])]
    if boundaries:
        decision, inputs = Decision(True, '后端边界改动超出可自动验证的范围'), None
    else:
        decision = classify_files(files)
        inputs = review_files(files) if decision.human else None
    if decision.human and not inputs and not boundaries:
        return decision
    login = pr['user']['login']
    if (not re.fullmatch(r'[A-Za-z0-9-]+(?:\[bot\])?', login)
            or api.get(f'/collaborators/{login}/permission')['permission'] not in {'write', 'maintain', 'admin'}):
        return Decision(True, '作者没有仓库写权限，不能自动免签')
    if boundaries:
        if len(boundaries) != 1:
            return decision
        rule, = boundaries
        main_sha = api.get('/git/ref/heads/main')['object']['sha']
        if base['ref'] != 'main' or base['sha'] != main_sha or (workflow_sha and workflow_sha != main_sha):
            return Decision(True, 'PR 基线与当前受信主线不一致，暂不能免签')
        try:
            if gate := backend_boundary_fix(api, files, base['sha'], head['sha'], rule):
                return Decision(False, rule['reason'], backend_ci=gate)
        except (ValueError, SyntaxError, KeyError, TypeError):
            return Decision(True, '后端边界差异证据不完整，保留人工签收')
        return decision
    if not inputs:
        return decision
    try:
        main_sha = api.get('/git/ref/heads/main')['object']['sha']
        if not re.fullmatch('[0-9a-f]{40}', main_sha) or (reviewer and workflow_sha != main_sha):
            return Decision(True, '主线版本已变更或无法核实，等待当前版本的 AI 判断')
        component_context(inputs, main_sha)
        if main_sha == base['sha']:
            python_context(inputs, files, main_sha)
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
