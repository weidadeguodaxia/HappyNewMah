"""Unified Agent description: tenant identity, read-only publication and policy updates."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.environment import EnvironmentSync, snapshots
from backend.runtime_client import RuntimeClient, RuntimeError
from deployment.environment.contract import validate_policy

ROOT = Path(__file__).resolve().parents[1]


def policy(**changes):
    return {'sourceVersion':100, 'accountStatus':'active','role':'user','groupId':str(uuid4()),
            'authorizationVersion':1, 'groupPolicyVersion':1,
            'permissions':{'runCodex':True,'configureModels':True,'invokeModels':True}, **changes}


def extension(monkeypatch):
    from deployment.environment import contract
    from deployment.postgresql import host_postgresql
    monkeypatch.setitem(sys.modules,'environment_contract',contract)
    monkeypatch.setitem(sys.modules,'host_postgresql',host_postgresql)
    spec=importlib.util.spec_from_file_location('environment_test_host', ROOT/'deployment/environment/host_environment.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize('change', [
    {'password':'secret'}, {'sourceVersion':True}, {'sourceVersion':0}, {'role':'root'},
    {'accountStatus':'disabled'}, {'groupId':'../../other'},
    {'permissions':{'runCodex':True,'configureModels':True,'invokeModels':'yes'}},
    {'permissions':{'runCodex':True,'configureModels':True,'invokeModels':True,'sudo':True}},
])
def test_policy_strict_allowlist(change):
    with pytest.raises((ValueError, TypeError)): validate_policy(policy(**change))


@pytest.mark.parametrize('extra', [{'command':'id'}, {'user_id':'../../other'}, {'policy':{'password':'secret'}}])
async def test_transport_rejects_arbitrary_targets_and_secrets(extra):
    with pytest.raises(RuntimeError) as caught:
        await RuntimeClient('/missing').call({'op':'environment_sync','user_id':str(uuid4()),'policy':policy(),**extra})
    assert caught.value.code == 'INVALID_RUNTIME_TARGET'


def test_render_distinguishes_policy_actual_limits_and_database_permissions(monkeypatch):
    m=extension(monkeypatch)
    p=policy(permissions={'runCodex':True,'configureModels':False,'invokeModels':True})
    resources={'actual':{'cpuMillis':1500,'memoryMiB':1024},'limits':{'cpuMillis':2000,'memoryMiB':2048},'applied':False}
    text=m.render(str(uuid4()),p,resources,'DB guidance').decode()
    assert '| 配置 Codex 模型开关（组策略） | 不允许 |' in text
    assert '| 应用 Codex 模型（同时需要上述三项） | 不允许 |' in text
    assert '| 在平台管理自己的模型厂商配置 | 允许 |' in text
    assert '实际 CPU：1.5 核' in text and '目标 CPU：2 核' in text and '待管理员核对' in text
    assert '不会因关闭模型调用而自动撤销数据库账号' in text
    assert 'network=none' in text and '没有逐用户硬盘硬配额' in text
    assert 'DB guidance' in text and 'ENVIRONMENT.md' in text


def test_unknown_policy_is_not_reported_as_authorized(monkeypatch):
    text=extension(monkeypatch).render(str(uuid4()),None,None,'db').decode()
    assert '权限尚未同步：未知' in text and '| 有效权限 |' not in text


class HostError(Exception):
    def __init__(self, code, *_): self.code=code


def fail(code, *_): raise HostError(code)


def host(monkeypatch,tmp_path):
    m=extension(monkeypatch);m.POLICIES=tmp_path/'policies'
    class Base:
        def validate_request(self, request): raise HostError('invalid_request')
        def dispatch(self, request): return {'existing':True}
    checks=[]
    module=SimpleNamespace(Controller=Base,fail=fail,canonical_uuid=lambda v:str(__import__('uuid').UUID(v)),
                           secure_path=lambda *a,**k:checks.append(a[0]))
    m.install(module);h=module.Controller()
    h.refresh_description=lambda _:True
    return h,m,checks


def test_host_rejects_stale_snapshot_and_owner_cache_isolation(monkeypatch,tmp_path):
    h,m,checks=host(monkeypatch,tmp_path)
    a,b=str(uuid4()),str(uuid4());p=policy()
    request={'op':'environment_sync','user_id':a,'policy':p}
    h.validate_request(request);assert h.dispatch(request)['descriptionAvailable']
    assert json.loads((m.POLICIES/(a+'.json')).read_bytes())==p
    newer=dict(p,sourceVersion=101,permissions={'runCodex':False,'configureModels':False,'invokeModels':False})
    h.dispatch(dict(request,policy=newer))
    with pytest.raises(HostError) as e:h.dispatch(request)
    assert e.value.code=='environment_conflict'
    with pytest.raises(HostError):h.dispatch(dict(request,policy=dict(newer,role='admin')))
    h.dispatch(dict(request,user_id=b))
    assert json.loads((m.POLICIES/(a+'.json')).read_bytes())==newer
    assert json.loads((m.POLICIES/(b+'.json')).read_bytes())==p
    assert (m.POLICIES/(a+'.json')).stat().st_mode & 0o777 == 0o600


def test_atomic_description_readonly_and_compatibility_alias(monkeypatch,tmp_path):
    m=extension(monkeypatch)
    (tmp_path/'README.md').write_text('old')
    p=policy();owner=str(uuid4())
    monkeypatch.setattr(m,'read_policy',lambda *_:p)
    # Installed host module and reviewed DB guidance are siblings.
    original=m.Path
    class Guidance:
        def with_name(self,_):return SimpleNamespace(read_text=lambda:'DB instructions without secrets')
    monkeypatch.setattr(m,'Path',lambda value:Guidance() if str(value)==m.__file__ else original(value))
    class Base: pass
    module=SimpleNamespace(Controller=Base)
    m.install(module)
    h=module.Controller();h.load=lambda _:{};h.resource_view=lambda _:{'limits':{'cpuMillis':2000,'memoryMiB':2048},'actual':None,'applied':False}
    db=h.databases();db.write_instructions(tmp_path,{'owner':owner})
    assert (tmp_path/'README.md').is_symlink() and (tmp_path/'README.md').readlink()==Path('ENVIRONMENT.md')
    assert (tmp_path/'README.md').read_bytes()==(tmp_path/'ENVIRONMENT.md').read_bytes()
    stat=(tmp_path/'ENVIRONMENT.md').stat()
    assert stat.st_uid==0 and stat.st_mode & 0o777==0o444
    # Updating replaces a compromised final symlink, never writes its target.
    victim=tmp_path/'victim';victim.write_text('untouched')
    (tmp_path/'ENVIRONMENT.md').unlink();(tmp_path/'ENVIRONMENT.md').symlink_to(victim)
    db.write_instructions(tmp_path,{'owner':owner})
    assert victim.read_text()=='untouched' and not (tmp_path/'ENVIRONMENT.md').is_symlink()


async def test_database_snapshot_tracks_group_switch_revocation_and_disable(app_client):
    app,_,admin,_=app_client;db=app.state.db
    rows=await snapshots(db,str(admin['id']));p=rows[0][1]
    assert 'password_hash' not in json.dumps(p) and set(p['permissions'])=={'runCodex','configureModels','invokeModels'}
    group=await db.one("INSERT INTO user_groups(name,profile_limit,permissions) SELECT 'Restricted',profile_limit,permissions || '{\"startProfile\":false,\"editProfile\":false}'::jsonb FROM user_groups WHERE id=$1 RETURNING id",[admin['group_id']])
    await db.query('UPDATE users SET group_id=$2 WHERE id=$1',[admin['id'],group['id']])
    changed=(await snapshots(db,str(admin['id'])))[0][1]
    assert changed['groupId']==str(group['id']) and not changed['permissions']['runCodex'] and not changed['permissions']['configureModels']
    await db.query("UPDATE users SET status='disabled' WHERE id=$1",[admin['id']])
    disabled=(await snapshots(db,str(admin['id'])))[0][1]
    assert not any(disabled['permissions'].values())


async def test_admin_policy_commit_wakes_sync_and_unauthorized_writes_do_not(app_client):
    app,client,admin,password=app_client
    env=app.state.environment
    login=await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':admin['username'],'password':password})
    headers={'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken']}
    group=await app.state.db.one('SELECT * FROM user_groups WHERE id=$1',[admin['group_id']])
    url='/api/admin/groups/'+str(group['id'])
    assert (await client.patch(url,json={'name':group['name']})).status_code==403
    assert not env.wake.is_set()
    changed=await client.patch(url,headers=headers,json={'permissions':dict(group['permissions'],editProfile=False)})
    assert changed.status_code==200 and env.wake.is_set()
    current=(await snapshots(app.state.db,str(admin['id'])))[0][1]
    assert not current['permissions']['configureModels']
    assert current['groupPolicyVersion']==group['policy_version']+1


async def test_failed_user_does_not_block_other_users_and_retries(app_client):
    app,_,admin,_=app_client;db=app.state.db
    other=await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'env_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id",[admin['id']])
    class Runtime:
        fail=True;calls=[]
        async def call(self,payload):
            self.calls.append(payload)
            if self.fail and payload['user_id']==str(admin['id']):raise RuntimeError('CONTROLLER_UNAVAILABLE')
            return {'user_id':payload['user_id'],'policyVersion':payload['policy']['sourceVersion']}
    runtime=Runtime();sync=EnvironmentSync(db,runtime)
    await sync.sync();assert len(runtime.calls)==2
    runtime.fail=False;await sync.sync();assert len(runtime.calls)==4
    assert any(c['user_id']==str(other['id']) for c in runtime.calls)
    await sync.before_create({'owner_id':admin['id']});assert runtime.calls[-1]['user_id']==str(admin['id'])


async def test_retry_loop_wakes_and_cancels_cleanly():
    sync=EnvironmentSync(None,None,interval=60)
    calls=[];observed=asyncio.Event()
    async def execute():calls.append(1);observed.set()
    sync.sync=execute;sync.start();await asyncio.wait_for(observed.wait(),1)
    observed.clear();sync.wake.set();await asyncio.wait_for(observed.wait(),1)
    await sync.close();assert len(calls)==2 and sync.task.done()
