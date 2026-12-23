"""Caddy forward_auth for the shared R6 report. Only the backend validates tokens."""
from http import client, server
import json
import os
import re
import sys


REPORT_PATH = re.compile(
    r'/api/capa/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?:/.*)?'
)
FMEA_READ_PATH = re.compile(
    r'/api/fmea(?:/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:/severity-warnings)?)?'
)


def viewer_fmea_read(headers):
    # forward_auth replaces both headers with the original request's method and URI.
    uris = headers.get_all('X-Forwarded-Uri', [])
    return (headers.get_all('X-Forwarded-Method', []) == ['GET'] and len(uris) == 1
            and FMEA_READ_PATH.fullmatch(uris[0].partition('?')[0]) is not None)


def notify_report_write(headers):
    # Caddy forward_auth runs before the backend write. This only wakes the verifier.
    methods = headers.get_all('X-Forwarded-Method', [])
    uris = headers.get_all('X-Forwarded-Uri', [])
    if len(methods) != 1 or methods[0] not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return
    if len(uris) != 1 or not REPORT_PATH.fullmatch(uris[0].partition('?')[0]):
        return
    try:
        sys.stdout.write('openqms-r6-write\n')
        sys.stdout.flush()
    except (OSError, ValueError):
        pass  # A broken or closed output stream must not change the auth response.


def authorized(authorization, tenant, *, viewer_read):
    if not re.fullmatch(r'Bearer [A-Za-z0-9_.-]{1,8192}', authorization):
        return False
    conn = client.HTTPConnection('backend', 8000, timeout=5)
    try:
        conn.request('GET', '/api/auth/me', headers={
            'Authorization': authorization, 'X-Tenant-ID': tenant,
        })
        with conn.getresponse() as response:
            if response.status != 200:
                return False
            actor = json.loads(response.read(65536))
            if not isinstance(actor, dict) or actor.get('is_active') is not True:
                return False
            identity = actor.get('username'), actor.get('role_key')
            return identity == ('demo-engineer', 'field_qe') or (viewer_read and identity == ('viewer', 'viewer'))
    finally:
        conn.close()


class Check(server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        status = 403
        if self.path == '/healthz':
            status = 204
        elif self.path.partition('?')[0] == '/authorize':
            supplied = self.headers.get_all('Authorization', [])
            try:
                if len(supplied) == 1 and authorized(
                        supplied[0], self.server.tenant, viewer_read=viewer_fmea_read(self.headers)):
                    status = 204
                    notify_report_write(self.headers)
            except (ValueError, OSError, client.HTTPException, RecursionError):
                status = 503
        self.send_response(status)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()


if __name__ == '__main__':
    with server.ThreadingHTTPServer(('', 18565), Check) as http:
        http.tenant = os.environ['R6_TENANT']
        if not re.fullmatch(r'r6-[0-9a-f]{32}', http.tenant):
            raise ValueError('missing R6 tenant')
        http.serve_forever()
