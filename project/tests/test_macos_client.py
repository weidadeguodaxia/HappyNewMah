"""macOS binding and downloads; protocol tests do not claim Mac runtime validation."""
import asyncio
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import create_app
from backend.db import Database
from test_devices import ORIGIN, login


async def test_macos_pairing_platform_and_single_use(app_client):
    app, client, actor, headers = await login(app_client)
    code = (await client.post('/api/devices/pairings', headers=headers, json={})).json()['code']
    body = {'code': code, 'name': 'M1 Mac', 'platform': 'linux', 'clientVersion': '0.5.0'}
    rejected = await client.post('/device/pair', json=body)
    assert rejected.status_code == 400
    assert rejected.json()['error']['code'] == 'DEVICE_PLATFORM_UNSUPPORTED'
    response = await client.post('/device/pair', json={**body, 'platform': 'macos'})
    assert response.status_code == 200
    listed = (await client.get('/api/devices')).json()['devices'][0]
    assert listed['platform'] == 'macos' and not listed['enabled']
    assert not listed['supportsUpdate']
    assert (await client.post('/device/pair', json={**body, 'platform': 'macos'})).status_code == 401


async def test_macos_download_login_manifest_and_bytes(app_client):
    _, client, _, _ = app_client
    assert (await client.get('/api/device-client/macos')).status_code == 401
    diagnostic_url = '/api/device-client/macos/lan-diagnostic'
    assert (await client.get(diagnostic_url)).status_code == 401
    assert (await client.get('/api/device-client/macos/manifest')).status_code == 401
    await login(app_client)
    response = await client.get('/api/device-client/macos/manifest')
    package = Path(__file__).resolve().parents[1] / 'clients/macos/dist/HappyNewMah-macOS-arm64.zip'
    if not package.exists():
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'DEVICE_CLIENT_NOT_BUILT'
        return
    assert response.status_code == 200
    metadata = response.json()
    assert metadata['platform'] == 'macos-arm64'
    artifact = next(a for a in json.loads(package.with_name('manifest.json').read_text())['artifacts'] if a['name'] == package.name)
    assert metadata['signed'] is (artifact['signed'] is True and artifact['sha256'] == metadata['sha256'])
    assert metadata['notarized'] is False
    assert metadata['runtimeVerified'] is False
    result = await client.get('/api/device-client/macos')
    assert result.status_code == 200 and result.headers['content-type'] == 'application/zip'
    assert len(result.content) == metadata['size']
    assert hashlib.sha256(result.content).hexdigest() == metadata['sha256']
    assert result.content == package.read_bytes()
    assert 'lanDiagnosticVersion' not in metadata
    assert (await client.get(diagnostic_url)).status_code == 404
    assert (await client.get('/api/device-client/macos/arm64')).status_code == 404
    assert (await client.get('/api/device-client/macos/../linux')).status_code == 404


async def test_macos_websocket_without_windows_updater(app_client):
    app, _, actor, password = app_client
    schema = app.state.db.schema

    def protocol():
        app = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(app, base_url=ORIGIN) as client:
            session = client.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password}).json()
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': session['csrfToken']}
            code = client.post('/api/devices/pairings', headers=headers, json={}).json()['code']
            paired = client.post('/device/pair', json={'code': code, 'name': 'Mac protocol test', 'platform': 'macos', 'clientVersion': '0.5.0'}).json()
            identity = paired['deviceId']
            with client.websocket_connect('/device/connect', headers={'Authorization': 'Bearer ' + paired['token']}) as ws:
                ws.send_json({'type': 'hello', 'protocol': 1, 'name': 'M1 Mac', 'platform': 'macos',
                    'clientVersion': '0.5.0', 'enabled': True, 'running': [],
                    'control': {'protocol': 1, 'fullControl': False, 'approvalSeconds': 60},
                    'network': {'protocol': 1, 'enabled': False}})
                assert ws.receive_json()['type'] == 'welcome'
                listed = client.get('/api/devices').json()['devices'][0]
                assert listed['online'] and listed['platform'] == 'macos' and not listed['supportsUpdate']
                assert client.post(f'/api/devices/{identity}/update', headers=headers, json={}).status_code == 409
                task = client.post(f'/api/devices/{identity}/tasks', headers=headers,
                    json={'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}).json()['task']
                assert ws.receive_json()['taskId'] == task['id']
                ws.send_json({'type': 'task', 'taskId': task['id'], 'state': 'succeeded', 'result': {'platform': 'macos', 'architecture': 'arm64', 'mock': True}})
                assert ws.receive_json()['type'] == 'task_ack'
                ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': []})
                assert ws.receive_json()['type'] == 'heartbeat_ack'
                assert not client.get('/api/devices').json()['devices'][0]['enabled']
                assert client.delete(f'/api/devices/{identity}', headers=headers).status_code == 200
                with pytest.raises(WebSocketDisconnect):
                    ws.receive_json()
            assert client.get('/device/update/arm64', headers={'Authorization': 'Bearer ' + paired['token']}).status_code == 401

    await asyncio.wait_for(asyncio.to_thread(protocol), 30)
