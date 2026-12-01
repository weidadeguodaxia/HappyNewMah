"""Owner-bound HTTP/HTTPS egress, with policy enforced outside tenant containers.

The trusted host broker authenticates the kernel peer and signs a destination
handshake. This service decides the route, pins DNS, and relays bytes without
logging URLs, payloads, credentials or TLS plaintext. No request is retried.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time

from .domain import DomainError, admin, audit, fail, fields, uid

MAX_HEADER = 8192
CHUNK = 32768
POLICY_INTERVAL = 2
CONNECT_TIMEOUT = 15
IDLE_TIMEOUT = 120
SESSION_TIMEOUT = 3600
MAX_OWNER = 12
MAX_GLOBAL = 96

# Deployments may define an owner-specific OpenClash exception.
# The owner comes from the authenticated broker, never from proxy headers.
OPENCLASH_POOL = ipaddress.IPv4Network('198.18.0.0/16')
OPENCLASH_HTTPS_HOSTS: dict[str, frozenset[str]] = {}


async def policy(db, owner):
    row = await db.one('''SELECT u.id,u.display_name,u.username,u.status,u.group_id,g.name AS group_name,g.permissions,
        COALESCE(gp.install_extensions,true) AS group_install_extensions,
        COALESCE(gp.platform_network,false) AS group_platform_network,
        COALESCE(gp.revision,0) AS group_revision,
        up.install_extensions AS user_install_extensions,up.platform_network AS user_platform_network,
        COALESCE(up.revision,0) AS user_revision,
        COALESCE(np.route,'auto') AS route,np.device_id,COALESCE(np.revision,0) AS settings_revision
        FROM users u JOIN user_groups g ON g.id=u.group_id
        LEFT JOIN network_group_policies gp ON gp.group_id=g.id
        LEFT JOIN network_user_policies up ON up.owner_id=u.id
        LEFT JOIN network_preferences np ON np.owner_id=u.id WHERE u.id=$1''', [uid(owner)])
    if not row:
        fail(404, 'NOT_FOUND', '未找到用户')
    active = row['status'] == 'active' and row['permissions'].get('startProfile', False)
    group = {'installExtensions': row['group_install_extensions'], 'platformNetwork': row['group_platform_network']}
    overrides = {'installExtensions': row['user_install_extensions'], 'platformNetwork': row['user_platform_network']}
    effective = {key: group[key] if overrides[key] is None else overrides[key] for key in group}
    return {'ownerId': str(row['id']), 'name': row['display_name'], 'username': row['username'],
            'groupId': str(row['group_id']), 'groupName': row['group_name'], 'active': active,
            **{key: bool(active and value) for key, value in effective.items()},
            'groupPolicy': group, 'userOverrides': overrides,
            'groupRevision': row['group_revision'], 'userRevision': row['user_revision'],
            'route': row['route'], 'deviceId': str(row['device_id']) if row['device_id'] else None,
            'revision': row['settings_revision']}


async def authorize_extensions(db, actor, owner):
    if str(actor['id']) != uid(owner):
        fail(403, 'PERMISSION_DENIED', '只能修改本人扩展')
    value = await policy(db, owner)
    if not value['active'] or not value['installExtensions']:
        fail(403, 'EXTENSIONS_NOT_ALLOWED', '当前账户未获安装扩展权限')
    return value


async def available_devices(db, service, owner):
    from .devices import device_view
    rows = await db.query('SELECT * FROM devices WHERE owner_id=$1 AND revoked_at IS NULL ORDER BY created_at', [owner])
    result = []
    for row in rows:
        value = device_view(row, service.connections.get(str(row['id'])) if service else None)
        result.append({key: value.get(key, False) for key in ('id', 'name', 'online', 'networkEnabled', 'supportsNetwork')})
    return result


async def status(db, service, owner):
    value = await policy(db, owner)
    devices = await available_devices(db, service, owner)
    selected = value['deviceId']
    ready = [d for d in devices if d['online'] and d['networkEnabled'] and (not selected or d['id'] == selected)]
    route = None
    if value['active']:
        if value['route'] in ('auto', 'platform') and value['platformNetwork']:
            route = 'platform'
        elif value['route'] in ('auto', 'device') and len(ready) == 1:
            route = 'device'
    value.update(devices=devices, effectiveRoute=route, effectiveDeviceId=ready[0]['id'] if route == 'device' else None,
                 proxyUrl='http://127.0.0.1:18890', protocols=['http', 'https'], ports=[80, 443])
    return {'network': value}


def revision(body):
    value = body.get('expectedRevision')
    if type(value) is not int or value < 0:
        fail(400, 'NETWORK_INVALID_REVISION', '请先刷新网络设置')
    return value


async def handle(db, actor, method, path, body, device_service=None):
    """Called only after the app's session, origin and CSRF checks."""
    if path == '/api/admin/network' and method == 'GET':
        admin(actor)
        groups = await db.query('''SELECT g.id,g.name,COALESCE(p.install_extensions,true) AS install_extensions,
            COALESCE(p.platform_network,false) AS platform_network,COALESCE(p.revision,0) AS revision
            FROM user_groups g LEFT JOIN network_group_policies p ON p.group_id=g.id ORDER BY g.name''')
        users = await db.query('SELECT id FROM users ORDER BY created_at')
        policies = [await policy(db, str(u['id'])) for u in users]
        return {'groups': [{'id': str(g['id']), 'name': g['name'], 'installExtensions': g['install_extensions'],
                            'platformNetwork': g['platform_network'], 'revision': g['revision']} for g in groups],
                'users': [{'id': p['ownerId'], 'displayName': p['name'], 'username': p['username'],
                           'groupId': p['groupId'], 'revision': p['userRevision'], **p['userOverrides'],
                           'effective': {'installExtensions': p['installExtensions'], 'platformNetwork': p['platformNetwork']}}
                          for p in policies]}
    match = re.fullmatch(r'/api/network/([^/]+)/(status|settings)', path)
    if match:
        owner, action = uid(match[1]), match[2]
        if str(actor['id']) != owner and actor['role'] != 'admin':
            fail(404, 'NOT_FOUND', '未找到网络设置')
        if action == 'status' and method == 'GET':
            return await status(db, device_service, owner)
        if action == 'settings' and method in ('PUT', 'PATCH'):
            if str(actor['id']) != owner:
                fail(403, 'PERMISSION_DENIED', '只能修改本人的网络出口')
            fields(body, ('route', 'deviceId', 'expectedRevision'))
            expected = revision(body)
            if body.get('route') not in ('auto', 'platform', 'device'):
                fail(400, 'NETWORK_INVALID_ROUTE', '请选择自动、平台或本人电脑出口')
            device = uid(body['deviceId']) if body.get('deviceId') is not None else None
            async with db.transaction(policy=True) as c:
                current = await policy(c, owner)
                if not current['active']:
                    fail(403, 'ACCOUNT_DISABLED', '账户不可用或未获运行权限')
                if current['revision'] != expected:
                    fail(409, 'NETWORK_POLICY_CONFLICT', '网络设置已变化，请刷新后重试')
                if device and not await c.one('SELECT id FROM devices WHERE id=$1 AND owner_id=$2 AND revoked_at IS NULL', [device, owner]):
                    fail(404, 'DEVICE_NOT_FOUND', '未找到本人的可用电脑')
                if body['route'] == 'platform' and not current['platformNetwork']:
                    fail(403, 'NETWORK_PLATFORM_DENIED', '管理员尚未开放平台公网出口')
                await c.query('''INSERT INTO network_preferences(owner_id,route,device_id) VALUES($1,$2,$3)
                    ON CONFLICT(owner_id) DO UPDATE SET route=$2,device_id=$3,revision=network_preferences.revision+1,updated_at=now()''',
                              [owner, body['route'], device])
                await audit(c, actor['id'], 'network.route.changed', owner, {'route': body['route'], 'deviceId': device})
            return await status(db, device_service, owner)
    match = re.fullmatch(r'/api/admin/network/(groups|users)/([^/]+)/policy', path)
    if match and method in ('PUT', 'PATCH'):
        admin(actor)
        kind, identity = match[1], uid(match[2])
        fields(body, ('installExtensions', 'platformNetwork', 'expectedRevision'))
        expected = revision(body)
        nullable = kind == 'users'
        for key in ('installExtensions', 'platformNetwork'):
            if key not in body or (type(body[key]) is not bool and not (nullable and body[key] is None)):
                fail(400, 'NETWORK_INVALID_POLICY', '权限必须明确选择允许、拒绝或继承用户组')
        async with db.transaction(policy=True) as c:
            table, column, source = ('network_group_policies', 'group_id', 'user_groups') if kind == 'groups' else ('network_user_policies', 'owner_id', 'users')
            if not await c.one(f'SELECT id FROM {source} WHERE id=$1 FOR UPDATE', [identity]):
                fail(404, 'NOT_FOUND', '未找到用户或用户组')
            row = await c.one(f'SELECT revision FROM {table} WHERE {column}=$1', [identity])
            if (row['revision'] if row else 0) != expected:
                fail(409, 'NETWORK_POLICY_CONFLICT', '权限设置已变化，请刷新后重试')
            await c.query(f'''INSERT INTO {table}({column},install_extensions,platform_network) VALUES($1,$2,$3)
                ON CONFLICT({column}) DO UPDATE SET install_extensions=$2,platform_network=$3,revision={table}.revision+1,updated_at=now()''',
                          [identity, body['installExtensions'], body['platformNetwork']])
            await audit(c, actor['id'], 'network.' + kind + '.policy.changed', identity,
                        {'installExtensions': body['installExtensions'], 'platformNetwork': body['platformNetwork']})
        return {'ok': True, 'revision': expected + 1}
    fail(404, 'NOT_FOUND', '未找到网络接口')


def destination(host, port):
    if (not isinstance(host, str) or not 1 <= len(host) <= 253 or type(port) is not int or port not in (80, 443)
            or any(ord(c) <= 32 or ord(c) >= 127 for c in host) or any(c in host for c in '/\\@%?#')):
        fail(400, 'NETWORK_INVALID_TARGET', '仅支持有效的公网 HTTP/HTTPS 目标和 80/443 端口')
    host = host.rstrip('.').lower()
    try:
        address = ipaddress.ip_address(host)
        if not public_ip(address):
            fail(403, 'NETWORK_PRIVATE_TARGET', '代理不允许访问内网或保留地址')
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', host):
            fail(400, 'NETWORK_INVALID_TARGET', '目标主机名无效')
    return host, port


def public_ip(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return public_ip(address.ipv4_mapped)
        if address.sixtofour or address.teredo:
            return False
        # A public NAT64 prefix must not translate into an internal IPv4 target.
        if address in ipaddress.IPv6Network('64:ff9b::/96'):
            return False
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and not address.is_unspecified and not address.is_loopback and not address.is_link_local)


async def open_public(host, port, owner=None):
    host, port = destination(host, port)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(CONNECT_TIMEOUT):
        answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        allow_pool = port == 443 and host in OPENCLASH_HTTPS_HOSTS.get(owner, ())
        if not answers or not all(public_ip(addr[0]) or (
                allow_pool and family == socket.AF_INET and ipaddress.ip_address(addr[0]) in OPENCLASH_POOL
        ) for family, _, _, _, addr in answers):
            fail(403, 'NETWORK_PRIVATE_TARGET', '目标解析包含内网或保留地址')
        # No application byte has been sent yet: try the other validated IPs
        # when an address family has no route. Never resolve the name again.
        attempted = set()
        last_error = None
        for address in answers:
            key = address[0], address[4][0]
            if key in attempted:
                continue
            attempted.add(key)
            try:
                async with asyncio.timeout(4):
                    reader, writer = await asyncio.open_connection(address[4][0], port, family=address[0])
                    return Stream(reader, writer)
            except (OSError, TimeoutError) as error:
                last_error = error
        raise last_error or OSError('No public target address connected')


class Stream:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def read(self, n=CHUNK):
        return await self.reader.read(n)

    async def write(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def write_eof(self):
        if self.writer.can_write_eof():
            self.writer.write_eof()
            await self.writer.drain()

    async def close(self):
        self.writer.close()
        with contextlib.suppress(Exception):
            await self.writer.wait_closed()


def signature(key, stamp, raw):
    message = b'hnm-network-v1\n' + stamp.encode() + b'\n' + hashlib.sha256(raw).hexdigest().encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def bridge_key():
    path = Path(os.getenv('HM_NETWORK_BRIDGE_KEY_FILE', '/home/lion/.config/happynewmah/network-bridge.key'))
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Unsafe network bridge key')
        key = handle.read(129).strip()
    if not re.fullmatch(rb'[a-f0-9]{64}', key):
        raise ValueError('Invalid network bridge key')
    return key


def trusted_peer(writer):
    peer = writer.get_extra_info('socket')
    _, peer_uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    return peer_uid == 0


class NetworkServer:
    def __init__(self, db, device_service, path=None):
        self.db, self.devices = db, device_service
        self.path = Path(path or os.getenv('HM_NETWORK_SOCKET', '/home/lion/.config/happynewmah/network-routing.sock'))
        self.server = None
        self.tasks = set()
        self.active = {}
        self.session_policies = {}
        self.seen = {}
        self.inode = None

    async def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            info = self.path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError('Unsafe existing network socket')
            self.path.unlink()
        except FileNotFoundError:
            pass
        self.server = await asyncio.start_unix_server(self.handle, path=str(self.path), limit=MAX_HEADER + 1, backlog=32)
        os.chmod(self.path, 0o600)
        self.inode = self.path.stat().st_ino

    async def close(self):
        if self.server:
            self.server.close()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.server:
            await self.server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            info = self.path.lstat()
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid() and info.st_ino == self.inode:
                self.path.unlink()

    def verify(self, value):
        if not isinstance(value, dict) or set(value) != {'timestamp', 'signature', 'request'}:
            fail(401, 'NETWORK_INVALID_SIGNATURE', '网络通道认证失败')
        stamp, supplied, request = value['timestamp'], value['signature'], value['request']
        if (not isinstance(stamp, str) or not re.fullmatch('[0-9]{19}', stamp)
                or abs(time.time_ns() - int(stamp)) > 30_000_000_000
                or not isinstance(supplied, str) or not re.fullmatch('[a-f0-9]{64}', supplied)):
            fail(401, 'NETWORK_INVALID_SIGNATURE', '网络通道认证失败')
        if not isinstance(request, dict) or set(request) != {'owner', 'instance', 'containerId', 'host', 'port'}:
            fail(400, 'NETWORK_INVALID_REQUEST', '网络请求无效')
        uid(request['owner']); uid(request['instance'])
        if not isinstance(request['containerId'], str) or not re.fullmatch('[a-f0-9]{64}', request['containerId']):
            fail(400, 'NETWORK_INVALID_REQUEST', '运行环境身份无效')
        raw = json.dumps(request, separators=(',', ':'), sort_keys=True).encode()
        if not hmac.compare_digest(signature(bridge_key(), stamp, raw), supplied):
            fail(401, 'NETWORK_INVALID_SIGNATURE', '网络通道认证失败')
        now = time.monotonic()
        self.seen = {key: created for key, created in self.seen.items() if now - created < 60}
        if supplied in self.seen or len(self.seen) >= 8192:
            fail(401, 'NETWORK_REPLAY_REJECTED', '网络请求已使用或通道繁忙')
        self.seen[supplied] = now
        destination(request['host'], request['port'])
        return request

    async def choose(self, owner):
        value = await status(self.db, self.devices, owner)
        value = value['network']
        if not value['active']:
            fail(403, 'NETWORK_ACCESS_DENIED', '账户不可用或未获运行权限')
        if value['effectiveRoute'] is None:
            fail(403, 'NETWORK_NO_ROUTE', '平台公网出口未开放，或本人电脑未开启网络代理；请选择一台在线电脑')
        # Revisions and group identity detect settings changes and policy revocation.
        fingerprint = (value['groupId'], value['groupRevision'], value['userRevision'], value['revision'],
                       value['effectiveRoute'], value['effectiveDeviceId'])
        return value, fingerprint

    async def guard(self, owner, fingerprint):
        while True:
            await asyncio.sleep(POLICY_INTERVAL)
            _, current = await self.choose(owner)
            if current != fingerprint:
                fail(403, 'NETWORK_POLICY_CHANGED', '网络权限或出口已变化，连接已关闭')

    async def reconcile(self):
        """Immediately close streams whose policy, account, or selected route changed."""
        for task, (owner, fingerprint) in list(self.session_policies.items()):
            try:
                _, current = await self.choose(owner)
                if current != fingerprint:
                    task.cancel()
            except Exception:
                task.cancel()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        remote = None
        owner = None
        acknowledged = False
        counted = False
        try:
            async with asyncio.timeout(SESSION_TIMEOUT):
                if not trusted_peer(writer):
                    fail(403, 'NETWORK_PEER_REJECTED', '仅允许可信网络代理访问')
                raw = await asyncio.wait_for(reader.readline(), CONNECT_TIMEOUT)
                if len(raw) > MAX_HEADER or not raw.endswith(b'\n'):
                    fail(400, 'NETWORK_INVALID_REQUEST', '网络请求过长或格式无效')
                request = self.verify(json.loads(raw))
                owner = request['owner']
                if len(self.tasks) > MAX_GLOBAL or self.active.get(owner, 0) >= MAX_OWNER:
                    fail(429, 'NETWORK_BUSY', '网络连接数已达上限')
                value, fingerprint = await self.choose(owner)
                self.active[owner] = self.active.get(owner, 0) + 1
                counted = True
                self.session_policies[task] = (owner, fingerprint)
                if value['effectiveRoute'] == 'platform':
                    remote = await open_public(request['host'], request['port'], owner)
                else:
                    from .device_network import open_device_tunnel
                    remote = await open_device_tunnel(self.db, self.devices, owner, value['effectiveDeviceId'], request['host'], request['port'])
                # Permission may be revoked while DNS or the client connects.
                _, current = await self.choose(owner)
                if current != fingerprint:
                    fail(403, 'NETWORK_POLICY_CHANGED', '网络权限已变化')
                writer.write(b'{"ok":true}\n')
                await writer.drain()
                acknowledged = True
                async def upload():
                    while True:
                        data = await asyncio.wait_for(reader.read(CHUNK), IDLE_TIMEOUT)
                        if not data:
                            await remote.write_eof()
                            return
                        await asyncio.wait_for(remote.write(data), IDLE_TIMEOUT)
                async def download():
                    while True:
                        data = await asyncio.wait_for(remote.read(CHUNK), IDLE_TIMEOUT)
                        if not data:
                            if writer.can_write_eof():
                                writer.write_eof()
                                await writer.drain()
                            return
                        writer.write(data)
                        await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
                children = [asyncio.create_task(upload()), asyncio.create_task(download()), asyncio.create_task(self.guard(owner, fingerprint))]
                try:
                    pumps = set(children[:2])
                    while pumps:
                        done, _ = await asyncio.wait(pumps | {children[2]}, return_when=asyncio.FIRST_COMPLETED)
                        if children[2] in done:
                            children[2].result()
                            raise ConnectionError('Network policy watcher stopped')
                        for child in done:
                            child.result()
                            pumps.discard(child)
                finally:
                    for child in children:
                        child.cancel()
                    await asyncio.gather(*children, return_exceptions=True)
        except DomainError as error:
            if not acknowledged:
                writer.write(json.dumps({'ok': False, 'status': error.status, 'error': {'code': error.code, 'message': error.message}}, separators=(',', ':')).encode() + b'\n')
                with contextlib.suppress(Exception):
                    await writer.drain()
        except (OSError, ValueError, TypeError, RecursionError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            if not acknowledged:
                writer.write(b'{"ok":false,"status":503,"error":{"code":"NETWORK_UNAVAILABLE","message":"Network route unavailable"}}\n')
                with contextlib.suppress(Exception):
                    await writer.drain()
        finally:
            if remote:
                with contextlib.suppress(Exception):
                    await remote.close()
            if counted and owner in self.active:
                self.active[owner] -= 1
                if not self.active[owner]:
                    del self.active[owner]
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            self.tasks.discard(task)
            self.session_policies.pop(task, None)
