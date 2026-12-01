"""Durable runtime work: short DB transactions, per-user session lock, host readback."""
import asyncio
import logging
import re
from uuid import uuid4
from .domain import (fail, fields, uid, owned_profile, profile_view, operation_view, audit, digest, compact, DomainError)
from .runtime_client import RuntimeError, capabilities, registry_users, container_status, profile_list

PENDING = ['queued', 'running', 'retry']
KINDS = ['stop_runtime', 'codex_initialize', 'codex_restart', 'codex_upgrade', 'codex_configure']


async def owner_policy(c, owner):
    row = await c.one('SELECT u.*,g.permissions,g.profile_limit,g.open_session_limit FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [owner])
    if not row:
        fail(404, 'NOT_FOUND', '用户不存在')
    return row


def permitted(actor, owner, kind):
    if actor['status'] != 'active' or (actor['id'] != owner['id'] and actor['role'] != 'admin'):
        fail(403, 'PERMISSION_DENIED', '操作授权已撤销')
    if owner['status'] != 'active':
        fail(403, 'ACCOUNT_DISABLED', '所属账户已停用')
    if kind in ('codex_initialize', 'codex_restart', 'codex_upgrade', 'codex_configure') and not owner['permissions']['startProfile']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许运行助手')
    if kind == 'codex_configure' and (not owner['permissions']['invokeModel'] or not owner['permissions']['editProfile']):
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许配置或调用大模型')
    permission = {'init_runtime': 'createProfile', 'create_profile': 'createProfile', 'start_profile': 'startProfile', 'delete_profile': 'deleteProfile', 'configure_profile': 'editProfile', 'bind_feishu': 'bindChannels', 'apply_feishu': 'bindChannels'}.get(kind)
    if permission and not owner['permissions'][permission] and (actor['role'] != 'admin' or kind in ('init_runtime', 'create_profile', 'start_profile')):
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许此操作')


async def insert_operation(c, actor, owner, profile, key, request_hash, kind):
    row = await c.one('''INSERT INTO operations(actor_id,owner_id,profile_id,idempotency_key,request_hash,kind,status,actor_auth_version,owner_auth_version)
        SELECT $1::uuid,$2::uuid,$3::uuid,$4::uuid,$5,$6,'queued',a.authorization_version,o.authorization_version FROM users a,users o WHERE a.id=$1 AND o.id=$2 RETURNING *''',
        [actor, owner, profile, key, request_hash, kind])
    await audit(c, actor, f'runtime.{kind}.queued', profile or owner, {'ownerId': str(owner), 'operationId': str(row['id'])})
    return row


async def enqueue(c, actor, request, path, body):
    rm = re.fullmatch(r'/api/runtime/(initialize|reconcile)', path)
    pm = re.fullmatch(r'/api/profiles/([^/]+)/(create|start|stop|delete|configure)', path)
    if request.method != 'POST' or not (rm or pm):
        return None
    patch = None
    if pm and pm[2] == 'configure':
        from .configuration import validate_patch
        patch = validate_patch(body)
    else:
        fields(body, ['ownerId'] if rm else [])
    profile = await owned_profile(c, actor, pm[1]) if pm else None
    owner_id = str(profile['owner_id']) if profile else uid(body.get('ownerId', str(actor['id'])))
    kind = ('init_runtime' if rm[1] == 'initialize' else 'reconcile_runtime') if rm else f'{pm[2]}_profile'
    owner = await owner_policy(c, owner_id)
    permitted(actor, owner, kind)
    key = uid(request.headers.get('idempotency-key'))
    request_hash = digest(compact(dict(kind=kind, ownerId=owner_id, profileId=str(profile['id']) if profile else None, **({'input': patch} if patch else {}))))
    old = await c.one('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor['id'], key])
    if old:
        if old['kind'] != kind or old['request_hash'] != request_hash:
            fail(409, 'IDEMPOTENCY_CONFLICT', '同一幂等标识不能用于不同请求')
        return {'operation': operation_view(old), 'replayed': True}
    if await c.one('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [owner_id, PENDING]):
        fail(409, 'RUNTIME_BUSY', '该用户已有运行任务，请等待完成或状态核对')
    if kind == 'init_runtime':
        await c.query('INSERT INTO user_runtimes(owner_id) VALUES($1) ON CONFLICT(owner_id) DO NOTHING', [owner_id])
        profile = await c.one('''INSERT INTO profiles(owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace)
            VALUES($1,'默认助手','creating',$2,$3,'default',$1,'default','/runtime/workspaces/default')
            ON CONFLICT(owner_id) WHERE kind='default' DO UPDATE SET display_name=profiles.display_name RETURNING *''', [owner_id, owner['memory_mode'], owner['memory_version']])
    else:
        if not await c.one('SELECT owner_id FROM user_runtimes WHERE owner_id=$1', [owner_id]):
            fail(409, 'RUNTIME_NOT_INITIALIZED', '请先初始化用户运行环境')
        if kind == 'create_profile':
            if profile['kind'] != 'child' or profile['status'] not in ('reserved', 'creating'):
                fail(409, 'INVALID_STATE', '只有预留的子 Profile 可以正式创建')
            count = await c.one("SELECT count(*) AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [owner_id])
            if owner['profile_limit'] == 0 or count['count'] > owner['profile_limit']:
                fail(409, 'PROFILE_LIMIT', '已超过所属组的子 Profile 上限')
            native = 'p-' + str(profile['id']).replace('-', '')
            profile = await c.one("UPDATE profiles SET status='creating',runtime_owner_id=owner_id,native_name=$2,workspace=$3,last_error=NULL WHERE id=$1 RETURNING *", [profile['id'], native, '/runtime/workspaces/' + native])
        elif profile:
            if not profile['native_name'] or profile['status'] in ('reserved', 'deleted', 'failed_cleaned'):
                fail(409, 'INVALID_STATE', '此记录没有可操作的原生 Profile')
            if kind == 'configure_profile' and profile['status'] not in ('stopped', 'running'):
                fail(409, 'INVALID_STATE', '请先完成 Profile 创建或清理')
            if kind == 'delete_profile':
                if profile['kind'] == 'default':
                    fail(409, 'DEFAULT_PROTECTED', '默认助手随用户运行环境保留，不能单独删除')
                await c.query("UPDATE profiles SET status='deleting' WHERE id=$1", [profile['id']])
    if patch:
        from .configuration import validate_selection
        await validate_selection(c, owner_id, patch.get('modelSelection'))
    operation = await insert_operation(c, actor['id'], owner_id, profile['id'] if profile else None, key, request_hash, kind)
    if patch:
        await c.query('UPDATE operations SET input=$2 WHERE id=$1', [operation['id'], patch])
        s = patch['modelSelection']
        await c.query('INSERT INTO profile_model_bindings(id,owner_id,profile_id,mode,provider_id,model) VALUES($1,$2,$3,$4,$5,$6)',
                      [operation['id'], owner_id, profile['id'], s['mode'], s.get('providerId'), s.get('model')])
    return {'operation': operation_view(operation), 'replayed': False, **({'profile': profile_view(profile)} if profile else {})}


async def enqueue_stop(c, actor, owner):
    if not await c.one('SELECT owner_id FROM user_runtimes WHERE owner_id=$1', [owner]):
        return None
    old = await c.one("SELECT * FROM operations WHERE owner_id=$1 AND kind='stop_runtime' AND status=ANY($2::text[])", [owner, PENDING])
    if old:
        return operation_view(old)
    key = str(uuid4())
    return operation_view(await insert_operation(c, actor, owner, None, key, digest(f'stop:{key}'), 'stop_runtime'))


class RuntimeWorker:
    def __init__(self, db, runtime, interval=1):
        self.db, self.runtime, self.interval = db, runtime, interval
        self.autollm_task = None
        self.task = None
        self.stopping = asyncio.Event()
        self.drain_lock = asyncio.Lock()

    async def stage(self, job, phase):
        await self.db.query('UPDATE operations SET phase=$2,updated_at=now() WHERE id=$1', [job['id'], phase])
        from .changes import publish
        publish(self.db, {'operations'}, job['owner_id'])

    async def authorize(self, job):
        async with self.db.transaction(policy=True) as c:
            owner = await owner_policy(c, job['owner_id'])
            if job['kind'] != 'stop_runtime':
                actor = await owner_policy(c, job['actor_id'])
                if job['actor_auth_version'] != actor['authorization_version'] or job['owner_auth_version'] != owner['authorization_version']:
                    fail(403, 'AUTHORIZATION_REVOKED', '任务提交后的账户授权已变更，请重新提交')
                permitted(actor, owner, job['kind'])
                if job['kind'] == 'create_profile':
                    count = await c.one("SELECT count(*) AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [job['owner_id']])
                    if owner['profile_limit'] == 0 or count['count'] > owner['profile_limit']:
                        fail(409, 'PROFILE_LIMIT', '当前子 Profile 上限不允许创建')
            return owner

    async def host(self, job, payload, restores=False):
        owner = await self.authorize(job)
        if (payload['op'] == 'start_user' or restores) and not owner['permissions']['startProfile']:
            fail(403, 'PERMISSION_DENIED', '所属用户组不允许恢复启动 Profile')
        if payload['op'] in ('create_user', 'start_user', 'stop_user'):
            job['container_verified'] = False
        return await self.runtime.call(payload)

    async def save_container(self, job, status):
        await self.db.query('UPDATE user_runtimes SET state=$2,data_retained=$3,observed_at=now(),last_error=NULL,updated_at=now() WHERE owner_id=$1',
            [job['owner_id'], 'ready' if status and status['present'] and status['running'] else 'stopped', bool(status and status['dataRetained'])])
        job['container_verified'] = True

    async def read_container(self, job):
        status = container_status(await self.host(job, {'op': 'status_user', 'user_id': str(job['owner_id'])}), str(job['owner_id']))
        await self.save_container(job, status)
        return status

    async def stopped_profiles(self, job):
        await self.db.query("UPDATE profiles SET status='stopped',observed_at=now() WHERE owner_id=$1 AND native_name IS NOT NULL AND status IN ('stopped','running')", [job['owner_id']])

    async def observe(self, job):
        try:
            snapshot = profile_list(await self.host(job, {'op': 'profile', 'user_id': str(job['owner_id']), 'operation': 'list'}), str(job['owner_id']))
        except Exception as error:
            code = error.code if isinstance(error, RuntimeError) else 'PROFILE_OBSERVATION_UNAVAILABLE'
            await self.db.query("UPDATE profiles SET last_error=$2 WHERE owner_id=$1 AND native_name IS NOT NULL AND status NOT IN ('deleted','failed_cleaned')", [job['owner_id'], code])
            raise
        async with self.db.transaction() as c:
            rows = await c.query("SELECT id,native_name FROM profiles WHERE owner_id=$1 AND native_name IS NOT NULL AND status NOT IN ('deleted','failed_cleaned')", [job['owner_id']])
            for p in rows:
                actual = next((o for o in snapshot['observations'] if o['name'] == p['native_name']), None)
                if actual and actual['state'] in ('running', 'stopped'):
                    await c.query("UPDATE profiles SET status=CASE WHEN status='deleting' THEN status ELSE $2 END,observed_at=now(),last_error=NULL WHERE id=$1", [p['id'], actual['state']])
                else:
                    code = 'PROFILE_NOT_OBSERVED' if not actual else 'PROFILE_PROCESS_FAILED' if actual['state'] == 'failed' else 'PROFILE_STATE_NOT_CONFIRMED'
                    await c.query('UPDATE profiles SET last_error=$2 WHERE id=$1', [p['id'], code])
        return snapshot

    @staticmethod
    def observed(snapshot, name):
        actual = next((p for p in snapshot['observations'] if p['name'] == name), None)
        if not actual:
            raise RuntimeError('PROFILE_RECONCILIATION_REQUIRED' if any(p['name'] == name for p in snapshot['reservations']) else 'PROFILE_NOT_OBSERVED')
        return actual

    @staticmethod
    def stable(actual):
        if actual['state'] == 'failed':
            raise RuntimeError('PROFILE_PROCESS_FAILED')
        if actual['state'] not in ('running', 'stopped'):
            raise RuntimeError('PROFILE_STATE_NOT_CONFIRMED')

    async def start_gateway(self, job, payload):
        try:
            await self.host(job, {**payload, 'operation': 'start'})
        except RuntimeError as original:
            if original.code != 'HOST_DOCKER_FAILED':
                raise
            # The deployed broker discards stdout before decoding a nonzero
            # runtime helper exit. Re-read only; never infer a configuration
            # cause, nor blindly repeat an already rejected start forever.
            try:
                container = await self.read_container(job)
                if not container['present'] or not container['running']:
                    raise original
                snapshot = await self.observe(job)
                actual = self.observed(snapshot, payload['profile'])
            except DomainError:
                raise
            except Exception:
                raise original from None
            if actual['state'] == 'running':
                return  # Lost/failed acknowledgement, but native readback won.
            if actual['state'] in ('stopped', 'failed'):
                raise RuntimeError('GATEWAY_START_FAILED') from None
            raise original

    async def execute(self, job):
        await self.authorize(job)
        if job['kind'].startswith('codex_'):
            from .codex import execute
            return await execute(self, job)
        await self.stage(job, 'capabilities')
        registry = await self.runtime.call({'op': 'list_users'})
        registered = next((u for u in registry_users(registry) if u['user_id'] == str(job['owner_id'])), None)
        container = await self.read_container(job) if registered else None
        kind = job['kind']
        if kind == 'stop_runtime':
            await self.stage(job, 'stopping_container')
            if container and container['running']:
                await self.host(job, {'op': 'stop_user', 'user_id': str(job['owner_id'])})
            if registered:
                container = await self.read_container(job)
            if container and container['running']:
                raise RuntimeError('STOP_NOT_CONFIRMED')
            await self.save_container(job, container)
            await self.stopped_profiles(job)
            return
        caps = capabilities(registry)
        await self.db.query('UPDATE user_runtimes SET capabilities=$2,updated_at=now() WHERE owner_id=$1', [job['owner_id'], caps])
        if kind == 'init_runtime':
            await self.stage(job, 'ensuring_container')
            if not container or not container['present']:
                if registered and container['registryState'] != 'retained':
                    raise RuntimeError('RUNTIME_RECOVERY_REQUIRED')
                await self.host(job, {'op': 'create_user', 'user_id': str(job['owner_id'])}, bool(registered))
                container = await self.read_container(job)
            if not container['present'] or container['registryState'] != 'ready' or not container['dataRetained']:
                raise RuntimeError('RUNTIME_RECOVERY_REQUIRED')
            if not container['running']:
                await self.host(job, {'op': 'start_user', 'user_id': str(job['owner_id'])})
                container = await self.read_container(job)
            if not container['present'] or not container['running']:
                raise RuntimeError('CONTAINER_START_NOT_CONFIRMED')
            await self.save_container(job, container)
            self.stable(self.observed(await self.observe(job), 'default'))
            return
        await self.save_container(job, container)
        if not container or not container['present'] or not container['running']:
            await self.stopped_profiles(job)
            if kind == 'reconcile_runtime' and container and container['present']:
                return
            raise RuntimeError('RUNTIME_STOPPED')
        if container['registryState'] != 'ready' or not container['dataRetained']:
            raise RuntimeError('RUNTIME_RECOVERY_REQUIRED')
        await self.stage(job, 'reconciling')
        snapshot = await self.observe(job)
        if kind == 'reconcile_runtime':
            rows = await self.db.query("SELECT native_name FROM profiles WHERE owner_id=$1 AND native_name IS NOT NULL AND status NOT IN ('deleted','failed_cleaned')", [job['owner_id']])
            for row in rows:
                self.stable(self.observed(snapshot, row['native_name']))
            return
        p = await self.db.one('SELECT * FROM profiles WHERE id=$1 AND owner_id=$2', [job['profile_id'], job['owner_id']])
        if not p or not p['native_name']:
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        native = next((o for o in snapshot['observations'] if o['name'] == p['native_name']), None)
        reservation = next((o for o in snapshot['reservations'] if o['name'] == p['native_name']), None)
        payload = {'op': 'profile', 'user_id': str(job['owner_id']), 'profile': p['native_name']}
        if kind == 'apply_feishu':
            from .feishu_setup import apply
            await apply(self, job, p, snapshot, caps)
        elif kind == 'configure_profile':
            if caps.get('profileConfigurationVersion') != 1:
                raise RuntimeError('CONFIGURATION_UNSUPPORTED')
            actual = self.observed(snapshot, p['native_name'])
            if actual['state'] != 'stopped':
                fail(409, 'CONFIGURATION_REQUIRES_STOPPED', '请先停止 Gateway 再编辑配置')
            from .configuration import configuration_view, validate_patch
            patch = validate_patch(job['input'])
            alias_patch = {}
            if 'modelSelection' in patch:
                from .configuration import validate_selection
                async with self.db.transaction(policy=True) as c:
                    await validate_selection(c, job['owner_id'], patch['modelSelection'])
                alias_patch = {'routing_alias': 'hm-model-' + str(job['id']).replace('-', '')}
            await self.stage(job, 'configuring_profile')
            result = await self.host(job, {'op': 'configure_profile', 'user_id': str(job['owner_id']),
                'profile': p['native_name'], 'operation_id': str(job['id']),
                'expected_revision': patch['expectedRevision'], 'max_tokens': patch['maxTokens'], **alias_patch})
            applied = configuration_view(result, str(job['owner_id']), p['native_name'])
            await self.stage(job, 'verifying_configuration')
            result = await self.host(job, {'op': 'profile_configuration', 'user_id': str(job['owner_id']), 'profile': p['native_name']})
            confirmed = configuration_view(result, str(job['owner_id']), p['native_name'])
            if not confirmed['configured'] or confirmed['maxTokens'] != patch['maxTokens'] or confirmed['revision'] != applied['revision'] or (alias_patch and confirmed.get('modelAlias') != alias_patch['routing_alias']):
                raise RuntimeError('CONFIGURATION_NOT_CONFIRMED')
        elif kind == 'create_profile' and not native:
            if reservation:
                raise RuntimeError('PROFILE_RECONCILIATION_REQUIRED')
            if len(snapshot['reservations']) >= caps['limits']['max_profiles']:
                raise RuntimeError('HOST_PROFILE_LIMIT')
            if sum(o['name'] != 'default' for o in snapshot['reservations']) >= caps['limits']['max_named_profiles']:
                raise RuntimeError('HOST_NAMED_PROFILE_LIMIT')
            await self.stage(job, 'creating_profile')
            await self.host(job, {**payload, 'operation': 'create'})
        elif kind == 'start_profile':
            actual = self.observed(snapshot, p['native_name'])
            if actual['state'] != 'running':
                if actual['state'] not in ('stopped', 'failed'):
                    raise RuntimeError('PROFILE_STATE_NOT_CONFIRMED')
                if caps.get('profileConfigurationVersion') == 1:
                    from .configuration import configuration_view
                    result = await self.host(job, {'op': 'profile_configuration', 'user_id': str(job['owner_id']), 'profile': p['native_name']})
                    config = configuration_view(result, str(job['owner_id']), p['native_name'])
                    if not config['configured']:
                        raise RuntimeError('PROFILE_CONFIGURATION_REQUIRED' if config['editable'] else 'CONFIGURATION_RECOVERY_REQUIRED')
                occupied = sum(r['name'] != p['native_name'] and (r['running'] or r['enabled'] or any(o['name'] == r['name'] and (o['state'] == 'running' or o['enabled'] is True) for o in snapshot['observations'])) for r in snapshot['reservations'])
                if occupied >= caps['limits']['max_running']:
                    raise RuntimeError('HOST_RUNNING_PROFILE_LIMIT')
                await self.stage(job, 'starting_profile')
                await self.start_gateway(job, payload)
        elif kind == 'stop_profile':
            actual = self.observed(snapshot, p['native_name'])
            if actual['state'] != 'stopped' or (reservation and (reservation['running'] or reservation['uncertain'])):
                await self.stage(job, 'stopping_profile')
                await self.host(job, {**payload, 'operation': 'stop'})
        elif kind == 'delete_profile':
            if p['kind'] != 'child':
                raise RuntimeError('DEFAULT_PROTECTED')
            if not native and reservation:
                raise RuntimeError('PROFILE_RECONCILIATION_REQUIRED')
            if native:
                if native['state'] != 'stopped':
                    await self.host(job, {**payload, 'operation': 'stop'})
                await self.stage(job, 'deleting_profile')
                await self.host(job, {**payload, 'operation': 'delete'})
        await self.stage(job, 'verifying')
        snapshot = await self.observe(job)
        if kind == 'delete_profile':
            if any(r['name'] == p['native_name'] for r in snapshot['reservations'] + snapshot['observations']):
                raise RuntimeError('DELETE_NOT_CONFIRMED')
            async with self.db.transaction() as c:
                await c.query("UPDATE profiles SET status='deleted',workspace_retained=true,observed_at=now(),last_error=NULL WHERE id=$1", [p['id']])
                await c.query("UPDATE channel_bindings SET secret_ciphertext=NULL,allowed_users='[]',desired_enabled=false,status='removed',version=version+1,updated_at=now() WHERE profile_id=$1 AND status='saved'", [p['id']])
        else:
            actual = self.observed(snapshot, p['native_name'])
            self.stable(actual)
            if (kind == 'start_profile' and actual['state'] != 'running') or (kind == 'stop_profile' and actual['state'] != 'stopped'):
                raise RuntimeError('PROFILE_STATE_NOT_CONFIRMED')

    async def run_owner(self, owner):
        from .changes import publish
        job = None
        async with self.db.connection() as guard:
            key = f'{self.db.schema}:runtime:{owner}'
            locked = await guard.one('SELECT pg_try_advisory_lock(hashtextextended($1,0)) AS locked', [key])
            if not locked['locked']:
                return
            try:
                job = await guard.one("SELECT * FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) AND next_attempt_at<=now() ORDER BY (kind='stop_runtime') DESC,created_at,id LIMIT 1", [owner, PENDING])
                if not job:
                    return
                await guard.query("UPDATE operations SET status='running',attempts=attempts+1,updated_at=now() WHERE id=$1", [job['id']])
                publish(self.db, {'operations'}, owner)
                try:
                    await self.execute(job)
                    async with self.db.transaction() as c:
                        await c.query("UPDATE operations SET status='succeeded',phase='completed',last_error=NULL,updated_at=now() WHERE id=$1", [job['id']])
                        await audit(c, job['actor_id'], f"runtime.{job['kind']}.succeeded", job['profile_id'] or owner, {'operationId': str(job['id'])})
                except Exception as error:
                    code = error.code if isinstance(error, (RuntimeError, DomainError)) else 'RUNTIME_INTERNAL_ERROR'
                    terminal = job['kind'] != 'stop_runtime' and (job['kind'].startswith('codex_') or isinstance(error, DomainError) or bool(re.fullmatch(r'(?:HOST_)?FEISHU_.*|HOST_.*(?:LIMIT|QUOTA|CAPACITY).*|HOST_RUNTIME_REJECTED|HOST_ALREADY_REGISTERED|RUNTIME_STOPPED|RUNTIME_RECOVERY_REQUIRED|PROFILE_RECONCILIATION_REQUIRED|PROFILE_PROCESS_FAILED|PROFILE_CONFIGURATION_REQUIRED|CONFIGURATION_RECOVERY_REQUIRED|GATEWAY_START_FAILED|DEFAULT_PROTECTED|CONFIGURATION_UNSUPPORTED|CONFIGURATION_NOT_CONFIRMED|HOST_CONFIGURATION_(?:CONFLICT|IDEMPOTENCY_CONFLICT|REQUIRES_STOPPED|RECOVERY_REQUIRED|FORMAT_UNSUPPORTED|BOOTSTRAP_REQUIRED)', code)))
                    keep = isinstance(error, DomainError) or (job.get('container_verified', False) and not re.match(r'CONTROLLER_|INVALID_CONTAINER_OBSERVATION|HOST_(NOT_RUNNING|NOT_READY|NOT_FOUND|INTERNAL_ERROR)', code))
                    async with self.db.transaction() as c:
                        await c.query("UPDATE operations SET status=$2,last_error=$3,updated_at=now(),next_attempt_at=now()+($4*interval '1 second') WHERE id=$1", [job['id'], 'failed' if terminal else 'retry', code, min(60, 2 ** min(job['attempts']+1, 6))])
                        await c.query("UPDATE user_runtimes SET state=CASE WHEN $2='RUNTIME_STOPPED' THEN 'stopped' WHEN $3::boolean THEN state ELSE 'unknown' END,last_error=$2,updated_at=now() WHERE owner_id=$1", [owner, code, bool(keep)])
                        if job['profile_id']:
                            await c.query("UPDATE profiles SET last_error=CASE WHEN last_error IN ('PROFILE_NOT_OBSERVED','PROFILE_PROCESS_FAILED','PROFILE_STATE_NOT_CONFIRMED') THEN last_error ELSE $2 END WHERE id=$1", [job['profile_id'], code])
                        await audit(c, job['actor_id'], f"runtime.{job['kind']}.{'failed' if terminal else 'retry'}", job['profile_id'] or owner, {'operationId': str(job['id']), 'code': code})
            finally:
                await guard.query('SELECT pg_advisory_unlock(hashtextextended($1,0))', [key])
                if job:
                    publish(self.db, {'operations', 'runtime', 'resources', 'audit'}, owner)

    async def drain(self):
        async with self.drain_lock:
            rows = await self.db.query("SELECT owner_id,bool_or(kind='stop_runtime') AS stopping FROM operations WHERE kind=ANY($1::text[]) AND status=ANY($2::text[]) AND next_attempt_at<=now() GROUP BY owner_id ORDER BY stopping DESC,owner_id", [KINDS, PENDING])
            semaphore = asyncio.Semaphore(3)
            async def run(row):
                async with semaphore:
                    if not self.stopping.is_set():
                        await self.run_owner(row['owner_id'])
            await asyncio.gather(*(run(row) for row in rows))

    async def loop(self):
        while not self.stopping.is_set():
            try:
                await self.drain()
            except Exception:
                logging.getLogger('happynewmah').error('Runtime worker unavailable')
            try:
                await asyncio.wait_for(self.stopping.wait(), self.interval)
            except TimeoutError:
                pass

    def start(self):
        from .autollm_provision import loop as provision_loop
        self.autollm_task = asyncio.create_task(provision_loop(self))
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        self.stopping.set()
        tasks = [t for t in (self.task, self.autollm_task) if t]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=8)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
