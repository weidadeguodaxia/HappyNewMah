"""Per-user providers, validated catalogs and ordered runtime failover."""
import asyncio
import hashlib
import hmac
import http.client
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4
from .credentials import ChannelCredentials
from .domain import fail, fields, name, uid, enum, audit, compact
from .model_transport import request_json, open_upstream
from deployment.codex.model_errors import MAX_ERROR_BYTES, decode_error, error_code, public_error, retryable_error

# Codex includes local view_image results as base64 input images in subsequent
# Responses calls. Keep a bounded allowance consistent with both model bridges.
CODEX_REQUEST_MAX_BYTES = 16 * 1024 * 1024

PRESETS = {
    'qwen': ('阿里千问', 'https://dashscope.aliyuncs.com/compatible-mode/v1'),
    'deepseek': ('DeepSeek', 'https://api.deepseek.com/v1'),
    'kimi': ('月之暗面 Kimi', 'https://api.moonshot.cn/v1'),
    'glm': ('智谱 GLM', 'https://open.bigmodel.cn/api/paas/v4'),
    'custom': ('自定义大模型', ''),
}


class ModelCredentials(ChannelCredentials):
    def require(self):
        if not self.ready:
            fail(503, 'MODEL_CREDENTIAL_STORAGE_UNAVAILABLE', '大模型凭据存储尚未配置，请联系管理员')

    def encrypt(self, secret, owner, provider):
        # Separate domain from channel credentials even though the protected master key is shared.
        return super().encrypt(secret, 'model:' + str(owner), provider)

    def decrypt(self, ciphertext, owner, provider):
        from .domain import DomainError
        try:
            return super().decrypt(ciphertext, 'model:' + str(owner), provider)
        except DomainError as error:
            if error.code == 'CHANNEL_CREDENTIAL_UNREADABLE':
                fail(409, 'MODEL_CREDENTIAL_UNREADABLE', '模型凭据无法读取，请重新填写 API Key 并校验')
            raise


def base_url(value):
    from urllib.parse import urlsplit
    if not isinstance(value, str) or len(value) > 512 or re.search(r'[\s\x00-\x1f\\]', value):
        fail(400, 'INVALID_MODEL_URL', '请填写有效的 HTTPS API Base URL')
    try:
        u = urlsplit(value)
        if (u.scheme != 'https' or not u.hostname or u.username or u.password or u.query or u.fragment
                or u.port not in (None, 443) or not re.fullmatch(r'[A-Za-z0-9./_-]*', u.path)
                or '..' in u.path.split('/')):
            raise ValueError()
    except ValueError:
        fail(400, 'INVALID_MODEL_URL', '仅支持无用户名、查询参数的 HTTPS 地址（443 端口）')
    return value.rstrip('/')


MODEL_ID_PATTERN = re.compile(r'[^\W_][\w.:/@+-]{0,199}')


def model_id(value):
    # Unicode letters/digits (including Chinese); retain the existing punctuation and length limit.
    if not isinstance(value, str) or not MODEL_ID_PATTERN.fullmatch(value):
        fail(400, 'INVALID_MODEL_ID', '模型 ID 格式无效')
    return value


async def state(c, owner):
    settings = await c.one('SELECT * FROM user_model_settings WHERE owner_id=$1', [owner])
    providers = await c.query('SELECT * FROM model_providers WHERE owner_id=$1 ORDER BY created_at,id', [owner])
    routes = await c.query('SELECT * FROM model_routes WHERE owner_id=$1 ORDER BY priority,id', [owner])
    return {'revision': settings['revision'] if settings else 0,
            'routingActive': bool(settings and settings['routing_active']),
            'credentialStorageReady': ModelCredentials().ready,
            'providers': [dict(id=str(p['id']), kind=p['kind'], name=p['name'],
                               **({'managed': True} if p['kind']=='autollm' else {'baseUrl': p['base_url']}),
                               hasKey=True, models=p['models'], enabled=p['enabled'], validatedAt=p['validated_at']) for p in providers],
            'routes': [dict(id=str(r['id']), providerId=str(r['provider_id']), model=r['model'],
                            priority=r['priority'], enabled=r['enabled'], lastError=r['last_error'], cooldownUntil=r['cooldown_until']) for r in routes],
            'presets': [dict(kind=k, name=v[0], baseUrl=v[1]) for k,v in PRESETS.items()]}


async def touch(c, owner, expected):
    if type(expected) is not int or expected < 0:
        fail(400, 'INVALID_MODEL_REVISION', '请先读取模型配置')
    await c.query('INSERT INTO user_model_settings(owner_id) VALUES($1) ON CONFLICT DO NOTHING', [owner])
    current = await c.one('SELECT revision FROM user_model_settings WHERE owner_id=$1 FOR UPDATE', [owner])
    if current['revision'] != expected:
        fail(409, 'MODEL_CONFIGURATION_CONFLICT', '模型配置已变更，请刷新后重试')
    await c.query('UPDATE user_model_settings SET revision=revision+1 WHERE owner_id=$1', [owner])


async def actor_live(c, actor):
    from .runtime import owner_policy
    current = await owner_policy(c, actor['id'])
    if current['status'] != 'active' or current['authorization_version'] != actor['authorization_version']:
        fail(403, 'AUTHORIZATION_REVOKED', '账户授权已变更，请重新登录')
    if current['role'] != 'admin' and not current['permissions']['invokeModel']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许调用及配置大模型')
    return current


async def handle(db, actor, method, path, body):
    owner = actor['id']
    provider_match = re.fullmatch(r'/api/models/providers/([^/]+)', path)
    provider_id = uid(provider_match[1]) if provider_match else None
    async with db.transaction() as c:
        await actor_live(c, actor)
        if method == 'GET' and path == '/api/models':
            return await state(c, owner)
        previous = await c.one('SELECT * FROM model_providers WHERE owner_id=$1 AND id=$2', [owner, provider_id]) if provider_id else None
    if provider_id and not previous:
        fail(404, 'NOT_FOUND', '厂商配置不存在')
    if previous and previous['kind'] == 'autollm':
        fail(403, 'MANAGED_PROVIDER_READ_ONLY', '平台模型由系统管理，仅支持重新校验')
    if method == 'POST' and path == '/api/models/providers' or method == 'PATCH' and provider_id:
        fields(body, ['expectedRevision', 'kind', 'name', 'baseUrl', 'apiKey', 'modelIds'])
        kind = enum(body.get('kind'), list(PRESETS))
        label = name(body.get('name'), '厂商名称')
        url = base_url(body.get('baseUrl'))
        secret = body.get('apiKey')
        if not secret and previous:
            secret = ModelCredentials().decrypt(previous['secret_ciphertext'], owner, provider_id)
        if not isinstance(secret, str) or not 1 <= len(secret) <= 4096 or re.search(r'[\s\x00-\x1f\x7f]', secret):
            fail(400, 'INVALID_MODEL_KEY', '请填写有效的 API Key')
        supplied = body.get('modelIds', [])
        if not isinstance(supplied, list) or len(supplied) > 20:
            fail(400, 'INVALID_MODEL_ID', '手动模型 ID 最多填写 20 个')
        supplied = list(dict.fromkeys(model_id(v) for v in supplied))
        credentials = ModelCredentials(); credentials.require()
        from .domain import digest
        async with db.transaction() as c:
            bucket = digest('model-validation:' + str(owner))
            await c.query('DELETE FROM login_limits WHERE bucket=$1 AND reset_at<=now()', [bucket])
            attempt = await c.one("INSERT INTO login_limits(bucket,attempts,reset_at) VALUES($1,1,now()+interval '5 minutes') ON CONFLICT(bucket) DO UPDATE SET attempts=login_limits.attempts+1 RETURNING attempts", [bucket])
        if attempt['attempts'] > 20:
            fail(429, 'MODEL_VALIDATION_RATE_LIMIT', '厂商校验过于频繁，请 5 分钟后重试')
        try:
            async with asyncio.timeout(16):
                if supplied:
                    # Manual catalogs are verified against the actual inference endpoint.
                    for item in supplied:
                        status, result = await asyncio.to_thread(request_json, url, secret, 'POST', '/chat/completions',
                            compact({'model': item, 'messages': [{'role': 'user', 'content': 'Hi'}], 'max_tokens': 1, 'stream': False}).encode())
                        if status != 200 or not isinstance(result, dict) or not isinstance(result.get('choices'), list) or not result['choices']:
                            fail(400, 'MODEL_VALIDATION_FAILED', '模型调用校验失败，请检查模型 ID、密钥、余额和厂商地址')
                    catalog = supplied
                else:
                    status, result = await asyncio.to_thread(request_json, url, secret, 'GET', '/models')
                    if status != 200 or not isinstance(result, dict) or not isinstance(result.get('data'), list):
                        fail(400, 'MODEL_VALIDATION_FAILED', '无法获取模型列表，请检查地址和密钥；厂商不支持列表时可手动填写模型 ID 校验')
                    catalog = sorted({r['id'] for r in result['data'] if isinstance(r, dict) and isinstance(r.get('id'), str)
                                      and MODEL_ID_PATTERN.fullmatch(r['id'])})[:500]
                    if not catalog:
                        fail(400, 'MODEL_VALIDATION_FAILED', '厂商未返回可用模型，请手动填写模型 ID 校验')
        except (OSError, ValueError, TimeoutError, http.client.HTTPException):
            fail(400, 'MODEL_CONNECTION_FAILED', '厂商连接校验失败，请核对地址、TLS 证书和网络')
        new_id = provider_id or str(uuid4())
        encrypted = credentials.encrypt(secret, owner, new_id)
        async with db.transaction(policy=True) as c:
            await actor_live(c, actor)
            await touch(c, owner, body.get('expectedRevision'))
            if previous:
                await c.query('UPDATE model_providers SET kind=$3,name=$4,base_url=$5,secret_ciphertext=$6,models=$7::jsonb,validated_at=now() WHERE owner_id=$1 AND id=$2',
                              [owner, new_id, kind, label, url, encrypted, compact(catalog)])
                await c.query('DELETE FROM model_routes WHERE owner_id=$1 AND provider_id=$2 AND NOT(model=ANY($3::text[]))', [owner, new_id, catalog])
                await c.query('UPDATE model_routes SET last_error=NULL,cooldown_until=NULL WHERE owner_id=$1 AND provider_id=$2', [owner, new_id])
            else:
                count = await c.one("SELECT count(*) AS count FROM model_providers WHERE owner_id=$1 AND kind!='autollm'", [owner])
                if count['count'] >= 20: fail(400, 'MODEL_PROVIDER_LIMIT', '最多配置 20 个厂商')
                await c.query('INSERT INTO model_providers(id,owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)',
                              [new_id, owner, kind, label, url, encrypted, compact(catalog)])
            await audit(c, owner, 'model.provider.validated', new_id, {'kind': kind, 'modelCount': len(catalog), 'manualInferenceValidation': bool(supplied)})
            return await state(c, owner)
    async with db.transaction(policy=True) as c:
        await actor_live(c, actor)
        if method == 'DELETE' and provider_id:
            fields(body, ['expectedRevision'])
            await touch(c, owner, body.get('expectedRevision'))
            await c.query('DELETE FROM model_providers WHERE owner_id=$1 AND id=$2', [owner, provider_id])
            await audit(c, owner, 'model.provider.deleted', provider_id)
        elif method == 'POST' and path == '/api/models/provider-state':
            fields(body, ['expectedRevision', 'providers'])
            await touch(c, owner, body.get('expectedRevision'))
            providers = await c.query("SELECT * FROM model_providers WHERE owner_id=$1 AND kind!='autollm'", [owner])
            by_id = {str(p['id']): p for p in providers}
            if not isinstance(body.get('providers'), list) or len(body['providers']) != len(providers):
                fail(400, 'INVALID_MODEL_ROUTES', '请提交完整厂商开关')
            seen = set()
            for p in body['providers']:
                fields(p, ['id', 'enabled']); pid = uid(p.get('id'))
                if pid not in by_id or pid in seen or type(p.get('enabled')) is not bool:
                    fail(400, 'INVALID_MODEL_ROUTES', '厂商开关无效')
                seen.add(pid)
                await c.query('UPDATE model_providers SET enabled=$3 WHERE owner_id=$1 AND id=$2', [owner, pid, p['enabled']])
            await audit(c, owner, 'model.providers.updated', owner, {'providerCount': len(seen)})
        else:
            fail(404, 'NOT_FOUND', '接口不存在')
        return await state(c, owner)


def bridge_key():
    path = Path(os.getenv('HM_MODEL_BRIDGE_KEY_FILE', '/home/lion/.config/happynewmah/model-bridge.key'))
    try:
        import stat
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd,'rb') as file:
            st = os.fstat(file.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
                raise ValueError()
            key = file.read(129).strip()
        if len(key) != 64: raise ValueError()
        return key
    except (OSError, ValueError):
        fail(503, 'MODEL_BRIDGE_UNAVAILABLE', '模型代理接入尚未配置')


def bridge_signature(key, stamp, owner, method, suffix, body):
    message = '\n'.join((stamp,owner,method,suffix,hashlib.sha256(body).hexdigest())).encode()
    return hmac.new(key,message,hashlib.sha256).hexdigest()


def fallback_status(status, result=None):
    return retryable_error(status, error_code(status, result))


async def candidates(db, owner, alias=None, model=None):
    async with db.transaction(policy=True) as c:
        user = await c.one('SELECT u.*,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [owner])
        if not user or user['status'] != 'active' or not user['permissions']['invokeModel']:
            fail(403, 'PERMISSION_DENIED', '账户或模型调用权限不可用')
        if isinstance(alias, str) and re.fullmatch(r'hm-codex-[a-f0-9]{32}', alias):
            from uuid import UUID
            return await c.query('''SELECT b.id,b.provider_id,COALESCE($3::text,b.model) AS model,p.base_url,p.secret_ciphertext FROM codex_model_bindings b
                JOIN model_providers p ON p.id=b.provider_id AND p.owner_id=b.owner_id
                WHERE b.id=$1 AND b.owner_id=$2 AND p.enabled AND p.models ? COALESCE($3::text,b.model)''', [str(UUID(alias[9:])), owner, model])
        fail(410, 'FEATURE_REMOVED', '旧助手模型路由已移除')


async def route_request(db, owner, method, suffix, raw):
    from fastapi.responses import JSONResponse, StreamingResponse
    payload = None
    if method != 'POST' or suffix != '/responses':
        fail(410, 'FEATURE_REMOVED', '旧助手模型路由已移除')
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict): raise ValueError()
        alias = payload.get('model')
        if not isinstance(alias, str) or not re.fullmatch(r'hm-codex-[a-f0-9]{32}', alias):
            raise ValueError()
    except (ValueError, UnicodeError):
        fail(400, 'INVALID_MODEL_REQUEST', '模型请求无效')
    requested_model = model_id(payload.pop('_hmCodexModel')) if '_hmCodexModel' in payload else None
    choices = await candidates(db, owner, alias, requested_model)
    end = time.monotonic() + 905
    for candidate in choices:
        if time.monotonic() >= end: break
        # Re-read before each attempt, so changes made during upstream I/O take effect.
        current = await candidates(db, owner, alias, requested_model)
        selected = next((r for r in current or [] if r['id']==candidate['id']),None)
        if selected is None: continue
        from .global_guidance import inject
        value = dict(inject(payload), model=selected['model'])
        conn = response = None
        try:
            secret = ModelCredentials().decrypt(selected['secret_ciphertext'],owner,selected['provider_id'])
            if suffix == '/chat/completions' and 'max_completion_tokens' in value and 'max_tokens' not in value:
                value['max_tokens'] = value.pop('max_completion_tokens')
            conn,response = await asyncio.to_thread(open_upstream,selected['base_url'],secret,method,suffix,compact(value).encode(),min(900,end-time.monotonic()))
            status = response.status
            if status >= 400:
                try:
                    data = await asyncio.to_thread(conn.read,MAX_ERROR_BYTES + 1)
                except (OSError, ValueError, http.client.HTTPException):
                    data = b''
                result = public_error(status, decode_error(data))
                conn.deadline.close();response.close();conn.close()
                return JSONResponse({'error': result}, status_code=status, headers={'Cache-Control': 'no-store'})
            content_type = response.getheader('Content-Type','application/json').split(';')[0].lower()
            if content_type not in ('application/json','text/event-stream'):
                raise OSError('unavailable')
        except (OSError,ValueError,TimeoutError,http.client.HTTPException) as error:
            if conn is not None: conn.deadline.close()
            if response is not None: response.close()
            if conn is not None: conn.close()
            code = 'quota_or_rate_limit' if str(error)=='quota' else 'upstream_unavailable'
            await db.query("UPDATE model_routes SET last_error=$3,cooldown_until=now()+interval '60 seconds' WHERE owner_id=$1 AND id=$2",[owner,candidate['id'],code])
            continue
        await db.query('UPDATE model_routes SET last_error=NULL,cooldown_until=NULL WHERE owner_id=$1 AND id=$2',[owner,candidate['id']])
        async def stream(upstream=response, connection=conn):
            total = 0
            try:
                while True:
                    chunk = await asyncio.to_thread(connection.read1,65536)
                    connection.deadline.remaining()
                    if not chunk: break
                    total += len(chunk)
                    if total > 33554432: raise OSError('response too large')
                    yield chunk
            finally:
                connection.close();upstream.close()
        return StreamingResponse(stream(),status_code=response.status,media_type=content_type)
    return JSONResponse({'error':{'code':'NO_AVAILABLE_MODEL','message':'没有可用的已启用模型，请检查配置、厂商余额或稍后重试'}},status_code=503)
