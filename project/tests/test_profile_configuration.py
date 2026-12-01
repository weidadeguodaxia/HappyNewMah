"""Real native files + pinned broker methods, never Docker or real user runtimes."""
import asyncio
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest

from backend.runtime import RuntimeWorker
from backend.runtime_client import RuntimeError, RuntimeClient
from backend.configuration import configuration_view

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / 'test/fixtures/configuration-baseline'
REFERENCE = ROOT / 'docs/deployment-reference/controller/controller-installed-20261028T055118Z-a94257e0a1c2'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def modules(tmp_path_factory):
    staging = load_module('configuration_staging', ROOT / 'scripts/stage-profile-configuration.py')
    output = tmp_path_factory.mktemp('p2-extensions') / 'build'
    manifest = staging.stage(BASELINE, output)
    assert manifest['installed'] is False
    sys.path.insert(0, str(REFERENCE))
    native = load_module('configuration_native', output / 'runtime_profiles.py')
    host = load_module('configuration_host', output / 'host_controller.py')
    return native, host, staging


@pytest.fixture
def native(modules, tmp_path):
    return modules[0].Supervisor(tmp_path / 'runtime')


def view(native, profile='default'):
    result = native.handle({'action': 'configuration', 'profile': profile})
    assert result['ok'], result
    return result['configuration']


def patch(native, *, profile='default', revision=None, maximum=4096, operation=None, **extra):
    return native.handle({'action': 'configure_managed', 'profile': profile,
        'expected_revision': revision or view(native, profile)['revision'], 'max_tokens': maximum,
        'operation_id': operation or str(uuid4()), **extra})


def bootstrap(native, **extra):
    result = patch(native, model='controlled-alias', token='T' * 64, port=19000, **extra)
    assert result['ok'], result
    return result['configuration']


@pytest.mark.parametrize('seed_config', [False, True])
def test_native_create_seed_can_be_configured_after_restart(native, modules, monkeypatch, seed_config):
    child = 'p-' + uuid4().hex
    # Reproduce Hermes: fresh profiles contain a placeholder .env and may
    # inherit the default model in YAML. The native create itself is mocked;
    # the real extension records files, validates them and performs setup.
    def create(self, args):
        home = self.profile_home(args[2]); home.mkdir()
        (home / '.env').write_bytes(b'# empty credentials\n')
        if seed_config:
            (home / 'config.yaml').write_bytes(b'model:\n  default: inherited-alias\n')
    monkeypatch.setattr(type(native).__mro__[1], '_native', create)
    result = native.handle({'action': 'create', 'profile': child})
    assert result['ok'], result
    restarted = modules[0].Supervisor(native.root)
    initial = view(restarted, child)
    assert initial['editable'] and not initial['configured']
    applied = patch(restarted, profile=child, model='controlled-alias', token='T'*64, port=19001)
    assert applied['ok'], applied
    assert applied['configuration']['configured']
    assert applied['configuration']['apiPort'] == 19001
    assert 'T'*64 not in json.dumps(applied)


@pytest.mark.parametrize('damage', ['config', 'env', 'missing', 'marker', 'no_marker'])
def test_native_seed_changed_or_unproven_requires_recovery(native, monkeypatch, damage):
    child = 'p-' + uuid4().hex
    def create(self, args):
        home = self.profile_home(args[2]); home.mkdir()
        (home / 'config.yaml').write_bytes(b'model:\n  default: inherited-alias\n')
        (home / '.env').write_bytes(b'# empty credentials\n')
    monkeypatch.setattr(type(native).__mro__[1], '_native', create)
    assert native.handle({'action': 'create', 'profile': child})['ok']
    home = native.profile_home(child)
    if damage == 'config':
        (home / 'config.yaml').write_bytes(b'model: user-edited\n')
    elif damage == 'env':
        (home / '.env').write_bytes(b'PRIVATE_KEY=user-edited\n')
    elif damage == 'missing':
        (home / '.env').unlink()
    elif damage == 'marker':
        (home / '.hm-initial-configuration.json').write_bytes(b'{broken')
    else:
        (home / '.hm-initial-configuration.json').unlink()
    before = {p.name: p.read_bytes() for p in home.iterdir() if p.is_file()}
    current = view(native, child)
    assert not current['editable'] and current['reason'] == 'CONFIGURATION_RECOVERY_REQUIRED'
    assert patch(native, profile=child, model='controlled-alias', token='T'*64, port=19001)['code'] == 'CONFIGURATION_RECOVERY_REQUIRED'
    assert {p.name: p.read_bytes() for p in home.iterdir() if p.is_file()} == before


def test_native_bootstrap_preserves_credentials_and_all_unedited_fields(native, modules):
    initial = view(native)
    assert not initial['configured'] and initial['editable']
    bootstrap(native)
    home = native.profile_home('default')
    config = json.loads((home / 'config.yaml').read_bytes())
    config['channels'] = {'example': {'secret': 'channel-secret', 'allow': ['user-a']}}
    config['other'] = {'arbitrary': ['keep', 17]}
    (home / 'config.yaml').write_text(json.dumps(config))
    # Preserve comments, quote style and even env fields the web never knows.
    env = (home / '.env').read_bytes() + b"# keep comments\nPRIVATE_SECRET='private-secret'\n"
    (home / '.env').write_bytes(env)
    native.records['default']['enabled'] = True
    native._save()
    before = copy.deepcopy(config)
    result = patch(native, maximum=12345)
    assert result['ok']
    after = json.loads((home / 'config.yaml').read_bytes())
    before['model']['max_tokens'] = 12345
    assert after == before
    assert (home / '.env').read_bytes() == env
    assert native.records['default'] == {'configured': True, 'enabled': True}
    assert result['configuration']['apiPort'] == 19000
    assert all(secret not in json.dumps(result) for secret in ('private-secret', 'channel-secret', 'T' * 64, 'API_SERVER_KEY'))
    restarted = modules[0].Supervisor(native.root)
    assert view(restarted)['revision'] == result['configuration']['revision']


def test_lost_ack_is_idempotent_after_restart_and_stale_edit_is_rejected(native, modules):
    original = view(native)['revision']
    operation = str(uuid4())
    result = bootstrap(native, revision=original, operation=operation)
    home = native.profile_home('default')
    env = (home / '.env').read_bytes()
    restarted = modules[0].Supervisor(native.root)
    repeated = patch(restarted, revision=original, operation=operation, model='controlled-alias', token='T' * 64, port=19000)
    assert repeated['ok'] and repeated['configuration']['revision'] == result['revision']
    assert (home / '.env').read_bytes() == env
    assert patch(restarted, revision=original)['code'] == 'CONFIGURATION_CONFLICT'
    assert patch(restarted, revision=original, operation=operation, maximum=8192)['code'] == 'CONFIGURATION_IDEMPOTENCY_CONFLICT'


def test_running_profiles_reject_configuration(native):
    bootstrap(native)
    # A live fake process is enough to exercise the actual mutation guard.
    class Live:
        def poll(self): return None
    native.processes['default'] = Live()
    assert patch(native)['code'] == 'CONFIGURATION_REQUIRES_STOPPED'


@pytest.mark.parametrize('damage', ['missing_env', 'yaml', 'invalid_model', 'partial_metadata', 'symlink'])
def test_unsupported_partial_and_symlink_configurations_never_get_overwritten(native, tmp_path, damage):
    bootstrap(native)
    home = native.profile_home('default')
    if damage == 'missing_env':
        (home / '.env').unlink()
    elif damage == 'yaml':
        (home / 'config.yaml').write_text('model:\n  default: preserve-me\n')
    elif damage == 'invalid_model':
        (home / 'config.yaml').write_text(json.dumps({'model': 'legacy-string'}))
    elif damage == 'partial_metadata':
        native.records['default']['configured'] = False
    else:
        target = tmp_path / 'outside'
        target.write_text('do-not-touch')
        (home / 'config.yaml').unlink()
        (home / 'config.yaml').symlink_to(target)
    before = (home / 'config.yaml').read_bytes()
    if damage == 'symlink':
        result = native.handle({'action': 'configure_managed', 'profile': 'default', 'expected_revision': 'a'*64,
                                'operation_id': str(uuid4()), 'max_tokens': 2048})
        assert result['code'] == 'CONFIGURATION_UNAVAILABLE'
    else:
        assert view(native)['editable'] is False
        assert not patch(native)['ok']
    assert (home / 'config.yaml').read_bytes() == before


def test_write_failure_rolls_back_both_files_and_metadata(native, modules, monkeypatch):
    bootstrap(native)
    home = native.profile_home('default')
    original = view(native)
    files = [(home / name).read_bytes() for name in ('config.yaml', '.env')]
    write = modules[0].atomic_write
    failed = False
    def fail_once(path, data):
        nonlocal failed
        if Path(path).name == '.env' and not failed:
            failed = True
            raise OSError('injected failure with secret text')
        return write(path, data)
    monkeypatch.setattr(modules[0], 'atomic_write', fail_once)
    result = patch(native, maximum=11111)
    assert result == {'ok': False, 'code': 'CONFIGURATION_UNAVAILABLE'}
    assert [(home / name).read_bytes() for name in ('config.yaml', '.env')] == files
    assert view(native) == original


def test_json_serialization_growth_cannot_write_an_unreadable_configuration(native, modules, monkeypatch):
    bootstrap(native)
    home = native.profile_home('default')
    config = json.loads((home/'config.yaml').read_bytes())
    config['unrelated'] = '汉' * 1000
    original = json.dumps(config, ensure_ascii=False).encode()
    (home/'config.yaml').write_bytes(original)
    monkeypatch.setattr(modules[0], 'MAX_STATE', 4000)
    assert view(native)['editable']
    assert patch(native)['code'] == 'CONFIGURATION_FORMAT_UNSUPPORTED'
    assert (home/'config.yaml').read_bytes() == original


@pytest.fixture
def broker(modules, native, tmp_path):
    module = modules[1]
    host = module.Controller.__new__(module.Controller)
    host.config = {'online_enabled': True, 'model_proxy_enabled': True, 'model': 'controlled-alias', 'max_users':16, 'max_running_users':8}
    owner = str(uuid4())
    rec = {'user_id': owner, 'state': 'ready', 'container_id': 'c'*64, 'proxy_enabled': True,
           'profiles': {'default': {'running':False,'enabled':False,'uncertain':False}}}
    host.root = tmp_path / 'registry'; host.root.mkdir(mode=0o700)
    host.load = lambda uid: copy.deepcopy(rec) if uid == owner else module.fail('not_registered', 'Unknown user')
    host.owned = lambda rec, kind: {'State': {'Running': True}}
    host.save = lambda value: (rec.clear(), rec.update(copy.deepcopy(value)))
    host.register_proxy = lambda uid: 'T'*64
    class Docker:
        calls = []
        def run(self, args, data):
            self.calls.append((args, data))
            result = native.handle(json.loads(data))
            return (0 if result['ok'] else 1), json.dumps(result).encode(), b''
    host.docker = Docker()
    return host, owner, rec


def broker_call(broker, op, **extra):
    host, owner, _ = broker
    req = {'op': op, 'user_id': owner, 'profile': 'default', **extra}
    host.validate_request(req)
    return host.dispatch(req)


def test_broker_initializes_default_and_children_without_reusing_existing_api_ports(broker, native, modules):
    # Legacy/manual default configuration has no bootstrap registry entry.
    bootstrap(native)
    host, owner, rec = broker
    child = 'p-' + uuid4().hex
    native.profile_home(child).mkdir()
    native._paths(child)
    rec['profiles'][child] = {'running': False, 'enabled': False, 'uncertain':False}
    request = {'op':'configure_profile','user_id':owner,'profile':child,'expected_revision':view(native, child)['revision'],
               'operation_id':str(uuid4()),'max_tokens':7777}
    host.validate_request(request)
    response = host.dispatch(request)
    assert response['configuration']['maxTokens'] == 7777
    assert response['configuration']['apiPort'] == 19001
    assert rec['bootstrap'][child] == {'port':19001,'state':'ready'}
    assert not any(secret in json.dumps(response) for secret in ('T'*64, 'API_SERVER_KEY'))
    assert all(args[:5] == ['exec','-i','--user','10000:10000','c'*64] for args, _ in host.docker.calls)
    # Run the actual pinned registry loader with only its filesystem security
    # precheck replaced (test directories are not root-owned on all machines).
    name, volume = host.names(owner)
    record = {**copy.deepcopy(rec), 'name':name,'volume':volume,'instance':str(uuid4()),'helper_id':None,
              'image':'sha256:'+'a'*64,'volume_created':True}
    host.storage_root = None
    path = host.root / (owner+'.json'); path.write_text(json.dumps(record)); path.chmod(0o600)
    original = modules[1].secure_path
    try:
        modules[1].secure_path = lambda *a, **kw: None
        assert modules[1].Controller.load(host, owner)['bootstrap'][child]['port'] == 19001
    finally:
        modules[1].secure_path = original


def test_broker_errors_are_structured_and_targets_are_fixed(broker, native, modules):
    initial = broker_call(broker, 'profile_configuration')['configuration']
    result = broker_call(broker, 'configure_profile', expected_revision=initial['revision'], operation_id=str(uuid4()), max_tokens=5000)
    assert result['configuration']['configured']
    with pytest.raises(modules[1].ControlError) as error:
        broker_call(broker, 'configure_profile', expected_revision=initial['revision'], operation_id=str(uuid4()), max_tokens=6000)
    assert error.value.code == 'configuration_conflict'
    host, owner, _ = broker
    for extra in [{'profile':'../other'}, {'profile':'p'+'a'*32}, {'config':{}}, {'env':{}}]:
        with pytest.raises(modules[1].ControlError):
            host.validate_request({'op':'profile_configuration','user_id':owner,'profile':'default',**extra})


def test_stage_checks_exact_baselines_and_refuses_overwrite(modules, tmp_path):
    staging = modules[2]
    output = tmp_path / 'staged'
    staging.stage(BASELINE, output)
    with pytest.raises(ValueError): staging.stage(BASELINE, output)
    source = tmp_path / 'wrong'; source.mkdir()
    for name in staging.BASELINES:
        (source/name).write_bytes((BASELINE/name).read_bytes()+b'\n')
    with pytest.raises(ValueError): staging.stage(source, tmp_path/'unused')
    assert not (tmp_path/'unused').exists()


class PlatformRuntime:
    def __init__(self, broker, native):
        self.broker, self.native, self.calls = broker, native, []
        self.timeout_after_apply = False
        self.on_read = None
    async def call(self, payload):
        self.calls.append(copy.deepcopy(payload))
        host, owner, _ = self.broker
        if payload['op'] == 'list_users':
            return {'ok':True,'users':[{'user_id':owner,'container_id':'fixture','state':'ready'}], **host.policy()}
        assert payload['user_id'] == owner
        if payload['op'] == 'status_user':
            return {'ok':True,'user_id':owner,'state':'ready','container_id':'fixture','container_present':True,'running':True,'volume_present':True}
        if payload['op'] == 'profile':
            assert payload['operation'] == 'list'
            return {'ok':True,'user_id':owner,'operation':'list',
                    'profiles':[{'name':'default','running':False,'enabled':False,'uncertain':False}],
                    'runtime_observations':[self.native._status('default')]}
        try:
            host.validate_request(payload)
            result = {'ok':True, **host.dispatch(payload)}
        except Exception as error:
            raise RuntimeError('HOST_' + getattr(error,'code','configuration_unavailable').upper()) from None
        if payload['op'] == 'configure_profile' and self.timeout_after_apply:
            self.timeout_after_apply = False
            raise RuntimeError('CONTROLLER_TIMEOUT')
        if payload['op'] == 'profile_configuration' and self.on_read:
            await self.on_read()
        return result


async def platform(app_client, broker, native):
    app, client, admin, password = app_client
    host, _, rec = broker
    owner = str(admin['id']); rec['user_id'] = owner
    host.load = lambda uid: copy.deepcopy(rec) if uid == owner else (_ for _ in ()).throw(ValueError())
    broker = (host, owner, rec)
    runtime = PlatformRuntime(broker, native)
    app.state.worker.runtime = runtime
    db = app.state.db
    await db.query('INSERT INTO user_runtimes(owner_id,capabilities) VALUES($1,$2)', [owner, {'profileConfigurationVersion':1}])
    row = await db.one("INSERT INTO profiles(owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace) VALUES($1,'配置验收','stopped','independent',1,'default',$1,'default','/runtime/workspaces/default') RETURNING id",[owner])
    login = await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':admin['username'],'password':password})
    headers = {'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken']}
    await db.query('INSERT INTO user_model_settings(owner_id,routing_active) VALUES($1,true)', [owner])
    return app, client, db, runtime, '/api/profiles/'+str(row['id']), headers


async def test_configuration_api_worker_and_restarted_retry_preserve_secrets(app_client, broker, native):
    app, client, db, runtime, path, headers = await platform(app_client,broker,native)
    initial = (await client.get(path+'/configuration')).json()['configuration']
    assert set(initial) == {'configured','editable','revision','maxTokens','reason','modelOptions'}
    body = {'expectedRevision':initial['revision'],'maxTokens':6000,'modelSelection':{'mode':'auto'}}
    headers['Idempotency-Key'] = str(uuid4())
    runtime.timeout_after_apply = True
    response = await client.post(path+'/configure',headers=headers,json=body)
    assert response.status_code == 200, response.text
    operation = response.json()['operation']['id']
    assert not any(p['op']=='configure_profile' for p in runtime.calls), 'HTTP must only enqueue'
    await app.state.worker.drain()
    row = await db.one('SELECT * FROM operations WHERE id=$1',[operation])
    assert row['status'] == 'retry' and row['last_error']=='CONTROLLER_TIMEOUT'
    env = (native.profile_home('default')/'.env').read_bytes()
    restarted = RuntimeWorker(db,runtime)
    await db.query('UPDATE operations SET next_attempt_at=now() WHERE id=$1',[operation])
    await asyncio.gather(app.state.worker.drain(),restarted.drain())
    await restarted.close()
    row = await db.one('SELECT * FROM operations WHERE id=$1',[operation])
    assert row['status'] == 'succeeded'
    assert (native.profile_home('default')/'.env').read_bytes() == env
    repeated = await client.post(path+'/configure',headers=headers,json=body)
    assert repeated.json()['replayed'] and repeated.json()['operation']['id']==operation
    conflict = await client.post(path+'/configure',headers=headers,json={**body,'maxTokens':7000})
    assert conflict.json()['error']['code']=='IDEMPOTENCY_CONFLICT'
    all_rows = await db.query('SELECT input FROM operations')
    audits = await db.query('SELECT details FROM audit_events')
    assert all(secret not in json.dumps(all_rows+audits) for secret in ('T'*64,'API_SERVER_KEY'))
    assert row['input'] == body
    headers['Idempotency-Key'] = str(uuid4())
    stale = await client.post(path+'/configure',headers=headers,json=body)
    await app.state.worker.drain()
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[stale.json()['operation']['id']])) == {'status':'failed','last_error':'HOST_CONFIGURATION_CONFLICT'}


async def test_configuration_authorization_revocation_and_invalid_inputs(app_client, broker, native):
    app, client, db, runtime, path, headers = await platform(app_client,broker,native)
    initial = (await client.get(path+'/configuration')).json()['configuration']
    for body in [{'expectedRevision':initial['revision'],'maxTokens':True}, {'expectedRevision':'bad','maxTokens':1},
                 {'expectedRevision':initial['revision'],'maxTokens':8192,'config':{'secret':'no'}}]:
        response = await client.post(path+'/configure',headers={**headers,'Idempotency-Key':str(uuid4())},json=body)
        assert response.status_code==400
    # Convert to an ordinary user in the same active session for ownership and
    # group permission checks. Production role mutations revoke the session.
    actor = (await client.get('/api/session')).json()['user']
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'config_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id",[actor['id']])
    await db.query("UPDATE users SET role='user' WHERE id=$1",[actor['id']])
    stranger = await db.one("INSERT INTO profiles(owner_id,display_name,memory_mode,memory_version) VALUES($1,'Other','independent',1) RETURNING id",[other['id']])
    assert (await client.get('/api/profiles/'+str(stranger['id'])+'/configuration')).status_code==404
    response = await client.post(path+'/configure',headers={**headers,'Idempotency-Key':str(uuid4())},json={'expectedRevision':initial['revision'],'maxTokens':9000,'modelSelection':{'mode':'auto'}})
    assert response.status_code==200
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{editProfile}','false') WHERE id=$1",[actor['groupId']])
    await app.state.worker.drain()
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[response.json()['operation']['id']]))=={'status':'failed','last_error':'PERMISSION_DENIED'}
    assert not any(p['op']=='configure_profile' for p in runtime.calls)
    assert (await client.get(path+'/configuration')).status_code==403


async def test_reads_recheck_authorization_after_host_io(app_client,broker,native):
    app, client, db, runtime, path, headers = await platform(app_client,broker,native)
    async def disable():
        await db.query("UPDATE users SET status='disabled'")
    runtime.on_read=disable
    result=await client.get(path+'/configuration')
    assert result.status_code==403 and 'configuration' not in result.json()


async def test_start_requires_configuration_without_calling_native_start(app_client, broker, native):
    app, client, db, runtime, path, headers = await platform(app_client, broker, native)
    result = await client.post(path + '/start', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={})
    assert result.status_code == 200
    await app.state.worker.drain()
    row = await db.one('SELECT status,last_error FROM operations WHERE id=$1', [result.json()['operation']['id']])
    assert row == {'status': 'failed', 'last_error': 'PROFILE_CONFIGURATION_REQUIRED'}
    assert any(p['op'] == 'profile_configuration' for p in runtime.calls)
    assert not any(p.get('operation') == 'start' for p in runtime.calls)


async def test_configuration_worker_obeys_actual_state_and_old_host_capabilities(app_client,broker,native):
    app, client, db, runtime, path, headers = await platform(app_client,broker,native)
    initial = (await client.get(path+'/configuration')).json()['configuration']
    async def submit():
        response = await client.post(path+'/configure',headers={**headers,'Idempotency-Key':str(uuid4())},
            json={'expectedRevision':initial['revision'],'maxTokens':4321,'modelSelection':{'mode':'auto'}})
        assert response.status_code==200
        return response.json()['operation']['id']
    class Live:
        pid=123
        def poll(self): return None
    native.processes['default']=Live()
    operation=await submit()
    await app.state.worker.drain()
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[operation]))=={'status':'failed','last_error':'CONFIGURATION_REQUIRES_STOPPED'}
    native.processes.clear()
    host=runtime.broker[0]
    policy=host.policy
    host.policy=lambda:{key:value for key,value in policy().items() if key!='profileConfigurationVersion'}
    operation=await submit()
    await app.state.worker.drain()
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[operation]))=={'status':'failed','last_error':'CONFIGURATION_UNSUPPORTED'}
    assert not any(p['op']=='configure_profile' for p in runtime.calls)


def test_projection_rejects_wrong_owner_and_malformed_data_without_returning_secrets():
    owner=str(uuid4())
    data={'user_id':owner,'profile':'default','profileConfigurationVersion':1,'configuration':{
        'version':1,'name':'default','configured':True,'editable':True,'revision':'a'*64,
        'maxTokens':8192,'reason':None,'config':{'api_key':'NEVER_RETURN'},'env':{'KEY':'NEVER_RETURN'}}}
    assert 'NEVER_RETURN' not in json.dumps(configuration_view(data,owner,'default'))
    for value in [dict(data,user_id=str(uuid4())),dict(data,profileConfigurationVersion=True),
                  dict(data,configuration={**data['configuration'],'maxTokens':True}),
                  dict(data,configuration={key:value for key,value in data['configuration'].items() if key!='reason'})]:
        with pytest.raises(RuntimeError): configuration_view(value,owner,'default')


async def test_configuration_transport_rejects_credentials_and_arbitrary_targets(tmp_path):
    path=str(tmp_path/'socket')
    received=[]
    async def handle(reader,writer):
        received.append(json.loads(await reader.readline()))
        writer.write(b'{"ok":true}\n'); await writer.drain(); writer.close(); await writer.wait_closed()
    server=await asyncio.start_unix_server(handle,path=path)
    payload={'op':'configure_profile','user_id':str(uuid4()),'profile':'default','operation_id':str(uuid4()),'expected_revision':'a'*64,'max_tokens':8192}
    async with server:
        client=RuntimeClient(path)
        assert await client.call(payload)=={'ok':True}
        for bad in [{**payload,'config':{}},{**payload,'env':{}},{**payload,'profile':'../x'},{**payload,'max_tokens':False}]:
            with pytest.raises(RuntimeError): await client.call(bad)
    assert received==[payload]


@pytest.mark.browser
async def test_react_configuration_form_submits_and_reads_back_with_mobile_layout(app_client, broker, native):
    import socket
    import uvicorn
    from playwright.async_api import async_playwright, expect
    from backend.app import create_app
    from backend.db import Database
    _, _, db, runtime, _, _ = await platform(app_client, broker, native)
    _, _, admin, password = app_client
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_app(Database(schema=db.schema), origin=base, runtime_enabled=True, runtime=runtime),
                                          log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started: break
            if task.done(): await task
            await asyncio.sleep(.01)
        else: raise AssertionError('Browser fixture server did not start')
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width':1440,'height':1000})
                errors=[]
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(admin['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button',name='进入工作台').click()
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click()
                await expect(page.get_by_text('尚未配置。首次保存后可单独启动 Gateway。',exact=True)).to_be_visible()
                await page.get_by_label('模型最大输出 Token').fill('12345')
                await page.get_by_role('button',name='保存',exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click(timeout=10000)
                await expect(page.get_by_label('模型最大输出 Token')).to_have_value('12345')
                assert 'T'*64 not in await page.content()
                artifacts = ROOT/'docs/ui-assistant-model-selection'
                artifacts.mkdir(exist_ok=True)
                await page.screenshot(path=str(artifacts/'desktop.png'),full_page=True)
                await page.get_by_label('模型最大输出 Token').fill('23456')
                await page.get_by_role('button',name='保存',exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click(timeout=10000)
                await expect(page.get_by_label('模型最大输出 Token')).to_have_value('23456')
                await page.set_viewport_size({'width':390,'height':844})
                await page.screenshot(path=str(artifacts/'mobile.png'),full_page=True)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button',name='关闭对话框').click()
                # Turning off the queue requires an explicit fixed model.
                await db.query('UPDATE user_model_settings SET routing_active=false')
                provider = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','UI provider','https://example.com/v1','test-ciphertext',$2::jsonb) RETURNING id", [admin['id'], '["model-a","model-b"]'])
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click()
                await expect(page.get_by_text('原自动调用已不可用，请指定模型或重新开启个人模型队列。',exact=True)).to_be_visible()
                select = page.get_by_role('dialog').get_by_role('combobox')
                await expect(select).to_have_value('')
                assert await select.locator('option[value="auto"]').count() == 0
                await expect(page.get_by_role('button',name='保存',exact=True)).to_be_disabled()
                choice = json.dumps([str(provider['id']), 'model-b'],separators=(',', ':'))
                await select.select_option(choice)
                await expect(page.get_by_role('button',name='保存',exact=True)).to_be_enabled()
                await select.focus()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.screenshot(path=str(artifacts/'mobile-fixed.png'),full_page=True)
                await page.get_by_role('button',name='保存',exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click(timeout=10000)
                await expect(page.get_by_role('dialog').get_by_role('combobox')).to_have_value(choice)
                await page.get_by_role('button',name='关闭对话框').click()
                await db.query('UPDATE model_providers SET enabled=false')
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click()
                await expect(page.get_by_role('dialog').get_by_role('combobox')).to_have_value(choice)
                await expect(page.get_by_role('button',name='保存',exact=True)).to_be_disabled()
                await expect(page.get_by_text('暂无可用模型，请先添加并启用厂商配置。',exact=True)).to_be_visible()
                await page.get_by_role('button',name='关闭对话框').click()
                # A running Profile can inspect its projection but cannot submit.
                await db.query("UPDATE profiles SET status='running' WHERE kind='default'")
                await page.reload()
                await page.get_by_role('button',name='编辑配置验收配置',exact=True).click()
                await expect(page.get_by_role('button',name='保存',exact=True)).to_be_disabled()
                await expect(page.get_by_text('请先停止 Gateway，再保存配置。',exact=True)).to_be_visible()
                assert errors == []
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task,15)
        listener.close()


async def test_selection_required_auto_disabled_fixed_apply_and_catalog_ownership(app_client, broker, native):
    app, client, db, runtime, path, headers = await platform(app_client, broker, native)
    owner = app_client[2]['id']
    await db.query('UPDATE user_model_settings SET routing_active=false WHERE owner_id=$1', [owner])
    provider = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','Owner catalog','https://example.com/v1','encrypted',$2::jsonb) RETURNING id", [owner, '["model-a","model-b"]'])
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'foreign_catalog','Foreign',password_hash,group_id FROM users WHERE id=$1 RETURNING id", [owner])
    foreign = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','Foreign catalog','https://example.com/v1','encrypted',$2::jsonb) RETURNING id", [other['id'], '["foreign-model"]'])
    initial = (await client.get(path+'/configuration')).json()['configuration']
    assert 'Foreign catalog' not in json.dumps(initial)
    assert initial['modelOptions']['routingActive'] is False
    assert initial['modelOptions']['choices'][0]['model'] == 'model-a'
    async def submit(selection=None):
        body = {'expectedRevision': initial['revision'], 'maxTokens': 4096}
        if selection is not None: body['modelSelection'] = selection
        return await client.post(path+'/configure', headers={**headers, 'Idempotency-Key':str(uuid4())}, json=body)
    assert (await submit()).json()['error']['code'] == 'MODEL_SELECTION_REQUIRED'
    assert (await submit({'mode':'auto'})).json()['error']['code'] == 'MODEL_QUEUE_DISABLED'
    assert (await submit({'mode':'fixed','providerId':str(foreign['id']),'model':'foreign-model'})).status_code == 409
    assert (await submit({'mode':'fixed','providerId':str(uuid4()),'model':'model-a'})).status_code == 409
    assert (await submit({'mode':'fixed','providerId':str(provider['id']),'model':'missing'})).status_code == 409
    selection = {'mode':'fixed','providerId':str(provider['id']),'model':'model-b'}
    response = await submit(selection)
    assert response.status_code == 200, response.text
    await app.state.worker.drain()
    operation = response.json()['operation']['id']
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[operation]))['status'] == 'succeeded'
    native_config = json.loads((native.profile_home('default')/'config.yaml').read_bytes())
    assert native_config['model']['default'] == 'hm-model-' + operation.replace('-','')
    loaded = (await client.get(path+'/configuration')).json()['configuration']
    assert loaded['modelOptions']['selection'] == selection
    assert loaded['revision'] != initial['revision']
    # Same model/output still gets a fresh immutable selection and native revision.
    initial = loaded
    again = await submit(selection)
    await app.state.worker.drain()
    assert (await db.one('SELECT status FROM operations WHERE id=$1',[again.json()['operation']['id']]))['status'] == 'succeeded'
    assert (await client.get(path+'/configuration')).json()['configuration']['revision'] != loaded['revision']
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1', [provider['id']])
    assert (await client.get(path+'/configuration')).json()['configuration']['modelOptions']['choices'] == []
    assert (await submit(selection)).status_code == 409


async def test_selection_revoked_while_queued_never_changes_native_files(app_client, broker, native):
    app, client, db, runtime, path, headers = await platform(app_client, broker, native)
    initial = (await client.get(path+'/configuration')).json()['configuration']
    response = await client.post(path+'/configure',headers={**headers,'Idempotency-Key':str(uuid4())},json={
        'expectedRevision': initial['revision'],'maxTokens':4096,'modelSelection':{'mode':'auto'}})
    assert response.status_code == 200
    await db.query('UPDATE user_model_settings SET routing_active=false')
    await app.state.worker.drain()
    assert (await db.one('SELECT status,last_error FROM operations WHERE id=$1',[response.json()['operation']['id']])) == {'status':'failed','last_error':'MODEL_QUEUE_DISABLED'}
    assert not any(p['op']=='configure_profile' for p in runtime.calls)
