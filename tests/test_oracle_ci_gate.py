import importlib.util
import io
import json
import os
import socket
import subprocess
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, call
from urllib.error import HTTPError, URLError
import pytest

spec = importlib.util.spec_from_file_location('gate', Path(__file__).parents[1]/'scripts/oracle-ci-gate.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
SHA='a'*40
HEAD='b'*40
BASE='c'*40
REPO='owner/OpenQMS'


@pytest.fixture
def github_transport(monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'test-token')
    opener = Mock()
    sleep = Mock()
    monkeypatch.setattr(gate.urllib.request, 'build_opener', lambda handler: opener)
    monkeypatch.setattr('time.sleep', sleep)
    return opener.open, sleep


def http_error(code, headers=None):
    return HTTPError('https://example.org/?signature=private', code, 'error', headers or {}, io.BytesIO())


def test_github_retries_503_before_reading_release_metadata(github_transport, capsys):
    request, sleep = github_transport
    request.side_effect = [http_error(503), io.BytesIO(b'{"default_branch":"main"}')]
    assert gate.GitHub(REPO).get('') == {'default_branch': 'main'}
    sleep.assert_called_once_with(2)
    captured = capsys.readouterr()
    assert captured.out == ''
    assert '503' in captured.err and 'private' not in captured.err and 'test-token' not in captured.err


@pytest.mark.parametrize('failure', [
    http_error(408), http_error(500), TimeoutError(), ConnectionResetError(),
    URLError(socket.gaierror(socket.EAI_AGAIN, 'temporary lookup failure')),
])
def test_github_recovers_from_transient_failures(github_transport, failure):
    request, sleep = github_transport
    request.side_effect = [failure, io.BytesIO(b'{}')]
    assert gate.GitHub(REPO).get('') == {}
    sleep.assert_called_once_with(2)


def test_github_restarts_artifact_download_after_interrupted_read(github_transport):
    request, sleep = github_transport
    partial = io.BytesIO()
    partial.read = Mock(side_effect=IncompleteRead(b'partial'))
    request.side_effect = [URLError(TimeoutError()), partial, io.BytesIO(b'complete')]
    assert gate.GitHub(REPO).get('/actions/artifacts/7/zip', raw=True) == b'complete'
    assert partial.closed
    assert sleep.call_args_list == [call(2), call(4)]
    for attempt in request.call_args_list:
        assert attempt.args[0].full_url == f'https://api.github.com/repos/{REPO}/actions/artifacts/7/zip'
        assert attempt.kwargs['timeout'] == 30


def test_github_fails_after_two_retries(github_transport):
    request, sleep = github_transport
    request.side_effect = [http_error(502), http_error(503), http_error(504)]
    with pytest.raises(HTTPError) as error:
        gate.GitHub(REPO).get('')
    assert error.value.code == 504
    assert sleep.call_args_list == [call(2), call(4)]


@pytest.mark.parametrize('code', [429, 503])
def test_github_respects_retry_after(github_transport, code):
    request, sleep = github_transport
    request.side_effect = [http_error(code, {'Retry-After': '12'}), io.BytesIO(b'{}')]
    assert gate.GitHub(REPO).get('') == {}
    sleep.assert_called_once_with(12)


@pytest.mark.parametrize('failure', [
    http_error(401), http_error(403), http_error(404), http_error(429),
    http_error(429, {'Retry-After': 'invalid'}),
    http_error(503, {'Retry-After': '600'}), URLError('certificate verify failed'),
    URLError(socket.gaierror(socket.EAI_NONAME, 'unknown host')),
])
def test_github_does_not_retry_permanent_errors_or_excessive_waits(github_transport, failure):
    request, sleep = github_transport
    request.side_effect = failure
    with pytest.raises(URLError) as error:
        gate.GitHub(REPO).get('')
    assert error.value is failure
    request.assert_called_once()
    sleep.assert_not_called()


def run(event='pull_request'):
    return dict(id=42, workflow_id=39, actor={'login': 'alice'}, run_started_at='2026-12-24T03:58:43Z', name='Test OpenQMS', path='.github/workflows/test.yml', status='completed', conclusion='success', event=event, head_sha=HEAD, head_branch='feature', repository={'full_name':REPO}, head_repository={'full_name':REPO}, pull_requests=[{'number':7}])

def pr():
    return dict(number=7, body='<!-- preview-test-plan:start -->\n### 影响范围\n质量报告列表与只读权限。\n### 验收步骤\n| 检查项 | 操作步骤 | 预期结果 |\n| --- | --- | --- |\n| 列表筛选 | 登录并筛选报告状态 | 只显示对应状态报告 |\n### 权限与回归\n只读用户修改应拒绝，刷新后列表筛选保持。\n<!-- preview-test-plan:end -->', state='open', draft=False, user={'login':'alice'}, head={'sha':HEAD,'repo':{'full_name':REPO}}, base={'sha':BASE,'ref':'main','repo':{'full_name':REPO}}, merge_commit_sha=SHA)

def test_current_trusted_merge():
    assert gate.resolve(run(), REPO, 'main', pr(), 'write', SHA)['sha']==SHA

@pytest.mark.parametrize('change', [dict(conclusion='failure'),dict(status='in_progress'),dict(event='workflow_dispatch'),dict(head_sha='d'*40),dict(head_repository={'full_name':'fork/repo'}),dict(path='other.yml')])
def test_run_rejection(change):
    value=run(); value.update(change)
    with pytest.raises(ValueError): gate.resolve(value,REPO,'main',pr(),'write',SHA)

@pytest.mark.parametrize('change', [dict(state='closed'),dict(merge_commit_sha='d'*40),dict(head={'sha':'d'*40,'repo':{'full_name':REPO}}),dict(base={'sha':BASE,'ref':'elsewhere','repo':{'full_name':REPO}})])
def test_pr_rejection(change):
    value=pr(); value.update(change)
    with pytest.raises(ValueError): gate.resolve(run(),REPO,'main',value,'write',SHA)

@pytest.mark.parametrize('permission',['read','triage','none',''])
def test_untrusted_author(permission):
    with pytest.raises(ValueError): gate.resolve(run(),REPO,'main',pr(),permission,SHA)

def test_main_must_be_current():
    value=run('push'); value.update(head_branch='main',head_sha=SHA,pull_requests=[])
    assert gate.resolve(value,REPO,'main',None,None,SHA)['kind']=='production'
    with pytest.raises(ValueError): gate.resolve(value,REPO,'main',None,None,HEAD)

def test_receipt_missing_and_wrong_sha():
    receipts=[dict(layer='api',frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],selected=1,passed=1,failed=0,errors=0,skipped=0,xfailed=0,xpassed=0)]
    with pytest.raises(ValueError): gate.validate_receipts(receipts,SHA)
    for layer in ['browser']:
        receipts.append(dict(layer=layer,frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],selected=1,passed=1,failed=0,errors=0,skipped=0,xfailed=0,xpassed=0))
    for check in ['tsc','build']:
        receipts.append(dict(kind='frontend-command',check=check,frozen_sha=SHA,status='PASSED',exit_code=0,command=['npm']))
    gate.validate_receipts(receipts,SHA)
    receipts[0]['frozen_sha']=HEAD
    with pytest.raises(ValueError): gate.validate_receipts(receipts,SHA)

def archive(entries):
    import io, json, zipfile
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w') as z:
        for name,value in entries.items():
            z.writestr(name,json.dumps(value))
    return output.getvalue()

class API:
    def __init__(self, *, preview=False):
        ci=run('push'); ci.update(head_branch='main',head_sha=SHA,pull_requests=[],run_attempt=2)
        if preview:
            ci = dict(run(), run_attempt=2)
        origin = dict(id=ci['id'], head_sha=ci['head_sha'])
        def backend(layer):
            return dict(layer=layer,frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],selected=1,passed=1,failed=0,errors=0,skipped=0,xfailed=0,xpassed=0)
        def frontend(check):
            return dict(kind='frontend-command',check=check,frozen_sha=SHA,status='PASSED',exit_code=0,command=['npm'])
        self.data={
            '':{'default_branch':'main'}, '/actions/runs/42':ci,
            '/git/ref/heads/main':{'object':{'sha':SHA}},
            '/actions/runs/42/attempts/2/jobs?per_page=100':dict(total_count=7,jobs=[dict(
                name=n, conclusion='success', started_at='2026-12-24T03:58:48Z',
                completed_at='2026-12-24T04:02:28Z') for n in ['backend-tests','frontend-checks','browser-protection','oracle-automation-checks','sdk-checks (3.11)','sdk-checks (3.12)','sdk-checks (3.13)']]),
            '/actions/runs/42/artifacts?per_page=100':dict(total_count=3,artifacts=[dict(
                id=i, name=n, expired=False, workflow_run=origin,
                created_at='2026-12-24T04:02:25Z') for i,n in enumerate(['backend-tests-evidence','frontend-checks-evidence','browser-protection-evidence'])]),
            '/actions/artifacts/0/zip':archive({'api-receipt.json':backend('api')}),
            '/actions/artifacts/1/zip':archive({f'frontend-{c}-receipt.json':frontend(c) for c in ['tsc','build']}),
            '/actions/artifacts/2/zip':archive({'browser-receipt.json':backend('browser')}),
        }
    def get(self,path,raw=False):return self.data[path]

def test_full_api_verification():
    assert gate.verify(API(),42,REPO)==dict(sha=SHA,kind='production',pr=0,run_id=42)


@pytest.mark.parametrize('job_index', [0, 1, 2], ids=['api', 'frontend', 'browser'])
@pytest.mark.parametrize('old_first', [True, False])
def test_rerun_uses_only_the_effective_execution_and_keeps_inherited_jobs(job_index, old_first):
    api = preview_api()
    jobs = api.data['/actions/runs/42/attempts/2/jobs?per_page=100']['jobs']
    listing = api.data['/actions/runs/42/artifacts?per_page=100']
    artifacts = listing['artifacts']
    for i in range(3):
        if i != job_index:
            # GitHub carries forward the original execution times for jobs it reused.
            jobs[i].update(started_at='2026-12-24T03:30:17Z', completed_at='2026-12-24T03:49:29Z')
            artifacts[i]['created_at'] = '2026-12-24T03:34:35Z'
    prior = dict(artifacts[job_index], id=99, created_at='2026-12-24T03:35:24Z')
    # The old archive is deliberately unavailable. Never download or rank it by ID.
    artifacts.insert(0 if old_first else len(artifacts), prior)
    listing['total_count'] += 1
    assert gate.verify(api, 42, REPO)['sha'] == SHA


@pytest.mark.parametrize('change', [
    dict(created_at='2026-12-24T03:35:24Z'), dict(created_at='2026-12-24T04:02:29Z'),
    dict(created_at=None), dict(created_at='not-a-date'), dict(workflow_run=None),
    dict(workflow_run=dict(id=43, head_sha=SHA)), dict(workflow_run=dict(id=42, head_sha=HEAD)),
])
def test_stale_or_unbound_single_archive_is_not_evidence(change):
    api = API()
    api.data['/actions/runs/42/artifacts?per_page=100']['artifacts'][2].update(change)
    with pytest.raises(ValueError, match='browser-protection'):
        gate.verify(api, 42, REPO)


@pytest.mark.parametrize('case', ['expired', 'duplicate', 'wrong-sha', 'failed', 'missing-time', 'same-attempt'])
def test_rerun_cannot_fall_back_to_old_success(case):
    api = API()
    listing = api.data['/actions/runs/42/artifacts?per_page=100']
    current = listing['artifacts'][2]
    prior = dict(current, id=99, created_at='2026-12-24T03:35:24Z')
    api.data['/actions/artifacts/99/zip'] = api.data['/actions/artifacts/2/zip']
    listing['artifacts'].append(prior)
    listing['total_count'] += 1
    if case == 'expired':
        current['expired'] = True
    elif case == 'duplicate':
        prior['created_at'] = '2026-12-24T04:02:24Z'
    elif case == 'same-attempt':
        prior['created_at'] = '2026-12-24T03:58:44Z'
    elif case == 'missing-time':
        del api.data['/actions/runs/42/attempts/2/jobs?per_page=100']['jobs'][2]['started_at']
    else:
        receipt = dict(layer='browser', frozen_sha=SHA, status='PASSED', exit_code=0, command=['pytest'],
                       selected=1, passed=1, failed=0, errors=0, skipped=0, xfailed=0, xpassed=0)
        receipt.update({'frozen_sha': HEAD} if case == 'wrong-sha' else {'status': 'FAILED'})
        api.data['/actions/artifacts/2/zip'] = archive({'browser-receipt.json': receipt})
    with pytest.raises(ValueError):
        gate.verify(api, 42, REPO)


@pytest.mark.parametrize('listing', ['attempts/2/jobs', 'artifacts'])
def test_incomplete_listing_cannot_establish_unique_evidence(listing):
    api = API()
    api.data[f'/actions/runs/42/{listing}?per_page=100']['total_count'] += 1
    with pytest.raises(ValueError, match='incomplete'):
        gate.verify(api, 42, REPO)


def test_first_attempt_cannot_discard_extra_artifacts():
    api = API()
    api.data['/actions/runs/42']['run_attempt'] = 1
    api.data['/actions/runs/42/attempts/1/jobs?per_page=100'] = api.data.pop(
        '/actions/runs/42/attempts/2/jobs?per_page=100')
    listing = api.data['/actions/runs/42/artifacts?per_page=100']
    assert gate.verify(api, 42, REPO)['sha'] == SHA
    listing['artifacts'].append(dict(listing['artifacts'][2], id=99, created_at='2026-12-24T03:35:24Z'))
    listing['total_count'] += 1
    with pytest.raises(ValueError, match='browser-protection'):
        gate.verify(api, 42, REPO)


def test_transient_failure_does_not_authorize_a_stale_release(github_transport):
    request, sleep = github_transport
    data = API().data
    request.side_effect = [
        io.BytesIO(json.dumps(data['']).encode()),
        io.BytesIO(json.dumps(data['/actions/runs/42']).encode()),
        http_error(503),
        io.BytesIO(json.dumps({'object': {'sha': HEAD}}).encode()),
    ]
    with pytest.raises(ValueError, match='stale/nondefault push'):
        gate.verify(gate.GitHub(REPO), 42, REPO)
    sleep.assert_called_once_with(2)
    assert [attempt.args[0].full_url for attempt in request.call_args_list] == [
        f'https://api.github.com/repos/{REPO}{path}'
        for path in ('', '/actions/runs/42', '/git/ref/heads/main', '/git/ref/heads/main')
    ]


@pytest.mark.parametrize('case',['unsafe_path','duplicate_artifact','expired','failed_job','wrong_attempt','empty_tests','skipped'])
def test_evidence_fail_closed(case):
    api=API()
    if case=='unsafe_path':
        api.data['/actions/artifacts/0/zip']=archive({'../receipt.json':{}})
    elif case=='duplicate_artifact':
        listing = api.data['/actions/runs/42/artifacts?per_page=100']
        listing['artifacts'].append(dict(listing['artifacts'][0], id=4))
        listing['total_count'] += 1
    elif case=='expired':
        api.data['/actions/runs/42/artifacts?per_page=100']['artifacts'][0]['expired']=True
    elif case=='failed_job':
        api.data['/actions/runs/42/attempts/2/jobs?per_page=100']['jobs'][0]['conclusion']='failure'
    elif case=='wrong_attempt':
        api.data['/actions/runs/42']['run_attempt']=3
    else:
        value=dict(layer='api',frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],selected=0 if case=='empty_tests' else 1,failed=0,errors=0,skipped=1 if case=='skipped' else 0,xfailed=0,xpassed=0)
        api.data['/actions/artifacts/0/zip']=archive({'api-receipt.json':value})
    with pytest.raises((ValueError,KeyError)):gate.verify(api,42,REPO)

def test_empty_run_pr_association_recovered_only_if_unique_current():
    api = preview_api()
    api.data['/actions/runs/42']['pull_requests'] = []
    api.data[f'/commits/{HEAD}/pulls?per_page=100'] = [pr()]
    assert gate.verify(api,42,REPO)['pr']==7
    api.data[f'/commits/{HEAD}/pulls?per_page=100']=[pr(),dict(pr(),number=8)]
    with pytest.raises(ValueError):gate.verify(api,42,REPO)


def test_trusted_draft_pr_eligible():
    value=pr();value["draft"]=True
    assert gate.resolve(run(),REPO,"main",value,"write",SHA)["kind"]=="preview"

def test_receipt_artifact_provenance_cannot_swap_jobs():
    api=API()
    api.data['/actions/artifacts/0/zip'],api.data['/actions/artifacts/2/zip']=api.data['/actions/artifacts/2/zip'],api.data['/actions/artifacts/0/zip']
    with pytest.raises(ValueError,match='provenance'):gate.verify(api,42,REPO)

def test_expanded_zip_size_bounded_before_reads():
    import io,zipfile
    api=API();output=io.BytesIO()
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as z:
        for i in range(9):z.writestr(f'{i}.log',b'0'*(4*1024*1024))
    api.data['/actions/artifacts/0/zip']=output.getvalue()
    with pytest.raises(ValueError,match='expanded artifact'):gate.verify(api,42,REPO)


def test_missing_sdk_matrix_member_rejected():
    api=API()
    listing = api.data['/actions/runs/42/attempts/2/jobs?per_page=100']
    listing['jobs'].pop()
    listing['total_count'] -= 1
    with pytest.raises(ValueError,match="required job"):gate.verify(api,42,REPO)


def test_actual_api_receipt_shape_with_optional_dependency_skips():
    api=API()
    receipt=dict(layer='api', frozen_sha=SHA, status='PASSED', exit_code=0,
                 command=['python','-m','tests.ci.pytest_bootstrap'],
                 selected=4977,passed=4973,skipped=4,failed=0,errors=0,xfailed=0,xpassed=0)
    api.data['/actions/artifacts/0/zip']=archive({'api-receipt.json':receipt})
    assert gate.verify(api,42,REPO)['sha']==SHA

@pytest.mark.parametrize('counts',[
    dict(selected=4977,passed=4977,skipped=4),
    dict(selected=4,passed=0,skipped=4),
    dict(selected=3,passed=4,skipped=-1),
    dict(selected=1,passed=True,skipped=0),
])
def test_api_invalid_counts_rejected(counts):
    api=API()
    receipt=dict(layer='api',frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],failed=0,errors=0,xfailed=0,xpassed=0,**counts)
    api.data['/actions/artifacts/0/zip']=archive({'api-receipt.json':receipt})
    with pytest.raises(ValueError):gate.verify(api,42,REPO)

def test_browser_ordinary_skip_stays_blocked():
    api=API()
    receipt=dict(layer='browser',frozen_sha=SHA,status='PASSED',exit_code=0,command=['pytest'],selected=2,passed=1,skipped=1,failed=0,errors=0,xfailed=0,xpassed=0)
    api.data['/actions/artifacts/2/zip']=archive({'browser-receipt.json':receipt})
    with pytest.raises(ValueError):gate.verify(api,42,REPO)


def test_large_authentic_shaped_log_is_accepted_without_reading_it(monkeypatch):
    import io, json, zipfile
    api=API()
    receipt=dict(layer='api',frozen_sha=SHA,status='PASSED',exit_code=0,
                 command=['python','-m','tests.ci.pytest_bootstrap'],
                 selected=5243,passed=5239,skipped=4,failed=0,errors=0,xfailed=0,xpassed=0)
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('api-receipt.json',json.dumps(receipt))
        z.writestr('api.log',b'x'*9575392)
    api.data['/actions/artifacts/0/zip']=output.getvalue()
    actual_read=zipfile.ZipFile.read
    reads=[]
    def receipt_read_only(self, name, *args, **kwargs):
        filename=name.filename if isinstance(name,zipfile.ZipInfo) else name
        assert filename.endswith('-receipt.json'), 'ignored logs must never be decompressed'
        reads.append(filename)
        return actual_read(self,name,*args,**kwargs)
    monkeypatch.setattr(zipfile.ZipFile,'read',receipt_read_only)
    assert gate.verify(api,42,REPO)['sha']==SHA
    assert 'api-receipt.json' in reads


def test_oversized_receipt_rejected_before_reading(monkeypatch):
    import io,zipfile
    api=API();output=io.BytesIO()
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('api-receipt.json',b' '*(4*1024*1024+1))
    api.data['/actions/artifacts/0/zip']=output.getvalue()
    def never_read(*args,**kwargs):raise AssertionError('oversized receipt must not be read')
    monkeypatch.setattr(zipfile.ZipFile,'read',never_read)
    with pytest.raises(ValueError,match='oversized artifact entry'):gate.verify(api,42,REPO)


@pytest.mark.parametrize('unsafe',['path','symlink'])
def test_ignored_log_metadata_still_validated(unsafe):
    import io,stat,zipfile
    api=API();output=io.BytesIO()
    with zipfile.ZipFile(output,'w') as z:
        entry=zipfile.ZipInfo('../api.log' if unsafe=='path' else 'api.log')
        if unsafe=='symlink':entry.external_attr=(stat.S_IFLNK|0o777)<<16
        z.writestr(entry,b'ignored')
    api.data['/actions/artifacts/0/zip']=output.getvalue()
    with pytest.raises(ValueError,match='unsafe artifact path|symlink artifact entry'):gate.verify(api,42,REPO)


def test_missing_preview_plan_blocks_publication():
    api = preview_api()
    api.data['/pulls/7']['body'] = 'No acceptance plan'
    with pytest.raises(ValueError, match='验收计划'):
        gate.verify(api, 42, REPO)


@pytest.mark.parametrize('change', ['none', 'wrong-pr', 'symlink', 'changed-merge', 'missing-merge'])
def test_required_preview_fixture_must_match_head_and_deployed_merge(change):
    api = preview_api()
    candidate = api.data['/pulls/7']
    candidate['body'] = candidate['body'].replace(
        '### 影响范围', '### 影响范围\n<!-- openqms-preview-fixture: required -->',
    )
    entry = {
        'path': 'backend/app/preview_fixtures/pr_7.py', 'type': 'blob',
        'mode': '100644', 'size': 100, 'sha': 'd' * 40,
    }
    head_entry = entry.copy()
    merge_entry = entry.copy()
    if change == 'wrong-pr':
        head_entry['path'] = 'backend/app/preview_fixtures/pr_8.py'
    elif change == 'symlink':
        head_entry['mode'] = '120000'
    elif change == 'changed-merge':
        merge_entry['sha'] = 'e' * 40
    api.data[f'/git/trees/{HEAD}?recursive=1']['tree'].append(head_entry)
    if change != 'missing-merge':
        api.data[f'/git/trees/{SHA}?recursive=1']['tree'].append(merge_entry)
    if change == 'none':
        assert gate.verify(api, 42, REPO)['sha'] == SHA
    else:
        with pytest.raises(ValueError, match='专项种子'):
            gate.verify(api, 42, REPO)



def producer_entries():
    paths = [
        '.github/workflows/test.yml', 'Makefile', 'scripts/module_gates.py',
        'scripts/ci/backend_gate.py', 'scripts/ci/backend_route.py', 'scripts/backend-auto-acceptance.json',
        'backend/tests/e2e/capa_outcome_runner.py', 'backend/tests/ci/acceptance_evidence.py',
        'backend/tests/ci/gate_results.py', 'backend/tests/ci/backend_groups.py',
        'backend/tests/conftest.py', 'frontend/package.json', 'frontend/package-lock.json',
        'backend/requirements.txt',
    ]
    return [dict(path=path, type='blob', mode='100644', sha=f'{i+1:040x}') for i, path in enumerate(paths)]


def preview_api():
    api = API(preview=True)
    api.data.update({
        '/pulls/7': pr(),
        '/git/ref/heads/main': {'object': {'sha': BASE}},
        '/collaborators/alice/permission': {'permission': 'admin'},
        '/actions/workflows/test.yml': dict(id=39, path='.github/workflows/test.yml'),
        **{f'/git/trees/{ref}?recursive=1': dict(truncated=False, tree=producer_entries())
           for ref in (BASE, HEAD, SHA)},
        '/git/ref/pull/7/merge': {'object': {'sha': SHA}},
        f'/git/commits/{SHA}': {'parents': [{'sha': BASE}, {'sha': HEAD}]},
    })
    return api


def invoke_gate(monkeypatch, api, *flags):
    monkeypatch.setenv('GITHUB_REPOSITORY', REPO)
    monkeypatch.setattr(gate, 'GitHub', lambda repository: api)
    monkeypatch.setattr('sys.argv', ['oracle-ci-gate.py', '--run-id', '42', *flags])
    gate.main()


def test_authorize_reports_superseded_pr_without_release_plan(monkeypatch, capsys):
    api = preview_api()
    api.data['/git/ref/heads/main']['object']['sha'] = 'd' * 40
    del api.data['/git/ref/pull/7/merge']
    del api.data['/actions/runs/42/artifacts?per_page=100']
    invoke_gate(monkeypatch, api, '--report-superseded')
    assert json.loads(capsys.readouterr().out) == {
        'outcome': 'superseded', 'reason': 'stale PR base',
    }


@pytest.mark.parametrize(('path', 'key', 'value', 'message'), [
    ('/actions/runs/42', 'path', 'other.yml', 'unexpected CI workflow'),
    ('/collaborators/alice/permission', 'permission', 'read', 'lacks write permission'),
    ('/pulls/7', 'state', 'closed', 'PR not deployable'),
])
def test_invalid_candidate_with_older_base_still_fails(monkeypatch, capsys, path, key, value, message):
    api = preview_api()
    api.data['/git/ref/heads/main']['object']['sha'] = 'd' * 40
    api.data[path][key] = value
    with pytest.raises(ValueError, match=message):
        invoke_gate(monkeypatch, api, '--report-superseded')
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('event', ['pull_request', 'push'])
def test_authorized_commit_that_ages_out_fails_deploy_recheck(monkeypatch, capsys, event):
    api = preview_api() if event == 'pull_request' else API()
    invoke_gate(monkeypatch, api)
    plan = json.loads(capsys.readouterr().out)
    assert plan['sha'] == SHA

    api.data['/git/ref/heads/main']['object']['sha'] = 'd' * 40
    message = 'stale PR base' if event == 'pull_request' else 'stale/nondefault push'
    with pytest.raises(ValueError, match=message):
        invoke_gate(
            monkeypatch, api, '--check-only', '--expected-sha', plan['sha'],
            '--expected-kind', plan['kind'], '--expected-pr', str(plan['pr']),
        )
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize(('changes', 'message'), [
    ({'frozen_sha': HEAD}, f'backend/api receipt SHA mismatch: expected {SHA}, got {HEAD}'),
    ({'frozen_sha': 'bad\\n::error::receipt'}, 'backend/api receipt SHA mismatch:.*invalid or missing'),
    ({'status': 'FAILED'}, 'backend/api receipt status is not PASSED'),
    ({'exit_code': 1}, 'backend/api receipt exit code is not zero'),
])
def test_current_preview_with_invalid_receipt_still_fails(monkeypatch, capsys, changes, message):
    api = preview_api()
    receipt = dict(layer='api', frozen_sha=SHA, status='PASSED', exit_code=0,
                   command=['pytest'], selected=1, passed=1, failed=0,
                   errors=0, skipped=0, xfailed=0, xpassed=0)
    receipt.update(changes)
    api.data['/actions/artifacts/0/zip'] = archive({'api-receipt.json': receipt})

    with pytest.raises(ValueError, match=message):
        invoke_gate(monkeypatch, api, '--report-superseded')
    assert capsys.readouterr().out == ''



@pytest.mark.parametrize('plan', [
    {'outcome': 'superseded', 'reason': 'stale PR base'},
    {'sha': SHA, 'kind': 'preview', 'pr': 7, 'run_id': 42},
    {'sha': SHA, 'kind': 'production', 'pr': 0, 'run_id': 42},
    None,
], ids=['superseded', 'preview', 'production', 'error'])
def test_authorize_workflow_step_outputs_only_release_plans(tmp_path, plan):
    from yaml import safe_load

    workflow = Path(__file__).parents[1] / '.github/workflows/oracle-deploy.yml'
    jobs = safe_load(workflow.read_text())['jobs']
    authorize = next(step for step in jobs['authorize']['steps'] if step.get('id') == 'plan')
    fake_gate = tmp_path / 'trusted/scripts/oracle-ci-gate.py'
    fake_gate.parent.mkdir(parents=True)
    fake_gate.write_text(
        "import os, sys\n"
        "assert sys.argv[1:] == ['--run-id', '42', '--report-superseded']\n"
        "if os.environ['FAKE_PLAN'] == 'null':\n"
        "    raise SystemExit(1)\n"
        "print(os.environ['FAKE_PLAN'])\n"
    )
    output = tmp_path / 'output'
    summary = tmp_path / 'summary'
    result = subprocess.run(
        ['bash', '-e', '-c', authorize['run']],
        cwd=tmp_path, capture_output=True, text=True,
        env=dict(os.environ, RUN_ID='42', GITHUB_OUTPUT=str(output),
                 GITHUB_STEP_SUMMARY=str(summary), FAKE_PLAN=json.dumps(plan)),
    )

    if plan is None:
        assert result.returncode == 1
        assert not output.exists() and not summary.exists()
    elif plan.get('outcome') == 'superseded':
        assert result.returncode == 0, result.stderr
        assert not output.exists()
        assert 'CI run 42: superseded (stale PR base)' in summary.read_text()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text().splitlines() == [f'{key}={plan[key]}' for key in ('sha', 'kind', 'pr')]
        assert not summary.exists()


def test_auto_classification_skips_publication_and_blocks_deploy_recheck(monkeypatch, capsys):
    api = preview_api()
    api.data['/pulls/7'].update(changed_files=1, body='')
    api.data[f'/compare/{BASE}...{HEAD}?per_page=1'] = dict(files=[dict(filename='docs/guide.md', status='added')])
    invoke_gate(monkeypatch, api, '--report-superseded')
    result = json.loads(capsys.readouterr().out)
    assert result == dict(outcome='superseded', reason='仅涉及文档')
    with pytest.raises(gate.PreviewNotRequired):
        invoke_gate(monkeypatch, api, '--check-only')


@pytest.mark.parametrize('ref', [HEAD, SHA])
@pytest.mark.parametrize('entry', producer_entries(), ids=lambda item: item['path'])
def test_green_receipts_cannot_authorize_a_changed_ci_producer(ref, entry):
    api = preview_api()
    tree = api.data[f'/git/trees/{ref}?recursive=1']['tree']
    tree[tree.index(entry)]['sha'] = 'f' * 40
    api.get = Mock(wraps=api.get)
    with pytest.raises(ValueError, match='CI producer'):
        gate.verify(api, 42, REPO)
    assert not any('artifacts' in c.args[0] for c in api.get.call_args_list)


@pytest.mark.parametrize('change', ['truncated', 'absent', 'missing', 'symlink', 'mode', 'added', 'workflow', 'run'])
def test_producer_proof_fails_closed(change):
    api = preview_api()
    tree = api.data[f'/git/trees/{SHA}?recursive=1']
    if change == 'truncated':
        tree['truncated'] = True
    elif change == 'absent':
        for ref in (BASE, HEAD, SHA):
            api.data[f'/git/trees/{ref}?recursive=1']['tree'].pop(0)
    elif change == 'missing':
        tree['tree'].pop()
    elif change in ('symlink', 'mode'):
        tree['tree'][0]['mode'] = '120000' if change == 'symlink' else '100755'
    elif change == 'added':
        tree['tree'].append(dict(tree['tree'][0], path='scripts/ci/sitecustomize.py'))
    elif change == 'workflow':
        api.data['/actions/runs/42']['workflow_id'] = 40
    else:
        api.data['/actions/runs/42']['id'] = 43
    with pytest.raises(ValueError, match='CI producer|CI run'):
        gate.verify(api, 42, REPO)


@pytest.mark.parametrize('case', ['missing', 'stale', 'self', 'writer', 'dismissed', 'rejected', 'truncated', 'approved'])
def test_writer_cannot_self_authorize_preview_with_candidate_code(case):
    api = preview_api()
    api.data['/collaborators/alice/permission'] = dict(permission='write')
    api.data['/actions/runs/42']['triggering_actor'] = dict(login='bob')
    api.data['/collaborators/bob/permission'] = dict(permission='write', role_name='write' if case == 'writer' else 'maintain')
    review = dict(user=dict(login='alice' if case == 'self' else 'bob'),
                  commit_id=BASE if case == 'stale' else HEAD, state='APPROVED')
    reviews = [] if case == 'missing' else [review]
    if case in ('dismissed', 'rejected'):
        reviews.append(dict(review, state='DISMISSED' if case == 'dismissed' else 'CHANGES_REQUESTED'))
    api.data['/pulls/7/reviews?per_page=100'] = reviews * (100 if case == 'truncated' else 1)
    if case == 'approved':
        assert gate.verify(api, 42, REPO)['sha'] == SHA
    else:
        with pytest.raises(ValueError, match='review'):
            gate.verify(api, 42, REPO)


def test_writer_push_to_maintainer_pr_requires_review_even_after_trusted_rerun():
    api = preview_api()
    api.data['/actions/runs/42'].update(actor=dict(login='bob'), triggering_actor=dict(login='alice'))
    api.data['/collaborators/bob/permission'] = dict(permission='write')
    api.data['/pulls/7/reviews?per_page=100'] = [
        dict(user=dict(login='alice'), commit_id=HEAD, state='APPROVED'),
    ]
    with pytest.raises(ValueError, match='review'):
        gate.verify(api, 42, REPO)
