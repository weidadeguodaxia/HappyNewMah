#!/usr/bin/env python3
"""Root-owned fixed-upstream model egress. No request/credential logging."""
import argparse
import contextlib
import datetime as dt
import fcntl
import hmac
import http.client
import http.server
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import sqlite3
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

PATHS = {('GET', '/v1/models'), ('POST', '/v1/chat/completions'), ('POST', '/v1/responses')}
DEFAULTS = dict(per_user_concurrency=2, daily_request_limit=200,
                request_max_bytes=1048576, response_max_bytes=33554432, upstream_timeout=120)


def canonical(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('noncanonical user ID')
    return value


def strict_json(data):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError('duplicate JSON key')
            out[k] = v
        return out
    def invalid(_):
        raise ValueError('nonfinite JSON')
    # parse_float also rejects overflow such as 1e999.
    def floating(s):
        import math
        v = float(s)
        if not math.isfinite(v):
            invalid(s)
        return v
    return json.loads(data, object_pairs_hook=pairs, parse_constant=invalid, parse_float=floating)


def trusted_file(path, exact_mode=None, limit=1048576):
    if not os.path.isabs(path):
        raise ValueError('absolute file required')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('untrusted file')
        if exact_mode is not None and stat.S_IMODE(st.st_mode) != exact_mode:
            raise ValueError('incorrect file mode')
        with os.fdopen(fd, 'rb', closefd=False) as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError('file too large')
        return data
    finally:
        os.close(fd)


def trusted_dir(path, mode=0o700, gid=0):
    p = Path(path)
    if not p.is_absolute():
        raise ValueError('absolute directory required')
    p.mkdir(mode=mode, parents=True, exist_ok=True)
    # Reject symlinks and tenant-writable ancestors, not just the leaf.
    for parent in (p, *p.parents):
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('untrusted directory')
    os.chown(p, 0, gid)
    os.chmod(p, mode)


def validate_config(raw):
    c = dict(DEFAULTS, **raw)
    u = urllib.parse.urlsplit(c['upstream_base_url'])
    if (u.scheme != 'https' or not u.hostname or u.username is not None or
            u.password is not None or u.query or u.fragment or u.path != '/v1'):
        raise ValueError('upstream must be a fixed HTTPS /v1 URL')
    _ = u.port
    if not isinstance(c['allowed_model'], str) or not c['allowed_model']:
        raise ValueError('allowed_model required')
    for key in ('users_dir', 'sockets_dir', 'usage_db', 'upstream_api_key_file'):
        if not isinstance(c[key], str) or not os.path.isabs(c[key]):
            raise ValueError('absolute path required')
    for key in DEFAULTS:
        if type(c[key]) is not int or c[key] < 1:
            raise ValueError('positive integer limit required')
    return c


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Quota:
    def __init__(self, path, concurrency, daily):
        self.path, self.concurrency, self.daily = path, concurrency, daily
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS requests (
                request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                started_at TEXT NOT NULL, finished_at TEXT, day TEXT NOT NULL,
                status INTEGER, input_tokens INTEGER, output_tokens INTEGER,
                total_tokens INTEGER, usage_known INTEGER NOT NULL DEFAULT 0)''')
            db.execute('CREATE INDEX IF NOT EXISTS requests_owner_day ON requests(user_id, day)')
        os.chmod(path, 0o600)

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db:
            with db:
                yield db

    def recover(self):
        with self.connect() as db:
            db.execute('UPDATE requests SET finished_at=?,status=599 WHERE finished_at IS NULL', (utc_now(),))

    def reserve(self, owner):
        now, rid = utc_now(), str(uuid.uuid4())
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute('SELECT count(*) FROM requests WHERE user_id=? AND finished_at IS NULL', (owner,)).fetchone()[0]
            count = db.execute('SELECT count(*) FROM requests WHERE user_id=? AND day=?', (owner, now[:10])).fetchone()[0]
            if active >= self.concurrency or count >= self.daily:
                return None
            db.execute('INSERT INTO requests(request_id,user_id,started_at,day) VALUES(?,?,?,?)', (rid, owner, now, now[:10]))
        return rid

    def finish(self, rid, status, usage):
        with self.connect() as db:
            db.execute('''UPDATE requests SET finished_at=?,status=?,input_tokens=?,
                       output_tokens=?,total_tokens=?,usage_known=? WHERE request_id=?''',
                       (utc_now(), status, *usage.values(), rid))


def read_usage(db_path, user_id):
    canonical(user_id)
    day = utc_now()[:10]
    uri = Path(db_path).absolute().as_uri() + '?mode=ro'
    # Python integer aggregation avoids SQLite SUM overflow on long-lived ledgers.
    row = [0, 0, 0, 0, None, None, None]
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        for item in db.execute('''SELECT day,finished_at,usage_known,input_tokens,
                output_tokens,total_tokens FROM requests WHERE user_id=?''', (user_id,)):
            row[0] += 1
            row[1] += int(item[0] == day)
            row[2] += int(item[1] is None)
            row[3] += item[2]
            for i, value in enumerate(item[3:], 4):
                if value is not None:
                    row[i] = (row[i] or 0) + value
    return dict(user_id=user_id, date=day, requests_total=row[0], requests_today=row[1],
                active_requests=row[2], usage_known_requests=row[3],
                usage_unknown_requests=row[0]-row[3], input_tokens=row[4],
                output_tokens=row[5], total_tokens=row[6])


class Usage:
    def __init__(self, streaming, max_bytes):
        self.streaming, self.max_bytes = streaming, max_bytes
        self.buf = bytearray()
        self.data = dict(input_tokens=None, output_tokens=None, total_tokens=None, usage_known=0)
        self.discard_line = False
        self.event = []
        self.event_bytes = 0

    def inspect(self, obj):
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get('response'), dict):
            obj = obj['response']
        usage = obj.get('usage')
        if not isinstance(usage, dict):
            return
        vals = [usage.get('input_tokens', usage.get('prompt_tokens')),
                usage.get('output_tokens', usage.get('completion_tokens')), usage.get('total_tokens')]
        vals = [v if type(v) is int and 0 <= v <= 2**63-1 else None for v in vals]
        if any(v is not None for v in vals):
            self.data = dict(zip(('input_tokens', 'output_tokens', 'total_tokens', 'usage_known'), [*vals, int(all(v is not None for v in vals))]))

    def event_end(self):
        if self.event:
            try:
                self.inspect(strict_json(b'\n'.join(self.event)))
            except (ValueError, UnicodeError, RecursionError):
                pass
        self.event, self.event_bytes = [], 0

    def feed(self, data):
        if not self.streaming:
            self.buf.extend(data)
            return
        self.buf.extend(data)
        while b'\n' in self.buf:
            line, _, rest = self.buf.partition(b'\n')
            self.buf = bytearray(rest)
            if self.discard_line:
                self.discard_line = False
                continue
            line = line.rstrip(b'\r')
            if not line:
                self.event_end()
            elif line.startswith(b'data:'):
                self.event_bytes += len(line)
                if self.event_bytes <= 1048576:
                    self.event.append(bytes(line[5:].lstrip(b' ')))
                else:
                    self.event = []
        if len(self.buf) > 1048576:
            self.buf.clear()
            self.discard_line = True

    def finish(self):
        try:
            if self.streaming:
                if self.buf and not self.discard_line:
                    self.feed(b'\n')
                self.event_end()
            else:
                self.inspect(strict_json(self.buf))
        except (ValueError, UnicodeError, RecursionError):
            pass
        return self.data


# getaddrinfo has no portable timeout. A disposable, isolated interpreter is
# killed and reaped by subprocess.run on timeout; never leave resolver threads
# accumulating behind the server's admission semaphores. No credentials in argv.
RESOLVER = ('import json,socket,sys; '
            'print(json.dumps(socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),'
            'type=socket.SOCK_STREAM)))')


def resolve_public(host, port, timeout=120):
    result = subprocess.run([sys.executable, '-I', '-c', RESOLVER, host, str(port)],
                            capture_output=True, text=True, check=True, timeout=timeout)
    answers = json.loads(result.stdout)
    if not answers:
        raise OSError('no DNS addresses')
    for af, socktype, proto, canon, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_unspecified or ip.is_reserved or
                getattr(ip, 'ipv4_mapped', None) is not None or
                getattr(ip, 'sixtofour', None) is not None or getattr(ip, 'teredo', None) is not None):
            raise OSError('nonpublic upstream address')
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
    """Keep the watchdog alive even when getresponse() detaches a close body."""
    def __init__(self, conn, response, deadline):
        self.conn, self.response, self.deadline = conn, response, deadline

    @property
    def sock(self):
        return self.conn.sock

    def close(self):
        self.deadline.close()
        try:
            self.response.close()
        finally:
            self.conn.close()


class Transport:
    def __init__(self, config, key):
        self.config, self.key = config, key

    def __call__(self, method, path, body, *, deadline=None):
        deadline = deadline or UpstreamDeadline(self.config['upstream_timeout'])
        conn = response = None
        try:
            u = urllib.parse.urlsplit(self.config['upstream_base_url'])
            address = resolve_public(u.hostname, u.port or 443, deadline.remaining())[0]
            conn = PinnedHTTPS(u.hostname, u.port or 443, address,
                               deadline.remaining(), deadline=deadline)
            conn.request(method, path, body=body,
                         headers={'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json',
                                  'Accept': 'application/json, text/event-stream', 'Accept-Encoding': 'identity'})
            deadline.remaining()
            response = conn.getresponse()
            deadline.remaining()
            if 300 <= response.status < 400:
                raise OSError('upstream redirects forbidden')
            if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                raise OSError('unsupported upstream encoding')
            return UpstreamConnection(conn, response, deadline), response
        except BaseException:
            deadline.close()
            if response is not None:
                response.close()
            if conn is not None:
                conn.close()
            raise


def validate_body(data, path, model):
    obj = strict_json(data)
    if not isinstance(obj, dict) or obj.get('model') != model:
        raise ValueError('model not permitted')
    if 'stream' in obj and type(obj['stream']) is not bool:
        raise ValueError('invalid stream flag')
    keys = ('max_tokens', 'max_completion_tokens', 'max_output_tokens')
    for key in keys:
        if key in obj and (type(obj[key]) is not int or not 1 <= obj[key] <= 8192):
            raise ValueError('invalid output limit')
    if path == '/v1/responses':
        obj.setdefault('max_output_tokens', 8192)
        # Do not expose remote MCP / web / computer tools through model egress.
    elif not any(key in obj for key in ('max_tokens', 'max_completion_tokens')):
        obj['max_completion_tokens'] = 8192
    tools = obj.get('tools', [])
    if not isinstance(tools, list):
        raise ValueError('only client-executed tools permitted')
    image_options = {
        'size': ('auto', '1024x1024', '1024x1536', '1536x1024'),
        'quality': ('auto', 'low', 'medium', 'high'),
        'output_format': ('png', 'jpeg', 'webp'),
        'background': ('auto', 'transparent', 'opaque'),
        'moderation': ('auto', 'low'),
        'input_fidelity': ('low', 'high'),
    }
    for tool in tools:
        if not isinstance(tool, dict):
            raise ValueError('only client-executed tools permitted')
        if tool.get('type') in ('function', 'custom'):
            continue
        if path != '/v1/responses' or tool.get('type') != 'image_generation':
            raise ValueError('only client-executed tools permitted')
        if set(tool) - {'type', 'output_compression', 'partial_images', *image_options}:
            raise ValueError('invalid image generation option')
        for key, allowed in image_options.items():
            if key in tool and (not isinstance(tool[key], str) or tool[key] not in allowed):
                raise ValueError('invalid image generation option')
        for key, maximum in (('output_compression', 100), ('partial_images', 3)):
            if key in tool and (type(tool[key]) is not int or not 0 <= tool[key] <= maximum):
                raise ValueError('invalid image generation option')
    choice = obj.get('tool_choice')
    if isinstance(choice, dict) and choice.get('type') not in ('function', 'custom'):
        if path != '/v1/responses' or choice != {'type': 'image_generation'}:
            raise ValueError('remote tool choice not permitted')
    if path == '/v1/chat/completions' and obj.get('stream'):
        options = obj.get('stream_options', {})
        if not isinstance(options, dict):
            raise ValueError('invalid stream options')
        obj['stream_options'] = dict(options, include_usage=True)
    return json.dumps(obj, allow_nan=False, separators=(',', ':')).encode()


class BoundedReader:
    """Bound request headers and total ingress time, even for byte-drip clients."""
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


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'ModelEgress'

    def setup(self):
        super().setup()
        self.connection.settimeout(10)
        self.rfile = BoundedReader(self.rfile, self.connection)

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        payload = json.dumps({'error': {'message': 'model proxy rejected request', 'code': code}}).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(payload)

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def do_GET(self):
        self.proxy()

    def do_POST(self):
        self.proxy()

    def proxy(self):
        self.close_connection = True
        s = self.server
        raw_target = self.requestline.split()[1]
        if (self.command, raw_target) not in PATHS:
            return self.send_error(404)
        auths = self.headers.get_all('Authorization', [])
        with s.registration_lock:
            enabled, token = s.enabled, s.token
        if not enabled or len(auths) != 1 or not hmac.compare_digest(auths[0].encode(), ('Bearer ' + token).encode()):
            return self.send_error(401)
        if self.headers.get_all('Transfer-Encoding') or self.headers.get_all('Content-Encoding'):
            return self.send_error(400)
        lengths = self.headers.get_all('Content-Length', [])
        if (len(lengths) > 1 or (self.command == 'POST' and len(lengths) != 1) or
                (lengths and (not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 12))):
            return self.send_error(411)
        n = int(lengths[0]) if lengths else 0
        if n > s.config['request_max_bytes']:
            return self.send_error(413)
        if self.command == 'GET' and n:
            return self.send_error(400)
        body = None
        if self.command == 'POST':
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                return self.send_error(415)
            try:
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise ValueError('short body')
                body = validate_body(raw, raw_target, s.config['allowed_model'])
            except (ValueError, UnicodeError, RecursionError, OSError):
                return self.send_error(400)
        rid = s.quota.reserve(s.owner)
        if rid is None:
            return self.send_error(429)
        status, conn, started, usage = 502, None, False, Usage(False, s.config['response_max_bytes'])
        deadline, response, downstream = None, None, False
        try:
            deadline = UpstreamDeadline(s.config['upstream_timeout'])
            self.connection.settimeout(deadline.remaining())
            if isinstance(s.transport, Transport):
                conn, response = s.transport(self.command, raw_target, body, deadline=deadline)
            else:
                # Preserve the three-argument offline transport injection API.
                conn, response = s.transport(self.command, raw_target, body)
            deadline.remaining()
            upstream_socket = getattr(conn, 'sock', None)
            if upstream_socket is None:
                upstream_socket = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
            deadline.track(upstream_socket)
            if 300 <= response.status < 400:
                raise OSError('redirect forbidden')
            status = response.status
            content_type = response.getheader('Content-Type', 'application/json')
            if '\r' in content_type or '\n' in content_type:
                raise OSError('bad content type')
            streaming = content_type.split(';')[0].strip().lower() == 'text/event-stream'
            usage = Usage(streaming, s.config['response_max_bytes'])
            length = response.getheader('Content-Length')
            expected = None
            if length is not None:
                if not length.isascii() or not length.isdigit() or len(length) > 20:
                    raise OSError('invalid response length')
                expected = int(length)
                if expected > s.config['response_max_bytes']:
                    raise OSError('response too large')
                if response.getheader('Transfer-Encoding') is not None:
                    raise OSError('ambiguous response framing')
            if status in (204, 304):
                expected = 0
            self.connection.settimeout(deadline.remaining())
            downstream = True
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            started = True
            self.end_headers()
            downstream = False
            total = 0
            while True:
                remaining = deadline.remaining()
                # HTTPResponse can close its detached socket on the final read.
                upstream_socket = getattr(conn, 'sock', None)
                if upstream_socket is None:
                    upstream_socket = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                if upstream_socket is not None:
                    upstream_socket.settimeout(remaining)
                chunk = response.read1(min(65536, s.config['response_max_bytes'] - total + 1))
                # EOF/read1 may return after shutdown or after a blocking chunk
                # parser consumed its budget. Never forward those late bytes.
                deadline.remaining()
                if not chunk:
                    if expected is not None and total != expected:
                        raise OSError('truncated upstream body')
                    break
                total += len(chunk)
                if total > s.config['response_max_bytes']:
                    raise OSError('response too large')
                usage.feed(chunk)
                self.connection.settimeout(deadline.remaining())
                downstream = True
                self.wfile.write(('%x\r\n' % len(chunk)).encode() + chunk + b'\r\n')
                self.wfile.flush()
                downstream = False
            self.connection.settimeout(deadline.remaining())
            downstream = True
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
            downstream = False
        except Exception as exc:
            status = 499 if downstream and isinstance(exc, (BrokenPipeError, ConnectionResetError)) else 502
            if not started:
                self.send_error(502)
        finally:
            if deadline is not None:
                deadline.close()
            try:
                if response is not None:
                    response.close()
                if conn is not None:
                    conn.close()
            finally:
                s.quota.finish(rid, status, usage.finish())


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    global_slots = threading.BoundedSemaphore(128)

    def __init__(self, path, owner, token, config, quota, transport):
        self.owner, self.token, self.enabled = owner, token, True
        self.config, self.quota, self.transport = config, quota, transport
        self.registration_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(max(8, config['per_user_concurrency'] + 2))
        super().__init__(str(path), Handler)

    def verify_request(self, request, client_address):
        if hasattr(socket, 'SO_PEERCRED'):
            _, uid, _ = struct.unpack('3i', request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in (0, 10000):
                return False
        if not self.global_slots.acquire(blocking=False):
            return False
        if not self.slots.acquire(blocking=False):
            self.global_slots.release()
            return False
        return True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
            self.global_slots.release()

    def handle_error(self, request, client_address):
        pass  # Never log request contents, credentials, or exception payloads.


class Daemon:
    def __init__(self, config):
        self.config = validate_config(config)
        os.umask(0o077)
        for key in ('users_dir', 'sockets_dir'):
            trusted_dir(self.config[key])
        trusted_dir(str(Path(self.config['usage_db']).parent))
        lock_path = self.config['usage_db'] + '.lock'
        self.lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if Path(self.config['usage_db']).exists() or Path(self.config['usage_db']).is_symlink():
            self._check_db()
        key = trusted_file(self.config['upstream_api_key_file'], 0o600, 16384).decode().strip()
        if not key or any(ord(x) < 33 or ord(x) > 126 for x in key):
            raise ValueError('invalid upstream key')
        self.transport = Transport(self.config, key)
        self.quota = Quota(self.config['usage_db'], self.config['per_user_concurrency'], self.config['daily_request_limit'])
        self.quota.recover()
        self.servers = {}
        self.stop_event = threading.Event()

    def _check_db(self):
        st = os.lstat(self.config['usage_db'])
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o600:
            raise ValueError('untrusted database')

    def reconcile(self):
        registrations = {}
        for p in Path(self.config['users_dir']).glob('*.json'):
            try:
                owner = canonical(p.stem)
                record = strict_json(trusted_file(str(p), 0o600, 16384))
                token = record['token']
                if (record['user_id'] != owner or record.get('enabled') is not True or
                        not isinstance(token, str) or not 32 <= len(token) <= 4096 or
                        any(ord(c) < 33 or ord(c) > 126 for c in token)):
                    continue
                registrations[owner] = token
            except (ValueError, KeyError, TypeError, OSError, UnicodeError, RecursionError):
                continue
        for owner in list(self.servers):
            server, thread = self.servers[owner]
            if owner not in registrations:
                with server.registration_lock:
                    server.enabled = False
                server.shutdown()
                server.server_close()
                Path(server.server_address).unlink(missing_ok=True)
                del self.servers[owner]
            else:
                with server.registration_lock:
                    server.token = registrations[owner]
        for owner, token in registrations.items():
            if owner in self.servers:
                continue
            directory = Path(self.config['sockets_dir']) / owner
            trusted_dir(str(directory), 0o750, 10000)
            path = directory / 'model.sock'
            if path.exists() or path.is_symlink():
                if not stat.S_ISSOCK(path.lstat().st_mode):
                    raise ValueError('unexpected socket path')
                path.unlink()
            server = UnixServer(path, owner, token, self.config, self.quota, self.transport)
            os.chown(path, 0, 10000)
            os.chmod(path, 0o660)
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
            thread.start()
            self.servers[owner] = server, thread

    def close(self):
        for server, thread in self.servers.values():
            with server.registration_lock:
                server.enabled = False
            server.shutdown()
            server.server_close()
            Path(server.server_address).unlink(missing_ok=True)
        self.servers.clear()
        os.close(self.lock_fd)

    def serve(self):
        try:
            while not self.stop_event.is_set():
                self.reconcile()
                self.stop_event.wait(1)
        finally:
            self.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('command', choices=['serve'])
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('host daemon must run as root')
    daemon = Daemon(strict_json(trusted_file(args.config)))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: daemon.stop_event.set())
    daemon.serve()


if __name__ == '__main__':
    main()
