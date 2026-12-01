"""Real byte streams plus DNS, policy, parser and signed-handshake boundaries."""
import asyncio
import contextlib
import importlib.util
import json
from pathlib import Path
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend import network
from backend.domain import DomainError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('hnm_tenant_proxy_test', ROOT / 'deployment/network/tenant_proxy.py')
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)
OWNER = str(uuid4())
KEY = b'a' * 64


@pytest.mark.parametrize('address', ['127.0.0.1', '10.88.2.8', '172.16.0.1', '192.168.1.1', '169.254.169.254',
    '0.0.0.0', '100.64.1.1', '224.0.0.1', '::1', '::', 'fc00::1', 'fe80::1', 'ff02::1',
    '::ffff:127.0.0.1', '::ffff:10.0.0.1', '2002:a00:1::1', '64:ff9b::a00:1'])
def test_private_and_reserved_addresses(address):
    assert not network.public_ip(address)
    with pytest.raises(DomainError):
        network.destination(address, 443)


@pytest.mark.parametrize('address', ['1.1.1.1', '8.8.8.8', '2606:4700:4700::1111'])
def test_public_addresses(address):
    assert network.public_ip(address)
    assert network.destination(address, 443) == (address, 443)


@pytest.mark.parametrize('host,port', [('example.com', 22), ('example.com', True), ('localhost@evil.com', 443),
    ('example.com/path', 443), ('example.com\r\nX: y', 443), ('example.com%00', 443)])
def test_target_contract(host, port):
    with pytest.raises(DomainError):
        network.destination(host, port)


async def test_mixed_dns_answers_are_rejected(monkeypatch):
    loop = asyncio.get_running_loop()
    resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443)),
                                      (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))])
    connect = AsyncMock()
    monkeypatch.setattr(loop, 'getaddrinfo', resolver)
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    with pytest.raises(DomainError, match='目标解析'):
        await network.open_public('attacker.example', 443)
    connect.assert_not_called()


EXCEPTION_OWNER = '00000000-0000-4000-8000-000000000009'


@pytest.mark.parametrize('owner,host,port,addresses,allowed', [
    (EXCEPTION_OWNER, 'oauth2.googleapis.com', 443, ['198.18.0.37'], True),
    (EXCEPTION_OWNER, 'GMAIL.GOOGLEAPIS.COM.', 443, ['198.18.255.254'], True),
    (OWNER, 'gmail.googleapis.com', 443, ['198.18.0.36'], False),
    (EXCEPTION_OWNER, 'example.com', 443, ['198.18.0.36'], False),
    (EXCEPTION_OWNER, 'gmail.googleapis.com', 80, ['198.18.0.36'], False),
    (EXCEPTION_OWNER, '198.18.0.36', 443, ['198.18.0.36'], False),
    (EXCEPTION_OWNER, 'gmail.googleapis.com', 443, ['198.19.0.1'], False),
    (EXCEPTION_OWNER, 'gmail.googleapis.com', 443, ['198.18.0.36', '127.0.0.1'], False),
])
async def test_openclash_platform_exception(monkeypatch, owner, host, port, addresses, allowed):
    monkeypatch.setitem(network.OPENCLASH_HTTPS_HOSTS, EXCEPTION_OWNER,
                        frozenset({'oauth2.googleapis.com', 'gmail.googleapis.com'}))
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port)) for ip in addresses]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', AsyncMock(return_value=answers))
    connect = AsyncMock(return_value=(object(), object()))
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    if allowed:
        await network.open_public(host, port, owner)
        connect.assert_awaited_once_with(addresses[0], port, family=socket.AF_INET)
    else:
        with pytest.raises(DomainError) as err:
            await network.open_public(host, port, owner)
        assert err.value.code == 'NETWORK_PRIVATE_TARGET'
        connect.assert_not_called()


async def test_resolved_ip_is_pinned_without_second_name_lookup(monkeypatch):
    loop = asyncio.get_running_loop()
    resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))])
    connect = AsyncMock(return_value=(object(), object()))
    monkeypatch.setattr(loop, 'getaddrinfo', resolver)
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    await network.open_public('public.example', 443)
    connect.assert_awaited_once_with('8.8.8.8', 443, family=socket.AF_INET)
    assert resolver.await_count == 1


async def test_unreachable_ipv6_tries_validated_ipv4_before_sending_bytes(monkeypatch):
    loop = asyncio.get_running_loop()
    resolver = AsyncMock(return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2606:4700:4700::1111', 443, 0, 0)),
                                      (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))])
    reader, writer = object(), object()
    connect = AsyncMock(side_effect=[OSError('IPv6 unreachable'), (reader, writer)])
    monkeypatch.setattr(loop, 'getaddrinfo', resolver)
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    stream = await network.open_public('dual-stack.example', 443)
    assert stream.reader is reader and stream.writer is writer
    assert connect.await_count == 2 and resolver.await_count == 1
    assert connect.await_args_list[0].args == ('2606:4700:4700::1111', 443)
    assert connect.await_args_list[1].args == ('1.1.1.1', 443)


def test_http_absolute_form_is_rewritten_and_proxy_credentials_removed():
    method, host, port, raw = proxy.request(b'POST http://example.com/a?q=1 HTTP/1.1\r\nHost: ignored.invalid\r\nProxy-Authorization: secret\r\nContent-Length: 3\r\n\r\n')
    assert (method, host, port) == ('POST', 'example.com', 80)
    assert raw.startswith(b'POST /a?q=1 HTTP/1.1\r\n')
    assert b'Host: example.com\r\n' in raw and b'Connection: close' in raw
    assert b'secret' not in raw and b'ignored.invalid' not in raw


@pytest.mark.parametrize('raw', [
    b'GET http://example.com/ HTTP/1.1\r\nHost: x\r\nHost: y\r\n\r\n',
    b'GET http://example.com/ HTTP/1.1\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n',
    b'CONNECT example.com:22 HTTP/1.1\r\n\r\n',
    b'CONNECT user:password@example.com:443 HTTP/1.1\r\n\r\n',
    b'GET http://user:password@example.com/ HTTP/1.1\r\n\r\n',
    b'GET /relative HTTP/1.1\r\nHost: example.com\r\n\r\n',
    b'GET http://example.com/ HTTP/1.1\r\n Fold: x\r\n\r\n'])
def test_proxy_parser_rejects_ambiguous_or_unsupported_requests(raw):
    with pytest.raises(proxy.ProxyError):
        proxy.request(raw)


def envelope(owner=OWNER, host='example.com', port=443):
    value = {'owner': owner, 'instance': str(uuid4()), 'containerId': 'f' * 64, 'host': host, 'port': port}
    raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    stamp = str(time.time_ns())
    return {'timestamp': stamp, 'signature': network.signature(KEY, stamp, raw), 'request': value}


def test_signed_owner_and_target_cannot_be_changed_or_replayed(monkeypatch, tmp_path):
    monkeypatch.setattr(network, 'bridge_key', lambda: KEY)
    server = network.NetworkServer(None, None, tmp_path / 'route.sock')
    signed = envelope()
    changed = json.loads(json.dumps(signed))
    changed['request']['owner'] = str(uuid4())
    with pytest.raises(DomainError):
        server.verify(changed)
    assert server.verify(signed)['owner'] == OWNER
    with pytest.raises(DomainError, match='网络请求已使用'):
        server.verify(signed)


async def test_connect_stream_and_revocation_use_real_uds(monkeypatch, tmp_path):
    monkeypatch.setattr(network, 'bridge_key', lambda: KEY)
    # The fixture process runs as the ordinary manager account, not host root.
    monkeypatch.setattr(network, 'trusted_peer', lambda _: True)
    monkeypatch.setattr(network, 'POLICY_INTERVAL', 0.03)
    active = True
    remote_writers = set()
    async def echo(reader, writer):
        remote_writers.add(writer)
        try:
            while data := await reader.read(32768):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            remote_writers.discard(writer)
    upstream = await asyncio.start_server(echo, '127.0.0.1', 0)
    port = upstream.sockets[0].getsockname()[1]
    async def open_test(host, requested_port, owner):
        assert owner == OWNER
        assert (host, requested_port) == ('example.com', 443)
        return network.Stream(*(await asyncio.open_connection('127.0.0.1', port)))
    monkeypatch.setattr(network, 'open_public', open_test)
    server = network.NetworkServer(None, None, tmp_path / 'network.sock')
    async def choose(owner):
        assert owner == OWNER
        if not active:
            raise DomainError(403, 'NETWORK_ACCESS_DENIED', 'revoked')
        return {'effectiveRoute': 'platform'}, ('platform',)
    monkeypatch.setattr(server, 'choose', choose)
    await server.start()
    reader, writer = await asyncio.open_unix_connection(str(server.path))
    try:
        writer.write(json.dumps(envelope()).encode() + b'\n')
        await writer.drain()
        assert json.loads(await reader.readline()) == {'ok': True}
        for _ in range(8):
            payload = bytes(range(256)) * 200
            writer.write(payload)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(len(payload)), 2) == payload
        active = False
        await server.reconcile()
        assert await asyncio.wait_for(reader.read(), 2) == b''
        assert not server.active
    finally:
        writer.close()
        await writer.wait_closed()
        await server.close()
        upstream.close()
        await upstream.wait_closed()
        for remote in list(remote_writers):
            remote.close()


async def test_local_http_proxy_connect_is_transparent(tmp_path):
    sockets = set()
    async def fake_broker(reader, writer):
        sockets.add(writer)
        try:
            assert json.loads(await reader.readline()) == {'host': 'example.com', 'port': 443}
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            while data := await reader.read(32768):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            sockets.discard(writer)
    socket_path = str(tmp_path / 'tenant.sock')
    broker = await asyncio.start_unix_server(fake_broker, path=socket_path)
    local = await asyncio.start_server(lambda r, w: proxy.handle(r, w, socket_path), '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', local.sockets[0].getsockname()[1])
    try:
        writer.write(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n')
        await writer.drain()
        assert (await reader.readuntil(b'\r\n\r\n')).startswith(b'HTTP/1.1 200')
        payload = b'\x16\x03\x01' + bytes(range(256)) * 100
        writer.write(payload)
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(len(payload)), 2) == payload
    finally:
        writer.close()
        await writer.wait_closed()
        local.close()
        await local.wait_closed()
        broker.close()
        await broker.wait_closed()
        for stream in list(sockets):
            stream.close()


@pytest.mark.parametrize('method', ['CONNECT', 'POST'])
async def test_local_proxy_half_close_keeps_delayed_response(method, tmp_path):
    payload = b'request body'
    response = b'HTTP/1.1 200 OK\r\nContent-Length: 131072\r\nConnection: close\r\n\r\n' + b'r' * 131072
    requests = []
    async def broker(reader, writer):
        try:
            header = json.loads(await reader.readline())
            assert header == {'host': 'example.com', 'port': 443 if method == 'CONNECT' else 80}
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            requests.append(await reader.read())
            await asyncio.sleep(.02)
            writer.write(response)
            await writer.drain()
            writer.write_eof()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    socket_path = str(tmp_path / 'half.sock')
    peer = await asyncio.start_unix_server(broker, path=socket_path)
    local = await asyncio.start_server(lambda r, w: proxy.handle(r, w, socket_path), '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', local.sockets[0].getsockname()[1])
    try:
        if method == 'CONNECT':
            writer.write(b'CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n')
            await writer.drain()
            assert b'200' in await reader.readuntil(b'\r\n\r\n')
        else:
            writer.write(b'POST http://example.com/receive HTTP/1.1\r\nHost: example.com\r\nContent-Length: 12\r\n\r\n')
        writer.write(payload)
        await writer.drain()
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 2) == response
        assert requests[0].endswith(payload)
        if method == 'POST':
            assert requests[0].startswith(b'POST /receive HTTP/1.1\r\n')
    finally:
        writer.close()
        await writer.wait_closed()
        local.close(); peer.close()
        await local.wait_closed(); await peer.wait_closed()


async def test_backend_tunnel_half_close_keeps_delayed_upstream_response(monkeypatch, tmp_path):
    monkeypatch.setattr(network, 'bridge_key', lambda: KEY)
    monkeypatch.setattr(network, 'trusted_peer', lambda _: True)
    payload = b'body' * 16384
    response = b'response' * 16384
    async def upstream(reader, writer):
        try:
            assert await reader.read() == payload
            await asyncio.sleep(.02)
            writer.write(response)
            await writer.drain()
            writer.write_eof()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    peer = await asyncio.start_server(upstream, '127.0.0.1', 0)
    port = peer.sockets[0].getsockname()[1]
    monkeypatch.setattr(network, 'open_public', AsyncMock(side_effect=lambda *_: None))
    async def open_test(*_):
        return network.Stream(*(await asyncio.open_connection('127.0.0.1', port)))
    monkeypatch.setattr(network, 'open_public', open_test)
    server = network.NetworkServer(None, None, tmp_path / 'half.sock')
    monkeypatch.setattr(server, 'choose', AsyncMock(return_value=({'effectiveRoute': 'platform'}, ('platform',))))
    await server.start()
    reader, writer = await asyncio.open_unix_connection(str(server.path))
    try:
        writer.write(json.dumps(envelope()).encode() + b'\n')
        await writer.drain()
        assert json.loads(await reader.readline()) == {'ok': True}
        writer.write(payload)
        await writer.drain()
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 2) == response
    finally:
        writer.close(); await writer.wait_closed()
        await server.close()
        peer.close(); await peer.wait_closed()
