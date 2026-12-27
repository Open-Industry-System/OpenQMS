#!/usr/bin/env python3
"""Root-installed receiver for a dedicated forced-command production SSH key."""
from contextlib import contextmanager
import ctypes
import fcntl
import json
import hashlib
import importlib.util
import os
from pathlib import Path, PurePosixPath
import signal
import select
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True

def interrupted(signum, frame):
    raise RuntimeError('deployment SSH channel interrupted')

for _signal in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(_signal, interrupted)

BASE = Path('/var/lib/openqms-releases')
INSTALLED = Path('/usr/local/lib/openqms/oracle-production')
SHARED_ROOT = Path('/usr/local/lib/openqms')
SHARED_MODE = Path('/var/lib/openqms-shared-test')


def command(value):
    parts = shlex.split(value)
    if not parts or parts[0] not in {'production', 'preview'}:
        raise ValueError('unsupported deployment kind')
    kind = parts.pop(0)
    pr = None
    if kind == 'preview':
        if len(parts) < 2 or not re.fullmatch(r'[1-9][0-9]{0,8}', parts[1]):
            raise ValueError('invalid preview identity')
        pr = parts.pop(1)
    if len(parts) not in (4, 5) or parts[0] not in {'lock', 'stage', 'verify', 'backup', 'build', 'identity', 'credentials', 'migrate', 'initialize', 'preflight', 'rollout'}:
        raise ValueError('unsupported deployment command')
    if parts[0] == 'initialize' and kind != 'preview':
        raise ValueError('production initialization forbidden')
    if not re.fullmatch(r'[0-9a-f]{40}', parts[1]) or any(not re.fullmatch(r'[0-9a-f]{64}', item) for item in parts[2:4]):
        raise ValueError('invalid deployment identity')
    if (parts[0] in {'identity', 'migrate', 'initialize', 'preflight', 'rollout'}) != (len(parts) == 5):
        raise ValueError('invalid command arguments')
    return kind, pr, parts


LOCK = Path('/run/lock/openqms-deploy.lock')
LEASE = Path('/run/lock/openqms-deploy-lease.json')
OPERATION = Path('/run/lock/openqms-operation.lock')


def lease_identity(kind, pr, parts):
    return [kind, pr, *parts[1:4]]


class LeaseBusy(BlockingIOError):
    pass


def hold_lock(identity, authorize=None):
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LeaseBusy('deployment lease held by another operation') from error
        if authorize is not None:
            authorize()
        LEASE.write_text(json.dumps({'identity': identity, 'pid': os.getpid()}))
        LEASE.chmod(0o600)
        try:
            print('locked', flush=True)
            # Lifetime is the authenticated SSH channel, not a timeout or detached lock.
            while sys.stdin.buffer.read(1):
                pass
        finally:
            LEASE.unlink(missing_ok=True)


def require_lease(identity):
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lease = json.loads(LEASE.read_text())
            if lease['identity'] != identity:
                raise ValueError('deployment lease identity differs')
            os.kill(lease['pid'], 0)
            return
        raise ValueError('active deployment lease required')


def check_ownership(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError('controller installation missing')
    for path in [root, *root.rglob('*')]:
        if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError('controller must be root-owned and immutable to deployment account')


def installed(kind, root=None):
    root = INSTALLED if root is None else root
    check_ownership(root)
    filename = 'oracle-production-remote.py' if kind == 'production' else 'oracle-preview-remote.py'
    spec = importlib.util.spec_from_file_location('trusted_oracle_remote', root / 'scripts' / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fetch_controller(repo, target):
    # Only the host chooses the repository and ref. Never check out the PR,
    # inherit Git configuration, follow redirects, or run repository hooks.
    def git(*args):
        return subprocess.check_output(
            ['/usr/bin/git', '-c', 'http.followRedirects=false', *args],
            cwd=repo, env={'PATH': '/usr/bin:/bin', 'HOME': str(repo),
                           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'},
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)

    git('init', '--bare', '--template=')
    git('fetch', '--no-tags', '--depth=1', '--no-recurse-submodules',
        'https://github.com/Open-Industry-System/OpenQMS.git', 'refs/heads/main')
    tree = {}
    for row in git('ls-tree', '-rz', 'FETCH_HEAD').split(b'\0'):
        if row:
            meta, path = row.split(b'\t', 1)
            tree[path] = meta.split()

    def blob(name):
        mode, kind, oid = tree[name.encode()]
        if mode not in (b'100644', b'100755') or kind != b'blob':
            raise ValueError('regular controller file required')
        return git('cat-file', 'blob', oid)

    names = blob('scripts/oracle-controller-files.txt').decode('ascii').splitlines()
    if not names or names != sorted(set(names)):
        raise ValueError('invalid controller file list')
    for name in names:
        if name == 'controller.sha256' or not all(
                re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', part) for part in name.split('/')):
            raise ValueError('invalid controller path')
        data = blob(name)
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o644)
    (target / 'controller.sha256').write_bytes(controller_manifest(target))


def exchange_controller(staged):
    # Both directories are on the same Linux filesystem. Keep the previous
    # bundle at the staging path even if the SSH connection drops at commit.
    libc = ctypes.CDLL(None, use_errno=True)
    at_fdcwd, rename_exchange = -100, 2
    if libc.renameat2(at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(INSTALLED), rename_exchange):
        raise OSError(ctypes.get_errno(), 'controller exchange failed')


def controller_manifest(root):
    manifest = root / 'controller.sha256'
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p != manifest)
    return ''.join(f'{hashlib.sha256((root / name).read_bytes()).hexdigest()}  {name}\n' for name in files).encode()


def controller_digest(root):
    check_ownership(root)
    contents = controller_manifest(root)
    if not contents or contents != (root / 'controller.sha256').read_bytes():
        raise ValueError('installed controller integrity check failed')
    return hashlib.sha256(contents).hexdigest()


def synchronize_controller(expected, identity):
    if controller_digest(INSTALLED) == expected:
        return
    parent = INSTALLED.parent
    staged = Path(tempfile.mkdtemp(prefix='oracle-production.previous.', dir=parent))
    try:
        with tempfile.TemporaryDirectory(dir=parent) as repo:
            fetch_controller(repo, staged)
        if controller_digest(staged) != expected:
            raise ValueError('controller does not match current main')
        # Resolve imports from the new tree before committing either role.
        installed('preview', staged)
        installed('production', staged)
        require_lease(identity)
    except Exception:
        shutil.rmtree(staged)
        raise
    try:
        exchange_controller(staged)
    except OSError:
        shutil.rmtree(staged)
        raise


# This forced-command entry point is installed independently of the controller.
# Bound the wire representation, not just the sum of regular-file sizes.
MAX_RAW_BYTES = 384 * 1024 * 1024
MAX_CONTENT_BYTES = 320 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 12_000
MAX_FILES = 10_000
MAX_DIRS = 2_000
MAX_DEPTH = 24
MAX_PATH_BYTES = 512
MAX_PATH_TOTAL = 2 * 1024 * 1024


def check_preview_reserve(root):
    # Leave room for production even if every member consumes a partial block.
    # The host filesystem's preview quota remains authoritative under concurrency.
    stats = os.statvfs(root)
    entries = MAX_FILES + MAX_DIRS
    required = MAX_CONTENT_BYTES + entries * stats.f_frsize + 512 * 1024 * 1024
    if stats.f_bavail * stats.f_frsize < required or stats.f_favail < entries + 4096:
        raise ValueError('insufficient preview filesystem reserve')


def pax_path(data):
    # Only the two extensions used by Python's PAX writer are allowed. Never
    # pass arbitrary extended headers (including sparse maps) to the extractor.
    values = {}
    while data:
        prefix, sep, _ = data.partition(b' ')
        if not sep or len(prefix) > 4 or not prefix.isdigit():
            raise ValueError('invalid archive metadata')
        length = int(prefix)
        if not 5 <= length <= len(data) or data[length - 1:length] != b'\n':
            raise ValueError('invalid archive metadata')
        key, sep, value = data[len(prefix) + 1:length - 1].partition(b'=')
        if not sep or not value or key not in (b'path', b'mtime') or key in values:
            raise ValueError('invalid archive metadata')
        if key == b'mtime' and not re.fullmatch(rb'-?[0-9]{1,20}(?:\.[0-9]{1,20})?', value):
            raise ValueError('invalid archive timestamp')
        values[key] = value.decode('utf-8')
        data = data[length:]
    return values.get(b'path')


def receive_source(stream, source):
    # Parse fixed-size headers with the standard library. tarfile.open() can
    # read an entire extended header before yielding the first logical member.
    remaining = MAX_RAW_BYTES

    def read(size):
        nonlocal remaining
        if size > remaining:
            raise ValueError('archive raw limit exceeded')
        data = stream.read(size)
        if len(data) != size:
            raise ValueError('truncated archive')
        remaining -= size
        return data

    def header(block):
        try:
            return tarfile.TarInfo.frombuf(block, 'utf-8', 'strict')
        except tarfile.HeaderError as exc:
            raise ValueError('invalid archive header') from exc

    seen = set()
    directories = set()
    files = path_bytes = total = 0
    while True:
        block = read(512)
        if not any(block):
            # Require two terminators and count all trailing record padding.
            if any(read(512)):
                raise ValueError('invalid archive terminator')
            while tail := stream.read(min(64 * 1024, remaining + 1)):
                remaining -= len(tail)
                if remaining < 0 or any(tail):
                    raise ValueError('invalid or excessive archive padding')
            return

        if len(seen) >= MAX_MEMBERS:
            raise ValueError('archive member limit exceeded')
        entry = header(block)
        override = None
        if entry.type == tarfile.XHDTYPE:
            if not 0 < entry.size <= 4096:
                raise ValueError('archive metadata limit exceeded')
            override = pax_path(read(entry.size))
            read(-entry.size % 512)
            entry = header(read(512))
        name = override or entry.name
        if entry.isdir():
            name = name.removesuffix('/')
        path = PurePosixPath(name)
        size = len(name.encode('utf-8'))
        if (not path.parts or path.is_absolute() or '..' in path.parts or '.git' in path.parts
                or path.as_posix() != name or any(ord(c) < 32 or ord(c) == 127 for c in name)
                or name in seen or size > MAX_PATH_BYTES or len(path.parts) > MAX_DEPTH):
            raise ValueError('invalid or excessive archive path')
        seen.add(name)
        # Charge shared parents once even when they only exist implicitly.
        for parent in path.parents[:-1]:
            if parent not in directories:
                path_bytes += len(parent.as_posix().encode('utf-8'))
                directories.add(parent)
        if path not in directories:
            path_bytes += size
        if entry.isdir():
            directories.add(path)
            if entry.size:
                raise ValueError('invalid archive directory')
        elif (entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                or entry.mode not in (0o644, 0o755) or not 0 <= entry.size <= MAX_FILE_BYTES):
            raise ValueError('archive file contract failed')
        else:
            files += 1
            total += entry.size
        if (len(directories) > MAX_DIRS or files > MAX_FILES or total > MAX_CONTENT_BYTES
                or len(directories) + files > MAX_MEMBERS or path_bytes > MAX_PATH_TOTAL
                or entry.size + (-entry.size % 512) > remaining):
            raise ValueError('archive resource limit exceeded')

        target = source / path
        if entry.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as output:
            left = entry.size
            while left:
                chunk = read(min(left, 64 * 1024))
                output.write(chunk)
                left -= len(chunk)
        read(-entry.size % 512)
        target.chmod(entry.mode)


def stage(parts, factory, base):
    _, sha, manifest_hash, controller_hash = parts
    releases = base / 'releases'
    if BASE.is_symlink() or base.is_symlink() or releases.is_symlink():
        raise ValueError('unsafe release root')
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base != BASE:
        check_preview_reserve(releases)
    temporary = Path(tempfile.mkdtemp(prefix='.stage-', dir=releases))
    try:
        source = temporary / 'source'
        source.mkdir()
        receive_source(sys.stdin.buffer, source)
        shutil.copytree(INSTALLED, temporary / 'control')
        # Verify using exactly the uploaded source and the root-installed control files.
        release = factory(sha, manifest_hash, controller_hash)
        original = release.root
        release.root, release.source, release.control = temporary, source, temporary / 'control'
        release.verify()
        if original.exists():
            existing = factory(sha, manifest_hash, controller_hash)
            existing.verify()
        else:
            temporary.rename(original)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def shared_modules():
    # The queue is installed beside the controller. The queue source never
    # comes from the staged PR, and it is outside the production manifest.
    files = ('oracle-shared-test-remote.py', 'shared-test-queue.py')
    modules = []
    for name in files:
        path = SHARED_ROOT / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('invalid trusted shared-test control file')
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules[0], modules[1].Queue


def shared_mode():
    # A malformed or dangling mode path must not re-enable legacy publication.
    return SHARED_MODE.exists() or SHARED_MODE.is_symlink()


@contextmanager
def shared_locks():
    with open(LOCK, 'a') as lock, open(OPERATION, 'a') as operation:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def shared_request():
    remote, queue_type = shared_modules()
    if not remote.enabled():
        raise ValueError('shared-test mode unavailable')
    request = remote.read_request(sys.stdin.buffer)
    os.umask(0o077)
    if request['action'] == 'prepare-d4':
        result = remote.prepare_d4(request, lambda: installed('preview'), queue_type, shared_locks)
    else:
        with shared_locks():
            result = remote.run(request, installed('preview'), queue_type)
    print(json.dumps(result), flush=True)


def main():
    # ROLE is fixed by root-owned authorized_keys; the client cannot select it.
    if len(sys.argv) != 3 or sys.argv[1] not in {'production', 'preview'}:
        raise ValueError('forced SSH role required')
    role, original = sys.argv[1:]
    words = shlex.split(original)
    if not words or words[0] != role:
        raise ValueError('cross-role deployment forbidden')
    if words == ['preview', 'queue']:
        shared_request()
        return
    if len(words) == 3 and words[:2] == ['preview', 'cleanup']:
        if not re.fullmatch(r'[1-9][0-9]{0,8}', words[2]):
            raise ValueError('invalid cleanup PR')
        with LOCK.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            operation = OPERATION.open('a')
            fcntl.flock(operation, fcntl.LOCK_EX)
            if shared_mode():
                remote, queue_type = shared_modules()
                remote.guard_legacy_cleanup(queue_type, words[2])
            print('READY', flush=True)
            if not select.select([sys.stdin], [], [], 120)[0] or sys.stdin.readline().strip() != 'CLEANUP':
                raise ValueError('fresh local cleanup confirmation required')
            module = installed('preview')
            module.helper.cleanup(words[2])
        return
    shared = role == 'preview' and shared_mode()
    lease = None
    if role == 'preview' and words[1:2] == ['leased']:
        if not shared or len(words) < 4 or not re.fullmatch('[0-9a-f]{32}', words[2]):
            raise ValueError('invalid shared-test deployment command')
        lease = words[2]
        original = shlex.join([role, *words[3:]])
    elif shared:
        raise ValueError('shared-test deployments require the queue lease')
    kind, pr, parts = command(original)
    identity = lease_identity(kind, pr, parts)
    authorize = None
    if shared:
        remote, queue_type = shared_modules()
        identity.append(lease)

        def authorize():
            remote.require_deploying(queue_type, pr, parts[1], lease)

    if parts[0] == 'lock':
        hold_lock(identity, authorize)
        return
    require_lease(identity)
    with OPERATION.open('a') as operation:
        fcntl.flock(operation, fcntl.LOCK_EX)
        require_lease(identity)
        if authorize is not None:
            authorize()
        if parts[0] == 'stage':
            try:
                synchronize_controller(parts[3], identity)
            except Exception:
                print('trusted controller sync failed', file=sys.stderr)
                raise
        dispatch(kind, pr, parts, shared_lease=lease)


def dispatch(kind, pr, parts, *, shared_lease=None):
    module = installed(kind)
    if kind == 'production':
        factory, base = module.Release, BASE
    else:
        factory = lambda sha, manifest, controller: module.PreviewRelease(
            pr, sha, manifest, controller, shared_lease=shared_lease
        )
        base = module.release_base(pr, shared_lease)
    if parts[0] == 'stage':
        stage(parts, factory, base)
        return
    release = factory(parts[1], parts[2], parts[3])
    import json
    action = parts[0]
    if kind == 'preview' and action == 'rollout':
        result = release.rollout(json.loads(parts[4]), publish_route=shared_lease is None)
    else:
        result = getattr(release, action)(json.loads(parts[4])) if len(parts) == 5 else getattr(release, action)()
    if result is not None:
        print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except LeaseBusy:
        print('deployment lease temporarily busy', file=sys.stderr)
        raise SystemExit(75)
    except Exception:
        print('production deployment rejected', file=sys.stderr)
        raise SystemExit(1)
