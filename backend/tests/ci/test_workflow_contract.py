from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
import copy
import os
import subprocess
import re
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]
AUTOMATIC_PATH = ROOT / '.github/workflows/test.yml'
ACCEPTANCE_PATH = ROOT / '.github/workflows/acceptance.yml'
R5_NATIVE_PATH = ROOT / '.github/workflows/r5-native.yml'
PG_IMAGE = 'pgvector/pgvector:pg15'
CLAMAV_IMAGE = (
    'clamav/clamav:1.4.3_base@sha256:'
    'be37f82c9cccf6c2559a44b8fb537e6f11e8547b37988650b169c4540c2f298c'
)


class GitHubActionsLoader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2-style booleans so `on` remains a key."""


GitHubActionsLoader.yaml_implicit_resolvers = {
    key: [entry for entry in value if entry[0] != 'tag:yaml.org,2002:bool']
    for key, value in copy.deepcopy(yaml.SafeLoader.yaml_implicit_resolvers).items()
}
GitHubActionsLoader.add_implicit_resolver(
    'tag:yaml.org,2002:bool', re.compile(r'^(?:true|false)$', re.IGNORECASE), list('tTfF'),
)


def _load_workflow(path: Path) -> dict[str, object]:
    assert path.is_file(), f'missing workflow: {path.relative_to(ROOT)}'
    data = yaml.load(path.read_text(), Loader=GitHubActionsLoader)
    assert isinstance(data, dict)
    assert 'on' in data, 'YAML parser must preserve the Actions `on` key'
    return data


def _jobs(workflow: Mapping[str, object]) -> Mapping[str, Mapping[str, object]]:
    jobs = workflow.get('jobs')
    assert isinstance(jobs, Mapping)
    return jobs  # type: ignore[return-value]


def _steps(job: Mapping[str, object]) -> list[Mapping[str, object]]:
    steps = job.get('steps')
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, Mapping)]


def _named_steps(job: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    return {str(step['name']): step for step in _steps(job) if 'name' in step}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for nested in value.values():
            yield from _strings(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _strings(nested)


def _assert_secretless(job: Mapping[str, object]) -> None:
    assert not any('secrets.' in text for text in _strings(job))


def _assert_checkouts_do_not_persist_credentials(workflow: Mapping[str, object]) -> None:
    checkout_steps = [
        step
        for job in _jobs(workflow).values()
        for step in _steps(job)
        if str(step.get('uses', '')).startswith('actions/checkout@')
    ]
    assert checkout_steps
    for checkout in checkout_steps:
        options = checkout.get('with')
        assert isinstance(options, Mapping)
        assert options.get('persist-credentials') is False


def _postgres_environment(job: Mapping[str, object], job_name: str) -> dict[str, object]:
    services = job.get('services')
    assert isinstance(services, Mapping)
    postgres = services.get('postgres')
    assert isinstance(postgres, Mapping)
    assert postgres.get('image') == PG_IMAGE
    assert postgres.get('ports') == ['5432/tcp']
    options = str(postgres.get('options', ''))
    assert '--health-cmd pg_isready' in options
    for label in (
        '--label openqms.ci.run=${{ github.run_id }}',
        '--label openqms.ci.attempt=${{ github.run_attempt }}',
        f'--label openqms.ci.job={job_name}',
    ):
        assert label in options
    return dict(postgres)


def _assert_disabled_provider_environment(step: Mapping[str, object]) -> None:
    env = step.get('env')
    assert isinstance(env, Mapping)
    for key in ('LLM_PROVIDER', 'LLM_API_KEY', 'LLM_BASE_URL', 'EMBEDDING_PROVIDER', 'EMBEDDING_API_KEY'):
        assert env.get(key) == ''
    assert 'E2E_MODE' not in env


def test_automatic_workflow_is_secretless_on_main_pushes_and_main_pull_requests() -> None:
    workflow = _load_workflow(AUTOMATIC_PATH)
    triggers = workflow['on']
    assert isinstance(triggers, Mapping)
    push = triggers.get('push')
    pull_request = triggers.get('pull_request')
    assert isinstance(push, Mapping) and push.get('branches') == ['main']
    assert 'tags' not in push
    assert isinstance(pull_request, Mapping) and pull_request.get('branches') == ['main']
    assert workflow.get('permissions') == {'contents': 'read'}
    assert workflow.get('concurrency') == {
        'group': 'ci-${{ github.workflow }}-${{ github.ref }}',
        'cancel-in-progress': True,
    }
    assert 'pull_request_target' not in triggers
    _assert_checkouts_do_not_persist_credentials(workflow)
    for job in _jobs(workflow).values():
        _assert_secretless(job)
        env = job.get('env')
        assert isinstance(env, Mapping)
        for key in ('LLM_PROVIDER', 'LLM_API_KEY', 'LLM_BASE_URL', 'EMBEDDING_PROVIDER', 'EMBEDDING_API_KEY'):
            assert env.get(key) == ''


@pytest.mark.parametrize(('job_name', 'consumer'), [
    ('backend-gates', 'Run backend module gates'),
    ('browser-protection', 'Run Agent browser module gate'),
])
def test_pi_runtime_is_installed_before_agent_tests(job_name: str, consumer: str) -> None:
    steps = _named_steps(_jobs(_load_workflow(AUTOMATIC_PATH))[job_name])
    node = steps['Set up Node.js']
    pi = steps['Install locked Pi Agent dependencies']
    assert node['with']['node-version'] == '22.23.2'
    assert 'backend/pi-agent/package-lock.json' in node['with']['cache-dependency-path'].splitlines()
    assert 'if' not in node and 'if' not in pi
    assert pi['working-directory'] == 'backend/pi-agent'
    assert 'npm ci --omit=dev --ignore-scripts' in pi['run']
    order = list(steps)
    assert order.index('Set up Node.js') < order.index('Install locked Pi Agent dependencies') < order.index(consumer)


def test_backend_uses_a_verified_random_port_database_before_every_database_consumer() -> None:
    backend = _jobs(_load_workflow(AUTOMATIC_PATH))['backend-gates']
    _postgres_environment(backend, 'backend-gates')
    steps = _named_steps(backend)
    prepare = steps['Run backend module gates']
    required_env = {
        'PG15_CONTAINER': '${{ job.services.postgres.id }}',
        'GITHUB_RUN_ID': '${{ github.run_id }}',
        'GITHUB_RUN_ATTEMPT': '${{ github.run_attempt }}',
        'GITHUB_JOB': 'backend-gates',
        "TEST_DATABASE_URL": "postgresql+asyncpg://qms:qms_dev_2026@localhost:${{ job.services.postgres.ports['5432'] }}/qms_test",
    }
    assert isinstance(prepare.get('env'), Mapping)
    assert {key: prepare['env'].get(key) for key in required_env} == required_env
    assert prepare['run'].splitlines() == [
        'make check-test-db',
        'cd backend',
        'PYTHONPATH=.:.. python tests/e2e/capa_outcome_runner.py api --module-gates',
    ]
    assert '-m tests.ci.prepare_database' in (ROOT / 'Makefile').read_text()
    _assert_disabled_provider_environment(prepare)


def test_frontend_typecheck_must_pass_before_bundling() -> None:
    steps = _named_steps(_jobs(_load_workflow(AUTOMATIC_PATH))['frontend-checks'])
    assert list(steps).index('TypeScript check') < list(steps).index('Build check')
    for name, kind in [('TypeScript check', 'tsc'), ('Build check', 'build')]:
        step = steps[name]
        assert f'-m tests.ci.acceptance_evidence frontend {kind}' in str(step['run'])
        assert not step.get('continue-on-error')
        assert 'if' not in step


def test_frontend_uses_its_lockfile_without_falling_back_to_npm_install() -> None:
    frontend = _jobs(_load_workflow(AUTOMATIC_PATH))['frontend-checks']
    steps = _named_steps(frontend)
    install = steps['Validate lockfile and install dependencies']
    script = str(install.get('run', ''))
    assert 'package-lock.json' in script
    assert 'npm ci' in script
    assert 'npm install' not in script
    assert 'lockfile' in script.lower()
    assert steps['Run frontend module gates']['run'] == 'python3 scripts/module_gates.py --layer frontend'


@pytest.mark.parametrize(('path', 'job_name'), [
    (AUTOMATIC_PATH, 'browser-protection'),
    (AUTOMATIC_PATH, 'module-browser'),
    (ACCEPTANCE_PATH, 'live-capa'),
    (ACCEPTANCE_PATH, 'scanner'),
])
def test_chromium_jobs_pin_a_playwright_supported_ubuntu_runner(path: Path, job_name: str) -> None:
    job = _jobs(_load_workflow(path))[job_name]
    assert job.get('runs-on') == 'ubuntu-24.04', (
        f'{path.name}:{job_name} must not follow ubuntu-latest beyond Playwright support'
    )


def test_browser_protection_is_a_separate_secretless_postgres_and_chromium_job() -> None:
    browser = _jobs(_load_workflow(AUTOMATIC_PATH))['browser-protection']
    _postgres_environment(browser, 'browser-protection')
    _assert_secretless(browser)
    steps = _named_steps(browser)
    prepare = steps['Prepare verified browser database']
    assert isinstance(prepare.get('env'), Mapping)
    assert prepare['env'].get('PG15_CONTAINER') == '${{ job.services.postgres.id }}'
    assert prepare['env'].get('GITHUB_JOB') == 'browser-protection'
    assert prepare['env'].get('TEST_DATABASE_URL') == (
        "postgresql+asyncpg://qms:qms_dev_2026@localhost:${{ job.services.postgres.ports['5432'] }}/qms_test"
    )
    _assert_disabled_provider_environment(prepare)
    assert 'npm ci' in str(steps['Install frontend dependencies'].get('run', ''))
    assert 'npx --no-install playwright install --with-deps chromium' in str(steps['Install Chromium'].get('run', ''))
    check = steps['Run Agent browser module gate']
    assert check['run'].splitlines() == [
        'cd backend',
        'PYTHONPATH=.:.. python tests/e2e/capa_outcome_runner.py browser --module-gates',
    ]
    assert _steps(browser).index(prepare) < _steps(browser).index(check)
    assert check['env']['OPENQMS_AGENT_PRODUCT_FULL'] == '1'
    _assert_disabled_provider_environment(check)


def test_compose_browser_runs_registered_module_gates_without_attachment_profile():
    job = _jobs(_load_workflow(AUTOMATIC_PATH))['module-browser']
    steps = _named_steps(job)
    run = steps['Run Compose browser module gates']
    assert run['run'] == 'python3 scripts/module_gates.py --compose-browser --shard "$COMPOSE_SHARD"'
    assert run['env'] == {'COMPOSE_SHARD': '${{ matrix.shard }}'}
    assert job['strategy']['fail-fast'] is False
    assert 'continue-on-error' not in job and 'continue-on-error' not in run
    assert '--profile e2e' in steps['Build module test images']['run']
    workbook_setup = steps['Install workbook verifier dependency']
    assert 'python3 -m pip install' in workbook_setup['run']
    assert 'openpyxl==' in workbook_setup['run']
    assert _steps(job).index(workbook_setup) < _steps(job).index(run)
    assert 'AGENT_ATTACHMENT_BROWSER_NONCE: ${AGENT_ATTACHMENT_BROWSER_NONCE:-}' in (
        ROOT / 'docker-compose.yml'
    ).read_text()


def test_compose_matrix_covers_each_registered_browser_module_once():
    job = _jobs(_load_workflow(AUTOMATIC_PATH))['module-browser']
    shards = job['strategy']['matrix']['shard']
    assert shards == ['1/4', '2/4', '3/4', '4/4']

    def inventory(*args):
        return subprocess.check_output(
            [sys.executable, 'scripts/module_gates.py', '--compose-browser', '--list', *args],
            cwd=ROOT, text=True,
        ).splitlines()

    expected = inventory()
    assert 'agent / browser' not in expected
    groups = [inventory('--shard', shard) for shard in shards]
    assert all(groups)
    assert sorted(item for group in groups for item in group) == sorted(expected)


@pytest.mark.parametrize('args', [
    ['--shard', '1/4'], ['--compose-browser', '--shard', '0/4'],
    ['--compose-browser', '--shard', '5/4'], ['--compose-browser', '--shard', '1/999'],
    ['--compose-browser', '--shard', 'bad'], ['--compose-browser', '--shard', '1/4', '--module', 'iqc'],
])
def test_invalid_compose_shard_is_rejected(args):
    result = subprocess.run(
        [sys.executable, 'scripts/module_gates.py', '--list', *args], cwd=ROOT, capture_output=True,
    )
    assert result.returncode == 2
    assert not result.stdout


def test_docs_check_covers_test_infrastructure_and_keeps_the_pr_exception() -> None:
    docs = _jobs(_load_workflow(AUTOMATIC_PATH))['docs-check']
    assert docs.get('if') == "github.event_name == 'pull_request'"
    script = str(_named_steps(docs)['Verify docs updated alongside code changes'].get('run', ''))
    assert 'docs-not-needed' in script
    for infrastructure in ('.github/workflows/', 'Makefile', 'backend/tests/', 'frontend/e2e/', 'playwright'):
        assert infrastructure in script
    assert 'AGENTS.md' in script
    assert 'CLAUDE.md' not in script
    assert 'docs/' in script and 'README.md' in script


def test_sdk_matrix_is_secretless_dependency_free_and_uploads_only_safe_evidence() -> None:
    job = _jobs(_load_workflow(AUTOMATIC_PATH))['sdk-checks']
    assert job['strategy']['matrix']['python-version'] == ['3.11', '3.12', '3.13']
    assert 'services' not in job and 'continue-on-error' not in job
    _assert_disabled_provider_environment(job)
    steps = _named_steps(job)
    assert steps['Set up SDK Python']['with']['python-version'] == '${{ matrix.python-version }}'
    install = steps['Install SDK developer tools']
    assert install['run'].strip() == 'python -m pip install pytest setuptools==79.0.1'
    check = steps['Run SDK checks']
    assert 'make check-sdk SDK_PYTHON_BIN=python' in check['run']
    for step in (install, check):
        _assert_disabled_provider_environment(step)
    for text in _strings(job):
        assert 'requirements.txt' not in text and 'E2E_MODE' not in text
    upload = steps['Upload SDK safe receipts']
    assert upload['if'] == 'always()'
    assert upload['with']['if-no-files-found'] == 'error'
    assert upload['with']['name'] == 'sdk-checks-${{ matrix.python-version }}-evidence'
    assert '**/*-receipt.json' in upload['with']['path']
    assert '*.whl' not in upload['with']['path']


def test_module_gates_do_not_add_technical_regressions_or_build_the_sdk() -> None:
    jobs = _jobs(_load_workflow(AUTOMATIC_PATH))
    for name in ('backend-gates', 'browser-protection'):
        commands = '\n'.join(step.get('run', '') for step in _steps(jobs[name]))
        for other in ('make check-backend', 'make check-browser', 'setuptools==', 'test_schema.py',
                      'test_spc_engine.py', 'app.services.capa_doc_gate_preflight', '--pytest-target'):
            assert other not in commands


def test_docs_code_regex_includes_sdk_changes() -> None:
    docs = _jobs(_load_workflow(AUTOMATIC_PATH))['docs-check']
    script = _named_steps(docs)['Verify docs updated alongside code changes']['run']
    code_line = next(line for line in script.splitlines() if line.strip().startswith('CODE='))
    assert 'sdk/' in code_line


def test_manual_workflow_is_main_only_fixed_choice_and_has_no_cancellation_policy() -> None:
    workflow = _load_workflow(ACCEPTANCE_PATH)
    assert workflow['on'] == {
        'workflow_dispatch': {
            'inputs': {
                'gate': {
                    'description': 'Acceptance gate to run',
                    'required': True,
                    'type': 'choice',
                    'options': ['live-capa', 'scanner', 'all'],
                },
            },
        },
    }
    assert workflow.get('permissions') == {'contents': 'read'}
    assert 'concurrency' not in workflow
    _assert_checkouts_do_not_persist_credentials(workflow)
    preflight = _jobs(workflow)['preflight']
    assert 'runs-on' in preflight
    steps = _named_steps(preflight)
    checkout = steps['Checkout main at preflight']
    assert isinstance(checkout.get('with'), Mapping) and checkout['with'].get('ref') == 'main'
    script = str(steps['Verify dispatch and freeze main SHA'].get('run', ''))
    for required in (
        'set -euo pipefail',
        '[ "$GITHUB_EVENT_NAME" = workflow_dispatch ]',
        '[ "$GITHUB_REF" = refs/heads/main ]',
        'case "$GATE" in live-capa|scanner|all)',
        'git rev-parse HEAD',
        'frozen_sha',
    ):
        assert required in script


def test_manual_live_and_scanner_gates_are_independent_and_only_live_receives_provider_values() -> None:
    workflow = _load_workflow(ACCEPTANCE_PATH)
    jobs = _jobs(workflow)
    preflight = jobs['preflight']
    assert 'environment' not in preflight
    live = jobs['live-capa']
    scanner = jobs['scanner']
    assert live.get('needs') == ['preflight']
    assert scanner.get('needs') == ['preflight']
    assert "inputs.gate == 'live-capa' || inputs.gate == 'all'" in str(live.get('if', ''))
    assert "inputs.gate == 'scanner' || inputs.gate == 'all'" in str(scanner.get('if', ''))
    assert live.get('environment') == 'ci-acceptance'
    _postgres_environment(live, 'live-capa')
    live_steps = _named_steps(live)
    assert live_steps['Checkout frozen main SHA'].get('with', {}).get('ref') == '${{ needs.preflight.outputs.frozen_sha }}'
    live_env_steps = [step for step in _steps(live) if any('secrets.' in text for text in _strings(step))]
    assert len(live_env_steps) == 1
    live_execution = live_env_steps[0]
    assert live_execution.get('name') == 'Run live CAPA acceptance'
    assert isinstance(live_execution.get('env'), Mapping)
    for key in ('LLM_PROVIDER', 'LLM_MODEL', 'LLM_TIMEOUT', 'LLM_API_KEY', 'LLM_BASE_URL'):
        assert key in live_execution['env']
    assert 'make check-live' in str(live_execution.get('run', ''))
    assert 'npx --no-install playwright install --with-deps chromium' in str(live_steps['Install Chromium'].get('run', ''))
    for step in _steps(live):
        if step is not live_execution:
            assert not any('secrets.' in text for text in _strings(step))
    _assert_secretless(scanner)
    scanner_steps = _named_steps(scanner)
    assert scanner_steps['Checkout frozen main SHA'].get('with', {}).get('ref') == '${{ needs.preflight.outputs.frozen_sha }}'
    assert 'npx --no-install playwright install --with-deps chromium' in str(scanner_steps['Install Chromium'].get('run', ''))
    assert 'make agent-attachment-e2e' in str(scanner_steps['Run scanner acceptance'].get('run', ''))
    assert CLAMAV_IMAGE in (ROOT / 'docker-compose.yml').read_text()


def test_manual_summary_requires_requested_successful_receipts_and_marks_other_gate_not_requested() -> None:
    summary = _jobs(_load_workflow(ACCEPTANCE_PATH))['summary']
    assert summary.get('if') == 'always()'
    assert summary.get('needs') == ['preflight', 'live-capa', 'scanner']
    script = str(_named_steps(summary)['Require requested gate receipts'].get('run', ''))
    for required in ('NOT_REQUESTED', 'cancelled', 'blocked', 'receipt', 'exit 1'):
        assert required in script
    assert 'continue-on-error' not in '\n'.join(_strings(summary))


def _assert_safe_expressions(workflow: Mapping[str, object]) -> None:
    checked = copy.deepcopy(workflow)
    sdk = _jobs(checked).get('sdk-checks')
    if sdk is not None:
        assert sdk['strategy']['matrix'] == {'python-version': ['3.11', '3.12', '3.13']}
        steps = _named_steps(sdk)
        setup = steps['Set up SDK Python']
        upload = steps['Upload SDK safe receipts']
        assert setup['uses'] == 'actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065'
        assert upload['uses'] == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02'
        assert setup['with']['python-version'] == '${{ matrix.python-version }}'
        assert upload['with']['name'] == 'sdk-checks-${{ matrix.python-version }}-evidence'
        # Exempt only these two validated fields, never the rest of the workflow.
        setup['with']['python-version'] = '3.11'
        upload['with']['name'] = 'sdk-checks-3.11-evidence'
    compose = _jobs(checked).get('module-browser')
    if compose is not None:
        run = _named_steps(compose)['Run Compose browser module gates']
        assert run['env']['COMPOSE_SHARD'] == '${{ matrix.shard }}'
        run['env']['COMPOSE_SHARD'] = '1/4'
    serialized = '\n'.join(_strings(checked))
    assert '/Users/' not in serialized
    expressions = re.findall(r'\$\{\{\s*([^}]+?)\s*}}', serialized)
    assert expressions
    for expression in expressions:
        assert expression.startswith(('github.', 'inputs.', 'needs.', 'steps.', 'vars.', 'secrets.', 'job.', 'env.')) or expression.startswith('toJson(github.')
    assert '${{' not in re.sub(r'\$\{\{\s*(?:github\.|inputs\.|needs\.|steps\.|vars\.|secrets\.|job\.|env\.|toJson\(github\.)[^}]+}}', '', serialized)


@pytest.mark.parametrize('job_name, expression', [
    ('sdk-checks', '${{ matrix.foo }}'),
    ('sdk-checks', '${{ matrix.python-version }}'),
    ('module-browser', '${{ matrix.shard }}'),
    ('backend-tests', '${{ matrix.python-version }}'),
    ('backend-tests', "${{ fromJSON('unsafe') }}"),
    ('backend-tests', '${{ malformed'),
])
def test_expression_contract_rejects_unapproved_locations_and_expressions(job_name, expression):
    workflow = _load_workflow(AUTOMATIC_PATH)
    workflow['jobs'][job_name]['env']['UNAPPROVED'] = expression
    with pytest.raises(AssertionError):
        _assert_safe_expressions(workflow)


@pytest.mark.parametrize('matrix', [
    {'python-version': ['3.11', '3.12']},
    {'python-version': ['3.11', '3.12', '3.13'], 'foo': ['unsafe']},
])
def test_expression_contract_rejects_changed_sdk_matrix(matrix):
    workflow = _load_workflow(AUTOMATIC_PATH)
    workflow['jobs']['sdk-checks']['strategy']['matrix'] = matrix
    with pytest.raises(AssertionError):
        _assert_safe_expressions(workflow)


def test_workflow_expressions_and_artifacts_remain_safe_and_sanitized() -> None:
    for workflow in (_load_workflow(AUTOMATIC_PATH), _load_workflow(ACCEPTANCE_PATH), _load_workflow(R5_NATIVE_PATH)):
        _assert_safe_expressions(workflow)
        for job in _jobs(workflow).values():
            for step in _steps(job):
                if str(step.get('uses', '')).startswith('actions/upload-artifact@'):
                    assert 'failure()' in str(step.get('if', '')) or 'receipt' in str(step.get('name', '')).lower()
                    path = str(step.get('with', {}).get('path', ''))
                    assert path
                    assert not re.search(r'(?i)(raw.*\.xml|\.env|profile|registry)', path)


def test_real_evidence_has_explicit_roots_always_uploads_and_sha_binding():
    for path, names in ((AUTOMATIC_PATH, ('backend-gates', 'browser-protection', 'frontend-checks')),
                        (ACCEPTANCE_PATH, ('live-capa', 'scanner'))):
        jobs = _jobs(_load_workflow(path))
        for name in names:
            job = jobs[name]
            env = job.get('env', {})
            assert env.get('OPENQMS_TEST_ARTIFACTS') == '${{ github.workspace }}/ci-safe/' + name
            assert env.get('OPENQMS_CI_SHA') == ('${{ github.sha }}' if path == AUTOMATIC_PATH
                                                else '${{ needs.preflight.outputs.frozen_sha }}')
            uploads = [s for s in _steps(job) if str(s.get('uses', '')).startswith('actions/upload-artifact@')]
            assert len(uploads) == 1
            assert uploads[0].get('if') == 'always()'
            assert uploads[0]['with']['if-no-files-found'] == 'error'
            assert '${{ env.OPENQMS_TEST_ARTIFACTS }}' in uploads[0]['with']['path']
            script = '\n'.join(str(s.get('run', '')) for s in _steps(job))
            assert "printf '{\"gate\":\"live-capa\",\"status\":\"PASSED\"}" not in script
            assert "printf '{\"gate\":\"scanner\",\"status\":\"PASSED\"}" not in script
    jobs = _jobs(_load_workflow(ACCEPTANCE_PATH))
    summary = _named_steps(jobs['summary'])
    assert any(str(s.get('uses', '')).startswith('actions/checkout@') for s in summary.values())
    assert 'tests.ci.acceptance_evidence summary' in summary['Require requested gate receipts']['run']
    assert 'FROZEN_SHA' in summary['Require requested gate receipts']['env']
    makefile = (ROOT / 'Makefile').read_text()
    assert 'docker cp "$$project-process:/var/run/openqms/agent-attachment-e2e/receipts/." -' in makefile
    assert makefile.index('export-scanner') < makefile.index('dc down --volumes', makefile.index('agent-attachment-e2e:'))
    assert 'tests.ci.acceptance_evidence cleanup' in makefile
    assert '--name "$$project-process"' in makefile
    assert 'run --rm --no-deps agent-attachment-e2e' not in makefile


def test_pr_pip_caches_cover_manifests_without_replacing_installation():
    jobs = _jobs(_load_workflow(AUTOMATIC_PATH))
    for name in ('backend-gates', 'browser-protection'):
        steps = _named_steps(jobs[name])
        setup = steps['Set up Python']['with']
        assert setup['cache'] == 'pip'
        paths = setup['cache-dependency-path'].splitlines()
        assert paths == ['backend/requirements.txt']
        assert all((ROOT / path).is_file() for path in paths)
        install = steps['Install dependencies' if name == 'backend-gates' else 'Install backend dependencies']['run']
        assert 'python -m pip install --upgrade pip' in install
        assert 'pip install -r requirements.txt' in install
    assert steps['Set up Python']['with']['python-version'] == '3.12'


@pytest.mark.parametrize('event,branch,action,expected', [
    ('pull_request', 'main', 'opened', True),
    ('pull_request', 'main', 'synchronize', True),
    ('pull_request', 'main', 'reopened', True),
    ('pull_request', 'main', 'edited', True),
    ('pull_request', 'main', 'ready_for_review', True),
    ('pull_request', 'main', 'labeled', False),
    ('pull_request', 'develop', 'edited', False),
    ('pull_request', 'main', 'closed', False),
    ('pull_request', 'develop', 'opened', False),
    ('push', 'main', None, True),
    ('push', 'feature/r5-d5-proposals', None, False),
    ('push', 'feature/unopened-pr', None, False),
    ('push', 'integration/agent-main', None, False),
    ('tag', 'v1.0.0', None, False),
])
def test_literal_branch_event_matrix(event, branch, action, expected):
    workflow = _load_workflow(AUTOMATIC_PATH)
    triggers = workflow['on']
    # Literal branches only: no custom glob emulator or production event router.
    assert triggers == {
        'push': {'branches': ['main']},
        'pull_request': {'branches': ['main'], 'types': [
            'opened', 'synchronize', 'reopened', 'edited', 'ready_for_review',
        ]},
    }
    matched = event in triggers and branch in triggers[event]['branches']
    if event == 'pull_request':
        matched = matched and action in triggers['pull_request']['types']
    assert matched is expected


def test_pr_jobs_keep_merge_candidate_checkout_and_failure_semantics():
    workflow = _load_workflow(AUTOMATIC_PATH)
    assert workflow['name'] == 'Test OpenQMS'
    for name, job in _jobs(workflow).items():
        assert 'continue-on-error' not in job
        if name == 'docs-check':
            assert job['if'] == "github.event_name == 'pull_request'"
        elif name == 'module-browser':
            assert job['needs'] == ['backend-route']
            assert job['if'] == "needs.backend-route.outputs.docs_only != 'true'"
        elif name in {'backend-tests', 'backend-gates'}:
            assert 'if' in job
        else:
            assert 'if' not in job
        for step in _steps(job):
            assert 'continue-on-error' not in step
            if str(step.get('uses', '')).startswith('actions/checkout@'):
                assert 'ref' not in step.get('with', {}), 'PR must use the default merge candidate'


def test_r5_native_trial_is_manual_and_separate_from_portable_pr_checks() -> None:
    automatic = _load_workflow(AUTOMATIC_PATH)
    assert set(_jobs(automatic)) == {
        'sdk-checks', 'backend-route', 'backend-gates', 'backend-tests', 'browser-protection', 'frontend-checks',
        'module-browser', 'docs-check', 'oracle-automation-checks',
    }
    workflow = _load_workflow(R5_NATIVE_PATH)
    assert workflow['on'] == {'workflow_dispatch': None}
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'concurrency' not in workflow
    _assert_checkouts_do_not_persist_credentials(workflow)
    preflight = _jobs(workflow)['preflight']
    assert preflight['runs-on'] == 'ubuntu-latest'
    assert preflight['outputs']['frozen_sha'] == '${{ steps.freeze.outputs.frozen_sha }}'
    assert all(not str(step.get('uses', '')).startswith('actions/checkout@') for step in _steps(preflight))
    native = _jobs(workflow)['r5-native']
    assert native['needs'] == ['preflight']
    assert 'if' not in native and 'continue-on-error' not in native
    assert native['runs-on'] == ['self-hosted', 'macOS', 'openqms-r5-sandbox', 'r5-${{ github.run_id }}-${{ github.run_attempt }}']
    checkout = next(step for step in _steps(native) if str(step.get('uses', '')).startswith('actions/checkout@'))
    assert checkout['with']['ref'] == '${{ needs.preflight.outputs.frozen_sha }}'
    _assert_secretless(native)
    run = _named_steps(native)['Run mandatory R5 native API and Chromium acceptance']
    assert run['run'].strip() == 'cd backend\npython3 -B -m tests.ci.r5_native_gate "$RUNNER_TEMP/openqms-r5-native-job.json"'
    upload = _named_steps(native)['Upload native safe receipts']
    assert upload['if'] == 'always()'
    assert upload['with']['if-no-files-found'] == 'error'
    assert upload['with']['path'].strip().splitlines() == [
        '${{ env.OPENQMS_TEST_ARTIFACTS }}/*-receipt.json',
        '${{ env.OPENQMS_TEST_ARTIFACTS }}/*.log',
    ]


@pytest.mark.parametrize(('event', 'ref', 'sha', 'accepted'), [
    ('workflow_dispatch', 'refs/heads/main', 'a' * 40, True),
    ('workflow_dispatch', 'refs/heads/feature', 'a' * 40, False),
    ('pull_request', 'refs/heads/main', 'a' * 40, False),
    ('workflow_dispatch', 'refs/heads/main', 'invalid', False),
])
def test_r5_manual_preflight_rejects_other_refs_events_and_invalid_sha(tmp_path, event, ref, sha, accepted):
    workflow = _load_workflow(R5_NATIVE_PATH)
    freeze = _named_steps(_jobs(workflow)['preflight'])['Verify manual main dispatch and freeze SHA']
    output = tmp_path / 'github-output'
    result = subprocess.run(['bash', '-c', freeze['run']], capture_output=True, text=True, env={
        'PATH': os.defpath, 'GITHUB_EVENT_NAME': event, 'GITHUB_REF': ref,
        'GITHUB_SHA': sha, 'GITHUB_OUTPUT': str(output),
    })
    assert (result.returncode == 0) is accepted
    if accepted:
        assert output.read_text() == f'frozen_sha={sha}\n'
    else:
        assert not output.exists()
