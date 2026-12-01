from uuid import uuid4
from unittest.mock import AsyncMock

from backend import autollm_upstream as upstream
from backend.security import token
from backend.domain import digest

ORIGIN = 'http://127.0.0.1:4174'


async def test_account_scoping_and_reset_audit(app_client, monkeypatch):
    app, client, actor, password = app_client
    db = app.state.db
    endpoint = '/api/admin/users/' + str(actor['id']) + '/usage'
    assert (await client.get(endpoint)).status_code == 401
    response = await client.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password})
    headers = {'Origin': ORIGIN, 'X-CSRF-Token': response.json()['csrfToken']}
    assert (await client.get('/api/me/usage')).json()['status'] == 'not_configured'
    person = await db.one("""INSERT INTO users(username,display_name,password_hash,group_id)
        VALUES('member','M',$1,$2) RETURNING id""", [actor['password_hash'], actor['group_id']])
    person_id = person['id']
    pid = uuid4()
    await db.query("""INSERT INTO model_providers(id,owner_id,kind,name,base_url,secret_ciphertext)
        VALUES($1,$2,'autollm','平台 AutoLLM','https://private.invalid','never-export')""", [pid, person_id])
    key = 'key-test-owner'
    await db.query("""INSERT INTO autollm_accounts(owner_id,provider_id,upstream_key_id,state,phase,synced_enabled)
        VALUES($1,$2,$3,'ready','done',true)""", [person_id,pid,key])
    endpoint = '/api/admin/users/' + str(person_id) + '/usage'
    q = AsyncMock(return_value={'planName':'普通套餐','enforced':True,'followsDefault':True,'currency':'USD',
                                'windows': {'5h': {'usedUsd':'2.5', 'limitUsd':'10', 'remainingUsd':'7.5', 'expiresAt':None},
                                            '7d': {'usedUsd':'0', 'limitUsd':'0', 'remainingUsd':'0', 'expiresAt':123}}, 'pendingCount':0,'inflightCount':0})
    u = AsyncMock(return_value={'start':1,'end':2,'requests':2,'errors':0,'estimatedCostUsd':None,'totalTokens':None,
        'inputTokens':5,'outputTokens':None,'reasoningTokens':None,'cachedTokens':None,'retentionDays':7,
        'unknownUsageRequests':1,'unpricedRequests':2,'api_key':'never-export'})
    reset = AsyncMock()
    monkeypatch.setattr(upstream, 'quota',q); monkeypatch.setattr(upstream, 'usage',u); monkeypatch.setattr(upstream, 'reset_quota',reset)

    assert (await client.get(endpoint+'?key_id=injected')).status_code == 400
    assert (await client.get(endpoint+'?start=4&end=3')).status_code == 400
    assert (await client.get(endpoint+'?start=1&start=3')).status_code == 400
    q.assert_not_awaited()
    view = await client.get(endpoint+'?start=1&end=2')
    assert view.status_code == 200 and 'never-export' not in view.text and key not in view.text
    assert view.json()['usage']['tokens'] is None and view.json()['plan']['followsDefault']
    assert view.json()['quota']['windows']['5h']['usedUsd'] == '2.5'
    assert 'estimatedCostUsd' in view.json()['usage']
    q.assert_awaited_once_with(key); u.assert_awaited_once_with(key, 1, 2)

    body = {'period':'5h','reason':'Test approval','confirm':True}
    assert (await client.post(endpoint+'/reset', json=body)).status_code == 403
    assert (await client.post(endpoint+'/reset', headers=headers, json={**body, 'key_id':key})).status_code == 400
    assert (await client.post(endpoint+'/reset', headers=headers, json={**body, 'confirm':False})).status_code == 400
    reset.assert_not_awaited()
    assert (await client.post(endpoint+'/reset', headers=headers, json=body)).json() == {'ok':True}
    assert reset.await_args.args[:2] == (key,'5h') and 'Test approval' not in reset.await_args.args[2]
    logs = await db.query("SELECT * FROM audit_events WHERE action LIKE $2 AND target_id=$1",[str(person_id), "autollm.quota.reset.%"])
    assert {r['action'] for r in logs} == {'autollm.quota.reset.request','autollm.quota.reset.success'} and all(r['actor_id']==actor['id'] for r in logs)
    reset.side_effect = upstream.UpstreamError('AUTOLLM_UNAVAILABLE', '服务不可用', uncertain=True)
    result = await client.post(endpoint+'/reset', headers=headers, json=body)
    assert result.status_code == 502 and result.json()['error']['code']=='RESET_OUTCOME_UNKNOWN'
    assert reset.await_count == 2 and await db.one("SELECT 1 FROM audit_events WHERE action='autollm.quota.reset.unknown'")

    # A normal, independently authenticated member can see only their own projection.
    secret, csrf = token(), token()
    await db.query("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval '1 hour')",[digest(secret),person_id,csrf])
    client.cookies.clear(); client.cookies.set('hm_session',secret)
    personal = (await client.get('/api/me/usage')).json()
    assert personal['plan']['name']=='普通套餐'
    assert personal['quota']['windows'] == {'5h': {'usedPercent':25.0, 'expiresAt':None},
                                             '7d': {'usedPercent':None, 'expiresAt':123}}
    assert 'currency' not in personal['quota']
    assert 'estimatedCostUsd' not in personal['usage'] and 'unpricedRequests' not in personal['usage']
    assert (await client.get('/api/me/usage?ownerId='+str(actor['id']))).status_code == 400
    assert (await client.get(endpoint)).status_code == 403
    assert (await client.post(endpoint+'/reset', headers={'Origin':ORIGIN,'X-CSRF-Token':csrf},json=body)).status_code==403
    assert reset.await_count == 2

    q.side_effect = upstream.UpstreamError('AUTOLLM_UNAVAILABLE', 'unavailable')
    partial = (await client.get('/api/me/usage')).json()
    assert partial['quota'] is None and partial['warning'] and partial['usage']['requests'] == 2

    # Session revocation during a slow remote read withholds already fetched data.
    async def revoke(*args):
        await db.query('DELETE FROM sessions WHERE user_id=$1',[person_id])
        return u.return_value
    u.side_effect = revoke
    assert (await client.get('/api/me/usage')).status_code == 401
