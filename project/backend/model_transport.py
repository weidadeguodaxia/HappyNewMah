"""Bounded HTTPS with pinned DNS addresses, without network-scope restrictions."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse

# getaddrinfo has no portable timeout. A disposable, isolated interpreter is
# killed and reaped by subprocess.run on timeout; never leave resolver threads
# accumulating behind the server's admission semaphores. No credentials in argv.
RESOLVER = ('import json,socket,sys; '
            'print(json.dumps(socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),'
            'type=socket.SOCK_STREAM)))')


def resolve_upstream(host, port, timeout=120):
    try:
        result = subprocess.run([sys.executable, '-I', '-c', RESOLVER, host, str(port)],
                                capture_output=True, text=True, check=True, timeout=timeout)
    except subprocess.SubprocessError:
        raise OSError('DNS unavailable') from None
    answers = json.loads(result.stdout)
    if not answers:
        raise OSError('no DNS addresses')
    return [(af, kind, proto, canon, tuple(addr)) for af, kind, proto, canon, addr in answers]


class UpstreamDeadline:
    """One absolute budget, including blocking HTTP header/chunk parsers.

    Only shutdown/close sockets in the timer: closing buffered HTTPResponse
    objects there can deadlock against their reader. Socket handoffs and timer
    cancellation share a lock, so an expired callback cannot close a later fd.
    """
    def __init__(self, timeout):
        self.end = time.monotonic() + timeout
        self.lock = threading.RLock()
        self.sockets = []
        self.expired = self.closed = False
        self.timer = threading.Timer(timeout, self._expire)
        self.timer.name = 'model-upstream-deadline'
        self.timer.daemon = True
        self.timer.start()

    @staticmethod
    def abort(sock):
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _expire(self):
        with self.lock:
            if self.closed:
                return
            self.expired = True
            for sock in self.sockets:
                self.abort(sock)
            self.sockets.clear()

    def remaining(self):
        with self.lock:
            remaining = self.end - time.monotonic()
            if self.expired or remaining <= 0:
                self._expire()
                raise TimeoutError('upstream deadline')
            if self.closed:
                raise OSError('upstream deadline closed')
            return remaining

    def track(self, sock):
        if sock is None:
            return
        with self.lock:
            try:
                self.remaining()
            except OSError:
                self.abort(sock)
                raise
            if not any(sock is item for item in self.sockets):
                self.sockets.append(sock)
            sock.settimeout(self.remaining())

    def wrap(self, raw, context, hostname):
        with self.lock:
            self.remaining()
            # No I/O under the lock. The SSL socket takes ownership of raw's fd
            # here; publish it before allowing the timer or handshake to run.
            wrapped = context.wrap_socket(raw, server_hostname=hostname,
                                          do_handshake_on_connect=False)
            self.sockets = [s for s in self.sockets if s is not raw]
            self.sockets.append(wrapped)
            wrapped.settimeout(self.remaining())
            return wrapped

    def close(self):
        with self.lock:
            self.closed = True
            self.timer.cancel()
            self.sockets.clear()
        self.timer.join()


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, address, timeout, deadline=None):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.address, self.deadline = address, deadline

    def connect(self):
        af, socktype, proto, _, addr = self.address
        raw = socket.socket(af, socktype, proto)
        wrapped = None
        try:
            if self.deadline is None:
                raw.settimeout(self.timeout)
            else:
                self.deadline.track(raw)
            raw.connect(addr)  # Numeric sockaddr: no second DNS resolution.
            if self.deadline is None:
                wrapped = self._context.wrap_socket(raw, server_hostname=self.host)
            else:
                wrapped = self.deadline.wrap(raw, self._context, self.host)
                wrapped.do_handshake()
                self.deadline.remaining()
            self.sock = wrapped
        except BaseException:
            if wrapped is not None:
                wrapped.close()
            raw.close()
            raise


class UpstreamConnection:
    """Own a fresh reader thread so stale OpenSSL errors cannot cross requests."""
    def __init__(self, conn, response, deadline):
        self.conn, self.response, self.deadline = conn, response, deadline
        self.read_lock = threading.Lock()
        self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix='model-upstream-reader')
        self.closed = False

    @property
    def sock(self):
        return self.conn.sock

    def read1(self, size):
        return self._read(self.response.read1, size)

    def read(self, size):
        return self._read(self.response.read, size)

    def _read(self, reader, size):
        with self.read_lock:
            if self.closed:
                raise OSError('upstream connection closed')
            return self.reader.submit(reader, size).result()

    def close(self):
        self.deadline._expire()
        self.deadline.close()
        with self.read_lock:
            if self.closed:
                return
            self.closed = True
            try:
                self.response.close()
            finally:
                try:
                    self.conn.close()
                finally:
                    self.reader.shutdown(wait=True)




def open_upstream(base_url, secret, method, suffix, body=None, timeout=30):
    deadline = UpstreamDeadline(timeout)
    conn = response = None
    try:
        u = urllib.parse.urlsplit(base_url)
        address = resolve_upstream(u.hostname, u.port or 443, deadline.remaining())[0]
        conn = PinnedHTTPS(u.hostname, u.port or 443, address, deadline.remaining(), deadline=deadline)
        conn.request(method, u.path.rstrip('/') + suffix, body=body,
                     headers={'Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json',
                              'Accept': 'application/json, text/event-stream', 'Accept-Encoding': 'identity'})
        conn.sock.settimeout(deadline.remaining())
        response = conn.getresponse()
        deadline.remaining()
        upstream_socket = conn.sock or getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
        deadline.track(upstream_socket)
        if 300 <= response.status < 400 or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise OSError('Unsupported upstream response')
        return UpstreamConnection(conn, response, deadline), response
    except BaseException:
        deadline.close()
        if response is not None: response.close()
        if conn is not None: conn.close()
        raise


def request_json(base_url, secret, method, suffix, body=None):
    conn, response = open_upstream(base_url, secret, method, suffix, body, timeout=12)
    try:
        data = conn.read(1048577)
        conn.deadline.remaining()
        if len(data) > 1048576:
            raise ValueError('Response too large')
        return response.status, json.loads(data)
    finally:
        response.close()
        conn.close()
