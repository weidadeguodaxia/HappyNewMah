"""Private AutoLLM integration. Never expose upstream documents or credentials as API responses."""
import asyncio
import json
import math
import os
import re
import stat
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from .domain import DomainError
from .model_transport import request_json


# Both origins are platform-owned constants, never supplied by provider forms or HTTP clients.
_ORIGIN = 'https://auto-llm.151051.xyz'
_TOKEN_FILE = '/home/lion/.config/happynewmah/autollm-integration.token'
_MODEL = '自动优选'
_ID = re.compile(r'[a-z][a-z0-9_-]{0,59}')
_BEARER = re.compile(r'[!-~]{1,4096}')


class UpstreamError(DomainError):
    def __init__(self, code, message, *, uncertain=False, status=502):
        super().__init__(status, code, message)
        self.uncertain = uncertain


def _invalid(write=False):
    return UpstreamError('AUTOLLM_INVALID_RESPONSE', '平台模型服务返回的数据无效', uncertain=write)


def model_base_url():
    return _ORIGIN + '/v1'


def _private_file(path):
    """No symlinks, including ancestor components; open before checking file owner/mode."""
    parts = path.split('/')
    if not path.startswith('/') or not all(p not in ('', '.', '..') for p in parts[1:]):
        raise ValueError
    dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open('/', dflags)
    try:
        for part in parts[1:-1]:
            child = os.open(part, dflags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid not in (0, os.geteuid()) or meta.st_mode & 0o077:
            raise ValueError
        raw = stream.read(4098)
        if len(raw) > 4097:
            raise ValueError
        return raw.decode('ascii').removesuffix('\n')


def _token():
    try:
        token = os.environ.get('auto_llm_token') or _private_file(os.environ.get('HNM_AUTOLLM_TOKEN_FILE', _TOKEN_FILE))
        if not _BEARER.fullmatch(token):
            raise ValueError
        return token
    except (ValueError, OSError):
        raise UpstreamError('AUTOLLM_NOT_CONFIGURED', '平台模型服务凭证尚未就绪', status=503) from None


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise _invalid()
    return value


def _dict(value):
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _list(value):
    if not isinstance(value, list):
        raise _invalid()
    return value


def _text(value, maximum=120):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(not c.isprintable() for c in value):
        raise _invalid()
    return value


def _integer(value):
    if type(value) is not int or value < 0:
        raise _invalid()
    return value


def _seconds(value):
    if type(value) not in (int, float) or not 0 <= value <= 253402300799 or not math.isfinite(value):
        raise _invalid()
    return value


def _amount(value):
    if type(value) not in (str, float, int) or len(str(value)) > 64:
        raise _invalid()
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise _invalid() from None
    if not d.is_finite() or d < 0 or abs(d.as_tuple().exponent) > 128:
        raise _invalid()
    return format(d, 'f')


async def _request(method, path, body=None, *, secret=None, write=False, expect=200):
    base = model_base_url() if secret is not None else _ORIGIN + '/api/integration'
    bearer = _token() if secret is None else secret
    if not isinstance(bearer, str) or not _BEARER.fullmatch(bearer):
        raise UpstreamError('AUTOLLM_CREDENTIAL_INVALID', '平台模型凭证无效')
    payload = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() if body is not None else None
    try:
        status, data = await asyncio.to_thread(request_json, base, bearer, method, path, payload)
    except Exception:
        # Includes timeouts after sending a non-idempotent request and unreadable responses.
        # Do not chain exceptions: libraries may include raw URLs, headers, or snippets.
        raise UpstreamError('AUTOLLM_UNAVAILABLE', '平台模型服务暂时无法连接或确认结果',
                            uncertain=write, status=503) from None
    if status != expect:
        if status in (401, 403):
            raise UpstreamError('AUTOLLM_ACCESS_DENIED', '平台模型服务鉴权或授权失败')
        raise UpstreamError('AUTOLLM_REQUEST_FAILED', '平台模型服务未能完成请求',
                            uncertain=write and (status not in range(400, 500) or status == 408))
    if not isinstance(data, dict):
        raise _invalid(write)
    return data


def _named_id(data, field, name):
    matches = [item for item in _list(data.get(field)) if _dict(item).get('name') == name]
    if len(matches) != 1:
        raise UpstreamError('AUTOLLM_GRANT_UNAVAILABLE', '平台模型的服务商或路由策略不可用')
    return _id(matches[0].get('id'))


async def options():
    data = await _request('GET', '/virtual-key-options')
    provider_id = _named_id(data, 'providers', 'x-api')
    data = await _request('GET', '/virtual-key-options?' + urlencode({'provider_ids': provider_id}))
    return provider_id, _named_id(data, 'policies', '开发策略')


async def create_key(name, provider_id, policy_id, enabled=False):
    name = _text(name)
    if type(enabled) is not bool:
        raise ValueError('invalid activation flag')
    data = await _request('POST', '/virtual-keys', {
        'name': name, 'provider_ids': [_id(provider_id)], 'auto_enabled': True,
        'policy_id': _id(policy_id), 'enabled': enabled,
    }, write=True, expect=201)
    try:
        row = _dict(data.get('virtual_key'))
        key_id, secret = _id(row.get('id')), data.get('api_key')
        if row.get('name') != name or row.get('enabled') is not enabled or not isinstance(secret, str) or not _BEARER.fullmatch(secret):
            raise _invalid(True)
        return key_id, secret
    except UpstreamError:
        raise _invalid(True) from None


async def find_keys(name):
    rows = _list((await _request('GET', '/virtual-keys')).get('virtual_keys'))
    matches = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str):
            raise _invalid()
        if row['name'] == name:
            if type(row.get('enabled')) is not bool:
                raise _invalid()
            matches.append((_id(row.get('id')), row['enabled']))
    return matches


async def key_metadata(key_id):
    """Names are mutable and not unique. Resolve a bound credential only by ID."""
    _id(key_id)
    rows = _list((await _request('GET', '/virtual-keys')).get('virtual_keys'))
    matches = [row for row in rows if _dict(row).get('id') == key_id]
    if len(matches) != 1 or type(matches[0].get('enabled')) is not bool or not isinstance(matches[0].get('name'), str):
        raise _invalid()
    return matches[0]['name'], matches[0]['enabled']


async def set_name(key_id, display_name):
    if not isinstance(display_name, str) or not 1 <= len(display_name) <= 80:
        raise _invalid()
    data = await _request('PATCH', '/virtual-keys/' + _id(key_id), {'name': display_name}, write=True)
    row = data.get('virtual_key')
    if not isinstance(row, dict) or row.get('id') != key_id or row.get('name') != display_name:
        raise _invalid(True)


async def set_enabled(key_id, enabled):
    if type(enabled) is not bool:
        raise ValueError('invalid activation flag')
    data = await _request('PATCH', '/virtual-keys/' + _id(key_id), {'enabled': enabled}, write=True)
    row = data.get('virtual_key')
    if not isinstance(row, dict) or row.get('id') != key_id or row.get('enabled') is not enabled:
        raise _invalid(True)


async def validate_key(api_key):
    if not isinstance(api_key, str) or not _BEARER.fullmatch(api_key):
        raise UpstreamError('AUTOLLM_CREDENTIAL_INVALID', '平台模型凭证无效')
    data = await _request('GET', '/models', secret=api_key)
    from .models import MODEL_ID_PATTERN
    catalog = dict.fromkeys(row['id'] for row in _list(data.get('data'))
                            if isinstance(row, dict) and isinstance(row.get('id'), str)
                            and MODEL_ID_PATTERN.fullmatch(row['id']))
    if _MODEL not in catalog:
        raise UpstreamError('AUTOLLM_MODEL_UNAVAILABLE', '平台模型目录中没有自动优选')
    if len(catalog) > 500:
        raise _invalid()
    del catalog[_MODEL]
    return [_MODEL, *catalog]


def _verify_identity(data, key_id):
    if _dict(data.get('virtual_key')).get('id') != key_id:
        raise _invalid()


async def quota(key_id):
    data = await _request('POST', '/quota', {'key_id': _id(key_id)})
    _verify_identity(data, key_id)
    plan = _dict(data.get('effective_plan'))
    if (type(data.get('enabled')) is not bool or data.get('currency') != 'USD'
            or 'plan_id' not in data or data.get('key_id') != key_id):
        raise _invalid()
    windows = {}
    for period in ('5h', '7d'):
        row = _dict(_dict(data.get('windows')).get(period))
        if 'expires_at' not in row:
            raise _invalid()
        windows[period] = {'limitUsd': _amount(row.get('limit_usd')), 'usedUsd': _amount(row.get('used_usd')),
                           'remainingUsd': _amount(row.get('remaining_usd')),
                           'expiresAt': None if row['expires_at'] is None else _seconds(row['expires_at'])}
    return {'planName': _text(plan.get('name')), 'followsDefault': data['plan_id'] is None,
            'enforced': data['enabled'], 'currency': 'USD', 'windows': windows,
            'pendingCount': _integer(data.get('pending_count')), 'inflightCount': _integer(data.get('inflight_count'))}


async def usage(key_id, start=None, end=None):
    body = {'key_id': _id(key_id)}
    for field, value in (('start', start), ('end', end)):
        if value is not None:
            body[field] = _seconds(value)
    data = await _request('POST', '/usage', body)
    _verify_identity(data, key_id)
    stats = _dict(data.get('stats'))
    result = {'start': _seconds(data.get('start')), 'end': _seconds(data.get('end')),
              'retentionDays': _integer(data.get('retention_days'))}
    for source, target in (('total','requests'), ('errors','errors'), ('unpriced','unpricedRequests'),
                           ('unknown_usage','unknownUsageRequests')):
        result[target] = _integer(stats.get(source))
    for source, target in (('input_tokens','inputTokens'), ('output_tokens','outputTokens'),
                           ('reasoning_tokens','reasoningTokens'), ('cached_tokens','cachedTokens')):
        result[target] = None if stats.get(source) is None else _integer(stats[source])
    result['totalTokens'] = (result['inputTokens'] + result['outputTokens']
                             if None not in (result['inputTokens'], result['outputTokens']) else None)
    result['estimatedCostUsd'] = None if stats.get('cost_usd') is None else _amount(stats['cost_usd'])
    return result


async def reset_quota(key_id, period, reason):
    if period not in ('5h', '7d', 'all') or not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
        raise UpstreamError('AUTOLLM_INVALID_RESET', '请选择有效周期并填写 1 至 300 字的重置原因', status=400)
    data = await _request('POST', '/quota/reset', {
        'key_id': _id(key_id), 'period': period, 'reason': reason.strip(), 'confirm': True,
    }, write=True)
    if data.get('key_id') != key_id or data.get('period') != period or type(data.get('count')) is not int or data['count'] != 1:
        raise _invalid(True)
