import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from backend.credentials import ChannelCredentials, initialize_key, read_key
from backend.domain import DomainError


@pytest.fixture
def credential_key(tmp_path,monkeypatch):
    path=tmp_path/'channel.key'
    monkeypatch.setenv('HM_CHANNEL_KEY_FILE',str(path))
    initialize_key()
    return path


async def seed(app_client):
    app,client,actor,password=app_client
    db=app.state.db
    await db.query("INSERT INTO user_runtimes(owner_id,state,capabilities) VALUES($1,'ready',$2)",[actor['id'],{'network':'none'}])
    profile=await db.one("""INSERT INTO profiles(owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace,observed_at)
        VALUES($1,'飞书验收','stopped','independent',1,'default',$1,'default','/runtime/workspaces/default',now()) RETURNING *""",[actor['id']])
    response=await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':actor['username'],'password':password})
    assert response.status_code==200
    headers={'Origin':'http://127.0.0.1:4174','X-CSRF-Token':response.json()['csrfToken'],'Idempotency-Key':str(uuid4())}
    return app,client,db,profile,'/api/profiles/'+str(profile['id'])+'/channels/feishu',headers


def body(version=0,**extra):
    return {'expectedVersion':version,'appId':'cli_test01234567','secretAction':'replace','appSecret':'TestFeishuSecret_0123456789',
            'allowedUsers':['ou_userone001'],'enabled':True,**extra}


def test_private_encryption_binds_credentials_to_owner_and_profile(credential_key):
    store=ChannelCredentials();owner,profile=str(uuid4()),str(uuid4())
    encrypted=store.encrypt('SecretValue',owner,profile)
    assert 'SecretValue' not in encrypted
    assert store.decrypt(encrypted,owner,profile)=='SecretValue'
    for wrong_owner,wrong_profile in [(str(uuid4()),profile),(owner,str(uuid4()))]:
        with pytest.raises(DomainError):store.decrypt(encrypted,wrong_owner,wrong_profile)
    assert store.fingerprint({'secret':'x'})!=store.fingerprint({'secret':'y'})
    initial=credential_key.read_bytes()
    with pytest.raises(FileExistsError):initialize_key()
    assert credential_key.read_bytes()==initial
    credential_key.chmod(0o644)
    assert not ChannelCredentials().ready


def test_key_paths_reject_symlink_components_and_wrong_keys(credential_key,tmp_path,monkeypatch):
    link=tmp_path/'link';link.symlink_to(credential_key)
    monkeypatch.setenv('HM_CHANNEL_KEY_FILE',str(link))
    assert not ChannelCredentials().ready
    folder=tmp_path/'actual';folder.mkdir()
    (folder/'key').write_bytes(Fernet.generate_key());(folder/'key').chmod(0o600)
    alias=tmp_path/'alias';alias.symlink_to(folder,target_is_directory=True)
    monkeypatch.setenv('HM_CHANNEL_KEY_FILE',str(alias/'key'))
    assert not ChannelCredentials().ready
    with pytest.raises(ValueError):initialize_key()


async def test_feishu_saved_draft_is_encrypted_idempotent_and_never_claims_connected(app_client,credential_key):
    app,client,db,profile,path,headers=await seed(app_client)
    initial=await client.get(path)
    assert initial.status_code==200
    assert initial.json()['binding'] is None and initial.json()['version']==0
    assert initial.json()['capabilities']['credentialStorageReady']
    attempts=await asyncio.gather(*(client.post(path,headers=headers,json=body()) for _ in range(5)))
    assert all(r.status_code==200 for r in attempts),[r.text for r in attempts]
    assert sum(not r.json()['replayed'] for r in attempts)==1
    row=await db.one('SELECT * FROM channel_bindings')
    assert row['version']==1
    assert ChannelCredentials().decrypt(row['secret_ciphertext'],profile['owner_id'],profile['id'])==body()['appSecret']
    public=(await client.get(path)).json()
    assert public['binding']['configurationStatus']=='saved'
    assert public['binding']['applicationStatus']=='pending'
    assert public['binding']['connectionStatus']=='not_checked'
    audits=await db.query('SELECT details FROM audit_events')
    requests=await db.query('SELECT request_hash FROM channel_binding_requests')
    assert body()['appSecret'] not in json.dumps([public,audits,requests])
    mismatch=await client.post(path,headers=headers,json=body(appSecret='DifferentTestSecret_012345'))
    assert mismatch.status_code==409 and mismatch.json()['error']['code']=='IDEMPOTENCY_CONFLICT'
    checks=await client.post(path+'/prerequisites',headers=headers,json={})
    assert checks.status_code==200
    assert checks.json()['connectionStatus']=='blocked' and not checks.json()['connectionAttempted']
    assert {c['id'] for c in checks.json()['checks'] if c['status']=='not_checked'} >= {'network','native_adapter'}
    assert (await db.one('SELECT count(*) AS count FROM operations'))['count']==0


async def test_keep_replace_conflict_and_remove_credentials(app_client,credential_key):
    _,client,db,profile,path,headers=await seed(app_client)
    response=await client.post(path,headers=headers,json=body())
    assert response.status_code==200
    encrypted=(await db.one('SELECT secret_ciphertext FROM channel_bindings'))['secret_ciphertext']
    retain=body(1,secretAction='keep',allowedUsers=['ou_usertwo002'],enabled=False);retain.pop('appSecret')
    headers['Idempotency-Key']=str(uuid4())
    updated=await client.post(path,headers=headers,json=retain)
    assert updated.status_code==200 and updated.json()['binding']['version']==2
    assert (await db.one('SELECT secret_ciphertext FROM channel_bindings'))['secret_ciphertext']==encrypted
    headers['Idempotency-Key']=str(uuid4())
    stale=await client.post(path,headers=headers,json=body())
    assert stale.status_code==409 and stale.json()['error']['code']=='CHANNEL_VERSION_CONFLICT'
    retain['expectedVersion']=2;retain['appId']='cli_other01234567'
    headers['Idempotency-Key']=str(uuid4())
    assert (await client.post(path,headers=headers,json=retain)).json()['error']['code']=='FEISHU_SECRET_REQUIRED'
    headers['Idempotency-Key']=str(uuid4())
    replaced=await client.post(path,headers=headers,json=body(2,appSecret='ReplacementSecret_01234567'))
    assert replaced.status_code==200 and replaced.json()['binding']['version']==3
    removed=await client.request('DELETE',path,headers={**headers,'Idempotency-Key':str(uuid4())},json={'expectedVersion':3})
    assert removed.status_code==200 and removed.json()['binding'] is None and removed.json()['version']==4
    row=await db.one('SELECT * FROM channel_bindings')
    assert row['secret_ciphertext'] is None and row['status']=='removed'
    headers['Idempotency-Key']=str(uuid4())
    assert (await client.post(path,headers=headers,json=body(4))).status_code==200


@pytest.mark.parametrize('change',[
    {'appId':'not-feishu'}, {'appId':'cli_../path'}, {'appSecret':'bad\nsecret'},
    {'allowedUsers':None},{'allowedUsers':['*']},{'allowedUsers':['ou_userone001']*2},
    {'allowedUsers':['ou_user'+str(i) for i in range(51)]},{'enabled':1},{'expectedVersion':True},
    {'groupPolicy':'invalid'},{'groupPolicy':None},{'secretAction':'keep'},{'ownerId':str(uuid4())},{'config':{}},{'domain':'lark'},
])
async def test_feishu_rejects_invalid_fields_and_access_scope(app_client,credential_key,change):
    _,client,db,_,path,headers=await seed(app_client)
    response=await client.post(path,headers=headers,json=body(**change))
    assert response.status_code==400,response.text
    assert (await db.one('SELECT count(*) AS count FROM channel_bindings'))['count']==0


async def test_ownership_live_permissions_csrf_and_account_status(app_client,credential_key):
    _,client,db,profile,path,headers=await seed(app_client)
    other=await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'feishu_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id",[profile['owner_id']])
    other_profile=await db.one("INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,'Other','independent',1) RETURNING id",[other['id']])
    await db.query("UPDATE users SET role='user' WHERE id=$1",[profile['owner_id']])
    hidden='/api/profiles/'+str(other_profile['id'])+'/channels/feishu'
    assert (await client.get(hidden)).status_code==404
    assert (await client.post(hidden,headers=headers,json=body())).status_code==404
    assert (await client.post(path,headers={**headers,'X-CSRF-Token':'bad'},json=body())).status_code==403
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{bindChannels}','false')")
    for method in ('GET','POST','DELETE'):
        result=await client.request(method,path,headers=headers,**({'json':body()} if method!='GET' else {}))
        assert result.status_code==403
    await db.query("UPDATE users SET status='disabled' WHERE id=$1",[profile['owner_id']])
    assert (await client.get(path)).status_code==401


async def test_app_conflicts_across_profiles_and_parallel_versions(app_client,credential_key):
    _,client,db,profile,path,headers=await seed(app_client)
    results=await asyncio.gather(*(client.post(path,headers={**headers,'Idempotency-Key':str(uuid4())},json=body()) for _ in range(4)))
    assert sorted(r.status_code for r in results)==[200,409,409,409]
    child_id=uuid4();native='p-'+child_id.hex
    await db.query("""INSERT INTO profiles(id,owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace)
     VALUES($1,$2,'Child','stopped','independent',1,'child',$2,$3,$4)""",[child_id,profile['owner_id'],native,'/runtime/workspaces/'+native])
    other_path='/api/profiles/'+str(child_id)+'/channels/feishu'
    response=await client.post(other_path,headers={**headers,'Idempotency-Key':str(uuid4())},json=body())
    assert response.status_code==409 and response.json()['error']['code']=='FEISHU_APP_IN_USE'


async def test_missing_or_rotated_key_fails_closed_and_replace_can_recover(app_client,credential_key,monkeypatch):
    _,client,db,_,path,headers=await seed(app_client)
    assert (await client.post(path,headers=headers,json=body())).status_code==200
    credential_key.write_bytes(Fernet.generate_key()+b'\n')
    retained=body(1,secretAction='keep');retained.pop('appSecret')
    response=await client.post(path,headers={**headers,'Idempotency-Key':str(uuid4())},json=retained)
    assert response.status_code==409 and response.json()['error']['code']=='CHANNEL_CREDENTIAL_UNREADABLE'
    assert (await client.post(path,headers={**headers,'Idempotency-Key':str(uuid4())},json=body(1))).status_code==200
    credential_key.unlink()
    result=await client.get(path)
    assert not result.json()['capabilities']['credentialStorageReady']
    response=await client.post(path,headers={**headers,'Idempotency-Key':str(uuid4())},json=body(2))
    assert response.status_code==503
    # A lost key does not prevent removing a never-applied draft.
    response=await client.request('DELETE',path,headers={**headers,'Idempotency-Key':str(uuid4())},json={'expectedVersion':2})
    assert response.status_code==200


async def test_running_tasks_and_unmaterialized_profiles_cannot_save(app_client,credential_key):
    _,client,db,profile,path,headers=await seed(app_client)
    init=await client.post('/api/runtime/reconcile',headers=headers,json={})
    assert init.status_code==200
    assert (await client.post(path,headers={**headers,'Idempotency-Key':str(uuid4())},json=body())).json()['error']['code']=='RUNTIME_BUSY'
    await db.query('DELETE FROM operations')
    await db.query("UPDATE profiles SET status='deleting' WHERE id=$1",[profile['id']])
    assert (await client.get(path)).status_code==409


@pytest.mark.browser
async def test_feishu_browser_wizard_cancellation_keep_secret_checks_and_mobile(app_client,credential_key):
    import socket
    import uvicorn
    from playwright.async_api import async_playwright,expect
    from backend.app import create_app
    from backend.db import Database
    app,_,db,profile,_,_=await seed(app_client)
    _,_,admin,password=app_client
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(128)
    base=f'http://127.0.0.1:{listener.getsockname()[1]}'
    server=uvicorn.Server(uvicorn.Config(create_app(Database(schema=db.schema),origin=base,runtime_enabled=True,run_worker=False),log_level='critical',access_log=False))
    task=asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:break
            if task.done():await task
            await asyncio.sleep(.01)
        else:raise AssertionError('Browser fixture readiness timeout')
        async with async_playwright() as p:
            browser=await p.chromium.launch(args=['--no-sandbox'])
            try:
                page=await browser.new_page(viewport={'width':1440,'height':1000})
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                await page.goto(base)
                await page.get_by_label('用户名',exact=True).fill(admin['username'])
                await page.get_by_label('密码',exact=True).fill(password)
                await page.get_by_role('button',name='进入工作台').click()
                open_button=page.get_by_role('button',name='配置飞书验收的飞书',exact=True)
                async def credentials():
                    await page.get_by_label('我已了解应用准备和发布要求').check()
                    await page.get_by_role('button',name='下一步',exact=True).click()
                    await page.get_by_label('App ID',exact=True).fill(body()['appId'])
                    await page.get_by_label('App Secret',exact=True).fill(body()['appSecret'])
                    await page.get_by_role('button',name='下一步',exact=True).click()
                await open_button.click()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_text('请确认已了解应用准备要求，再继续。',exact=True)).to_be_visible()
                await credentials()
                await page.get_by_label('允许使用的飞书用户 Open ID').fill('ou_userone001')
                await page.get_by_role('button',name='关闭飞书向导').click()
                assert (await db.one('SELECT count(*) AS count FROM channel_bindings'))['count']==0
                await open_button.click()
                await page.get_by_label('我已了解应用准备和发布要求').check()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_label('App Secret',exact=True)).to_have_value('')
                await page.get_by_label('App ID',exact=True).fill(body()['appId'])
                await page.get_by_label('App Secret',exact=True).fill(body()['appSecret'])
                await page.get_by_role('button',name='下一步',exact=True).click()
                await page.get_by_label('允许使用的飞书用户 Open ID').fill('*')
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_role('alert')).to_contain_text('不支持留空或通配符')
                await page.get_by_label('允许使用的飞书用户 Open ID').fill('ou_userone001\nou_usertwo002')
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_text('核对即将保存的配置',exact=True)).to_be_visible()
                assert body()['appSecret'] not in await page.locator('dialog').inner_text()
                # No credentials or drafts are written to browser storage.
                assert await page.evaluate('localStorage.length + sessionStorage.length')==0
                artifacts=Path(__file__).resolve().parents[1]/'docs/ui-feishu-wizard'
                artifacts.mkdir(exist_ok=True)
                await page.screenshot(path=str(artifacts/'review-desktop.png'),full_page=True)
                await page.get_by_role('button',name='上一步',exact=True).click()
                await expect(page.get_by_label('允许使用的飞书用户 Open ID')).to_have_value('ou_userone001\nou_usertwo002')
                await page.get_by_role('button',name='下一步',exact=True).click()
                await page.get_by_role('button',name='确认保存配置',exact=True).click()
                await expect(page.get_by_role('heading',name='飞书配置已保存',exact=True)).to_be_visible()
                row=await db.one('SELECT * FROM channel_bindings')
                encrypted=row['secret_ciphertext']
                assert body()['appSecret'] not in await page.content()
                await page.get_by_role('button',name='检查接入条件',exact=True).click()
                await expect(page.get_by_text('开始配置时核对飞书受控网络出口',exact=True)).to_be_visible()
                await expect(page.get_by_text('本次未向飞书发起连接，不校验凭据真实性。',exact=True)).to_be_visible()
                await page.screenshot(path=str(artifacts/'saved-desktop.png'),full_page=True)
                await page.set_viewport_size({'width':390,'height':844})
                await page.screenshot(path=str(artifacts/'saved-mobile.png'),full_page=True)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button',name='修改配置',exact=True).click()
                await page.get_by_label('我已了解应用准备和发布要求').check()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_label('保留已保存的 App Secret')).to_be_checked()
                await expect(page.get_by_label('App Secret',exact=True)).not_to_be_visible()
                await page.screenshot(path=str(artifacts/'credentials-mobile.png'),full_page=True)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button',name='下一步',exact=True).click()
                await page.get_by_label('私聊访问范围').select_option('all')
                await expect(page.get_by_label('群聊访问策略')).to_have_value('open')
                await expect(page.get_by_label('允许使用的飞书用户 Open ID')).to_have_count(0)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_label('配置应用到 Hermes 后启用此渠道').uncheck()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await page.get_by_role('button',name='确认保存配置',exact=True).click()
                await expect(page.get_by_role('heading',name='飞书配置已保存',exact=True)).to_be_visible()
                updated=await db.one('SELECT * FROM channel_bindings')
                assert updated['secret_ciphertext']==encrypted and not updated['desired_enabled']
                assert updated['allowed_users'] == [] and updated['group_policy'] == 'open'
                await page.get_by_role('button',name='修改配置',exact=True).click()
                await page.get_by_label('我已了解应用准备和发布要求').check()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await page.get_by_role('button',name='下一步',exact=True).click()
                await expect(page.get_by_label('私聊访问范围')).to_have_value('all')
                await expect(page.get_by_label('群聊访问策略')).to_have_value('open')
                await page.get_by_role('button',name='上一步',exact=True).click()
                await page.get_by_role('button',name='上一步',exact=True).click()
                await page.get_by_role('button',name='查看已保存配置',exact=True).click()
                await page.get_by_role('button',name='移除待应用配置',exact=True).click()
                await page.get_by_role('button',name='确认移除待应用配置',exact=True).click()
                await expect(page.get_by_role('heading',name='飞书接入向导',exact=True)).to_be_visible()
                assert (await db.one('SELECT secret_ciphertext FROM channel_bindings'))['secret_ciphertext'] is None
                assert errors==[]
            finally:await browser.close()
    finally:
        server.should_exit=True;await asyncio.wait_for(task,15);listener.close()


async def test_confirmed_profile_delete_scrubs_saved_feishu_credentials(app_client,credential_key):
    app,client,db,default,path,headers=await seed(app_client)
    child_id=uuid4();native='p-'+child_id.hex
    await db.query("""INSERT INTO profiles(id,owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace)
        VALUES($1,$2,'Feishu child','stopped','independent',1,'child',$2,$3,$4)""",[child_id,default['owner_id'],native,'/runtime/workspaces/'+native])
    path='/api/profiles/'+str(child_id)+'/channels/feishu'
    assert (await client.post(path,headers=headers,json=body())).status_code==200
    class Runtime:
        deleted=False
        fail=False
        async def call(self,payload):
            owner=str(default['owner_id'])
            if payload['op']=='list_users':return {'users':[{'user_id':owner,'container_id':'fixture','state':'ready'}],
                'runtimeIntegrationAllowed':True,'network':'none','limits':{'max_profiles':5,'max_named_profiles':4,'max_running':2,'max_users':16,'max_running_users':8}}
            if payload['op']=='status_user':return {'user_id':owner,'state':'ready','container_id':'fixture','container_present':True,'running':True,'volume_present':True}
            assert payload['op']=='profile'
            if payload['operation']=='delete':
                if self.fail:
                    from backend.runtime_client import RuntimeError
                    raise RuntimeError('CONTROLLER_TIMEOUT')
                self.deleted=True;return {'ok':True}
            assert payload['operation']=='list'
            names=['default']+([] if self.deleted else [native])
            return {'operation':'list','user_id':owner,'profiles':[{'name':name,'running':False,'enabled':False,'uncertain':False} for name in names],
                    'runtime_observations':[{'name':name,'state':'stopped','enabled':False} for name in names]}
    runtime=Runtime();app.state.worker.runtime=runtime
    request=await client.post('/api/profiles/'+str(child_id)+'/delete',headers={**headers,'Idempotency-Key':str(uuid4())},json={})
    assert request.status_code==200
    runtime.fail=True
    await app.state.worker.drain()
    assert (await db.one('SELECT secret_ciphertext FROM channel_bindings'))['secret_ciphertext'] is not None
    runtime.fail=False
    await db.query("UPDATE operations SET next_attempt_at=now() WHERE status='retry'")
    await app.state.worker.drain()
    row=await db.one('SELECT status,secret_ciphertext FROM channel_bindings')
    assert row=={'status':'removed','secret_ciphertext':None}
    assert (await client.get(path)).status_code==409


@pytest.mark.parametrize('policy', ['open', 'allowlist', 'disabled'])
async def test_all_users_and_group_policy_round_trip(app_client, credential_key, policy):
    _, client, db, profile, path, headers = await seed(app_client)
    original = await client.post(path, headers=headers, json=body())
    assert original.status_code == 200
    assert original.json()['binding']['groupPolicy'] == 'allowlist'
    encrypted = (await db.one('SELECT secret_ciphertext FROM channel_bindings'))['secret_ciphertext']
    payload = body(1, secretAction='keep', allowedUsers=[], groupPolicy=policy)
    payload.pop('appSecret')
    headers['Idempotency-Key'] = str(uuid4())
    saved = await client.post(path, headers=headers, json=payload)
    assert saved.status_code == 200, saved.text
    replay = await client.post(path, headers=headers, json=payload)
    assert replay.status_code == 200 and replay.json()['replayed']
    binding = (await client.get(path)).json()['binding']
    assert binding['allowedUsers'] == [] and binding['groupPolicy'] == policy
    assert binding['applicationStatus'] == 'pending'
    row = await db.one('SELECT secret_ciphertext,allowed_users,group_policy FROM channel_bindings')
    assert row == {'secret_ciphertext': encrypted, 'allowed_users': [], 'group_policy': policy}
    headers['Idempotency-Key'] = str(uuid4())
    restored = await client.post(path, headers=headers, json=body(2))
    assert restored.status_code == 200
    assert restored.json()['binding']['allowedUsers'] == body()['allowedUsers']
    assert restored.json()['binding']['groupPolicy'] == 'allowlist'
