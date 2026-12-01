import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from dotenv import load_dotenv

from backend.app import create_app
from backend.db import Database
from backend.domain import compact, digest
from backend.runtime_client import RuntimeError, RuntimeClient, container_status, profile_list, capabilities
from backend.security import hash_password, verify_password, token

# The test runner can explicitly select the same protected development env.
if os.getenv('HM_ENV_FILE'):
    load_dotenv(os.environ['HM_ENV_FILE'], override=False)


async def test_existing_session_and_password_format_survive_python_migration(app_client):
    app, client, admin, password = app_client
    # Existing session is inserted with the same SHA-256/base64url contract.
    value, csrf = token(), token()
    await app.state.db.query("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval '1 hour')", [digest(value), admin['id'], csrf])
    client.cookies.set('hm_session', value)
    response = await client.get('/api/session')
    assert response.status_code == 200
    assert response.json()['csrfToken'] == csrf
    assert response.json()['user']['id'] == str(admin['id'])
    assert await verify_password(password, admin['password_hash'])
    assert (await client.post('/api/logout', headers={'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': csrf}, json={})).status_code == 200
    assert (await client.get('/api/session')).status_code == 401


async def test_react_assets_are_served_without_project_or_environment_files(app_client):
    app, client, *_ = app_client
    index = await client.get('/')
    assert index.status_code == 200 and 'assets/' in index.text and 'root' in index.text
    assert "script-src 'self'" in index.headers['content-security-policy']
    for path in ['/.env', '/backend/app.py', '/migrations/001_foundation.sql', '/api/not-found', '/assets/../backend/app.py']:
        assert (await client.get(path)).status_code in (401, 404)
    assert (await client.get('/profiles')).status_code == 200
    for name in (Path(__file__).resolve().parent.parent / 'frontend/dist/assets').glob('*'):
        if name.suffix in ('.js', '.css'):
            response = await client.get('/assets/' + name.name)
            assert response.status_code == 200
            assert ('javascript' if name.suffix == '.js' else 'css') in response.headers['content-type']


async def test_request_body_limits_and_origin_rejection(app_client):
    _, client, *_ = app_client
    path = '/api/login'
    assert (await client.post(path, json={})).status_code == 403
    origin = {'Origin': 'http://127.0.0.1:4174'}
    assert (await client.post(path, content='not-json', headers={**origin, 'Content-Type': 'application/json'})).status_code == 400
    assert (await client.post(path, content='{}', headers=origin)).status_code == 415
    assert (await client.post(path, content='x' * 16385, headers={**origin, 'Content-Type': 'application/json'})).status_code == 413
    assert (await client.post(path, json={}, headers={**origin, 'Sec-Fetch-Site': 'cross-site'})).status_code == 403


def test_actual_deployed_runtime_contract_distinguishes_reserved_and_observed():
    fixture = json.loads((Path(__file__).resolve().parent.parent / 'test/fixtures/host-runtime-contract.json').read_text())
    owner = fixture['profileList']['user_id']
    snapshot = profile_list(fixture['profileList'], owner)
    assert snapshot['reservations'][0]['running'] is True
    assert snapshot['observations'][0]['state'] == 'stopped'
    status = container_status(fixture['stoppedContainer'], owner)
    assert status['registryState'] == 'ready' and status['running'] is False
    assert capabilities(fixture['profileList'])['network'] == 'none'
    bad = {**fixture['profileList'], 'runtime_observations': [{'name': 'unmanaged', 'state': 'running'}]}
    with pytest.raises(RuntimeError):
        profile_list(bad, owner)
    with pytest.raises(RuntimeError):
        container_status({**fixture['stoppedContainer'], 'running': None}, owner)


async def test_unix_protocol_is_bounded_and_rejects_arbitrary_commands(tmp_path):
    path = str(tmp_path / 'control.sock')
    received = []
    async def handle(reader, writer):
        received.append(json.loads(await reader.readline()))
        writer.write(b'{"ok":true}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    server = await asyncio.start_unix_server(handle, path=path)
    async with server:
        assert await RuntimeClient(path).call({'op': 'list_users'}) == {'ok': True}
        assert received == [{'op': 'list_users'}]
        for payload in [{'op': 'delete_user'}, {'op': 'create_user', 'user_id': 'name'}, {'op': 'profile', 'user_id': str(uuid4()), 'operation': 'create', 'profile': '../root'}]:
            with pytest.raises(RuntimeError, match='运行控制器'):
                await RuntimeClient(path).call(payload)
    server.close()
    await server.wait_closed()


@pytest.mark.parametrize('size', [1048575, 1048576, 1048577])
async def test_runtime_response_one_mib_boundary(tmp_path, size):
    path = str(tmp_path / 'large.sock')
    wire = b'{"ok":true,"text":"' + b'x' * (size - 22) + b'"}\n'
    assert len(wire) == size
    async def respond(reader, writer):
        await reader.readline()
        writer.write(wire)
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    server = await asyncio.start_unix_server(respond, path=path)
    async with server:
        if size <= 1048576:
            result = await RuntimeClient(path).call({'op': 'list_users'})
            assert result['text'] == 'x' * (size - 22)
        else:
            with pytest.raises(RuntimeError) as error:
                await RuntimeClient(path).call({'op': 'list_users'})
            assert error.value.code == 'INVALID_RUNTIME_RESPONSE'

async def test_numbered_sql_parameters_and_literal_percent_are_compatible(app_client):
    app, *_ = app_client
    row = await app.state.db.one("SELECT 'value%' AS value")
    assert row['value'] == 'value%'
    row = await app.state.db.one('SELECT $2::integer AS second, $1::integer + $1::integer AS doubled', [4, 9])
    assert row == {'second': 9, 'doubled': 8}


async def test_runtime_transport_timeout_and_host_errors_do_not_leak_content(tmp_path):
    path = str(tmp_path / 'silent.sock')
    tasks = set()
    async def silent(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)
    server = await asyncio.start_unix_server(silent, path=path)
    async with server:
        with pytest.raises(RuntimeError) as error:
            await RuntimeClient(path, timeout=.03).call({'op': 'list_users'})
        assert error.value.code == 'CONTROLLER_TIMEOUT'
    if tasks:
        await asyncio.gather(*tasks)
    server.close()
    await server.wait_closed()
    path2 = str(tmp_path / 'error.sock')
    async def host_error(reader, writer):
        await reader.readline()
        writer.write(b'{"ok":false,"error":{"code":"runtime_rejected","message":"SECRET /private/path"}}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    server = await asyncio.start_unix_server(host_error, path=path2)
    async with server:
        with pytest.raises(RuntimeError) as error:
            await RuntimeClient(path2).call({'op': 'list_users'})
        assert error.value.code == 'HOST_RUNTIME_REJECTED'
        assert 'SECRET' not in str(error.value)
    server.close()
    await server.wait_closed()

@pytest.mark.parametrize('observed,expected', [('stopped','GATEWAY_START_FAILED'), ('failed','GATEWAY_START_FAILED'), ('unknown','HOST_DOCKER_FAILED'), ('running',None)])
async def test_docker_failed_start_is_reconciled_before_retry_or_completion(observed, expected):
    from backend.runtime import RuntimeWorker
    worker = RuntimeWorker(None, None)
    calls = []
    async def host(job, payload):
        calls.append(payload)
        raise RuntimeError('HOST_DOCKER_FAILED')
    async def container(job):
        return {'present':True,'running':True}
    async def snapshot(job):
        return {'reservations':[{'name':'default','running':True,'enabled':False,'uncertain':True}], 'observations':[{'name':'default','state':observed,'enabled':False}]}
    worker.host, worker.read_container, worker.observe = host, container, snapshot
    payload={'op':'profile','user_id':str(uuid4()),'profile':'default'}
    if expected:
        with pytest.raises(RuntimeError) as result:
            await worker.start_gateway({},payload)
        assert result.value.code==expected
    else:
        await worker.start_gateway({},payload)
    assert len(calls)==1


async def test_failed_start_with_unavailable_readback_still_retains_unknown_outcome():
    from backend.runtime import RuntimeWorker
    worker=RuntimeWorker(None,None)
    async def host(job,payload):raise RuntimeError('HOST_DOCKER_FAILED')
    async def container(job):raise RuntimeError('CONTROLLER_TIMEOUT')
    worker.host,worker.read_container=host,container
    with pytest.raises(RuntimeError) as result:
        await worker.start_gateway({}, {'op':'profile','profile':'default'})
    assert result.value.code=='HOST_DOCKER_FAILED'
