"""Trusted, opt-in enrollment of a *new* shared-test lease on the preview host."""
import grp
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time

QUEUE = Path('/var/lib/openqms-shared-test')
CANDIDATES = Path('/etc/openqms/r6-preview/candidates')
LOOPBACK_IMAGE = 'python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535'


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('unsafe R6 private directory')


def private_text(path):
    private_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'r') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192):
            raise ValueError('unsafe R6 grant file')
        return stream.read()


def write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w') as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())


def validate(candidate, slot, pr, sha, lease, now):
    if (not isinstance(candidate, dict) or candidate.keys() != {
            'pr','head','sha','plan','expires_at','upstream_address','pins','previous_lease'}
            or not re.fullmatch('[0-9a-f]{32}', lease) or lease == candidate['previous_lease']
            or not re.fullmatch('[0-9a-f]{32}', candidate['previous_lease'])
            or slot['phase'] != 'deploying' or slot['lease'] != lease
            or (slot['pr'],slot['head'],slot['merge'],slot['plan']) !=
               (candidate['pr'],candidate['head'],candidate['sha'],candidate['plan'])
            or candidate['pr'] != int(pr) or candidate['sha'] != sha
            or not re.fullmatch('[a-f0-9]{40}', candidate['head'])
            or not re.fullmatch('[a-f0-9]{64}', candidate['plan'])
            or type(candidate['expires_at']) is not int or not now < candidate['expires_at'] <= now + 72*3600):
        raise ValueError('R6 approval is not for this new deploying lease')
    ipaddress.ip_address(candidate['upstream_address'])
    pins = candidate['pins']
    if (not isinstance(pins, dict) or set(pins) != {
            'artifact','artifact_sha256','interpreter','interpreter_sha256','launcher_sha256','linux_runner_sha256'}
            or pins['artifact'] != '/app/examples/d5_proposal_agent.py'
            or not re.fullmatch(r'/usr/local/bin/python3\.[0-9]+', pins['interpreter'])
            or not all(re.fullmatch('[0-9a-f]{64}', value) for key,value in pins.items() if key.endswith('_sha256'))):
        raise ValueError('unapproved R6 executor pins')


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
    grant = CANDIDATES / (release.sha + '.json')
    if not os.path.lexists(grant):
        return
    candidate = json.loads(private_text(grant))
    private_dir(QUEUE)
    with sqlite3.connect((QUEUE / 'queue.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT release,phase,lease FROM slot WHERE singleton=1').fetchone()
        if row is None:
            raise ValueError('no deploying lease')
        slot = dict(json.loads(row['release']), phase=row['phase'], lease=row['lease'])
    validate(candidate, slot, release.pr, release.sha, lease, time.time())
    root = lease_dir(lease)
    root.parent.mkdir(exist_ok=True, mode=0o700)
    private_dir(root.parent)
    if os.path.lexists(root):
        if json.loads(private_text(root / 'grant.json')) != candidate:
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
        issue_browser_access(path)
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
    if not os.path.lexists(root / 'grant.json'):
        return None
    private_dir(root.parent)
    approval = json.loads(private_text(root / 'grant.json'))
    if approval['pr'] != int(release.pr) or approval['sha'] != release.sha:
        raise ValueError('R6 lease belongs to another release')
    return root, approval


def browser_link_prefix():
    # The controller validates the host profile before preparing the release.
    host = ('test-openqms.smartindustry.world' if Path('/etc/openqms/mac-shared-test').exists()
            else 'test.preview.openqms.smartindustry.world')
    return f'https://{host}/__r6/open#'


def issue_browser_access(root):
    write_private(root / 'browser-link', browser_link_prefix() + secrets.token_urlsafe(36))
    write_private(root / 'browser-session', secrets.token_urlsafe(36))


def browser_inputs(root, approval):
    # Pre-upgrade releases retain their immutable overlay until cleanup.
    if os.path.lexists(root / 'employee'):
        if any(os.path.lexists(root / name) for name in ('browser-link', 'browser-session')):
            raise ValueError('mixed R6 enrollment modes')
        return {}
    link = private_text(root / 'browser-link')
    prefix = browser_link_prefix()
    token = link.removeprefix(prefix)
    session = private_text(root / 'browser-session')
    if (not link.startswith(prefix) or token == session
            or any(not re.fullmatch('[A-Za-z0-9_-]{48}', value) for value in (token, session))):
        raise ValueError('invalid R6 browser authorization')
    return dict(R6_BROWSER_GRANT=token, R6_BROWSER_SESSION=session,
                R6_BROWSER_EXPIRES=str(approval['expires_at']))


def compose_inputs(release):
    enrolled = grant(release)
    if not enrolled:
        return [], {}
    root, approval = enrolled
    package = release.control / 'deploy/r6-preview'
    return ['-f', str(package / 'compose.yml')], dict(
        **browser_inputs(root, approval),
        R6_DIRECTORY=str(root), R6_LEASE=release.shared_lease, R6_POLICY_ACCESS='ro',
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


def enroll(release, expected, shared_passwords):
    root, approval = grant(release)
    if time.time() >= approval['expires_at']:
        raise ValueError('R6 model approval expired')
    payload = dict(lease=release.shared_lease, expires_at=approval['expires_at'],
        shared_passwords=shared_passwords,
        model='gpt-6.1-terra', base_url='http://127.0.0.1:18563/v1', api_port=8000,
        artifacts={profile:approval['pins'] for profile in ('model_d4_candidate_v1','model_d5_proposal_r6_v1')})
    release.app_command(expected, 'python', '-IB', '-c',
        "import runpy,sys;sys.path.insert(0,'/app');runpy.run_path('/run/r6-enroll.py',run_name='__main__')",
        input_data=json.dumps(payload).encode(), enroll=True)
    # This unit can only read the trial credential. Its socket is unique to this lease.
    start_relay(root, release.shared_lease)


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
