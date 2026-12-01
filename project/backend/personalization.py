"""Owner-scoped personal Codex guidance; never returns other configuration files."""
import base64
import re
from .domain import audit, fail, fields, uid
from .runtime import owner_policy, permitted
from .runtime_client import RuntimeError
from deployment.codex.personalization_contract import validate, MAX_BYTES, READ_MAX_BYTES

ERRORS = {
    'PERSONALIZATION_CONFLICT': (409, '个性化设置已被修改，请重新读取后再保存；当前草稿仍保留'),
    'PERSONALIZATION_TOO_LARGE': (413, '个性化设置不能超过 8 KiB（8192 字节）'),
    'PERSONALIZATION_INVALID_REQUEST': (400, '个性化设置请求无效，请重新读取后再保存'),
    'PERSONALIZATION_UNSAFE_PATH': (409, '指引文件或目录使用了不支持的链接，请先在运行环境中核对'),
    'HOST_CODEX_RUNTIME_STOPPED': (409, '请先初始化或启动 Codex 运行环境'),
    'HOST_NOT_REGISTERED': (409, '请先初始化 Codex 运行环境'),
}


async def authorize(c, actor, owner, write=False):
    current = await owner_policy(c, actor['id'])
    target = await owner_policy(c, owner)
    permitted(current, target, 'codex_status')
    if write and (str(current['id']) != owner or current['role'] != 'admin' and not target['permissions']['editProfile']):
        fail(403, 'PERMISSION_DENIED', '仅可在有配置权限时修改本人的个性化设置')
    return str(current['id']) == owner and (current['role'] == 'admin' or target['permissions']['editProfile'])


async def handle(db, runtime, actor, owner, method, body):
    owner = uid(owner)
    if method not in ('GET', 'PUT'):
        fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
    write = method == 'PUT'
    async with db.transaction(policy=write) as c:
        can_edit = await authorize(c, actor, owner, write)
        value = {'action': 'read'}
        if write:
            fields(body, ['content', 'expectedRevision'])
            if not isinstance(body.get('content'), str):
                fail(400, 'PERSONALIZATION_INVALID_REQUEST', '个性化设置正文无效')
            try:
                content = body['content'].encode('utf-8')
            except UnicodeError:
                fail(400, 'PERSONALIZATION_INVALID_REQUEST', '个性化设置正文必须为有效的 UTF-8 文本')
            # Base64 bounds JSON expansion within the host's 64 KiB frame.
            value = {'action': 'save', 'contentBase64': base64.b64encode(content).decode(),
                     'expectedRevision': body.get('expectedRevision')}
        try:
            validate(value)
            result = await runtime.call({'op': 'codex_personalization', 'user_id': owner, 'personalization': value})
        except (ValueError, RuntimeError) as error:
            code = getattr(error, 'code', str(error))
            status, message = ERRORS.get(code, ERRORS.get(code.removeprefix('HOST_'), (503, '个性化设置暂不可用，请重新读取核对实际状态')))
            fail(status, code.removeprefix('HOST_') if code.startswith('HOST_PERSONALIZATION_') else code, message)
        state = result.get('personalization')
        if (result.get('user_id') != owner or not isinstance(state, dict)
                or not isinstance(state.get('content'), str) or len(state['content'].encode()) > READ_MAX_BYTES
                or not isinstance(state.get('revision'), str) or not re.fullmatch('[a-f0-9]{64}', state['revision'])
                or state.get('source') not in ('personal', 'missing') or type(state.get('overridePresent')) is not bool):
            fail(503, 'PERSONALIZATION_INVALID_RESPONSE', '个性化设置响应无法核验，请重新读取')
        can_edit = await authorize(c, actor, owner, write)
        if write:
            await audit(c, actor['id'], 'codex.personalization.saved', owner, {'revision': state['revision']})
    return {'personalization': {k: state[k] for k in ('content', 'revision', 'source', 'overridePresent')}, 'canEdit': can_edit, 'maxBytes': MAX_BYTES}
