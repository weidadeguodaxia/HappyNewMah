"""Privilege boundary, desired/actual reconciliation and retain-data limits."""
import copy
import os
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from deployment.resources import contract
from backend.resources import view
from backend.runtime_client import RuntimeClient, RuntimeError

ROOT = Path(__file__).resolve().parents[1]
LIMITS = {'cpuMillis': 2000, 'memoryMiB': 2048}


@pytest.mark.parametrize('limits', [dict(LIMITS, cpuMillis=True), dict(LIMITS, cpuMillis=0), dict(LIMITS, cpuMillis=1250), dict(LIMITS, memoryMiB=127), dict(LIMITS, memoryMiB=2048.0), dict(LIMITS, disk=10)])
def test_limit_validation(limits):
    with pytest.raises(ValueError): contract.validate_limits(limits)


@pytest.mark.parametrize('payload', [
    {'op': 'resource_update', 'configuration': {'limits': dict(LIMITS, command='id'), 'expectedRevision': 'a'*64}},
    {'op': 'resource_update', 'configuration': {'limits': LIMITS, 'expectedRevision': 'bad'}},
    {'op': 'resource_list', 'user_id': str(uuid4())},
])
async def test_transport_rejects_invalid_configuration(payload):
    if payload['op'] == 'resource_update': payload['user_id'] = str(uuid4())
    with pytest.raises(RuntimeError) as caught:
        await RuntimeClient('/missing.sock').call(payload)
    assert caught.value.code == 'INVALID_RUNTIME_TARGET'


class HostError(Exception):
    def __init__(self, code, *_): self.code = code


def controller(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, 'resource_contract', contract)
    spec = importlib.util.spec_from_file_location('resource_host_test', ROOT/'deployment/resources/host_resources.py')
    extension = importlib.util.module_from_spec(spec); spec.loader.exec_module(extension)
    owner = str(uuid4())
    class Base:
        config = {'memory': '2g', 'cpus': '2'}
        def __init__(self):
            self.root = tmp_path
            self.rec = {'user_id': owner, 'instance': str(uuid4()), 'container_id': 'owned-container', 'state': 'ready'}
            self.obj = {'State': {'Running': True}, 'HostConfig': {'NanoCpus': 1000000000, 'Memory': 1073741824}}
            self.commands = []; self.reject = False
        def load(self, uid, optional=False):
            assert uid == owner
            return copy.deepcopy(self.rec)
        def save(self, rec): self.rec = copy.deepcopy(rec)
        def owned(self, rec, kind, **kwargs):
            assert rec['user_id'] == owner
            return self.obj if kind == 'container' else {}
        def command(self, args):
            self.commands.append(args)
            assert args[-1] == 'owned-container'
            if self.reject: raise HostError('docker_failed')
            self.obj['HostConfig'] = {'NanoCpus': round(float(args[3])*1000000000), 'Memory': int(args[5][:-1])*1048576}
        def validate_request(self, request): raise HostError('invalid_request')
    def fail(code, message): raise HostError(code)
    module = SimpleNamespace(Controller=Base, canonical_uuid=lambda x: x, fail=fail, ControlError=HostError)
    extension.install(module)
    result = module.Controller()
    result.resource_bounds = lambda: {'maxCpuMillis': 8000, 'maxMemoryMiB': 8192}
    return result, owner


def test_host_conflicts_application_failures_and_retry(monkeypatch, tmp_path):
    host, owner = controller(monkeypatch, tmp_path)
    before = host.resource_view(host.rec)
    assert before['limits'] == {'cpuMillis': 1000, 'memoryMiB': 1024}
    request = {'op': 'resource_update', 'user_id': owner, 'configuration': {'limits': LIMITS, 'expectedRevision': before['revision']}}
    host.reject = True
    with pytest.raises(HostError): host.dispatch(request)
    assert host.rec['resource_limits'] == LIMITS
    pending = host.resource_view(host.rec)
    assert not pending['applied'] and pending['actual'] == before['actual']
    with pytest.raises(HostError) as caught: host.dispatch(request)
    assert caught.value.code == 'resource_conflict'
    host.reject = False
    request['configuration']['expectedRevision'] = pending['revision']
    result = host.dispatch(request)['resource']
    assert result['applied'] and result['actual'] == LIMITS
    assert view(result)['applied']
    # A stopped container can be configured without starting it.
    host.obj['State']['Running'] = False
    request['configuration']['expectedRevision'] = host.resource_view(host.rec)['revision']
    assert host.dispatch(request)['resource']['state'] == 'stopped'
    assert all(args[:2] == ['container', 'update'] for args in host.commands)


def test_retained_configuration_requires_no_container(monkeypatch, tmp_path):
    host, owner = controller(monkeypatch, tmp_path)
    host.rec.update(state='retained', container_id=None); host.obj = None
    before = host.resource_view(host.rec)
    result = host.dispatch({'op': 'resource_update', 'user_id': owner, 'configuration': {'limits': LIMITS, 'expectedRevision': before['revision']}})['resource']
    assert not result['applied'] and result['actual'] is None
    assert host.rec['resource_limits'] == LIMITS and not host.commands


def test_rebuild_sandbox_uses_persisted_limits():
    # Execute the actual sandbox method without importing deployment side effects.
    import ast
    path = Path(os.environ.get('HM_CONTROLLER_SOURCE', str(ROOT.parent/'docker/controller/host_controller.py')))
    tree = ast.parse(path.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Controller')
    sandbox = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'sandbox')
    namespace = {}; exec(compile(ast.Module(body=[sandbox], type_ignores=[]), str(path), 'exec'), namespace)
    config = {'memory':'2g', 'cpus':'2', 'pids_limit':128}
    args = namespace['sandbox'](SimpleNamespace(config=config), {'resource_limits': {'cpuMillis':1500,'memoryMiB':3072}})
    assert args[args.index('--cpus')+1] == '1.5'
    assert args[args.index('--memory')+1] == args[args.index('--memory-swap')+1] == '3072m'
    assert '--read-only' in args and args[args.index('--network')+1] == 'none'
    # Both actual user creation paths must pass the record to sandbox.
    for name in ('create', 'create_bind'):
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
        assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'sandbox' and n.args for n in ast.walk(method))


async def test_admin_api_auth_csrf_validation_audit_and_host_failure(app_client):
    app, client, admin, password = app_client
    db = app.state.db; owner = str(admin['id'])
    row = {'ownerId': owner, 'state':'running','limits':LIMITS,'actual':LIMITS,'applied':True,'revision':'a'*64,'editable':True}
    class Runtime:
        calls = []; reject = False
        async def call(self, payload):
            self.calls.append(payload)
            if self.reject: raise RuntimeError('CONTROLLER_TIMEOUT')
            if payload['op'] == 'resource_list': return {'users':[row], 'defaults':LIMITS, 'bounds':{'maxCpuMillis':8000,'maxMemoryMiB':8192}}
            return {'resource':row, 'before':row}
    runtime = Runtime(); app.state.worker.runtime = runtime
    assert (await client.get('/api/admin/resources')).status_code == 401
    login = await client.post('/api/login', headers={'Origin':'http://127.0.0.1:4174'}, json={'username':admin['username'],'password':password})
    headers = {'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken']}
    body = {'limits':LIMITS,'expectedRevision':'a'*64}
    path = '/api/admin/resources/'+owner
    assert (await client.patch(path,json=body)).status_code == 403
    assert (await client.patch(path,headers={**headers,'Origin':'https://evil.invalid'},json=body)).status_code == 403
    assert (await client.patch(path,headers=headers,json={**body,'image':'evil'})).status_code == 400
    assert (await client.patch('/api/admin/resources/'+str(uuid4()),headers=headers,json=body)).status_code == 404
    result = await client.get('/api/admin/resources'); assert result.status_code == 200, result.text
    assert result.json()['users'][0]['actual'] == LIMITS
    result = await client.patch(path,headers=headers,json=body); assert result.status_code == 200, result.text
    runtime.reject = True
    assert (await client.patch(path,headers=headers,json=body)).status_code == 503
    events = await db.query("SELECT action FROM audit_events WHERE action LIKE 'resource.%' ORDER BY id")
    assert [e['action'] for e in events] == ['resource.update.requested','resource.update.succeeded','resource.update.requested','resource.update.unconfirmed']
    await db.query("UPDATE users SET role='user' WHERE id=$1",[owner])
    before = len(runtime.calls)
    assert (await client.get('/api/admin/resources')).status_code == 403
    assert (await client.patch(path,headers=headers,json=body)).status_code == 403
    assert len(runtime.calls) == before


@pytest.mark.parametrize('change', ['wrong_owner', 'false_success'])
async def test_update_rejects_unverified_host_success(app_client, change):
    app, client, admin, password = app_client
    owner = str(admin['id'])
    row = {'ownerId': str(uuid4()) if change == 'wrong_owner' else owner, 'state':'running', 'limits':LIMITS,
           'actual':dict(LIMITS, cpuMillis=1000) if change == 'false_success' else LIMITS,
           'applied':True, 'revision':'a'*64, 'editable':True}
    class Runtime:
        async def call(self, payload): return {'resource':row}
    app.state.worker.runtime = Runtime()
    login = await client.post('/api/login',headers={'Origin':'http://127.0.0.1:4174'},json={'username':admin['username'],'password':password})
    headers = {'Origin':'http://127.0.0.1:4174','X-CSRF-Token':login.json()['csrfToken']}
    result = await client.patch('/api/admin/resources/'+owner,headers=headers,json={'limits':LIMITS,'expectedRevision':'a'*64})
    assert result.status_code == 503
    assert not await app.state.db.one("SELECT id FROM audit_events WHERE action='resource.update.succeeded'")
