#!/usr/bin/env python3
"""Root-side shared-test control."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import UUID

MODE = Path('/var/lib/openqms-shared-test')
HOST = 'test.preview.openqms.smartindustry.world'
MAC_ORIGIN = 'http://test-openqms.smartindustry.world:8080'
D4_CLEANUP = Path('/usr/local/lib/openqms/d4-acceptance/cleanup.py')
D4_PREPARE = D4_CLEANUP.with_name('prepare_preview.py')
D4_ORACLE_URL = 'https://d4.preview.openqms.smartindustry.world/'
D4_MAC_URL = 'https://d4-test-openqms.smartindustry.world/'
D4_SCENARIOS = {'d4-deliver', 'd4-revoke'}
D4_ROLES = {'field_qe', 'manager'}
D4_BLOCKERS = {
    'provider-unavailable', 'provider-failed', 'role-unavailable',
    'provider-unconfigured', 'runtime-unavailable', 'allocation-failed',
    'portal-unavailable', 'allocation-expired',
}
D4_PREPARE_TIMEOUT = 900
LEASE = re.compile(r'[0-9a-f]{32}')
SHA256 = re.compile(r'[0-9a-f]{64}')
REPOSITORY = 'Open-Industry-System/OpenQMS'
REQUEST_LIMIT = 128 * 1024

ACTION_FIELDS = {
    'status': {'action'},
    'retry': {'action', 'release'},
    'switch': {'action', 'comment_id', 'release', 'eligible'},
    'prepare-d4': {'action', 'lease', 'roles'},
    'd4-evidence': {'action', 'lease'},
    'd4-passed': {'action', 'lease', 'eligible', 'proofs'},
    'r6-chat-evidence': {'action', 'lease'},
    'r6-chat-passed': {'action', 'lease', 'eligible', 'evidence', 'proofs'},
    'tick': {'action', 'eligible'},
    'ready': {'action', 'lease', 'eligible'},
    'passed': {'action', 'lease', 'eligible'},
    'deploy-failed': {'action', 'lease'},
    'release': {'action', 'lease'},
    'released': {'action', 'lease'},
}


def exists(path):
    return path.exists() or path.is_symlink()


def enabled():
    if not exists(MODE):
        return False
    info = MODE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('shared-test mode requires a root-owned 0700 directory')
    return True


def state_database():
    if not enabled():
        raise ValueError('shared-test mode unavailable')
    path = MODE / 'queue.sqlite3'
    if exists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('invalid shared-test state file')
    return path


def current(queue, path):
    if not exists(path):
        return {'phase': 'idle'}
    with queue.transaction() as connection:
        return queue.describe(queue.slot(connection))


def require_deploying(queue_type, pr, merge, lease):
    path = state_database()
    slot = current(queue_type(path), path)
    if (slot['phase'], slot.get('pr'), slot.get('merge'), slot.get('lease')) != (
        'deploying', int(pr), merge, lease,
    ):
        raise ValueError('shared-test deployment is not the current exact release')


def guard_legacy_cleanup(queue_type, pr):
    path = state_database()
    slot = current(queue_type(path), path)
    if slot.get('pr') == int(pr):
        raise ValueError('shared-test resources must be released by their active lease')


def distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate shared-test request field')
    return result


def read_request(source):
    raw = source.read(REQUEST_LIMIT + 1)
    if not raw or len(raw) > REQUEST_LIMIT:
        raise ValueError('invalid shared-test request size')
    request = json.loads(raw, object_pairs_hook=distinct_fields)
    if not isinstance(request, dict):
        raise ValueError('shared-test request must be an object')
    action = request.get('action')
    if not isinstance(action, str) or action not in ACTION_FIELDS or set(request) != ACTION_FIELDS[action]:
        raise ValueError('invalid shared-test action fields')
    if 'lease' in request and (not isinstance(request['lease'], str) or not LEASE.fullmatch(request['lease'])):
        raise ValueError('invalid shared-test lease')
    if action == 'prepare-d4':
        roles = request['roles']
        if (not isinstance(roles, dict) or not roles or not roles.keys() <= D4_SCENARIOS
                or any(not isinstance(role, str) or role not in D4_ROLES for role in roles.values())):
            raise ValueError('invalid D4 acceptance roles')
    return request


def route(slot, *, mac=False):
    pr, merge = slot['pr'], slot['merge']
    return (
        f'{MAC_ORIGIN if mac else HOST} {{\n'
        f'\treverse_proxy openqms-pr-{pr}-web:8080 {{\n'
        f'\t\theader_down X-OpenQMS-Test-PR "{pr}"\n'
        f'\t\theader_down X-OpenQMS-Test-Version "{merge}"\n'
        '\t}\n'
        '}\n'
    )


def owned_route(path, slot, action, *, mac=False):
    # Also inspect symlinks with missing targets. Never overwrite an unmanaged
    # route or remove something installed outside the shared scheduler.
    if path.is_symlink():
        raise ValueError('shared-test route cannot be a symlink')
    if exists(path) and (slot['phase'] == 'idle' or path.read_text() != route(slot, mac=mac)):
        raise ValueError(f'unrelated shared-test route during {action}')


def require_clean_start(preview):
    helper = preview.helper
    if (helper.active_prs() or any(preview.BASE.glob('pr-*/preview.env'))
            or any(helper.ROUTES.glob('pr-*.caddy'))):
        raise ValueError('existing preview stacks must be drained before claiming the shared test slot')


def verify_rollout(preview, slot):
    pr = str(slot['pr'])
    metadata_path = preview.BASE / ('pr-' + pr) / 'current-release.json'
    metadata = json.loads(preview.prod.regular(metadata_path).read_text())
    if metadata.get('sha') != slot['merge'] or metadata.get('shared_lease') != slot['lease']:
        raise ValueError('completed deployment does not match shared-test version and lease')
    release = preview.PreviewRelease(
        pr, metadata['sha'], metadata['manifest'], metadata['controller'],
        shared_lease=slot['lease'],
    )
    release.verify()
    release.assert_images(metadata['images'])
    release.assert_application_running(metadata['images'])
    return release


def private_file(path):
    for parent in reversed(path.relative_to(MODE).parents):
        if parent == Path('.'):
            continue
        parent = MODE / parent
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('invalid evidence directory')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError('invalid evidence file')
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError('invalid evidence size')
    return raw


R6_CHAT_QUERY = r"""
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SELECT schema_name AS schema FROM public.tenants
WHERE slug = :'slug' AND status = 'active' AND schema_name = :'expected_schema'
\gset
SET LOCAL search_path TO :"schema", pg_catalog;
WITH successful_model_calls AS (
    SELECT model.deployment_id, attempt.changed_fields->>'task_id' AS task_id,
           attempt.changed_fields->>'run_id' AS run_id,
           attempt.log_id AS attempt_id, delivered.log_id AS delivered_id
    FROM audit_logs attempt
    JOIN audit_logs delivered ON delivered.correlation_id = attempt.log_id
    JOIN agent_model_deployments model ON model.deployment_id = attempt.record_id
    WHERE attempt.table_name = 'agent_model_deployments' AND attempt.action = 'MODEL_EGRESS_ATTEMPT'
        AND delivered.table_name = attempt.table_name AND delivered.action = 'MODEL_EGRESS_COMPLETED'
        AND delivered.record_id = model.deployment_id AND delivered.operated_by = attempt.operated_by
        AND delivered.changed_fields->>'task_id' = attempt.changed_fields->>'task_id'
        AND delivered.changed_fields->>'run_id' = attempt.changed_fields->>'run_id'
        AND delivered.operated_at >= attempt.operated_at
        AND model.kind = 'cloud' AND model.provider = 'openai'
        AND model.api_protocol = 'responses' AND model.model = 'gpt-6.1-terra'
        AND model.base_url = 'http://127.0.0.1:18563/v1'
        AND model.credential_ref = 'r5-env:R5_MODEL_CREDENTIAL_R6_ACCEPTANCE'
)
SELECT json_build_object(
    'd4', json_build_object('attempt_id', d4_call.attempt_id, 'delivered_id', d4_call.delivered_id),
    'd5', json_build_object('attempt_id', d5_call.attempt_id, 'delivered_id', d5_call.delivered_id)
)
    FROM users employee
    JOIN role_definitions employee_role ON employee_role.id = employee.role_id
    JOIN capa_d4_candidates candidate ON candidate.candidate_id = :'d4_output_id'
    JOIN agent_tasks d4_task ON d4_task.task_id = candidate.task_id
    JOIN agent_runs d4_run ON d4_run.run_id = candidate.run_id AND d4_run.task_id = d4_task.task_id
    JOIN agent_task_model_bindings d4_model ON d4_model.task_id = d4_task.task_id
    JOIN agent_d4_command_inputs d4_basis ON d4_basis.command_id = candidate.command_id
    JOIN agent_d4_input_receipts d4_input ON d4_input.receipt_id = d4_basis.receipt_id
    JOIN successful_model_calls d4_call ON d4_call.deployment_id = d4_model.deployment_id
        AND d4_call.task_id = :'d4_task_id' AND d4_call.run_id = :'d4_run_id'
    JOIN capa_r6_staff_receipts d4_receipt ON d4_receipt.candidate_id = candidate.candidate_id
    JOIN capa_d4_root_cause_revisions root ON root.revision_id = d4_receipt.root_revision_id
    JOIN capa_d5_proposals proposal ON proposal.proposal_id = :'d5_output_id'
    JOIN capa_d4_root_cause_source_proofs proof ON proof.proof_id = proposal.proof_id
    JOIN agent_d5_commands d5_command ON d5_command.command_id = proposal.command_id
    JOIN agent_tasks d5_task ON d5_task.task_id = proposal.task_id
    JOIN agent_runs d5_run ON d5_run.run_id = d5_command.run_id AND d5_run.task_id = d5_task.task_id
    JOIN agent_task_model_bindings d5_model ON d5_model.task_id = d5_task.task_id
    JOIN agent_d5_command_basis d5_basis ON d5_basis.command_id = d5_command.command_id
    JOIN agent_d5_basis_receipts d5_input ON d5_input.receipt_id = d5_basis.receipt_id
    JOIN successful_model_calls d5_call ON d5_call.deployment_id = d5_model.deployment_id
        AND d5_call.task_id = :'d5_task_id' AND d5_call.run_id = :'d5_run_id'
    JOIN capa_d5_measures measure ON measure.proposal_id = proposal.proposal_id
    JOIN capa_d5_staff_receipts d5_receipt ON d5_receipt.measure_id = measure.measure_id
    WHERE employee.user_id = :'actor_id' AND employee.username = 'r6-staff'
        AND employee_role.role_key = 'field_qe' AND employee.is_active
        AND candidate.report_id = :'report_id' AND proposal.report_id = candidate.report_id
        AND candidate.state = 'adopted' AND proposal.state = 'adopted'
        AND d4_task.task_id = :'d4_task_id' AND d5_task.task_id = :'d5_task_id'
        AND d4_run.run_id = :'d4_run_id' AND d5_run.run_id = :'d5_run_id'
        AND d4_task.target_capa_id = candidate.report_id AND d5_task.target_capa_id = candidate.report_id
        AND d4_task.initiator_id = employee.user_id AND d5_task.initiator_id = employee.user_id
        AND d4_task.status = 'completed' AND d5_task.status = 'completed'
        AND d4_run.status = 'completed' AND d5_run.status = 'completed'
        AND d4_input.report_id = candidate.report_id AND d4_input.deployment_id = d4_model.deployment_id
        AND d4_input.run_id = d4_run.run_id AND d4_input.task_id = d4_task.task_id
        AND d5_input.report_id = candidate.report_id AND d5_input.revision_id = proposal.revision_id
        AND d5_input.run_id = d5_run.run_id AND d5_input.task_id = d5_task.task_id
        AND d5_input.proof_id = proof.proof_id AND proof.revision_id = root.revision_id
        AND proof.report_id = candidate.report_id AND proof.actor_id = employee.user_id
        AND proof.status = 'active' AND proof.invalidated_at IS NULL
        AND d4_receipt.report_id = candidate.report_id AND d4_receipt.operation = 'd4_confirm'
        AND d4_receipt.actor_id = employee.user_id AND root.actor_id = employee.user_id
        AND root.revision_id = :'d4_decision_id' AND root.report_id = candidate.report_id
        AND root.write_path = 'r6:employee-confirm' AND proposal.revision_id = root.revision_id
        AND NOT EXISTS (SELECT 1 FROM capa_d4_root_cause_revisions later
                        WHERE later.report_id = root.report_id AND later.revision_no > root.revision_no)
        AND d5_command.task_id = d5_task.task_id AND d5_receipt.proposal_id = proposal.proposal_id
        AND d5_receipt.operation = 'adopt' AND d5_receipt.actor_id = employee.user_id
        AND measure.measure_id = :'d5_decision_id' AND measure.adopted_by = employee.user_id
        AND d4_receipt.created_at <= measure.adopted_at
        AND measure.adopted_at < to_timestamp(:'completed_at'::bigint + 1)
ORDER BY d4_call.attempt_id, d5_call.attempt_id LIMIT 1;
ROLLBACK;
"""


def valid_r6_chat_record(record, slot, now):
    binding = dict(repository=REPOSITORY, pr=slot['pr'], head=slot['head'], sha=slot['merge'],
                   plan=slot['plan'], queue_lease=slot['lease'])
    decisions = {'task_id', 'run_id', 'decision_id', 'output_id'}
    if (not isinstance(record, dict)
            or set(record) != {*binding, 'completed_at', 'report_id', 'actor_id', 'browser_sha256', 'd4', 'd5'}
            or type(record['pr']) is not int
            or any(record[key] != value for key, value in binding.items())
            or type(record['completed_at']) is not int or not 0 < record['completed_at'] <= now
            or not isinstance(record['browser_sha256'], str) or not SHA256.fullmatch(record['browser_sha256'])
            or any(not isinstance(record[stage], dict) or set(record[stage]) != decisions
                   for stage in ('d4', 'd5'))):
        return False
    ids = [record['report_id'], record['actor_id'], *record['d4'].values(), *record['d5'].values()]
    try:
        return (all(isinstance(value, str) and str(UUID(value)) == value and UUID(value).int for value in ids)
                and len(set(ids)) == len(ids))
    except ValueError:
        return False


def r6_chat_evidence(preview, slot, now):
    if slot['phase'] != 'testing':
        return {}
    try:
        directory = MODE / 'r6' / slot['lease']
        raw = private_file(directory / 'r6-chat-evidence.json')
        approval = json.loads(private_file(directory / 'grant.json'), object_pairs_hook=distinct_fields)
    except FileNotFoundError:
        return {}
    if (not isinstance(approval, dict) or type(approval.get('expires_at')) is not int
            or approval['expires_at'] <= now
            or any(approval.get(key) != slot[key] for key in ('pr', 'head', 'plan'))
            or approval.get('sha') != slot['merge']):
        return {}
    record = json.loads(raw, object_pairs_hook=distinct_fields)
    if not valid_r6_chat_record(record, slot, now):
        raise ValueError('invalid R6 chat evidence for active lease')
    release = verify_rollout(preview, slot)
    lease = slot['lease']
    variables = dict(slug=f'r6-{lease}', expected_schema=f'tenant_r6_{lease}',
                     actor_id=record['actor_id'], report_id=record['report_id'], completed_at=record['completed_at'])
    for stage in ('d4', 'd5'):
        variables.update({f'{stage}_{key}': value for key, value in record[stage].items()})
    args = ['exec', '-T', 'db', 'psql', '-XqAt', '-U', 'qms', '-d', 'qms_preview', '-v', 'ON_ERROR_STOP=1']
    for name, value in variables.items():
        args.extend(('-v', f'{name}={value}'))
    argv, env = release.compose_command(args)
    result = subprocess.run(argv, env=env, input=R6_CHAT_QUERY, text=True, capture_output=True, timeout=15)
    if result.returncode or not result.stdout.strip():
        return {}
    return dict(sha256=sha256(raw).hexdigest(), completed_at=record['completed_at'],
                report_id=record['report_id'], model='gpt-6.1-terra', protocol='responses',
                egress=json.loads(result.stdout, object_pairs_hook=distinct_fields))


def d4_evidence(slot, now):
    if slot['phase'] != 'testing':
        return {}
    directory = MODE / 'd4' / slot['lease'] / 'receipts'
    evidence = {}
    for scenario in ('d4-deliver', 'd4-revoke'):
        try:
            raw = private_file(directory / (scenario + '.json'))
        except FileNotFoundError:
            continue
        receipt = json.loads(raw, object_pairs_hook=distinct_fields)
        binding = receipt['binding']
        completed = receipt['completed_at']
        before, after = receipt['delivery_before'], receipt['delivery_after']
        expected_delta, denial = (1, None) if scenario == 'd4-deliver' else (0, 'source_revoked')
        if (set(receipt) != {'binding', 'scenario', 'operation', 'task_id', 'run_id',
                             'delivery_before', 'delivery_after', 'denial', 'completed_at'}
                or set(binding) != {'pr', 'head', 'merge', 'plan', 'lease', 'report_id',
                                    'issued_at', 'expires_at'}
                or any(binding[key] != slot[key] for key in ('pr', 'head', 'merge', 'plan', 'lease'))
                or not all(type(value) is int for value in (completed, binding['issued_at'], binding['expires_at']))
                or not binding['issued_at'] <= completed <= now
                or not completed < binding['expires_at']
                or not 0 < binding['expires_at'] - binding['issued_at'] <= 3600
                or receipt['scenario'] != scenario
                or not LEASE.fullmatch(receipt['operation'])
                or any(str(UUID(value)) != value for value in
                       (receipt['task_id'], receipt['run_id'], binding['report_id']))
                or type(before) is not int or type(after) is not int or before < 0
                or after != before + expected_delta or receipt['denial'] != denial):
            raise ValueError('invalid D4 receipt for active lease')
        if now < binding['expires_at']:
            evidence[scenario] = dict(sha256=sha256(raw).hexdigest(), completed_at=completed,
                                      expires_at=binding['expires_at'])
    return evidence


def trusted_script(script):
    for path in (script, *script.parents):
        info = path.lstat()
        kind = stat.S_ISREG if path == script else stat.S_ISDIR
        if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('invalid trusted D4 installation')


def d4_blocked(reason):
    return {'state': 'blocked', 'reason': reason}


def d4_preparation_result(raw, roles, expected_url, now):
    if len(raw) > 4096:
        raise ValueError('invalid D4 response size')
    result = json.loads(raw, object_pairs_hook=distinct_fields)
    if isinstance(result, dict):
        state = result.get('state')
        if state == 'blocked' and result.keys() == {'state', 'reason'}:
            if isinstance(result['reason'], str) and result['reason'] in D4_BLOCKERS:
                return result
        if state == 'ready' and result.keys() == {'state', 'url', 'expires_at', 'scenarios'}:
            expires, scenarios = result['expires_at'], result['scenarios']
            if (result['url'] == expected_url and type(expires) is int and now < expires <= now + 3600
                    and isinstance(scenarios, list) and scenarios == sorted(roles)):
                return result
    raise ValueError('invalid D4 readiness response')


def invoke_d4_preparer(lease, roles, expected_url):
    try:
        trusted_script(D4_PREPARE)
    except (OSError, ValueError):
        return d4_blocked('provider-unavailable')
    try:
        result = subprocess.run(
            ['/usr/bin/python3', '-E', '-s', '-B', str(D4_PREPARE)],
            cwd='/', env={}, input=json.dumps({'lease': lease, 'roles': roles}).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=D4_PREPARE_TIMEOUT, check=False,
        )
        if result.returncode:
            return d4_blocked('provider-failed')
        return d4_preparation_result(result.stdout, roles, expected_url, int(time.time()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return d4_blocked('provider-failed')


def prepare_d4(request, load_preview, queue_type, locks):
    lease, roles = request['lease'], request['roles']
    with locks():
        database = state_database()
        queue = queue_type(database)
        slot = current(queue, database)
        if slot['phase'] != 'testing' or slot.get('lease') != lease:
            raise ValueError('D4 preparation requires the current testing lease')
        preview = load_preview()
        helper = preview.helper
        mac = helper.mac_shared_profile()
        fixed_route = helper.ROUTES / 'shared-test.caddy'
        owned_route(fixed_route, slot, request['action'], mac=mac)
        if not exists(fixed_route):
            raise ValueError('D4 preparation requires a published preview')
        verify_rollout(preview, slot)
        issued = preview.shared_account_roles(slot['pr'], slot['merge'], lease)
        if any(role not in issued for role in roles.values()):
            return d4_blocked('role-unavailable')

    # The reviewed provider acquires the deployment lock itself and binds all
    # resource mutations to the exact lease. Do not hold it while we wait.
    result = invoke_d4_preparer(lease, roles, D4_MAC_URL if mac else D4_ORACLE_URL)
    with locks():
        if current(queue, state_database()) != slot:
            raise ValueError('shared-test lease changed during D4 preparation')
        owned_route(fixed_route, slot, request['action'], mac=mac)
        if not exists(fixed_route):
            raise ValueError('shared-test route changed during D4 preparation')
    return result


def cleanup_d4(lease):
    try:
        trusted_script(D4_CLEANUP)
        result = subprocess.run(
            ['/usr/bin/python3', '-E', '-s', '-B', str(D4_CLEANUP), '--lease', lease],
            cwd='/', env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=180, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError('D4 allocation still requires trusted cleanup') from None
    if result.returncode:
        raise ValueError('D4 allocation still requires trusted cleanup')


def run(request, preview, queue_type):
    """Reconcile a queue operation with both host deployment locks held."""
    database = state_database()
    queue = queue_type(database)
    slot = current(queue, database)
    action = request['action']
    if action == 'status':
        return slot
    helper = preview.helper
    mac = helper.mac_shared_profile()
    fixed_route = helper.ROUTES / 'shared-test.caddy'
    if action == 'switch':
        owned_route(fixed_route, slot, action, mac=mac)
        if slot['phase'] == 'idle':
            require_clean_start(preview)
        return queue.request_switch(request['comment_id'], request['release'], request['eligible'])
    if action == 'retry':
        owned_route(fixed_route, slot, action, mac=mac)
        require_clean_start(preview)
        return queue.retry_failed(request['release'])
    if action == 'tick':
        owned_route(fixed_route, slot, action, mac=mac)
        if slot['phase'] == 'idle' and request['eligible']:
            require_clean_start(preview)
        return queue.tick(request['eligible'])

    lease = request['lease']
    if slot.get('lease') != lease:
        raise ValueError('stale or unknown shared-test lease')
    now = int(time.time())
    if action == 'd4-evidence':
        return d4_evidence(slot, now)
    if action == 'r6-chat-evidence':
        owned_route(fixed_route, slot, action, mac=mac)
        return r6_chat_evidence(preview, slot, now) if exists(fixed_route) else {}
    if action == 'ready':
        if slot['phase'] not in {'deploying', 'testing'}:
            raise ValueError('shared-test readiness does not match slot phase')
        identity = {field: slot[field] for field in ('pr', 'head', 'merge', 'plan')}
        queue.snapshot(request['eligible'])
        if identity not in request['eligible']:
            raise ValueError('shared-test version is no longer eligible')
        owned_route(fixed_route, slot, action, mac=mac)
        legacy_route = helper.ROUTES / f'pr-{slot["pr"]}.caddy'
        if exists(legacy_route) or helper.active_prs() != {str(slot['pr'])}:
            raise ValueError('shared-test runtime inventory is not exclusive')
        verify_rollout(preview, slot)
        roles = preview.shared_account_roles(slot['pr'], slot['merge'], lease)
        if slot['phase'] == 'testing':
            if not exists(fixed_route):
                raise ValueError('shared-test route is no longer ready')
            return dict(slot, test_roles=roles)
        if not exists(fixed_route):
            helper.publish(fixed_route, route(slot, mac=mac), helper.validate, helper.reload)
        ready = queue.acknowledge(lease, 'ready', eligible=request['eligible'])
        return dict(ready, test_roles=roles)
    if action == 'r6-chat-passed':
        owned_route(fixed_route, slot, action, mac=mac)
        evidence = r6_chat_evidence(preview, slot, now) if exists(fixed_route) else {}
        if not evidence or evidence != request['evidence']:
            raise ValueError('R6 chat evidence no longer matches active lease')
    if action in {'passed', 'd4-passed'} and exists(MODE / 'r6' / lease / 'grant.json'):
        raise ValueError('R6 leases require R6 chat evidence to pass')
    if action == 'd4-passed' or (action == 'r6-chat-passed' and request['proofs']):
        proofs = request['proofs']
        current_proofs = d4_evidence(slot, now)
        if (not isinstance(proofs, dict) or not proofs or not proofs.keys() <= current_proofs.keys()
                or any(current_proofs[key] != proof for key, proof in proofs.items())):
            raise ValueError('D4 receipts no longer match active lease')
    if action in {'passed', 'd4-passed', 'r6-chat-passed'}:
        return queue.acknowledge(lease, 'passed', eligible=request['eligible'])
    if action == 'deploy-failed':
        return queue.acknowledge(lease, action)
    if action not in {'release', 'released'} or slot['phase'] != 'releasing':
        raise ValueError('shared-test release does not match slot phase')

    owned_route(fixed_route, slot, action, mac=mac)
    pr = str(slot['pr'])
    d4_allocation = MODE / 'd4' / lease
    if action == 'release':
        if exists(fixed_route):
            helper.publish(fixed_route, None, helper.validate, helper.reload)
        # Cleanup validates every resource label and scopes deletion to this PR.
        helper.cleanup(pr)
        if exists(MODE / 'r6' / lease / 'grant.json'):
            preview.r6.end_lease(lease)
        preview.remove_shared_accounts(lease)
        if exists(d4_allocation):
            cleanup_d4(lease)
        if exists(d4_allocation):
            raise ValueError('D4 allocation still requires trusted cleanup')
        return slot

    # The notification may fail after physical cleanup. Keep the lease held
    # until the caller acknowledges and the actual owned inventory is empty.
    if (exists(fixed_route) or exists(helper.ROUTES / f'pr-{pr}.caddy')
            or exists(preview.BASE / f'pr-{pr}' / 'preview.env')
            or exists(preview.shared_account_path(lease))
            or exists(d4_allocation)
            or pr in helper.active_prs()):
        raise ValueError('shared-test cleanup is not complete')
    return queue.acknowledge(lease, 'released')
