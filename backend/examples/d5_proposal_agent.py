"""Pinned launch client. Pi Agent Core runs on the platform, outside this sandbox."""
import http.client
import json
import sys
import time
from urllib.parse import urlsplit


def main():
    exchange = globals().get('__openqms_exchange__')
    if exchange is None:
        config = json.load(sys.stdin)
        origin = urlsplit(config['api_origin'])
        headers = {'Content-Type':'application/json', 'Authorization':'Bearer '+config['token'],
                   'X-Tenant-ID':config['tenant_slug']}
    deadline = time.monotonic() + 120

    def request(path, body):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Round expired')
        if exchange is not None:
            status, result = exchange(path, body)
            if status != 200:
                raise RuntimeError('Runtime request rejected')
            return result
        connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=remaining)
        try:
            connection.request('POST', '/api/agent/runtime/'+path, json.dumps(body), headers)
            response = connection.getresponse()
            data = response.read(1024*1024)
            if response.status != 200:
                raise RuntimeError('Runtime request rejected')
            return json.loads(data)
        finally:
            connection.close()

    # ACK only actual platform-issued message batches, at round entry.
    def accept():
        batch = request('messages/claim', {'limit':20})
        if batch['messages']:
            request('messages/ack', {'batch_id':batch['batch_id'],
                'through_sequence':batch['messages'][-1]['sequence']})
    accept()
    if request('model/infer', {'operation': 'agent'}) != {'status': 'completed'}:
        raise RuntimeError('Incomplete Pi run')
    if globals().get('__openqms_d4__') is True:
        request('capa/d4/checkpoints', {})
    request('finish', {'status':'completed'})


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Never put original text, model output, token or credentials on stdout.
        sys.exit(1)
