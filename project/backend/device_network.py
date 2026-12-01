"""Bounded, owner-only byte streams over an explicitly enabled device connection.

Network sharing is independent of desktop control. Stream bytes and destination
credentials are transient and never copied into task storage or ordinary logs.
"""
import asyncio
import base64
import binascii
from contextlib import suppress
import ipaddress
import re
import time
from uuid import uuid4

from .device_permissions import network_allowed
from .domain import fail, fields, uid

CHUNK = 32768
MAX_STREAMS = 8
MAX_BYTES = 512 * 1024 * 1024
IDLE_TIMEOUT = 120
MAX_LIFETIME = 30 * 60


def validate_destination(host, port):
    if type(port) is not int or port not in (80, 443):
        fail(400, 'DEVICE_PROXY_DESTINATION', '客户端代理仅支持公网 HTTP/HTTPS 的 80 和 443 端口')
    if not isinstance(host, str) or not 1 <= len(host) <= 253 or host != host.strip():
        fail(400, 'DEVICE_PROXY_DESTINATION', '代理目标地址无效')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            hostname = host.encode('idna').decode('ascii').lower().rstrip('.')
        except (UnicodeError, ValueError):
            fail(400, 'DEVICE_PROXY_DESTINATION', '代理目标地址无效')
        if (not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', hostname)
                or any(not 1 <= len(label) <= 63 or label.startswith('-') or label.endswith('-') for label in hostname.split('.'))
                or '.' not in hostname or hostname.endswith(('.localhost', '.local', '.internal'))):
            fail(400, 'DEVICE_PROXY_DESTINATION', '仅允许公网域名或公网 IP')
        return hostname, port
    if not address.is_global or address.is_multicast or address.is_unspecified:
        fail(403, 'DEVICE_PROXY_PRIVATE_ADDRESS', '客户端代理不允许访问本机、局域网或保留地址')
    if address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo or address not in ipaddress.ip_network('2000::/3')):
        fail(403, 'DEVICE_PROXY_PRIVATE_ADDRESS', '客户端代理不允许访问转换或保留地址')
    return str(address), port


class DeviceTunnel:
    def __init__(self, service, identity, live):
        self.service, self.identity, self.live = service, identity, live
        self.epoch = live.network_epoch
        self.id = str(uuid4())
        self.opened = asyncio.get_running_loop().create_future()
        self.incoming = asyncio.Queue(maxsize=2)
        self.write_lock = asyncio.Lock()
        self.read_lock = asyncio.Lock()
        self.pending_ack = None
        self.send_seq = self.receive_seq = 0
        self.sent_bytes = self.received_bytes = 0
        self.buffer = b''
        self.closed = False
        self.write_closed = False
        self.read_closed = False
        self.error = None
        self.deadline = time.monotonic() + MAX_LIFETIME
        self.expiry = asyncio.create_task(self._expire())

    async def _expire(self):
        await asyncio.sleep(MAX_LIFETIME)
        await self.close('DEVICE_PROXY_LIFETIME')

    def _check_policy(self):
        if self.epoch != self.live.network_epoch or self.error:
            raise ConnectionError(self.error or 'DEVICE_PERMISSIONS_CHANGED')

    def _available(self):
        self._check_policy()
        if (self.closed or self.service.connections.get(self.identity) is not self.live
                or not self.live.network_enabled or time.monotonic() - self.live.last_seen > 65
                or time.monotonic() > self.deadline):
            raise ConnectionError(self.error or 'DEVICE_PROXY_CLOSED')

    async def write(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError('bytes required')
        async with self.write_lock:
            if self.write_closed:
                raise ConnectionError('DEVICE_PROXY_WRITE_CLOSED')
            for offset in range(0, len(data), CHUNK):
                self._available()
                part = bytes(data[offset:offset + CHUNK])
                if self.sent_bytes + len(part) > MAX_BYTES:
                    await self.close('DEVICE_PROXY_LIMIT')
                    raise ConnectionError('DEVICE_PROXY_LIMIT')
                self.send_seq += 1
                self.pending_ack = asyncio.get_running_loop().create_future()
                try:
                    await self.live.send({'type': 'proxy.data', 'streamId': self.id, 'seq': self.send_seq,
                                          'data': base64.b64encode(part).decode('ascii')}, guard=self._available)
                    if not await asyncio.wait_for(self.pending_ack, IDLE_TIMEOUT):
                        raise ConnectionError(self.error or 'DEVICE_PROXY_CLOSED')
                    self.sent_bytes += len(part)
                except BaseException:
                    await self.close('DEVICE_PROXY_WRITE_FAILED')
                    raise
                finally:
                    self.pending_ack = None

    async def read(self, n=CHUNK):
        if type(n) is not int or n < 1:
            raise ValueError('positive read size required')
        async with self.read_lock:
            self._check_policy()
            if not self.buffer:
                if (self.closed or self.read_closed) and self.incoming.empty():
                    if self.error:
                        raise ConnectionError(self.error)
                    return b''
                try:
                    item = await asyncio.wait_for(self.incoming.get(), IDLE_TIMEOUT)
                except BaseException:
                    await self.close('DEVICE_PROXY_READ_FAILED')
                    raise
                if item is None:
                    if self.error:
                        raise ConnectionError(self.error)
                    return b''
                seq, self.buffer = item
                if not self.closed:
                    await self.live.send({'type': 'proxy.ack', 'streamId': self.id, 'seq': seq}, guard=self._check_policy)
            self._check_policy()
            result, self.buffer = self.buffer[:n], self.buffer[n:]
            return result

    async def write_eof(self):
        """Half-close the device's TCP write side without losing its response."""
        async with self.write_lock:
            if self.write_closed:
                return
            self._available()
            self.write_closed = True
            try:
                await self.live.send({'type': 'proxy.eof', 'streamId': self.id}, guard=self._available)
            except BaseException:
                await self.close('DEVICE_PROXY_WRITE_FAILED')
                raise
            if self.read_closed:
                await self.close(notify=False)

    async def send(self, data):
        return await self.write(data)

    async def receive(self, n=CHUNK):
        return await self.read(n)

    async def close(self, error=None, notify=True):
        if self.closed:
            return
        self.closed, self.error = True, error
        self.live.network_streams.pop(self.id, None)
        if self.expiry is not asyncio.current_task():
            self.expiry.cancel()
        if not self.opened.done():
            self.opened.set_result(False)
        if self.pending_ack is not None and not self.pending_ack.done():
            self.pending_ack.set_result(False)
        # Never discard already received final response bytes on normal EOF.
        if not self.incoming.full():
            self.incoming.put_nowait(None)
        if notify:
            with suppress(Exception):
                await self.live.send({'type': 'proxy.close', 'streamId': self.id})


async def close_device_tunnels(live, error='DEVICE_PROXY_CLOSED', notify=True):
    await asyncio.gather(*(stream.close(error, notify=notify) for stream in list(live.network_streams.values())))


def configure_network(live, value, initial=False):
    fields(value, ('protocol', 'enabled'))
    if (type(value.get('protocol')) is not int or value['protocol'] != 1
            or type(value.get('enabled')) is not bool or (not initial and not live.network_capable)):
        fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理协议无效')
    live.network_capable = True
    live.network_enabled = value['enabled']


async def receive_network_message(live, value):
    kind = value.get('type')
    if not live.network_capable:
        fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端未协商网络代理协议')
    allowed = {'proxy.opened': ('type', 'streamId'), 'proxy.data': ('type', 'streamId', 'seq', 'data'),
               'proxy.ack': ('type', 'streamId', 'seq'), 'proxy.eof': ('type', 'streamId'), 'proxy.close': ('type', 'streamId', 'error')}
    if kind not in allowed:
        fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理消息无效')
    fields(value, allowed[kind])
    stream = live.network_streams.get(uid(value.get('streamId')))
    if stream is None:
        # A local close/revocation can cross an already in-flight final frame.
        return
    if kind == 'proxy.close':
        reason = value.get('error')
        if reason is not None and (not isinstance(reason, str) or not re.fullmatch(r'[A-Z0-9_]{1,64}', reason)):
            fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理错误码无效')
        await stream.close(reason, notify=False)
    elif not live.network_enabled:
        await stream.close('DEVICE_PROXY_DISABLED')
    elif kind == 'proxy.opened':
        if not stream.opened.done():
            stream.opened.set_result(True)
    elif kind == 'proxy.eof':
        if not stream.opened.done() or not stream.opened.result() or stream.read_closed:
            fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理结束帧无效')
        stream.read_closed = True
        try:
            stream.incoming.put_nowait(None)
        except asyncio.QueueFull:
            await stream.close('DEVICE_PROXY_BACKPRESSURE')
            return
        if stream.write_closed:
            await stream.close(notify=False)
    elif kind == 'proxy.ack':
        if type(value.get('seq')) is not int or value['seq'] != stream.send_seq:
            fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理流序号无效')
        if stream.pending_ack is not None and not stream.pending_ack.done():
            stream.pending_ack.set_result(True)
    elif kind == 'proxy.data':
        if (stream.read_closed or not stream.opened.done() or not stream.opened.result() or type(value.get('seq')) is not int
                or value['seq'] != stream.receive_seq + 1 or not isinstance(value.get('data'), str)
                or not 1 <= len(value['data']) <= (CHUNK + 2) // 3 * 4):
            fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理数据帧无效')
        try:
            data = base64.b64decode(value['data'], validate=True)
        except (ValueError, binascii.Error):
            fail(400, 'DEVICE_PROXY_PROTOCOL', '客户端网络代理编码无效')
        if not 1 <= len(data) <= CHUNK or stream.received_bytes + len(data) > MAX_BYTES:
            await stream.close('DEVICE_PROXY_LIMIT')
            return
        stream.receive_seq += 1
        stream.received_bytes += len(data)
        try:
            stream.incoming.put_nowait((stream.receive_seq, data))
        except asyncio.QueueFull:
            await stream.close('DEVICE_PROXY_BACKPRESSURE')


async def open_device_tunnel(db, service, owner, device_id, host, port):
    """Open one explicitly selected owner's transient network stream, never replay."""
    from .devices import _authenticate_hash
    owner = uid(owner)
    host, port = validate_destination(host, port)
    if device_id is None:
        # Derive candidates from DB ownership, not a user-provided connection map.
        rows = await db.query('SELECT id,platform,client_version,permission_protocol_seen,permission_policy,permission_configured FROM devices WHERE owner_id=$1 AND revoked_at IS NULL', [owner])
        candidates = [str(row['id']) for row in rows if (live := service.connections.get(str(row['id'])))
                      and live.network_capable and live.network_enabled and network_allowed(live, row) and time.monotonic() - live.last_seen < 65]
        if len(candidates) != 1:
            fail(409, 'DEVICE_PROXY_SELECTION_REQUIRED' if candidates else 'DEVICE_PROXY_UNAVAILABLE',
                 '请选择提供网络的本人电脑' if candidates else '没有已开启网络代理的在线电脑')
        device_id = candidates[0]
    identity = uid(device_id)
    async with service.connection_lock:
        live = service.connections.get(identity)
        if not live or time.monotonic() - live.last_seen >= 65:
            fail(409, 'DEVICE_OFFLINE', '网络出口电脑不在线')
        row = await _authenticate_hash(db, live.token_hash)
        if str(row['id']) != identity or str(row['owner_id']) != owner:
            fail(404, 'DEVICE_NOT_FOUND', '未找到本人已绑定的电脑')
        if not network_allowed(live, row):
            fail(403, 'DEVICE_PERMISSION_DENIED', '当前权限策略不允许使用该电脑的网络出口')
        if not live.network_capable or not live.network_enabled:
            fail(409, 'DEVICE_PROXY_DISABLED', '请在电脑客户端开启允许助手使用本机网络')
        if live.update_state in ('checking', 'downloading', 'restarting'):
            fail(409, 'CLIENT_UPDATE_BUSY', '网络出口客户端正在更新')
        if len(live.network_streams) >= MAX_STREAMS:
            fail(429, 'DEVICE_PROXY_LIMIT', '电脑网络代理并发已达上限')
        stream = DeviceTunnel(service, identity, live)
        live.network_streams[stream.id] = stream
        try:
            await live.send({'type': 'proxy.open', 'streamId': stream.id, 'host': host, 'port': port})
        except BaseException:
            await stream.close('DEVICE_PROXY_OPEN_FAILED', notify=False)
            raise
    try:
        ready = await asyncio.wait_for(asyncio.shield(stream.opened), 20)
        if not ready:
            fail(502, stream.error or 'DEVICE_PROXY_OPEN_FAILED', '客户端无法建立公网连接')
        stream._available()
        return stream
    except BaseException:
        await stream.close('DEVICE_PROXY_OPEN_FAILED')
        raise
