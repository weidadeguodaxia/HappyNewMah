"""Signed owner-bound Agent operations; no browser sessions or delegated admin.

Only the trusted host broker knows this bridge key and injects runtime identity.
Tenant requests never select an owner, instance, destination URL or host command.
"""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import ssl
import stat
import time
from datetime import datetime, timezone

from . import sites
from .domain import DomainError, fail, uid
from .runtime_client import RuntimeError

# Broker accepts a 16 KiB caller request; leave room for its trusted envelope.
MAX_BODY = 17408
MAX_REPLAYS = 4096
PROBE_HEADERS = 16384
PROBE_TIMEOUT = 6
ACTION_FIELDS = {
    'whoami': (set(), set()), 'list': (set(), set()), 'projects': (set(), {'offset'}),
    'status': ({'siteId'}, set()), 'logs': ({'siteId'}, set()), 'probe': ({'siteId'}, set()),
    'publish': ({'id', 'projectId', 'slug', 'port'}, {'command', 'autostart'}),
    'update': ({'siteId', 'version'}, {'projectId', 'slug', 'port', 'enabled', 'command', 'autostart'}),
    **{action: ({'siteId', 'version'}, set()) for action in ('enable', 'disable', 'delete', 'start', 'stop', 'restart')},
}


def bridge_key():
    path = Path(os.getenv('HM_SITE_AGENT_BRIDGE_KEY_FILE', '/home/lion/.config/happynewmah/site-agent-bridge.key'))
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError()
            key = handle.read(129).strip()
        if not re.fullmatch(rb'[a-fA-F0-9]{64}', key):
            raise ValueError()
        return key  # ASCII hex bytes, deliberately not bytes.fromhex().
    except (OSError, ValueError):
        fail(503, 'SITE_AGENT_BRIDGE_UNAVAILABLE', 'Agent 站点接入尚未配置')


def signature(key, stamp, owner, raw):
    message = '\n'.join(('hnm-site-agent-v1', stamp, owner, hashlib.sha256(raw).hexdigest())).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


class Bridge:
    def __init__(self):
        self.seen = {}

    def verify(self, owner, stamp, supplied, raw):
        if (not isinstance(stamp, str) or not re.fullmatch(r'[0-9]{19}', stamp)
                or abs(time.time_ns()-int(stamp)) > 30_000_000_000
                or not isinstance(supplied, str) or not re.fullmatch(r'[a-f0-9]{64}', supplied)):
            fail(401, 'SITE_AGENT_SIGNATURE_INVALID', 'Agent 站点签名无效')
        expected = signature(bridge_key(), stamp, owner, raw)
        if not hmac.compare_digest(supplied, expected):
            fail(401, 'SITE_AGENT_SIGNATURE_INVALID', 'Agent 站点签名无效')
        now = time.monotonic()
        for value, created in list(self.seen.items()):
            if now-created > 60:
                self.seen.pop(value, None)
        if expected in self.seen:
            fail(401, 'SITE_AGENT_REPLAY_REJECTED', 'Agent 请求已使用，请重新提交')
        if len(self.seen) >= MAX_REPLAYS:
            fail(503, 'SITE_AGENT_BUSY', 'Agent 站点入口繁忙，请稍后重试')
        # No await between checking and consuming a signature in this event loop.
        self.seen[expected] = now


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def envelope(raw):
    def invalid_constant(_):
        raise ValueError('Invalid JSON constant')
    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        if not isinstance(value, dict) or set(value) != {'instance', 'containerId', 'request'}:
            raise ValueError()
        if not isinstance(value['instance'], str) or uid(value['instance']) != value['instance']:
            raise ValueError()
        if not isinstance(value['containerId'], str) or not re.fullmatch('[a-f0-9]{64}', value['containerId']):
            raise ValueError()
        request = value['request']
        if not isinstance(request, dict) or set(request) != {'action', 'params'}:
            raise ValueError()
        action, params = request['action'], request['params']
        if not isinstance(action, str) or action not in ACTION_FIELDS or not isinstance(params, dict):
            raise ValueError()
        required, optional = ACTION_FIELDS[action]
        if required-set(params) or set(params)-required-optional:
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError, DomainError, RecursionError):
        fail(400, 'SITE_AGENT_INVALID_REQUEST', 'Agent 站点请求字段或格式无效')


async def principal(db, owner, instance, disconnected=None):
    row = await db.one('''SELECT u.*,g.permissions,g.policy_version AS group_policy_version
        FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1''', [owner])
    if not row or row['status'] != 'active':
        fail(403, 'ACCOUNT_DISABLED', '所属账户不存在或已停用')
    if not row['permissions']['startProfile']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许运行项目或发布站点')
    return sites.agent_principal(row, instance, disconnected)


async def projects(db, runtime, actor, params):
    offset = params.get('offset', 0)
    if type(offset) is not int or not 0 <= offset <= 1000000:
        fail(400, 'SITE_AGENT_INVALID_REQUEST', '项目分页位置无效')
    response = await runtime.call({'op': 'codex_chat', 'user_id': str(actor['id']), 'chat': {'action': 'projects', 'offset': offset}})
    value = response.get('chat')
    if response.get('user_id') != str(actor['id']) or not isinstance(value, dict) or value.get('ok') is not True:
        raise RuntimeError('INVALID_SITE_PROJECTS_RESPONSE')
    if not isinstance(value.get('projects'), list) or len(value['projects']) > 30 or type(value.get('hasMore')) is not bool:
        raise RuntimeError('INVALID_SITE_PROJECTS_RESPONSE')
    result, seen = [], set()
    for project in value['projects']:
        if not isinstance(project, dict):
            raise RuntimeError('INVALID_SITE_PROJECTS_RESPONSE')
        identity, name, workspace = project.get('id'), project.get('name'), project.get('workspace')
        if (not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', identity)
                or identity in seen or not isinstance(name, str) or not 1 <= len(name) <= 64
                or any(ord(c) < 32 or ord(c) == 127 for c in name)
                or not isinstance(workspace, str) or len(workspace) > 512
                or not workspace.startswith('/runtime/workspaces/')
                or any(ord(c) < 32 or ord(c) == 127 for c in workspace)
                or any(part in ('', '.', '..') for part in workspace[1:].split('/'))):
            raise RuntimeError('INVALID_SITE_PROJECTS_RESPONSE')
        seen.add(identity)
        result.append({'id': identity, 'name': name, 'workspace': workspace})
    async with db.transaction() as c:
        await sites.current_actor(c, actor)
    return {'projects': result, 'hasMore': value['hasMore'], 'offset': offset}


async def https_probe(hostname):
    """Cancellable direct TLS with bounded headers and no response body reads."""
    checked = datetime.now(timezone.utc).isoformat()
    writer = None
    status, verified, ok = None, False, False
    try:
        async with asyncio.timeout(PROBE_TIMEOUT):
            reader, writer = await asyncio.open_connection(
                hostname, 443, ssl=ssl.create_default_context(), server_hostname=hostname,
                limit=PROBE_HEADERS, ssl_handshake_timeout=4, ssl_shutdown_timeout=1)
            verified = True  # open_connection returned after CA and hostname verification.
            writer.write(('GET / HTTP/1.1\r\nHost: ' + hostname + '\r\n'
                'User-Agent: HappyNewMah-Site-Probe/1\r\nConnection: close\r\n\r\n').encode('ascii'))
            await writer.drain()
            # Only retain headers, never read a response body or follow Location.
            header = await reader.readuntil(b'\r\n\r\n')
            first = header.split(b'\r\n', 1)[0]
            match = re.fullmatch(rb'HTTP/1\.[01] ([1-5][0-9]{2})(?: [\x20-\x7e]*)?', first)
            if len(header) <= PROBE_HEADERS and match:
                status = int(match[1])
                ok = 200 <= status < 300
    except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        if writer:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                pass
    return {'ok': ok, 'statusCode': status, 'tlsVerified': verified, 'checkedAt': checked}


async def probe(db, actor, identity):
    row = await sites.find(db, actor, identity)
    state = sites.site_view(row)
    if (not row['enabled'] or row['deletion_requested'] or row['observed_version'] != row['version']
            or state['status'] in ('pending', 'unknown', 'disabled', 'deleting', 'deleted')):
        fail(409, 'SITE_NOT_PUBLISHED', '站点尚未确认应用并启用，请先核对发布状态')
    if not isinstance(row['slug'], str) or not sites.SLUG.fullmatch(row['slug']):
        fail(409, 'SITE_NOT_PUBLISHED', '站点域名配置无效')
    hostname = row['slug'] + '.' + sites.SITE_SUFFIX
    result = await https_probe(hostname)
    async with db.transaction() as c:
        await sites.current_actor(c, actor)
        current = await sites.find(c, actor, identity)
        if current['version'] != row['version'] or not current['enabled'] or current['deletion_requested']:
            fail(409, 'SITE_VERSION_CONFLICT', '探测期间站点配置已变化，请重试')
        await sites.site_audit(c, actor, 'site.probe', identity, {'statusCode': result['statusCode'], 'ok': result['ok']})
    return {'probe': result}


async def handle(db, runtime, sync, owner, raw, disconnected=None):
    value = envelope(raw)
    request, instance = value['request'], value['instance']
    action, params = request['action'], request['params']
    actor = await principal(db, owner, instance, disconnected)
    result = await dispatch(db, runtime, sync, actor, action, params)
    # No host operation, sync or probe may return a result after revocation.
    async with db.transaction() as c:
        await sites.current_actor(c, actor)
    return result


async def dispatch(db, runtime, sync, actor, action, params):
    if action == 'whoami':
        return {'ownerId': str(actor['id']), 'instance': actor['_site_agent_instance'], 'siteSuffix': sites.SITE_SUFFIX}
    if action == 'list':
        return await sites.listing(db, actor)
    if action == 'projects':
        return await projects(db, runtime, actor, params)
    if action == 'publish':
        return await sites.create(db, runtime, sync, actor, params)
    identity = uid(params.get('siteId'))
    if action == 'status':
        return {'site': sites.site_view(await sites.find(db, actor, identity))}
    if action == 'logs':
        return await sites.logs(db, runtime, actor, identity)
    if action == 'probe':
        return await probe(db, actor, identity)
    arguments = {key: value for key, value in params.items() if key != 'siteId'}
    if action in ('update', 'enable', 'disable'):
        if action != 'update':
            arguments['enabled'] = action == 'enable'
        return await sites.update(db, runtime, sync, actor, identity, arguments)
    if action == 'delete':
        return await sites.delete(db, sync, actor, identity, arguments)
    if action in ('start', 'stop', 'restart'):
        return await sites.process(db, runtime, sync, actor, identity, {'action': action, **arguments})
    fail(400, 'SITE_AGENT_INVALID_REQUEST', 'Agent 站点操作不支持')
