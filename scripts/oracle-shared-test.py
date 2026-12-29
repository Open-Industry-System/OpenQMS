#!/usr/bin/env python3
"""Reconcile Oracle's shared test slot using the trusted default branch."""
import argparse
import base64
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
r6_event = runpy.run_path(str(ROOT / 'deploy/r6-preview/sync.py'))['r6_event']
GATE = runpy.run_path(str(ROOT / 'scripts/oracle-ci-gate.py'))
ACCEPTANCE = runpy.run_path(str(ROOT / 'scripts/pr-preview-acceptance.py'))
RELEASE = runpy.run_path(str(ROOT / 'scripts/deploy-oracle-release.py'))
ORACLE_TEST_URL = ACCEPTANCE['SHARED_TEST_URL']
MAC_TEST_URL = ACCEPTANCE['MAC_SHARED_TEST_URL']


def eligible_releases(api, gate_api, *, only_pr=None):
    default = api.get('')['default_branch']
    eligible = []
    rows = api.pages(f'/pulls?state=open&base={default}')
    for row in rows:
        if only_pr is not None and row['number'] != only_pr:
            continue
        pr = api.get(f'/pulls/{row["number"]}')
        head = pr['head']['sha']
        if pr['state'] != 'open' or pr['head']['repo']['full_name'] != api.repo:
            continue
        if not re.fullmatch('[0-9a-f]{40}', head):
            raise ValueError('invalid head SHA')
        runs = api.get(
            '/actions/workflows/test.yml/runs?event=pull_request'
            f'&head_sha={head}&status=success&per_page=20'
        )['workflow_runs']
        for run in runs:
            try:
                authorized = GATE['verify'](gate_api, run['id'], api.repo)
                plan = ACCEPTANCE['test_plan'](pr.get('body'))
            except GATE['PreviewNotRequired']:
                break
            except ValueError as error:
                print(f'PR #{pr["number"]} is not eligible from CI {run["id"]}: {error}')
                continue
            if authorized['kind'] != 'preview' or authorized['pr'] != pr['number']:
                continue
            if authorized['sha'] != pr['merge_commit_sha']:
                raise ValueError('merge changed while reading eligibility')
            eligible.append((
                dict(pr=pr['number'], head=head, merge=authorized['sha'], plan=plan),
                run['id'], pr,
            ))
            break
    return sorted(eligible, key=lambda row: row[0]['pr'])


def authorize_comment(api, event):
    """Verify one immutable PR comment snapshot using only live GitHub reads."""
    issue = event.get('issue') or {}
    original = event.get('comment') or {}
    author = original.get('user') or {}
    sender = event.get('sender') or {}
    comment_id, pr = original.get('id'), issue.get('number')
    login = author.get('login') or ''
    if (event.get('action') not in ('created', 'edited') or not issue.get('pull_request')
            or type(comment_id) is not int or not 0 < comment_id < 2**63
            or type(pr) is not int or not 0 < pr < 10**9
            or author.get('type') != 'User' or not re.fullmatch(r'[A-Za-z0-9-]+', login)
            or type(author.get('id')) is not int or author['id'] <= 0
            or sender.get('id') != author['id'] or sender.get('login') != login
            or sender.get('type') != 'User'):
        raise ValueError('invalid PR comment identity')

    body = original.get('body') or ''
    switch = body.strip() == '/test-switch'
    if switch:
        if event['action'] != 'created':
            raise ValueError('test switch requires a new comment')
    else:
        lines = body.splitlines()
        if any(line.strip() == '/test-switch' for line in lines):
            raise ValueError('test switch must be the only command')
        commands = ACCEPTANCE['confirmation_commands'](lines)
        if len(commands) != 1 or not re.fullmatch(
                r'/preview-accept [0-9a-f]{40} [1-9][0-9]* [0-9a-f]{64} [0-9a-f]{32}', next(iter(commands))):
            raise ValueError('invalid shared preview confirmation command')

    comment = api.get(f'/issues/comments/{comment_id}')
    live_author = comment.get('user') or {}
    if (comment.get('issue_url') != f'https://api.github.com/repos/{api.repo}/issues/{pr}'
            or any(not original.get(k) or comment.get(k) != original[k]
                   for k in ('id', 'body', 'created_at', 'updated_at'))
            or any(live_author.get(k) != author[k] for k in ('id', 'login', 'type'))):
        raise ValueError('PR comment changed or does not match its event')
    permission = api.get(f'/collaborators/{login}/permission')['permission']
    if permission not in ({'maintain', 'admin'} if switch else {'write', 'maintain', 'admin'}):
        raise ValueError('insufficient repository permission for PR command')
    return pr, comment_id, switch


def comment_event():
    if os.environ.get('GITHUB_EVENT_NAME') != 'issue_comment':
        raise ValueError('expected an issue_comment event')
    return json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())


def queue_call(payload):
    context = dict(os.environ, PREVIEW_PR='1', RELEASE_KIND='preview', RELEASE_SHA='0' * 40,
                   ORACLE_REVALIDATE_CMD='true')
    context = RELEASE['validate'](context)
    args = RELEASE['ssh_args'](context) + [context['ORACLE_SSH_TARGET'], 'preview queue']
    result = subprocess.run(args, input=json.dumps(payload).encode(),
                            capture_output=True, timeout=930 if payload['action'] == 'prepare-d4' else 300)
    if result.returncode:
        raise RuntimeError(f'Oracle shared test queue {payload["action"]} rejected')
    if len(result.stdout) > 4096:
        raise ValueError('invalid Oracle queue response size')
    reply = json.loads(result.stdout)
    if payload['action'] in {'status', 'ready', 'released'}:
        if not isinstance(reply, dict):
            raise ValueError('invalid Oracle queue response')
        # Keep operational signals out of receipts and never echo SSH output.
        free = reply.pop('low_disk_mib', None)
        if type(free) is int and free >= 0:
            print(f'::warning::共享测试机磁盘可用空间仅剩 {free} MiB，请核对预览存储和构建缓存。')
        if reply.pop('disk_check_failed', False) is True:
            print('::warning::共享测试机磁盘检查失败，请在宿主核对可用空间。')
        if reply.pop('cache_prune_failed', False) is True:
            print('::warning::共享测试机构建缓存回收失败，请检查 openqms-preview-builder。')
    return reply


def deploy(slot, run_id):
    revalidate = shlex.join([
        'python3', str(ROOT / 'scripts/oracle-ci-gate.py'),
        '--run-id', str(run_id), '--expected-sha', slot['merge'],
        '--expected-kind', 'preview', '--expected-pr', str(slot['pr']), '--check-only',
    ])
    env = dict(os.environ, RELEASE_KIND='preview', RELEASE_SHA=slot['merge'],
               PREVIEW_PR=str(slot['pr']), ORACLE_SHARED_TEST_LEASE=slot['lease'],
               ORACLE_REVALIDATE_CMD=revalidate)
    # GitHub's Git HTTPS endpoint uses the same Basic token authentication
    # as the legacy release workflow. Scope the header to GitHub and keep the
    # encoded credential out of the command line and deployment subprocess.
    credential = base64.b64encode(('x-access-token:' + os.environ['GH_TOKEN']).encode()).decode('ascii')
    git_env = dict(
        env, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',
        GIT_CONFIG_VALUE_0='AUTHORIZATION: basic ' + credential, GIT_TERMINAL_PROMPT='0',
    )
    subprocess.run(['git', 'fetch', '--no-tags', 'origin', slot['merge']],
                   env=git_env, cwd=ROOT, check=True)
    subprocess.run(['bash', 'scripts/deploy-oracle-release.sh'],
                   env=env, cwd=ROOT, check=True)


def shared_origin():
    if os.environ.get('ORACLE_PREVIEW_SSH_TRANSPORT') == 'cloudflare':
        return MAC_TEST_URL
    return ORACLE_TEST_URL


def public_health(slot):
    health_url = shared_origin() + '/api/health'
    request = urllib.request.Request(
        health_url, headers={'User-Agent': 'OpenQMS-Preview-Health/1.0'},
    )
    until = time.monotonic() + 90
    while True:
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if (response.url != health_url
                        or response.headers.get('X-OpenQMS-Test-PR') != str(slot['pr'])
                        or response.headers.get('X-OpenQMS-Test-Version') != slot['merge']
                        or not isinstance(body := json.loads(response.read(4096)), dict)
                        or body.get('status') != 'ok'):
                    raise RuntimeError('fixed test URL health verification failed')
                return
        except (urllib.error.URLError, TimeoutError) as error:
            # Caddy activates the route before its first certificate is issued.
            if isinstance(error, urllib.error.HTTPError) and error.code not in {502, 503, 504}:
                raise
            if time.monotonic() >= until:
                raise
            time.sleep(3)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def published_endpoint(url, slot, *, html=False, require_lease=False, r6_report=False):
    request = urllib.request.Request(url, method='GET', headers={'User-Agent': 'OpenQMS-Preview-Health/1.0'})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=15) as response:
            return (response.url == url and response.status == 200
                    and response.headers.get('X-OpenQMS-Test-PR') == str(slot['pr'])
                    and response.headers.get('X-OpenQMS-Test-Version') == slot['merge']
                    and (not html or response.headers.get_content_type() == 'text/html')
                    and (not r6_report or response.headers.get('X-OpenQMS-R6-Lease') == slot['lease'])
                    and (not require_lease or response.headers.get('X-OpenQMS-Test-Lease') == slot['lease']))
    except (urllib.error.URLError, TimeoutError):
        return False


def probe_checkpoints(slot, plan, evidence):
    origin = shared_origin()
    available = {
        path for path in set(plan.checkpoints.values())
        if published_endpoint(origin + path, slot, html=True)
    }
    environment = {'checkpoints': sorted(item for item, path in plan.checkpoints.items() if path in available)}
    if ACCEPTANCE['r6_chat_required'](plan):
        complete = ACCEPTANCE['valid_r6_chat_evidence'](evidence)
        if ((complete or ACCEPTANCE['valid_r6_progress'](evidence))
                and evidence['report_id'] == ACCEPTANCE['r6_report_id'](slot['lease'])
                and published_endpoint(f'{origin}/capa/{evidence["report_id"]}', slot, html=True, r6_report=True)):
            environment['r6_chat' if complete else 'r6_progress'] = evidence
    return environment


def require_r6_checks(plan, environment):
    required = {item.id for item in plan.items if item.scenario in ACCEPTANCE['R6_CHAT_SCENARIOS']}
    if (not required.issubset(environment['checkpoints'])
            or not (environment.get('r6_progress') or environment.get('r6_chat'))):
        raise RuntimeError('R6 report or checkpoint failed public verification')


def check_r6_assistant(slot, report_id, installations_sha256):
    check = runpy.run_path(str(ROOT / 'scripts/check-r6-assistant.py'))['check']
    check(shared_origin(), slot, report_id, installations_sha256)


def prepare_environment(host, slot, plan, *, checked=None):
    roles = ACCEPTANCE['d4_roles'](plan)
    if not roles and not plan.checkpoints:
        return None

    environment = checked
    if environment is None:
        evidence = {}
        if ACCEPTANCE['r6_chat_required'](plan):
            try:
                evidence = host(dict(action='r6-chat-evidence', lease=slot['lease']))
            except (RuntimeError, subprocess.TimeoutExpired):
                pass
        environment = probe_checkpoints(slot, plan, evidence)
    if roles:
        origin = shared_origin()
        try:
            d4 = host(dict(action='prepare-d4', lease=slot['lease'], roles=roles))
        except RuntimeError:
            d4 = dict(state='blocked', reason='controller-unavailable')
        except subprocess.TimeoutExpired:
            d4 = dict(state='blocked', reason='provider-failed')
        if not ACCEPTANCE['valid_d4_preparation'](d4, roles, origin):
            d4 = dict(state='blocked', reason='provider-failed')
        if d4['state'] == 'ready':
            if d4['expires_at'] <= int(time.time()):
                d4 = dict(state='blocked', reason='allocation-expired')
            elif not published_endpoint(d4['url'] + 'healthz', slot, require_lease=True):
                d4 = dict(state='blocked', reason='portal-unavailable')
        environment['d4'] = d4
    return environment


def publication_receipt(api, slot):
    return dict(repository=api.repo, pr=slot['pr'], head=slot['head'],
                sha=slot['merge'], queue_lease=slot['lease'], plan=slot['plan'],
                expires_at=slot['expires_at'], test_roles=slot['test_roles'], url=shared_origin())


def refresh_r6(api, get_eligible, host, check_health, evidence_file, expected):
    """Refresh one existing publication. Never tick, deploy, sign or release the queue."""
    slot = host(dict(action='status'))
    if slot['phase'] != 'testing':
        raise ValueError('R6 test slot is no longer active')
    row = next((row for row in get_eligible(slot['pr'])
                if all(slot.get(key) == value for key, value in row[0].items())), None)
    if not row:
        raise ValueError('R6 release no longer eligible')
    identity, _, pr = row
    plan = ACCEPTANCE['parse_plan'](pr.get('body'))
    if plan.digest != slot['plan'] or not ACCEPTANCE['r6_chat_required'](plan):
        raise ValueError('R6 plan mismatch')
    published = ACCEPTANCE['publication'](api, pr, queue_lease=slot['lease'])
    if not published:
        raise ValueError('R6 refresh requires an existing publication')
    check_health(slot)
    evidence = host(dict(action='r6-chat-evidence', lease=slot['lease']))
    if r6_event(slot, evidence) != expected:
        raise ValueError('R6 evidence changed before refresh')
    checked = probe_checkpoints(slot, plan, evidence)
    if evidence:
        require_r6_checks(plan, checked)
    # An R6 notification must never provision an independent D4 portal.
    prior = published['shared_test']
    environment = checked
    if ACCEPTANCE['d4_roles'](plan):
        environment['d4'] = prior['acceptance_environment']['d4']
    # On a testing slot ready only rechecks the deployment and roles.
    verified = host(dict(action='ready', lease=slot['lease'], eligible=[identity]))
    if verified['phase'] != 'testing' or verified['lease'] != slot['lease']:
        raise ValueError('R6 test slot changed during refresh')
    receipt = publication_receipt(api, verified)
    receipt['acceptance_environment'] = environment
    if prior.get('acceptance_environment') == environment and prior['test_roles'] == verified['test_roles']:
        if not ACCEPTANCE['shared_test_ready_notice'](api, pr, published, plan.digest):
            raise ValueError('R6 refresh notification no longer matches this publication')
    else:
        evidence_file.write_text(json.dumps(receipt))


def reconcile(api, get_eligible, host, deploy_release, check_health, evidence_file, d4_file=None, *, signoff=None):
    eligible = get_eligible()
    versions = [entry[0] for entry in eligible]

    def release(slot):
        host(dict(action='release', lease=slot['lease']))
        ACCEPTANCE['shared_test_released_notice'](api, slot)
        host(dict(action='released', lease=slot['lease']))

    def deployment_failed(slot):
        release(host(dict(action='deploy-failed', lease=slot['lease'])))

    # Prefer a valid human receipt before tick considers switching the lease.
    current = host(dict(action='status'))
    if signoff and (current['phase'] != 'testing' or current['pr'] != signoff[0]):
        return
    if current['phase'] == 'testing':
        row = next((row for row in eligible if row[0]['pr'] == current['pr']), None)
        if row and all(row[0][key] == current[key] for key in row[0]):
            run = ACCEPTANCE['publication'](api, row[2], queue_lease=current['lease'])
            accepted = run and ACCEPTANCE['verified_acceptance'](api, row[2], run, current['plan'])
            if accepted and (not signoff or accepted.get('id') == signoff[1]):
                check_health(current)
                proofs = run.get('d4_evidence')
                request = dict(action='passed', lease=current['lease'], eligible=versions)
                plan = ACCEPTANCE['parse_plan'](row[2].get('body'))
                if ACCEPTANCE['r6_chat_required'](plan):
                    environment = prepare_environment(host, current, plan)
                    if environment == run['shared_test'].get('acceptance_environment') and environment.get('r6_chat'):
                        request.update(action='r6-chat-passed', evidence=environment['r6_chat'], proofs=proofs or {})
                        release(host(request))
                elif proofs:
                    request.update(action='d4-passed', proofs=proofs)
                    release(host(request))
                else:
                    release(host(request))

    # A comment may only settle its own active lease. Queue advancement stays
    # with the scheduler so the acceptance check need not wait for a new build.
    if signoff:
        return
    slot = host(dict(action='tick', eligible=versions))
    if slot['phase'] == 'releasing':
        release(slot)
        slot = host(dict(action='tick', eligible=versions))
    if slot['phase'] == 'idle':
        print('No eligible PR waiting for shared test')
        return

    selected = next((row for row in eligible
                     if all(slot.get(key) == value for key, value in row[0].items())), None)
    if selected is None:
        # A previous runner may have stopped between claiming and deploying.
        # Host refuses to change this lease until any in-flight deploy releases its lock.
        if slot['phase'] != 'deploying':
            raise RuntimeError('shared test lease lost eligibility')
        deployment_failed(slot)
        return

    _, run_id, pr = selected
    plan = ACCEPTANCE['parse_plan'](pr.get('body'))
    if plan.digest != slot['plan']:
        raise ValueError('shared test plan changed after eligibility check')
    r6 = ACCEPTANCE['r6_chat_required'](plan)
    checked = None
    if slot['phase'] == 'deploying':
        ACCEPTANCE['deployment_notice'](api, slot['pr'], slot['merge'], 'started', shared=True)
        try:
            staged = False
            if r6:
                result = host(dict(action='require-r6', lease=slot['lease'], eligible=versions))
                if not isinstance(result, dict) or type(result.get('staged')) is not bool:
                    raise ValueError('invalid R6 deployment intent acknowledgement')
                staged = result['staged']
            if not staged:
                deploy_release(slot, run_id)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            deployment_failed(slot)
            raise RuntimeError('shared test deployment failed; test resources were released') from None
        latest_versions = [entry[0] for entry in get_eligible()]
        if selected[0] not in latest_versions:
            deployment_failed(slot)
            return
        request = dict(lease=slot['lease'], eligible=latest_versions)
        if r6:
            try:
                step = 'report and model authorization'
                stage = host(dict(action='stage-r6', **request))
                if (not isinstance(stage, dict) or not isinstance(stage.get('evidence'), dict)
                        or not re.fullmatch('[a-f0-9]{64}', str(stage.get('installations_sha256')))):
                    raise ValueError('missing R6 installation binding')
                evidence = stage['evidence']
                step = 'public health'
                check_health(slot)
                step = 'public report and checkpoints'
                checked = probe_checkpoints(slot, plan, evidence)
                require_r6_checks(plan, checked)
                step = 'R6 assistant'
                check_r6_assistant(slot, evidence['report_id'], stage['installations_sha256'])
                step = 'final eligibility'
                request['eligible'] = [entry[0] for entry in get_eligible()]
                if selected[0] not in request['eligible']:
                    raise RuntimeError('candidate changed during R6 probes')
                step = 'final host verification'
                slot = host(dict(action='ready', **request))
            except (OSError, RuntimeError, ValueError, http.client.HTTPException, subprocess.SubprocessError):
                deployment_failed(slot)
                raise RuntimeError(f'R6 readiness failed during {step}; test resources were released') from None
        else:
            slot = host(dict(action='ready', **request))

    if slot['phase'] != 'testing':
        raise RuntimeError('unexpected Oracle shared test phase')
    if checked is None:
        check_health(slot)
    published = ACCEPTANCE['publication'](api, pr, queue_lease=slot['lease'])
    prior = published['shared_test'] if published else {}
    environment = prepare_environment(host, slot, plan, checked=checked)
    if published is None and r6 and checked is None:
        # An initial publication must have both checks. Later polls must still
        # invalidate a prior acceptance receipt if it loses its evidence.
        require_r6_checks(plan, environment)
    if published is None or prior.get('acceptance_environment') != environment:
        if 'test_roles' not in slot:
            slot = host(dict(action='ready', lease=slot['lease'], eligible=versions))
        receipt = publication_receipt(api, slot)
        if environment is not None:
            receipt['acceptance_environment'] = environment
        evidence_file.write_text(json.dumps(receipt))
    else:
        d4 = (environment or {}).get('d4')
        if d4_file is not None and d4 and d4['state'] == 'ready' and not published.get('d4_evidence'):
            required = ACCEPTANCE['d4_scenarios'](plan)
            proofs = host(dict(action='d4-evidence', lease=slot['lease']))
            if ACCEPTANCE['valid_d4_evidence'](proofs) and required <= proofs.keys():
                payload = dict(prior, proofs=proofs, deployment_run=published['id'])
                d4_file.write_text(json.dumps(payload))
        ACCEPTANCE['shared_test_ready_notice'](api, pr, published, slot['plan'])
    print(f'PR #{slot["pr"]} occupies the shared test slot')


def review_ci(api, destination):
    """Only a successful current PR CI event may spend preview model quota."""
    if os.environ.get('GITHUB_EVENT_NAME') != 'workflow_run' or os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ValueError('trusted CI event required')
    run_id = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())['workflow_run']['id']
    default, _, pr, _ = GATE['verified_ci'](api, run_id, api.repo)
    if default != 'main' or pr is None or pr.get('draft'):
        return

    def review(key, files):
        try:
            answer = queue_call(dict(action='review-pr', files=files))
            ACCEPTANCE['POLICY']['review_decision'](answer, files)
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.TimeoutExpired):
            # No raw SSH, prompt, model output or provider details in the receipt.
            answer = {}
        receipt = dict(key=key, model=ACCEPTANCE['POLICY']['MODEL'], answer=answer)
        destination.write_text(json.dumps(receipt))
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(f'review_key={key}', file=output)
        return answer

    decision = ACCEPTANCE['classify'](api, pr, reviewer=review, workflow_sha=os.environ['GITHUB_SHA'])
    print(f'PR #{pr["number"]} · {decision.label} · {decision.reason}')
    return decision


def retry_pr_number(value):
    # Actions can serialize a whole workflow input as a zero-fraction decimal.
    # Keep exact integer semantics so a fraction cannot select a different PR.
    match = re.fullmatch(r'(0|[1-9][0-9]{0,8})(?:\.0+)?', value)
    if match is None:
        raise argparse.ArgumentTypeError('expected 0 or a positive PR number of at most nine digits')
    return int(match.group(1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-ci', type=Path)
    parser.add_argument('--check-comment', action='store_true', help='read-only PR command validation')
    parser.add_argument('--list', action='store_true', help='read-only eligibility check')
    parser.add_argument('--retry-pr', type=retry_pr_number, default=0)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--d4-evidence', type=Path)
    args = parser.parse_args()
    api = ACCEPTANCE['API']()
    if args.review_ci:
        return review_ci(api, args.review_ci)
    if args.check_comment:
        authorize_comment(api, comment_event())
        return
    gate = GATE['GitHub'](api.repo)

    def get_eligible():
        return eligible_releases(api, gate)

    if args.list:
        print(json.dumps([dict(**row, ci_run=ci) for row, ci, _ in get_eligible()]))
        return
    if args.receipt is None:
        parser.error('--receipt is required when running the queue')
    if event := os.environ.get('R6_REFRESH'):
        if (os.environ.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or args.retry_pr
                or not re.fullmatch('[0-9a-f]{64}', event)):
            parser.error('invalid R6 refresh')

        def current_release(number):
            return eligible_releases(api, gate, only_pr=number)

        return refresh_r6(api, current_release, queue_call, public_health, args.receipt, event)
    if os.environ.get('GITHUB_EVENT_NAME') == 'issue_comment':
        event = comment_event()
        number, comment_id, switch = authorize_comment(api, event)
        # CI eligibility can take minutes. Re-read the exact comment and live
        # grant after those checks, before the first status or switch request.
        if not switch:
            def signoff_releases():
                rows = eligible_releases(api, gate, only_pr=number)
                authorize_comment(api, event)
                return rows

            return reconcile(api, signoff_releases, queue_call, deploy, public_health,
                             args.receipt, signoff=(number, comment_id))
        releases = [row[0] for row in get_eligible()]
        authorize_comment(api, event)
        target = next((release for release in releases if release['pr'] == number), None)
        if target is None:
            parser.error('test switch requires a current CI-authorized release')
        queue_call(dict(action='switch', comment_id=comment_id, release=target, eligible=releases))
        print(f'Test switch requested for PR #{number}', flush=True)
    if args.retry_pr:
        matching = next((row[0] for row in get_eligible() if row[0]['pr'] == args.retry_pr), None)
        if matching is None:
            parser.error('retry requires a current CI-authorized release')
        queue_call(dict(action='retry', release=matching))
    reconcile(api, get_eligible, queue_call, deploy, public_health, args.receipt, args.d4_evidence)


if __name__ == '__main__':
    main()
