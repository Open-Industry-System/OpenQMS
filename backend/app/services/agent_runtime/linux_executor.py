"""Linux sandbox launcher and bounded relay for the platform-owned worker."""

import base64
import hashlib
import http.client
import json
import os
import select
import subprocess
import time

MAX_RESPONSE = 1024 * 1024
MAX_LINE = 2 * MAX_RESPONSE
ROUTES = frozenset({'messages/claim', 'messages/ack', 'model/infer', 'finish'})
D4_CHECKPOINT = 'capa/d4/checkpoints'


def _config(request, port):
    config = json.loads(request)
    if (type(port) is not int or not 1 <= port <= 65535
            or not isinstance(config, dict)
            or config.get('api_origin') != f'http://127.0.0.1:{port}'):
        raise PermissionError('Controlled executor unavailable')
    values = [config.get('token'), config.get('tenant_slug')]
    if any(not isinstance(value, str) or not value
           or any(not 33 <= ord(char) <= 126 for char in value) for value in values):
        raise PermissionError('Controlled executor unavailable')
    token, tenant_slug = values
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'X-Tenant-ID': tenant_slug}
    return headers, config.get('profile') == 'model_d4_candidate_v1'


def _write(fd, value, deadline):
    pending = memoryview(value)
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
            raise TimeoutError
        pending = pending[os.write(fd, pending[:4096]):]


def _lines(fd, deadline):
    buffer = bytearray()
    while time.monotonic() < deadline:
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError
        chunk = os.read(fd, 4096)
        if not chunk:
            if buffer:
                raise PermissionError('Invalid sandbox relay frame')
            return
        buffer.extend(chunk)
        while (boundary := buffer.find(b'\n')) >= 0:
            if boundary > MAX_LINE:
                raise PermissionError('Invalid sandbox relay frame')
            line = bytes(buffer[:boundary])
            del buffer[:boundary + 1]
            yield line
        if len(buffer) > MAX_LINE:
            raise PermissionError('Invalid sandbox relay frame')
    raise TimeoutError


def _forward(line, port, headers, deadline, *, routes=ROUTES):
    path, body = json.loads(line)
    if not isinstance(path, str) or path not in routes or not isinstance(body, dict):
        raise PermissionError('Invalid sandbox relay request')
    if path == 'model/infer' and body != {'operation': 'agent'}:
        raise PermissionError('Invalid sandbox relay request')
    remaining = max(.01, deadline - time.monotonic())
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=remaining if path == 'model/infer' else min(30, remaining))
    try:
        connection.request('POST', '/api/agent/runtime/' + path, json.dumps(body), headers)
        response = connection.getresponse()
        payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise PermissionError('Platform relay response is too large')
        # The platform response is forwarded as data, never as relay control.
        result = json.loads(payload) if response.status == 200 else None
        return json.dumps([response.status, result], separators=(',', ':')).encode() + b'\n'
    finally:
        connection.close()


def run(approval, runner, *, platform_port, request, timeout):
    headers, d4 = _config(request, platform_port)
    artifact = approval.artifact.read_bytes()
    if hashlib.sha256(artifact).hexdigest() != approval.artifact_sha256 or len(artifact) > MAX_RESPONSE:
        raise PermissionError('Controlled executor unavailable')
    return _run(approval, runner, artifact, timeout, port=platform_port, headers=headers, d4=d4)


def verify_sandbox(approval, runner):
    if _run(approval, runner, b'', 5).returncode != 0:
        raise PermissionError('Could not establish Linux sandbox')


def _run(approval, runner, artifact, timeout, *, port=None, headers=None, d4=False):
    bootstrap = json.dumps({'artifact': base64.b64encode(artifact).decode(),
                            'digest': hashlib.sha256(artifact).hexdigest(), 'd4': d4}).encode() + b'\n'
    routes = ROUTES | {D4_CHECKPOINT} if d4 else ROUTES
    deadline = time.monotonic() + timeout
    command = [str(approval.interpreter), '-I', '-S', '-B', '-c', runner.decode('utf-8')]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          cwd='/', env={'LANG': 'C', 'LC_ALL': 'C'}, close_fds=True) as child:
        try:
            input_fd, output_fd = child.stdin.fileno(), child.stdout.fileno()
            lines = _lines(output_fd, deadline)
            _write(input_fd, bootstrap, deadline)
            if next(lines, None) != b'ready':
                raise PermissionError('Could not establish Linux sandbox')
            for line in lines:
                if headers is None:
                    raise PermissionError('Unexpected sandbox probe response')
                reply = _forward(line, port, headers, deadline, routes=routes)
                if len(reply) > MAX_LINE:
                    raise PermissionError('Platform relay response is too large')
                _write(input_fd, reply, deadline)
            code = child.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    return subprocess.CompletedProcess(command[:1], code, b'', b'')
