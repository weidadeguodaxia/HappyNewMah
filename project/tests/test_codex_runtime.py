"""Codex ownership, durable jobs and persistent bootstrap; no model calls."""
import importlib.util
import io
import json
from pathlib import Path
import tarfile
from uuid import uuid4

import pytest
from backend.runtime_client import RuntimeClient, RuntimeError
from backend.codex import view

ROOT = Path(__file__).resolve().parents[1]

def module(name):
    spec = importlib.util.spec_from_file_location('test_codex_' + name, ROOT/'deployment/codex'/f'{name}.py')
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize('size', [1048575, 1048576, 1048577])
def test_control_response_one_mib_boundary(monkeypatch, size):
    native = module('runtime_codex')
    wire = b'{"ok":true,"text":"' + b'x' * (size - 22) + b'"}\n'
    assert len(wire) == size
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, timeout): pass
        def connect(self, path): pass
        def sendall(self, data): pass
        def makefile(self, mode): return io.BytesIO(wire)
    monkeypatch.setattr(native.socket, 'socket', lambda *args: Connection())
    if size <= 1048576:
        assert native.rpc('chat')['text'] == 'x' * (size - 22)
    else:
        with pytest.raises(ValueError, match='Invalid control response'):
            native.rpc('chat')


def test_bootstrap_preserves_private_configuration_and_common_reference(tmp_path, monkeypatch):
    native = module('runtime_codex')
    monkeypatch.setattr(native, 'HOME', tmp_path/'home/.codex')
    monkeypatch.setattr(native, 'ROOT', tmp_path/'codex')
    # Only the fixed workspace is redirected; never touch production paths.
    original = native.Path
    monkeypatch.setattr(native, 'Path', lambda path: tmp_path/'workspace' if path == '/runtime/workspaces/codex' else original(path))
    native.bootstrap()
    assert (native.HOME/'AGENTS.md').is_symlink()
    assert (native.HOME/'AGENTS.md').readlink() == Path('/etc/codex/AGENTS.md')
    (native.HOME/'config.toml').write_text('model = "private"')
    (native.HOME/'auth.json').write_text('{"test":"private"}')
    (native.HOME/'AGENTS.md').unlink()
    (native.HOME/'AGENTS.md').write_text('personal instructions')
    native.bootstrap()
    assert (native.HOME/'config.toml').read_text() == 'model = "private"'
    assert (native.HOME/'auth.json').read_text() == '{"test":"private"}'
    assert (native.HOME/'AGENTS.md').read_text() == 'personal instructions'


@pytest.mark.parametrize('payload', [
    {'action':'upgrade','version':'https://evil/package'},
    {'action':'upgrade','version':'0.166.0;id'},
    {'action':'upgrade','version':'0.166.0','image':'evil'},
    {'action':'restart','operation_id':'../../other'},
    {'action':'exec','command':'id'},
])
async def test_runtime_transport_rejects_arbitrary_commands_and_versions(payload):
    with pytest.raises(RuntimeError, match='运行控制器'):
        await RuntimeClient('/missing.sock').call({'op':'codex','user_id':str(uuid4()),'operation_id':str(uuid4()),**payload})


def test_invalid_or_cross_owner_readback_fails():
    owner = str(uuid4())
    with pytest.raises(RuntimeError): view({'user_id':str(uuid4()),'codex':{'running':True,'version':'0.166.0'}},owner)
    with pytest.raises(RuntimeError): view({'user_id':owner,'codex':{'running':'true','version':'0.166.0'}},owner)


def test_package_integrity_rejects_tampered_archive(tmp_path, monkeypatch):
    packages = module('packages')
    def fetch(url, _):
        if url.endswith('-linux-x64'):
            return json.dumps({'dist':{'tarball':packages.REGISTRY.replace('/@openai/codex/','/@openai/codex/-/')+'codex-0.166.0-linux-x64.tgz','integrity':'sha512-invalid'}}).encode()
        return b'tampered'
    monkeypatch.setattr(packages,'fetch',fetch)
    with pytest.raises(ValueError, match='integrity'): packages.download('0.166.0',tmp_path)
    assert not list(tmp_path.glob('codex-*'))


async def test_codex_jobs_require_owner_csrf_and_idempotency_without_profiles(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    owner = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'codex_owner','Owner',password_hash,group_id FROM users WHERE id=$1 RETURNING *",[admin['id']])
    login = await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':'codex_owner','password':password})
    headers = {'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken'],'Idempotency-Key':str(uuid4())}
    base = f"/api/codex/{owner['id']}"
    assert (await client.post(base+'/initialize',json={})).status_code == 403
    assert (await client.post(f"/api/codex/{admin['id']}/initialize",headers=headers,json={})).status_code == 403
    first = await client.post(base+'/initialize',headers=headers,json={})
    assert first.status_code == 200, first.text
    assert first.json()['operation']['kind'] == 'codex_initialize'
    assert (await client.post(base+'/initialize',headers=headers,json={})).json()['replayed'] is True
    assert not await db.one('SELECT id FROM profiles WHERE owner_id=$1',[owner['id']])
    assert (await client.post(base+'/upgrade',headers=headers,json={'version':'latest'})).status_code == 409
    assert (await client.post(base+'/upgrade',headers={**headers,'Idempotency-Key':str(uuid4())},json={'version':'http://other'})).status_code == 400
    # Revocation is checked again by the background worker.
    await db.query("UPDATE users SET status='disabled',authorization_version=authorization_version+1 WHERE id=$1",[owner['id']])
    await app.state.worker.drain()
    job = await db.one('SELECT * FROM operations WHERE id=$1',[first.json()['operation']['id']])
    assert job['status'] == 'failed'


def test_failed_upgrade_restores_previous_selection(tmp_path, monkeypatch):
    import types
    native = module('runtime_codex')
    native.ROOT = tmp_path/'codex'
    native.HOME = tmp_path/'home/.codex'
    native.ROOT.mkdir()
    (native.ROOT/'current').symlink_to('releases/0.164.0')
    monkeypatch.setattr(native,'bootstrap',lambda: None)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive,mode='w:gz') as tar:
        content=b'official-binary-fixture'
        member=tarfile.TarInfo('package/vendor/x86_64-unknown-linux-musl/bin/codex')
        member.size=len(content);member.mode=0o755
        tar.addfile(member,io.BytesIO(content))
    monkeypatch.setattr(native.sys,'stdin',types.SimpleNamespace(buffer=io.BytesIO(archive.getvalue())))
    monkeypatch.setattr(native.subprocess,'run',lambda *a,**k: types.SimpleNamespace(returncode=0,stdout=b'codex-cli 0.166.0\n'))
    calls=[]
    def rpc(*args):
        calls.append(args)
        if len(calls)==1: return {'ok':False}
        return {'ok':True,'codex':{'running':True}}
    monkeypatch.setattr(native,'rpc',rpc)
    import builtins
    with pytest.raises(builtins.RuntimeError,match='Restart failed'):
        native.install('0.166.0',str(uuid4()))
    assert (native.ROOT/'current').readlink()==Path('releases/0.164.0')
    assert len(calls)==2
    assert not list((native.ROOT/'releases').glob('.incoming-*'))


@pytest.mark.parametrize('starting', [False, True])
async def test_initializer_executes_without_profile_or_model_calls(app_client, monkeypatch, starting):
    from backend import codex
    async def no_sleep(_):
        pass
    monkeypatch.setattr(codex.asyncio, 'sleep', no_sleep)
    app, client, admin, password = app_client
    db = app.state.db
    login = await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':'test_admin','password':password})
    headers={'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken'],'Idempotency-Key':str(uuid4())}
    owner=str(admin['id'])
    class Runtime:
        calls=[]
        created=False
        observations=0
        async def call(self,payload):
            self.calls.append(payload)
            if payload['op']=='list_users':
                return {'ok':True,'users':[]}
            if payload['op']=='create_user':
                self.created=True
                return {'ok':True}
            if payload['op']=='status_user':
                assert self.created
                return {'ok':True,'user_id':owner,'state':'ready','container_present':True,'running':True,'volume_present':True,'container_id':'fixture'}
            if payload['op']=='codex':
                self.observations += 1
                if starting and self.observations < 3:
                    raise RuntimeError('HOST_CODEX_OPERATION_FAILED')
                return {'ok':True,'user_id':owner,'codex':{'running':True,'version':'0.166.0'}}
            if payload['op']=='codex_chat':
                assert payload['chat'] == {'action':'migrate_native'}
                return {'user_id':owner,'chat':{'ok':True,'migrated':0,'remaining':0,'done':True,'nativeChatVersion':1}}
            if payload['op']=='extensions':
                assert payload['extension'] == {'action':'bootstrap'}
                return {'ok':True,'user_id':owner,'extensions':{'defaultsInitialized':True}}
            raise AssertionError('Profile or model operation is forbidden')
    runtime=Runtime();app.state.worker.runtime=runtime
    result=await client.post(f'/api/codex/{owner}/initialize',headers=headers,json={})
    assert result.status_code==200,result.text
    await app.state.worker.drain()
    job=await db.one('SELECT * FROM operations WHERE id=$1',[result.json()['operation']['id']])
    assert job['status']=='succeeded',job['last_error']
    assert not await db.one('SELECT id FROM profiles WHERE owner_id=$1',[owner])
    assert [p['op'] for p in runtime.calls]==['list_users','create_user','status_user'] + ['codex'] * (3 if starting else 1) + ['codex_chat','extensions']
    assert all(p.get('action') == 'status' for p in runtime.calls if p['op'] == 'codex')


@pytest.mark.parametrize('code', ['HOST_CODEX_OPERATION_FAILED', 'INVALID_RUNTIME_RESPONSE', 'HOST_CODEX_UNSUPPORTED'])
async def test_initial_status_has_bounded_wait_and_preserves_other_errors(monkeypatch, code):
    from backend import codex
    from types import SimpleNamespace
    times = iter([0, 0, 31])
    monkeypatch.setattr(codex, 'time', SimpleNamespace(monotonic=lambda: next(times)))
    async def no_sleep(_):
        pass
    monkeypatch.setattr(codex.asyncio, 'sleep', no_sleep)
    class Worker:
        calls = 0
        async def host(self, job, payload):
            self.calls += 1
            raise RuntimeError(code)
    worker = Worker()
    with pytest.raises(RuntimeError) as caught:
        await codex.initial_status(worker, {}, {}, str(uuid4()))
    assert caught.value.code == code
    assert worker.calls == (2 if code == 'HOST_CODEX_OPERATION_FAILED' else 1)


@pytest.mark.parametrize('download_fails', [False, True])
async def test_minimal_runtime_installs_once_on_initialize(app_client, download_fails):
    app, client, admin, password = app_client
    owner = str(admin['id'])
    from deployment.codex.approved_versions import releases
    recommended = releases()['recommendedVersion']
    class MinimalRuntime:
        calls = []
        async def call(self, payload):
            self.calls.append(payload)
            if payload['op'] == 'list_users': return {'ok':True,'users':[]}
            if payload['op'] in ('create_user','status_user'):
                return {'ok':True,'user_id':owner,'state':'ready','container_present':True,'container_id':'fixture','running':True,'volume_present':True}
            if payload['op'] == 'extensions':
                assert payload['extension'] == {'action':'bootstrap'}
                return {'ok':True,'user_id':owner,'extensions':{'defaultsInitialized':True}}
            if payload['op'] == 'codex_chat':
                assert payload['chat'] == {'action':'migrate_native'}
                return {'user_id':owner,'chat':{'ok':True,'migrated':0,'remaining':0,'done':True,'nativeChatVersion':1}}
            if payload['op'] == 'codex':
                if payload['action'] == 'status': return {'ok':True,'user_id':owner,'codex':{'running':False,'installed':False,'version':None,'lastError':'CODEX_NOT_INSTALLED'}}
                assert payload['action'] == 'upgrade' and payload['version'] == recommended
                if download_fails: raise RuntimeError('HOST_CODEX_DOWNLOAD_FAILED')
                return {'ok':True,'user_id':owner,'codex':{'running':True,'installed':True,'version':recommended}}
            raise AssertionError(payload)
    runtime = MinimalRuntime(); app.state.worker.runtime = runtime
    login = await client.post('/api/login', headers={'Origin':'http://127.0.0.1:4174'},json={'username':admin['username'],'password':password})
    headers={'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken'],'Idempotency-Key':str(uuid4())}
    response=await client.post(f'/api/codex/{owner}/initialize',headers=headers,json={})
    assert response.status_code == 200, response.text
    await app.state.worker.drain()
    job=await app.state.db.one('SELECT * FROM operations WHERE id=$1',[response.json()['operation']['id']])
    assert job['status'] == ('failed' if download_fails else 'succeeded'), job['last_error']
    assert len([p for p in runtime.calls if p.get('action')=='upgrade']) == 1
    assert not [p for p in runtime.calls if p.get('action')=='restart']
    assert len([p for p in runtime.calls if p['op']=='codex_chat']) == (0 if download_fails else 1)
    assert not await app.state.db.one('SELECT id FROM profiles WHERE owner_id=$1',[owner])


@pytest.mark.parametrize('starting', ['retained', 'stopped'])
@pytest.mark.parametrize('outcome', ['success', 'failure', 'revoked', 'final_revoked'])
async def test_initialization_migrates_restored_sessions_before_success(app_client, starting, outcome):
    app, client, admin, password = app_client
    owner = str(admin['id'])

    class Runtime:
        running = False
        migrations = 0
        calls = []

        async def call(self, payload):
            self.calls.append(payload)
            if payload['op'] == 'list_users':
                return {'users':[{'user_id':owner,'state':'retained' if starting == 'retained' else 'ready',
                                  'container_id':None if starting == 'retained' else 'fixture'}]}
            if payload['op'] in ('create_user', 'start_user'):
                self.running = True
                return {'ok':True}
            if payload['op'] == 'status_user':
                return {'user_id':owner,'state':'ready','container_present':True,'container_id':'fixture',
                        'running':self.running,'volume_present':True}
            if payload['op'] == 'codex':
                assert payload['action'] == 'status'
                return {'user_id':owner,'codex':{'running':True,'version':'0.166.0'}}
            if payload['op'] == 'codex_chat':
                assert payload['chat'] == {'action':'migrate_native'}
                self.migrations += 1
                if outcome == 'failure':
                    return {'user_id':owner,'chat':{'ok':False,'code':'CODEX_CHAT_UNAVAILABLE'}}
                if outcome == 'revoked' or outcome == 'final_revoked' and self.migrations == 3:
                    await app.state.db.query('UPDATE users SET authorization_version=authorization_version+1 WHERE id=$1', [owner])
                remaining = [9, 1, 0][self.migrations - 1]
                return {'user_id':owner,'chat':{'ok':True,'migrated':1 if remaining == 0 else 8,
                                              'remaining':remaining,'done':remaining == 0,'nativeChatVersion':1}}
            raise AssertionError(payload)

    runtime = Runtime()
    app.state.worker.runtime = runtime
    login = await client.post('/api/login', headers={'Origin':'http://127.0.0.1:4174'},
                              json={'username':admin['username'],'password':password})
    headers = {'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken'],'Idempotency-Key':str(uuid4())}
    response = await client.post(f'/api/codex/{owner}/initialize', headers=headers, json={})
    assert response.status_code == 200, response.text
    await app.state.worker.drain()
    job = await app.state.db.one('SELECT * FROM operations WHERE id=$1', [response.json()['operation']['id']])
    assert job['status'] == ('succeeded' if outcome == 'success' else 'failed'), job['last_error']
    assert job['last_error'] == {'success':None,'failure':'CODEX_CHAT_MIGRATION_REQUIRED',
                                 'revoked':'AUTHORIZATION_REVOKED','final_revoked':'AUTHORIZATION_REVOKED'}[outcome]
    assert runtime.migrations == (3 if outcome in ('success', 'final_revoked') else 1)
    assert [p['op'] for p in runtime.calls].count('create_user') == (1 if starting == 'retained' else 0)
    assert [p['op'] for p in runtime.calls].count('start_user') == (1 if starting == 'stopped' else 0)


@pytest.mark.parametrize('invalid', [
    None, [], {}, {'ok':False},
    {'done':1}, {'nativeChatVersion':True}, {'migrated':True}, {'migrated':9},
    {'remaining':True}, {'remaining':-1}, {'remaining':0,'done':False},
    {'migrated':0,'remaining':1,'done':False},
])
async def test_native_migration_rejects_unverifiable_results(invalid):
    from backend.codex import migrate_native
    owner = str(uuid4())

    class Worker:
        async def host(self, job, payload):
            chat = {'ok':True,'migrated':1,'remaining':0,'done':True,'nativeChatVersion':1}
            if isinstance(invalid, dict):
                chat.update(invalid)
            else:
                chat = invalid
            return {'user_id':owner,'chat':chat} if invalid != {} else {'user_id':str(uuid4()),'chat':chat}

    with pytest.raises(RuntimeError) as caught:
        await migrate_native(Worker(), {}, owner)
    assert caught.value.code == 'CODEX_CHAT_MIGRATION_REQUIRED'


async def test_native_migration_rejects_stalled_progress():
    from backend.codex import migrate_native
    owner = str(uuid4())

    class Worker:
        calls = 0

        async def host(self, job, payload):
            self.calls += 1
            return {'user_id':owner,'chat':{'ok':True,'migrated':8,'remaining':9,'done':False,'nativeChatVersion':1}}

    worker = Worker()
    with pytest.raises(RuntimeError) as caught:
        await migrate_native(worker, {}, owner)
    assert caught.value.code == 'CODEX_CHAT_MIGRATION_REQUIRED'
    assert worker.calls == 2
