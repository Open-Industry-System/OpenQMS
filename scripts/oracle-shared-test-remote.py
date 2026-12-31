#!/usr/bin/env python3
"""Root-side shared-test control."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from uuid import NAMESPACE_URL, UUID, uuid5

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
REPOSITORY = 'Open-Industry-System/OpenQMS'
REQUEST_LIMIT = 128 * 1024
DISK_WARNING_MIB = 6 * 1024

ACTION_FIELDS = {
    'review-pr': {'action', 'files'},
    'status': {'action'},
    'retry': {'action', 'release'},
    'switch': {'action', 'comment_id', 'release', 'eligible'},
    'prepare-d4': {'action', 'lease', 'roles'},
    'd4-evidence': {'action', 'lease'},
    'd4-passed': {'action', 'lease', 'eligible', 'proofs'},
    'r6-chat-evidence': {'action', 'lease'},
    'r6-chat-passed': {'action', 'lease', 'eligible', 'evidence', 'proofs'},
    'tick': {'action', 'eligible'},
    'require-r6': {'action', 'lease', 'eligible'},
    'stage-r6': {'action', 'lease', 'eligible'},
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


def require_r6(preview, path, binding):
    # Both deployment locks are held. Retries must see the very same intent.
    path.parent.mkdir(mode=0o700, exist_ok=True)
    preview.r6.private_dir(path.parent)
    if not exists(path):
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            pending = Path(directory) / path.name
            preview.r6.write_private(pending, json.dumps(binding))
            pending.rename(path)
    verify_r6_intent(path, binding)


def verify_r6_intent(path, binding):
    intent = json.loads(private_file(path), object_pairs_hook=distinct_fields)
    if intent != binding or type(intent['pr']) is not int:
        raise ValueError('R6 requirement does not match deploying lease')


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
SELECT schema_name AS schema, generation FROM public.tenants
WHERE slug = :'slug' AND status = 'active' AND schema_name = :'expected_schema'
    AND (:'bindings'::jsonb = 'null'::jsonb OR
        (id = (:'bindings'::jsonb->>'tenant')::uuid AND generation = (:'bindings'::jsonb->>'generation')::bigint))
\gset
SET LOCAL search_path TO pg_catalog, :"schema";
WITH target AS (
    SELECT r.report_id, r.factory_id, r.product_line_code, r.fmea_ref_id, r.fmea_node_id,
           r.status, r.d4_root_cause, employee.user_id AS actor
    FROM capa_eightd r
    JOIN users employee ON employee.user_id = r.created_by
    JOIN role_definitions role ON role.id = employee.role_id
    JOIN role_permissions edit ON edit.role_id = role.id AND edit.module = 'capa' AND edit.permission_level >= 3
    JOIN role_permissions initiate ON initiate.role_id = role.id AND initiate.module = 'agent_task'
        AND initiate.permission_level >= 2
    JOIN role_permissions source ON source.role_id = role.id AND source.module = 'fmea' AND source.permission_level >= 1
    JOIN fmea_documents basis ON basis.fmea_id = r.fmea_ref_id AND basis.factory_id = r.factory_id
        AND basis.product_line_code = r.product_line_code
    JOIN factories factory ON factory.id = r.factory_id AND factory.is_active
    JOIN product_lines line ON line.code = r.product_line_code AND line.factory_id = factory.id AND line.is_active
    JOIN user_factories f ON f.user_id = employee.user_id AND f.factory_id = r.factory_id
    JOIN user_product_lines l ON l.user_id = employee.user_id AND l.product_line_code = r.product_line_code
    WHERE r.report_id = :'report_id' AND r.document_no = '8D-R6-ACCEPTANCE'
        AND r.fmea_ref_id = :'fmea_id' AND r.fmea_node_id = 'cause-a'
        AND employee.is_active AND role.role_key = 'field_qe' AND role.is_active AND NOT role.bypass_row_level_security
), approved AS (
    SELECT m.deployment_id, m.config_hmac, m.version, i.installation_id
    FROM target t CROSS JOIN agent_model_deployments m
    JOIN agent_plugin_installations i ON i.plugin_version = m.version
    JOIN agent_plugin_grants g ON g.installation_id = i.installation_id
    LEFT JOIN agent_plugin_derived_source_scopes s ON s.plugin_grant_id = g.grant_id
    WHERE m.enabled AND m.tenant_generation = :'generation' AND i.enabled
        AND (:'bindings'::jsonb = 'null'::jsonb OR i.installation_id = (:'bindings'::jsonb->'installations'->>m.version)::uuid)
        AND i.plugin_key = 'openqms.controlled-d5-model'
        AND m.kind = 'cloud' AND m.provider = 'openai'
        AND m.api_protocol = 'responses' AND m.model = 'gpt-6.1-terra'
        AND m.base_url = 'http://127.0.0.1:18563/v1'
        AND m.credential_ref = 'r5-env:R5_MODEL_CREDENTIAL_R6_ACCEPTANCE'
        AND g.enabled AND g.expires_at = to_timestamp(:'expires_at'::bigint)
        AND g.object_ids::jsonb = jsonb_build_array(t.report_id)
        AND g.factory_ids::jsonb = jsonb_build_array(t.factory_id)
        AND g.product_line_codes::jsonb = jsonb_build_array(t.product_line_code)
        AND ((m.version = 'r6-d4-acceptance' AND m.executor_pins->>'profile' = 'model_d4_candidate_v1'
              AND g.capability_id IN ('capa.d2.snapshot.v1','capa.d3.snapshot.v1',
                  'capa.d4.candidate.propose.v1','capa.d4.fmea_input.masked.v1'))
          OR (m.version = 'r6-d5-acceptance' AND m.executor_pins->>'profile' = 'model_d5_proposal_r6_v1'
              AND g.capability_id IN ('capa.d2.snapshot.v1','capa.d3.snapshot.v1',
                  'capa.d5.proposal.save.v1','capa.d4.root_cause_candidate.masked.v1')))
        AND (g.capability_id NOT IN ('capa.d4.fmea_input.masked.v1','capa.d4.root_cause_candidate.masked.v1')
          OR (s.target_report_id = t.report_id AND s.derived_projection_id = g.capability_id
              AND s.source_module = 'fmea' AND s.source_projection_id = 'fmea.failure_cause.reference.v1'
              AND s.fmea_id = t.fmea_ref_id AND s.cause_node_id = t.fmea_node_id))
    GROUP BY m.deployment_id, m.config_hmac, m.version, i.installation_id
    HAVING count(DISTINCT g.capability_id) = 4
), calls AS (
    SELECT t.report_id, t.actor, task.task_id, run.run_id, m.*,
           attempt.operated_at AS started, delivered.operated_at AS finished,
           json_build_object('attempt_id', attempt.log_id, 'delivered_id', delivered.log_id) AS egress
    FROM target t
    JOIN agent_tasks task ON task.target_capa_id = t.report_id AND task.initiator_id = t.actor
    JOIN agent_runs run ON run.task_id = task.task_id
    JOIN agent_task_model_bindings b ON b.task_id = task.task_id
    JOIN approved m ON m.deployment_id = b.deployment_id AND m.config_hmac = b.config_hmac
        AND m.installation_id = run.installation_id AND m.version = run.plugin_version
    JOIN audit_logs attempt ON attempt.record_id = m.deployment_id AND attempt.operated_by = t.actor
    JOIN audit_logs delivered ON delivered.correlation_id = attempt.log_id
    WHERE task.status = 'completed' AND run.status = 'completed'
        AND attempt.table_name = 'agent_model_deployments' AND attempt.action = 'MODEL_EGRESS_ATTEMPT'
        AND delivered.table_name = attempt.table_name AND delivered.action = 'MODEL_EGRESS_COMPLETED'
        AND delivered.record_id = m.deployment_id AND delivered.operated_by = t.actor
        AND attempt.changed_fields->>'task_id' = task.task_id::text
        AND attempt.changed_fields->>'run_id' = run.run_id::text
        AND delivered.changed_fields->>'task_id' = task.task_id::text
        AND delivered.changed_fields->>'run_id' = run.run_id::text
        AND delivered.operated_at >= attempt.operated_at
), confirmed AS (
    SELECT c.report_id, c.actor, root.revision_id, receipt.created_at AS confirmed_at,
           c.egress AS d4, jsonb_build_array(c.task_id, c.run_id, candidate.candidate_id,
               root.revision_id, receipt.receipt_id, input.receipt_id, audit.log_id) AS d4_ids
    FROM calls c
    JOIN capa_d4_candidates candidate ON candidate.task_id = c.task_id AND candidate.run_id = c.run_id
        AND candidate.report_id = c.report_id AND candidate.state = 'adopted'
    JOIN agent_d4_command_inputs basis ON basis.command_id = candidate.command_id
    JOIN agent_d4_input_receipts input ON input.receipt_id = basis.receipt_id
        AND input.report_id = c.report_id AND input.run_id = c.run_id AND input.task_id = c.task_id
        AND input.deployment_id = c.deployment_id AND input.deployment_config_hmac = c.config_hmac
        AND input.installation_id = c.installation_id AND input.tenant_generation = :'generation'
    JOIN capa_r6_staff_receipts receipt ON receipt.candidate_id = candidate.candidate_id
        AND receipt.report_id = c.report_id AND receipt.operation = 'd4_confirm' AND receipt.actor_id = c.actor
    JOIN capa_d4_root_cause_revisions root ON root.revision_id = receipt.root_revision_id
        AND root.actor_id = c.actor AND root.report_id = c.report_id AND root.write_path = 'r6:employee-confirm'
    JOIN audit_logs audit ON audit.record_id = candidate.candidate_id AND audit.operated_by = c.actor
        AND audit.table_name = 'capa_d4_candidates' AND audit.action = 'CONFIRM_D4_CANDIDATE'
        AND audit.changed_fields->>'root_revision_id' = root.revision_id::text
        AND audit.changed_fields->>'receipt_id' = receipt.receipt_id::text
    WHERE c.version = 'r6-d4-acceptance' AND c.finished <= receipt.created_at
        AND NOT EXISTS (SELECT 1 FROM capa_d4_root_cause_revisions later
                        WHERE later.report_id = root.report_id AND later.revision_no > root.revision_no)
    ORDER BY c.finished DESC, c.egress->>'attempt_id', audit.log_id LIMIT 1
), verified AS (
    SELECT d.*, p.proof_id, p.verification_id, p.created_at AS verified_at, audit.log_id AS proof_log
    FROM confirmed d JOIN target t ON t.report_id = d.report_id
    JOIN capa_d4_root_cause_source_proofs p ON p.report_id = d.report_id AND p.revision_id = d.revision_id
        AND p.actor_id = d.actor AND p.status = 'active' AND p.invalidated_at IS NULL
        AND p.fmea_id = t.fmea_ref_id AND p.cause_node_id = t.fmea_node_id AND p.tenant_generation = :'generation'
    JOIN capa_root_cause_verification v ON v.verification_id = p.verification_id AND v.capa_id = d.report_id
        AND v.is_verified AND v.verified_by = d.actor AND v.conclusion = 'passed'
    JOIN audit_logs audit ON audit.record_id = d.report_id AND audit.operated_by = d.actor
        AND audit.table_name = 'capa_eightd' AND audit.action = 'D4_SOURCE_PROOF_ISSUED'
        AND audit.changed_fields->>'proof_id' = p.proof_id::text
        AND audit.changed_fields->>'revision_id' = d.revision_id::text
        AND audit.changed_fields->>'verification_id' = v.verification_id::text
    WHERE p.created_at >= d.confirmed_at
), adopted AS (
    SELECT json_build_object(
        'completed_at', floor(extract(epoch FROM measure.adopted_at))::bigint,
        'egress', json_build_object('d4', v.d4, 'd5', c.egress),
        'ids', v.d4_ids || jsonb_build_array(v.actor, v.verification_id, v.proof_id, v.proof_log,
            c.task_id, c.run_id, proposal.proposal_id, measure.measure_id,
            receipt.receipt_id, input.receipt_id, audit.log_id)) AS evidence
    FROM verified v JOIN calls c ON c.report_id = v.report_id AND c.actor = v.actor
    JOIN capa_d5_proposals proposal ON proposal.report_id = c.report_id AND proposal.task_id = c.task_id
        AND proposal.proof_id = v.proof_id AND proposal.revision_id = v.revision_id AND proposal.state = 'adopted'
    JOIN agent_d5_commands cmd ON cmd.command_id = proposal.command_id
        AND cmd.task_id = c.task_id AND cmd.run_id = c.run_id
    JOIN agent_d5_command_basis basis ON basis.command_id = cmd.command_id
    JOIN agent_d5_basis_receipts input ON input.receipt_id = basis.receipt_id AND input.report_id = c.report_id
        AND input.revision_id = v.revision_id AND input.proof_id = v.proof_id
        AND input.run_id = c.run_id AND input.task_id = c.task_id AND input.tenant_generation = :'generation'
    JOIN capa_d5_measures measure ON measure.proposal_id = proposal.proposal_id AND measure.adopted_by = v.actor
    JOIN capa_d5_staff_receipts receipt ON receipt.measure_id = measure.measure_id
        AND receipt.proposal_id = proposal.proposal_id AND receipt.operation = 'adopt' AND receipt.actor_id = v.actor
    JOIN audit_logs audit ON audit.record_id = proposal.proposal_id AND audit.operated_by = v.actor
        AND audit.table_name = 'capa_d5_proposals' AND audit.action = 'D5_PROPOSAL_ADOPT'
        AND audit.changed_fields->>'reference_id' = measure.measure_id::text
    WHERE c.version = 'r6-d5-acceptance' AND c.started >= v.verified_at AND c.finished <= measure.adopted_at
    ORDER BY measure.adopted_at, measure.measure_id, c.finished DESC, c.egress->>'attempt_id', audit.log_id LIMIT 1
)
SELECT CASE
    WHEN EXISTS (SELECT FROM adopted) THEN (SELECT evidence FROM adopted)
    WHEN EXISTS (SELECT FROM capa_d5_proposals WHERE report_id = t.report_id AND state = 'adopted') THEN NULL
    WHEN EXISTS (SELECT FROM verified) THEN json_build_object('stage', 'verified')
    WHEN t.status <> 'D4_ROOT_CAUSE' THEN NULL
    WHEN EXISTS (SELECT FROM confirmed) THEN json_build_object('stage', 'confirmed')
    WHEN coalesce(t.d4_root_cause, '') = '' AND NOT EXISTS
        (SELECT FROM capa_d4_root_cause_revisions WHERE report_id = t.report_id)
        THEN json_build_object('stage', 'ready')
END
FROM target t WHERE (SELECT count(DISTINCT version) FROM approved) = 2;
ROLLBACK;
"""


def r6_chat_evidence(preview, slot, now, *, rollout=None):
    if slot['phase'] != 'testing' and not (slot['phase'] == 'deploying' and rollout is not None):
        return {}
    lease = slot['lease']
    try:
        approval = json.loads(private_file(MODE / 'r6' / lease / 'grant.json'), object_pairs_hook=distinct_fields)
    except FileNotFoundError:
        return {}
    if (not isinstance(approval, dict) or type(approval.get('expires_at')) is not int
            or approval['expires_at'] <= now or type(approval.get('pr')) is not int
            or any(approval.get(key) != slot[key] for key in ('pr', 'head', 'plan'))
            or approval.get('sha') != slot['merge']):
        return {}
    if 'lease' in approval:
        if approval['lease'] != lease or 'previous_lease' in approval:
            return {}
    else:
        previous = approval.get('previous_lease')
        if not isinstance(previous, str) or not LEASE.fullmatch(previous) or previous == lease:
            return {}
    release = rollout if rollout is not None else verify_rollout(preview, slot)
    slug = f'r6-{lease}'
    report_id = str(uuid5(NAMESPACE_URL, f'openqms.test/r6/{slug}/8d'))
    # Match the actual tenant generation and BOTH installations to the
    # executor policy, including D5 while the report is still at D4.
    bindings = None
    if exists(MODE / 'r6-required' / f'{lease}.json'):
        entries = preview.r6.check_policies(MODE / 'r6' / lease, approval)
        d4 = entries['r6-d4-acceptance']
        bindings = dict(tenant=d4['tenant_id'], generation=d4['tenant_generation'],
                        installations={version: row['installation_id'] for version, row in entries.items()})
    def result_for_queue(**evidence):
        if rollout is None:
            return evidence
        # The public probe must match the same policy used by this SQL query.
        # Keep the digest out of published progress and acceptance receipts.
        if not bindings:
            return {}
        installations = json.dumps(bindings['installations'], sort_keys=True).encode()
        return dict(evidence=evidence, installations_sha256=sha256(installations).hexdigest())

    variables = dict(slug=slug, bindings=json.dumps(bindings), expected_schema=f'tenant_r6_{lease}',
                     expires_at=approval['expires_at'],
                     report_id=report_id, fmea_id=uuid5(NAMESPACE_URL, f'openqms.test/r6/{slug}/fmea'))
    args = ['exec', '-T', 'db', 'psql', '-XqAt', '-U', 'qms', '-d', 'qms_preview', '-v', 'ON_ERROR_STOP=1']
    for name, value in variables.items():
        args.extend(('-v', f'{name}={value}'))
    argv, env = release.compose_command(args)
    result = subprocess.run(argv, env=env, input=R6_CHAT_QUERY, text=True, capture_output=True, timeout=15)
    if result.returncode or not result.stdout.strip():
        return {}
    record = json.loads(result.stdout, object_pairs_hook=distinct_fields)
    if not isinstance(record, dict):
        return {}
    if set(record) == {'stage'} and record['stage'] in ('ready', 'confirmed', 'verified'):
        return result_for_queue(report_id=report_id, stage=record['stage'])
    if (set(record) != {'ids', 'completed_at', 'egress'} or type(record['completed_at']) is not int
            or not 0 < record['completed_at'] <= now
            or not isinstance(record['ids'], list) or len(record['ids']) != 18
            or not isinstance(record['egress'], dict) or set(record['egress']) != {'d4', 'd5'}
            or any(not isinstance(row, dict) or set(row) != {'attempt_id', 'delivered_id'}
                   for row in record['egress'].values())):
        return {}
    ids = [report_id, *record['ids'], *record['egress']['d4'].values(), *record['egress']['d5'].values()]
    try:
        if (not all(isinstance(value, str) and str(UUID(value)) == value and UUID(value).int for value in ids)
                or len(set(ids)) != len(ids)):
            return {}
    except ValueError:
        return {}
    # Bind the private database identities to this exact publication, independently
    # of polling time. Only the digest and model call references leave the host.
    binding = dict(repository=REPOSITORY, pr=slot['pr'], head=slot['head'], sha=slot['merge'],
                   plan=slot['plan'], queue_lease=lease, report_id=report_id, record=record)
    digest = sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return result_for_queue(sha256=digest, completed_at=record['completed_at'], report_id=report_id,
                            model='gpt-6.1-terra', protocol='responses', egress=record['egress'])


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


def shared_image_tags(helper, slot):
    # A failed build can leave zero or one image. Never infer the version
    # from current-release.json, which may still describe a previous lease.
    pr = helper.pr_number(str(slot['pr']))
    merge = slot['merge']
    if not re.fullmatch('[0-9a-f]{40}', merge):
        raise ValueError('invalid shared-test image revision')
    expected = {f'openqms-pr-{pr}-{kind}:{merge}' for kind in ('backend', 'web')}
    expected.add(f'openqms-r6-verify:{merge}')
    present = helper.run('docker', 'image', 'ls', '--format', '{{.Repository}}:{{.Tag}}')
    return sorted(expected.intersection(present.splitlines()))


def cleanup_shared_images(helper, slot):
    tags = shared_image_tags(helper, slot)
    if not tags:
        return
    images = json.loads(helper.run('docker', 'image', 'inspect', *tags))
    for tag, image in zip(tags, images, strict=True):
        labels = image['Config'].get('Labels') or {}
        if image['RepoTags'] != [tag] or labels.get('org.opencontainers.image.revision') != slot['merge']:
            raise ValueError('shared-test image ownership mismatch')
        if tag.startswith('openqms-r6-verify:') and any(
                not ref.startswith('openqms-r6-verify@') for ref in image.get('RepoDigests') or []):
            raise ValueError('shared-test verification image has unrelated references')
        if helper.run('docker', 'container', 'ls', '-aq', '--filter', 'ancestor=' + image['Id']):
            raise ValueError('shared-test image still in use')
    # Remove by exact name without force, after validating the entire inventory.
    for tag in tags:
        helper.run('docker', 'image', 'rm', '--no-prune', tag)


def prune_preview_cache():
    # Buildx --force skips its interactive prompt. Never prune other builders
    # or relax the age filter, even when the filesystem is nearly full.
    subprocess.run(
        ['docker', 'buildx', 'prune', '--builder', 'openqms-preview-builder',
         '--filter', 'until=2h', '--force'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=True, timeout=60,
    )


def disk_report(slot):
    # Docker storage can live on a different filesystem from the preview tree.
    root = Path('/var/lib')
    try:
        paths = [root] + [root / name for name in ('docker', 'containerd', 'openqms-previews')
                          if (root / name).is_dir()]
        free = min(shutil.disk_usage(path).free for path in paths) // (1 << 20)
    except OSError:
        return dict(slot, disk_check_failed=True)
    return dict(slot, low_disk_mib=free) if free < DISK_WARNING_MIB else slot


# Only the trusted relay container can read preview credentials. No PR runtime,
# preview lease, public socket or general-purpose chat command is required.
def review_pr(request, preview):
    files = request['files']
    if (not isinstance(files, list) or not 1 <= len(files) <= 40
            or any(not isinstance(item, dict) or set(item) != {'filename', 'status', 'patch'}
                   or not all(isinstance(value, str) and value for value in item.values()) for item in files)):
        raise ValueError('invalid review input')
    # The receiver holds the host locks. Bound requests across ephemeral relays.
    last = MODE / 'last-pr-review'
    if last.exists() and time.time() - last.stat().st_mtime < 3:
        raise ValueError('review rate limit')
    last.touch(mode=0o600)
    relay = preview.prod.regular(preview.HERE.parent / 'deploy/model-relay.py')
    command = [
        'docker', 'run', '--rm', '--pull=never', '-i', '--read-only', '--cap-drop=ALL',
        '--security-opt=no-new-privileges', '--pids-limit=32', '--memory=128m', '--cpus=0.25',
        '--log-driver=none', '-v', f'{relay}:/run/model-relay.py:ro',
        '-v', '/etc/openqms/model-relay/preview:/run/model-credentials:ro',
        'python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535',
        'python', '-IB', '/run/model-relay.py', '--pr-review',
    ]
    result = subprocess.run(command, input=json.dumps(files).encode(), timeout=50, capture_output=True)
    if result.returncode or len(result.stdout) > 1024:
        raise ValueError('PR review unavailable')
    answer = json.loads(result.stdout, object_pairs_hook=distinct_fields)
    if (not isinstance(answer, dict) or set(answer) != {'scope', 'category', 'reason', 'file', 'line'}
            or answer['scope'] not in ('internal', 'product', 'unknown')
            or answer['reason'] not in ('ui_change', 'feedback', 'added', 'removed', 'rule_change',
                                        'equivalent', 'efficiency', 'existing_guard', 'internal_fix',
                                        'callers', 'contract', 'visibility', 'injection')
            or answer['category'] not in ('interaction', 'feature', 'removal', 'business', 'uncertain',
                                          'refactor', 'performance', 'bugfix')
            or answer['file'] not in [item['filename'] for item in files]
            or type(answer['line']) is not int):
        raise ValueError('invalid review result')
    return answer


def run(request, preview, queue_type):
    """Reconcile a queue operation with both host deployment locks held."""
    database = state_database()
    if request['action'] == 'review-pr':
        return review_pr(request, preview)
    queue = queue_type(database)
    slot = current(queue, database)
    action = request['action']
    if action == 'status':
        return disk_report(slot)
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
    intent = MODE / 'r6-required' / f'{lease}.json'
    now = int(time.time())
    if action == 'd4-evidence':
        return d4_evidence(slot, now)
    if action == 'r6-chat-evidence':
        owned_route(fixed_route, slot, action, mac=mac)
        return r6_chat_evidence(preview, slot, now) if exists(fixed_route) else {}
    if action in {'require-r6', 'stage-r6', 'ready'}:
        if slot['phase'] != 'deploying' and not (action == 'ready' and slot['phase'] == 'testing'):
            raise ValueError('shared-test readiness does not match slot phase')
        identity = {field: slot[field] for field in ('pr', 'head', 'merge', 'plan')}
        queue.snapshot(request['eligible'])
        if identity not in request['eligible']:
            raise ValueError('shared-test version is no longer eligible')
        owned_route(fixed_route, slot, action, mac=mac)
        binding = dict(identity, lease=lease)
        if action == 'require-r6':
            if exists(fixed_route):
                # A previous runner stopped between staging and public verification.
                verify_r6_intent(intent, binding)
                return {'staged': True}
            require_r6(preview, intent, binding)
            return {'staged': False}
        legacy_route = helper.ROUTES / f'pr-{slot["pr"]}.caddy'
        if exists(legacy_route) or helper.active_prs() != {str(slot['pr'])}:
            raise ValueError('shared-test runtime inventory is not exclusive')
        rollout = verify_rollout(preview, slot)
        roles = preview.shared_account_roles(slot['pr'], slot['merge'], lease)
        if slot['phase'] == 'testing':
            if not exists(fixed_route):
                raise ValueError('shared-test route is no longer ready')
            return disk_report(dict(slot, test_roles=roles))
        if action == 'stage-r6' or exists(intent):
            verify_r6_intent(intent, binding)
            evidence = r6_chat_evidence(preview, slot, int(time.time()), rollout=rollout)
            if 'field_qe' not in roles or not evidence:
                raise ValueError('R6 report or D4/D5 authorization unavailable')
            if action == 'ready' and not exists(fixed_route):
                raise ValueError('R6 release requires a staged route')
        if not exists(fixed_route):
            helper.publish(fixed_route, route(slot, mac=mac), helper.validate, helper.reload)
        # Keep the lease in deploying until the caller has probed the public route.
        if action == 'stage-r6':
            return evidence
        ready = queue.acknowledge(lease, 'ready', eligible=request['eligible'])
        return disk_report(dict(ready, test_roles=roles))
    if action == 'r6-chat-passed':
        owned_route(fixed_route, slot, action, mac=mac)
        evidence = r6_chat_evidence(preview, slot, now) if exists(fixed_route) else {}
        if not evidence.get('sha256') or evidence != request['evidence']:
            raise ValueError('R6 chat evidence no longer matches active lease')
    if action in {'passed', 'd4-passed'} and (exists(intent) or exists(MODE / 'r6' / lease / 'grant.json')):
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
        cleanup_shared_images(helper, slot)
        if exists(intent):
            preview.r6.private_dir(intent.parent)
            intent.unlink()
        return slot

    # The notification may fail after physical cleanup. Keep the lease held
    # until the caller acknowledges and the actual owned inventory is empty.
    if (exists(fixed_route) or exists(helper.ROUTES / f'pr-{pr}.caddy')
            or exists(preview.BASE / f'pr-{pr}' / 'preview.env')
            or exists(preview.shared_account_path(lease))
            or exists(d4_allocation) or exists(intent)
            or pr in helper.active_prs() or shared_image_tags(helper, slot)):
        raise ValueError('shared-test cleanup is not complete')
    # This separate SSH request has its own timeout budget after container and
    # D4 cleanup. Both locks still exclude the next deployment during pruning.
    idle = queue.acknowledge(lease, 'released')
    try:
        prune_preview_cache()
    except (OSError, subprocess.SubprocessError):
        idle = dict(idle, cache_prune_failed=True)
    return disk_report(idle)
