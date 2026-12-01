import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { transaction, lockPlatform } from './db.mjs';
import { digest, randomToken, hashPassword, verifyPassword, equalToken } from './security.mjs';
import { fail, onlyFields, name, username, password, uuid, enumValue, permissions, profileLimit, userView, groupView, profileView, operationView, audit, ownedProfile } from './domain.mjs';

import { runtimeRead, enqueueRuntime, enqueueAccountStop } from './runtime.mjs';

const cookieName = 'hm_session';
const staticFiles = new Map([
  ['/', ['index.html', 'text/html; charset=utf-8']],
  ['/index.html', ['index.html', 'text/html; charset=utf-8']],
  ['/app.js', ['app.js', 'text/javascript; charset=utf-8']],
  ['/styles.css', ['styles.css', 'text/css; charset=utf-8']],
]);
const dummyPassword = hashPassword(randomToken());
function sessionToken(request) {
  return (request.headers.cookie || '').split(';').map(p => p.trim()).find(p => p.startsWith(`${cookieName}=`))?.slice(cookieName.length + 1) || '';
}
function sessionCookie(value, secure, clear = false) {
  return `${cookieName}=${value}; HttpOnly; SameSite=Strict; Path=/; Max-Age=${clear ? 0 : 43200}${secure ? '; Secure' : ''}`;
}
async function jsonBody(request) {
  if (!/^application\/json(?:\s*;|$)/i.test(request.headers['content-type'] || '')) fail(415, 'JSON_REQUIRED', '请使用 JSON 请求');
  let size = 0;
  const chunks = [];
  for await (const chunk of request) {
    size += chunk.length;
    if (size > 16384) fail(413, 'BODY_TOO_LARGE', '请求内容过大');
    chunks.push(chunk);
  }
  try {
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error();
    return body;
  } catch { fail(400, 'INVALID_JSON', 'JSON 格式不正确'); }
}
async function authenticate(client, request) {
  const token = sessionToken(request);
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) fail(401, 'UNAUTHENTICATED', '请先登录');
  const { rows } = await client.query(`SELECT u.*,s.csrf_token,g.profile_limit,g.permissions,g.policy_version
    FROM sessions s JOIN users u ON u.id=s.user_id JOIN user_groups g ON g.id=u.group_id
    WHERE s.token_hash=$1 AND s.expires_at>now() AND u.status='active'`, [digest(token)]);
  if (!rows.length) fail(401, 'UNAUTHENTICATED', '登录已失效，请重新登录');
  return rows[0];
}
function sessionView(actor) {
  return { user: userView(actor), csrfToken: actor.csrf_token, policy: { profileLimit: actor.profile_limit, permissions: actor.permissions } };
}
function requireAdmin(actor) { if (actor.role !== 'admin') fail(403, 'FORBIDDEN', '需要管理员权限'); }
function checkCsrf(request, actor) {
  if (!equalToken(request.headers['x-csrf-token'], actor.csrf_token)) fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试');
}
async function consumeLoginAttempt(pool, request, loginName) {
  // Persist across service restarts; do not trust forwarded client IP headers.
  const buckets = [
    [digest(`ip:${request.socket.remoteAddress}`), 60],
    [digest(`user:${loginName}`), 12],
  ];
  const allowed = await transaction(pool, async client => {
    await client.query('DELETE FROM login_limits WHERE reset_at<=now()');
    let accepted = true;
    for (const [bucket, limit] of buckets) {
      const { rows } = await client.query(`INSERT INTO login_limits(bucket,attempts,reset_at) VALUES($1,1,now()+interval '15 minutes')
        ON CONFLICT(bucket) DO UPDATE SET attempts=login_limits.attempts+1 RETURNING attempts`, [bucket]);
      accepted &&= rows[0].attempts <= limit;
    }
    return accepted;
  });
  if (!allowed) fail(429, 'LOGIN_RATE_LIMIT', '登录尝试过多，请 15 分钟后重试');
}
async function login(pool, request, body) {
  onlyFields(body, ['username', 'password']);
  const loginName = username(body.username);
  if (typeof body.password !== 'string' || Buffer.byteLength(body.password) > 256) fail(400, 'INVALID_PASSWORD', '密码格式不正确');
  await consumeLoginAttempt(pool, request, loginName);
  const { rows } = await pool.query('SELECT id,password_hash FROM users WHERE username=$1', [loginName]);
  const candidate = rows[0];
  const valid = await verifyPassword(body.password, candidate?.password_hash || await dummyPassword);
  if (!valid || !candidate) fail(401, 'INVALID_LOGIN', '账号或密码不正确');
  return transaction(pool, async client => {
    await lockPlatform(client);
    const { rows: users } = await client.query(`SELECT u.*,g.profile_limit,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1`, [candidate.id]);
    const actor = users[0];
    if (actor.status !== 'active' || actor.password_hash !== candidate.password_hash) fail(401, 'INVALID_LOGIN', '账号或密码不正确');
    const token = randomToken();
    actor.csrf_token = randomToken();
    await client.query('DELETE FROM sessions WHERE expires_at<=now()');
    await client.query('INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval \'12 hours\')', [digest(token), actor.id, actor.csrf_token]);
    await audit(client, actor.id, 'session.login', actor.id);
    return { token, data: sessionView(actor) };
  });
}

async function readRoute(client, actor, path, runtimeEnabled) {
  if (path === '/api/session') return { ...sessionView(actor), runtimeEnabled };
  const runtimeResult = await runtimeRead(client, actor, path);
  if (runtimeResult) return runtimeResult;
  if (path === '/api/profiles') {
    const { rows } = await client.query("SELECT * FROM profiles WHERE ($1::boolean OR owner_id=$2) AND status NOT IN ('deleted','failed_cleaned') ORDER BY created_at,id", [actor.role === 'admin', actor.id]);
    return { profiles: rows.map(profileView), runtimeEnabled };
  }
  const profileMatch = path.match(/^\/api\/profiles\/([^/]+)$/);
  if (profileMatch) return { profile: profileView(await ownedProfile(client, actor, profileMatch[1])) };
  if (path.startsWith('/api/admin/')) requireAdmin(actor);
  if (path === '/api/admin/users') {
    const { rows } = await client.query('SELECT * FROM users ORDER BY created_at,id');
    return { users: rows.map(userView) };
  }
  if (path === '/api/admin/groups') {
    const { rows } = await client.query('SELECT g.*, (SELECT count(*) FROM users u WHERE u.group_id=g.id) AS member_count FROM user_groups g ORDER BY g.created_at,g.id');
    return { groups: rows.map(groupView) };
  }
  if (path === '/api/admin/audit') {
    const { rows } = await client.query('SELECT * FROM audit_events ORDER BY id DESC LIMIT 200');
    return { events: rows.map(e => ({ id: e.id, actorId: e.actor_id, action: e.action, targetId: e.target_id, details: e.details, createdAt: e.created_at })) };
  }
  fail(404, 'NOT_FOUND', '接口不存在');
}

async function reserveProfile(client, actor, request, body) {
  onlyFields(body, ['displayName', 'ownerId']);
  const displayName = name(body.displayName);
  const ownerId = body.ownerId === undefined ? actor.id : uuid(body.ownerId);
  if (ownerId !== actor.id && actor.role !== 'admin') fail(403, 'FORBIDDEN', '只能为自己创建 Profile');
  const key = uuid(request.headers['idempotency-key']);
  const requestHash = digest(JSON.stringify({ displayName, ownerId }));
  const { rows: owners } = await client.query(`SELECT u.*,g.profile_limit,g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1 FOR UPDATE OF u`, [ownerId]);
  const owner = owners[0];
  if (!owner) fail(404, 'NOT_FOUND', '用户不存在');
  if (owner.status !== 'active') fail(403, 'ACCOUNT_DISABLED', '所属账户已停用');
  if (!owner.permissions.createProfile) fail(403, 'PERMISSION_DENIED', '所属用户组不允许创建 Profile');
  const { rows: previous } = await client.query('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor.id, key]);
  if (previous.length) {
    const operation = previous[0];
    if (operation.request_hash !== requestHash || operation.kind !== 'reserve_profile') fail(409, 'IDEMPOTENCY_CONFLICT', '同一幂等标识不能用于不同请求');
    const { rows } = await client.query('SELECT * FROM profiles WHERE id=$1', [operation.profile_id]);
    return { profile: profileView(rows[0]), operation: operationView(operation), replayed: true };
  }
  const { rows: counts } = await client.query("SELECT count(*)::integer AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [ownerId]);
  if (counts[0].count >= owner.profile_limit) fail(409, 'PROFILE_LIMIT', '已达到所属组的子 Profile 上限（不含 default）');
  const { rows: profiles } = await client.query(`INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,$2,$3,$4) RETURNING *`, [ownerId, displayName, owner.memory_mode, owner.memory_version]);
  const profile = profiles[0];
  const { rows: operations } = await client.query(`INSERT INTO operations(actor_id,owner_id,profile_id,idempotency_key,request_hash,kind,status) VALUES($1,$2,$3,$4,$5,'reserve_profile','awaiting_runtime') RETURNING *`, [actor.id, ownerId, profile.id, key, requestHash]);
  await audit(client, actor.id, 'profile.reserve', profile.id, { ownerId });
  return { profile: profileView(profile), operation: operationView(operations[0]), replayed: false };
}

async function mutateRoute(client, actor, request, path, body, runtimeEnabled) {
  if (path === '/api/logout' && request.method === 'POST') {
    onlyFields(body, []);
    await client.query('DELETE FROM sessions WHERE token_hash=$1', [digest(sessionToken(request))]);
    await audit(client, actor.id, 'session.logout', actor.id);
    return { ok: true };
  }
  if (path === '/api/profiles' && request.method === 'POST') return reserveProfile(client, actor, request, body);
  if (/^\/api\/(runtime\/|profiles\/[^/]+\/(create|start|stop|delete)$)/.test(path)) {
    if (!runtimeEnabled) fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用');
    const result = await enqueueRuntime(client, actor, request, path, body);
    if (result) return result;
  }
  // A reservation has no runtime files or process. Cancelling it is the only safe
  // release in P1; cleanup of real profiles remains the responsibility of P2.
  const cancel = path.match(/^\/api\/profiles\/([^/]+)\/reservation$/);
  if (cancel && request.method === 'DELETE') {
    onlyFields(body, []);
    const profile = await ownedProfile(client, actor, cancel[1]);
    if (actor.role !== 'admin' && !actor.permissions.deleteProfile) fail(403, 'PERMISSION_DENIED', '用户组不允许删除 Profile');
    if (profile.status === 'failed_cleaned') return { profile: profileView(profile) };
    if (profile.status !== 'reserved') fail(409, 'INVALID_STATE', '只有尚未执行的预留可以取消');
    const { rows } = await client.query("UPDATE profiles SET status='failed_cleaned' WHERE id=$1 RETURNING *", [profile.id]);
    await client.query("UPDATE operations SET status='cancelled' WHERE profile_id=$1 AND status='awaiting_runtime'", [profile.id]);
    await audit(client, actor.id, 'profile.cancel_reservation', profile.id);
    return { profile: profileView(rows[0]) };
  }
  if (path.startsWith('/api/admin/')) requireAdmin(actor);
  if (path === '/api/admin/users' && request.method === 'POST') {
    onlyFields(body, ['username', 'displayName', 'password', 'role', 'groupId']);
    const loginName = username(body.username), displayName = name(body.displayName);
    const role = enumValue(body.role ?? 'user', ['admin', 'user']);
    const groupId = body.groupId === undefined ? (await client.query('SELECT id FROM user_groups WHERE is_default')).rows[0].id : uuid(body.groupId);
    const passwordHash = await hashPassword(password(body.password));
    const { rows } = await client.query('INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$2,$3,$4,$5) RETURNING *', [loginName, displayName, passwordHash, role, groupId]);
    await audit(client, actor.id, 'user.create', rows[0].id, { role, groupId });
    return { user: userView(rows[0]) };
  }
  const userMatch = path.match(/^\/api\/admin\/users\/([^/]+)$/);
  if (userMatch && request.method === 'PATCH') {
    onlyFields(body, ['displayName', 'password', 'role', 'groupId', 'status']);
    const { rows } = await client.query('SELECT * FROM users WHERE id=$1 FOR UPDATE', [uuid(userMatch[1])]);
    if (!rows.length) fail(404, 'NOT_FOUND', '用户不存在');
    const before = rows[0];
    const next = {
      displayName: body.displayName === undefined ? before.display_name : name(body.displayName),
      role: body.role === undefined ? before.role : enumValue(body.role, ['admin', 'user']),
      status: body.status === undefined ? before.status : enumValue(body.status, ['active', 'disabled']),
      groupId: body.groupId === undefined ? before.group_id : uuid(body.groupId),
      passwordHash: body.password === undefined ? before.password_hash : await hashPassword(password(body.password)),
    };
    if (before.role === 'admin' && before.status === 'active' && (next.role !== 'admin' || next.status !== 'active')) {
      const { rows: admins } = await client.query("SELECT count(*)::integer AS count FROM users WHERE role='admin' AND status='active'");
      if (admins[0].count <= 1) fail(409, 'LAST_ADMIN', '必须保留至少一个启用的管理员');
    }
    const { rows: updated } = await client.query('UPDATE users SET display_name=$2,role=$3,status=$4,group_id=$5,password_hash=$6,authorization_version=authorization_version+$7 WHERE id=$1 RETURNING *', [before.id, next.displayName, next.role, next.status, next.groupId, next.passwordHash, next.status !== before.status || next.role !== before.role || body.password !== undefined ? 1 : 0]);
    if (next.status === 'disabled' || next.role !== before.role || body.password !== undefined) await client.query('DELETE FROM sessions WHERE user_id=$1', [before.id]);
    await audit(client, actor.id, 'user.update', before.id, { before: userView(before), after: userView(updated[0]), passwordChanged: body.password !== undefined });
    const stopOperation = next.status === 'disabled' ? await enqueueAccountStop(client, actor.id, before.id) : null;
    return { user: userView(updated[0]), stopOperation };
  }
  if (path === '/api/admin/groups' && request.method === 'POST') {
    onlyFields(body, ['name', 'profileLimit', 'permissions']);
    const { rows } = await client.query('INSERT INTO user_groups(name,profile_limit,permissions) VALUES($1,$2,$3) RETURNING *', [name(body.name), profileLimit(body.profileLimit), permissions(body.permissions)]);
    await audit(client, actor.id, 'group.create', rows[0].id, { policy: groupView(rows[0]) });
    return { group: groupView(rows[0]) };
  }
  const groupMatch = path.match(/^\/api\/admin\/groups\/([^/]+)$/);
  if (groupMatch && ['PATCH', 'DELETE'].includes(request.method)) {
    const { rows } = await client.query('SELECT * FROM user_groups WHERE id=$1 FOR UPDATE', [uuid(groupMatch[1])]);
    if (!rows.length) fail(404, 'NOT_FOUND', '用户组不存在');
    const before = rows[0];
    if (request.method === 'DELETE') {
      onlyFields(body, []);
      const { rows: members } = await client.query('SELECT count(*)::integer AS count FROM users WHERE group_id=$1', [before.id]);
      if (before.is_default || members[0].count > 0) fail(409, 'GROUP_IN_USE', '默认组或仍有成员的组不能删除');
      await client.query('DELETE FROM user_groups WHERE id=$1', [before.id]);
      await audit(client, actor.id, 'group.delete', before.id, { policy: groupView(before) });
      return { ok: true };
    }
    onlyFields(body, ['name', 'profileLimit', 'permissions']);
    const { rows: updated } = await client.query('UPDATE user_groups SET name=$2,profile_limit=$3,permissions=$4,policy_version=policy_version+1 WHERE id=$1 RETURNING *', [before.id, body.name === undefined ? before.name : name(body.name), body.profileLimit === undefined ? before.profile_limit : profileLimit(body.profileLimit), body.permissions === undefined ? before.permissions : permissions(body.permissions)]);
    await audit(client, actor.id, 'group.update', before.id, { before: groupView(before), after: groupView(updated[0]) });
    return { group: groupView(updated[0]) };
  }
  fail(404, 'NOT_FOUND', '接口不存在');
}

export function createApp({ pool, origin = 'http://127.0.0.1:4174', secureCookies = false, runtimeEnabled = false }) {
  const canonicalOrigin = new URL(origin).origin;
  const server = createServer(async (request, response) => {
    const headers = {
      'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
      'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    };
    const send = (status, body, extra = {}) => { response.writeHead(status, { ...headers, 'Content-Type': 'application/json; charset=utf-8', ...extra }); response.end(JSON.stringify(body)); };
    try {
      const path = new URL(request.url, canonicalOrigin).pathname;
      if (!path.startsWith('/api/')) {
        if (!['GET', 'HEAD'].includes(request.method)) fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持');
        const entry = staticFiles.get(path);
        if (!entry) fail(404, 'NOT_FOUND', '页面不存在');
        const data = await readFile(new URL(`../web/${entry[0]}`, import.meta.url));
        response.writeHead(200, { ...headers, 'Content-Type': entry[1] });
        response.end(request.method === 'HEAD' ? undefined : data);
        return;
      }
      const mutation = !['GET', 'HEAD'].includes(request.method);
      if (mutation && ((request.headers.origin && request.headers.origin !== canonicalOrigin) || request.headers['sec-fetch-site'] === 'cross-site')) fail(403, 'ORIGIN_INVALID', '请求来源不受信任');
      if (path === '/api/health' && request.method === 'GET') {
        await pool.query('SELECT 1');
        send(200, { ok: true, stage: runtimeEnabled ? 'P2-runtime' : 'P1-foundation', runtimeEnabled });
        return;
      }
      if (path === '/api/login' && request.method === 'POST') {
        // Browsers send Origin on this request. Require it to prevent login CSRF.
        if (request.headers.origin !== canonicalOrigin) fail(403, 'ORIGIN_INVALID', '登录需要同源请求');
        const result = await login(pool, request, await jsonBody(request));
        send(200, result.data, { 'Set-Cookie': sessionCookie(result.token, secureCookies) });
        return;
      }
      let result;
      if (request.method === 'GET') {
        result = await transaction(pool, async client => readRoute(client, await authenticate(client, request), path, runtimeEnabled));
      } else if (['POST', 'PATCH', 'DELETE'].includes(request.method)) {
        const body = request.method === 'DELETE' && !request.headers['content-length'] && !request.headers['transfer-encoding'] ? {} : await jsonBody(request);
        result = await transaction(pool, async client => {
          await lockPlatform(client);
          const actor = await authenticate(client, request);
          checkCsrf(request, actor);
          return mutateRoute(client, actor, request, path, body, runtimeEnabled);
        });
      } else fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持');
      send(200, result, path === '/api/logout' ? { 'Set-Cookie': sessionCookie('', secureCookies, true) } : {});
    } catch (error) {
      if (error.status) send(error.status, { error: { code: error.code, message: error.message } });
      else if (error.code === '23505') send(409, { error: { code: 'CONFLICT', message: '账号、名称或幂等标识已存在' } });
      else if (error.code === '23503') send(409, { error: { code: 'REFERENCE_CONFLICT', message: '关联资源不存在或仍被使用' } });
      else if (['40001', '40P01', '55P03', '57014'].includes(error.code)) send(503, { error: { code: 'RETRY_REQUIRED', message: '服务繁忙，请使用相同幂等标识重试' } });
      else {
        console.error('Request failed', /^[A-Z0-9_]{1,30}$/.test(error.code || '') ? error.code : 'INTERNAL_ERROR');
        send(500, { error: { code: 'INTERNAL_ERROR', message: '服务暂时不可用' } });
      }
    }
  });
  server.requestTimeout = 15000;
  server.headersTimeout = 10000;
  return server;
}
