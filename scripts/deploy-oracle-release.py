#!/usr/bin/env python3
"""Trusted hosted-runner production deployment. Never log runtime secrets or execute PR deployment scripts."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import select
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import quote

TRUSTED = Path(__file__).resolve().parents[1]
TEST_DATABASE_IMAGE = 'pgvector/pgvector:pg15@sha256:a5d6858530e7969de86f546e075b1abb7fb875d002a7b3053154576ab7811a1a'
MAC_PREVIEW_SSH_HOST = 'ssh-test-openqms.smartindustry.world'
CONTROLLER_FILES = (TRUSTED / 'scripts/oracle-controller-files.txt').read_text().splitlines()


def run(argv, *, env=None, cwd=None, data=None):
    kwargs = {'stdin': data} if hasattr(data, 'fileno') else {'input': data}
    result = subprocess.run(argv, capture_output=True, env=env, cwd=cwd, **kwargs)
    if result.returncode:
        # Subprocess output can contain DSNs/production dotenv values. Never relay it.
        if argv[0] == 'ssh' and b'trusted controller sync failed' in result.stderr.splitlines():
            raise RemoteStepError('Oracle release stopped at trusted controller sync')
        raise RuntimeError('deployment subprocess failed: ' + Path(argv[0]).name)
    return result.stdout


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def validate(source):
    required = ('RELEASE_SHA', 'ORACLE_SSH_TARGET', 'ORACLE_SSH_KEY', 'ORACLE_KNOWN_HOSTS', 'ORACLE_REVALIDATE_CMD')
    if any(not source.get(key) for key in required):
        raise ValueError('missing production deployment configuration')
    if source.get('RELEASE_KIND') not in {'production', 'preview'} or not re.fullmatch(r'[0-9a-f]{40}', source['RELEASE_SHA']):
        raise ValueError('production release identity required')
    target = source['ORACLE_SSH_TARGET']
    if not re.fullmatch(r'openqms-deploy@[A-Za-z0-9.-]+', target):
        raise ValueError('dedicated openqms-deploy SSH account required')
    for key in ('ORACLE_SSH_KEY', 'ORACLE_KNOWN_HOSTS'):
        path = Path(source[key])
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError('pinned SSH file unavailable')
        if key == 'ORACLE_SSH_KEY' and path.stat().st_mode & 0o077:
            raise ValueError('SSH key must have owner-only permissions')
    if source.get('DATABASE_URL') or source.get('TEST_DATABASE_URL') or source.get('OPENQMS_TEST_RESOURCE_FILE'):
        raise ValueError('ambient database configuration is forbidden')
    result = {key: source[key] for key in required} | {'RELEASE_KIND': source['RELEASE_KIND']}
    if result['RELEASE_KIND'] == 'preview':
        if not re.fullmatch(r'[1-9][0-9]{0,8}', source.get('PREVIEW_PR', '')):
            raise ValueError('preview PR required')
        result['PREVIEW_PR'] = source['PREVIEW_PR']
    transport = source.get('ORACLE_PREVIEW_SSH_TRANSPORT', '')
    if transport:
        if (transport != 'cloudflare' or result['RELEASE_KIND'] != 'preview'
                or target != f'openqms-deploy@{MAC_PREVIEW_SSH_HOST}'):
            raise ValueError('Cloudflare SSH requires the dedicated Mac preview target')
        result['ORACLE_PREVIEW_SSH_TRANSPORT'] = transport
    shared_lease = source.get('ORACLE_SHARED_TEST_LEASE')
    if shared_lease:
        if result['RELEASE_KIND'] != 'preview' or not re.fullmatch('[0-9a-f]{32}', shared_lease):
            raise ValueError('invalid shared test lease')
        result['ORACLE_SHARED_TEST_LEASE'] = shared_lease
    if result['RELEASE_KIND'] == 'production':
        # ProxyCommand runs via a shell. Accept a DNS name only, never a command or URL.
        host = source.get('ORACLE_PRODUCTION_SSH_TUNNEL', '')
        label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
        if (len(host) > 253 or not re.fullmatch(rf'(?:{label}\.)+[a-z]{{2,63}}', host)
                or host == MAC_PREVIEW_SSH_HOST):
            raise ValueError('dedicated production SSH tunnel hostname required')
        result['ORACLE_PRODUCTION_SSH_TUNNEL'] = host
    return result


def revalidate(context):
    run(['/bin/bash', '-euo', 'pipefail', '-c', context['ORACLE_REVALIDATE_CMD']])


def ssh_args(context):
    args = ['ssh', '-i', context['ORACLE_SSH_KEY'], '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + context['ORACLE_KNOWN_HOSTS'], '-o', 'ConnectionAttempts=1', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    if context['RELEASE_KIND'] == 'production':
        # Keep the existing known_hosts identity. The proxy is the only network path.
        host = context['ORACLE_PRODUCTION_SSH_TUNNEL']
        args += ['-o', f'ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname {host}']
    elif context.get('ORACLE_PREVIEW_SSH_TRANSPORT') == 'cloudflare':
        args += ['-o', f'ProxyCommand=/usr/local/bin/cloudflared access ssh --hostname {MAC_PREVIEW_SSH_HOST}']
    return args


def remote_command(context, action):
    command = [context['RELEASE_KIND']]
    if context.get('ORACLE_SHARED_TEST_LEASE'):
        command += ['leased', context['ORACLE_SHARED_TEST_LEASE']]
    command.append(action)
    if context['RELEASE_KIND'] == 'preview':
        command.append(context['PREVIEW_PR'])
    command += [context['RELEASE_SHA'], context['manifest_hash'], context['controller_hash']]
    return command


class RemoteStepError(RuntimeError):
    pass


class RunnerStepError(RuntimeError):
    pass


@contextmanager
def runner_step(stage):
    try:
        yield
    except Exception:
        # Subprocess output and exception messages may include credentials.
        raise RunnerStepError(f'Oracle release stopped at runner {stage}') from None


def remote(context, action, *, data=None):
    command = remote_command(context, action)
    if action in {'identity', 'migrate', 'initialize', 'preflight', 'rollout'}:
        command.append(json.dumps(context['images'], separators=(',', ':')))
    try:
        return run(ssh_args(context) + [context['ORACLE_SSH_TARGET'], shlex.join(command)], data=data)
    except RemoteStepError:
        raise
    except RuntimeError as error:
        raise RemoteStepError(f'Oracle release stopped at remote {action}') from error


class LeaseBusy(ValueError):
    pass


def acquire_lease(context):
    command = remote_command(context, 'lock')
    process = subprocess.Popen(ssh_args(context) + [context['ORACLE_SSH_TARGET'], shlex.join(command)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    readable = select.select([process.stdout], [], [], 30)[0]
    if readable and process.stdout.readline() == b'locked\n':
        return process
    if readable:
        try:
            code = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        else:
            if code == 75:
                raise LeaseBusy('exclusive host deployment lease is busy')
            raise ValueError('exclusive host deployment lease unavailable')
    process.terminate()
    process.wait(timeout=10)
    raise ValueError('exclusive host deployment lease unavailable')


def wait_for_lease(context):
    # A shared test rollout can hold the existing host lock while a production
    # job starts. Production waits only when the shared mode has been enabled.
    if context['RELEASE_KIND'] != 'production' or os.environ.get('ORACLE_WAIT_FOR_DEPLOY_LEASE') != 'true':
        return acquire_lease(context)
    deadline = time.monotonic() + 90 * 60
    while True:
        try:
            return acquire_lease(context)
        except LeaseBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(15)


def test_environment(context):
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(('PG', 'LLM_', 'EMBEDDING_', 'ORACLE_', 'OPENQMS_')) or key in {'GH_TOKEN', 'GITHUB_TOKEN'} or key in {'DATABASE_URL', 'TEST_DATABASE_URL', 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'GITHUB_JOB', 'OPENQMS_TEST_RESOURCE_FILE', 'OPENQMS_SDK_WHEEL'}:
            env.pop(key, None)
    env.update(TEST_DATABASE_URL=context['test_url'], DATABASE_URL=context['test_url'], OPENQMS_TEST_RESOURCE_FILE=context['resource'], SECRET_KEY='release-check-only-not-production-secret', SDK_PYTHON_BIN=context['python'], PYTHON_BIN=context['python'])
    return env


def tracked_unchanged(context):
    # Candidate archive remains data: every deployable tracked byte/mode stays pinned.
    source = Path(context['source_root'])
    for line in Path(context['manifest']).read_text().splitlines():
        mode, digest, path = line.split(' ', 2)
        path = path.lstrip(' ')
        candidate = source / path
        if candidate.is_symlink() or not candidate.is_file() or sha256(candidate) != digest or (candidate.stat().st_mode & 0o777) != (0o755 if mode == '100755' else 0o644):
            raise ValueError('checked source changed during validation')


def phase(context, name):
    if name == 'identity':
        remote(context, 'verify')
        payload = json.loads(remote(context, 'identity'))
        sys.path.insert(0, str(TRUSTED / 'scripts'))
        from database_identity import DatabaseIdentity, resolve_live_identity
        if resolve_live_identity(context['target_url']) != DatabaseIdentity.from_json(json.dumps(payload)):
            raise ValueError('tunnel target does not match production runtime')
    elif name == 'migrate':
        phase(context, 'identity')
        remote(context, 'migrate')
    elif name == 'check':
        # Attest the exact successful unprivileged CI run. Candidate scripts must
        # never execute on a runner holding deployment credentials.
        revalidate(context)
        tracked_unchanged(context)
    elif name == 'initialize':
        if context['RELEASE_KIND'] != 'preview':
            raise ValueError('production initialization forbidden')
        phase(context, 'identity')
        remote(context, 'initialize')
    elif name == 'preflight':
        phase(context, 'identity')
        remote(context, 'preflight')
    elif name == 'rollout':
        revalidate(context)
        tracked_unchanged(context)
        phase(context, 'identity')
        remote(context, 'rollout')
    else:
        raise ValueError('invalid deployment phase')


def save(path, context):
    path.write_text(json.dumps(context))
    path.chmod(0o600)


def prepare_release_python(private):
    """Export locked libraries from BuildKit without forwarding the job environment."""
    build = private / 'dependency-input'
    build.mkdir(mode=0o700)
    for name in ('Dockerfile', 'requirements.lock'):
        source = TRUSTED / 'backend' / name
        if source.is_symlink() or not source.is_file():
            raise ValueError('trusted dependency input missing')
        shutil.copyfile(source, build / name)

    # Never send the checkout, candidate archive, SSH files or runner Docker config.
    home = private / 'builder-home'
    home.mkdir(mode=0o700)
    env = {'PATH': os.environ['PATH'], 'HOME': str(home)}
    venv = private / 'trusted-venv'
    run(['python3.11', '-I', '-m', 'venv', '--without-pip', str(venv)], env=env, cwd=build)
    site = venv / 'lib/python3.11/site-packages'
    run(['docker', 'buildx', 'build', '--target', 'release-dependencies',
         '--build-arg', 'PIP_INDEX_URL=https://pypi.org/simple',
         '--output', f'type=local,dest={site}', '.'], env=env, cwd=build)
    python = str(venv / 'bin/python')
    run([python, '-I', '-c', 'import alembic, asyncpg, psycopg, sqlalchemy'], env=env, cwd=build)
    return python


def create_test_database(context, private):
    nonce = secrets.token_hex(16)
    name = 'openqms-release-' + nonce
    password = secrets.token_hex(24)
    # Credentials travel only through the child environment; not process arguments/output.
    env = {'PATH': os.environ['PATH'], 'HOME': str(private / 'builder-home'), 'POSTGRES_PASSWORD': password}
    run(['docker', 'run', '-d', '--name', name, '--label', 'openqms.owner=' + nonce, '-e', 'POSTGRES_PASSWORD', '-e', 'POSTGRES_USER=qms_release', '-e', 'POSTGRES_DB=postgres', '-p', '127.0.0.1::5432', TEST_DATABASE_IMAGE], env=env)
    context['test_container'] = name
    context['test_owner'] = nonce
    info = json.loads(run(['docker', 'inspect', name]))[0]
    if info['Config']['Image'] != TEST_DATABASE_IMAGE or info['Config'].get('Labels', {}).get('openqms.owner') != nonce or not re.fullmatch(r'[0-9a-f]{64}', info['Id']):
        raise ValueError('test container ownership failed')
    mapping = info['NetworkSettings']['Ports']['5432/tcp']
    if len(mapping) != 1 or mapping[0]['HostIp'] != '127.0.0.1' or not re.fullmatch(r'[1-9][0-9]{0,4}', mapping[0]['HostPort']):
        raise ValueError('test database must bind only loopback')
    port = int(mapping[0]['HostPort'])
    context['test_container_id'] = info['Id']
    context['test_owner'] = nonce
    registration = private / 'test-resource.json'
    save(registration, dict(container=name, container_id=info['Id'], owner_nonce=nonce, image=TEST_DATABASE_IMAGE, host='127.0.0.1', port=port, test_database='qms_test', application_database='postgres'))
    context['resource'] = str(registration)
    context['test_url'] = f'postgresql+asyncpg://qms_release:{password}@127.0.0.1:{port}/qms_test'
    for _ in range(60):
        ready = subprocess.run(['docker', 'exec', name, 'pg_isready', '-U', 'qms_release', '-d', 'postgres'], capture_output=True)
        if ready.returncode == 0:
            break
        time.sleep(1)
    else:
        raise ValueError('test database did not become ready')
    run(['make', '--silent', '-C', context['test_root'], 'check-test-db', 'PYTHON_BIN=' + context['python']], env=test_environment(context))


def cleanup_test(context):
    if 'test_container_id' not in context:
        return
    info = json.loads(run(['docker', 'inspect', context['test_container']]))[0]
    if info['Id'] != context['test_container_id'] or info['Config'].get('Labels', {}).get('openqms.owner') != context['test_owner']:
        raise ValueError('test cleanup ownership changed')
    run(['docker', 'rm', '-f', '-v', context['test_container_id']])


def write_release_metadata(source, manifest, sha):
    # The private parent stays 0700. These two non-secret transport members
    # have the explicit file mode required by the receiving archive contract.
    for name, data in (('.release-manifest', manifest), ('.release-sha', (sha + '\n').encode('ascii'))):
        metadata = source / name
        metadata.write_bytes(data)
        metadata.chmod(0o644)


# Keep the standalone forced-command receiver independently bounded. Include
# release metadata in both counts and byte limits, even for empty source files.
MAX_FILES = 10_000
MAX_DIRS = 2_000
MAX_MEMBERS = 12_000
MAX_PATH = 512
MAX_DEPTH = 24
MAX_PATH_BYTES = 2 * 1024**2
MAX_FILE_BYTES = 256 * 1024**2
MAX_CONTENT = 320 * 1024**2
MAX_TAR = 384 * 1024**2
METADATA = ('.release-manifest', '.release-sha')


def check_inventory(entries):
    files = {}
    directories = set()
    total = path_bytes = 0
    for name, mode, oid, size in entries:
        parts = name.split('/')
        length = len(name.encode('utf-8'))
        if (length > MAX_PATH or len(parts) > MAX_DEPTH
                or any(part in ('', '.', '..', '.git') for part in parts)
                or any(ord(c) < 32 or ord(c) == 127 for c in name)
                or name in files or name in directories):
            raise ValueError('invalid release path')
        if len(parts) > 1 and name.rpartition('/')[0] not in directories:
            raise ValueError('unlisted release parent')
        path_bytes += length
        if mode == '040000':
            directories.add(name)
        else:
            if mode not in ('100644', '100755') or not 0 <= size <= MAX_FILE_BYTES:
                raise ValueError('unsupported release file')
            total += size
            files[name] = (mode, oid, size)
        if (len(files) > MAX_FILES or len(directories) > MAX_DIRS
                or len(directories) + len(files) > MAX_MEMBERS
                or path_bytes > MAX_PATH_BYTES or total > MAX_CONTENT):
            raise ValueError('release inventory limit exceeded')
    return files


def git_entries(stream):
    # Bound the NUL-delimited listing before decoding it, including one
    # arbitrarily long record. Git emits tree entries before their children.
    raw = stream.read(MAX_PATH_BYTES + MAX_MEMBERS * 96 + 1)
    if (len(raw) > MAX_PATH_BYTES + MAX_MEMBERS * 96 or not raw.endswith(b'\0')
            or raw.count(b'\0') + len(METADATA) > MAX_MEMBERS):
        raise ValueError('release tree listing limit exceeded')
    for row in raw[:-1].split(b'\0'):
        header, name = row.split(b'\t', 1)
        mode, kind, oid, size = header.decode('ascii').split()
        if (not re.fullmatch('[0-9a-f]{40}', oid) or name.decode() in METADATA
                or kind != ('tree' if mode == '040000' else 'blob')):
            raise ValueError('invalid release tree entry')
        yield name.decode(), mode, oid, 0 if kind == 'tree' else int(size)


@contextmanager
def git_output(command, *, stdin=None):
    with subprocess.Popen(['git', '--no-replace-objects', '-C', str(TRUSTED), *command],
                          stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc.stdout
        except BaseException:
            proc.kill()
            raise
        if proc.wait():
            raise RuntimeError('release object read failed')


def materialize(source, sha):
    # Read exact Git blobs instead of expanding an intermediate TAR or
    # applying candidate-controlled export attributes.
    with git_output(['ls-tree', '-r', '-t', '-l', '-z', sha]) as listing:
        entries = list(git_entries(listing))
    # Manifest rows contain a six-byte mode, one space, SHA256, two
    # spaces, the UTF-8 path and a newline. Reserve both transport files.
    manifest_size = sum(74 + len(name.encode()) for name, mode, _, _ in entries if mode != '040000')
    entries.extend([(METADATA[0], '100644', None, manifest_size), (METADATA[1], '100644', None, 41)])
    files = check_inventory(entries)
    with tempfile.TemporaryFile() as requests:
        for _, oid, _ in files.values():
            if oid:
                requests.write(oid.encode() + b'\n')
        requests.seek(0)
        with git_output(['cat-file', '--batch'], stdin=requests) as blobs:
            for name, (mode, oid, size) in files.items():
                if not oid:
                    continue
                if blobs.readline(128) != f'{oid} blob {size}\n'.encode():
                    raise ValueError('invalid release blob header')
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as output:
                    remaining = size
                    while remaining:
                        chunk = blobs.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError('truncated release blob')
                        output.write(chunk)
                        remaining -= len(chunk)
                if blobs.read(1) != b'\n':
                    raise ValueError('invalid release blob boundary')
                target.chmod(int(mode, 8) & 0o777)
            if blobs.read(1):
                raise ValueError('unexpected release blob')
    return files


class TarWriter:
    def __init__(self, output):
        self.output = output
        self.remaining = MAX_TAR

    def write(self, data):
        if len(data) > self.remaining:
            raise ValueError('release TAR limit exceeded')
        self.remaining -= len(data)
        return self.output.write(data)


def pack_release(source, files, payload):
    # No recursive walk. Only the pre-budgeted paths may enter this stream.
    with payload.open('xb') as output, tarfile.open(fileobj=TarWriter(output), mode='w|') as tar:
        for name, (mode, _, size) in files.items():
            path = source / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size or stat.S_IMODE(info.st_mode) != int(mode, 8) & 0o777:
                raise ValueError('release file changed before packing')
            entry = tarfile.TarInfo(name)
            entry.size = size
            entry.mode = stat.S_IMODE(info.st_mode)
            with path.open('rb') as data:
                tar.addfile(entry, data)


def deploy():
    with runner_step('configuration validation'):
        context = validate(os.environ)
    with runner_step('initial CI revalidation'):
        revalidate(context)  # No source material, target secrets or server mutation before eligibility.
    with tempfile.TemporaryDirectory(prefix='openqms-production-') as directory:
        private = Path(directory)
        private.chmod(0o700)
        with runner_step('source archive verification'):
            source = private / 'source'
            source.mkdir()
            sha = context['RELEASE_SHA']
            if run(['git', '-C', str(TRUSTED), 'rev-parse', sha + '^{commit}']).decode().strip() != sha:
                raise ValueError('release commit unavailable')
            files = materialize(source, sha)
            paths = b''.join(name.encode() + b'\0' for name in files if name not in METADATA)
            manifest = source / '.release-manifest'
            manifest_data = run([sys.executable, str(TRUSTED / 'scripts/check-release-tree.py'), 'create',
                                 '--root', str(source)], data=paths)
            write_release_metadata(source, manifest_data, sha)
        with runner_step('release archive packaging'):
            payload = private / 'release.tar'
            pack_release(source, files, payload)
            context['manifest_hash'] = sha256(manifest)
            context['manifest'] = str(manifest)
            controller = ''.join(f'{sha256(TRUSTED / name)}  {name}\n' for name in sorted(CONTROLLER_FILES))
            context['controller_hash'] = hashlib.sha256(controller.encode()).hexdigest()
            context['source_root'] = str(source)
        # Only trusted default-branch requirements/controllers execute on the
        # credentialed runner. Source archive is data for the isolated builder.
        context['test_root'] = str(TRUSTED)
        with runner_step('trusted Python setup'):
            context['python'] = prepare_release_python(private)
        tunnel = None
        lease = None
        release_completed = False
        try:
            with runner_step('isolated test database preparation'):
                create_test_database(context, private)  # Must succeed before any target schema mutation.
            with runner_step('pre-lock CI revalidation'):
                revalidate(context)
            with runner_step('host lock handshake'):
                lease = wait_for_lease(context)
            if os.environ.get('ORACLE_WAIT_FOR_DEPLOY_LEASE') == 'true':
                revalidate(context)
            with payload.open('rb') as stream:
                remote(context, 'stage', data=stream)
            remote(context, 'backup')  # Pins previous running image IDs before build retags.
            context['images'] = json.loads(remote(context, 'build'))
            credentials = json.loads(remote(context, 'credentials'))
            with socket.socket() as port_socket:
                port_socket.bind(('127.0.0.1', 0))
                tunnel_port = port_socket.getsockname()[1]
            forward_port = credentials.get('FORWARD_PORT', 5432)
            allowed_ports = {5432} if context['RELEASE_KIND'] == 'production' else {25432, 25433}
            if type(forward_port) is not int or forward_port not in allowed_ports:
                raise ValueError('invalid scoped tunnel endpoint')
            control_socket = private / 'ssh-control'
            # Forward-only connection executes no remote command and cannot bind publicly.
            tunnel = subprocess.Popen(ssh_args(context) + ['-N', '-o', 'ExitOnForwardFailure=yes', '-M', '-S', str(control_socket), '-L', f'127.0.0.1:{tunnel_port}:127.0.0.1:{forward_port}', context['ORACLE_SSH_TARGET']], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(30):
                if tunnel.poll() is not None:
                    raise ValueError('target tunnel failed')
                if control_socket.exists():
                    break
                time.sleep(1)
            else:
                raise ValueError('target tunnel not ready')
            context['target_url'] = f"postgresql+asyncpg://{quote(credentials['POSTGRES_USER'], safe='')}:{quote(credentials['POSTGRES_PASSWORD'], safe='')}@127.0.0.1:{tunnel_port}/{quote(credentials['POSTGRES_DB'], safe='')}"
            # Baseline deploy-release owns fixed sequencing. Copy its trusted controller,
            # and provide all phase commands explicitly; candidate deployment scripts never run.
            runner = private / 'runner'
            (runner / 'scripts').mkdir(parents=True)
            (runner / 'backend').mkdir()
            # Python locates pyvenv.cfg beside the invoked environment. Linking
            # only its executable loses that environment's installed packages.
            (runner / 'backend/.venv').symlink_to(private / 'trusted-venv', target_is_directory=True)
            for name in ('deploy-release.sh', 'check-distinct-databases.py', 'database_identity.py'):
                shutil.copy2(TRUSTED / 'scripts' / name, runner / 'scripts' / name)
            makefile = runner / 'Release.mk'
            makefile.write_text('deploy-release:\n\t@bash scripts/deploy-release.sh\n')
            context_file = private / 'context.json'
            save(context_file, context)
            command = shlex.join([context['python'], str(Path(__file__).resolve()), '--context', str(context_file), '--phase'])
            env = dict(os.environ, TENANT_MODE='single', DATABASE_URL=context['target_url'], TEST_DATABASE_URL=context['test_url'])
            for key, value in {'TARGET_IDENTITY_CMD': 'identity', 'MIGRATE_CMD': 'migrate', 'CHECK_CMD': 'check', 'PREFLIGHT_CMD': 'preflight', 'ROLLOUT_CMD': 'rollout'}.items():
                env[key] = command + ' ' + value
            if context['RELEASE_KIND'] == 'preview':
                env['INITIALIZE_CMD'] = command + ' initialize'
            else:
                env.pop('INITIALIZE_CMD', None)
            env.pop('TENANT_MIGRATE_CMD', None)
            run(['make', '--silent', '-f', str(makefile), '-C', str(runner), 'deploy-release'], env=env)
            print('Oracle release completed')
            release_completed = True
        finally:
            if tunnel is not None:
                tunnel.terminate()
                try:
                    tunnel.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    tunnel.kill()
                    tunnel.wait()
            if lease is not None:
                lease.stdin.close()
                try:
                    lease.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    lease.terminate()
                    lease.wait(timeout=10)
            try:
                with runner_step('isolated test database cleanup'):
                    cleanup_test(context)
            except RunnerStepError as error:
                if release_completed:
                    raise
                print(f'{error} (secondary failure)', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--context', type=Path)
    parser.add_argument('--phase', choices=('identity', 'migrate', 'check', 'initialize', 'preflight', 'rollout'))
    args = parser.parse_args()
    if args.context is not None and args.phase:
        if args.context.is_symlink() or args.context.stat().st_mode & 0o077:
            raise ValueError('private deployment context required')
        phase(json.loads(args.context.read_text()), args.phase)
    elif args.context is None and args.phase is None:
        deploy()
    else:
        raise ValueError('invalid deployment invocation')


if __name__ == '__main__':
    try:
        main()
    except (RunnerStepError, RemoteStepError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print('Oracle release failed outside a named stage', file=sys.stderr)
        raise SystemExit(1)
