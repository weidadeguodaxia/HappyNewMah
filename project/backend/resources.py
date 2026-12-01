"""Admin resources. Host I/O never holds a database transaction."""
from uuid import uuid4
from deployment.resources.contract import validate_limits, validate_update
from .domain import admin, audit, fail, user_view
from .runtime_client import RuntimeError


def view(value):
    if not isinstance(value, dict) or value.get('state') not in ('running', 'stopped', 'retained', 'unknown'):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    if value['state'] == 'unknown':
        return {'state': 'unknown', 'editable': False, 'error': '无法核对容器，请稍后刷新'}
    try:
        validate_update({'limits': value['limits'], 'expectedRevision': value['revision']})
        actual = value['actual']
        if actual is not None and (not isinstance(actual, dict) or set(actual) != {'cpuMillis', 'memoryMiB'}
                or any(type(v) is not int or v < 0 for v in actual.values())):
            raise ValueError()
        if type(value['applied']) is not bool or type(value['editable']) is not bool:
            raise ValueError()
        if value['applied'] != (actual == value['limits']):
            raise ValueError()
        return {k: value[k] for k in ('state', 'limits', 'actual', 'applied', 'revision', 'editable')}
    except (KeyError, ValueError, TypeError):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE') from None


async def listing(db, runtime, actor):
    admin(actor)
    users = await db.query('SELECT * FROM users ORDER BY created_at,id')
    result = await runtime.call({'op': 'resource_list'})
    try:
        validate_limits(result['defaults'])
        bounds = result['bounds']
        if (set(bounds) != {'maxCpuMillis', 'maxMemoryMiB'}
                or any(type(v) is not int or v < 128 for v in bounds.values())):
            raise ValueError()
        observed = {}
        for row in result['users']:
            owner = row['ownerId']
            if owner in observed:
                raise ValueError()
            observed[owner] = view(row)
        return {'users': [{'user': user_view(u), **observed.get(str(u['id']), {
                    'state': 'uninitialized', 'limits': result['defaults'], 'actual': None, 'editable': False})} for u in users],
                'defaults': result['defaults'], 'bounds': bounds}
    except (KeyError, TypeError, ValueError):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE') from None


async def update(db, runtime, actor, owner, body):
    admin(actor)
    try:
        validate_update(body)
    except (ValueError, TypeError):
        fail(400, 'INVALID_RESOURCE_LIMITS', 'CPU 须为 0.1 核的倍数，内存须为 128 MiB 的倍数，请在允许范围内填写')
    if not await db.one('SELECT id FROM users WHERE id=$1', [owner]):
        fail(404, 'NOT_FOUND', '未找到用户')
    details = {'requestId': str(uuid4()), 'limits': body['limits'], 'expectedRevision': body['expectedRevision']}
    async with db.transaction() as c:
        await audit(c, actor['id'], 'resource.update.requested', owner, details)
    try:
        result = await runtime.call({'op': 'resource_update', 'user_id': owner, 'configuration': body})
        row = result.get('resource')
        if not isinstance(row, dict) or row.get('ownerId') != owner:
            raise RuntimeError('INVALID_RUNTIME_RESPONSE')
        resource = view(row)
        if resource.get('limits') != body['limits'] or resource.get('actual') is not None and not resource.get('applied'):
            raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    except RuntimeError as error:
        async with db.transaction() as c:
            await audit(c, actor['id'], 'resource.update.unconfirmed', owner, {**details, 'error': error.code})
        raise
    async with db.transaction() as c:
        await audit(c, actor['id'], 'resource.update.succeeded', owner, {**details, 'before': result.get('before'), 'resource': resource})
    return {'resource': resource}


def host_error(error):
    if error.code == 'HOST_RESOURCE_CONFLICT':
        fail(409, error.code, '容器状态或配置已变化，请重新读取配置后提交')
    if error.code == 'HOST_RESOURCE_CAPACITY':
        fail(400, error.code, '配额超过宿主机容量，请降低配置后重试')
    fail(503, error.code, '资源配置暂时无法核验；若已提交修改，请刷新核对目标配额与实际配额后再操作')
