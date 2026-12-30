#!/usr/bin/env python3
"""Trusted, read-only GitHub release eligibility. Artifact bytes are data only."""
import argparse
from datetime import datetime
from http.client import IncompleteRead
import io
import json
import os
from pathlib import PurePosixPath
import re
import socket
import stat
import sys
import time
import urllib.error
import urllib.request
import zipfile


RECEIPT_JOBS = {
    'backend-tests': {('backend', 'api')},
    'frontend-checks': {('frontend', 'tsc'), ('frontend', 'build')},
    'browser-protection': {('backend', 'browser')},
}
REQUIRED_RECEIPTS = set().union(*RECEIPT_JOBS.values())


class PreviewNotRequired(ValueError):
    """An automatically classified PR does not need a preview release."""


class StalePRBase(ValueError):
    """The trusted PR base is no longer the default branch tip."""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate_run(run, repository):
    require(run.get('name') == 'Test OpenQMS' and run.get('path') == '.github/workflows/test.yml', 'unexpected CI workflow')
    require(run.get('status') == 'completed' and run.get('conclusion') == 'success', 'CI unsuccessful')
    require(run.get('repository', {}).get('full_name') == repository and run.get('head_repository', {}).get('full_name') == repository, 'foreign repository')


def validate_preview(run, repository, default, pr, permission):
    require(run.get('event') == 'pull_request' and pr is not None, 'unsupported CI event')
    require(permission in {'write', 'maintain', 'admin'}, 'PR author lacks write permission')
    require(pr.get('state') == 'open', 'PR not deployable')
    require(pr['head']['repo']['full_name'] == repository and pr['base']['repo']['full_name'] == repository, 'fork PR')
    require(pr['base']['ref'] == default, 'nondefault PR target')
    require(pr['head']['sha'] == run['head_sha'], 'stale PR head')
    require(len(run.get('pull_requests', [])) == 1 and run['pull_requests'][0]['number'] == pr['number'], 'ambiguous PR run')


def resolve(run, repository, default, pr, permission, current_sha):
    validate_run(run, repository)
    require(re.fullmatch('[0-9a-f]{40}', current_sha or ''), 'invalid current SHA')
    if run.get('event') == 'push':
        require(run.get('head_branch') == default and run.get('head_sha') == current_sha, 'stale/nondefault push')
        return dict(kind='production', sha=current_sha, pr=0, run_id=run['id'])
    validate_preview(run, repository, default, pr, permission)
    require(pr['merge_commit_sha'] == current_sha, 'stale merge ref')
    return dict(kind='preview', sha=current_sha, pr=pr['number'], run_id=run['id'])


def validate_receipts(receipts, sha):
    found = set()
    for r in receipts:
        key = ('frontend', r.get('check')) if r.get('kind') == 'frontend-command' else ('backend', r.get('layer'))
        label = '/'.join(key) if key in REQUIRED_RECEIPTS else 'unknown'
        frozen_sha = r.get('frozen_sha')
        if frozen_sha != sha:
            if not isinstance(frozen_sha, str) or not re.fullmatch('[0-9a-f]{40}', frozen_sha):
                frozen_sha = '(invalid or missing)'
            raise ValueError(f'{label} receipt SHA mismatch: expected {sha}, got {frozen_sha}')
        require(r.get('status') == 'PASSED', f'{label} receipt status is not PASSED')
        require(r.get('exit_code') == 0, f'{label} receipt exit code is not zero')
        require(isinstance(r.get('command'), list) and r['command'], 'receipt missing actual command')
        require(key not in found, 'duplicate receipt')
        found.add(key)
        if key[0] == 'backend':
            counts = r
            outcomes = ('passed', 'failed', 'errors', 'skipped', 'xfailed', 'xpassed')
            require(all(type(counts.get(k)) is int and counts[k] >= 0 for k in ('selected', *outcomes)), 'invalid test counts')
            require(counts['selected'] > 0 and counts['passed'] > 0, 'empty test receipt')
            require(sum(counts[k] for k in outcomes) == counts['selected'], 'test counts do not conserve selected tests')
            require(all(counts[k] == 0 for k in ('failed', 'errors', 'xfailed', 'xpassed')), 'nonpassing test counts')
            # The standard API layer permits ordinary optional-dependency skips.
            # Explicit browser acceptance remains strict; skipped never means passed.
            if key != ('backend', 'api'):
                require(counts['skipped'] == 0, 'explicit gate has skipped tests')
    require(REQUIRED_RECEIPTS <= found, 'required receipts missing')


def retry_delay(error, backoff):
    if isinstance(error, urllib.error.HTTPError):
        if error.code not in {408, 429, 500, 502, 503, 504}:
            return None
        retry_after = (error.headers or {}).get('Retry-After')
        if retry_after is not None:
            # Never retry earlier than requested or hold the release lock indefinitely.
            if not re.fullmatch(r'[0-9]{1,2}', retry_after) or int(retry_after) > 60:
                return None
            return max(backoff, int(retry_after))
        return None if error.code == 429 else backoff

    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead)):
        return backoff
    if isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN:
        return backoff
    return None


class GitHub:
    def __init__(self, repository):
        require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository), 'invalid repository')
        self.base = 'https://api.github.com/repos/' + repository

    def get(self, path, raw=False):
        for backoff in (2, 4, None):
            try:
                return self._get_once(path, raw)
            except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
                if backoff is None:
                    raise
                delay = retry_delay(error, backoff)
                if delay is None:
                    raise
                if isinstance(error, urllib.error.HTTPError):
                    reason = f'HTTP {error.code}'
                    error.close()
                else:
                    reason = type(error).__name__
                print(f'GitHub GET failed ({reason}), retrying in {delay}s', file=sys.stderr, flush=True)
                time.sleep(delay)

    def _get_once(self, path, raw):
        # No caller-controlled origins; credentials never forwarded to redirect hosts.
        request = urllib.request.Request(self.base + path, headers={'Authorization':'Bearer '+os.environ['GH_TOKEN'], 'Accept':'application/vnd.github+json', 'X-GitHub-Api-Version':'2022-11-28'})
        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                result = super().redirect_request(req, fp, code, msg, headers, newurl)
                if result is not None:
                    result.remove_header('Authorization')
                return result
        with urllib.request.build_opener(Redirect()).open(request, timeout=30) as response:
            data=response.read(32*1024*1024+1)
        require(len(data)<=32*1024*1024, 'API payload too large')
        return data if raw else json.loads(data)


def job_evidence(run, job, artifacts):
    name = job['name'] + '-evidence'

    def timestamp(value):
        try:
            return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
        except (TypeError, ValueError):
            raise ValueError(f'{name}: missing or invalid execution timestamp') from None

    # Artifact listings span all attempts. Inherited jobs keep their execution
    # times even when GitHub gives them a new ID in the current attempt.
    attempt_start = timestamp(run.get('run_started_at'))
    start = timestamp(job.get('started_at'))
    end = timestamp(job.get('completed_at'))
    require(start <= end, f'{name}: invalid job execution window')
    matches = []
    for artifact in artifacts:
        if artifact.get('name') != name:
            continue
        origin = artifact.get('workflow_run')
        require(isinstance(origin, dict) and origin.get('id') == run['id']
                and origin.get('head_sha') == run['head_sha'],
                f'{name}: workflow run mismatch')
        created = timestamp(artifact.get('created_at'))
        if run['run_attempt'] > 1 and created < min(attempt_start, start):
            continue
        require(start <= created <= end, f'{name}: outside job execution')
        matches.append(artifact)
    require(len(matches) == 1, f'{name}: expected one artifact for this job, found {len(matches)}')
    require(matches[0].get('expired') is False, f'{name}: expired evidence')
    return matches[0]['id']


def verified_ci(api, run_id, repository):
    """Verify the CI identity and PR head independently of deployability."""
    info=api.get('')
    default=info['default_branch']
    run=api.get(f'/actions/runs/{run_id}')
    validate_run(run, repository)
    pr=None; permission=None
    if run.get('event') == 'pull_request':
        linked=run.get('pull_requests', [])
        if not linked:
            # GitHub can omit this association. Recover only a unique current
            # same-repository PR for this exact head; never infer by branch name.
            candidates=api.get(f'/commits/{run["head_sha"]}/pulls?per_page=100')
            require(len(candidates)<100, 'truncated PR candidates')
            linked=[p for p in candidates if p.get('state')=='open' and p.get('head',{}).get('sha')==run['head_sha'] and p.get('head',{}).get('repo',{}).get('full_name')==repository and p.get('base',{}).get('ref')==default and p.get('base',{}).get('repo',{}).get('full_name')==repository]
            run=dict(run,pull_requests=linked)
        require(len(linked) == 1, 'ambiguous PR run')
        number=linked[0]['number']
        require(type(number) is int and number>0, 'invalid PR number')
        pr=api.get(f'/pulls/{number}')
        login=pr['user']['login']
        require(re.fullmatch(r'[A-Za-z0-9-]+(?:\[bot\])?',login), 'invalid author')
        permission=api.get(f'/collaborators/{login}/permission')['permission']
        validate_preview(run, repository, default, pr, permission)
    return default, run, pr, permission


def verified_candidate(api, run_id, repository):
    default, run, pr, permission = verified_ci(api, run_id, repository)
    if pr is not None:
        number = pr['number']
        base_sha = pr['base']['sha']
        main_sha = api.get(f'/git/ref/heads/{default}')['object']['sha']
        if base_sha != main_sha:
            require(re.fullmatch('[0-9a-f]{40}', base_sha or '')
                    and re.fullmatch('[0-9a-f]{40}', main_sha or ''), 'invalid PR base or default branch SHA')
            raise StalePRBase('stale PR base')
        current=api.get(f'/git/ref/pull/{number}/merge')['object']['sha']
        commit=api.get(f'/git/commits/{current}')
        require([p['sha'] for p in commit['parents']] == [pr['base']['sha'],pr['head']['sha']], 'merge parents changed')
    else:
        require(re.fullmatch('[A-Za-z0-9_./-]+',default) and '..' not in default, 'invalid default branch')
        current=api.get(f'/git/ref/heads/{default}')['object']['sha']
    return resolve(run,repository,default,pr,permission,current), pr, run


def verify(api, run_id, repository):
    plan, pr, run = verified_candidate(api, run_id, repository)
    current = plan['sha']
    if pr is not None:
        import runpy
        from pathlib import Path
        acceptance = runpy.run_path(str(Path(__file__).with_name('pr-preview-acceptance.py')))
        decision = acceptance['classify'](api, pr)
        if not decision.human:
            raise PreviewNotRequired(decision.reason)
        acceptance['validate_plan'](api, pr, merge_sha=current)
    jobs=api.get(f'/actions/runs/{run_id}/attempts/{run["run_attempt"]}/jobs?per_page=100')
    require(jobs['total_count'] == len(jobs['jobs']) <= 100, 'incomplete or oversized job list')
    required_jobs = {}
    for name in (*RECEIPT_JOBS, 'oracle-automation-checks', 'sdk-checks (3.11)', 'sdk-checks (3.12)', 'sdk-checks (3.13)'):
        matches=[j for j in jobs['jobs'] if j['name']==name]
        require(len(matches)==1 and matches[0]['conclusion']=='success', 'missing/failed required job')
        required_jobs[name] = matches[0]
    artifacts=api.get(f'/actions/runs/{run_id}/artifacts?per_page=100')
    require(artifacts['total_count'] == len(artifacts['artifacts']) <= 100, 'incomplete or oversized artifact list')
    receipts=[]
    for name, expected_keys in RECEIPT_JOBS.items():
        artifact_id = job_evidence(run, required_jobs[name], artifacts['artifacts'])
        blob=api.get(f'/actions/artifacts/{artifact_id}/zip',raw=True)
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            require(len(archive.infolist())<=1000,'too many artifact entries')
            require(sum(e.file_size for e in archive.infolist()) <= 32*1024*1024, 'expanded artifact too large')
            artifact_keys=set()
            for entry in archive.infolist():
                require(not entry.flag_bits & 1 and not stat.S_ISLNK(entry.external_attr >> 16), 'encrypted or symlink artifact entry')
                path=PurePosixPath(entry.filename)
                require(not path.is_absolute() and '..' not in path.parts,'unsafe artifact path')
                if entry.filename.endswith('-receipt.json'):
                    require(entry.file_size<=4*1024*1024,'oversized artifact entry')
                    receipt=json.loads(archive.read(entry))
                    key=('frontend',receipt.get('check')) if receipt.get('kind')=='frontend-command' else ('backend',receipt.get('layer'))
                    require(key in expected_keys and key not in artifact_keys, 'receipt artifact provenance mismatch')
                    artifact_keys.add(key)
                    receipts.append(receipt)
            require(artifact_keys==expected_keys, 'artifact required receipts missing')
    validate_receipts(receipts,current)
    return plan


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--run-id',type=int,required=True)
    parser.add_argument('--expected-sha')
    parser.add_argument('--expected-kind', choices=['production','preview'])
    parser.add_argument('--expected-pr',type=int)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check-only', action='store_true')
    mode.add_argument('--report-superseded', action='store_true')
    args=parser.parse_args()
    expected = [('sha', args.expected_sha), ('kind', args.expected_kind), ('pr', args.expected_pr)]
    if args.report_superseded and any(value is not None for _, value in expected):
        parser.error('--report-superseded is only for initial authorization')
    require(args.run_id>0,'invalid run id')
    repository = os.environ['GITHUB_REPOSITORY']
    try:
        plan = verify(GitHub(repository), args.run_id, repository)
    except (StalePRBase, PreviewNotRequired) as error:
        if not args.report_superseded:
            raise
        print(json.dumps(dict(outcome='superseded', reason=str(error))))
        return
    for key,value in expected:
        require(value is None or value==plan[key], 'release authorization changed')
    if not args.check_only:
        print(json.dumps(plan,sort_keys=True))

if __name__=='__main__':
    main()
