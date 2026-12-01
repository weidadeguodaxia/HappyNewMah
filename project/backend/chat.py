"""Authorized native chat; calls never hold a platform transaction."""
import asyncio
import json
import re
import time

from fastapi.responses import StreamingResponse
from .domain import fail, fields, owned_profile, uid, audit, DomainError
from .runtime import owner_policy
from .runtime_client import RuntimeError
from .security import equal_token

ERRORS = {
    'CHAT_FILE_NOT_FOUND': (404, '文件或目录不存在，临时文件可能已被清理'),
    'CHAT_FILE_FORBIDDEN': (403, '仅支持本用户工作空间与临时目录中的普通文件和目录，不允许越界路径、符号链接或凭据目录'),
    'CHAT_FILE_CHANGED': (409, '文件已变化，请重新打开'),
    'CHAT_DIRECTORY_TOO_LARGE': (413, '目录条目过多，请打开更具体的子目录（最多 500 项）'),
    'CODEX_PROTOCOL_INCOMPATIBLE': (503, 'Codex 协议暂不兼容，已记录诊断供管理员核对；请勿重复提交结果未知的任务'),
    'CODEX_THREAD_BINDING_CHANGED': (409, '原生会话目录与项目绑定不一致，请联系管理员核对，勿直接重跑任务'),
    'CODEX_CHAT_MIGRATION_REQUIRED': (503, '会话数据正在等待原生兼容迁移，请联系管理员核对'),
    'CODEX_CHAT_CREATION_UNCONFIRMED': (409, '新会话创建结果无法确认，请核对会话列表或删除该空记录后重新开始'),
    'CODEX_PROJECT_UNAVAILABLE': (409, '项目目录不可用，请使用持久化工作空间中的普通目录，不能使用符号链接'),
    'CHAT_BUSY': (409, '助手正在处理另一条网页消息，请等待完成'),
    'CHAT_SESSION_BUSY': (409, '该会话仍有运行中或待核对的任务，请先停止并核对后再操作'),
    'CHAT_CONCURRENCY_LIMIT': (409, '已达到所属组同时工作的会话上限，请等待一个任务结束后再发送'),
    'CHAT_SESSION_ARCHIVED': (409, '该会话已归档，请先恢复会话再发送消息'),
    'CHAT_NOT_FOUND': (404, '会话、项目或回复任务不存在'),
    'CHAT_IDEMPOTENCY_CONFLICT': (409, '同一请求标识不能用于不同消息'),
    'CHAT_INVALID_REQUEST': (400, '聊天请求格式不正确'),
    'CHAT_INFERENCE_FAILED': (502, '助手调用失败，请检查模型配置后再试'),
    'CODEX_MODEL_REQUIRED': (409, '请先在 Codex 运行环境选择并应用厂商'),
    'CODEX_CHAT_UNAVAILABLE': (503, 'Codex 暂时无法连接，请在运行环境核对状态或重启'),
    'CODEX_RPC_REJECTED': (503, 'Codex 暂时无法读取该会话，请核对 CLI 版本和运行状态'),
    'CODEX_CHAT_RECONCILIATION_REQUIRED': (409, '上次任务结果尚未确认，请稍后刷新查看，勿重复提交原消息'),
    'CODEX_APPROVAL_EXPIRED': (409, '此审批已处理或已失效，请恢复接收最新状态'),
}
SID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z')


def session_id(value):
    if not isinstance(value, str) or not SID.fullmatch(value):
        fail(400, 'INVALID_SESSION_ID', '会话标识无效')
    return value


def page(value):
    try:
        if not re.fullmatch(r'[0-9]{1,7}', value): raise ValueError()
        number = int(value)
        if number > 1000000: raise ValueError()
        return number
    except (ValueError, TypeError):
        fail(400, 'INVALID_PAGINATION', '分页位置无效')


async def handle(db, runtime, request, profile_id, suffix, body, authenticate, codex_owner=None, history_updates=None):
    mutation = request.method not in ('GET', 'HEAD')
    native_ids = request.query_params.get('nativeIds') == 'true'
    def client_ids(value):
        # An already open pre-release page continues to use its original UUIDs
        # until refreshed. This changes presentation only, never ownership.
        if not codex_owner or native_ids:
            return value
        if isinstance(value, dict):
            result = {key: client_ids(item) for key, item in value.items()}
            if result.get('aliasSessionId'):
                result['sessionId'] = result['aliasSessionId']
            if result.get('aliasIds') and 'id' in result:
                result['id'] = result['aliasIds'][0]
            return result
        return [client_ids(item) for item in value] if isinstance(value, list) else value
    async def authorize(invoke=False):
        async with db.transaction() as c:
            actor = await authenticate(c, request)
            if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            if codex_owner:
                from .codex import target
                owner = await target(c, actor, codex_owner)
                if mutation and str(actor['id']) != codex_owner:
                    fail(403, 'PERMISSION_DENIED', '管理员查看其他用户 Codex 会话为只读')
                if mutation and suffix == '/projects' and not owner['permissions']['startProfile']:
                    fail(403, 'PERMISSION_DENIED', '所属用户组不允许运行助手或创建项目')
                if invoke and (not owner['permissions']['invokeModel'] or not owner['permissions']['startProfile']):
                    fail(403, 'PERMISSION_DENIED', '所属用户组不允许调用助手')
                if invoke:
                    from .runtime import PENDING
                    if await c.one('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [codex_owner, PENDING]):
                        fail(409, 'RUNTIME_BUSY', '运行环境正在更新，请等待任务完成')
                return {'owner_id': owner['id'], 'native_name': None, 'role': owner['role'],
                        'open_session_limit': owner['open_session_limit']}, actor, (actor['authorization_version'], owner['authorization_version'])
            profile = await owned_profile(c, actor, profile_id)
            owner = await owner_policy(c, profile['owner_id'])
            if owner['status'] != 'active':
                fail(403, 'ACCOUNT_DISABLED', '助手所属账户已停用')
            if invoke and (not owner['permissions']['invokeModel'] or
                           actor['role'] != 'admin' and not actor['permissions']['invokeModel']):
                fail(403, 'PERMISSION_DENIED', '所属用户组不允许调用模型')
            if not profile['native_name'] or profile['status'] in ('reserved', 'creating', 'deleting', 'deleted', 'failed_cleaned'):
                fail(409, 'CHAT_PROFILE_UNAVAILABLE', '助手尚未就绪，请先完成创建并启动')
            if profile['status'] != 'running':
                fail(409, 'CHAT_PROFILE_STOPPED', '请先在工作台启动助手，再读取会话或聊天')
            return profile, actor, (actor['authorization_version'], owner['authorization_version'])

    invoke = bool(request.method == 'POST' and (codex_owner and suffix == '/sessions' or
                  re.fullmatch(r'/sessions/[^/]+/runs', suffix) or re.fullmatch(r'/runs/[^/]+/approval', suffix)))
    profile, actor, versions = await authorize(invoke)

    async def call(data):
        policy, _, _ = await authorize(invoke)
        if codex_owner and data['action'] == 'send':
            data = dict(data, maxConcurrentSessions=5 if policy['role'] == 'admin' else policy['open_session_limit'])
        if codex_owner and request.query_params.get('store') == 'platform' and data['action'] in ('projects','list','messages'):
            from .chat_read_model import read
            async with db.transaction() as c:
                result = await read(c, codex_owner, data)
            _, _, current = await authorize()
            if current != versions:
                fail(403, 'AUTHORIZATION_REVOKED', '聊天期间授权已变更，请刷新页面')
            return client_ids(result)
        try:
            if codex_owner and data['action'] in ('create', 'send'):
                from .codex import view, model_options, model_ready
                status = view(await runtime.call({'op': 'codex', 'user_id': codex_owner, 'action': 'status'}), codex_owner)
                async with db.transaction() as c:
                    options = await model_options(c, codex_owner, status.get('modelAlias'))
                if not options['choices']:
                    fail(409, 'CODEX_MODEL_REQUIRED', '请先在设置的大模型管理中添加或启用模型，再为 Codex 选择并应用厂商')
                if not model_ready(status, options):
                    fail(409, 'CODEX_MODEL_REQUIRED', '请先在 Codex 运行环境选择并应用可用厂商')
                if data['action'] == 'send' and 'model' in data:
                    if not any(choice['providerId'] == options['selection']['providerId'] and choice['model'] == data['model']
                               for choice in options['choices']):
                        fail(409, 'MODEL_SELECTION_UNAVAILABLE', '模型不属于已接入厂商或已不可用，请重新选择')
                await authorize(invoke)
            value = await runtime.call({'op': 'codex_chat', 'user_id': codex_owner, 'chat': data} if codex_owner else
                                       {'op': 'web_chat', 'user_id': str(profile['owner_id']), 'profile': profile['native_name'], 'chat': data})
            if (value.get('user_id') != str(profile['owner_id']) or not codex_owner and value.get('profile') != profile['native_name']
                    or not isinstance(value.get('chat'), dict)):
                raise RuntimeError('INVALID_CHAT_RESPONSE')
            result = value['chat']
        except RuntimeError:
            fail(503, 'CHAT_UNAVAILABLE', '暂时无法连接助手，请检查运行状态或稍后重试')
        mirror = getattr(history_updates, 'mirror', None)
        if codex_owner and mirror and result.get('ok') is True:
            await mirror.observe(codex_owner, data, result)
        _, _, current = await authorize(invoke)
        if current != versions:
            fail(403, 'AUTHORIZATION_REVOKED', '聊天期间授权已变更，请刷新页面')
        if result.get('ok') is not True:
            code = result.get('code')
            status, message = ERRORS.get(code, (503, '暂时无法连接助手，请检查运行状态或稍后重试'))
            fail(status, code if code in ERRORS else 'CHAT_UNAVAILABLE', message)
        if codex_owner and history_updates:
            from .chat_history import TERMINAL
            if data['action'] in ('delete', 'archive', 'restore') or (
                    data['action'] in ('poll', 'stop', 'approve', 'send') and result.get('state') in TERMINAL):
                history_updates.notify(codex_owner)
        return client_ids(result)

    match = re.fullmatch(r'/sessions/([^/]+)/files', suffix)
    if codex_owner and match and request.method in ('GET', 'HEAD'):
        from .chat_files import response
        sid = uid(match[1])
        if actor['role'] == 'admin' and str(actor['id']) != codex_owner:
            async with db.transaction() as c:
                await audit(c, actor['id'], 'codex.chat.files.read', profile_id, {'sessionId': sid})
        return await response(request, sid, call)

    if codex_owner and suffix == '/projects':
        if request.method == 'GET':
            result = await call({'action': 'projects', 'offset': page(request.query_params.get('offset', '0'))})
            if actor['role'] == 'admin' and str(actor['id']) != codex_owner:
                async with db.transaction() as c:
                    await audit(c, actor['id'], 'codex.projects.read', profile_id)
            return result
        if request.method == 'POST':
            fields(body, ['projectId', 'name'])
            from deployment.codex.chat_contract import project_name
            try:
                name = project_name(body.get('name'))
            except ValueError:
                fail(400, 'CHAT_INVALID_REQUEST', '项目名称须为 1—64 个字符，不能包含控制字符或首尾空格')
            result = await call({'action': 'create_project', 'projectId': uid(body.get('projectId')), 'name': name})
            async with db.transaction() as c:
                await audit(c, actor['id'], 'codex.project.created', profile_id, {'projectId': body['projectId']})
            return result
    if suffix == '/sessions':
        if request.method == 'GET':
            data = {'action': 'list', 'offset': page(request.query_params.get('offset', '0'))}
            if codex_owner and 'archived' in request.query_params:
                archived = request.query_params['archived']
                if archived not in ('true', 'false'):
                    fail(400, 'CHAT_INVALID_REQUEST', '归档筛选无效')
                data['archived'] = archived == 'true'
            result = await call(data)
            if actor['role'] == 'admin' and actor['id'] != profile['owner_id']:
                async with db.transaction() as c:
                    await audit(c, actor['id'], 'chat.sessions.read', profile_id)
            return result
        if request.method == 'POST':
            fields(body, ['sessionId', 'projectPath', 'projectId'] if codex_owner else ['sessionId'])
            data = {'action': 'create', 'sessionId': uid(body.get('sessionId'))}
            if 'projectId' in body:
                data['projectId'] = uid(body['projectId'])
            if 'projectPath' in body:
                from deployment.codex.chat_contract import project_path
                try:
                    data['projectPath'] = project_path(body['projectPath'])
                except ValueError:
                    fail(400, 'CHAT_INVALID_REQUEST', '请输入有效的相对项目目录，不能使用绝对路径、空目录或 ..')
            if 'projectId' in data and 'projectPath' in data:
                fail(400, 'CHAT_INVALID_REQUEST', '不能同时指定项目与旧版项目目录')
            return await call(data)
    match = re.fullmatch(r'/sessions/([^/]+)(?:/(archive|restore|rename|pin))?', suffix)
    if codex_owner and match and (request.method == 'DELETE' and match[2] is None or
                                  request.method == 'POST' and match[2] is not None):
        sid = uid(match[1])
        action = match[2] or 'delete'
        data = {'action': action, 'sessionId': sid}
        if action == 'rename':
            fields(body, ['title'])
            from deployment.codex.chat_contract import project_name
            try: data['title'] = project_name(body['title'])
            except (ValueError, KeyError): fail(400, 'CHAT_INVALID_REQUEST', '会话名称须为 1 至 64 个字符')
        elif action == 'pin':
            fields(body, ['pinned'])
            if type(body.get('pinned')) is not bool: fail(400, 'CHAT_INVALID_REQUEST', '置顶状态无效')
            data['pinned'] = body['pinned']
        else:
            fields(body, [])
        result = await call(data)
        async with db.transaction() as c:
            await audit(c, actor['id'], 'codex.chat.session.' + action, profile_id, {'sessionId': sid})
        return result
    match = re.fullmatch(r'/sessions/([^/]+)/(messages|runs)', suffix)
    if match:
        sid = session_id(match[1])
        if match[2] == 'messages' and request.method == 'GET':
            offset = request.query_params.get('offset', '0')
            if codex_owner and offset != '0':
                if not re.fullmatch(r'[A-Za-z0-9_=-]{1,4096}', offset):
                    fail(400, 'INVALID_PAGINATION', '分页位置无效')
            else:
                offset = page(offset)
            async def read_history(position=offset):
                result = await call({'action': 'messages', 'sessionId': sid, 'offset': position})
                if actor['role'] == 'admin' and actor['id'] != profile['owner_id']:
                    async with db.transaction() as c:
                        await audit(c, actor['id'], 'chat.messages.read', profile_id, {'sessionId': sid})
                return result
            if codex_owner and 'text/event-stream' in request.headers.get('accept', ''):
                from .chat_history import stream_history
                follow = request.query_params.get('follow', 'false')
                batch = request.query_params.get('batch', 'false')
                if batch not in ('true', 'false'):
                    fail(400, 'INVALID_PAGINATION', '历史批量读取选项无效')
                if follow not in ('true', 'false') or follow == 'true' and offset != 0:
                    fail(400, 'INVALID_PAGINATION', '持续接收仅支持最新一页')
                async def check_history_access():
                    _, _, current = await authorize()
                    if current != versions:
                        fail(403, 'AUTHORIZATION_REVOKED', '聊天期间授权已变更，请刷新页面')
                return stream_history(request, history_updates, codex_owner, read_history, check_history_access,
                                      follow=follow == 'true', read_next=read_history, offset=offset, batch=batch == 'true')
            return await read_history()
        if match[2] == 'runs' and request.method == 'POST':
            fields(body, ['requestId', 'message', 'effort', 'model'] if codex_owner else ['requestId', 'message'])
            text = body.get('message')
            if not isinstance(text, str) or not text.strip() or len(text) > 8000:
                fail(400, 'INVALID_MESSAGE', '消息须为 1—8000 个字符')
            key = uid(body.get('requestId'))
            data = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': text.strip()}
            if codex_owner and 'model' in body:
                from .models import model_id
                data['model'] = model_id(body['model'])
            if codex_owner and 'effort' in body:
                if body['effort'] not in ('low', 'medium', 'high', 'xhigh', 'max'):
                    fail(400, 'CHAT_INVALID_REQUEST', '思考等级无效')
                data['effort'] = body['effort']
            result = await call(data)
            async with db.transaction() as c:
                await audit(c, actor['id'], 'chat.send.accepted', profile_id, {'requestId': key})
            return result
    match = re.fullmatch(r'/runs/([^/]+)/(events|stop|approval)', suffix)
    if match:
        key = uid(match[1])
        if codex_owner and match[2] == 'approval' and request.method == 'POST':
            fields(body, ['approvalId', 'decision'])
            identity = uid(body.get('approvalId'))
            if body.get('decision') not in ('accept', 'decline'):
                fail(400, 'INVALID_APPROVAL_DECISION', '请允许或拒绝此操作')
            result = await call({'action': 'approve', 'requestId': key, 'approvalId': identity, 'decision': body['decision']})
            async with db.transaction() as c:
                await audit(c, actor['id'], 'codex.chat.approval', profile_id, {'requestId': key, 'approvalId': identity, 'decision': body['decision']})
            return result
        if match[2] == 'stop' and request.method == 'POST':
            fields(body, [])
            return await call({'action': 'stop', 'requestId': key})
        if match[2] == 'events' and request.method == 'GET':
            cursor = page(request.query_params.get('cursor', '0'))
            initial = await call({'action': 'poll', 'requestId': key, 'cursor': cursor})
            if codex_owner and actor['role'] == 'admin' and actor['id'] != profile['owner_id']:
                async with db.transaction() as c:
                    await audit(c, actor['id'], 'codex.chat.events.read', profile_id, {'requestId': key})
            async def events():
                value = initial
                deadline = time.monotonic() + 50
                try:
                    while True:
                        if await request.is_disconnected(): return
                        yield 'event: update\ndata: ' + json.dumps(value, ensure_ascii=False) + '\n\n'
                        if value['state'] in ('completed', 'failed', 'interrupted', 'reconciliation_required') and not value['hasMore']: return
                        if time.monotonic() >= deadline: return  # bounded stream; cursor resumes it
                        if not value['hasMore']: await asyncio.sleep(.8)
                        value = await call({'action': 'poll', 'requestId': key, 'cursor': value['cursor']})
                except DomainError as error:
                    yield 'event: error\ndata: ' + json.dumps({'code': error.code, 'message': error.message}) + '\n\n'
            return StreamingResponse(events(), media_type='text/event-stream', headers={'X-Accel-Buffering': 'no'})
    fail(404, 'NOT_FOUND', '聊天接口不存在')
