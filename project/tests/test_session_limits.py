import pytest
from uuid import uuid4


@pytest.mark.asyncio
async def test_group_open_session_limit_is_validated_and_returned(app_client):
    app, client, admin, password = app_client
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'},
                              json={'username': admin['username'], 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    permissions = {key: True for key in ('createProfile', 'editProfile', 'startProfile', 'deleteProfile',
                                           'invokeModel', 'bindChannels', 'shareMemory')}
    advanced = await app.state.db.one("SELECT open_session_limit FROM user_groups WHERE name='高级用户组'")
    assert advanced['open_session_limit'] == 5
    admin_group = await app.state.db.one("SELECT open_session_limit FROM user_groups WHERE name='管理员组'")
    assert admin_group['open_session_limit'] == 5
    created = await client.post('/api/admin/groups', headers=headers, json={
        'name': '测试组', 'profileLimit': 3, 'openSessionLimit': 5, 'permissions': permissions,
    })
    assert created.status_code == 200
    assert created.json()['group']['openSessionLimit'] == 5
    group_id = created.json()['group']['id']
    rejected = await client.patch(f'/api/admin/groups/{group_id}', headers=headers, json={'openSessionLimit': 6})
    assert rejected.status_code == 400
    changed = await client.patch(f'/api/admin/groups/{group_id}', headers=headers, json={'openSessionLimit': 4})
    assert changed.status_code == 200
    assert changed.json()['group']['openSessionLimit'] == 4
    session = await client.get('/api/session')
    assert session.json()['policy']['openSessionLimit'] == 5


@pytest.mark.parametrize('role,group,limit', [('user', None, 3), ('user', '高级用户组', 5), ('admin', None, 5)])
async def test_working_session_limit_is_server_controlled_and_does_not_limit_creation(app_client, role, group, limit):
    from test_codex_chat import configured_codex_model
    app, client, actor, password = app_client
    owner = str(actor['id'])
    _, alias = await configured_codex_model(app.state.db, owner)
    await app.state.db.query('UPDATE users SET role=$2 WHERE id=$1', [owner, role])
    if group:
        await app.state.db.query('UPDATE users SET group_id=(SELECT id FROM user_groups WHERE name=$2) WHERE id=$1', [owner, group])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'},
                              json={'username': actor['username'], 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    calls = []
    class Runtime:
        async def call(self, payload):
            calls.append(payload)
            if payload['op'] == 'codex':
                return {'user_id': owner, 'codex': {'running': True, 'version': '0.166.0',
                    'modelConfigured': True, 'modelAlias': alias, 'modelId': 'ui-only'}}
            return {'user_id': owner, 'chat': {'ok': True, 'state': 'queued'}}
    app.state.worker.runtime = Runtime()
    base = f'/api/codex/{owner}/chat/sessions'
    for _ in range(limit+2):
        assert (await client.post(base, headers=headers, json={'sessionId': str(uuid4())})).status_code == 200
        assert calls[-1]['chat']['action'] == 'create'
        assert 'maxOpenSessions' not in calls[-1]['chat']
    body = {'requestId': str(uuid4()), 'message': 'work'}
    url = base+'/'+str(uuid4())+'/runs'
    assert (await client.post(url, headers=headers, json=body)).status_code == 200
    assert calls[-1]['chat']['maxConcurrentSessions'] == limit
    before = len(calls)
    assert (await client.post(url, headers=headers, json=dict(body, maxConcurrentSessions=5))).status_code == 400
    assert len(calls) == before
