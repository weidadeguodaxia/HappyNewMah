import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import UUID


class DomainError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


def fail(status, code, message):
    raise DomainError(status, code, message)


PERMISSIONS = ['createProfile', 'editProfile', 'startProfile', 'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory']


def fields(body, allowed):
    if not isinstance(body, dict) or set(body) - set(allowed):
        fail(400, 'INVALID_FIELDS', '请求包含无效字段')


def name(value, field='名称'):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or re.search(r'[\x00-\x1f]', value):
        fail(400, 'INVALID_NAME', f'{field}须为 1—80 个字符')
    return value.strip()


def username(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{2,63}', value):
        fail(400, 'INVALID_USERNAME', '账号须为 3—64 位小写字母、数字、点、下划线或短横线')
    return value


def password(value):
    if not isinstance(value, str) or len(value) < 12 or len(value.encode()) > 256:
        fail(400, 'INVALID_PASSWORD', '密码至少 12 个字符，最多 256 字节')
    return value


def uid(value):
    if not isinstance(value, (str, UUID)) or not re.fullmatch(r'[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}', str(value)):
        fail(400, 'INVALID_ID', '标识格式不正确')
    return str(value).lower()


def enum(value, allowed):
    if value not in allowed:
        fail(400, 'INVALID_VALUE', '字段值不正确')
    return value


def permissions(value):
    fields(value, PERMISSIONS)
    if any(type(value.get(k)) is not bool for k in PERMISSIONS):
        fail(400, 'INVALID_PERMISSIONS', '须明确提供全部七项功能权限')
    return {k: value[k] for k in PERMISSIONS}


def profile_limit(value):
    if type(value) is not int or not 0 <= value <= 10000:
        fail(400, 'INVALID_LIMIT', 'Profile 上限须为 0—10000 的整数')
    return value


def open_session_limit(value):
    if type(value) is not int or not 1 <= value <= 5:
        fail(400, 'INVALID_LIMIT', '同时工作的会话上限须为 1—5')
    return value


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def user_view(u):
    return dict(id=str(u['id']), username=u['username'], displayName=u['display_name'], role=u['role'], status=u['status'], groupId=str(u['group_id']))


def profile_view(p):
    return dict(id=str(p['id']), ownerId=str(p['owner_id']), displayName=p['display_name'], status=p['status'],
                kind=p['kind'], avatarIcon=p.get('avatar_icon'), nativeName=p['native_name'], workspaceRetained=p['workspace_retained'],
                observedAt=p['observed_at'], lastError=p['last_error'], createdAt=p['created_at'],
                stateVerified=bool(p['native_name'] and p['observed_at'] and not p['last_error'] and p['status'] in ('running', 'stopped')))


def operation_view(o):
    return dict(id=str(o['id']), ownerId=str(o['owner_id']), profileId=str(o['profile_id']) if o['profile_id'] else None,
                kind=o['kind'], status=o['status'], phase=o['phase'], attempts=o['attempts'], lastError=o['last_error'], createdAt=o['created_at'], updatedAt=o['updated_at'])


def group_view(g):
    return dict(id=str(g['id']), name=g['name'], profileLimit=g['profile_limit'], openSessionLimit=g['open_session_limit'], permissions=g['permissions'],
                policyVersion=g['policy_version'], isDefault=g['is_default'], memberCount=int(g.get('member_count', 0)))


def runtime_view(r):
    return dict(ownerId=str(r['owner_id']), state=r['state'], dataRetained=r['data_retained'], capabilities=r['capabilities'],
                observedAt=r['observed_at'], lastError=r['last_error'], stale=not r['observed_at'] or (datetime.now(timezone.utc) - r['observed_at']).total_seconds() > 60)


async def audit(c, actor, action, target, details=None):
    await c.query('INSERT INTO audit_events(actor_id,action,target_id,details) VALUES($1,$2,$3,$4)',
                  [actor, action, str(target) if target else None, details or {}])


async def owned_profile(c, actor, profile_id):
    row = await c.one('SELECT * FROM profiles WHERE id=$1 AND ($2::boolean OR owner_id=$3)', [uid(profile_id), actor['role'] == 'admin', actor['id']])
    if not row:
        fail(404, 'NOT_FOUND', '未找到 Profile')
    return row


def admin(actor):
    if actor['role'] != 'admin':
        fail(403, 'FORBIDDEN', '需要管理员权限')
