"""Real API/SQL ownership, durable name claims and strict host observations."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import importlib.util
import asyncio
import json
from pathlib import Path
import time
import socket
import sqlite3
import sys

import pytest

from backend.domain import DomainError
from backend.runtime_client import RuntimeClient, RuntimeError
from backend.sites import config, observation, site_view
from deployment.sites import contract


def valid(**changes):
    return {'projectId': str(uuid4()), 'slug': 'demo', 'port': 3000, **changes}


@pytest.mark.parametrize('change', [
    {'slug': 'Upper'}, {'slug': '-demo'}, {'slug': 'demo-'}, {'slug': 'a.b'},
    {'slug': 'a'*64}, {'slug': 'admin'}, {'slug': 'localhost'},
    {'port': True}, {'port': 3000.0}, {'port': 1023}, {'port': 65536},
    {'port': 18889}, {'port': 4174}, {'port': 37000}, {'port': 33251},
    {'enabled': 'true'}, {'autostart': True}, {'command': ' '},
    {'command': '\0id'}, {'command': 'a'*2049}, {'command': '中'*700}, {'projectId': '../another'},
    {'ip': '127.0.0.1'}, {'nginx': 'proxy_pass http://internal;'},
    {'ownerId': str(uuid4())}, {'cwd': '/etc'},
])
def test_configuration_rejects_unsafe_or_ambiguous_input(change):
    with pytest.raises(DomainError):
        config(valid(**change))


def test_config_supports_one_character_names_and_optional_process_management():
    value = config(valid(slug='a'))
    assert value['command'] == '' and value['enabled'] and not value['autostart']
    assert config(valid(command='python -m http.server 3000', autostart=True))['autostart']


@pytest.mark.parametrize('payload', [
    {'op': 'sites_sync', 'sites': [], 'policy_version': True},
    {'op': 'sites_status', 'command': 'id'},
    {'op': 'site_process', 'site_id': str(uuid4()), 'action': 'exec'},
    {'op': 'site_project', 'project_id': '../etc'},
    {'op': 'site_logs', 'site_id': str(uuid4()), 'path': '/etc/shadow'},
])
async def test_runtime_transport_rejects_invalid_site_targets(payload):
    with pytest.raises(RuntimeError) as caught:
        await RuntimeClient('/missing.sock').call(dict(payload, user_id=str(uuid4())))
    assert caught.value.code == 'INVALID_RUNTIME_TARGET'


async def test_site_operations_cross_the_actual_bounded_unix_transport(tmp_path):
    path = str(tmp_path / 'control.sock')
    owner, project, identity = (str(uuid4()) for _ in range(3))
    site = dict(config(valid(projectId=project)), id=identity, version=1)
    payloads = [
        {'op': 'sites_sync', 'user_id': owner, 'policy_version': 1234, 'sites': [site]},
        {'op': 'sites_status', 'user_id': owner},
        {'op': 'site_project', 'user_id': owner, 'project_id': project},
        {'op': 'site_process', 'user_id': owner, 'site_id': identity, 'action': 'restart'},
        {'op': 'site_logs', 'user_id': owner, 'site_id': identity},
    ]
    received = []

    async def handle(reader, writer):
        received.append(json.loads(await reader.readline()))
        writer.write(b'{"ok":true}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=path)
    async with server:
        for payload in payloads:
            assert await RuntimeClient(path).call(payload) == {'ok': True}
    server.close()
    await server.wait_closed()
    assert received == payloads


@pytest.mark.parametrize('change', [
    {'id': str(uuid4())}, {'version': True}, {'status': 'running', 'reachable': False},
    {'status': 'disabled', 'reachable': True}, {'process': {'state': 'exec'}},
    {'lastError': 'command failed: secret token'},
])
def test_unverified_host_observations_are_rejected(change):
    expected = {'id': str(uuid4()), 'version': 1}
    result = dict(expected, status='running', reachable=True, process={'state': 'unmanaged'}, lastError=None)
    with pytest.raises(RuntimeError):
        observation(dict(result, **change), expected)


def test_stale_or_unapplied_status_does_not_claim_public_availability():
    row = {'id': uuid4(), 'owner_id': uuid4(), 'project_id': uuid4(), 'slug': 'demo', 'port': 3000,
           'enabled': True, 'command': '', 'autostart': False, 'version': 2, 'deleted_at': None,
           'deletion_requested': False, 'observed_status': 'running', 'observed_version': 1,
           'observed_at': datetime.now(timezone.utc), 'reachable': True, 'process_state': 'unmanaged',
           'last_error': None, 'created_at': datetime.now(timezone.utc), 'updated_at': datetime.now(timezone.utc)}
    assert site_view(row)['status'] == 'pending' and not site_view(row)['reachable']
    row['observed_version'] = 2
    row['observed_at'] -= timedelta(seconds=60)
    assert site_view(row)['status'] == 'unknown' and not site_view(row)['reachable']


def test_real_runtime_supervisor_responses_match_backend_observation_contract(monkeypatch, tmp_path):
    """Exercise the actual runtime SQLite/project resolver and TCP health probe."""
    monkeypatch.setitem(sys.modules, 'sites_contract', contract)
    path = Path(__file__).resolve().parents[1] / 'deployment/sites/runtime_sites.py'
    spec = importlib.util.spec_from_file_location('site_backend_runtime_contract', path)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    project = str(uuid4())
    workspaces = tmp_path / 'workspaces'
    (workspaces / 'projects' / project).mkdir(parents=True)
    database = tmp_path / 'web-chat.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE projects(id TEXT,name TEXT,path TEXT,managed INTEGER)')
        db.execute('INSERT INTO projects VALUES(?,?,?,?)', (project, 'Actual runtime project', 'projects/' + project, 1))
    monkeypatch.setattr(runtime, 'PROJECT_DB', database)
    monkeypatch.setattr(runtime, 'WORKSPACES', workspaces)
    info, descriptor = runtime.project(project)
    import os
    os.close(descriptor)
    assert info == {'id': project, 'name': 'Actual runtime project'}
    supervisor = runtime.Supervisor(tmp_path / 'sites')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0)); listener.listen(8)
        site = dict(config(valid(projectId=project, port=listener.getsockname()[1])), id=str(uuid4()), version=1)
        result = supervisor.sync([site], 100)
        assert result['policy_version'] == 100
        assert observation(result['sites'][0], site)['reachable']
        assert result['sites'][0]['process']['state'] == 'unmanaged'
        disabled = dict(site, enabled=False, version=2)
        result = supervisor.sync([disabled], 101)
        assert observation(result['sites'][0], disabled)['status'] == 'disabled'
    supervisor.close()


class Host:
    def __init__(self):
        self.calls, self.configs = [], {}
        self.fail_sync = False
        self.bad_owner = False
        self.missing_site = False
        self.invalid_project = False

    async def call(self, payload):
        self.calls.append(payload)
        owner = payload['user_id']
        op = payload['op']
        if op == 'site_project':
            if self.invalid_project:
                raise RuntimeError('HOST_SITE_PROJECT_UNAVAILABLE')
            return {'user_id': owner, 'project': {'id': payload['project_id'], 'name': 'Test project'}}
        if op == 'sites_sync':
            if self.fail_sync:
                raise RuntimeError('CONTROLLER_TIMEOUT')
            self.configs[owner] = payload['sites']
            return {'user_id': str(uuid4()) if self.bad_owner else owner, 'policy_version': payload['policy_version'],
                    'sites': [] if self.missing_site else [self.observed(row) for row in payload['sites']]}
        if op == 'site_process':
            row = next(row for row in self.configs[owner] if row['id'] == payload['site_id'])
            return {'user_id': owner, 'site_id': row['id'], 'site': self.observed(row)}
        if op == 'site_logs':
            return {'user_id': owner, 'site_id': payload['site_id'], 'logs': 'application started\n', 'truncated': False}
        raise AssertionError('Unexpected runtime operation')

    @staticmethod
    def observed(row):
        return {'id': row['id'], 'version': row['version'], 'status': 'running' if row['enabled'] else 'disabled',
                'reachable': row['enabled'], 'process': {'state': 'running' if row['command'] and row['enabled'] else 'unmanaged'}, 'lastError': None}


async def authenticated(app_client):
    app, client, admin, password = app_client
    host = Host()
    app.state.worker.runtime = app.state.sites.runtime = host
    response = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': admin['username'], 'password': password})
    assert response.status_code == 200, response.text
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': response.json()['csrfToken']}
    return app, client, admin, host, headers


async def test_policy_sequence_recovers_future_legacy_version_and_survives_restart(app_client,tmp_path,monkeypatch):
    """Real SQL allocator and real tenant rejection of delayed policy snapshots."""
    from backend.db import Database
    from backend.sites import SitesSync
    monkeypatch.setitem(sys.modules,'sites_contract',contract)
    path=Path(__file__).resolve().parents[1]/'deployment/sites/runtime_sites.py'
    spec=importlib.util.spec_from_file_location('site_clock_runtime',path)
    runtime=importlib.util.module_from_spec(spec); spec.loader.exec_module(runtime)
    supervisor=runtime.Supervisor(tmp_path/'sites')
    # Represents a persisted policy written eight hours before NTP rolled back.
    legacy=int((time.time()+28800)*1000000)
    supervisor.sync([],legacy)
    owner=str(app_client[2]['id']); versions=[]
    class RealSupervisor:
        async def call(self,payload):
            result=supervisor.sync(payload['sites'],payload['policy_version'])
            versions.append(result['policy_version'])
            return {'user_id':owner,**result}
    db=app_client[0].state.db
    try:
        await SitesSync(db,RealSupervisor()).sync_owner(owner)
        assert versions[0]>legacy
        # Both control-plane reconnection and tenant restart retain ordering.
        supervisor.close(); supervisor=runtime.Supervisor(tmp_path/'sites')
        fresh=Database(schema=db.schema); await fresh.open()
        try:
            await SitesSync(fresh,RealSupervisor()).sync_owner(owner)
        finally:
            await fresh.close()
        assert versions[1]>versions[0]
        with pytest.raises(runtime.SiteError): supervisor.sync([],versions[0])
        # Allocations rolled back by a failed transaction are never recycled.
        with pytest.raises(ValueError):
            async with db.transaction(policy=True) as c:
                abandoned=(await c.one("SELECT nextval('site_policy_version_seq') AS value"))['value']
                raise ValueError('simulate aborted sync')
        await SitesSync(db,RealSupervisor()).sync_owner(owner)
        assert versions[-1]>abandoned
    finally:
        supervisor.close()


async def test_api_auth_creation_conflicts_rename_deletion_and_recovery(app_client):
    assert (await app_client[1].get('/api/sites')).status_code == 401
    app, client, actor, host, headers = await authenticated(app_client)
    body = valid(id=str(uuid4()))
    assert (await client.post('/api/sites', json=body)).status_code == 403
    assert (await client.post('/api/sites', headers={**headers, 'Origin': 'https://evil.invalid'}, json=body)).status_code == 403
    assert (await client.post('/api/sites', headers=headers, json={**body, 'ip': '10.88.2.8'})).status_code == 400
    host.invalid_project = True
    assert (await client.post('/api/sites', headers=headers, json=body)).status_code == 404
    host.invalid_project = False
    response = await client.post('/api/sites', headers=headers, json=body)
    assert response.status_code == 200, response.text
    row = response.json()['site']; identity = row['id']; path = '/api/sites/' + identity
    assert row['status'] == 'running' and row['url'] == 'https://demo.site.hnm.151051.xyz'
    assert (await client.post('/api/sites', headers=headers, json=body)).json()['site']['id'] == identity
    assert (await client.post('/api/sites', headers=headers, json={**body, 'id': str(uuid4())})).status_code == 409
    host.fail_sync = True
    response = await client.patch(path, headers=headers, json={'slug': 'renamed', 'version': row['version']})
    assert response.status_code == 200, response.text
    row = response.json()['site']
    assert row['status'] == 'pending' and row['lastError'] == 'CONTROLLER_TIMEOUT'
    assert (await client.post('/api/sites', headers=headers, json={**body, 'id': str(uuid4())})).status_code == 409
    assert (await client.patch(path, headers=headers, json={'port': 3001, 'version': 1})).status_code == 409
    response = await client.request('DELETE', path, headers=headers, json={'version': row['version']})
    assert response.status_code == 200, response.text
    assert not response.json()['deleted'] and response.json()['site']['status'] == 'deleting'
    assert await app.state.db.one('SELECT slug FROM site_slug_claims WHERE slug=$1', ['demo'])
    host.fail_sync = False
    await app.state.sites.sync(str(actor['id']))
    assert not await app.state.db.query('SELECT slug FROM site_slug_claims WHERE site_id=$1', [identity])
    assert (await client.get(path)).status_code == 404
    assert (await client.post('/api/sites', headers=headers, json={**body, 'id': str(uuid4())})).status_code == 200


async def test_account_and_group_revocation_remove_all_published_routes(app_client):
    app, client, actor, host, headers = await authenticated(app_client)
    response = await client.post('/api/sites', headers=headers, json=valid())
    assert response.status_code == 200, response.text
    owner = str(actor['id'])
    await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [owner])
    await app.state.sites.sync(owner)
    assert host.configs[owner] == []
    await app.state.db.query("UPDATE users SET status='active' WHERE id=$1", [owner])
    await app.state.db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false'::jsonb) WHERE id=$1", [actor['group_id']])
    await app.state.sites.sync(owner)
    assert host.configs[owner] == []
    assert (await client.post('/api/sites', headers=headers, json=valid(slug='other'))).status_code == 403


async def test_cross_user_access_and_admin_disable_are_separate_from_code_execution(app_client):
    app, client, actor, host, headers = await authenticated(app_client)
    owner = str(actor['id'])
    response = await client.post('/api/sites', headers=headers, json=valid(command='python -m http.server 3000'))
    assert response.status_code == 200, response.text
    row = response.json()['site']; path = '/api/sites/' + row['id']
    group = await app.state.db.one('SELECT id FROM user_groups WHERE is_default')
    other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('other_user','Other','unusable','user',$1) RETURNING id", [group['id']])
    await app.state.db.query('UPDATE published_sites SET owner_id=$2 WHERE id=$1', [row['id'], other['id']])
    assert (await client.get(path)).status_code == 404
    assert (await client.get(path + '/logs')).status_code == 404
    assert (await client.post(path + '/process', headers=headers, json={'action': 'start', 'version': 1})).status_code == 404
    listing = await client.get('/api/admin/sites')
    assert listing.status_code == 200 and listing.json()['sites'][0]['command'] == ''
    assert (await client.patch('/api/admin/sites/' + row['id'], headers=headers, json={'enabled': True, 'version': 1})).status_code == 403
    response = await client.patch('/api/admin/sites/' + row['id'], headers=headers, json={'enabled': False, 'version': 1})
    assert response.status_code == 200, response.text
    assert not response.json()['site']['enabled']
    assert not any(p['op'] == 'site_process' for p in host.calls)
    await app.state.db.query("UPDATE users SET role='user' WHERE id=$1", [owner])
    assert (await client.get('/api/admin/sites')).status_code == 403


@pytest.mark.parametrize('bad_response', ['bad_owner', 'missing_site'])
async def test_sync_failure_never_releases_names_or_reports_success(app_client, bad_response):
    app, client, actor, host, headers = await authenticated(app_client)
    response = await client.post('/api/sites', headers=headers, json=valid())
    assert response.status_code == 200
    row = response.json()['site']
    setattr(host, bad_response, True)
    response = await client.patch('/api/sites/' + row['id'], headers=headers, json={'slug': 'new-name', 'version': row['version']})
    assert response.status_code == 200, response.text
    assert response.json()['site']['status'] == 'pending'
    assert response.json()['site']['lastError'] == 'INVALID_SITE_OBSERVATION'
    assert len(await app.state.db.query('SELECT slug FROM site_slug_claims WHERE site_id=$1', [row['id']])) == 2


async def test_process_control_and_logs_require_owned_managed_site(app_client):
    app, client, actor, host, headers = await authenticated(app_client)
    response = await client.post('/api/sites', headers=headers, json=valid())
    row = response.json()['site']; path = '/api/sites/' + row['id']
    assert (await client.post(path + '/process', headers=headers, json={'action': 'start', 'version': row['version']})).status_code == 400
    response = await client.patch(path, headers=headers, json={'command': 'python -m http.server 3000', 'version': row['version']})
    row = response.json()['site']
    response = await client.post(path + '/process', headers=headers, json={'action': 'start', 'version': row['version']})
    assert response.status_code == 200, response.text
    assert (await client.get(path + '/logs')).json() == {'logs': 'application started\n', 'truncated': False}
    events = await app.state.db.query("SELECT details FROM audit_events WHERE action LIKE 'site.%'")
    assert all('python' not in str(event['details']) for event in events)


@pytest.mark.parametrize('stage', ['project', 'logs'])
async def test_session_revocation_during_host_io_is_rechecked(stage, app_client):
    app, client, actor, host, headers = await authenticated(app_client)
    if stage == 'logs':
        response = await client.post('/api/sites', headers=headers, json=valid(command='python -m http.server 3000'))
        assert response.status_code == 200
        identity = response.json()['site']['id']
    original = host.call

    async def revoke_during_io(payload):
        response = await original(payload)
        if payload['op'] == ('site_project' if stage == 'project' else 'site_logs'):
            await app.state.db.query('DELETE FROM sessions WHERE user_id=$1', [actor['id']])
        return response

    host.call = revoke_during_io
    if stage == 'project':
        response = await client.post('/api/sites', headers=headers, json=valid())
        assert not await app.state.db.query('SELECT id FROM published_sites')
    else:
        response = await client.get('/api/sites/' + identity + '/logs')
        assert 'application started' not in response.text
    assert response.status_code == 401, response.text
