"""Expose one lease relay Unix socket on the platform's loopback only."""
from http.client import HTTPConnection
import select
import socket
import socketserver
import sys


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.settimeout(40)
            self.request.settimeout(40)
            upstream.connect('/run/r6-socket/responses.sock')
            peers = {self.request: upstream, upstream: self.request}
            while peers:
                readable, _, _ = select.select(list(peers), [], [], 45)
                if not readable:
                    return
                for source in readable:
                    chunk = source.recv(65536)
                    if chunk:
                        peers[source].sendall(chunk)
                    else:
                        peers.pop(source).shutdown(socket.SHUT_WR)


class LeaseLoopback(socketserver.TCPServer):
    allow_reuse_address = True


def check_health():
    connection = HTTPConnection('127.0.0.1', 18563, timeout=2)
    try:
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        return response.status == 200 and response.read(32) == b'{"status":"ok"}'
    except OSError:
        return False
    finally:
        connection.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--healthcheck']:
        raise SystemExit(0 if check_health() else 1)
    if len(sys.argv) != 1:
        raise SystemExit(2)
    with LeaseLoopback(('127.0.0.1', 18563), Forward) as listener:
        listener.serve_forever()
