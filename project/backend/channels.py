"""Feishu wizard drafts: real secure persistence, explicit native/connection boundary."""
import re
from datetime import datetime, timezone
from .credentials import ChannelCredentials
from .domain import fail, fields, uid, owned_profile, audit, compact, digest, DomainError, operation_view

APP_ID = re.compile(r'cli_[A-Za-z0-9]{8,64}')
OPEN_ID = re.compile(r'ou_[A-Za-z0-9_-]{3,125}')


async def authorized(c, actor, profile_id, *, mutable=False):
    from .runtime import owner_policy, permitted, PENDING
    profile = await owned_profile(c, actor, profile_id)
    permitted(actor, await owner_policy(c, profile['owner_id']), 'bind_feishu')
    if not profile['native_name'] or profile['status'] not in ('running','stopped'):
        fail(409, 'CHANNEL_PROFILE_NOT_READY', '请先完成该 Profile 的正式创建')
    if mutable and await c.one('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [profile['owner_id'], PENDING]):
        fail(409, 'RUNTIME_BUSY', '该用户有运行任务，请在完成后保存聊天工具配置')
    return profile


def binding_view(row):
    if not row or row['status'] == 'removed':
        return None
    return {'id': str(row['id']), 'provider': 'feishu', 'appId': row['app_id'],
            'secretConfigured': bool(row['secret_ciphertext']), 'allowedUsers': row['allowed_users'],
            'groupPolicy': row['group_policy'], 'nativeConfigured': row['applied_version'] is not None,
            'enabled': row['desired_enabled'], 'version': row['version'],
            'configurationStatus': 'saved', 'applicationStatus': 'applied' if row['applied_version'] == row['version'] else 'pending',
            'connectionStatus': 'verified' if row['applied_version'] == row['version'] and row['connection_verified_at'] else 'not_checked',
            'connectionVerifiedAt': row['connection_verified_at'],
            'updatedAt': row['updated_at']}


async def snapshot(c, profile):
    row = await c.one("SELECT * FROM channel_bindings WHERE profile_id=$1 AND provider='feishu'", [profile['id']])
    operation = await c.one("SELECT * FROM operations WHERE profile_id=$1 AND kind='apply_feishu' ORDER BY created_at DESC,id DESC LIMIT 1", [profile['id']])
    return {'operation': operation_view(operation) if operation else None, 'binding': binding_view(row), 'version': row['version'] if row else 0,
            'capabilities': {'credentialStorageReady': ChannelCredentials().ready, 'connectionMode': 'websocket',
                             'domain': 'feishu', 'applySupported': True, 'connectionTestSupported': False},
            'gatewayStatus': profile['status'], 'gatewayStateVerified': bool(profile['observed_at'] and not profile['last_error'])}


async def read(c, actor, profile_id):
    profile = await authorized(c, actor, profile_id)
    result = await snapshot(c, profile)
    if actor['id'] != profile['owner_id']:
        await audit(c, actor['id'], 'channel.feishu.read', profile['id'])
    return result


def version(value):
    if type(value) is not int or not 0 <= value <= 2147483646:
        fail(400, 'INVALID_BINDING_VERSION', '配置版本无效，请重新读取')
    return value


def validate(body):
    fields(body, ['expectedVersion','appId','secretAction','appSecret','allowedUsers','groupPolicy','enabled'])
    expected = version(body.get('expectedVersion'))
    app_id = body.get('appId')
    if not isinstance(app_id,str) or not APP_ID.fullmatch(app_id):
        fail(400, 'INVALID_FEISHU_APP_ID', 'App ID 须为 cli_ 开头的飞书应用标识')
    action = body.get('secretAction')
    if action not in ('keep','replace'):
        fail(400, 'INVALID_SECRET_ACTION', '请选择保留或替换 App Secret')
    if action == 'replace':
        secret = body.get('appSecret')
        if not isinstance(secret,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}',secret):
            fail(400, 'INVALID_FEISHU_SECRET', '请填写 16—256 位的有效 App Secret')
    elif 'appSecret' in body:
        fail(400, 'INVALID_SECRET_ACTION', '保留已有密钥时无需提交 App Secret')
    users = body.get('allowedUsers')
    if not isinstance(users,list) or len(users) > 50 or any(not isinstance(u,str) or not OPEN_ID.fullmatch(u) for u in users):
        fail(400, 'INVALID_FEISHU_ALLOWED_USERS', '请提供最多 50 个 ou_ 开头的飞书用户 Open ID')
    if len(set(users)) != len(users):
        fail(400, 'INVALID_FEISHU_ALLOWED_USERS', '允许用户列表不能包含重复项')
    group_policy = body.get('groupPolicy', 'allowlist')
    if group_policy not in ('open', 'allowlist', 'disabled'):
        fail(400, 'INVALID_FEISHU_GROUP_POLICY', '请选择有效的飞书群聊策略')
    if type(body.get('enabled')) is not bool:
        fail(400, 'INVALID_CHANNEL_ENABLED', '请明确渠道应用后是否启用')
    return {**body, 'expectedVersion':expected, 'allowedUsers':sorted(users), 'groupPolicy':group_policy}


async def mutate(c, actor, request, profile_id, body, action):
    profile = await authorized(c, actor, profile_id, mutable=True)
    store = ChannelCredentials()
    if action == 'save':
        body = validate(body)
        request_hash = store.fingerprint({'profileId':str(profile['id']), 'action':action, 'body':body})
    else:
        fields(body,['expectedVersion'])
        version(body.get('expectedVersion'))
        request_hash = digest(compact({'profileId':str(profile['id']), 'action':action, 'body':body}))
    key = uid(request.headers.get('idempotency-key'))
    previous = await c.one('SELECT * FROM channel_binding_requests WHERE actor_id=$1 AND idempotency_key=$2',[actor['id'],key])
    if previous:
        if previous['request_hash'] != request_hash or previous['action'] != action or previous['profile_id'] != profile['id']:
            fail(409,'IDEMPOTENCY_CONFLICT','同一幂等标识不能用于不同请求')
        return {**await snapshot(c,profile),'replayed':True,'savedVersion':previous['saved_version']}
    old = await c.one("SELECT * FROM channel_bindings WHERE profile_id=$1 AND provider='feishu' FOR UPDATE",[profile['id']])
    if body['expectedVersion'] != (old['version'] if old else 0):
        fail(409,'CHANNEL_VERSION_CONFLICT','飞书配置已更新，请重新读取后再保存')
    next_version = (old['version'] if old else 0) + 1
    if old and old['applied_version'] is not None and (action != 'save' or old['app_id'] != body.get('appId') or not body.get('enabled')):
        fail(409, 'FEISHU_NATIVE_BINDING_ACTIVE', '已应用的飞书应用暂不支持更换、停用或移除，请先联系管理员解绑原生渠道')
    if action == 'save':
        if body['secretAction'] == 'keep':
            if not old or old['status'] != 'saved' or old['app_id'] != body['appId']:
                fail(400,'FEISHU_SECRET_REQUIRED','首次绑定或更换 App ID 时须填写新的 App Secret')
            store.decrypt(old['secret_ciphertext'],profile['owner_id'],profile['id'])
            encrypted = old['secret_ciphertext']
        else:
            encrypted = store.encrypt(body['appSecret'],profile['owner_id'],profile['id'])
        # The policy lock serializes drafts with profile/account lifecycle writes.
        if await c.one("SELECT id FROM channel_bindings WHERE provider='feishu' AND app_id=$1 AND status='saved' AND profile_id<>$2",[body['appId'],profile['id']]):
            fail(409,'FEISHU_APP_IN_USE','该飞书应用已有有效绑定，请使用独立应用或先移除原待应用配置')
        await c.query('''INSERT INTO channel_bindings(profile_id,owner_id,provider,app_id,secret_ciphertext,allowed_users,desired_enabled,version,group_policy)
            VALUES($1,$2,'feishu',$3,$4,$5::jsonb,$6,$7,$8)
            ON CONFLICT(profile_id,provider) DO UPDATE SET app_id=$3,secret_ciphertext=$4,allowed_users=$5::jsonb,
            desired_enabled=$6,status='saved',version=$7,group_policy=$8,updated_at=now()''',
            [profile['id'],profile['owner_id'],body['appId'],encrypted,compact(body['allowedUsers']),body['enabled'],next_version,body['groupPolicy']])
    else:
        if not old or old['status'] == 'removed':
            fail(409,'CHANNEL_NOT_CONFIGURED','没有可移除的待应用配置')
        # Only a platform draft exists; do not claim to stop/remove a native channel.
        await c.query("UPDATE channel_bindings SET secret_ciphertext=NULL,allowed_users='[]',desired_enabled=false,status='removed',version=$2,updated_at=now() WHERE id=$1",[old['id'],next_version])
    await c.query('INSERT INTO channel_binding_requests(actor_id,idempotency_key,profile_id,request_hash,action,saved_version) VALUES($1,$2,$3,$4,$5,$6)',
                  [actor['id'],key,profile['id'],request_hash,action,next_version])
    await audit(c,actor['id'],'channel.feishu.'+action,profile['id'],{'version':next_version,'nativeApplied':False})
    return {**await snapshot(c,profile),'replayed':False,'savedVersion':next_version}


async def prerequisites(c,actor,profile_id):
    profile = await authorized(c,actor,profile_id)
    row = await c.one("SELECT * FROM channel_bindings WHERE profile_id=$1 AND provider='feishu' AND status='saved'",[profile['id']])
    usable = False
    if row:
        try:
            ChannelCredentials().decrypt(row['secret_ciphertext'],profile['owner_id'],profile['id'])
            usable = True
        except DomainError:
            pass
    runtime = await c.one('SELECT * FROM user_runtimes WHERE owner_id=$1',[profile['owner_id']])
    runtime_verified = bool(runtime and runtime['state']=='ready' and runtime['observed_at'] and not runtime['last_error']
                            and (datetime.now(timezone.utc)-runtime['observed_at']).total_seconds() <= 60)
    checks=[
        {'id':'saved','status':'passed' if row else 'required','message':'飞书配置已保存到平台' if row else '先完成向导并保存配置'},
        {'id':'credentials','status':'passed' if usable else 'required','message':'凭据可安全读取' if usable else '配置凭据存储并提供可读取的 App Secret'},
        {'id':'runtime','status':'passed' if runtime_verified else 'required','message':'用户运行环境最近已核对为就绪' if runtime_verified else '初始化、恢复或重新核对用户运行环境'},
        {'id':'native_adapter','status':'not_checked','message':'开始配置时核对 Hermes 飞书配置接口'},
        {'id':'network','status':'not_checked','message':'开始配置时核对飞书受控网络出口'},
        {'id':'external','status':'not_checked','message':'尚未校验飞书凭据、应用发布、权限、事件订阅及实际收发'},
    ]
    await audit(c,actor['id'],'channel.feishu.prerequisites',profile['id'],{'connectionAttempted':False})
    return {'connectionStatus':'blocked','connectionAttempted':False,'checks':checks,
            'network':runtime['capabilities'].get('network','unknown') if runtime else 'unknown'}


async def start_setup(c, actor, request, profile_id, body):
    from .runtime import PENDING, insert_operation, owner_policy, permitted
    fields(body, ['expectedVersion'])
    expected = version(body.get('expectedVersion'))
    profile = await authorized(c, actor, profile_id)
    owner = await owner_policy(c, profile['owner_id'])
    permitted(actor, owner, 'start_profile')
    key = uid(request.headers.get('idempotency-key'))
    request_hash = digest(compact({'kind': 'apply_feishu', 'profileId': str(profile['id']), 'version': expected}))
    old = await c.one('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor['id'], key])
    if old:
        if old['kind'] != 'apply_feishu' or old['request_hash'] != request_hash:
            fail(409, 'IDEMPOTENCY_CONFLICT', '同一幂等标识不能用于不同请求')
        return {'operation': operation_view(old), 'replayed': True}
    row = await c.one("SELECT * FROM channel_bindings WHERE profile_id=$1 AND status='saved'", [profile['id']])
    if not row or row['version'] != expected:
        fail(409, 'CHANNEL_VERSION_CONFLICT', '请重新读取并保存最新飞书配置')
    if not row['desired_enabled']:
        fail(409, 'FEISHU_DISABLED', '请先勾选应用到 Hermes 后启用渠道并保存')
    ChannelCredentials().decrypt(row['secret_ciphertext'], profile['owner_id'], profile['id'])
    if await c.one('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [profile['owner_id'], PENDING]):
        fail(409, 'RUNTIME_BUSY', '该用户已有运行任务，请稍后开始配置')
    job = await insert_operation(c, actor['id'], profile['owner_id'], profile['id'], key, request_hash, 'apply_feishu')
    await c.query('UPDATE operations SET input=$2 WHERE id=$1', [job['id'], {'bindingVersion': expected}])
    return {'operation': operation_view(job), 'replayed': False}
