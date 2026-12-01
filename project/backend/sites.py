"""Owner-bound public sites with durable desired state and verified host reconciliation.

No transaction is held across host I/O. Names remain claimed until the host has
confirmed withdrawal, including after rename, timeout, restart and deletion.
"""
import asyncio
import logging
import re
from datetime import datetime, timezone
from uuid import uuid4

from deployment.sites.contract import MAX_COMMAND, MAX_SITES, RESERVED_PORTS, RESERVED_SLUGS
from .domain import admin, audit, fail, fields, uid
from .runtime_client import RuntimeError

SITE_SUFFIX = 'site.hnm.151051.xyz'
SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
RESERVED_NAMES = RESERVED_SLUGS
STATUSES = {'running', 'stopped', 'unreachable', 'disabled', 'unknown'}
PROCESS_STATES = {'running', 'stopped', 'failed', 'unmanaged', 'unknown'}
ERROR_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,95}')
_AGENT_MARKER = object()


def agent_principal(user, instance, disconnected=None):
    """An in-process capability, never reconstructed from browser JSON fields."""
    return dict(user, _site_agent_marker=_AGENT_MARKER, _site_agent_instance=instance,
                _site_agent_disconnected=disconnected)


def is_agent(actor):
    return actor.get('_site_agent_marker') is _AGENT_MARKER


async def site_audit(c, actor, action, target, details=None):
    value = dict(details or {})
    if is_agent(actor):
        value.update(source='site_agent', instance=actor['_site_agent_instance'])
    await audit(c, actor['id'], action, target, value)


def config(body, before=None):
    allowed = {'id', 'projectId', 'slug', 'port', 'enabled', 'command', 'autostart'} if before is None else {'projectId', 'slug', 'port', 'enabled', 'command', 'autostart', 'version'}
    fields(body, allowed)
    result = {
        'projectId': uid(body.get('projectId', str(before['project_id']) if before else None)),
        'slug': body.get('slug', before['slug'] if before else None),
        'port': body.get('port', before['port'] if before else None),
        'enabled': body.get('enabled', before['enabled'] if before else True),
        'command': body.get('command', before['command'] if before else ''),
        'autostart': body.get('autostart', before['autostart'] if before else False),
    }
    if not isinstance(result['slug'], str) or not SLUG.fullmatch(result['slug']) or result['slug'] in RESERVED_NAMES:
        fail(400, 'INVALID_SITE_NAME', '站点名称须为 1—63 位小写字母、数字或中划线，首尾为字母或数字，且不能使用保留名称')
    if type(result['port']) is not int or not 1024 <= result['port'] <= 65535 or result['port'] in RESERVED_PORTS:
        fail(400, 'INVALID_SITE_PORT', '请填写 1024—65535 的应用端口，不能使用平台保留端口')
    if any(type(result[key]) is not bool for key in ('enabled', 'autostart')):
        fail(400, 'INVALID_SITE_CONFIGURATION', '启用和自动启动必须为布尔值')
    command = result['command']
    if not isinstance(command, str) or '\0' in command or len(command.encode()) > MAX_COMMAND or command and not command.strip():
        fail(400, 'INVALID_SITE_COMMAND', f'启动命令最多 {MAX_COMMAND} 字节；留空时只转发已运行的服务')
    if result['autostart'] and not command:
        fail(400, 'INVALID_SITE_CONFIGURATION', '自动启动需要填写启动命令')
    if before is not None:
        version(body)
    return result


def version(body):
    value = body.get('version')
    if type(value) is not int or not 1 <= value <= 2**53-1:
        fail(400, 'INVALID_SITE_VERSION', '请提交当前站点版本，刷新后重试')
    return value


def site_view(row, *, include_command=True):
    status = row['observed_status']
    if row['deleted_at']:
        status = 'deleted'
    elif row['deletion_requested']:
        status = 'deleting'
    elif row['observed_version'] != row['version']:
        status = 'pending'
    elif not row['enabled']:
        status = 'disabled'
    elif not row['observed_at'] or (datetime.now(timezone.utc) - row['observed_at']).total_seconds() > 30:
        status = 'unknown'
    hostname = row['slug'] + '.' + SITE_SUFFIX
    return {
        'id': str(row['id']), 'ownerId': str(row['owner_id']), 'projectId': str(row['project_id']),
        'slug': row['slug'], 'hostname': hostname, 'url': 'https://' + hostname,
        'port': row['port'], 'enabled': row['enabled'], 'command': row['command'] if include_command else '',
        'autostart': row['autostart'], 'version': row['version'],
        'desiredState': 'deleting' if row['deletion_requested'] else 'enabled' if row['enabled'] else 'disabled',
        'status': status, 'reachable': row['reachable'] and status == 'running',
        'processState': row['process_state'] if status not in ('pending', 'unknown', 'deleted') else 'unknown',
        'lastError': row['last_error'], 'createdAt': row['created_at'], 'updatedAt': row['updated_at'],
        'observedAt': row['observed_at'], **({'ownerName': row['owner_name']} if 'owner_name' in row else {}),
    }


def runtime_config(row):
    return {'id': str(row['id']), 'projectId': str(row['project_id']), 'slug': row['slug'], 'port': row['port'],
            'enabled': row['enabled'], 'command': row['command'], 'autostart': row['autostart'], 'version': row['version']}


async def owner_allowed(c, owner):
    row = await c.one('''SELECT u.status,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1''', [owner])
    if not row or row['status'] != 'active':
        fail(403, 'ACCOUNT_DISABLED', '所属账户已停用')
    if not row['permissions']['startProfile']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许运行项目或发布站点')


async def current_actor(c, actor, administrative=False):
    """Recheck a live browser session or the separate internal Agent principal."""
    if is_agent(actor):
        if administrative:
            fail(403, 'FORBIDDEN', 'Agent 入口只能管理本人的站点')
        disconnected = actor.get('_site_agent_disconnected')
        if disconnected and await disconnected():
            fail(403, 'SITE_AGENT_REQUEST_REVOKED', 'Agent 连接已断开，请先查询状态再决定是否重试')
        current = await c.one('''SELECT u.*,g.permissions,g.policy_version AS group_policy_version
            FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1''', [actor['id']])
        if (not current or current['status'] != 'active'
                or current['authorization_version'] != actor['authorization_version']
                or current['role'] != actor['role'] or current['group_id'] != actor['group_id']
                or current['group_policy_version'] != actor['group_policy_version']):
            fail(403, 'SITE_AGENT_AUTHORIZATION_REVOKED', '站点操作期间账户或授权已变化，请重新读取环境后重试')
        if not current['permissions']['startProfile']:
            fail(403, 'PERMISSION_DENIED', '所属用户组不允许运行项目或发布站点')
        return current
    current = await c.one('''SELECT u.*,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id
        WHERE u.id=$1 AND u.status='active' AND EXISTS
        (SELECT 1 FROM sessions s WHERE s.user_id=u.id AND s.csrf_token=$2 AND s.expires_at>now())''',
        [actor['id'], actor['csrf_token']])
    if not current or current['authorization_version'] != actor['authorization_version'] or current['role'] != actor['role']:
        fail(401, 'UNAUTHENTICATED', '登录或权限已变化，请刷新后重新登录')
    if administrative:
        admin(current)
    return current


async def project_check(runtime, owner, project_id):
    response = await runtime.call({'op': 'site_project', 'user_id': owner, 'project_id': project_id})
    value = response.get('project')
    if response.get('user_id') != owner or not isinstance(value, dict) or value.get('id') != project_id or not isinstance(value.get('name'), str):
        raise RuntimeError('INVALID_SITE_OBSERVATION')


async def find(c, actor, identity, *, admin_read=False, include_deleted=False):
    row = await c.one('''SELECT s.*,u.username AS owner_name FROM published_sites s JOIN users u ON u.id=s.owner_id
        WHERE s.id=$1 AND ($2::boolean OR s.owner_id=$3) AND ($4::boolean OR s.deleted_at IS NULL)''',
        [uid(identity), admin_read and actor['role'] == 'admin' and not is_agent(actor), actor['id'], include_deleted])
    if not row:
        fail(404, 'NOT_FOUND', '未找到站点')
    return row


def observation(value, expected):
    if not isinstance(value, dict) or value.get('id') != expected['id'] or value.get('version') != expected['version'] or type(value.get('version')) is not int:
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    process = value.get('process')
    error = value.get('lastError')
    if value.get('status') not in STATUSES or type(value.get('reachable')) is not bool or not isinstance(process, dict) or process.get('state') not in PROCESS_STATES:
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    if value['status'] == 'running' and not value['reachable'] or value['status'] != 'running' and value['reachable']:
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    if error is not None and (not isinstance(error, str) or not ERROR_CODE.fullmatch(error)):
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    if 'pid' in process and process['pid'] is not None and (type(process['pid']) is not int or process['pid'] <= 0):
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    return value


class SitesSync:
    def __init__(self, db, runtime, interval=5):
        self.db, self.runtime, self.interval = db, runtime, interval
        self.lock, self.wake, self.task = asyncio.Lock(), asyncio.Event(), None

    async def sync(self, owner=None):
        async with self.lock:
            owners = await self.db.query('''SELECT DISTINCT u.id FROM users u JOIN published_sites s ON s.owner_id=u.id
                WHERE ($1::uuid IS NULL OR u.id=$1) ORDER BY u.id''', [owner])
            failures = []
            for user in owners:
                identity = str(user['id'])
                try:
                    await self.sync_owner(identity)
                except RuntimeError as error:
                    failures.append(error)
                    updated = await self.db.query('''UPDATE published_sites SET last_error=$2,observed_status='unknown',reachable=false
                        WHERE owner_id=$1 AND deleted_at IS NULL AND
                        (last_error IS DISTINCT FROM $2 OR observed_status<>'unknown' OR reachable) RETURNING id''',
                        [identity, error.code if ERROR_CODE.fullmatch(error.code) else 'SITE_SYNC_UNAVAILABLE'])
                    if updated:
                        from .changes import publish
                        publish(self.db, {'sites'}, identity)
                    logging.getLogger('happynewmah').warning('Site publication sync unavailable for %s', identity)
            if failures and owner:
                raise failures[0]

    async def sync_owner(self, owner):
        # Serialize snapshot/version allocation with policy writes and other
        # synchronizers. Wall-clock corrections must never reverse policy order.
        # Release the database lock before contacting the runtime.
        async with self.db.transaction(policy=True) as c:
            rows = await c.query('''SELECT u.status AS account_status,g.permissions,s.*
                FROM users u JOIN user_groups g ON g.id=u.group_id
                LEFT JOIN published_sites s ON s.owner_id=u.id AND s.deleted_at IS NULL
                WHERE u.id=$1 ORDER BY s.id''', [owner])
            version = await c.one("SELECT nextval('site_policy_version_seq') AS value") if rows else None
        if not rows:
            return
        policy = rows[0]
        permitted = policy['account_status'] == 'active' and policy['permissions']['startProfile']
        desired = [runtime_config(row) for row in rows if row['id'] and not row['deletion_requested']] if permitted else []
        stamp = version['value']
        result = await self.runtime.call({'op': 'sites_sync', 'user_id': owner, 'policy_version': stamp, 'sites': desired})
        if result.get('user_id') != owner or type(result.get('policy_version')) is not int or result.get('policy_version') != stamp or not isinstance(result.get('sites'), list):
            raise RuntimeError('INVALID_SITE_OBSERVATION')
        expected = {row['id']: row for row in desired}
        observed = {}
        for row in result['sites']:
            identity = row.get('id') if isinstance(row, dict) else None
            if identity not in expected or identity in observed:
                raise RuntimeError('INVALID_SITE_OBSERVATION')
            observed[identity] = observation(row, expected[identity])
        if set(observed) != set(expected):
            raise RuntimeError('INVALID_SITE_OBSERVATION')
        # Host has atomically applied this entire snapshot. Only matching current
        # database versions may be marked applied or release their old names.
        changed = False
        async with self.db.transaction(policy=True) as c:
            for row in rows:
                if not row['id']:
                    continue
                identity = str(row['id'])
                current = await c.one('SELECT * FROM published_sites WHERE id=$1 FOR UPDATE', [identity])
                if current['version'] != row['version'] or current['deleted_at']:
                    continue
                if row['deletion_requested']:
                    changed = True
                    await c.query("UPDATE published_sites SET deleted_at=now(),observed_status='deleted',observed_at=now(),reachable=false,last_error=NULL WHERE id=$1", [identity])
                    await c.query('DELETE FROM site_slug_claims WHERE site_id=$1', [identity])
                    continue
                state = observed.get(identity)
                signature = (row['version'], state['status'] if state else 'disabled',
                             state['process']['state'] if state else 'stopped',
                             state['reachable'] if state else False, state['lastError'] if state else None)
                changed = changed or signature != (current['observed_version'], current['observed_status'],
                    current['process_state'], current['reachable'], current['last_error'])
                await c.query('''UPDATE published_sites SET observed_version=$2,observed_status=$3,process_state=$4,
                    reachable=$5,last_error=$6,observed_at=now() WHERE id=$1''', [identity, row['version'], state['status'] if state else 'disabled', state['process']['state'] if state else 'stopped', state['reachable'] if state else False, state['lastError'] if state else None])
                await c.query('DELETE FROM site_slug_claims WHERE site_id=$1 AND slug<>$2', [identity, row['slug']])
        if changed:
            from .changes import publish
            publish(self.db, {'sites'}, owner)

    async def attempt(self, owner):
        try:
            await self.sync(owner)
        except RuntimeError:
            self.wake.set()

    async def loop(self):
        while True:
            self.wake.clear()
            try:
                await self.sync()
            except Exception:
                logging.getLogger('happynewmah').warning('Site publication sync unavailable')
            try:
                await asyncio.wait_for(self.wake.wait(), self.interval)
            except TimeoutError:
                pass

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


async def claim(c, slug, site):
    existing = await c.one('SELECT site_id FROM site_slug_claims WHERE slug=$1', [slug])
    if existing and str(existing['site_id']) != site:
        fail(409, 'SITE_NAME_CONFLICT', '这个站点名称已被使用或正在撤销，请选择其他名称')
    if not existing:
        await c.query('INSERT INTO site_slug_claims(slug,site_id) VALUES($1,$2)', [slug, site])


async def listing(db, actor, administrative=False):
    if administrative:
        if is_agent(actor):
            fail(403, 'FORBIDDEN', 'Agent 入口只能管理本人的站点')
        admin(actor)
    rows = await db.query('''SELECT s.*,u.username AS owner_name FROM published_sites s JOIN users u ON u.id=s.owner_id
        WHERE s.deleted_at IS NULL AND ($1::boolean OR s.owner_id=$2) ORDER BY s.created_at DESC,s.id LIMIT 500''', [administrative, actor['id']])
    return {'sites': [site_view(row, include_command=str(row['owner_id']) == str(actor['id'])) for row in rows]}


async def create(db, runtime, sync, actor, body):
    values = config(body)
    identity, owner = uid(body['id']) if 'id' in body else str(uuid4()), str(actor['id'])
    async with db.transaction() as c:
        await owner_allowed(c, owner)
    await project_check(runtime, owner, values['projectId'])
    async with db.transaction(policy=True) as c:
        await current_actor(c, actor)
        await owner_allowed(c, owner)
        old = await c.one('SELECT * FROM published_sites WHERE id=$1', [identity])
        if old:
            if str(old['owner_id']) != owner or old['deleted_at'] or runtime_config(old) != dict(values, id=identity, version=old['version']):
                fail(409, 'IDEMPOTENCY_CONFLICT', '同一站点标识不能用于不同配置')
        else:
            count = await c.one('SELECT count(*) AS n FROM published_sites WHERE owner_id=$1 AND deleted_at IS NULL', [owner])
            if count['n'] >= MAX_SITES:
                fail(409, 'SITE_LIMIT_REACHED', f'每用户最多创建 {MAX_SITES} 个站点，请先删除不再使用的站点')
            await c.query('''INSERT INTO published_sites(id,owner_id,project_id,slug,port,enabled,command,autostart)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8)''', [identity, owner, values['projectId'], values['slug'], values['port'], values['enabled'], values['command'], values['autostart']])
            await claim(c, values['slug'], identity)
            await site_audit(c, actor, 'site.create', identity, {'slug': values['slug'], 'projectId': values['projectId'], 'port': values['port']})
    from .changes import publish
    publish(db, {'sites'}, owner)
    await sync.attempt(owner)
    return {'site': site_view(await find(db, actor, identity))}


async def update(db, runtime, sync, actor, identity, body, administrative=False):
    before = await find(db, actor, identity, admin_read=administrative)
    owner = str(before['owner_id'])
    if administrative:
        admin(actor)
        fields(body, {'enabled', 'version'})
        if body.get('enabled') is not False:
            fail(403, 'FORBIDDEN', '管理员跨用户只能停用站点')
        version(body)
        values = runtime_config(before)
        values['enabled'] = False
    else:
        values = config(body, before)
        async with db.transaction() as c:
            await owner_allowed(c, owner)
        if values['projectId'] != str(before['project_id']):
            await project_check(runtime, owner, values['projectId'])
    async with db.transaction(policy=True) as c:
        await current_actor(c, actor, administrative)
        row = await find(c, actor, identity, admin_read=administrative)
        if row['version'] != body['version'] or row['deletion_requested']:
            fail(409, 'SITE_VERSION_CONFLICT', '站点配置已变化，请刷新后重新操作')
        if not administrative:
            await owner_allowed(c, owner)
        await claim(c, values['slug'], str(row['id']))
        await c.query('''UPDATE published_sites SET project_id=$2,slug=$3,port=$4,enabled=$5,command=$6,autostart=$7,
            version=version+1,updated_at=now(),last_error=NULL WHERE id=$1''', [identity, values['projectId'], values['slug'], values['port'], values['enabled'], values['command'], values['autostart']])
        await site_audit(c, actor, 'site.admin.disable' if administrative else 'site.update', identity, {'slug': values['slug'], 'port': values['port'], 'enabled': values['enabled']})
    from .changes import publish
    publish(db, {'sites'}, owner)
    await sync.attempt(owner)
    return {'site': site_view(await find(db, actor, identity, admin_read=administrative), include_command=owner == str(actor['id']))}


async def delete(db, sync, actor, identity, body):
    fields(body, {'version'})
    expected = version(body)
    async with db.transaction(policy=True) as c:
        await current_actor(c, actor)
        row = await find(c, actor, identity, include_deleted=True)
        if row['deleted_at']:
            return {'site': site_view(row), 'deleted': True}
        if row['version'] != expected:
            fail(409, 'SITE_VERSION_CONFLICT', '站点配置已变化，请刷新后重新操作')
        if not row['deletion_requested']:
            await c.query('''UPDATE published_sites SET deletion_requested=true,enabled=false,version=version+1,
                updated_at=now() WHERE id=$1''', [identity])
            await site_audit(c, actor, 'site.delete.requested', identity)
    from .changes import publish
    publish(db, {'sites'}, row['owner_id'])
    await sync.attempt(str(row['owner_id']))
    result = await find(db, actor, identity, include_deleted=True)
    return {'site': site_view(result), 'deleted': bool(result['deleted_at'])}


async def check(db, sync, actor, identity, body):
    fields(body, set())
    row = await find(db, actor, identity)
    await sync.attempt(str(row['owner_id']))
    return {'site': site_view(await find(db, actor, identity))}


async def process(db, runtime, sync, actor, identity, body):
    fields(body, {'action', 'version'})
    expected = version(body)
    action = body.get('action')
    if action not in ('start', 'stop', 'restart'):
        fail(400, 'INVALID_SITE_ACTION', '请选择启动、停止或重启')
    async with db.transaction(policy=True) as c:
        await current_actor(c, actor)
        row = await find(c, actor, identity)
        if row['version'] != expected or row['deletion_requested']:
            fail(409, 'SITE_VERSION_CONFLICT', '站点配置已变化，请刷新后重新操作')
        await owner_allowed(c, str(actor['id']))
        if not row['command']:
            fail(400, 'SITE_PROCESS_UNMANAGED', '未设置启动命令，请在容器内自行管理此服务')
        if not row['enabled']:
            fail(409, 'SITE_DISABLED', '请先启用站点')
        await site_audit(c, actor, 'site.process.' + action + '.requested', identity)
    await sync.sync(str(actor['id']))
    async with db.transaction() as c:
        await current_actor(c, actor)
        await owner_allowed(c, str(actor['id']))
        current = await find(c, actor, identity)
        if current['version'] != expected or current['deletion_requested'] or not current['enabled']:
            fail(409, 'SITE_VERSION_CONFLICT', '站点配置已变化，请刷新后重新操作')
    response = await runtime.call({'op': 'site_process', 'user_id': str(actor['id']), 'site_id': identity, 'action': action})
    if response.get('user_id') != str(actor['id']) or response.get('site_id') != identity:
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    observation(response.get('site'), runtime_config(row))
    await sync.attempt(str(actor['id']))
    return {'site': site_view(await find(db, actor, identity))}


async def logs(db, runtime, actor, identity):
    row = await find(db, actor, identity)
    if not row['command']:
        return {'logs': '', 'truncated': False}
    result = await runtime.call({'op': 'site_logs', 'user_id': str(actor['id']), 'site_id': identity})
    if result.get('user_id') != str(actor['id']) or result.get('site_id') != identity or not isinstance(result.get('logs'), str) or len(result['logs'].encode()) > 65536 or type(result.get('truncated')) is not bool:
        raise RuntimeError('INVALID_SITE_OBSERVATION')
    async with db.transaction() as c:
        await current_actor(c, actor)
        await find(c, actor, identity)
    return {'logs': result['logs'], 'truncated': result['truncated']}


def host_error(error):
    if error.code in ('HOST_SITE_PROJECT_UNAVAILABLE', 'HOST_SITE_NOT_FOUND'):
        fail(404, error.code, '未找到所属项目或站点，请核对运行环境和项目')
    fail(503, error.code, '站点运行状态暂时无法核验，请刷新后核对；已保存的发布配置会继续自动重试')


async def handle(db, runtime, sync, actor, method, path, body):
    match = re.fullmatch(r'/api/(admin/)?sites(?:/([^/]+)(?:/(check|process|logs))?)?', path)
    if not match:
        fail(404, 'NOT_FOUND', '接口不存在')
    administrative, identity, action = bool(match[1]), match[2], match[3]
    if administrative:
        admin(actor)
    if identity:
        identity = uid(identity)
    if method == 'GET' and not identity:
        return await listing(db, actor, administrative)
    if administrative:
        if method == 'PATCH' and identity and not action:
            return await update(db, runtime, sync, actor, identity, body, True)
        fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
    if method == 'POST' and not identity:
        return await create(db, runtime, sync, actor, body)
    if method == 'GET' and identity and not action:
        return {'site': site_view(await find(db, actor, identity))}
    if method == 'PATCH' and identity and not action:
        return await update(db, runtime, sync, actor, identity, body)
    if method == 'DELETE' and identity and not action:
        return await delete(db, sync, actor, identity, body)
    if method == 'POST' and action == 'check':
        return await check(db, sync, actor, identity, body)
    if method == 'POST' and action == 'process':
        return await process(db, runtime, sync, actor, identity, body)
    if method == 'GET' and action == 'logs':
        return await logs(db, runtime, actor, identity)
    fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
