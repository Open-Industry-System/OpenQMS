"""Lease-scoped OpenAI Responses relay. The upstream key stays off the application network."""
import argparse
import hmac
from http import client, server
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import ssl
import time

MODEL = 'gpt-6.1-terra'
ENDPOINT = '/v1/responses'
ORIGIN = 'api.openai.com'
LIMIT = 512 * 1024
TOOLS = ({'read_inputs', 'request_supplement', 'save_candidate'},
         {'read_d4', 'query_source', 'request_supplement', 'save_proposal'})


def request_body(data):
    fields = {'model', 'input', 'tools', 'store', 'include', 'reasoning', 'text'}
    if (not isinstance(data, dict) or set(data) != fields or data['model'] != MODEL
            or data['store'] is not False or data['include'] != ['reasoning.encrypted_content']
            or data['reasoning'] != {'effort': 'medium'} or data['text'] != {'verbosity': 'medium'}):
        raise ValueError('unsupported Responses request')
    tools = data['tools']
    if (not isinstance(tools, list) or not 1 <= len(tools) <= 4
            or any(not isinstance(t, dict) or t.keys() != {'type', 'name', 'description', 'parameters', 'strict'}
                   or t['type'] != 'function' or t['strict'] is not False for t in tools)):
        raise ValueError('invalid tools')
    names = {t['name'] for t in tools}
    if names not in TOOLS or len(names) != len(tools):
        raise ValueError('unexpected tools')
    items = data['input']
    if not isinstance(items, list) or not 1 <= len(items) <= 64:
        raise ValueError('invalid input')
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('invalid input item')
        kind = item.get('type')
        if kind is None and item.keys() == {'role', 'content'}:
            valid = item['role'] in ('system', 'developer', 'user', 'assistant') and isinstance(item['content'], str)
        elif kind == 'function_call_output' and item.keys() == {'type', 'call_id', 'output'}:
            valid = isinstance(item['output'], str) and isinstance(item['call_id'], str)
        elif kind == 'function_call':
            valid = (item.keys() <= {'id','type','name','arguments','call_id','status'}
                     and item.get('name') in names and isinstance(item.get('arguments'), str))
        elif kind == 'reasoning':
            valid = (item.keys() <= {'id','type','encrypted_content','summary','status'}
                     and isinstance(item.get('encrypted_content'), str))
        elif kind == 'message':
            valid = (item.keys() <= {'id','type','role','content','status','phase'}
                     and item.get('role') == 'assistant' and isinstance(item.get('content'), list)
                     and all(isinstance(part, dict) and part.get('type') in ('output_text','refusal')
                             for part in item['content']))
        else:
            valid = False
        if not valid:
            raise ValueError('unsupported input item')
    return json.dumps(dict(data, max_output_tokens=8192), allow_nan=False).encode()


class OpenAIConnection(client.HTTPSConnection):
    def __init__(self, address):
        super().__init__(ORIGIN, timeout=35, context=ssl.create_default_context())
        self.address = str(ipaddress.ip_address(address))

    def connect(self):
        sock = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=ORIGIN)
        except BaseException:
            sock.close()
            raise


class Relay(server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != '/healthz':
            return self.reply(404)
        if self.server.expires <= time.time():
            return self.reply(503)
        return self.reply(200, b'{"status":"ok"}')

    def do_POST(self):
        if self.path != ENDPOINT:
            return self.reply(404)
        if self.server.expires <= time.time():
            return self.reply(403)
        supplied = self.headers.get_all('Authorization', [])
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), self.server.bearer):
            return self.reply(401)
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not lengths[0].isascii()
                or not lengths[0].isdigit() or len(lengths[0]) > 6 or not 0 < int(lengths[0]) <= LIMIT
                or self.headers.get_content_type() != 'application/json'):
            return self.reply(400)
        try:
            body = request_body(json.loads(self.rfile.read(int(lengths[0]))))
        except (ValueError, TypeError, RecursionError) as exc:
            allowed = {'unsupported Responses request','invalid tools','unexpected tools','invalid input',
                       'invalid input item','unsupported input item'}
            reason = str(exc) if type(exc) is ValueError and str(exc) in allowed else 'invalid JSON or shape'
            print('R6 Responses rejected:', reason, flush=True)
            return self.reply(400)
        # Single-threaded server. A fresh socket cannot replenish the lease budget.
        # Reserve durably before sending, including failed and uncertain requests.
        count = os.fstat(self.server.counter).st_size
        if count >= 120 or self.server.expires <= time.time():
            return self.reply(429)
        os.write(self.server.counter, b'.')
        os.fsync(self.server.counter)
        conn = OpenAIConnection(self.server.address)
        try:
            conn.request('POST', ENDPOINT, body=body, headers={
                'Content-Type':'application/json', 'Authorization': self.server.upstream})
            with conn.getresponse() as response:
                status = response.status
                result = response.read(LIMIT + 1) if status == 200 else b''
            if status != 200 or len(result) > LIMIT:
                print('R6 Responses upstream status:', status, flush=True)
                return self.reply(429 if status == 429 else 502)
            self.reply(200, result)
        except (OSError, client.HTTPException):
            print('R6 Responses transport unavailable', flush=True)
            self.reply(502)
        finally:
            conn.close()

    def reply(self, status, body=b'{}'):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class UnixHTTP(socketserver.UnixStreamServer):
    def get_request(self):
        stream, address = super().get_request()
        stream.settimeout(8)
        return stream, address

    def handle_error(self, request, client_address):
        pass  # Never log model contents or credentials.


def serve(directory, socket_path, budget_path):
    expires = int((directory / 'expires').read_text())
    if not time.time() < expires <= time.time() + 72 * 3600:
        raise ValueError('invalid relay lifetime')
    address = str(ipaddress.ip_address((directory / 'address').read_text().strip()))
    bearer = (directory / 'client').read_text().strip()
    upstream = (directory / 'upstream').read_text().strip()
    if len(bearer) < 32 or not upstream or hmac.compare_digest(bearer, upstream):
        raise ValueError('missing independent relay credentials')
    counter = os.open(budget_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    bound = None
    try:
        # The supervisor owns the private socket directory and its cleanup.
        with UnixHTTP(str(socket_path), Relay) as http:
            bound = socket_path.lstat()
            os.chmod(socket_path, 0o660)
            http.counter, http.address, http.expires = counter, address, expires
            http.bearer, http.upstream = ('Bearer ' + bearer).encode(), 'Bearer ' + upstream
            http.timeout = 1
            while time.time() < expires:
                http.handle_request()
    finally:
        os.close(counter)
        if bound is not None:
            try:
                current = socket_path.lstat()
                if (current.st_dev, current.st_ino) == (bound.st_dev, bound.st_ino):
                    socket_path.unlink()
            except FileNotFoundError:
                pass


def terminate(_signum, _frame):
    raise SystemExit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('private_directory', type=Path)
    parser.add_argument('socket_path', type=Path)
    parser.add_argument('budget_path', type=Path)
    args = parser.parse_args()
    serve(args.private_directory, args.socket_path, args.budget_path)
