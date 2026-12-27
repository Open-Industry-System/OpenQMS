"""Trusted, opt-in enrollment of a *new* shared-test lease on the preview host."""
from contextlib import closing
from datetime import datetime, timezone
import grp
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import resource
import secrets
import socket
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from uuid import NAMESPACE_URL, UUID, uuid5

QUEUE = Path('/var/lib/openqms-shared-test')
CANDIDATES = Path('/etc/openqms/r6-preview/candidates')
POLICIES = CANDIDATES.parent / 'policies'
PROFILES = {'model_d4_candidate_v1': 'r6-d4-acceptance', 'model_d5_proposal_r6_v1': 'r6-d5-acceptance'}
MODEL_RECIPIENT = dict(kind='cloud', provider='openai', api_protocol='responses', model='gpt-6.1-terra',
                       base_url='http://127.0.0.1:18563/v1', allowed_addresses=['127.0.0.1'],
                       credential_ref='r5-env:R5_MODEL_CREDENTIAL_R6_ACCEPTANCE')
MAX_LIFETIME = 72 * 3600
# Audited Linux kernel witness, not replaceable with a PR-supplied no-op.
LINUX_WITNESS_SHA256 = 'd9e9958f7b0a83decc449d7e4dffc9d7a211e87f2fe351a75a839090807a55bd'
LOOPBACK_IMAGE = 'python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535'


def private_dir(path, *, owner=0):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or (owner and info.st_gid != owner)
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('unsafe R6 private directory')


def private_text(path, *, owner=0):
    private_dir(path.parent, owner=owner)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'r') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
                or (owner and info.st_gid != owner)
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192):
            raise ValueError('unsafe R6 grant file')
        data = stream.read(8193)
        if len(data) > 8192:
            raise ValueError('oversize R6 private file')
        return data


def write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w') as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())


def distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate R6 field')
    return result


def required(release):
    if not release.shared_lease:
        return None
    path = QUEUE / 'r6-required' / (lease_dir(release.shared_lease).name + '.json')
    if not os.path.lexists(path):
        return None
    private_dir(QUEUE)
    intent = json.loads(private_text(path), object_pairs_hook=distinct_fields)
    if (not isinstance(intent, dict) or set(intent) != {'pr', 'head', 'merge', 'plan', 'lease'}
            or type(intent['pr']) is not int or intent['pr'] != int(release.pr)
            or intent['merge'] != release.sha or intent['lease'] != release.shared_lease):
        raise ValueError('invalid R6 deployment request')
    return intent


def validate(candidate, slot, pr, sha, lease, now, *, automatic=False):
    binding = 'lease' if automatic else 'previous_lease'
    if (not isinstance(candidate, dict) or candidate.keys() != {
            'pr','head','sha','plan','expires_at','upstream_address','pins',binding}
            or not re.fullmatch('[0-9a-f]{32}', lease)
            or not isinstance(candidate[binding], str) or not re.fullmatch('[0-9a-f]{32}', candidate[binding])
            or (lease == candidate[binding]) != automatic
            or slot['phase'] != 'deploying' or slot['lease'] != lease
            or (slot['pr'],slot['head'],slot['merge'],slot['plan']) !=
               (candidate['pr'],candidate['head'],candidate['sha'],candidate['plan'])
            or type(candidate['pr']) is not int or candidate['pr'] != int(pr) or candidate['sha'] != sha
            or not isinstance(candidate['head'], str) or not re.fullmatch('[a-f0-9]{40}', candidate['head'])
            or not isinstance(candidate['plan'], str) or not re.fullmatch('[a-f0-9]{64}', candidate['plan'])
            or type(candidate['expires_at']) is not int or not now < candidate['expires_at'] <= now + MAX_LIFETIME
            or not isinstance(candidate['upstream_address'], str)):
        raise ValueError('R6 approval is not for this new deploying lease')
    ipaddress.ip_address(candidate['upstream_address'])
    pins = candidate['pins']
    if (not isinstance(pins, dict) or set(pins) != {
            'artifact','artifact_sha256','interpreter','interpreter_sha256','launcher_sha256','linux_runner_sha256'}
            or not all(isinstance(value, str) for value in pins.values())
            or pins['artifact'] != '/app/examples/d5_proposal_agent.py'
            or not re.fullmatch(r'/usr/local/bin/python3\.[0-9]+', pins['interpreter'])
            or not all(re.fullmatch('[0-9a-f]{64}', value) for key,value in pins.items() if key.endswith('_sha256'))):
        raise ValueError('unapproved R6 executor pins')


def automatic_grant(path, intent, now, previous):
    policy = json.loads(private_text(path), object_pairs_hook=distinct_fields)
    if (not isinstance(policy, dict) or set(policy) != {'pr','plan','expires_at','upstream_address','pins'}
            or type(policy['expires_at']) is not int or policy['expires_at'] <= now):
        raise ValueError('invalid or expired R6 approval policy')
    # Never renew the budget or extend a previously issued lease on retry.
    expiry = min(policy['expires_at'], int(now) + MAX_LIFETIME)
    if previous is not None:
        expiry = min(expiry, previous['expires_at'])
    return dict(policy, head=intent['head'], sha=intent['merge'], lease=intent['lease'], expires_at=expiry)


def lease_dir(lease):
    if not re.fullmatch('[a-f0-9]{32}', lease):
        raise ValueError('invalid R6 lease')
    return QUEUE / 'r6' / lease


def require_fresh_project(release, active_prs):
    if release.pr in active_prs() or os.path.lexists(release.project / 'preview.env'):
        raise ValueError('R6 enrollment requires a cleared preview project')
    metadata = release.project / 'current-release.json'
    if os.path.lexists(metadata):
        info = metadata.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > 4096):
            raise ValueError('invalid prior preview release metadata')
        prior = json.loads(metadata.read_text())
        if (not isinstance(prior, dict) or not isinstance(prior.get('sha'), str)
                or not re.fullmatch('[0-9a-f]{40}', prior['sha'])):
            raise ValueError('invalid prior preview release metadata')
        prior_lease = prior.get('shared_lease')
        if prior_lease is not None and (not isinstance(prior_lease, str) or not re.fullmatch('[0-9a-f]{32}', prior_lease)):
            raise ValueError('invalid prior preview lease metadata')
        if prior_lease == release.shared_lease:
            raise ValueError('R6 enrollment cannot attach to an existing lease release')


def prepare(release, active_prs):
    lease = release.shared_lease
    if not lease:
        return
    intent = required(release)
    manual = CANDIDATES / (release.sha + '.json')
    if not intent and not os.path.lexists(manual):
        return
    private_dir(QUEUE)
    with sqlite3.connect((QUEUE / 'queue.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT release,phase,lease FROM slot WHERE singleton=1').fetchone()
        if row is None:
            raise ValueError('no deploying lease')
        slot = dict(json.loads(row['release']), phase=row['phase'], lease=row['lease'])
    if intent and any(slot[key] != value for key, value in intent.items()):
        raise ValueError('R6 request does not match the queue')
    root = lease_dir(lease)
    root.parent.mkdir(exist_ok=True, mode=0o700)
    private_dir(root.parent)
    existing = (json.loads(private_text(root / 'grant.json'), object_pairs_hook=distinct_fields)
                if os.path.lexists(root) else None)
    now = time.time()
    candidate = None
    if os.path.lexists(manual):
        candidate = json.loads(private_text(manual), object_pairs_hook=distinct_fields)
        validate(candidate, slot, release.pr, release.sha, lease, now)
    policy = POLICIES / (release.pr + '.json')
    if intent and os.path.lexists(policy):
        issued = automatic_grant(policy, intent, now, existing)
        validate(issued, slot, release.pr, release.sha, lease, now, automatic=True)
        if candidate:
            if any(candidate[key] != issued[key] for key in ('pins', 'upstream_address')):
                raise ValueError('conflicting R6 approvals')
            issued['expires_at'] = min(issued['expires_at'], candidate['expires_at'])
        candidate = issued
    if not candidate:
        raise ValueError('required R6 approval missing')
    if existing is not None:
        if existing != candidate:
            raise ValueError('existing R6 lease grant differs')
        return
    require_fresh_project(release, active_prs)
    # All components become visible together, and remain bound to this lease on retry.
    with tempfile.TemporaryDirectory(dir=root.parent) as staging:
        path = Path(staging) / 'new'
        path.mkdir(mode=0o700)
        relay = pwd.getpwnam('openqms-r6-relay')
        if relay.pw_uid in (0, 2002) or grp.getgrnam('openqms-r6-socket').gr_gid != 2002:
            raise ValueError('R6 relay identity conflicts with application')
        write_private(path / 'grant.json', json.dumps(candidate))
        write_private(path / 'client', secrets.token_urlsafe(36))
        write_private(path / 'expires', str(candidate['expires_at']))
        write_private(path / 'address', candidate['upstream_address'])
        write_private(path / 'budget', '')
        os.chown(path / 'budget', relay.pw_uid, relay.pw_gid)
        for name, owner, group, mode in [('socket', relay.pw_uid, 2002, 0o2750), ('policies', 2002, 2002, 0o700)]:
            child = path / name
            child.mkdir()
            os.chown(child, owner, group)
            child.chmod(mode)
        path.rename(root)


def grant(release):
    if not release.shared_lease:
        return None
    root = lease_dir(release.shared_lease)
    intent = required(release)
    if not os.path.lexists(root / 'grant.json'):
        if intent:
            raise ValueError('required R6 lease grant missing')
        return None
    private_dir(root.parent)
    approval = json.loads(private_text(root / 'grant.json'), object_pairs_hook=distinct_fields)
    if (approval['pr'] != int(release.pr) or approval['sha'] != release.sha
            or ('lease' in approval and (not intent or approval['lease'] != release.shared_lease))
            or (intent and any(approval[k] != intent[k] for k in ('head', 'plan')))):
        raise ValueError('R6 lease belongs to another release')
    return root, approval


def image_file(container, path):
    # Read a single regular file from the stopped container. Never extract
    # candidate tar paths on the host or ask a candidate executable for pins.
    limit = 2 * 1024 * 1024
    with tempfile.TemporaryFile() as data:
        subprocess.run(['docker', 'cp', f'{container}:{path}', '-'], check=True, timeout=15,
                       stdout=data, stderr=subprocess.DEVNULL,
                       preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)))
        data.seek(0)
        with tarfile.open(fileobj=data, mode='r:') as archive:
            member, = archive.getmembers()
            if (not member.isfile() or member.name != Path(path).name or member.size > limit
                    or member.uid or member.mode & 0o022):
                raise ValueError('unsafe R6 image file')
            return archive.extractfile(member).read()


def check_pins(container, pins):
    runtime = '/app/app/services/agent_runtime/'
    for key, path in [('artifact', pins['artifact']), ('interpreter', pins['interpreter']),
                      ('launcher', runtime + 'r5_executor.py')]:
        if hashlib.sha256(image_file(container, path)).hexdigest() != pins[key + '_sha256']:
            raise ValueError('R6 executor image digest mismatch')
    digest = hashlib.sha256(b'openqms-r6-linux-executor-v1\0')
    for name in ('linux_worker.py', 'linux_executor.py'):
        digest.update(hashlib.sha256(image_file(container, runtime + name)).digest())
    if digest.hexdigest() != pins['linux_runner_sha256']:
        raise ValueError('R6 Linux runner digest mismatch')


# Exercise the deployed Node/Pi bridge and the kernel sandbox with synthetic
# inputs only. These are functional checks after independent pin verification.
RUNTIME_PROBE = r"""
import os, pathlib, re, shutil, subprocess, sys
if os.getuid() != 2002 or os.getgid() != 2002 or shutil.which('node') != '/usr/local/bin/node':
    sys.exit(1)
pi = '/opt/openqms-pi'
result = subprocess.run(['/usr/local/bin/node', '--permission', '--allow-fs-read=' + pi,
                         '--max-old-space-size=96', pi + '/agent.mjs'], cwd=pi, env={},
                        input=b'{"tools":[]}\n{"calls":[]}\n', capture_output=True, check=True, timeout=15)
if result.stdout != b'{"event":"ready"}\n{"event":"infer"}\n{"event":"done"}\n':
    sys.exit(1)
test = pathlib.Path('/app/tests/services/agent_runtime/test_linux_executor.py')
test.parent.mkdir(parents=True)
test.write_bytes(sys.stdin.buffer.read())
result = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '--noconftest', '-c', '/dev/null',
                         '-p', 'no:cacheprovider', str(test) + '::test_linux_relay_rejects_unapproved_origin_and_route',
                         str(test) + '::test_real_linux_worker_permissions_and_platform_relay'], cwd='/app',
                        env={'OPENQMS_LINUX_EXECUTOR_WITNESS': '1', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'},
                        capture_output=True, check=True, timeout=30)
if not re.search(rb'^2 passed in ', result.stdout, re.MULTILINE):
    sys.exit(1)
"""


def verify_image(release, image):
    enrolled = grant(release)
    if not enrolled:
        return
    root, approval = enrolled
    if time.time() >= approval['expires_at'] or not re.fullmatch('sha256:[0-9a-f]{64}', image):
        raise ValueError('expired R6 approval or invalid backend image')
    pins = approval['pins']
    # This one-off container has neither the application environment nor host
    # mounts. It is only started after the exact approved files match.
    args = ['docker', 'create', '-i', '--network', 'none', '--user', '2002:2002', '--read-only',
            '--security-opt', 'no-new-privileges:true', '--cap-drop', 'ALL', '--no-healthcheck',
            '--memory', '384m', '--cpus', '1', '--pids-limit', '48', '--log-driver', 'none',
            '--tmpfs', '/tmp:size=16m,mode=1777', '--tmpfs', '/app/tests:size=1m,mode=1777',
            '--entrypoint', pins['interpreter'], image, '-IB', '-c', RUNTIME_PROBE]
    container = subprocess.run(args, check=True, capture_output=True, timeout=30, text=True).stdout.strip()
    if not re.fullmatch('[0-9a-f]{64}', container):
        raise ValueError('invalid R6 probe container')
    try:
        check_pins(container, pins)
        if required(release):
            source = release.source / 'backend'
            if image_file(container, '/opt/openqms-pi/agent.mjs') != (source / 'pi-agent/agent.mjs').read_bytes():
                raise ValueError('R6 Pi bridge image mismatch')
            witness = (source / 'tests/services/agent_runtime/test_linux_executor.py').read_bytes()
            if hashlib.sha256(witness).hexdigest() != LINUX_WITNESS_SHA256:
                raise ValueError('R6 Linux witness requires reapproval')
            subprocess.run(['docker', 'start', '-ai', container], input=witness, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    finally:
        subprocess.run(['docker', 'rm', '-fv', container], check=True, capture_output=True, timeout=30)
    with tempfile.TemporaryDirectory(dir=root) as staging:
        checked = Path(staging) / 'verified-backend'
        write_private(checked, image)
        checked.replace(root / checked.name)


def check_policies(root, approval):
    policy = json.loads(private_text(root / 'policies' / 'policies.json', owner=2002),
                        object_pairs_hook=distinct_fields)
    entries = policy['entries']
    if (set(policy) != {'schema_version', 'entries'} or policy['schema_version'] != 4 or len(entries) != 2
            or {entry['profile'] for entry in entries} != set(PROFILES)
            or len({entry['installation_id'] for entry in entries}) != 2
            or len({(entry['tenant_id'], entry['tenant_generation']) for entry in entries}) != 1):
        raise ValueError('incomplete R6 executor policies')
    for entry in entries:
        expected = dict(approval['pins'], schema_version=3, platform_port=8000, credential_epoch=0,
                        plugin_version=PROFILES[entry['profile']], model_recipients=[MODEL_RECIPIENT],
                        expires_at=datetime.fromtimestamp(approval['expires_at'], timezone.utc).isoformat())
        if (set(entry) != {*expected, 'profile', 'tenant_id', 'tenant_generation', 'installation_id'}
                or type(entry['tenant_generation']) is not int or entry['tenant_generation'] < 0
                or any(str(UUID(entry[k])) != entry[k] for k in ('tenant_id', 'installation_id'))
                or any(type(entry[k]) is not type(v) or entry[k] != v for k, v in expected.items())):
            raise ValueError('stale R6 executor policy')
    return {entry['plugin_version']: entry for entry in entries}


def browser_inputs(root, approval):
    # Keep pre-upgrade leases on their own pinned overlay until release.
    old = [os.path.lexists(root / name) for name in ('browser-link', 'browser-session')]
    if os.path.lexists(root / 'employee'):
        if any(old):
            raise ValueError('mixed R6 enrollment modes')
        return {}
    expires = str(approval['expires_at'])
    if not any(old):
        report = uuid5(NAMESPACE_URL, f'openqms.test/r6/r6-{root.name}/8d')
        fmea = uuid5(NAMESPACE_URL, f'openqms.test/r6/r6-{root.name}/fmea')
        return dict(R6_REPORT_ID=str(report), R6_FMEA_ID=str(fmea), R6_BROWSER_EXPIRES=expires)
    host = ('test-openqms.smartindustry.world' if Path('/etc/openqms/mac-shared-test').exists()
            else 'test.preview.openqms.smartindustry.world')
    prefix = f'https://{host}/__r6/open#'
    link = private_text(root / 'browser-link')
    token = link.removeprefix(prefix)
    session = private_text(root / 'browser-session')
    if (not link.startswith(prefix) or token == session
            or any(not re.fullmatch('[A-Za-z0-9_-]{48}', value) for value in (token, session))):
        raise ValueError('invalid R6 browser authorization')
    return dict(R6_BROWSER_GRANT=token, R6_BROWSER_SESSION=session,
                R6_BROWSER_EXPIRES=expires)


def compose_inputs(release, image=None):
    enrolled = grant(release)
    if not enrolled:
        return [], {}
    root, approval = enrolled
    if image and required(release):
        if time.time() >= approval['expires_at'] or private_text(root / 'verified-backend') != image:
            raise ValueError('R6 requires a verified backend and active grant')
    package = release.control / 'deploy/r6-preview'
    return ['-f', str(package / 'compose.yml')], dict(
        **browser_inputs(root, approval),
        R6_DIRECTORY=str(root), R6_LEASE=release.shared_lease, R6_POLICY_ACCESS='ro',
        R6_ACCESS_SOURCE=str(package / 'access.py'),
        R6_CLIENT_TOKEN=private_text(root / 'client'), R6_CADDYFILE=str(package / 'Caddyfile'),
        R6_LOOPBACK_SOURCE=str(package / 'loopback.py'),
        R6_ENROLL_SOURCE=str(release.control / 'deploy/r6-acceptance/enroll.py'))


def remove_stale_socket(path):
    if not os.path.lexists(path):
        return
    info = path.lstat()
    relay = pwd.getpwnam('openqms-r6-relay')
    if not stat.S_ISSOCK(info.st_mode) or (info.st_uid, info.st_gid) != (relay.pw_uid, 2002):
        raise ValueError('unexpected R6 relay socket')
    path.unlink()


def relay_available(path):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(1)
            stream.connect(str(path))
            stream.sendall(b'GET /healthz HTTP/1.0\r\n\r\n')
            with stream.makefile('rb') as response:
                return response.readline(128) == b'HTTP/1.0 200 OK\r\n'
    except OSError:
        return False


def start_relay(root, lease):
    unit = f'openqms-r6-relay@{lease}.service'
    path = root / 'socket' / 'responses.sock'
    state = subprocess.run(['systemctl', 'show', '--property=ActiveState', '--value', unit],
                           check=True, timeout=10, capture_output=True, text=True).stdout.strip()
    if state in {'inactive', 'failed'}:
        remove_stale_socket(path)
        subprocess.run(['systemctl', 'start', unit], check=True, timeout=30)
    elif state not in {'active', 'activating'}:
        raise ValueError('R6 relay unit state unavailable')
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if relay_available(path):
            return
        time.sleep(.1)
    raise ValueError('R6 lease model relay did not answer')


def check_responses(root):
    # Probe both allowed tool sets once per deployment, never on a queue tick.
    # No employee input, CAPA text, task creation or tool execution.
    for tools in (('read_inputs', 'request_supplement', 'save_candidate'),
                  ('read_d4', 'query_source', 'request_supplement', 'save_proposal')):
        body = json.dumps({
            'model': 'gpt-6.1-terra', 'store': False, 'include': ['reasoning.encrypted_content'],
            'reasoning': {'effort': 'medium'}, 'text': {'verbosity': 'medium'},
            'input': [{'role': 'user', 'content': 'Health check only. Reply OK. Never call a tool.'}],
            'tools': [dict(type='function', name=name, description='Disabled for health check',
                           parameters={'type': 'object', 'properties': {}}, strict=False) for name in tools],
        })
        with closing(http.client.HTTPConnection('localhost')) as conn:
            conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.sock.settimeout(45)
            conn.sock.connect(str(root / 'socket' / 'responses.sock'))
            conn.request('POST', '/v1/responses', body, headers={
                'Content-Type': 'application/json', 'Authorization': 'Bearer ' + private_text(root / 'client')})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError('R6 Responses deployment probe unavailable')
                result = json.loads(response.read(512 * 1024 + 1))
        if (not isinstance(result, dict) or result.get('status') != 'completed'
                or not any(item.get('type') == 'message' and any(
                    part.get('type') == 'output_text' and part.get('text', '').strip()
                    for part in item.get('content', [])) for item in result.get('output', []))):
            raise ValueError('R6 Responses deployment probe returned no answer')


def enroll(release, expected, shared_passwords):
    root, approval = grant(release)
    if time.time() >= approval['expires_at']:
        raise ValueError('R6 model approval expired')
    payload = dict(lease=release.shared_lease, expires_at=approval['expires_at'],
        shared_passwords=shared_passwords,
        model=MODEL_RECIPIENT['model'], base_url=MODEL_RECIPIENT['base_url'], api_port=8000,
        artifacts={profile:approval['pins'] for profile in PROFILES})
    release.app_command(expected, 'python', '-IB', '-c',
        "import runpy,sys;sys.path.insert(0,'/app');runpy.run_path('/run/r6-enroll.py',run_name='__main__')",
        input_data=json.dumps(payload).encode(), enroll=True)
    if required(release):
        check_policies(root, approval)
    # This unit can only read the trial credential. Its socket is unique to this lease.
    start_relay(root, release.shared_lease)
    if required(release):
        check_responses(root)


def end_lease(lease):
    """Called under the shared slot lock after removing the exact lease's containers."""
    root = lease_dir(lease)
    if not os.path.lexists(root / 'grant.json'):
        return
    private_dir(root.parent)
    private_dir(root)
    subprocess.run(['systemctl','stop',f'openqms-r6-relay@{lease}.service'], check=True, timeout=30)
    remove_stale_socket(root / 'socket' / 'responses.sock')
    # Preserve the non-secret receipt and grant. Application policy expires.
    for name in ('client', 'browser-link', 'browser-session', 'employee'):
        path = root / name
        path.unlink(missing_ok=True)
