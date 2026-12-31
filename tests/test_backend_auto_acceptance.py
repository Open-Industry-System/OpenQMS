"""Offline product classification, queue exclusion and trusted CI state writes."""
import base64
import difflib
import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_oracle_ci_gate import BASE, HEAD, REPO, SHA, archive, pr as example_pr, preview_api, producer_entries
from test_pr_impact_review import SHARED


ACCEPTANCE = SHARED['ACCEPTANCE']
POLICY = ACCEPTANCE['POLICY']
VECTOR = POLICY['BOUNDARIES']['vector-dimensions']
PARSER, MIGRATION = VECTOR['functions']
TEST = 'backend/' + VECTOR['test_path']
TEST_ID = VECTOR['test_path'] + '::TestParseVectorDimensions::test_unsupported_types'
README = 'backend/app/utils/README.md'
COMBINED = '    if raw is None or raw.strip() == "":\n        return default\n'
NONE = '    if raw is None:\n        return default\n'
BLANK = '    if raw.strip() == "":\n        return default\n'
BEFORE = '''def parse_vector_dimensions(raw: str | None, default: int = 1536) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        dim = int(raw)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid vector dimensions: '{raw}'. Must be an integer.")
    if not (1 <= dim <= 2000):
        raise ValueError("Must be 1-2000.")
    return dim
'''
AFTER = BEFORE.replace(
    COMBINED, NONE + '    if not isinstance(raw, str):\n        ' + VECTOR['raise'] + '\n' + BLANK,
)
MIGRATION_BODY = '''
revision = "existing"

def upgrade():
    dim = _parse_vector_dimensions(op.get_context().get_x_argument(as_dictionary=True).get("dimensions"))
    op.execute(f"CREATE TABLE sample (value vector({dim}))")

def downgrade():
    op.execute("DROP TABLE sample")
'''
OLD_TEST = '''import pytest
from app.utils.vector import parse_vector_dimensions

class TestParseVectorDimensions:
    def test_default(self):
        assert parse_vector_dimensions(None) == 1536

    def test_valid_text(self):
        assert parse_vector_dimensions("768") == 768
'''
NEW_TEST = OLD_TEST + '''
    @pytest.mark.parametrize("raw", [True, False, 42, 2.5, [], {}])
    def test_unsupported_types(self, raw):
        with pytest.raises(ValueError, match="Must be an integer"):
            parse_vector_dimensions(raw)
'''


def files_and_blobs(api, changed):
    comparison = []
    trees = [[], []]
    for path, sources in changed.items():
        patch = list(difflib.unified_diff(*(text.splitlines() for text in sources), n=3))[2:]
        lines = [line for line in patch if line.startswith(('+', '-'))]
        comparison.append(dict(filename=path, status='modified', patch='\n'.join(patch),
                               changes=len(lines), additions=sum(line.startswith('+') for line in lines)))
        for tree, source in zip(trees, sources):
            content = source.encode()
            sha = hashlib.sha1(f'blob {len(content)}\0'.encode() + content).hexdigest()
            tree.append(dict(path=path, mode='100644', type='blob', sha=sha))
            api.data[f'/git/blobs/{sha}'] = dict(sha=sha, encoding='base64', size=len(content),
                                                content=base64.b64encode(content).decode())
    for ref, tree in zip((BASE, HEAD), trees):
        api.data[f'/git/trees/{ref}?recursive=1'] = dict(tree=tree + producer_entries(), truncated=False)
    api.data[f'/compare/{BASE}...{HEAD}?per_page=1'] = dict(files=comparison)
    api.data['/pulls/7']['changed_files'] = len(comparison)
    return comparison


@pytest.fixture
def files():
    return {
        PARSER: (BEFORE, AFTER),
        MIGRATION: tuple(source.replace('def parse_', 'def _parse_') + MIGRATION_BODY
                         for source in (BEFORE, AFTER)),
        TEST: (OLD_TEST, NEW_TEST),
        README: ('Parameter parsing.\n', 'Parameter parsing and invalid input.\n'),
    }


@pytest.fixture
def api(files):
    api = preview_api()
    api.repo = REPO
    api.data['/pulls/7'].update(body='', draft=False)
    files_and_blobs(api, files)
    api.pages = Mock(return_value=[api.data['/pulls/7']])
    api.notice = Mock()
    api.status = Mock()
    api.classification_label = Mock()
    run = api.data['/actions/runs/42']
    latest = dict(id=42, head_sha=HEAD, run_number=50, run_attempt=run['run_attempt'],
                  status='completed', conclusion='success')
    api.data[f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100'] = dict(
        total_count=1, workflow_runs=[latest],
    )
    jobs = api.data['/actions/runs/42/attempts/2/jobs?per_page=100']
    jobs['jobs'].extend(dict(name=name, conclusion='success') for name in (
        'backend-gates', 'docs-check', *(f'module-browser ({shard}/4)' for shard in range(1, 5)),
    ))
    jobs['total_count'] = len(jobs['jobs'])
    api.api_receipt = dict(
        layer='api', frozen_sha=SHA, status='PASSED', exit_code=0, selected=12, passed=12, skipped=0,
        errors=0, failed=0, xfailed=0, xpassed=0, deselected=0,
        command=['pytest', TEST.removeprefix('backend/')],
        backend_groups={'internal-boundaries': 12},
        backend_selection_sha256='f' * 64,
        backend_boundary_cases={TEST_ID: 6, VECTOR['test_path'] + '::test_unrelated': 6},
    )
    api.data['/actions/artifacts/0/zip'] = archive({'api-receipt.json': api.api_receipt})
    return api


@pytest.mark.parametrize('extra', [
    'frontend/src/pages/Home.tsx', 'backend/app/api/settings.py', 'backend/app/core/auth.py',
    'backend/app/models/embedding.py', 'backend/app/services/write.py',
    'backend/alembic/versions/new_migration.py', 'backend/tests/conftest.py',
    'scripts/pr-acceptance-policy.py', 'scripts/backend-auto-acceptance.json', '.github/workflows/test.yml',
])
def test_mixed_or_policy_changes_cannot_borrow_backend_exemption(api, files, extra):
    files[extra] = ('before\n', 'after\n')
    files_and_blobs(api, files)
    reviewer = Mock()
    assert POLICY['classify'](api, api.data['/pulls/7'], reviewer=reviewer, workflow_sha=BASE).human
    reviewer.assert_not_called()


@pytest.mark.parametrize('path, old, new', [
    (MIGRATION, 'CREATE TABLE', 'CREATE UNLOGGED TABLE'),
    (MIGRATION, 'DROP TABLE sample', 'TRUNCATE TABLE sample'),
    (MIGRATION, 'revision = "existing"', 'revision = "different"'),
    (MIGRATION, '    return dim', '    op.execute("DELETE FROM sample")\n    return dim'),
    (MIGRATION, '    return dim', '    return 768'),
    (PARSER, 'default: int = 1536', 'default: int = 768'),
    (PARSER, '1 <= dim <= 2000', '1 <= dim <= 3000'),
    (PARSER, 'isinstance(raw, str)', 'isinstance(raw, (str, bytes))'),
    (TEST, 'parse_vector_dimensions(raw)', 'raise ValueError("Must be an integer")'),
    (TEST, '    def test_unsupported_types', '    @pytest.mark.skip\n    def test_unsupported_types'),
    (TEST, '[True, False, 42, 2.5, [], {}]', '[True, 1, 2, 3, 4, 5]'),
    (TEST, 'assert parse_vector_dimensions("768") == 768', 'assert True'),
])
def test_changes_to_contract_migration_or_executed_regression_require_human(api, files, path, old, new):
    before, after = files[path]
    files[path] = before, after.replace(old, new)
    files_and_blobs(api, files)
    assert POLICY['classify'](api, api.data['/pulls/7']).human


@pytest.mark.parametrize('evidence', [
    'test-absent', 'patch', 'tree', 'mode', 'hidden-file', 'stale-main', 'special', 'read-author',
])
def test_incomplete_content_or_manual_override_requires_human(api, files, evidence):
    pr = api.data['/pulls/7']
    tree = api.data[f'/git/trees/{HEAD}?recursive=1']
    if evidence == 'test-absent':
        del files[TEST]
        files_and_blobs(api, files)
    elif evidence == 'patch':
        api.data[f'/compare/{BASE}...{HEAD}?per_page=1']['files'][0]['changes'] += 1
    elif evidence == 'tree':
        tree['truncated'] = True
    elif evidence == 'mode':
        tree['tree'][0]['mode'] = '120000'
    elif evidence == 'hidden-file':
        tree['tree'].append(dict(path='backend/app/models/hidden.py', mode='100644', type='blob', sha='f' * 40))
    elif evidence == 'stale-main':
        api.data['/git/ref/heads/main']['object']['sha'] = 'd' * 40
    elif evidence == 'read-author':
        api.data['/collaborators/alice/permission']['permission'] = 'read'
    else:
        pr['body'] = '<!-- openqms-preview-fixture: required -->'
    assert POLICY['classify'](api, pr).human


def test_type_check_also_applies_when_defaults_are_already_separate(api, files):
    for path in (PARSER, MIGRATION):
        before, after = files[path]
        files[path] = before.replace(COMBINED, NONE + BLANK), after
    files_and_blobs(api, files)
    assert POLICY['classify'](api, api.data['/pulls/7']).backend_ci


@pytest.mark.parametrize('change', [None, 'keywords', 'empty', 'write', 'manual-api', 'test-skip'])
def test_real_keyword_normalizer_uses_the_same_policy_and_exact_regression(api, change):
    root = Path(__file__).parents[1]
    source = 'backend/app/utils/text.py'
    test = 'backend/tests/test_text.py'
    before = (root / source).read_text()
    empty = '    if not text:\n        return []\n'
    after = before.replace(empty, empty + '    if not isinstance(text, str):\n'
                                          '        raise TypeError("Keyword text must be a string.")\n')
    original_tests = (root / test).read_text()
    updated_tests = 'import pytest\n\n' + original_tests + '''

@pytest.mark.parametrize("raw", [True, 42, 2.5, [1], {"x": 1}])
def test_non_text_has_a_stable_error(raw):
    with pytest.raises(TypeError, match="Keyword text must be a string"):
        extract_keywords(raw)
'''
    if change == 'keywords':
        after = after.replace('if token.isdigit():', 'if token.isdecimal():')
    elif change == 'empty':
        after = after.replace('return []', 'return ["missing"]')
    elif change == 'write':
        after = after.replace('raise TypeError', 'db.commit()\n        raise TypeError')
    elif change == 'test-skip':
        updated_tests = updated_tests.replace('@pytest.mark.parametrize', '@pytest.mark.skip\n@pytest.mark.parametrize')
    changed = {source: (before, after), test: (original_tests, updated_tests)}
    if change == 'manual-api':
        changed['backend/app/api/capa.py'] = ('before\n', 'after\n')
    files_and_blobs(api, changed)
    decision = POLICY['classify'](api, api.data['/pulls/7'])
    if change:
        assert decision.human
    else:
        assert not decision.human
        assert decision.backend_ci.test_id == 'tests/test_text.py::test_non_text_has_a_stable_error'
        assert decision.backend_ci.cases == 5


@pytest.mark.parametrize('problem', [
    None, 'newer-failure', 'rerun', 'expired', 'wrong-merge', 'foreign', 'missing-job',
    'forged-origin', 'missing-regression', 'unrelated-tests', 'partial-regression',
    'changed-producer', 'skipped-regression', 'no-ci', 'stale-checkout', 'draft',
])
def test_status_only_completes_after_current_ci_and_no_human_or_queue(api, problem, monkeypatch):
    pr = api.data['/pulls/7']
    monkeypatch.setenv('OPENQMS_ACCEPTANCE_SHA', 'd' * 40 if problem == 'stale-checkout' else BASE)
    ci_list = api.data[f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100']
    ci = api.data['/actions/runs/42']
    if problem == 'newer-failure':
        ci_list['workflow_runs'].append(dict(ci_list['workflow_runs'][0], id=43, run_number=51))
        ci_list['total_count'] = 2
        api.data['/actions/runs/43'] = dict(ci, id=43, conclusion='failure')
    elif problem == 'changed-producer':
        api.data[f'/git/trees/{SHA}?recursive=1']['tree'][0]['sha'] = 'f' * 40
    elif problem == 'rerun':
        ci['run_attempt'] += 1
    elif problem == 'expired':
        api.data['/actions/runs/42/artifacts?per_page=100']['artifacts'][0]['expired'] = True
    elif problem == 'wrong-merge':
        api.api_receipt['frozen_sha'] = HEAD
    elif problem == 'foreign':
        ci['head_repository'] = {'full_name': 'other/repo'}
    elif problem == 'missing-job':
        api.data['/actions/runs/42/attempts/2/jobs?per_page=100']['jobs'][-1]['conclusion'] = 'skipped'
    elif problem == 'forged-origin':
        api.data['/actions/runs/42/artifacts?per_page=100']['artifacts'][0]['workflow_run']['id'] = 43
    elif problem == 'missing-regression':
        del api.api_receipt['backend_boundary_cases']
    elif problem == 'unrelated-tests':
        del api.api_receipt['backend_boundary_cases'][TEST_ID]
    elif problem == 'partial-regression':
        api.api_receipt['backend_boundary_cases'][TEST_ID] = 5
    elif problem == 'skipped-regression':
        api.api_receipt.update(passed=11, skipped=1)
    elif problem == 'no-ci':
        ci_list.update(workflow_runs=[], total_count=0)
    elif problem == 'draft':
        pr['draft'] = True
    api.data['/actions/artifacts/0/zip'] = archive({'api-receipt.json': api.api_receipt})

    summary = []
    ACCEPTANCE['route_acceptance'](api, pr, summary)
    states = {args[1]: args[2] for args, _ in api.status.call_args_list}
    if problem in {'stale-checkout', 'missing-regression', 'unrelated-tests',
                   'partial-regression', 'skipped-regression'}:
        assert states == {ACCEPTANCE['PLAN']: 'failure', ACCEPTANCE['ACCEPT']: 'pending'}
        assert api.classification_label.call_args.args[1].human
        return
    assert api.classification_label.call_args.args[1].backend_ci
    expected = 'pending' if problem else 'success'
    assert states == {ACCEPTANCE['PLAN']: expected, ACCEPTANCE['ACCEPT']: expected}
    assert '人工已确认' not in str(api.status.call_args_list)
    assert '签收命令' not in str(api.notice.call_args_list)
    api.pages.assert_not_called()
    if not problem:
        api.data[f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&status=success&per_page=20'] = (
            dict(workflow_runs=[dict(id=42)])
        )
        assert SHARED['eligible_releases'](api, api) == []
        assert 'CI 运行 42 第 2 次' in str(api.notice.call_args_list)


def test_completed_ci_without_regression_can_queue_with_a_manual_plan(api):
    api.data['/pulls/7']['body'] = example_pr()['body']
    del api.api_receipt['backend_boundary_cases']
    api.data['/actions/artifacts/0/zip'] = archive({'api-receipt.json': api.api_receipt})
    api.data[f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&status=success&per_page=20'] = (
        dict(workflow_runs=[dict(id=42)])
    )
    rows = SHARED['eligible_releases'](api, api)
    assert len(rows) == 1 and rows[0][0]['pr'] == 7


def test_ci_restarted_during_notification_does_not_complete_status(api, monkeypatch):
    monkeypatch.setenv('OPENQMS_ACCEPTANCE_SHA', BASE)
    listing = api.data[f'/actions/workflows/test.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100']

    def restart(*args, **kwargs):
        listing['workflow_runs'][0].update(run_attempt=3, status='in_progress', conclusion=None)

    api.notice.side_effect = restart
    ACCEPTANCE['route_acceptance'](api, api.data['/pulls/7'], [])
    assert all(args[2] == 'pending' for args, _ in api.status.call_args_list)


def test_workflow_reconciles_ci_events_without_checking_out_the_pr():
    import yaml

    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/pr-preview-acceptance.yml').read_text())
    trigger = workflow[True]['workflow_run']
    assert 'Test OpenQMS' in trigger['workflows']
    assert {'in_progress', 'completed'} <= set(trigger['types'])
    assert 'concurrency' not in workflow
    reconcile = workflow['jobs']['reconcile']
    assert reconcile['concurrency']['queue'] == 'max'
    assert reconcile['concurrency']['cancel-in-progress'] is False
    preflight = workflow['jobs']['comment-preflight']
    assert set(preflight['permissions'].values()) == {'read'}
    assert "github.event.changes.body.from" in preflight['if']
    assert "github.event.comment.body" in preflight['if']
    assert "--check-comment" in preflight['steps'][-1]['run']
    assert reconcile['needs'] == 'comment-preflight'
    assert "needs.comment-preflight.outputs.authorized == 'true'" in reconcile['if']
    assert "github.event_name != 'issue_comment' && needs.comment-preflight.result == 'skipped'" in reconcile['if']
    checkout, check = workflow['jobs']['reconcile']['steps']
    assert checkout['with']['ref'] == '${{ github.event.repository.default_branch }}'
    assert check['env']['OPENQMS_ACCEPTANCE_SHA'] == '${{ steps.trusted-source.outputs.commit }}'
