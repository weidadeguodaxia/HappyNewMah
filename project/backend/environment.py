"""Eventually consistent Agent policy descriptions; live API checks remain authoritative."""
import asyncio
import logging
from .runtime_client import RuntimeError
from deployment.environment.contract import validate_policy


async def snapshots(db, owner=None):
    rows = await db.query('''SELECT u.id,u.status,u.role,u.authorization_version,u.group_id,
        g.policy_version,g.permissions,
        (extract(epoch FROM statement_timestamp()) * 1000000)::bigint AS source_version
        FROM users u JOIN user_groups g ON g.id=u.group_id
        WHERE ($1::uuid IS NULL OR u.id=$1) ORDER BY u.id''', [owner])
    result = []
    for row in rows:
        active = row['status'] == 'active'
        policy = {'sourceVersion': row['source_version'], 'accountStatus': row['status'], 'role': row['role'],
                  'groupId': str(row['group_id']), 'authorizationVersion': row['authorization_version'],
                  'groupPolicyVersion': row['policy_version'], 'permissions': {
                      'runCodex': active and row['permissions']['startProfile'],
                      'configureModels': active and row['permissions']['editProfile'],
                      'invokeModels': active and row['permissions']['invokeModel']}}
        result.append((str(row['id']), validate_policy(policy)))
    return result


class EnvironmentSync:
    def __init__(self, db, runtime, interval=5):
        self.db, self.runtime, self.interval = db, runtime, interval
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.task = None

    async def sync(self, owner=None):
        async with self.lock:
            failures = []
            for user, policy in await snapshots(self.db, owner):
                try:
                    result = await self.runtime.call({'op': 'environment_sync', 'user_id': user, 'policy': policy})
                    if result.get('user_id') != user or result.get('policyVersion') != policy['sourceVersion']:
                        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
                except RuntimeError as error:
                    failures.append(error)
                    # No policy, credentials or arbitrary exception strings in logs.
                    logging.getLogger('happynewmah').warning('Agent environment description sync unavailable for %s', user)
            if failures and owner:
                raise failures[0]

    async def before_create(self, job):
        await self.sync(str(job['owner_id']))

    async def loop(self):
        while True:
            self.wake.clear()
            try:
                await self.sync()
            except Exception:
                logging.getLogger('happynewmah').warning('Agent environment description sync unavailable')
            try:
                await asyncio.wait_for(self.wake.wait(), self.interval)
            except TimeoutError:
                pass

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
