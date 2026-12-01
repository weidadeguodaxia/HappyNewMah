export class HttpError extends Error {
  constructor(status, code, message) { super(message); Object.assign(this, { status, code }); }
}
export const fail = (status, code, message) => { throw new HttpError(status, code, message); };
export const permissionKeys = ['createProfile', 'editProfile', 'startProfile', 'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory'];
export function onlyFields(body, allowed) {
  if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).some(key => !allowed.includes(key))) fail(400, 'INVALID_FIELDS', '请求包含无效字段');
}
export function name(value, field = '名称') {
  if (typeof value !== 'string' || value.trim().length < 1 || value.trim().length > 80 || /[\x00-\x1f]/.test(value)) fail(400, 'INVALID_NAME', `${field}须为 1—80 个字符`);
  return value.trim();
}
export function username(value) {
  if (typeof value !== 'string' || !/^[a-z0-9][a-z0-9_.-]{2,63}$/.test(value)) fail(400, 'INVALID_USERNAME', '账号须为 3—64 位小写字母、数字、点、下划线或短横线');
  return value;
}
export function password(value) {
  if (typeof value !== 'string' || value.length < 12 || Buffer.byteLength(value) > 256) fail(400, 'INVALID_PASSWORD', '密码至少 12 个字符，最多 256 字节');
  return value;
}
export function uuid(value) {
  if (typeof value !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) fail(400, 'INVALID_ID', '标识格式不正确');
  return value.toLowerCase();
}
export function enumValue(value, allowed) {
  if (!allowed.includes(value)) fail(400, 'INVALID_VALUE', '字段值不正确');
  return value;
}
export function permissions(value) {
  onlyFields(value, permissionKeys);
  if (permissionKeys.some(key => typeof value[key] !== 'boolean')) fail(400, 'INVALID_PERMISSIONS', '须明确提供全部七项功能权限');
  return Object.fromEntries(permissionKeys.map(key => [key, value[key]]));
}
export function profileLimit(value) {
  if (!Number.isInteger(value) || value < 0 || value > 10000) fail(400, 'INVALID_LIMIT', 'Profile 上限须为 0—10000 的整数');
  return value;
}
export const userView = u => ({ id: u.id, username: u.username, displayName: u.display_name, role: u.role, status: u.status, groupId: u.group_id });
export const profileView = p => ({ id: p.id, ownerId: p.owner_id, displayName: p.display_name, status: p.status, kind: p.kind, nativeName: p.native_name, workspaceRetained: p.workspace_retained, observedAt: p.observed_at, stateVerified: Boolean(p.native_name && p.observed_at && !p.last_error && ['running','stopped'].includes(p.status)), lastError: p.last_error, createdAt: p.created_at });
export const operationView = o => ({ id: o.id, ownerId: o.owner_id, profileId: o.profile_id, kind: o.kind, status: o.status, phase: o.phase, attempts: o.attempts, lastError: o.last_error, createdAt: o.created_at, updatedAt: o.updated_at });
export const groupView = g => ({ id: g.id, name: g.name, profileLimit: g.profile_limit, permissions: g.permissions, policyVersion: g.policy_version, isDefault: g.is_default, memberCount: Number(g.member_count || 0) });
export async function audit(client, actorId, action, targetId, details = {}) {
  await client.query('INSERT INTO audit_events(actor_id,action,target_id,details) VALUES($1,$2,$3,$4)', [actorId, action, targetId, details]);
}
// Reuse for future HTTP streams and workers; never accept a client-supplied path.
export async function ownedProfile(client, actor, id) {
  const { rows } = await client.query('SELECT * FROM profiles WHERE id=$1 AND ($2::boolean OR owner_id=$3)', [uuid(id), actor.role === 'admin', actor.id]);
  if (!rows.length) fail(404, 'NOT_FOUND', '未找到 Profile');
  return rows[0];
}
