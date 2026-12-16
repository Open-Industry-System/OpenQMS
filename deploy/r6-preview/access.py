"""Caddy forward_auth for the shared R6 report. Only the backend validates tokens."""
from http import client, server
import json
import os
import re


def engineer(authorization, tenant):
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
            return (isinstance(actor, dict) and actor.get('is_active') is True
                    and actor.get('username') == 'demo-engineer' and actor.get('role_key') == 'field_qe')
    finally:
        conn.close()


class Check(server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        status = 403
        if self.path == '/healthz':
            status = 204
        elif self.path.partition('?')[0] == '/engineer':
            supplied = self.headers.get_all('Authorization', [])
            try:
                if len(supplied) == 1 and engineer(supplied[0], self.server.tenant):
                    status = 204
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
