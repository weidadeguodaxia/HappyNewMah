"""Codex runs at user scope; no Hermes Profile is created or required."""
import asyncio
import re
import time
from .domain import fail, fields, uid, digest, compact, operation_view
from .runtime import owner_policy, permitted, insert_operation, PENDING
from .runtime_client import RuntimeError, registry_users, container_status
from deployment.codex import approved_versions


def published_version(version, *, allow_latest=False):
    try:
        return approved_versions.approved(version, allow_latest=allow_latest)
    except (ValueError, OSError):
        fail(409, 'CODEX_VERSION_NOT_APPROVED', '该 Codex 版本尚未由平台验证发布，请选择已发布版本')


def job_version(job):
    # Old jobs containing an unresolved "latest" are not allowed to drift when
    # a new platform release changes the recommendation. Resubmit explicitly.
    version = job.get('input', {}).get('version')
    if not isinstance(version, str) or not approved_versions.VERSION.fullmatch(version):
        raise RuntimeError('CODEX_VERSION_NOT_PINNED')
    try:
        return approved_versions.approved(version)
    except (ValueError, OSError):
        raise RuntimeError('CODEX_VERSION_NOT_APPROVED') from None


async def target(c, actor, owner):
    owner = await owner_policy(c, uid(owner))
    permitted(actor, owner, 'codex_status')
    return owner


def view(result, owner):
    value = result.get('codex')
    if (result.get('user_id') != owner or not isinstance(value, dict)
            or type(value.get('running')) is not bool
            or value.get('version') is not None and (not isinstance(value['version'], str) or not re.fullmatch(r'0\.[0-9]+\.[0-9]+', value['version']))):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    return {k: value.get(k) for k in ('installed', 'running', 'pid', 'startedAt', 'version', 'lastError', 'home', 'workspace', 'sharedConfig', 'transport', 'network', 'modelConfigured', 'modelRevision', 'modelAlias', 'modelId')}


def database_view(value):
    if (not isinstance(value, dict) or type(value.get('provisioned')) is not bool
            or type(value.get('running')) is not bool or value['running'] and not value['provisioned']):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    if not value['provisioned']:
        return {'provisioned': False, 'running': False}
    if (value.get('transport') != 'unix' or value.get('diskHardQuotaEnforced') is not True
            or any(type(value.get(k)) is not int or value[k] <= 0 for k in ('cpuMillis', 'memoryMiB', 'storageMiB'))):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    return {k: value[k] for k in ('provisioned', 'running', 'transport', 'diskHardQuotaEnforced', 'cpuMillis', 'memoryMiB', 'storageMiB')}


async def chat_settings(db, actor, owner):
    # This is the last applied platform configuration, NOT a live process probe.
    # Create/send still check the real runtime, binding and current permissions.
    async with db.transaction() as c:
        await target(c, actor, owner)
        binding = await c.one("""SELECT b.id FROM codex_model_bindings b JOIN operations o ON o.id=b.id
            WHERE b.owner_id=$1 AND o.status='succeeded' ORDER BY o.updated_at DESC,b.created_at DESC LIMIT 1""", [owner])
        options = await model_options(c, owner, 'hm-codex-' + binding['id'].hex if binding else None)
        row = await c.one('SELECT state FROM user_runtimes WHERE owner_id=$1', [owner])
        return {'codex': {'historyStore': 'platform', 'initialized': bool(row),
                          'running': bool(row and row['state'] == 'ready'), 'modelOptions': options}}


async def read(db, runtime, actor, owner):
    async with db.transaction() as c:
        await target(c, actor, owner)
    registry = registry_users(await runtime.call({'op': 'list_users'}))
    registered = next((u for u in registry if u['user_id'] == owner), None)
    if not registered or registered['state'] == 'retained':
        result = {'initialized': False, 'installed': False, 'running': False, 'version': None, 'lastError': None}
    else:
        observed = await runtime.call({'op': 'status_user', 'user_id': owner})
        state = container_status(observed, owner)
        if not state['running']:
            result = {'initialized': True, 'running': False, 'version': None, 'lastError': 'RUNTIME_STOPPED'}
        else:
            result = {'initialized': True, **view(await runtime.call({'op': 'codex', 'user_id': owner, 'action': 'status'}), owner)}
        if 'database' in observed:
            result['database'] = database_view(observed['database'])
    async with db.transaction() as c:
        current = await owner_policy(c, actor['id'])
        await target(c, current, owner)
        result['modelOptions'] = await model_options(c, owner, result.get('modelAlias'))
        result['modelOptions']['available'] = model_ready(result, result['modelOptions'])
    try:
        result['releases'] = approved_versions.projection(result.get('version'))
    except (ValueError, OSError):
        # A damaged publication manifest disables install/upgrade, but must not
        # hide running service status or prevent reading existing chat history.
        result['releases'] = None
        result['releasesError'] = 'CODEX_RELEASES_UNAVAILABLE'
    return {'codex': result}


def model_ready(status, options):
    selection = options.get('selection')
    return bool(status.get('running') and status.get('modelConfigured') is True and options.get('available')
                and selection and selection.get('model') == status.get('modelId'))


async def enqueue(c, actor, request, action, body):
    fields(body, ['ownerId', 'version'] if action == 'upgrade' else ['ownerId', 'expectedRevision', 'providerId', 'model'] if action == 'configure' else ['ownerId'])
    owner_id = uid(body.get('ownerId', str(actor['id'])))
    owner = await target(c, actor, owner_id)
    kind = 'codex_' + action
    permitted(actor, owner, kind)
    version = body.get('version', 'latest')
    if action == 'upgrade' and (not isinstance(version, str) or version != 'latest' and not re.fullmatch(r'0\.[0-9]+\.[0-9]+', version)):
        fail(400, 'INVALID_VERSION', '请选择平台已发布的 Codex 正式版本')
    key = uid(request.headers.get('idempotency-key'))
    payload = {'version': version} if action == 'upgrade' else {}
    if action == 'configure':
        from .models import model_id
        if not isinstance(body.get('expectedRevision'), str) or not re.fullmatch(r'[a-f0-9]{64}', body['expectedRevision']):
            fail(400, 'INVALID_CONFIGURATION_REVISION', '请先核对 Codex 运行状态')
        provider_id = uid(body.get('providerId'))
        payload = {'expectedRevision': body['expectedRevision'], 'providerId': provider_id}
        if 'model' in body:
            payload['model'] = model_id(body['model'])
    hashed = digest(compact({'kind': kind, 'ownerId': owner_id, **payload}))
    old = await c.one('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor['id'], key])
    if old:
        if old['kind'] != kind or old['request_hash'] != hashed:
            fail(409, 'IDEMPOTENCY_CONFLICT', '任务标识已用于其他请求')
        return {'operation': operation_view(old), 'replayed': True}
    # Hash the caller's intent above, but persist the concrete target below.
    # Retrying "latest" after the platform recommendation changes still reuses
    # the original operation instead of selecting a newer runtime.
    if action == 'upgrade':
        payload = {'version': published_version(version, allow_latest=True), 'requestedVersion': version}
    elif action == 'initialize':
        payload = {'version': published_version('latest', allow_latest=True)}
    if action == 'configure':
        from .configuration import validate_selection
        if 'model' not in payload:
            provider = await c.one('SELECT models FROM model_providers WHERE id=$1 AND owner_id=$2 AND enabled', [payload['providerId'], owner_id])
            if not provider or not provider['models']:
                fail(409, 'MODEL_SELECTION_UNAVAILABLE', '厂商没有可用模型，请重新选择')
            payload['model'] = provider['models'][0]
        await validate_selection(c, owner_id, {'mode': 'fixed', 'providerId': payload['providerId'], 'model': payload['model']})
    if await c.one('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [owner_id, PENDING]):
        fail(409, 'RUNTIME_BUSY', '该用户已有运行任务，请等待完成')
    await c.query('INSERT INTO user_runtimes(owner_id) VALUES($1) ON CONFLICT(owner_id) DO NOTHING', [owner_id])
    operation = await insert_operation(c, actor['id'], owner_id, None, key, hashed, kind)
    await c.query('UPDATE operations SET input=$2 WHERE id=$1', [operation['id'], payload])
    if action == 'configure':
        await c.query('INSERT INTO codex_model_bindings(id,owner_id,provider_id,model) VALUES($1,$2,$3,$4)', [operation['id'], owner_id, payload['providerId'], payload['model']])
    return {'operation': operation_view(operation), 'replayed': False}


async def execute(worker, job):
    owner = str(job['owner_id'])
    if job['kind'] == 'codex_upgrade' or job['kind'] == 'codex_initialize' and job.get('input', {}).get('version'):
        job_version(job)
    registered = next((u for u in registry_users(await worker.runtime.call({'op': 'list_users'})) if u['user_id'] == owner), None)
    if job['kind'] == 'codex_initialize':
        await worker.stage(job, 'ensuring_container')
        if getattr(worker, 'environment_sync', None):
            await worker.authorize(job)
            await worker.environment_sync.before_create(job)
        if not registered or registered['state'] == 'retained':
            await worker.host(job, {'op': 'create_user', 'user_id': owner})
        state = await worker.read_container(job)
        if not state['running']:
            await worker.host(job, {'op': 'start_user', 'user_id': owner})
            state = await worker.read_container(job)
        if not state['running']:
            raise RuntimeError('RUNTIME_STOPPED')
    elif not registered:
        raise RuntimeError('RUNTIME_NOT_INITIALIZED')
    else:
        state = await worker.read_container(job)
        if not state['running']:
            raise RuntimeError('RUNTIME_STOPPED')
    action = job['kind'].removeprefix('codex_')
    await worker.stage(job, 'codex_' + action)
    payload = {'op': 'codex', 'user_id': owner, 'action': 'status' if action == 'initialize' else action}
    if action != 'initialize':
        payload['operation_id'] = str(job['id'])
    if action == 'upgrade':
        payload['version'] = job_version(job)
    if action == 'configure':
        from .configuration import validate_selection
        async with worker.db.transaction() as c:
            await validate_selection(c, owner, {'mode': 'fixed', 'providerId': job['input']['providerId'], 'model': job['input']['model']})
        payload.update(expected_revision=job['input']['expectedRevision'], model=job['input']['model'], alias='hm-codex-' + str(job['id']).replace('-', ''))
    result = await initial_status(worker, job, payload, owner) if action == 'initialize' else view(await worker.host(job, payload), owner)
    if action == 'initialize' and not result.get('version'):
        await worker.stage(job, 'installing_codex')
        result = view(await worker.host(job, {'op': 'codex', 'user_id': owner, 'action': 'upgrade',
            'operation_id': str(job['id']), 'version': job_version(job)}), owner)
    elif action == 'initialize' and not result['running']:
        result = view(await worker.host(job, {'op': 'codex', 'user_id': owner, 'action': 'restart', 'operation_id': str(job['id'])}), owner)
    if action == 'configure' and (result.get('modelAlias') != payload['alias'] or result.get('modelId') != payload['model']):
        raise RuntimeError('CODEX_MODEL_NOT_CONFIRMED')
    if not result['running'] or not result['version']:
        raise RuntimeError('CODEX_NOT_RUNNING')
    if action == 'initialize':
        await migrate_native(worker, job, owner)
        await worker.authorize(job)
    if action == 'initialize' and registered is None:
        from .extensions import initialize_defaults
        await worker.authorize(job)
        await initialize_defaults(worker.db, worker.runtime, owner, new_environment=True)


async def migrate_native(worker, job, owner):
    # Retained or stopped environments may miss the release-time migration.
    # Each bounded batch rechecks the job's current authorization via host().
    remaining = None
    for _ in range(10000):
        result = await worker.host(job, {'op': 'codex_chat', 'user_id': owner,
                                        'chat': {'action': 'migrate_native'}})
        chat = result.get('chat') if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get('user_id') != owner
                or not isinstance(chat, dict) or chat.get('ok') is not True
                or type(chat.get('nativeChatVersion')) is not int or chat['nativeChatVersion'] != 1
                or type(chat.get('done')) is not bool
                or type(chat.get('migrated')) is not int or not 0 <= chat['migrated'] <= 8
                or type(chat.get('remaining')) is not int or chat['remaining'] < 0
                or chat['done'] != (chat['remaining'] == 0)
                or not chat['done'] and chat['migrated'] == 0
                or remaining is not None and chat['remaining'] >= remaining):
            raise RuntimeError('CODEX_CHAT_MIGRATION_REQUIRED')
        if chat['done']:
            return
        remaining = chat['remaining']
    raise RuntimeError('CODEX_CHAT_MIGRATION_REQUIRED')


async def initial_status(worker, job, payload, owner):
    # Docker running is earlier than the tenant supervisor's control socket.
    # Only repeat read-only observations; never replay a restart/configuration.
    deadline = time.monotonic() + 30
    while True:
        try:
            return view(await worker.host(job, payload), owner)
        except RuntimeError as error:
            if error.code != 'HOST_CODEX_OPERATION_FAILED' or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(.5)


async def model_options(c, owner, alias):
    from uuid import UUID
    providers = await c.query('SELECT id,name,models,enabled FROM model_providers WHERE owner_id=$1 ORDER BY created_at,id', [owner])
    selection = None
    available = False
    if isinstance(alias, str) and re.fullmatch(r'hm-codex-[a-f0-9]{32}', alias):
        binding = await c.one('SELECT * FROM codex_model_bindings WHERE id=$1 AND owner_id=$2', [str(UUID(alias[9:])), owner])
        if binding:
            selected = next((p for p in providers if p['id'] == binding['provider_id']), None)
            available = bool(selected and selected['enabled'] and selected['models'])
            selection = {'providerId': str(binding['provider_id']), 'providerName': selected['name'] if selected else '已删除厂商', 'model': binding['model']}
    policy = await c.one('SELECT g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [owner])
    permitted_model = bool(policy and policy['permissions']['invokeModel'])
    return {'selection': selection, 'available': available and permitted_model,
            'choices': [{'providerId': str(p['id']), 'providerName': p['name'], 'model': m} for p in providers if p['enabled'] and permitted_model for m in p['models']]}
