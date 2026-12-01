#!/usr/bin/env python3
"""Local HTTP proxy inside a network=none container; all traffic uses its UDS.

This file is mounted read-only as /etc/codex/bin/hnm-network-proxy. It never
opens an upstream network connection and never retries a sent request.
"""
from __future__ import annotations
import asyncio
import contextlib
import json
import re
import signal
from urllib.parse import urlsplit

SOCKET = '/run/hm-postgresql/client/network.sock'
PORT = 18890
MAX_HEADER = 32768
CHUNK = 32768
IDLE = 120
MAX_CONNECTIONS = 16
ACTIVE = set()


class ProxyError(Exception):
    def __init__(self, status=400):
        self.status = status


def request(raw):
    if len(raw) > MAX_HEADER or not raw.endswith(b'\r\n\r\n'):
        raise ProxyError(431)
    try:
        lines = raw[:-4].decode('iso-8859-1').split('\r\n')
        method, target, version = lines[0].split(' ')
        if not re.fullmatch('[A-Z]{1,20}', method) or version not in ('HTTP/1.0', 'HTTP/1.1'):
            raise ValueError()
        headers = []
        names = set()
        for line in lines[1:]:
            name, value = line.split(':', 1)
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or any(ord(c) < 32 and c != '\t' for c in value):
                raise ValueError()
            lower = name.lower()
            if lower in names and lower in ('host', 'content-length', 'transfer-encoding', 'connection'):
                raise ValueError()
            headers.append((name, value.strip()))
            names.add(lower)
        if 'content-length' in names and 'transfer-encoding' in names:
            raise ValueError()
        if method == 'CONNECT':
            parsed = urlsplit('//' + target)
            if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
                raise ValueError()
            host, port = parsed.hostname, parsed.port
            initial = b''
        else:
            parsed = urlsplit(target)
            if parsed.scheme != 'http' or parsed.username or parsed.password or parsed.fragment:
                raise ValueError()
            host, port = parsed.hostname, parsed.port or 80
            path = parsed.path or '/'
            if parsed.query:
                path += '?' + parsed.query
            host_header = ('[' + host + ']') if ':' in host else host
            if port != 80:
                host_header += ':' + str(port)
            forwarded = [(name, value) for name, value in headers
                         if name.lower() not in ('host', 'connection', 'proxy-connection', 'proxy-authorization', 'proxy-authenticate', 'keep-alive')]
            forwarded.extend([('Host', host_header), ('Connection', 'close')])
            initial = (f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{name}: {value}\r\n' for name, value in forwarded) + '\r\n').encode('iso-8859-1')
        if not host or len(host) > 253 or port not in (80, 443):
            raise ValueError()
        host.encode('ascii')
        return method, host, port, initial
    except (ValueError, TypeError, UnicodeError):
        raise ProxyError() from None


async def handle(reader, writer, socket_path=SOCKET):
    task = asyncio.current_task()
    if len(ACTIVE) >= MAX_CONNECTIONS:
        writer.write(b'HTTP/1.1 429 Too Many Requests\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
        with contextlib.suppress(Exception):
            await writer.drain()
        writer.close()
        return
    ACTIVE.add(task)
    remote = None
    acknowledged = False
    try:
        raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 15)
        method, host, port, initial = request(raw)
        remote_reader, remote = await asyncio.wait_for(asyncio.open_unix_connection(socket_path, limit=MAX_HEADER + 1), 15)
        remote.write(json.dumps({'host': host, 'port': port}, separators=(',', ':')).encode() + b'\n')
        await remote.drain()
        answer = await asyncio.wait_for(remote_reader.readline(), 20)
        if len(answer) > MAX_HEADER:
            raise ProxyError(502)
        result = json.loads(answer)
        if result.get('ok') is not True:
            raise ProxyError(result.get('status', 503) if result.get('status') in (400, 403, 429, 502, 503, 504) else 503)
        if method == 'CONNECT':
            writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await writer.drain()
            acknowledged = True
        else:
            remote.write(initial)
            await remote.drain()
            acknowledged = True
        async def copy(source, destination):
            while True:
                data = await asyncio.wait_for(source.read(CHUNK), IDLE)
                if not data:
                    if destination.can_write_eof():
                        destination.write_eof()
                        await destination.drain()
                    return
                destination.write(data)
                await asyncio.wait_for(destination.drain(), IDLE)
        children = [asyncio.create_task(copy(reader, remote)), asyncio.create_task(copy(remote_reader, writer))]
        try:
            await asyncio.gather(*children)
        finally:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
    except (ProxyError, OSError, ValueError, TypeError, RecursionError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
        if not acknowledged:
            status = error.status if isinstance(error, ProxyError) else 503
            reason = {400: 'Bad Request', 403: 'Forbidden', 429: 'Too Many Requests', 431: 'Request Header Fields Too Large',
                      502: 'Bad Gateway', 503: 'Service Unavailable', 504: 'Gateway Timeout'}.get(status, 'Bad Gateway')
            # No target address or platform exception appears in an HTTP response.
            writer.write(f'HTTP/1.1 {status} {reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'.encode())
            with contextlib.suppress(Exception):
                await writer.drain()
    finally:
        if remote:
            remote.close()
            with contextlib.suppress(Exception):
                await remote.wait_closed()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        ACTIVE.discard(task)


async def main():
    try:
        server = await asyncio.start_server(handle, '127.0.0.1', PORT, limit=MAX_HEADER + 1, backlog=16)
    except OSError as error:
        if error.errno == 98:  # A periodic ensure call found the existing bridge.
            return
        raise
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for value in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(value, stop.set)
    try:
        await stop.wait()
    finally:
        server.close()
        for task in list(ACTIVE):
            task.cancel()
        await asyncio.gather(*list(ACTIVE), return_exceptions=True)
        await server.wait_closed()


if __name__ == '__main__':
    asyncio.run(main())
