"""Owner-scoped managed models. Only disabled keys may be issued, never blindly replayed."""
import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

from . import codex
from .domain import DomainError, audit, compact, digest, fail
from .models import ModelCredentials, actor_live
from .runtime import owner_policy
from .runtime_client import RuntimeError as HostError

MODEL = '自动优选'
LABEL = '平台 AutoLLM'


def public_status(row):
    if not row:
        return 'unavailable'
    return row['state']


async def register(c, owner):
    await c.query('INSERT INTO autollm_accounts(owner_id) VALUES($1) ON CONFLICT DO NOTHING', [owner])


async def account_status(c, owner, enabled):
    await c.query("""UPDATE autollm_accounts SET desired_enabled=$2,synced_enabled=NULL,state='pending',next_attempt_at=now(),
        phase=CASE WHEN $2 AND phase IN ('initialize','configure','done') THEN 'initialize' ELSE phase END,
        operation_id=CASE WHEN $2 THEN NULL ELSE operation_id END,updated_at=now(),last_error=NULL WHERE owner_id=$1""", [owner, enabled])
    # Re-enabling requires upstream confirmation (also when disable/enable quickly alternate).
    await c.query("UPDATE model_providers SET enabled=false WHERE owner_id=$1 AND kind='autollm'", [owner])


async def retry(c, owner):
    row = await c.one("""UPDATE autollm_accounts SET state='pending',retry_review=true,operation_id=NULL,
        phase=CASE WHEN phase='configure' THEN 'initialize' ELSE phase END,
        last_error=NULL,next_attempt_at=now(),updated_at=now()
        WHERE owner_id=$1 AND state='failed' RETURNING state""", [owner])
    if not row:
        fail(409, 'AUTOLLM_NOT_RETRYABLE', '该用户没有等待重试的开通任务')
    return {'status': 'pending'}


async def managed_provider(c, owner):
    return await c.one("""SELECT p.* FROM autollm_accounts a JOIN model_providers p
        ON p.owner_id=a.owner_id AND p.id=a.provider_id AND p.kind='autollm'
        WHERE a.owner_id=$1 AND a.desired_enabled AND a.synced_enabled""", [owner])


async def save_catalog(c, owner, provider, catalog):
    row = await c.one("""UPDATE model_providers SET models=$3::jsonb,validated_at=now(),enabled=true
        WHERE owner_id=$1 AND id=$2 AND kind='autollm' RETURNING validated_at""",
                      [owner, provider['id'], compact(catalog)])
    if catalog != provider['models'] or not provider['enabled']:
        await c.query('UPDATE user_model_settings SET revision=revision+1 WHERE owner_id=$1', [owner])
    return row['validated_at']


async def revalidate(db, actor):
    from . import autollm_upstream as upstream
    owner = actor['id']
    async with db.transaction(policy=True) as c:
        await actor_live(c, actor)
        p = await managed_provider(c, owner)
        if not p or not p['enabled']:
            fail(409, 'AUTOLLM_NOT_READY', '平台模型尚不可用')
        bucket = digest('managed-model-validate:' + str(owner))
        await c.query('DELETE FROM login_limits WHERE bucket=$1 AND reset_at<=now()', [bucket])
        attempt = await c.one("""INSERT INTO login_limits(bucket,attempts,reset_at) VALUES($1,1,now()+interval '1 minute')
            ON CONFLICT(bucket) DO UPDATE SET attempts=login_limits.attempts+1 RETURNING attempts""", [bucket])
    if attempt['attempts'] > 5:
        fail(429, 'MODEL_VALIDATION_RATE_LIMIT', '重新校验过于频繁，请稍后再试')
    secret = ModelCredentials().decrypt(p['secret_ciphertext'], owner, p['id'])
    catalog = await upstream.validate_key(secret)
    async with db.transaction(policy=True) as c:
        await actor_live(c, actor)
        current = await managed_provider(c, owner)
        if not current or not current['enabled'] or current['id'] != p['id']:
            fail(409, 'AUTOLLM_NOT_READY', '平台模型状态已变更，请刷新')
        if current['validated_at'] != p['validated_at']:
            fail(409, 'AUTOLLM_CATALOG_CHANGED', '目录已由另一次校验更新，请刷新')
        verified_at = await save_catalog(c, owner, current, catalog)
        await audit(c, owner, 'autollm.revalidated', owner, {'modelCount': len(catalog)})
        return {'validatedAt': verified_at, 'model': MODEL, 'modelCount': len(catalog)}


async def issue(db, account):
    from . import autollm_upstream as upstream
    owner = account['owner_id']
    creds = ModelCredentials()
    creds.require()
    provider, policy = await upstream.options()
    # Commit the marker BEFORE the external side effect. If the acknowledgement
    # or DB commit is lost, recovery must inspect the unique issuance name.
    row = await db.one("""UPDATE autollm_accounts SET phase='issuing',retry_review=false,updated_at=now()
        WHERE owner_id=$1 AND phase='new' AND desired_enabled RETURNING issuance_id""", [owner])
    if not row:
        return
    try:
        key_id, secret = await upstream.create_key('hnm-' + row['issuance_id'].hex, provider, policy, enabled=False)
    except upstream.UpstreamError as error:
        if not error.uncertain:
            await db.query("UPDATE autollm_accounts SET phase='new' WHERE owner_id=$1", [owner])
        raise
    pid = uuid4()
    encrypted = creds.encrypt(secret, owner, pid)
    async with db.transaction(policy=True) as c:
        await c.query("""INSERT INTO model_providers(id,owner_id,kind,name,base_url,secret_ciphertext,models,enabled,validated_at)
            VALUES($1,$2,'autollm',$3,$4,$5,'[]',false,NULL)""",
            [pid, owner, LABEL, upstream.model_base_url(), encrypted])
        await c.query("""UPDATE autollm_accounts SET provider_id=$2,upstream_key_id=$3,phase='issued',
            synced_enabled=false,updated_at=now() WHERE owner_id=$1""", [owner, pid, key_id])
        await c.query("""INSERT INTO user_model_settings(owner_id,revision) VALUES($1,1)
            ON CONFLICT(owner_id) DO UPDATE SET revision=user_model_settings.revision+1""", [owner])
        await audit(c, None, 'autollm.credential.stored', owner)


async def reconcile_issue(db, account):
    from . import autollm_upstream as upstream
    owner = account['owner_id']
    matches = await upstream.find_keys('hnm-' + account['issuance_id'].hex)
    # A crashed request could have reached the server late. Every issued key
    # starts disabled; leave ambiguous duplicates for a human, never adopt one.
    if len(matches) > 1 or not matches and not account['retry_review']:
        fail(409, 'AUTOLLM_ISSUANCE_UNKNOWN', '发放结果不明确，请管理员核对并重试')
    if matches and matches[0][1]:
        # This unbound key was issued disabled. An enabled namesake is not proof of ownership.
        fail(409, 'AUTOLLM_ISSUANCE_UNKNOWN', '发放结果不明确，请管理员核对')
    async with db.transaction() as c:
        await c.query("""UPDATE autollm_accounts SET phase='new',issuance_id=gen_random_uuid(),
            retry_review=false,updated_at=now() WHERE owner_id=$1""", [owner])
        await audit(c, None, 'autollm.issuance.reconciled', owner)


async def bootstrap(db, runtime, account):
    owner = account['owner_id']
    phase = account['phase']
    if account['operation_id']:
        job = await db.one('SELECT status FROM operations WHERE id=$1 AND owner_id=$2',
                           [account['operation_id'], owner])
        if not job or job['status'] not in ('queued', 'retry', 'running', 'succeeded'):
            fail(409, 'AUTOLLM_RUNTIME_FAILED', '默认运行环境配置失败，请核对运行任务后重试')
        if job['status'] != 'succeeded':
            await db.query("UPDATE autollm_accounts SET next_attempt_at=now()+interval '2 seconds' WHERE owner_id=$1", [owner])
            return
        await db.query("""UPDATE autollm_accounts SET operation_id=NULL,phase=$2,updated_at=now()
            WHERE owner_id=$1""", [owner, 'configure' if phase == 'initialize' else 'done'])
        return
    body = {'ownerId': str(owner)}
    if phase == 'configure':
        status = codex.view(await runtime.call({'op': 'codex', 'user_id': str(owner), 'action': 'status'}), str(owner))
        if not status['running'] or type(status.get('modelConfigured')) is not bool:
            fail(409, 'AUTOLLM_RUNTIME_FAILED', '无法确认默认运行环境状态')
        # The user can independently select their own model before the worker:
        # preserve it, and use the observed CAS revision when no model exists.
        if status['modelConfigured']:
            async with db.transaction() as c:
                options = await codex.model_options(c, owner, status.get('modelAlias'))
            if not codex.model_ready(status, options):
                fail(409, 'AUTOLLM_EXISTING_MODEL_UNAVAILABLE', '已有模型配置不可用，请核对运行环境中的选择')
            await db.query("UPDATE autollm_accounts SET phase='done',updated_at=now() WHERE owner_id=$1", [owner])
            return
        body.update(providerId=str(account['provider_id']), model=MODEL, expectedRevision=status['modelRevision'])
    async with db.transaction(policy=True) as c:
        user = await owner_policy(c, owner)
        if user['status'] != 'active':
            return
        try:
            queued = await codex.enqueue(c, user, SimpleNamespace(headers={'idempotency-key': str(uuid4())}), phase, body)
        except DomainError as error:
            if error.code != 'RUNTIME_BUSY':
                raise
            await c.query("UPDATE autollm_accounts SET next_attempt_at=now()+interval '3 seconds' WHERE owner_id=$1", [owner])
            return
        await c.query("UPDATE autollm_accounts SET operation_id=$2,updated_at=now() WHERE owner_id=$1",
                      [owner, queued['operation']['id']])


async def step(db, runtime, a):
    from . import autollm_upstream as upstream
    owner, phase = a['owner_id'], a['phase']
    if phase == 'issuing':
        return await reconcile_issue(db, a)
    if not a['desired_enabled'] and not a['upstream_key_id']:
        await db.query("UPDATE autollm_accounts SET state='disabled',updated_at=now() WHERE owner_id=$1 AND NOT desired_enabled", [owner])
        return
    if phase == 'new':
        return await issue(db, a)
    if a['desired_enabled'] != a['synced_enabled']:
        # Reconcile observed state before another PATCH, including after a lost
        # acknowledgement. Never issue a second virtual key during activation.
        current_name, actual = await upstream.key_metadata(a['upstream_key_id'])
        if a['desired_enabled'] and phase == 'issued':
            await sync_name(db, owner, a['upstream_key_id'], current_name)
        if actual != a['desired_enabled']:
            await db.query('UPDATE autollm_accounts SET synced_enabled=NULL WHERE owner_id=$1', [owner])
            await upstream.set_enabled(a['upstream_key_id'], a['desired_enabled'])
        await db.query('UPDATE autollm_accounts SET synced_enabled=$2,updated_at=now() WHERE owner_id=$1',
                       [owner, a['desired_enabled']])
        return
    if not a['desired_enabled']:
        await db.query("UPDATE autollm_accounts SET state='disabled',updated_at=now() WHERE owner_id=$1 AND NOT desired_enabled", [owner])
        return
    p = await managed_provider(db, owner)
    if not p:
        return
    if phase == 'issued' or not p['enabled']:
        catalog = await upstream.validate_key(ModelCredentials().decrypt(p['secret_ciphertext'], owner, p['id']))
        async with db.transaction(policy=True) as c:
            current = await managed_provider(c, owner)
            if not current or current['id'] != p['id']:
                return
            await save_catalog(c, owner, current, catalog)
            await c.query("""UPDATE autollm_accounts SET phase=CASE WHEN phase='issued' THEN 'initialize' ELSE phase END,
                updated_at=now() WHERE owner_id=$1 AND desired_enabled""", [owner])
        return
    if phase in ('initialize', 'configure'):
        return await bootstrap(db, runtime, a)
    await db.query("""UPDATE autollm_accounts SET state='ready',last_error=NULL,retry_review=false,updated_at=now()
        WHERE owner_id=$1 AND desired_enabled AND synced_enabled AND phase='done'""", [owner])


async def sync_name(db, owner, key_id, current_name):
    from . import autollm_upstream as upstream
    desired = (await db.one('SELECT display_name FROM users WHERE id=$1', [owner]))['display_name']
    if current_name != desired:
        await upstream.set_name(key_id, desired)
    # An administrator may edit the display name during PATCH. Only discharge the
    # queue when the name acknowledged by the upstream is still the desired name.
    async with db.transaction(policy=True) as c:
        await c.query("""UPDATE autollm_accounts a SET name_sync_due_at=CASE WHEN u.display_name=$3
            THEN NULL ELSE now() END FROM users u WHERE a.owner_id=u.id AND u.id=$1 AND a.upstream_key_id=$2""",
                      [owner, key_id, desired])
        if current_name != desired:
            await audit(c, None, 'autollm.credential.renamed', owner)


async def run_name(db, owner):
    from . import autollm_upstream as upstream
    async with db.connection() as guard:
        lock = f'{db.schema}:autollm:{owner}'
        if not (await guard.one('SELECT pg_try_advisory_lock(hashtextextended($1,0)) AS ok', [lock]))['ok']:
            return
        try:
            row = await guard.one("""SELECT upstream_key_id FROM autollm_accounts WHERE owner_id=$1
                AND upstream_key_id IS NOT NULL AND name_sync_due_at<=now()""", [owner])
            if row:
                key_id = row['upstream_key_id']
                # Schedule a bounded retry before I/O. On timeout, read back first;
                # never reissue the key or disturb its enabled state.
                await guard.query("UPDATE autollm_accounts SET name_sync_due_at=now()+interval '5 minutes' WHERE owner_id=$1", [owner])
                current_name, _ = await upstream.key_metadata(key_id)
                await sync_name(db, owner, key_id, current_name)
        except upstream.UpstreamError as error:
            logging.getLogger('happynewmah').warning('Managed credential name sync deferred: %s', error.code)
        finally:
            await guard.query('SELECT pg_advisory_unlock(hashtextextended($1,0))', [lock])


async def run_one(db, runtime, owner):
    # Session lock does not require a transaction or DB row lock across HTTP.
    async with db.connection() as guard:
        lock = f'{db.schema}:autollm:{owner}'
        if not (await guard.one('SELECT pg_try_advisory_lock(hashtextextended($1,0)) AS ok', [lock]))['ok']:
            return
        try:
            a = await guard.one("SELECT * FROM autollm_accounts WHERE owner_id=$1 AND state='pending' AND next_attempt_at<=now()", [owner])
            if not a:
                return
            try:
                await step(db, runtime, a)
            except Exception as error:
                # Never persist raw HTTP/DB exception text, upstream bodies, names or IDs.
                code = error.code if isinstance(error, (DomainError, HostError)) else 'AUTOLLM_PROVISION_FAILED'
                await guard.query("""UPDATE autollm_accounts SET state='failed',last_error=$2,updated_at=now()
                    WHERE owner_id=$1 AND desired_enabled=$3""", [owner, code, a['desired_enabled']])
            from .changes import publish
            publish(db, {'models','runtime','resources'}, owner)
        finally:
            await guard.query('SELECT pg_advisory_unlock(hashtextextended($1,0))', [lock])


async def loop(worker):
    # Keep HTTP work off the runtime scheduler. Bounded concurrency leaves DB
    # connections available for model routing and ordinary platform requests.
    while not worker.stopping.is_set():
        try:
            rows = await worker.db.query("""SELECT owner_id FROM autollm_accounts WHERE state='pending'
                AND next_attempt_at<=now() ORDER BY next_attempt_at,updated_at LIMIT 2""")
            await asyncio.gather(*(run_one(worker.db, worker.runtime, r['owner_id']) for r in rows))
            due = await worker.db.query('''SELECT owner_id FROM autollm_accounts WHERE upstream_key_id IS NOT NULL
                AND name_sync_due_at<=now() ORDER BY name_sync_due_at LIMIT 2''')
            await asyncio.gather(*(run_name(worker.db, r['owner_id']) for r in due))
        except Exception:
            logging.getLogger('happynewmah').error('Managed model provisioning unavailable')
        try:
            await asyncio.wait_for(worker.stopping.wait(), 1)
        except TimeoutError:
            pass
