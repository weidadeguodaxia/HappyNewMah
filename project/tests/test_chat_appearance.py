from uuid import uuid4


async def test_avatar_and_simulated_chat_are_authorized_and_validated(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    owner = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'chat_owner','Owner',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'chat_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    p = await db.one("INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,'Test','independent',1) RETURNING *", [owner['id']])
    q = await db.one("INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,'Other','independent',1) RETURNING *", [other['id']])
    origin = {'Origin': 'http://127.0.0.1:4174'}
    login = await client.post('/api/login', headers=origin, json={'username':'chat_owner', 'password':password})
    assert login.status_code == 200
    headers = {**origin, 'X-CSRF-Token':login.json()['csrfToken']}
    base = '/api/profiles/' + str(p['id'])
    assert (await client.get('/api/profiles')).json()['profiles'][0]['avatarIcon'] is None
    assert (await client.patch(base+'/appearance', headers=headers, json={'avatarIcon':'cat'})).json()['profile']['avatarIcon'] == 'cat'
    assert (await client.get('/api/profiles')).json()['profiles'][0]['avatarIcon'] == 'cat'
    assert (await client.patch(base+'/appearance', headers=headers, json={'avatarIcon':'bad'})).status_code == 400
    assert (await client.patch('/api/profiles/'+str(q['id'])+'/appearance', headers=headers, json={'avatarIcon':'cat'})).status_code == 404
    assert (await client.post('/api/profiles/'+str(q['id'])+'/chat-demo', headers=headers, json={'message':'hello'})).status_code == 404
    assert (await client.post(base+'/chat-demo', headers=headers, json={'message':' '})).status_code == 400
    result = await client.post(base+'/chat-demo', headers=headers, json={'message':'  一个测试问题  '})
    assert result.status_code == 200
    assert result.json()['title'] == '一个测试问题' and result.json()['simulated'] is True and result.json()['reply']
    assert (await client.patch(base+'/appearance', headers=origin, json={'avatarIcon':'gem'})).status_code == 403
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{editProfile}','false') WHERE id=$1", [owner['group_id']])
    assert (await client.patch(base+'/appearance', headers=headers, json={'avatarIcon':'gem'})).status_code == 403
    audits = await db.query("SELECT details FROM audit_events WHERE action='profile.appearance.update'")
    assert audits == [{'details': {'avatarIcon':'cat'}}]
