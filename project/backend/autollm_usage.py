"""Local, account-scoped views and admin actions. No client-provided upstream identifiers."""
import asyncio
import re
from decimal import Decimal, ROUND_HALF_UP, localcontext
from uuid import uuid4

from . import autollm_upstream as upstream
from .domain import admin, audit, fail, fields, uid


ADMIN_PATH = re.compile(r'/api/admin/users/([^/]+)/(usage(?:/reset)?|autollm/retry)')


def interval(query):
    if set(query) - {'start', 'end'} or any(len(query.getlist(k)) != 1 for k in query):
        fail(400, 'INVALID_INTERVAL', '查询只接受开始和结束时间')
    def parse(key):
        value = query.get(key)
        if value is None:
            return None
        if not re.fullmatch(r'[0-9]{1,11}(?:\.[0-9]{1,6})?', value):
            fail(400, 'INVALID_INTERVAL', '请填写有效的时间范围')
        return float(value)
    start, end = parse('start'), parse('end')
    if start is not None and end is not None and start > end:
        fail(400, 'INVALID_INTERVAL', '开始时间不能晚于结束时间')
    return start, end


async def binding(c, owner):
    row = await c.one('''SELECT u.status AS user_status, a.state, a.desired_enabled, a.last_error, a.upstream_key_id
        FROM users u LEFT JOIN autollm_accounts a ON a.owner_id=u.id WHERE u.id=$1''', [owner])
    if not row:
        fail(404, 'NOT_FOUND', '用户不存在')
    return row


async def handle(db, request, actor, body):
    from .autollm_provision import public_status, revalidate, retry
    from .service import authenticate
    path = request.url.path
    match = ADMIN_PATH.fullmatch(path)
    if match:
        admin(actor)
        owner, action = uid(match[1]), match[2]
    else:
        owner = str(actor['id'])
        action = 'usage' if path == '/api/me/usage' else 'verify'
    if request.method != ('GET' if action == 'usage' else 'POST'):
        fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
    if action != 'usage' and request.query_params:
        fail(400, 'INVALID_FIELDS', '该操作不接受查询参数')

    # Recheck authorization inside the action transaction. For reads also recheck
    # after the remote request: a revoked session must not receive delayed results.
    async def authorize(c):
        fresh = await authenticate(c, request)
        if fresh['id'] != actor['id']:
            fail(403, 'FORBIDDEN', '操作身份已变更')
        if match:
            admin(fresh)
        return fresh

    if action == 'verify':
        fields(body, [])
        result = await revalidate(db, actor)
        return {'ok': True, 'validatedAt': result['validatedAt'], 'modelCount': result['modelCount']}

    if action == 'autollm/retry':
        fields(body, [])
        async with db.transaction(policy=True) as c:
            await authorize(c)
            await retry(c, owner)
            await audit(c, actor['id'], 'autollm.provision.retry', owner)
        return {'ok': True}

    if action == 'usage':
        start, end = interval(request.query_params)
        async with db.transaction() as c:
            await authorize(c)
            row = await binding(c, owner)
        status = public_status(row) if row['state'] else 'not_configured'
        result = {'status': status, 'plan': None, 'quota': None, 'usage': None}
        key = row['upstream_key_id']
        if not key:
            return result
        quota, usage = await asyncio.gather(upstream.quota(key), upstream.usage(key, start, end),
                                           return_exceptions=True)
        for value in (quota, usage):
            if isinstance(value, BaseException) and not isinstance(value, upstream.UpstreamError):
                raise value
        async with db.transaction() as c:
            await authorize(c)
            if (await binding(c, owner))['upstream_key_id'] != key:
                fail(409, 'ACCOUNT_CHANGED', '账户配置已变更，请刷新')
        if not isinstance(quota, upstream.UpstreamError):
            result['plan'] = {'name': quota['planName'], 'followsDefault': quota['followsDefault']}
            if match:
                windows = quota['windows']
            else:
                windows = {}
                for period, window in quota['windows'].items():
                    limit = Decimal(window['limitUsd'])
                    with localcontext() as context:
                        context.prec = 300
                        percent = (Decimal(window['usedUsd']) * 100 / limit).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if limit > 0 else None
                    windows[period] = {'usedPercent': float(percent) if percent is not None else None,
                                       'expiresAt': window['expiresAt']}
            result['quota'] = {'enabled': quota['enforced'], 'windows': windows,
                               'inflightCount': quota['inflightCount'], 'pendingCount': quota['pendingCount']}
            if match:
                result['quota']['currency'] = quota['currency']
        if not isinstance(usage, upstream.UpstreamError):
            result['usage'] = {k: usage[k] for k in ('start', 'end', 'retentionDays', 'requests', 'errors',
                               'inputTokens', 'outputTokens', 'cachedTokens', 'reasoningTokens', 'estimatedCostUsd',
                               'unpricedRequests', 'unknownUsageRequests')}
            if not match:
                result['usage'].pop('estimatedCostUsd')
                result['usage'].pop('unpricedRequests')
            result['usage']['tokens'] = usage['totalTokens']
        if isinstance(quota, upstream.UpstreamError) or isinstance(usage, upstream.UpstreamError):
            result['warning'] = '部分套餐或用量数据暂时无法获取，请稍后刷新'
        return result

    fields(body, ['period', 'reason', 'confirm'])
    period, reason = body.get('period'), body.get('reason')
    if body.get('confirm') is not True or period not in ('5h', '7d', 'all') or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300 or re.search(r'[\x00-\x1f\x7f]', reason):
        fail(400, 'INVALID_RESET', '请选择周期，填写 1 至 300 字的原因并确认重置')
    ref = uuid4().hex
    async with db.transaction(policy=True) as c:
        await authorize(c)
        key = (await binding(c, owner))['upstream_key_id']
        if not key:
            fail(409, 'AUTOLLM_NOT_CONFIGURED', '该用户尚未开通平台模型')
        await audit(c, actor['id'], 'autollm.quota.reset.request', owner,
                    {'period': period, 'reason': reason.strip(), 'reference': ref})
    # Only an opaque audit reference crosses the service boundary. Do not
    # retry an ambiguous financial action, including after a lost response.
    try:
        await upstream.reset_quota(key, period, 'HappyNewMah ' + ref)
    except upstream.UpstreamError as exc:
        outcome = 'unknown' if exc.uncertain else 'failed'
        async with db.transaction() as c:
            await audit(c, actor['id'], 'autollm.quota.reset.' + outcome, owner, {'reference': ref})
        if exc.uncertain:
            fail(502, 'RESET_OUTCOME_UNKNOWN', '重置结果未确认，请核对额度和审计记录，不要重复提交')
        raise
    async with db.transaction() as c:
        await audit(c, actor['id'], 'autollm.quota.reset.success', owner, {'reference': ref})
    return {'ok': True}
