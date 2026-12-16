"""OpenQMS internal Chat Completions and embeddings gateway. No request logging."""
from collections import deque
import hmac
from http import client, server
import json
import os
from pathlib import Path
import stat
import threading
import time

CHAT = '/v1/chat/completions'
EMBED = '/v1/embeddings'
KEY = Path('/run/model-credentials/openai.key')
MAX_INPUT = 512 * 1024
MAX_OUTPUT = 2 * 1024 * 1024


def credential():
    with os.fdopen(os.open(KEY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or info.st_size > 1024):
            raise ValueError('unsafe credential')
        key = stream.read(1025).rstrip(b'\n')
        if not 20 <= len(key) <= 1024 or any(b < 33 or b > 126 for b in key):
            raise ValueError('invalid credential')
        return key


def normalize(path, data):
    if not isinstance(data, dict):
        raise ValueError
    if path == EMBED:
        if (data.keys() - {'model', 'input', 'dimensions', 'encoding_format'}
                or data.get('model') != 'text-embedding-3-small'
                or data.get('dimensions', 1536) != 1536
                or data.get('encoding_format', 'float') not in ('float', 'base64')):
            raise ValueError
        texts = data.get('input')
        if (not isinstance(texts, list) or not 1 <= len(texts) <= 64
                or not all(isinstance(text, str) and text.strip() for text in texts)):
            raise ValueError
        return data

    if (path != CHAT or data.keys() - {'model', 'messages', 'tools', 'response_format', 'reasoning_effort'}
            or data.get('reasoning_effort', 'none') != 'none'
            or data.get('model') != 'gpt-6.1-terra'):
        raise ValueError
    if 'response_format' in data and data['response_format'] != {'type': 'json_object'}:
        raise ValueError
    messages = data.get('messages')
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise ValueError
    for message in messages:
        if (not isinstance(message, dict) or message.keys() - {'role', 'content', 'tool_calls', 'tool_call_id', 'name'}
                or message.get('role') not in ('system', 'developer', 'user', 'assistant', 'tool')
                or not (isinstance(message.get('content'), str) or
                        (message.get('content') is None and message.get('tool_calls')))):
            raise ValueError
    tools = data.get('tools', [])
    if not isinstance(tools, list) or not all(isinstance(t, dict) and t.get('type') == 'function' for t in tools):
        raise ValueError
    return dict(data, store=False, reasoning_effort='none', max_completion_tokens=4096)


def upstream(path, body, key):
    # Never forward client headers, follow redirects, or return provider error details.
    connection = client.HTTPSConnection('api.openai.com', timeout=35)
    try:
        connection.request('POST', path, body, {'Content-Type': 'application/json',
                                                'Authorization': b'Bearer ' + key})
        with connection.getresponse() as response:
            if response.status != 200:
                return (429 if response.status == 429 else 502), b'{}'
            result = response.read(MAX_OUTPUT + 1)
            if len(result) > MAX_OUTPUT or key in result:
                return 502, b'{}'
            return 200, result
    finally:
        connection.close()


class Gateway(server.ThreadingHTTPServer):
    request_queue_size = 16

    def __init__(self, address, token):
        if len(token) != 64:
            raise ValueError('missing internal token')
        self.bearer = b'Bearer ' + token
        self.attempts = deque()
        self.lock = threading.Lock()
        super().__init__(address, Handler)

    def reserve(self):
        with self.lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0] <= now - 60:
                self.attempts.popleft()
            if len(self.attempts) >= 20:
                return False
            self.attempts.append(now)
            return True

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(8)
        return sock, address

    def handle_error(self, *_):
        pass


class Handler(server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body=b'{}'):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/healthz':
            return self.reply(200)
        if self.path != '/readyz':
            return self.reply(404)
        try:
            credential()
        except (OSError, ValueError):
            return self.reply(503)
        self.reply(200)

    def do_POST(self):
        if self.path not in (CHAT, EMBED):
            return self.reply(404)
        auth = self.headers.get_all('Authorization', [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), self.server.bearer):
            return self.reply(401)
        lengths = self.headers.get_all('Content-Length', [])
        if ('Transfer-Encoding' in self.headers or len(lengths) != 1 or not lengths[0].isascii()
                or not lengths[0].isdigit() or len(lengths[0]) > 6 or not 0 < int(lengths[0]) <= MAX_INPUT
                or self.headers.get_content_type() != 'application/json'):
            return self.reply(400)
        try:
            data = normalize(self.path, json.loads(self.rfile.read(int(lengths[0]))))
            body = json.dumps(data, allow_nan=False).encode()
        except (ValueError, TypeError, RecursionError):
            return self.reply(400)
        try:
            key = credential()
        except (OSError, ValueError):
            return self.reply(503)
        if not self.server.reserve():
            return self.reply(429)
        try:
            result = upstream(self.path, body, key)
        except (OSError, client.HTTPException):
            return self.reply(502)
        self.reply(*result)


if __name__ == '__main__':
    with Gateway(('', 18564), os.environ.pop('MODEL_RELAY_TOKEN').encode()) as gateway:
        gateway.serve_forever()
