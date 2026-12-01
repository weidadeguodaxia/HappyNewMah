"""Owner-bound device credentials and durable, never-replayed remote operations."""
from . import device_permissions as perms
from .changes import publish
import asyncio
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import re
import secrets
import time
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import WebSocketDisconnect

from .domain import DomainError, audit, compact, digest, fail, fields, name, uid
from .db import ROOT
from .security import token

ENDPOINT = 'https://c.device.hnm.151051.xyz:23989'
MAX_MESSAGE = 65536
MAX_PARAMS = 16384
MAX_RESULT = 49152
ACTIVE = ('queued', 'received', 'awaiting_approval', 'running', 'unknown')
TERMINAL = ('succeeded', 'failed', 'cancelled', 'denied', 'interrupted')
CLIENT_STATES = ('received', 'awaiting_approval', 'running', *TERMINAL)
HEARTBEAT = 20


def pair_source(request):
    """Only the fixed device ingress UDS may assert its TCP peer's address."""
    local = request.scope.get('server')
    if local and tuple(local) == (str(ROOT / '.device-ingress/device.sock'), None):
        value = request.headers.get('x-hnm-device-client-ip', '')
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return request.client.host if request.client else 'unknown'


async def current_owner(c, actor):
    """Recheck a real authenticated actor; never accept an owner from input."""
    row = await c.one('''SELECT u.*,g.permissions,g.policy_version AS group_policy_version
        FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1''', [actor['id']])
    if not row or row['status'] != 'active':
        fail(403, 'ACCOUNT_DISABLED', '账户不存在或已停用')
    if not row['permissions'].get('startProfile'):
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许操作电脑')
    if 'csrf_token' in actor and not await c.one('''SELECT user_id FROM sessions
            WHERE user_id=$1 AND csrf_token=$2 AND expires_at>now()''', [actor['id'], actor['csrf_token']]):
        fail(401, 'UNAUTHENTICATED', '登录已失效，请重新登录')
    if ('authorization_version' in actor
            and row['authorization_version'] != actor['authorization_version']):
        fail(401, 'UNAUTHENTICATED', '账户权限已变化，请重新登录')
    expected_policy = actor.get('group_policy_version', actor.get('policy_version'))
    if expected_policy is not None and row['group_policy_version'] != expected_policy:
        fail(401, 'UNAUTHENTICATED', '账户权限已变化，请刷新后重试')
    return row


async def _authenticate_hash(db, value):
    row = await db.one('''SELECT d.*,u.display_name,u.status,u.authorization_version,
        g.permissions,g.policy_version AS group_policy_version
        FROM devices d JOIN users u ON u.id=d.owner_id JOIN user_groups g ON g.id=u.group_id
        WHERE d.token_hash=$1 AND d.revoked_at IS NULL AND u.status='active' ''', [value])
    if not row or not row['permissions'].get('startProfile'):
        fail(401, 'DEVICE_UNAUTHENTICATED', '电脑绑定已失效或账户无操作权限')
    return row


async def authenticate_device(db, authorization):
    """File routes can pass a Request, a header value, or a transaction as db."""
    value = authorization.headers.get('authorization', '') if hasattr(authorization, 'headers') else authorization
    if not isinstance(value, str) or not re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', value):
        fail(401, 'DEVICE_UNAUTHENTICATED', '需要有效的电脑绑定凭据')
    return await _authenticate_hash(db, digest(value[7:]))


def bounded_string(value, label, limit=2048, empty=False):
    try:
        valid = (isinstance(value, str) and (empty or value.strip())
                 and len(value.encode('utf-8')) <= limit and '\x00' not in value)
    except UnicodeError:
        valid = False
    if not valid:
        fail(400, 'DEVICE_INVALID_PARAMS', label + '格式或长度无效')
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        fail(400, 'DEVICE_INVALID_PARAMS', '数字参数超出范围')
    return value


def validate_action(action, params):
    if not isinstance(action, str) or not isinstance(params, dict):
        fail(400, 'DEVICE_INVALID_ACTION', '电脑操作或参数无效')
    contracts = {
        'disk.diagnose': ((), ()), 'system.info': ((), ()), 'fs.list': (('path',), ()),
        'fs.read': (('path',), ('maxBytes',)), 'fs.write': (('path', 'content'), ()),
        'shell.exec': (('command',), ('cwd', 'timeoutSeconds')),
        'browser.open': (('url',), ()), 'browser.snapshot': ((), ()),
        'browser.click': (('selector',), ()), 'browser.type': (('selector', 'text'), ()),
        'desktop.session.start': ((), ()), 'desktop.session.end': ((), ()),
        'desktop.screenshot': ((), ()), 'desktop.click': (('x', 'y'), ()),
        'desktop.move': (('x', 'y'), ()), 'desktop.drag': (('x', 'y', 'toX', 'toY'), ()),
        'desktop.type': (('text',), ()), 'desktop.key': (('keys',), ()),
        'files.upload': (('path', 'transferId'), ()), 'files.download': (('path', 'transferId'), ()),
    }
    if action not in contracts:
        fail(400, 'DEVICE_INVALID_ACTION', '不支持的电脑操作')
    required, optional = contracts[action]
    fields(params, (*required, *optional))
    if set(required) - set(params):
        fail(400, 'DEVICE_INVALID_PARAMS', '缺少必要的电脑操作参数')
    try:
        if len(compact(params).encode('utf-8')) > MAX_PARAMS:
            fail(413, 'DEVICE_PARAMS_TOO_LARGE', '电脑操作参数过大')
    except (TypeError, ValueError, UnicodeError):
        fail(400, 'DEVICE_INVALID_PARAMS', '电脑操作参数格式无效')
    result = dict(params)
    for key in ('path', 'cwd', 'selector'):
        if key in result:
            bounded_string(result[key], key)
            if key != 'selector' and any(c in result[key] for c in '\r\n'):
                fail(400, 'DEVICE_INVALID_PARAMS', '文件路径不能包含换行')
    for key in ('command', 'content', 'text'):
        if key in result:
            bounded_string(result[key], key, 8192, empty=key != 'command')
    if 'transferId' in result:
        result['transferId'] = uid(result['transferId'])
    if 'maxBytes' in result:
        integer(result['maxBytes'], 1, 32768)
    if 'timeoutSeconds' in result:
        integer(result['timeoutSeconds'], 1, 600)
    if 'url' in result:
        value = bounded_string(result['url'], 'URL', 4096)
        try:
            url = urlsplit(value)
            if (url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password
                    or any(ord(c) < 32 for c in value)):
                raise ValueError()
            url.port
        except ValueError:
            fail(400, 'DEVICE_INVALID_PARAMS', '仅支持不含凭据的 HTTP/HTTPS 地址')
    if 'x' in result:
        integer(result['x'], -100000, 100000)
        integer(result['y'], -100000, 100000)
    if 'toX' in result:
        integer(result['toX'], -65536, 65536)
        integer(result['toY'], -65536, 65536)
    if 'keys' in result:
        keys = result['keys']
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 8
                or any(not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_]{1,20}', key) for key in keys)):
            fail(400, 'DEVICE_INVALID_PARAMS', '快捷键格式无效')
    return action, result


def device_view(row, connection=None):
    online = bool(connection and time.monotonic() - connection.last_seen < 65 and not row['revoked_at'])
    return {'id': str(row['id']), 'name': row['name'], 'platform': row['platform'],
            'clientVersion': row['client_version'], 'online': online,
            'enabled': bool(online and connection.enabled), 'lastSeenAt': row['last_seen_at'],
            'fullControl': bool(online and connection.enabled and connection.full_control),
            'unattended': bool(online and connection.enabled and connection.unattended),
            'browserAuthorized': bool(online and connection.enabled and connection.tab_authorized),
            'supportsDiskDiagnostics': bool(online and connection.disk_capable),
            'supportsTabControl': bool(online and connection.tab_capable),
            'desktopAuthorized': bool(online and connection.enabled and connection.desktop_authorized),
            'supportsNetwork': bool(online and connection.network_capable),
            'networkEnabled': bool(online and connection.network_capable and connection.network_enabled
                                   and perms.network_allowed(connection, row)),
            'supportsPermissions': bool(online and connection.permissions_capable),
            'permissionsApplied': bool(online and connection.permissions_capable and perms.applied(connection, row['permission_policy'])),
            'permissionsRevision': connection.permissions_revision if online else 0,
            'supportsUpdate': bool(online and connection.update_capable),
            'autoUpdate': bool(online and connection.auto_update),
            'updateState': connection.update_state if online else None,
            'updateMessage': connection.update_message if online else None,
            'revokedAt': row['revoked_at'], 'createdAt': row['created_at']}


def task_view(row):
    return {'id': str(row['id']), 'deviceId': str(row['device_id']), 'requestId': str(row['request_id']),
            'action': row['action'], 'params': row['params'], 'state': row['state'],
            'result': row['result'], 'error': row['error'], 'cancelRequested': row['cancel_requested'],
            'expiresAt': row['expires_at'], 'createdAt': row['created_at'], 'updatedAt': row['updated_at']}


@dataclass
class LiveConnection:
    ws: object
    token_hash: str
    enabled: bool = False
    last_seen: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    update_capable: bool = False
    auto_update: bool = False
    arch: str = 'amd64'
    platform: str = 'windows'
    version: str = ''
    update_state: str = 'idle'
    update_message: str = ''
    update_request_at: float = 0
    disk_capable: bool = False
    tab_capable: bool = False
    tab_authorized: bool = False
    desktop_authorized: bool = False
    control_capable: bool = False
    full_control: bool = False
    unattended: bool = False
    network_capable: bool = False
    network_enabled: bool = False
    network_streams: dict = field(default_factory=dict)

    permissions_capable: bool = False
    permissions_revision: int = 0
    first_offered_revision: int = 0
    offered_revision: int = 0
    # Fences even completed streams that still have buffered response data.
    network_epoch: int = 0

    async def send(self, payload, *, guard=None):
        async with self.lock:
            if guard:
                guard()
            await asyncio.wait_for(self.ws.send_json(payload), 5)


class DeviceService:
    def __init__(self, db):
        self.db = db
        self.connections = {}
        self.wake = asyncio.Event()
        self.monitor = None
        self.connection_lock = asyncio.Lock()
        # The platform and device sockets share one manager event loop. Events
        # coalesce into a fresh owner-only snapshot; no task payload is queued.
        self.authorization_watchers = {}

    @contextmanager
    def watch_authorization(self, owner):
        owner = str(owner)
        changed = asyncio.Event()
        watchers = self.authorization_watchers.setdefault(owner, set())
        watchers.add(changed)
        try:
            yield changed
        finally:
            watchers.discard(changed)
            if not watchers:
                self.authorization_watchers.pop(owner, None)

    def authorization_changed(self, owner):
        publish(self.db, {"devices"}, owner)
        for changed in self.authorization_watchers.get(str(owner), ()):
            changed.set()

    async def start(self):
        await self.db.query("""UPDATE device_tasks SET state='unknown',updated_at=now(),
            cancel_requested=cancel_requested OR permission_revision IS NOT NULL
            WHERE state=ANY($1::text[]) OR (state='unknown' AND permission_revision IS NOT NULL AND NOT cancel_requested)""",
            [['queued', 'received', 'awaiting_approval', 'running']])
        await self.db.query('UPDATE devices SET enabled=false WHERE enabled')
        self.monitor = asyncio.create_task(self._monitor())

    async def close(self):
        if self.monitor:
            self.monitor.cancel()
            with suppress(asyncio.CancelledError):
                await self.monitor
        for identity, live in list(self.connections.items()):
            await self._disconnect(identity, live, 1001)

    async def _monitor(self):
        while True:
            for identity, live in list(self.connections.items()):
                try:
                    await _authenticate_hash(self.db, live.token_hash)
                    if time.monotonic() - live.last_seen > 65:
                        await self._disconnect(identity, live, 1001)
                except DomainError:
                    await self._disconnect(identity, live, 1008)
                except Exception:
                    # A database outage cannot silently keep a privileged connection alive.
                    await self._disconnect(identity, live, 1011)
            self.wake.clear()
            # This is an approval window, not an execution deadline. Cancellation
            # is requested, never reported as successful until the client confirms.
            with suppress(Exception):
                await self.expire_approvals()
            try:
                await asyncio.wait_for(self.wake.wait(), 3)
            except asyncio.TimeoutError:
                pass

    async def expire_approvals(self):
        rows = await self.db.query("""UPDATE device_tasks SET cancel_requested=true,updated_at=now()
            WHERE state=ANY($1::text[]) AND NOT cancel_requested AND created_at<=now()-interval '60 seconds'
            RETURNING id,device_id,owner_id""", [['queued', 'received', 'awaiting_approval']])
        for row in rows:
            self.authorization_changed(row['owner_id'])
            live = self.connections.get(str(row['device_id']))
            if live:
                with suppress(Exception):
                    await _authenticate_hash(self.db, live.token_hash)
                    await live.send({'type': 'cancel', 'taskId': str(row['id'])})

    async def authorization_waits(self, actor):
        async with self.db.transaction() as c:
            await current_owner(c, actor)
            rows = await c.query("""SELECT t.*,d.name AS device_name FROM device_tasks t JOIN devices d ON d.id=t.device_id
                WHERE t.owner_id=$1 AND d.owner_id=$1 AND d.revoked_at IS NULL
                AND t.state='awaiting_approval' ORDER BY t.created_at DESC LIMIT 16""", [actor['id']])
        return {'waits': [{'taskId': str(row['id']), 'deviceId': str(row['device_id']), 'deviceName': row['device_name'],
                          'createdAt': row['created_at'], 'deadline': row['created_at'] + timedelta(seconds=60),
                          'cancelRequested': row['cancel_requested']} for row in rows],
                'serverTime': datetime.now(timezone.utc)}

    async def _disconnect(self, identity, live, code=1001):
        async with self.connection_lock:
            if self.connections.get(identity) is not live:
                return
            # Do not let a reconnect register until this old generation's
            # database observations have been cleared.
            live.last_seen = float('-inf')
            live.enabled = False
            live.network_epoch += 1
            live.network_enabled = False
            from .device_network import close_device_tunnels
            await close_device_tunnels(live, notify=False)
            with suppress(Exception):
                async with self.db.transaction() as c:
                    owner = await c.one('UPDATE devices SET enabled=false WHERE id=$1 RETURNING owner_id', [identity])
                    await c.query("UPDATE device_tasks SET state='unknown',cancel_requested=(cancel_requested OR $3),updated_at=now() WHERE device_id=$1 AND state=ANY($2::text[])",
                                  [identity, ['queued', 'received', 'awaiting_approval', 'running'], live.permissions_capable])
                if owner:
                    self.authorization_changed(owner['owner_id'])
            self.connections.pop(identity, None)
        with suppress(Exception):
            await asyncio.wait_for(live.ws.close(code=code), 3)

    async def owned(self, c, actor, device_id, lock=False, allow_revoked=False):
        await current_owner(c, actor)
        row = await c.one('SELECT * FROM devices WHERE id=$1 AND owner_id=$2' + (' FOR UPDATE' if lock else ''),
                          [uid(device_id), actor['id']])
        if not row or (row['revoked_at'] and not allow_revoked):
            fail(404, 'DEVICE_NOT_FOUND', '未找到本人已绑定的电脑')
        return row

    async def list_devices(self, actor):
        async with self.db.transaction() as c:
            await current_owner(c, actor)
            rows = await c.query('SELECT * FROM devices WHERE owner_id=$1 ORDER BY (revoked_at IS NULL) DESC,created_at DESC LIMIT 64', [actor['id']])
        from .device_releases import release
        latest = None
        with suppress(DomainError):
            _, metadata, _ = release()
            latest = metadata['version']
        return {'devices': [device_view(row, self.connections.get(str(row['id']))) for row in rows],
                'latestClientVersion': latest}

    async def create_pairing(self, actor):
        code = secrets.token_hex(8).upper()
        async with self.db.transaction(policy=True) as c:
            await current_owner(c, actor)
            count = await c.one('SELECT count(*) AS count FROM devices WHERE owner_id=$1 AND revoked_at IS NULL', [actor['id']])
            if count['count'] >= 16:
                fail(409, 'DEVICE_LIMIT', '最多绑定 16 台电脑，请先解除不再使用的绑定')
            await c.query("DELETE FROM device_pairings WHERE expires_at<now()-interval '1 day'")
            await c.query('UPDATE device_pairings SET consumed_at=now() WHERE owner_id=$1 AND consumed_at IS NULL', [actor['id']])
            row = await c.one("INSERT INTO device_pairings(code_hash,owner_id,expires_at) VALUES($1,$2,now()+interval '10 minutes') RETURNING expires_at", [digest(code), actor['id']])
            await audit(c, actor['id'], 'device.pairing.create', actor['id'])
        return {'code': code, 'expiresAt': row['expires_at'], 'endpoint': ENDPOINT}

    async def pair(self, body, source_ip='unknown'):
        # Consume rate budget in its own transaction, including malformed codes.
        async with self.db.transaction() as c:
            await c.query('DELETE FROM device_pair_limits WHERE reset_at<=now()')
            rate = await c.one("""INSERT INTO device_pair_limits(bucket,attempts,reset_at)
                VALUES($1,1,now()+interval '10 minutes') ON CONFLICT(bucket)
                DO UPDATE SET attempts=device_pair_limits.attempts+1 RETURNING attempts""", [digest('device-pair:' + source_ip)])
        if rate['attempts'] > 60:
            fail(429, 'DEVICE_PAIR_RATE_LIMIT', '绑定尝试过多，请稍后重试')
        fields(body, ('code', 'name', 'platform', 'clientVersion'))
        code = body.get('code')
        code = code.replace('-', '').replace(' ', '').upper() if isinstance(code, str) else ''
        if not re.fullmatch('[A-F0-9]{16}', code):
            fail(400, 'DEVICE_PAIR_INVALID', '绑定码格式不正确')
        display = name(body.get('name'), '电脑名称')
        platform = body.get('platform')
        version = bounded_string(body.get('clientVersion'), '客户端版本', 40)
        if platform not in ('windows', 'macos', 'ubuntu'):
            fail(400, 'DEVICE_PLATFORM_UNSUPPORTED', '当前支持 Windows、macOS 和 Ubuntu 客户端')
        value, identity = token(), str(uuid4())
        async with self.db.transaction(policy=True) as c:
            pairing = await c.one('SELECT * FROM device_pairings WHERE code_hash=$1 AND consumed_at IS NULL AND expires_at>now() FOR UPDATE', [digest(code)])
            if not pairing:
                fail(401, 'DEVICE_PAIR_INVALID', '绑定码已失效或已经使用')
            owner = await current_owner(c, {'id': pairing['owner_id']})
            count = await c.one('SELECT count(*) AS count FROM devices WHERE owner_id=$1 AND revoked_at IS NULL', [owner['id']])
            if count['count'] >= 16:
                fail(409, 'DEVICE_LIMIT', '已达到电脑绑定上限')
            await c.query('INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash) VALUES($1,$2,$3,$4,$5,$6)',
                          [identity, owner['id'], display, platform, version, digest(value)])
            await c.query('UPDATE device_pairings SET consumed_at=now() WHERE code_hash=$1', [digest(code)])
            await audit(c, owner['id'], 'device.bind', identity, {'platform': platform})
        publish(self.db, {'devices'}, owner['id'])
        return {'deviceId': identity, 'token': value, 'owner': {'displayName': owner['display_name']}, 'endpoint': ENDPOINT}

    async def revoke(self, actor, device_id):
        identity = uid(device_id)
        # Serialize the final credential check+send with revocation's commit.
        # A command already delivered may still run; no new command is sent
        # after this revocation has committed.
        async with self.connection_lock:
            async with self.db.transaction(policy=True) as c:
                await self.owned(c, actor, identity, lock=True, allow_revoked=True)
                row = await c.one('UPDATE devices SET revoked_at=coalesce(revoked_at,now()),enabled=false WHERE id=$1 RETURNING *', [identity])
                await audit(c, actor['id'], 'device.revoke', identity)
        live = self.connections.get(identity)
        if live:
            await self._disconnect(identity, live, 1008)
        self.authorization_changed(actor['id'])
        return {'device': device_view(row)}

    async def rename(self, actor, device_id, body):
        fields(body, ('name',))
        display = name(body.get('name'), '电脑名称')
        async with self.db.transaction() as c:
            row = await self.owned(c, actor, device_id, lock=True)
            row = await c.one('UPDATE devices SET name=$2 WHERE id=$1 RETURNING *', [row['id'], display])
            await audit(c, actor['id'], 'device.rename', row['id'])
        self.authorization_changed(actor['id'])
        return {'device': device_view(row, self.connections.get(str(row['id'])))}

    @staticmethod
    def permission_view(row, live):
        online = live and time.monotonic() - live.last_seen < 65
        return {'policy': row['permission_policy'], 'supported': bool(online and live.permissions_capable),
                'applied': bool(online and perms.applied(live, row['permission_policy']))}

    @staticmethod
    async def offer_permissions(live, policy):
        if live.permissions_capable:
            await live.send({'type': 'permissions', 'policy': policy})
            if not live.first_offered_revision:
                live.first_offered_revision = policy['revision']
            live.offered_revision = policy['revision']

    async def permissions(self, actor, device_id, body=None):
        identity = uid(device_id)
        if body is None:
            async with self.db.transaction() as c:
                row = await self.owned(c, actor, identity)
            return self.permission_view(row, self.connections.get(identity))
        # Same barrier as handshake, final command delivery and proxy.open.
        async with self.connection_lock:
            live = self.connections.get(identity)
            async with self.db.transaction() as c:
                row = await self.owned(c, actor, identity, lock=True)
                policy = perms.policy_update(body, row['permission_policy'], row['platform'], row['permission_configured'])
                if policy != row['permission_policy']:
                    if live and await c.one('SELECT id FROM device_tasks WHERE device_id=$1 AND state=ANY($2::text[])',
                                            [identity, list(ACTIVE)]):
                        fail(409, 'DEVICE_BUSY', '请先取消在途操作，并等待客户端确认结束后再修改策略')
                    if not live:
                        # No socket to cancel on. Never claim an uncertain prior
                        # operation was stopped; reconcile/cancel on reconnect.
                        await c.query('UPDATE device_tasks SET cancel_requested=true,updated_at=now() WHERE device_id=$1 AND state=ANY($2::text[])',
                                      [identity, list(ACTIVE)])
                    row = await c.one('UPDATE devices SET permission_policy=$2,permission_configured=true WHERE id=$1 RETURNING *',
                                      [identity, policy])
                    if live:
                        from .device_network import close_device_tunnels
                        live.network_epoch += 1
                        await close_device_tunnels(live, 'DEVICE_PERMISSIONS_CHANGED')
                    await audit(c, actor['id'], 'device.permissions.update', identity, {'revision': policy['revision']})
            if live and live.permissions_capable:
                try:
                    await _authenticate_hash(self.db, live.token_hash)
                    await self.offer_permissions(live, policy)
                except Exception:
                    # The desired state is durable. Close the failed generation;
                    # reconnect will offer the latest revision, never replay work.
                    live.offered_revision = 0
                    live.permissions_revision = 0
                    with suppress(Exception):
                        await asyncio.wait_for(live.ws.close(code=1011), 3)
            self.authorization_changed(actor['id'])
            return self.permission_view(row, live)

    async def request_update(self, actor, device_id, body):
        fields(body, ())
        identity = uid(device_id)
        # Same ownership, live-credential and revocation barrier as remote tasks.
        async with self.connection_lock:
            async with self.db.transaction() as c:
                row = await self.owned(c, actor, identity, lock=True)
                live = self.connections.get(identity)
                if not live or time.monotonic() - live.last_seen >= 65:
                    fail(409, 'DEVICE_OFFLINE', '电脑不在线，请等待客户端连接')
                if not live.update_capable:
                    fail(409, 'CLIENT_UPDATE_UNSUPPORTED', '旧版尚不支持在线更新，请先下载新版并运行一次')
                if not live.auto_update:
                    fail(409, 'CLIENT_UPDATE_DISABLED', '请先在电脑客户端打开允许自动更新开关')
                if live.update_state in ('checking', 'downloading', 'restarting') or time.monotonic() - live.update_request_at < 15:
                    fail(409, 'CLIENT_UPDATE_BUSY', '客户端正在处理更新，请稍后核对版本')
                if await c.one('SELECT id FROM device_tasks WHERE device_id=$1 AND state=ANY($2::text[])', [identity, list(ACTIVE)]):
                    fail(409, 'DEVICE_BUSY', '请等待现有操作结束并核对结果后再更新')
                from .device_releases import release, version_tuple
                _, target, _ = release(live.arch, row['platform'])
                current = version_tuple(live.version)
                if not current or version_tuple(target['version']) <= current:
                    fail(409, 'CLIENT_UP_TO_DATE', '客户端已是最新版本')
                request_id = str(uuid4())
                await audit(c, actor['id'], 'device.update.request', identity,
                            {'requestId': request_id, 'version': target['version']})
            await _authenticate_hash(self.db, live.token_hash)
            live.update_request_at = time.monotonic()
            try:
                await live.send({'type': 'client_update', 'requestId': request_id, 'version': target['version'],
                                 'expiresAt': (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()})
            except Exception:
                fail(409, 'CLIENT_UPDATE_UNCONFIRMED', '更新指令送达未确认，请核对客户端状态，不会自动重发')
        return {'sent': True, 'requestId': request_id, 'version': target['version']}

    def check_dispatch(self, identity, live, device, action, params):
        if not live or self.connections.get(identity) is not live or time.monotonic() - live.last_seen > 65:
            fail(409, 'DEVICE_OFFLINE', '电脑不在线，请等待客户端连接')
        perms.require_action(live, device, action, params)
        if action == 'disk.diagnose':
            if live.platform != 'ubuntu' or not live.disk_capable:
                fail(400, 'DEVICE_ACTION_UNSUPPORTED', '此设备不支持只读磁盘诊断；Ubuntu 客户端需升级到 0.4.0 或更高')
        elif live.platform == 'ubuntu' and action not in (perms.BROWSE, 'system.info', 'fs.list', 'fs.read', 'fs.write', 'files.upload', 'files.download'):
            if live.tab_capable and action in ('browser.snapshot', 'browser.open', 'browser.click', 'browser.type'):
                if live.enabled and not live.tab_authorized:
                    fail(409, 'BROWSER_NOT_AUTHORIZED', '请在目标网页点击 HappyNewMah 扩展图标授权当前标签页')
            elif not live.control_capable or action not in ('desktop.screenshot', 'desktop.move', 'desktop.click', 'desktop.type'):
                fail(400, 'DEVICE_ACTION_UNSUPPORTED', '此 Ubuntu 客户端不支持该操作')
        if live.enabled and live.platform == 'ubuntu' and action.startswith('desktop.') and not live.desktop_authorized:
            fail(409, 'DESKTOP_NOT_AUTHORIZED', '请先在 Ubuntu 客户端授权本次桌面')
        if not live.enabled:
            fail(409, 'DEVICE_DISABLED', '请先在电脑客户端打开允许操作开关')
        if live.update_state in ('checking', 'downloading', 'restarting'):
            fail(409, 'CLIENT_UPDATE_BUSY', '客户端正在更新，请稍后再操作')

    async def create_task(self, actor, device_id, body, *, browse=False):
        fields(body, ('requestId', 'action', 'params'))
        request_id = uid(body.get('requestId'))
        identity = uid(device_id)
        if browse:
            action, params = perms.BROWSE, body['params']
            fields(params, ('path',))
        else:
            action, params = validate_action(body.get('action'), body.get('params'))
        live = self.connections.get(identity)
        async with self.db.transaction() as c:
            device = await self.owned(c, actor, identity, lock=True)
            if browse:
                perms.path_key(params.get('path'), device['platform'], roots=True)
            request_hash = digest(json.dumps({'deviceId': identity, 'action': action, 'params': params},
                                             ensure_ascii=False, sort_keys=True, separators=(',', ':')))
            existing = await c.one('SELECT * FROM device_tasks WHERE owner_id=$1 AND request_id=$2', [actor['id'], request_id])
            if existing:
                if existing['request_hash'] != request_hash:
                    fail(409, 'IDEMPOTENCY_CONFLICT', '同一操作编号不能提交不同参数')
                return {'task': task_view(existing), 'replayed': True}
            self.check_dispatch(identity, live, device, action, params)
            if await c.one('SELECT id FROM device_tasks WHERE device_id=$1 AND state=ANY($2::text[])', [identity, list(ACTIVE)]):
                fail(409, 'DEVICE_BUSY', '电脑存在执行中或结果待核对的操作')
            identity_task = str(uuid4())
            lifetime = timedelta(hours=24) if action in ('files.upload', 'files.download') else timedelta(minutes=10)
            row = await c.one("""INSERT INTO device_tasks(id,device_id,owner_id,request_id,request_hash,action,params,state,expires_at,permission_revision)
                VALUES($1,$2,$3,$4,$5,$6,$7,'queued',now()+$8::interval,$9) RETURNING *""",
                [identity_task, identity, actor['id'], request_id, request_hash, action, params, lifetime, live.permissions_revision or None])
            await audit(c, actor['id'], 'device.task.create', identity_task, {'deviceId': identity, 'action': action})
        try:
            # Recheck at actual delivery, not just when the task was admitted.
            # Lock order matches owner cancel/revoke. A cancel which beats send
            # never becomes a command; a later cancel follows it on the socket.
            async with self.connection_lock:
                async with self.db.transaction() as c:
                    device = await self.owned(c, actor, identity, lock=True)
                    if device['token_hash'] != live.token_hash:
                        fail(401, 'DEVICE_UNAUTHENTICATED', '电脑绑定已失效')
                    self.check_dispatch(identity, live, device, action, params)
                    fresh = await c.one('SELECT state,cancel_requested FROM device_tasks WHERE id=$1 FOR UPDATE', [row['id']])
                    if fresh['state'] != 'queued' or fresh['cancel_requested']:
                        fail(409, 'DEVICE_TASK_CANCELLED', '任务已停止下发')
                    await live.send({'type': 'command', 'taskId': str(row['id']), 'action': action,
                                     'params': params, 'expiresAt': row['expires_at'].isoformat(),
                                     'approvalExpiresAt': (row['created_at'] + timedelta(seconds=60)).isoformat()})
        except DomainError:
            # No send was attempted. Unlike a transport failure, this command's
            # non-execution is known; do not strand it awaiting reconciliation.
            await self.db.query("UPDATE device_tasks SET state='cancelled',updated_at=now() WHERE id=$1 AND state IN ('queued','unknown')", [row['id']])
            self.authorization_changed(row['owner_id'])
            raise
        except Exception:
            await self.db.query("UPDATE device_tasks SET state='unknown',updated_at=now() WHERE id=$1 AND state='queued'", [row['id']])
            row = await self.db.one('SELECT * FROM device_tasks WHERE id=$1', [row['id']])
        publish(self.db, {'devices'}, row['owner_id'])
        return {'task': task_view(row), 'replayed': False}

    async def list_tasks(self, actor, device_id, *, assistant=False):
        async with self.db.transaction() as c:
            await self.owned(c, actor, device_id, allow_revoked=True)
            rows = await c.query('SELECT * FROM device_tasks WHERE device_id=$1 AND owner_id=$2 AND (NOT $3 OR action<>$4) ORDER BY created_at DESC LIMIT 50', [uid(device_id), actor['id'], assistant, perms.BROWSE])
        return {'tasks': [task_view(row) for row in rows]}

    async def get_task(self, actor, device_id, task_id, *, assistant=False):
        async with self.db.transaction() as c:
            await self.owned(c, actor, device_id, allow_revoked=True)
            row = await c.one('SELECT * FROM device_tasks WHERE id=$1 AND device_id=$2 AND owner_id=$3', [uid(task_id), uid(device_id), actor['id']])
            if not row or (assistant and row['action'] == perms.BROWSE):
                fail(404, 'DEVICE_TASK_NOT_FOUND', '未找到本人电脑操作')
        return {'task': task_view(row)}

    async def cancel_task(self, actor, device_id, task_id, *, assistant=False):
        identity = uid(device_id)
        async with self.db.transaction() as c:
            await self.owned(c, actor, identity, lock=True, allow_revoked=True)
            row = await c.one('SELECT * FROM device_tasks WHERE id=$1 AND device_id=$2 AND owner_id=$3 FOR UPDATE', [uid(task_id), identity, actor['id']])
            if not row or (assistant and row['action'] == perms.BROWSE):
                fail(404, 'DEVICE_TASK_NOT_FOUND', '未找到本人电脑操作')
            if row['state'] not in TERMINAL:
                row = await c.one('UPDATE device_tasks SET cancel_requested=true,updated_at=now() WHERE id=$1 RETURNING *', [row['id']])
                await audit(c, actor['id'], 'device.task.cancel', row['id'], {'deviceId': identity})
        self.authorization_changed(actor['id'])
        live = self.connections.get(identity)
        if live and row['state'] not in TERMINAL:
            with suppress(Exception):
                await live.send({'type': 'cancel', 'taskId': str(row['id'])})
        return {'task': task_view(row)}

    async def handle(self, actor, method, path, body):
        if path == '/api/devices/authorization-waits' and method == 'GET':
            return await self.authorization_waits(actor)
        if path == '/api/devices' and method == 'GET':
            return await self.list_devices(actor)
        if path == '/api/devices/pairings' and method == 'POST':
            fields(body, ())
            return await self.create_pairing(actor)
        match = re.fullmatch(r'/api/devices/([^/]+)/permissions', path)
        if match and method in ('GET', 'PUT'):
            return await self.permissions(actor, match.group(1), body if method == 'PUT' else None)
        match = re.fullmatch(r'/api/devices/([^/]+)/permission-directories', path)
        if match and method == 'POST':
            result = await self.create_task(actor, match.group(1), {
                'requestId': str(uuid4()), 'action': perms.BROWSE, 'params': body}, browse=True)
            return {'task': result['task']}
        match = re.fullmatch(r'/api/devices/([^/]+)/update', path)
        if match and method == 'POST':
            return await self.request_update(actor, match.group(1), body)
        match = re.fullmatch(r'/api/devices/([^/]+)(?:/tasks(?:/([^/]+)(/cancel)?)?)?', path)
        if not match:
            fail(404, 'NOT_FOUND', '电脑接口不存在')
        identity, task_id, cancel = match.groups()
        if path == '/api/devices/' + identity and method == 'PATCH':
            return await self.rename(actor, identity, body)
        if path == '/api/devices/' + identity and method == 'DELETE':
            fields(body, ())
            return await self.revoke(actor, identity)
        if path.endswith('/tasks') and method == 'GET':
            return await self.list_tasks(actor, identity)
        if path.endswith('/tasks') and method == 'POST':
            return await self.create_task(actor, identity, body)
        if task_id and cancel and method == 'POST':
            fields(body, ())
            return await self.cancel_task(actor, identity, task_id)
        if task_id and not cancel and method == 'GET':
            return await self.get_task(actor, identity, task_id)
        fail(405, 'METHOD_NOT_ALLOWED', '电脑接口不支持该请求方法')

    def _json(self, raw):
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_MESSAGE:
            fail(400, 'DEVICE_MESSAGE_TOO_LARGE', '电脑消息过大')
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        try:
            value = json.loads(raw, object_pairs_hook=unique,
                               parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError, RecursionError):
            fail(400, 'DEVICE_INVALID_MESSAGE', '电脑消息格式无效')

    def _running(self, value):
        if not isinstance(value, list) or len(value) > 64:
            fail(400, 'DEVICE_INVALID_MESSAGE', '电脑任务列表无效')
        result = [uid(item) for item in value]
        if len(set(result)) != len(result):
            fail(400, 'DEVICE_INVALID_MESSAGE', '电脑任务列表重复')
        return result

    async def _update_task(self, identity, value):
        fields(value, ('type', 'taskId', 'state', 'result', 'error', 'unseen'))
        task_id, state = uid(value.get('taskId')), value.get('state')
        if state not in CLIENT_STATES:
            fail(400, 'DEVICE_INVALID_STATE', '电脑操作状态无效')
        unseen = value.get('unseen', False)
        if type(unseen) is not bool or (unseen and state != 'interrupted'):
            fail(400, 'DEVICE_INVALID_STATE', '未接收任务只能核对为中断')
        result = value.get('result')
        if unseen and result is not None:
            fail(400, 'DEVICE_INVALID_RESULT', '未接收任务不能包含执行结果')
        try:
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            if len(encoded.encode('utf-8')) > MAX_RESULT:
                fail(413, 'DEVICE_RESULT_TOO_LARGE', '电脑操作结果过大')
        except (ValueError, TypeError, UnicodeError, RecursionError):
            fail(400, 'DEVICE_INVALID_RESULT', '电脑操作结果格式无效')
        error = value.get('error')
        if error is not None:
            bounded_string(error, '错误说明', 2048, empty=True)
        async with self.db.transaction() as c:
            row = await c.one('''SELECT t.*,d.platform FROM device_tasks t JOIN devices d ON d.id=t.device_id
                WHERE t.id=$1 AND t.device_id=$2 FOR UPDATE OF t''', [task_id, identity])
            if not row:
                fail(404, 'DEVICE_TASK_NOT_FOUND', '电脑操作不存在')
            if row['action'] == perms.BROWSE and (state == 'succeeded' or result is not None):
                perms.browse_result(result, row['platform'])
            if unseen and row['state'] not in ('unknown', 'interrupted'):
                fail(409, 'DEVICE_STATE_CONFLICT', '仅结果待核对的任务可以报告未接收')
            if row['state'] in TERMINAL:
                if state != row['state'] or result != row['result'] or error != row['error']:
                    fail(409, 'DEVICE_STATE_CONFLICT', '已完成操作不能被重新执行或改写')
                return
            order = {'queued': 0, 'received': 1, 'awaiting_approval': 2, 'running': 3}
            if state not in TERMINAL and row['state'] != 'unknown' and order[state] < order[row['state']]:
                fail(409, 'DEVICE_STATE_CONFLICT', '电脑操作状态不能倒退')
            # Store result as JSONB even when a client chooses a string/list result.
            from psycopg.types.json import Jsonb
            await c.query('UPDATE device_tasks SET state=$2,result=$3,error=$4,updated_at=now() WHERE id=$1',
                          [task_id, state, Jsonb(result) if result is not None else None, error])
        if (row['state'], row['result'], row['error']) != (state, result, error):
            if row['state'] == 'awaiting_approval' or state == 'awaiting_approval':
                self.authorization_changed(row['owner_id'])
            else:
                publish(self.db, {'devices'}, row['owner_id'])

    async def websocket(self, ws):
        live = None
        identity = None
        try:
            if ws.query_params:
                fail(401, 'DEVICE_UNAUTHENTICATED', '电脑凭据不能放在连接地址中')
            row = await authenticate_device(self.db, ws)
            identity = str(row['id'])
            await ws.accept()
            hello = self._json(await asyncio.wait_for(ws.receive_text(), 10))
            fields(hello, ('type', 'protocol', 'name', 'platform', 'clientVersion', 'enabled', 'running', 'updater', 'control', 'network'))
            if (hello.get('type') != 'hello' or type(hello.get('protocol')) is not int or hello['protocol'] != 1
                    or type(hello.get('enabled')) is not bool or hello.get('platform') != row['platform']):
                fail(400, 'DEVICE_INVALID_HELLO', '电脑客户端协议不兼容')
            display = name(hello.get('name'), '电脑名称')
            version = bounded_string(hello.get('clientVersion'), '客户端版本', 40)
            running = self._running(hello.get('running'))
            async with self.connection_lock:
                if identity in self.connections:
                    # Reject duplicate sessions rather than letting a stolen/stale
                    # connection displace a legitimate active desktop.
                    fail(409, 'DEVICE_ALREADY_CONNECTED', '电脑已经存在有效连接')
                device = await _authenticate_hash(self.db, row['token_hash'])
                for task_id in running:
                    if not await self.db.one('SELECT id FROM device_tasks WHERE id=$1 AND device_id=$2', [task_id, identity]):
                        fail(400, 'DEVICE_INVALID_HELLO', '电脑任务不属于当前设备')
                live = LiveConnection(ws, row['token_hash'], hello['enabled'])
                live.version = version
                live.platform = row['platform']
                if 'updater' in hello:
                    self._updater(live, hello['updater'], initial=True)
                if 'control' in hello:
                    self._control(live, hello['control'], initial=True)
                if 'network' in hello:
                    from .device_network import configure_network
                    configure_network(live, hello['network'], initial=True)
                self.connections[identity] = live
                # The hostname is an initial suggestion only; Web aliases survive reconnects.
                floor = live.permissions_capable or perms.requires_handshake(device, live)
                await self.db.query('UPDATE devices SET client_version=$2,enabled=$3,last_seen_at=now(),permission_protocol_seen=permission_protocol_seen OR $4 WHERE id=$1',
                                    [identity, version, live.enabled, floor])
                publish(self.db, {'devices'}, row['owner_id'])
                unknown = await self.db.query("SELECT id FROM device_tasks WHERE device_id=$1 AND state='unknown'", [identity])
                await live.send({'type': 'welcome', 'deviceId': identity, 'heartbeatSeconds': HEARTBEAT,
                                 'unknownTaskIds': [str(task['id']) for task in unknown]})
                await self.offer_permissions(live, device['permission_policy'])
                pending = await self.db.query('SELECT id FROM device_tasks WHERE device_id=$1 AND cancel_requested AND state=ANY($2::text[])', [identity, list(ACTIVE)])
                for task in pending:
                    await live.send({'type': 'cancel', 'taskId': str(task['id'])})
            while self.connections.get(identity) is live:
                value = self._json(await asyncio.wait_for(ws.receive_text(), 65))
                await _authenticate_hash(self.db, live.token_hash)
                if self.connections.get(identity) is not live:
                    break
                if value.get('type') == 'heartbeat':
                    fields(value, ('type', 'enabled', 'running', 'updater', 'control', 'network'))
                    if type(value.get('enabled')) is not bool:
                        fail(400, 'DEVICE_INVALID_MESSAGE', '电脑开关状态无效')
                    running = self._running(value.get('running'))
                    for task_id in running:
                        if not await self.db.one('SELECT id FROM device_tasks WHERE id=$1 AND device_id=$2', [task_id, identity]):
                            fail(400, 'DEVICE_INVALID_MESSAGE', '电脑任务不属于当前设备')
                    async with self.connection_lock:
                        if self.connections.get(identity) is not live:
                            break
                        before = self._visible_state(live)
                        live.enabled = value['enabled']
                        if 'updater' in value:
                            self._updater(live, value['updater'])
                        if live.permissions_capable and 'control' not in value:
                            fail(400, 'DEVICE_CONTROL_INVALID', '心跳缺少权限修订号')
                        if 'control' in value:
                            self._control(live, value['control'])
                        if 'network' in value:
                            from .device_network import configure_network
                            configure_network(live, value['network'])
                        if not live.enabled:
                            live.full_control = False
                            live.unattended = False
                            live.tab_authorized = False
                            live.desktop_authorized = False
                        pending = live.permissions_capable and (live.unattended or not live.permissions_revision
                                                                or live.permissions_revision != live.offered_revision)
                        if pending or not live.network_enabled:
                            from .device_network import close_device_tunnels
                            live.network_epoch += 1
                            await close_device_tunnels(live, 'DEVICE_PROXY_DISABLED')
                    await self.db.query('UPDATE devices SET enabled=$2,last_seen_at=now() WHERE id=$1', [identity, live.enabled])
                    if before != self._visible_state(live):
                        publish(self.db, {'devices'}, row['owner_id'])
                    await live.send({'type': 'heartbeat_ack'})
                    if not live.enabled:
                        pending = await self.db.query('SELECT id FROM device_tasks WHERE device_id=$1 AND state=ANY($2::text[])', [identity, list(ACTIVE)])
                        for task in pending:
                            await live.send({'type': 'cancel', 'taskId': str(task['id'])})
                elif isinstance(value.get('type'), str) and value['type'].startswith('proxy.'):
                    from .device_network import receive_network_message
                    await receive_network_message(live, value)
                elif value.get('type') == 'task':
                    await self._update_task(identity, value)
                    # Confirm durable state, so clients retain every unconfirmed
                    # terminal result and can prune only after this receipt.
                    await live.send({'type': 'task_ack', 'taskId': value['taskId'], 'state': value['state']})
                else:
                    fail(400, 'DEVICE_INVALID_MESSAGE', '不支持的电脑消息')
                live.last_seen = time.monotonic()
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except DomainError:
            with suppress(Exception):
                await ws.close(code=1008)
        except Exception:
            with suppress(Exception):
                await ws.close(code=1011)
        finally:
            if live is not None:
                live.last_seen = float('-inf')
                # ASGI may cancel the socket handler as soon as its peer exits.
                # Cleanup must durably fence this generation before reconnect.
                await asyncio.shield(self._disconnect(identity, live))

    @staticmethod
    def _visible_state(live):
        # Heartbeat timestamps alone do not invalidate the browser's list.
        return tuple(getattr(live, key) for key in (
            'enabled', 'version', 'update_capable', 'auto_update', 'update_state',
            'update_message', 'control_capable', 'full_control', 'unattended',
            'permissions_revision', 'network_capable', 'network_enabled', 'desktop_authorized', 'tab_capable', 'tab_authorized'))

    def _updater(self, live, value, initial=False):
        fields(value, ('protocol', 'autoUpdate', 'arch', 'state', 'message'))
        if (type(value.get('protocol')) is not int or value['protocol'] != 1
                or type(value.get('autoUpdate')) is not bool or value.get('arch') not in ('amd64', 'arm64')
                or (live.platform == 'macos' and value.get('arch') != 'arm64')
                or value.get('state') not in ('idle', 'checking', 'available', 'downloading', 'restarting', 'failed', 'denied', 'busy', 'up_to_date')):
            fail(400, 'CLIENT_UPDATE_INVALID', '客户端更新状态无效')
        if not initial and not live.update_capable:
            fail(400, 'CLIENT_UPDATE_INVALID', '客户端没有协商更新协议')
        live.update_capable = True
        live.auto_update = value['autoUpdate']
        live.arch = value['arch']
        live.update_state = value['state']
        live.update_message = bounded_string(value.get('message', ''), '更新说明', 256, empty=True)

    def _control(self, live, value, initial=False):
        allowed = ('protocol', 'fullControl', 'approvalSeconds', 'unattended', 'permissionsRevision')
        if live.platform == 'ubuntu':
            allowed += ('desktopAuthorized', 'browserAuthorized', 'diskDiagnostics')
        fields(value, allowed)
        if (type(value.get('protocol')) is not int or value['protocol'] != 1
                or type(value.get('fullControl')) is not bool or type(value.get('approvalSeconds')) is not int
                or type(value.get('unattended', False)) is not bool
                or type(value.get('desktopAuthorized', False)) is not bool
                or type(value.get('diskDiagnostics', False)) is not bool
                or (not initial and value.get('diskDiagnostics', False) and not live.disk_capable)
                or type(value.get('browserAuthorized', False)) is not bool
                or (not initial and 'browserAuthorized' in value and not live.tab_capable)
                or value['approvalSeconds'] != 60 or (not initial and not live.control_capable)):
            fail(400, 'DEVICE_CONTROL_INVALID', '电脑控制模式无效')
        if 'permissionsRevision' in value:
            revision = integer(value['permissionsRevision'], 0, perms.MAX_REVISION)
            if ((initial and revision != 0) or (not initial and not live.permissions_capable)
                    or revision > live.offered_revision or revision < live.permissions_revision
                    or (revision and revision < live.first_offered_revision)):
                fail(400, 'DEVICE_CONTROL_INVALID', '客户端未协商或尚未收到该权限修订')
            live.permissions_capable = True
            live.permissions_revision = revision
        elif live.permissions_capable:
            fail(400, 'DEVICE_CONTROL_INVALID', '心跳缺少权限修订号')
        if initial:
            live.disk_capable = value.get('diskDiagnostics', False)
            live.tab_capable = 'browserAuthorized' in value
        live.tab_authorized = live.enabled and value.get('browserAuthorized', False)
        live.control_capable = True
        live.desktop_authorized = live.enabled and value.get('desktopAuthorized', False)
        live.full_control = live.enabled and value['fullControl']
        live.unattended = live.enabled and value.get('unattended', False)
