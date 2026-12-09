"""Trusted -I -S bootstrap for a worker with only inherited pipes."""

import base64
import ctypes
import errno
import hashlib
import importlib
import json
import os
import platform
import resource
import sys


class LandlockRuleset(ctypes.Structure):
    _fields_ = [('handled_access_fs', ctypes.c_uint64)]


def restrict_files():
    # Landlock syscall numbers apply to the two supported Linux architectures.
    if platform.machine() not in {'x86_64', 'aarch64'} or os.geteuid() == 0:
        raise PermissionError
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise PermissionError
    if libc.syscall(444, None, 0, 1) < 3:  # LANDLOCK_CREATE_RULESET_VERSION
        raise PermissionError
    # Handle all ABI 3 filesystem rights. No path is granted.
    rules = LandlockRuleset((1 << 15) - 1)
    fd = libc.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0)
    if fd < 0:
        raise PermissionError
    try:
        if libc.syscall(446, fd, 0) != 0:
            raise PermissionError
    finally:
        os.close(fd)


def restrict_syscalls(lib):
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not context:
        raise PermissionError
    try:
        calls = (
            'read', 'write', 'close', 'brk', 'mmap', 'munmap', 'mprotect', 'mremap',
            'madvise', 'futex', 'clock_gettime', 'clock_nanosleep', 'nanosleep',
            'rt_sigreturn', 'exit', 'exit_group', 'getrandom',
        )
        for call in calls:
            number = lib.seccomp_syscall_resolve_name(call.encode('ascii'))
            if number < 0 or lib.seccomp_rule_add(context, 0x7FFF0000, number, 0) != 0:
                raise PermissionError
        if lib.seccomp_load(context) != 0:
            raise PermissionError
    finally:
        lib.seccomp_release(context)


def exchange(path, body):
    sys.stdout.buffer.write(json.dumps([path, body], ensure_ascii=True).encode() + b'\n')
    sys.stdout.buffer.flush()
    line = sys.stdin.buffer.readline(2 * 1024 * 1024 + 1)
    if not line.endswith(b'\n'):
        raise RuntimeError('Platform relay closed')
    return json.loads(line)


def main():
    boot = json.loads(sys.stdin.buffer.readline(3 * 1024 * 1024 + 1))
    artifact = base64.b64decode(boot['artifact'], validate=True)
    if hashlib.sha256(artifact).hexdigest() != boot['digest']:
        raise PermissionError
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 ** 2, 256 * 1024 ** 2))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    # The bundled worker needs these standard modules after filesystem access is closed.
    for name in ('http.client', 'time', 'urllib.parse'):
        importlib.import_module(name)
    # Load libseccomp before denying filesystem access.
    libseccomp = ctypes.CDLL('libseccomp.so.2')
    restrict_files()
    restrict_syscalls(libseccomp)
    sys.stdout.buffer.write(b'ready\n')
    sys.stdout.buffer.flush()
    namespace = {'__name__': '__main__', '__openqms_exchange__': exchange, '__openqms_d4__': boot['d4']}
    exec(compile(artifact, '<controlled-plugin>', 'exec'), namespace)


if __name__ == '__main__':
    try:
        main()
    except BaseException as exc:
        # Never expose worker diagnostics or business data.
        code = exc.code if isinstance(exc, SystemExit) and type(exc.code) is int else 1
        os._exit(0 if code == 0 else 1)
