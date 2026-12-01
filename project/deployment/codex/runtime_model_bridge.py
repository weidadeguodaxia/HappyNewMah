#!/usr/bin/env python3
"""Unprivileged loopback-to-own-Unix-socket bridge; no persistent state."""
import argparse
import http.client
import http.server
import socket
import socketserver
import threading
import time

PATHS = {('GET', '/v1/models'), ('POST', '/v1/chat/completions'), ('POST', '/v1/responses')}
MODEL_CONNECTION_TIMEOUT = 950


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('model.local', timeout=MODEL_CONNECTION_TIMEOUT)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        try:
            self.sock.connect(self.path)
        except BaseException:
            self.sock.close()
            raise


class BoundedReader:
    """Bound headers and request ingress to 15 seconds, including byte drips."""
    def __init__(self, stream, connection):
        self.stream, self.connection = stream, connection
        self.deadline = time.monotonic() + 15
        self.header_left = 32768

    def _read1(self, n):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('request ingress deadline')
        self.connection.settimeout(min(10, remaining))
        return self.stream.read1(n)

    def readline(self, limit=-1):
        line = bytearray()
        while limit < 0 or len(line) < limit:
            if self.header_left <= 0:
                raise http.client.LineTooLong('request headers')
            c = self._read1(1)
            self.header_left -= len(c)
            line.extend(c)
            if not c or c == b'\n':
                break
        return bytes(line)

    def read(self, n):
        out = bytearray()
        while len(out) < n:
            chunk = self._read1(min(65536, n - len(out)))
            if not chunk:
                break
            out.extend(chunk)
        return bytes(out)

    def close(self):
        self.stream.close()


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'ModelBridge'

    def setup(self):
        super().setup()
        self.connection.settimeout(10)
        self.rfile = BoundedReader(self.rfile, self.connection)

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        body = b'{"error":{"message":"model bridge rejected request"}}'
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def do_GET(self):
        self.proxy()

    def do_POST(self):
        self.proxy()

    def proxy(self):
        self.close_connection = True
        target = self.requestline.split()[1]
        if (self.command, target) not in PATHS:
            return self.send_error(404)
        if self.headers.get_all('Transfer-Encoding') or self.headers.get_all('Content-Encoding'):
            return self.send_error(400)
        lengths = self.headers.get_all('Content-Length', [])
        auths = self.headers.get_all('Authorization', [])
        if len(auths) != 1:
            return self.send_error(401)
        if (len(lengths) > 1 or (self.command == 'POST' and len(lengths) != 1) or
                (lengths and (not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 12))):
            return self.send_error(411)
        n = int(lengths[0]) if lengths else 0
        if n > 1048576:
            return self.send_error(413)
        if self.command == 'GET' and n:
            return self.send_error(400)
        if self.command == 'POST' and self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            return self.send_error(415)
        conn, started = UnixConnection(self.server.socket_path), False
        try:
            body = self.rfile.read(n) if n else None
            if n and len(body) != n:
                return self.send_error(400)
            self.connection.settimeout(MODEL_CONNECTION_TIMEOUT)
            conn.request(self.command, target, body=body,
                         headers={'Authorization': auths[0], 'Content-Type': 'application/json', 'Connection': 'close'})
            response = conn.getresponse()
            content_type = response.getheader('Content-Type', 'application/json')
            if '\r' in content_type or '\n' in content_type:
                raise OSError('invalid content type')
            self.send_response(response.status)
            self.send_header('Content-Type', content_type)
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            started = True
            total = 0
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 33554432:
                    raise OSError('response too large')
                self.wfile.write(('%x\r\n' % len(chunk)).encode() + chunk + b'\r\n')
                self.wfile.flush()
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except Exception:
            if not started:
                self.send_error(502)
        finally:
            conn.close()


class BridgeServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, socket_path, port):
        self.socket_path = socket_path
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(('127.0.0.1', port), BridgeHandler)

    def verify_request(self, request, client_address):
        return self.slots.acquire(blocking=False)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass


def serve_in_thread(socket_path='/run/hm-model/model.sock', port=18888):
    """Return (server, daemon_thread); caller shuts down/closes server on exit."""
    server = BridgeServer(socket_path, port)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
    thread.start()
    return server, thread


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--socket-path', default='/run/hm-model/model.sock')
    parser.add_argument('--port', type=int, default=18888)
    args = parser.parse_args()
    server = BridgeServer(args.socket_path, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
