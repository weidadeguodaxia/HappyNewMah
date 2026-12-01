"""No real upstream or host side effects; PostgreSQL transactions and HTTP auth are real."""
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend import autollm_provision as provision, autollm_upstream as upstream, models
from test_user_models import credential_key, login


@pytest.fixture
def service(monkeypatch):
    keys = {}
    async def create(name, pid, policy, enabled):
        assert pid == 'x' and policy == 'dev' and not enabled
        key = 'key-' + str(len(keys) + 1)
        keys[name] = [key, False]
        return key, 'private-virtual-credential'
    async def find(name):
        return [tuple(keys[name])] if name in keys else []
    async def enable(key, enabled):
        next(v for v in keys.values() if v[0] == key)[1] = enabled
    async def metadata(key):
        return next((n, v[1]) for n,v in keys.items() if v[0]==key)
    async def rename(key, name):
        old, _ = await metadata(key)
        keys[name] = keys.pop(old)
    monkeypatch.setattr(upstream, 'key_metadata', AsyncMock(side_effect=metadata))
    monkeypatch.setattr(upstream, 'set_name', AsyncMock(side_effect=rename))
    monkeypatch.setattr(upstream, 'options', AsyncMock(return_value=('x', 'dev')))
    monkeypatch.setattr(upstream, 'create_key', AsyncMock(side_effect=create))
    monkeypatch.setattr(upstream, 'find_keys', AsyncMock(side_effect=find))
    monkeypatch.setattr(upstream, 'set_enabled', AsyncMock(side_effect=enable))
    monkeypatch.setattr(upstream, 'validate_key', AsyncMock(return_value=['自动优选', 'Astra', 'Sol', 'Terra', 'Luna']))
    return keys


class Runtime:
    def __init__(self, owner, model=None):
        self.owner, self.model, self.present, self.alias = owner, model, False, None

    async def call(self, req):
        op = req['op']
        assert upstream.model_base_url() not in str(req) and 'private-virtual-credential' not in str(req)
        if op == 'list_users':
            return {'users': [{'user_id': self.owner, 'state': 'ready', 'container_id': 'c'}] if self.present else []}
        assert req['user_id'] == self.owner
        if op == 'create_user':
            self.present = True
            return {}
        if op == 'status_user':
            return {'user_id': self.owner, 'state': 'ready', 'container_present': True, 'running': True,
                    'volume_present': True, 'container_id': 'c'}
        if op == 'codex_chat':
            return {'user_id': self.owner, 'chat': {'ok': True, 'nativeChatVersion': 1, 'done': True, 'migrated': 0, 'remaining': 0}}
        if op == 'extensions':
            return {'user_id': self.owner, 'extensions': {'defaultsInitialized': True}}
        assert op == 'codex'
        if req['action'] == 'configure':
            assert not self.model and req['expected_revision'] == '0' * 64
            self.model, self.alias = req['model'], req['alias']
        return {'user_id': self.owner, 'codex': {'version': '0.166.0', 'running': True,
                'modelConfigured': self.model is not None, 'modelRevision': '0'*64, 'modelAlias': self.alias, 'modelId': self.model}}


@pytest.mark.parametrize('chosen', [None, 'private-choice'])
async def test_new_account_bootstraps_and_keeps_user_choice(app_client, credential_key, service, chosen):
    app, _, _, _ = app_client
    db, client, headers, admin = await login(app_client)
    r = await client.post('/api/admin/users', headers=headers, json={
        'username':'newmember', 'displayName':'New member','password':'Separate-Test-Password123'})
    assert r.status_code == 200, r.text
    owner = r.json()['user']['id']
    runtime = Runtime(owner)
    app.state.worker.runtime = runtime
    private_alias = None
    if chosen:
        # A real owned binding selected before managed-model setup finishes.
        from backend.codex import enqueue
        from backend.runtime import owner_policy
        async with db.transaction(policy=True) as c:
            user = await owner_policy(c, owner)
            pid = (await c.one("""INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models)
                VALUES($1,'custom','我的厂商','https://test.invalid/v1','test','["private-choice"]') RETURNING id""", [owner]))['id']
            queued = await enqueue(c, user, SimpleNamespace(headers={'idempotency-key':str(uuid4())}), 'configure',
                {'providerId':str(pid),'model':chosen,'expectedRevision':'0'*64})
        runtime.present = True
        await app.state.worker.drain()
        assert runtime.alias == 'hm-codex-' + queued['operation']['id'].replace('-', '')
        private_alias = runtime.alias
    for i in range(15):
        await asyncio.gather(*[provision.run_one(db, runtime, owner) for _ in range(2)])
        await app.state.worker.drain()
        a = await db.one('SELECT * FROM autollm_accounts WHERE owner_id=$1', [owner])
        assert a['state'] != 'failed', a['last_error']
        if a['state'] == 'ready':
            break
    assert a['state'] == 'ready' and len(service) == 1
    assert list(service) == ['New member']
    assert runtime.model == (chosen or provision.MODEL)
    assert not chosen or runtime.alias == private_alias
    assert not await db.one('SELECT owner_id FROM autollm_accounts WHERE owner_id=$1', [admin['id']])
    if not chosen:
        assert len(await models.candidates(db, owner, runtime.alias)) == 1
        assert not await models.candidates(db, str(admin['id']), runtime.alias)
    async with db.transaction(policy=True) as c:
        await provision.account_status(c, owner, False)
    assert not (await db.one("SELECT enabled FROM model_providers WHERE owner_id=$1 AND kind='autollm'",[owner]))['enabled']
    for i in range(2):
        await provision.run_one(db, runtime, owner)
    assert not next(iter(service.values()))[1]
    assert (await db.one('SELECT state FROM autollm_accounts WHERE owner_id=$1',[owner]))['state']=='disabled'
    if not chosen:
        assert not await models.candidates(db, owner, runtime.alias)
    async with db.transaction(policy=True) as c:
        await provision.account_status(c, owner, True)
    for i in range(12):
        await provision.run_one(db, runtime, owner)
        await app.state.worker.drain()
        row = await db.one('SELECT state,last_error FROM autollm_accounts WHERE owner_id=$1',[owner])
        assert row['state'] != 'failed', row['last_error']
        if row['state'] == 'ready':
            break
    assert row['state'] == 'ready' and len(service) == 1
    assert runtime.model == (chosen or provision.MODEL)
    assert not chosen or runtime.alias == private_alias


async def test_managed_provider_readonly_and_revalidate(app_client, credential_key, service):
    db, client, headers, user = await login(app_client)
    owner = user['id']
    await provision.register(db, owner)
    for i in range(3):
        await provision.run_one(db, None, owner)
    resp = await client.get('/api/models')
    data = resp.json()
    p = data['providers'][0]
    assert p['models'] == ['自动优选', 'Astra', 'Sol', 'Terra', 'Luna']
    assert p['managed'] is True and 'baseUrl' not in p and 'private-virtual-credential' not in resp.text
    assert upstream.model_base_url() not in resp.text and 'key-1' not in resp.text
    before = await db.one('SELECT * FROM model_providers WHERE owner_id=$1',[owner])
    assert before['secret_ciphertext'] != 'private-virtual-credential'
    for method in ('PATCH','DELETE'):
        denied = await client.request(method, '/api/models/providers/'+p['id'], headers=headers,
            json={'expectedRevision':data['revision'],'baseUrl':'https://alternative.example'})
        assert denied.status_code == 403
    assert (await client.post('/api/models/provider-state', headers=headers, json={'expectedRevision':data['revision'],
        'providers':[{'id':p['id'], 'enabled': False}]})).status_code == 400
    assert (await client.post('/api/models/provider-state', headers=headers, json={
        'expectedRevision':data['revision'], 'providers':[]})).status_code == 200
    upstream.validate_key.return_value = ['自动优选', 'Sol', 'next-model']
    verified = await client.post('/api/me/autollm/verify', headers=headers, json={})
    assert verified.status_code == 200 and verified.json()['modelCount'] == 3
    state = (await client.get('/api/models')).json()
    assert state['providers'][0]['models'] == upstream.validate_key.return_value
    from backend.codex import model_options
    choices = (await model_options(db, owner, None))['choices']
    assert [r['model'] for r in choices if r['providerId'] == p['id']] == upstream.validate_key.return_value
    upstream.validate_key.assert_awaited_with('private-virtual-credential')
    upstream.validate_key.side_effect = upstream.UpstreamError('AUTOLLM_UNAVAILABLE', '服务不可用')
    assert (await client.post('/api/me/autollm/verify', headers=headers, json={})).status_code == 502
    assert (await client.get('/api/models')).json() == state


async def test_unknown_issue_never_reissued_without_reconciliation(app_client, credential_key, service, monkeypatch):
    app, _, user, _ = app_client
    db, owner = app.state.db, user['id']
    await provision.register(db, owner)
    async def lost(name, provider, policy, enabled):
        service[name] = ['old',False]
        raise upstream.UpstreamError('AUTOLLM_UNAVAILABLE', '请求结果未知', uncertain=True)
    create = AsyncMock(side_effect=lost)
    monkeypatch.setattr(upstream, 'create_key', create)
    await provision.run_one(db, None, owner)
    for i in range(2):
        await provision.run_one(db, None, owner)
    assert create.await_count == 1
    row = await db.one('SELECT * FROM autollm_accounts WHERE owner_id=$1', [owner])
    assert row['state'] == 'failed' and row['phase'] == 'issuing' and row['upstream_key_id'] is None
    await provision.retry(db, owner)
    await provision.run_one(db, None, owner)
    upstream.find_keys.assert_awaited_once_with('hnm-' + row['issuance_id'].hex)
    assert (await db.one('SELECT phase,issuance_id FROM autollm_accounts WHERE owner_id=$1',[owner]))['phase'] == 'new'
    assert create.await_count == 1 and not next(iter(service.values()))[1]

async def test_display_name_edit_during_sync_keeps_latest_queued(app_client, credential_key, service, monkeypatch):
    db, client, headers, actor = await login(app_client)
    owner = actor['id']
    await provision.register(db, owner)
    for _ in range(3):
        await provision.run_one(db, None, owner)
    key = next(iter(service.values()))[0]
    url = '/api/admin/users/'+str(owner)
    async def edit(name):
        assert (await client.patch(url, headers=headers, json={'displayName':name})).status_code == 200
    await edit('第一名称')
    real_rename = upstream.set_name
    async def race(k,n):
        await real_rename(k,n)
        await edit('同名用户')
    monkeypatch.setattr(upstream, 'set_name', race)
    await provision.run_name(db, owner)
    assert list(service)==['第一名称']
    monkeypatch.setattr(upstream, 'set_name', real_rename)
    await provision.run_name(db, owner)
    assert service=={'同名用户':[key,True]}
    assert (await db.one('SELECT name_sync_due_at FROM autollm_accounts WHERE owner_id=$1',[owner]))['name_sync_due_at'] is None
