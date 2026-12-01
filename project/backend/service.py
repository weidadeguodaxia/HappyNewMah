"""Account, policy and reservation endpoints; writes share the existing policy lock."""
import re
from .domain import (fail, fields, name, username, password, uid, enum, permissions, profile_limit, open_session_limit,
                     user_view, profile_view, group_view, operation_view, runtime_view, audit, owned_profile, admin, compact, digest)
from .security import token, hash_password, verify_password, equal_token


async def authenticate(c, request):
    value = request.cookies.get('hm_session', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', value):
        fail(401, 'UNAUTHENTICATED', '请先登录')
    actor = await c.one('''SELECT u.*,s.csrf_token,g.profile_limit,g.open_session_limit,g.permissions,g.policy_version
        FROM sessions s JOIN users u ON u.id=s.user_id JOIN user_groups g ON g.id=u.group_id
        WHERE s.token_hash=$1 AND s.expires_at>now() AND u.status='active' ''', [digest(value)])
    if not actor:
        fail(401, 'UNAUTHENTICATED', '登录已失效，请重新登录')
    if hasattr(request, 'state'):
        request.state.change_actor = {'id': str(actor['id']), 'role': actor['role']}
    return actor


def session_view(actor, enabled):
    return {'user': user_view(actor), 'csrfToken': actor['csrf_token'], 'policy': {'profileLimit': actor['profile_limit'], 'openSessionLimit': 5 if actor['role'] == 'admin' else actor['open_session_limit'], 'permissions': actor['permissions']}, 'runtimeEnabled': enabled, 'feishuWizardEnabled': False, 'modelManagementEnabled': True}


async def login(db, request, body, dummy_hash, enabled):
    fields(body, ['username', 'password'])
    login_name = username(body.get('username'))
    secret = body.get('password')
    if not isinstance(secret, str) or len(secret.encode()) > 256:
        fail(400, 'INVALID_PASSWORD', '密码格式不正确')
    allowed = True
    async with db.transaction() as c:
        await c.query('DELETE FROM login_limits WHERE reset_at<=now()')
        # Match Node's representation of IPv4 sockets, preserving existing limits.
        address = request.client.host if request.client else 'unknown'
        if re.fullmatch(r'[0-9.]+', address):
            address = '::ffff:' + address
        for bucket, limit in [(digest(f'ip:{address}'), 60), (digest(f'user:{login_name}'), 12)]:
            row = await c.one('''INSERT INTO login_limits(bucket,attempts,reset_at) VALUES($1,1,now()+interval '15 minutes')
                ON CONFLICT(bucket) DO UPDATE SET attempts=login_limits.attempts+1 RETURNING attempts''', [bucket])
            allowed = allowed and row['attempts'] <= limit
    if not allowed:
        fail(429, 'LOGIN_RATE_LIMIT', '登录尝试过多，请 15 分钟后重试')
    candidate = await db.one('SELECT id,password_hash FROM users WHERE username=$1', [login_name])
    valid = await verify_password(secret, candidate['password_hash'] if candidate else dummy_hash)
    if not candidate or not valid:
        fail(401, 'INVALID_LOGIN', '账号或密码不正确')
    async with db.transaction(policy=True) as c:
        actor = await c.one('SELECT u.*,g.profile_limit,g.open_session_limit,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [candidate['id']])
        if actor['status'] != 'active' or actor['password_hash'] != candidate['password_hash']:
            fail(401, 'INVALID_LOGIN', '账号或密码不正确')
        value, csrf = token(), token()
        await c.query('DELETE FROM sessions WHERE expires_at<=now()')
        await c.query("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval '12 hours')", [digest(value), actor['id'], csrf])
        actor['csrf_token'] = csrf
        await audit(c, actor['id'], 'session.login', actor['id'])
        return value, session_view(actor, enabled)


async def read_route(c, actor, path, enabled):
    channel = re.fullmatch(r'/api/profiles/([^/]+)/channels/feishu',path)
    if channel:
        from .channels import read
        return await read(c,actor,channel[1])
    if path == '/api/session':
        return session_view(actor, enabled)
    if path == '/api/profiles':
        rows = await c.query("SELECT * FROM profiles WHERE ($1::boolean OR owner_id=$2) AND status NOT IN ('deleted','failed_cleaned') ORDER BY created_at,id", [actor['role'] == 'admin', actor['id']])
        return {'profiles': [profile_view(r) for r in rows], 'runtimeEnabled': enabled}
    match = re.fullmatch(r'/api/profiles/([^/]+)', path)
    if match:
        return {'profile': profile_view(await owned_profile(c, actor, match[1]))}
    if path == '/api/runtimes':
        rows = await c.query('SELECT * FROM user_runtimes WHERE ($1::boolean OR owner_id=$2) ORDER BY created_at,owner_id', [actor['role'] == 'admin', actor['id']])
        return {'runtimes': [runtime_view(r) for r in rows]}
    if path == '/api/operations':
        from .runtime import KINDS
        rows = await c.query("SELECT * FROM operations WHERE kind=ANY($1::text[]) AND ($2::boolean OR owner_id=$3) ORDER BY (status IN ('queued','running','retry')) DESC,created_at DESC,id DESC LIMIT 100", [KINDS, actor['role'] == 'admin', actor['id']])
        return {'operations': [operation_view(r) for r in rows]}
    if path.startswith('/api/admin/'):
        admin(actor)
    if path == '/api/admin/users':
        return {'users': [user_view(r) for r in await c.query('SELECT * FROM users ORDER BY created_at,id')]}
    if path == '/api/admin/groups':
        return {'groups': [group_view(r) for r in await c.query('SELECT g.*,(SELECT count(*) FROM users u WHERE u.group_id=g.id) AS member_count FROM user_groups g ORDER BY g.created_at,g.id')]}
    if path == '/api/admin/audit':
        rows = await c.query('SELECT * FROM audit_events ORDER BY id DESC LIMIT 200')
        return {'events': [dict(id=str(r['id']), actorId=str(r['actor_id']) if r['actor_id'] else None, action=r['action'], targetId=r['target_id'], details=r['details'], createdAt=r['created_at']) for r in rows]}
    fail(404, 'NOT_FOUND', '接口不存在')


async def reserve(c, actor, request, body):
    fields(body, ['displayName', 'ownerId'])
    display_name = name(body.get('displayName'))
    owner_id = uid(body['ownerId']) if 'ownerId' in body else str(actor['id'])
    if owner_id != str(actor['id']) and actor['role'] != 'admin':
        fail(403, 'FORBIDDEN', '只能为自己创建 Profile')
    key = uid(request.headers.get('idempotency-key'))
    request_hash = digest(compact({'displayName': display_name, 'ownerId': owner_id}))
    owner = await c.one('SELECT u.*,g.profile_limit,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1 FOR UPDATE OF u', [owner_id])
    if not owner:
        fail(404, 'NOT_FOUND', '用户不存在')
    if owner['status'] != 'active':
        fail(403, 'ACCOUNT_DISABLED', '所属账户已停用')
    if not owner['permissions']['createProfile']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许创建 Profile')
    old = await c.one('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor['id'], key])
    if old:
        if old['request_hash'] != request_hash or old['kind'] != 'reserve_profile':
            fail(409, 'IDEMPOTENCY_CONFLICT', '同一幂等标识不能用于不同请求')
        return {'profile': profile_view(await c.one('SELECT * FROM profiles WHERE id=$1', [old['profile_id']])), 'operation': operation_view(old), 'replayed': True}
    count = await c.one("SELECT count(*) AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [owner_id])
    if count['count'] >= owner['profile_limit']:
        fail(409, 'PROFILE_LIMIT', '已达到所属组的子 Profile 上限（不含 default）')
    profile = await c.one('INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,$2,$3,$4) RETURNING *', [owner_id, display_name, owner['memory_mode'], owner['memory_version']])
    operation = await c.one("INSERT INTO operations(actor_id,owner_id,profile_id,idempotency_key,request_hash,kind,status) VALUES($1,$2,$3,$4,$5,'reserve_profile','awaiting_runtime') RETURNING *", [actor['id'], owner_id, profile['id'], key, request_hash])
    await audit(c, actor['id'], 'profile.reserve', profile['id'], {'ownerId': owner_id})
    return {'profile': profile_view(profile), 'operation': operation_view(operation), 'replayed': False}


async def mutate_route(c, actor, request, path, body, enabled):
    method = request.method
    channel = re.fullmatch(r'/api/profiles/([^/]+)/channels/feishu(?:/(prerequisites|apply))?',path)
    if channel:
        from .channels import mutate, prerequisites, start_setup
        if method == 'POST' and channel[2] == 'apply':
            if not enabled: fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            return await start_setup(c, actor, request, channel[1], body)
        if method == 'POST' and channel[2] == 'prerequisites':
            fields(body,[])
            return await prerequisites(c,actor,channel[1])
        if not channel[2] and method in ('POST','DELETE'):
            return await mutate(c,actor,request,channel[1],body,'save' if method=='POST' else 'remove')
    appearance = re.fullmatch(r'/api/profiles/([^/]+)/appearance', path)
    if appearance and method == 'PATCH':
        fields(body, ['avatarIcon'])
        icon = body.get('avatarIcon')
        if icon is not None and (not isinstance(icon, str) or icon not in ('bot','sparkles','compass','orbit','leaf','cat','rocket','gem')):
            fail(400, 'INVALID_AVATAR', '请选择有效的头像')
        profile = await owned_profile(c, actor, appearance[1])
        if actor['role'] != 'admin' and not actor['permissions']['editProfile']:
            fail(403, 'PERMISSION_DENIED', '用户组不允许编辑 Profile')
        if profile['status'] in ('deleted', 'failed_cleaned'):
            fail(409, 'INVALID_STATE', '此 Profile 已删除')
        profile = await c.one('UPDATE profiles SET avatar_icon=$2 WHERE id=$1 RETURNING *', [profile['id'], icon])
        await audit(c, actor['id'], 'profile.appearance.update', profile['id'], {'avatarIcon': icon})
        return {'profile': profile_view(profile)}
    demo = re.fullmatch(r'/api/profiles/([^/]+)/chat-demo', path)
    if demo and method == 'POST':
        fields(body, ['message'])
        profile = await owned_profile(c, actor, demo[1])
        if profile['owner_id'] != actor['id'] or profile['status'] in ('deleted', 'failed_cleaned'):
            fail(404, 'NOT_FOUND', '未找到 Profile')
        message = body.get('message')
        if not isinstance(message, str) or not message.strip() or len(message) > 2000:
            fail(400, 'INVALID_MESSAGE', '消息须为 1—2000 个字符')
        return {'reply': '这是一条模拟回复。正式接入后，助手将在这里回答你的问题，并在当前会话中继续上下文。', 'title': message.strip()[:24], 'simulated': True}
    if path == '/api/logout' and method == 'POST':
        fields(body, [])
        await c.query('DELETE FROM sessions WHERE token_hash=$1', [digest(request.cookies.get('hm_session', ''))])
        await audit(c, actor['id'], 'session.logout', actor['id'])
        return {'ok': True}
    if path == '/api/profiles' and method == 'POST':
        return await reserve(c, actor, request, body)
    if re.match(r'^/api/(runtime/|profiles/[^/]+/(create|start|stop|delete|configure)$)', path):
        if not enabled:
            fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
        from .runtime import enqueue
        result = await enqueue(c, actor, request, path, body)
        if result is not None:
            return result
    match = re.fullmatch(r'/api/profiles/([^/]+)/reservation', path)
    if match and method == 'DELETE':
        fields(body, [])
        profile = await owned_profile(c, actor, match[1])
        if actor['role'] != 'admin' and not actor['permissions']['deleteProfile']:
            fail(403, 'PERMISSION_DENIED', '用户组不允许删除 Profile')
        if profile['status'] == 'failed_cleaned':
            return {'profile': profile_view(profile)}
        if profile['status'] != 'reserved':
            fail(409, 'INVALID_STATE', '只有尚未执行的预留可以取消')
        profile = await c.one("UPDATE profiles SET status='failed_cleaned' WHERE id=$1 RETURNING *", [profile['id']])
        await c.query("UPDATE operations SET status='cancelled' WHERE profile_id=$1 AND status='awaiting_runtime'", [profile['id']])
        await audit(c, actor['id'], 'profile.cancel_reservation', profile['id'])
        return {'profile': profile_view(profile)}
    if path.startswith('/api/admin/'):
        admin(actor)
    if path == '/api/admin/users' and method == 'POST':
        fields(body, ['username', 'displayName', 'password', 'role', 'groupId'])
        login_name, display = username(body.get('username')), name(body.get('displayName'))
        role = enum(body.get('role', 'user'), ['admin', 'user'])
        group_id = uid(body['groupId']) if 'groupId' in body else (await c.one('SELECT id FROM user_groups WHERE is_default'))['id']
        encoded = await hash_password(password(body.get('password')))
        user = await c.one('INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$2,$3,$4,$5) RETURNING *', [login_name, display, encoded, role, group_id])
        from .autollm_provision import register
        await register(c, user['id'])
        await audit(c, actor['id'], 'user.create', user['id'], {'role': role, 'groupId': str(group_id)})
        return {'user': user_view(user)}
    match = re.fullmatch(r'/api/admin/users/([^/]+)', path)
    if match and method == 'PATCH':
        fields(body, ['displayName', 'password', 'role', 'groupId', 'status'])
        before = await c.one('SELECT * FROM users WHERE id=$1 FOR UPDATE', [uid(match[1])])
        if not before:
            fail(404, 'NOT_FOUND', '用户不存在')
        display = name(body['displayName']) if 'displayName' in body else before['display_name']
        role = enum(body['role'], ['admin', 'user']) if 'role' in body else before['role']
        status = enum(body['status'], ['active', 'disabled']) if 'status' in body else before['status']
        group_id = uid(body['groupId']) if 'groupId' in body else before['group_id']
        encoded = await hash_password(password(body['password'])) if 'password' in body else before['password_hash']
        if before['role'] == 'admin' and before['status'] == 'active' and (role != 'admin' or status != 'active'):
            count = await c.one("SELECT count(*) AS count FROM users WHERE role='admin' AND status='active'")
            if count['count'] <= 1:
                fail(409, 'LAST_ADMIN', '必须保留至少一个启用的管理员')
        changed = int(status != before['status'] or role != before['role'] or 'password' in body)
        user = await c.one('UPDATE users SET display_name=$2,role=$3,status=$4,group_id=$5,password_hash=$6,authorization_version=authorization_version+$7 WHERE id=$1 RETURNING *', [before['id'], display, role, status, group_id, encoded, changed])
        if status == 'disabled' or role != before['role'] or 'password' in body:
            await c.query('DELETE FROM sessions WHERE user_id=$1', [before['id']])
        await audit(c, actor['id'], 'user.update', before['id'], {'before': user_view(before), 'after': user_view(user), 'passwordChanged': 'password' in body})
        if display != before['display_name']:
            await c.query('UPDATE autollm_accounts SET name_sync_due_at=now() WHERE owner_id=$1', [before['id']])
        if status != before['status']:
            from .autollm_provision import account_status
            await account_status(c, before['id'], status == 'active')
        from .runtime import enqueue_stop
        stop = await enqueue_stop(c, actor['id'], before['id']) if status == 'disabled' else None
        return {'user': user_view(user), 'stopOperation': stop}
    if path == '/api/admin/groups' and method == 'POST':
        fields(body, ['name', 'profileLimit', 'openSessionLimit', 'permissions'])
        group = await c.one('INSERT INTO user_groups(name,profile_limit,open_session_limit,permissions) VALUES($1,$2,$3,$4) RETURNING *', [name(body.get('name')), profile_limit(body.get('profileLimit')), open_session_limit(body.get('openSessionLimit', 3)), permissions(body.get('permissions'))])
        await audit(c, actor['id'], 'group.create', group['id'], {'policy': group_view(group)})
        return {'group': group_view(group)}
    match = re.fullmatch(r'/api/admin/groups/([^/]+)', path)
    if match and method in ('PATCH', 'DELETE'):
        before = await c.one('SELECT * FROM user_groups WHERE id=$1 FOR UPDATE', [uid(match[1])])
        if not before:
            fail(404, 'NOT_FOUND', '用户组不存在')
        if method == 'DELETE':
            fields(body, [])
            count = await c.one('SELECT count(*) AS count FROM users WHERE group_id=$1', [before['id']])
            if before['is_default'] or count['count']:
                fail(409, 'GROUP_IN_USE', '默认组或仍有成员的组不能删除')
            await c.query('DELETE FROM user_groups WHERE id=$1', [before['id']])
            await audit(c, actor['id'], 'group.delete', before['id'], {'policy': group_view(before)})
            return {'ok': True}
        fields(body, ['name', 'profileLimit', 'openSessionLimit', 'permissions'])
        group = await c.one('UPDATE user_groups SET name=$2,profile_limit=$3,open_session_limit=$4,permissions=$5,policy_version=policy_version+1 WHERE id=$1 RETURNING *', [before['id'], name(body['name']) if 'name' in body else before['name'], profile_limit(body['profileLimit']) if 'profileLimit' in body else before['profile_limit'], open_session_limit(body['openSessionLimit']) if 'openSessionLimit' in body else before['open_session_limit'], permissions(body['permissions']) if 'permissions' in body else before['permissions']])
        await audit(c, actor['id'], 'group.update', before['id'], {'before': group_view(before), 'after': group_view(group)})
        return {'group': group_view(group)}
    fail(404, 'NOT_FOUND', '接口不存在')
