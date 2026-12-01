"""User initiated password rotation; all sessions are revoked after success."""
from .domain import fields, fail, password, digest, audit
from .security import verify_password, hash_password


async def change_password(db, actor, body):
    fields(body, ['currentPassword','newPassword'])
    current = body.get('currentPassword')
    new = password(body.get('newPassword'))
    if not isinstance(current,str) or len(current.encode())>256:
        fail(400,'INVALID_PASSWORD','当前密码格式不正确')
    if current == new:
        fail(400,'PASSWORD_UNCHANGED','新密码不能与当前密码相同')
    # Commit the limit independently, including attempts that fail validation.
    async with db.transaction() as c:
        bucket = digest('password-change:' + str(actor['id']))
        await c.query('DELETE FROM login_limits WHERE bucket=$1 AND reset_at<=now()',[bucket])
        attempt = await c.one("INSERT INTO login_limits(bucket,attempts,reset_at) VALUES($1,1,now()+interval '15 minutes') ON CONFLICT(bucket) DO UPDATE SET attempts=login_limits.attempts+1 RETURNING attempts",[bucket])
    if attempt['attempts']>8:
        fail(429,'PASSWORD_RATE_LIMIT','修改密码尝试过多，请 15 分钟后重试')
    if not await verify_password(current,actor['password_hash']):
        fail(400,'CURRENT_PASSWORD_INVALID','当前密码不正确')
    encoded = await hash_password(new)
    async with db.transaction(policy=True) as c:
        user = await c.one('SELECT * FROM users WHERE id=$1 FOR UPDATE',[actor['id']])
        if user['status']!='active' or user['password_hash']!=actor['password_hash'] or user['authorization_version']!=actor['authorization_version']:
            fail(401,'UNAUTHENTICATED','账户已变更，请重新登录')
        await c.query('UPDATE users SET password_hash=$2,authorization_version=authorization_version+1 WHERE id=$1',[actor['id'],encoded])
        await c.query('DELETE FROM sessions WHERE user_id=$1',[actor['id']])
        await c.query('DELETE FROM login_limits WHERE bucket=$1',[bucket])
        await audit(c,actor['id'],'account.password.changed',actor['id'])
    return {'ok':True,'reauthenticate':True}
