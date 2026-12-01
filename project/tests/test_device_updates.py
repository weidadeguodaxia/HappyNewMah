"""Update/rename authorization and backward-compatible real WebSocket protocol."""
import asyncio
import base64
import hashlib
import json
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from backend import device_releases
from backend.app import create_app
from backend.db import Database
from backend.devices import LiveConnection
from backend.domain import digest
from test_devices import ORIGIN, pair


@pytest.fixture
def signed_release(tmp_path, monkeypatch):
    return make_signed_release(tmp_path, monkeypatch)


@pytest.fixture
def signed_mac_release(tmp_path, monkeypatch):
    return make_signed_release(tmp_path, monkeypatch, 'macos')


def make_signed_release(tmp_path, monkeypatch, platform='windows'):
    key = Ed25519PrivateKey.generate()
    public = tmp_path / 'public.txt'
    public.write_text(base64.b64encode(key.public_key().public_bytes_raw()).decode())
    packages = tmp_path / 'releases'
    packages.mkdir()
    data = (b'PK' if platform == 'macos' else b'MZ') + b'x' * 2046
    extension = 'zip' if platform == 'macos' else 'exe'
    arch = 'arm64' if platform == 'macos' else 'amd64'
    sha = hashlib.sha256(data).hexdigest()
    package = packages / (sha + '.' + extension)
    package.write_bytes(data)
    metadata = {'format': 'HNM-CLIENT-UPDATE-1', 'version': '0.8.0' if platform == 'macos' else '0.3.0', 'platform': platform,
                'arch': arch, 'size': len(data), 'sha256': sha, 'path': '/device/releases/' + sha + '.' + extension}
    payload = json.dumps(metadata).encode()
    envelope = {'payload': base64.b64encode(payload).decode(), 'signature': base64.b64encode(key.sign(payload)).decode()}
    manifest = tmp_path / f'update-{arch}.json'
    manifest.write_text(json.dumps(envelope))
    monkeypatch.setattr(device_releases, 'MAC_DIST' if platform == 'macos' else 'DIST', tmp_path)
    monkeypatch.setattr(device_releases, 'PUBLIC', public)
    return envelope, metadata, package, manifest


async def test_rename_owner_csrf_validation_and_audit(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    route = '/api/devices/' + value['deviceId']
    assert (await client.patch(route, json={'name': 'x'})).status_code == 403
    for display in ('', ' ', 'x' * 81, 'bad\nname'):
        assert (await client.patch(route, headers=headers, json={'name': display})).status_code == 400
    assert (await client.patch(route, headers=headers, json={'name': 'x', 'ownerId': str(uuid4())})).status_code == 400
    response = await client.patch(route, headers=headers, json={'name': '  我的办公电脑 💻  '})
    assert response.status_code == 200 and response.json()['device']['name'] == '我的办公电脑 💻'
    other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('rename_other','Other','unused','admin',$1) RETURNING *", [actor['group_id']])
    from backend.domain import DomainError
    with pytest.raises(DomainError) as caught:
        await app.state.devices.rename(other, value['deviceId'], {'name': 'stolen'})
    assert caught.value.status == 404
    await client.delete(route, headers=headers)
    assert (await client.patch(route, headers=headers, json={'name': 'revoked'})).status_code == 404


async def test_web_update_requires_online_capability_separate_switch_and_idle(app_client, signed_release):
    app, client, actor, headers, value, _ = await pair(app_client)
    identity = value['deviceId']
    route = '/api/devices/' + identity + '/update'
    async def post(): return await client.post(route, headers=headers, json={})
    assert (await client.post(route, json={})).status_code == 403
    assert (await post()).json()['error']['code'] == 'DEVICE_OFFLINE'
    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, data): self.sent.append(data)
        async def close(self, **_): pass
    socket = Socket()
    live = LiveConnection(socket, digest(value['token']), enabled=True)
    app.state.devices.connections[identity] = live
    assert (await post()).json()['error']['code'] == 'CLIENT_UPDATE_UNSUPPORTED'
    live.update_capable = True; live.version = '0.2.0'
    assert (await post()).json()['error']['code'] == 'CLIENT_UPDATE_DISABLED'
    live.auto_update = True; live.enabled = False
    # Maintenance authorization is independent of the operation switch.
    response = await post()
    assert response.status_code == 200, response.text
    assert response.json()['sent'] and socket.sent[-1]['type'] == 'client_update'
    assert 'url' not in socket.sent[-1] and socket.sent[-1]['version'] == '0.3.0'
    assert (await post()).json()['error']['code'] == 'CLIENT_UPDATE_BUSY'
    live.update_request_at = 0; live.version = '0.3.0'
    assert (await post()).json()['error']['code'] == 'CLIENT_UP_TO_DATE'
    live.version = '0.2.0';live.enabled = True
    await app.state.devices.create_task(actor, identity, {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})
    assert (await post()).json()['error']['code'] == 'DEVICE_BUSY'
    live.update_state = 'downloading'
    blocked = await client.post('/api/devices/' + identity + '/tasks', headers=headers,
                                json={'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})
    assert blocked.json()['error']['code'] == 'CLIENT_UPDATE_BUSY'


async def test_signed_manifest_and_immutable_download_require_live_credentials(app_client, signed_release):
    app, client, _, headers, value, _ = await pair(app_client)
    envelope, metadata, package, manifest = signed_release
    assert (await client.get('/device/update/amd64')).status_code == 401
    auth = {'Authorization': 'Bearer ' + value['token']}
    assert (await client.get('/device/update/amd64', headers=auth)).json() == envelope
    assert (await client.get('/device/update/amd64?token=x', headers=auth)).status_code == 403
    assert (await client.get('/device/update/amd64', headers={**auth, 'Origin': ORIGIN})).status_code == 403
    response = await client.get(metadata['path'], headers=auth)
    assert response.status_code == 200 and hashlib.sha256(response.content).hexdigest() == metadata['sha256']
    tampered = {**envelope, 'signature': base64.b64encode(b'x' * 64).decode()}
    manifest.write_text(json.dumps(tampered))
    assert (await client.get('/device/update/amd64', headers=auth)).status_code == 503
    await client.delete('/api/devices/' + value['deviceId'], headers=headers)
    assert (await client.get(metadata['path'], headers=auth)).status_code == 401


async def test_alias_survives_legacy_reconnect_and_new_updater_heartbeat(app_client, signed_release):
    app, _, actor, password = app_client
    schema = app.state.db.schema
    def run():
        app = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(app, base_url=ORIGIN) as client:
            logged = client.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password})
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': logged.json()['csrfToken']}
            code = client.post('/api/devices/pairings', headers=headers, json={}).json()['code']
            paired = client.post('/device/pair', json={'code': code, 'name': 'HOSTNAME', 'platform': 'windows', 'clientVersion': '0.1.1'}).json()
            identity = paired['deviceId']; auth = {'Authorization': 'Bearer ' + paired['token']}
            route = '/api/devices/' + identity
            assert client.patch(route, headers=headers, json={'name': '我的工作电脑'}).status_code == 200
            for modern in (False, True):
                with client.websocket_connect('/device/connect', headers=auth) as ws:
                    hello = {'type': 'hello', 'protocol': 1, 'name': 'HOSTNAME', 'platform': 'windows', 'clientVersion': '0.2.0' if modern else '0.1.1', 'enabled': False, 'running': []}
                    updater = {'protocol': 1, 'autoUpdate': True, 'arch': 'amd64', 'state': 'idle', 'message': ''}
                    if modern: hello['updater'] = updater
                    ws.send_json(hello); assert ws.receive_json()['type'] == 'welcome'
                    listed = client.get('/api/devices').json()['devices'][0]
                    assert listed['name'] == '我的工作电脑' and listed['supportsUpdate'] == modern
                    if modern:
                        response = client.post(route + '/update', headers=headers, json={})
                        assert response.status_code == 200
                        assert ws.receive_json()['type'] == 'client_update'
                        ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': [], 'updater': {**updater, 'state': 'downloading', 'message': '正在下载'}})
                        assert ws.receive_json()['type'] == 'heartbeat_ack'
                        assert client.get('/api/devices').json()['devices'][0]['updateState'] == 'downloading'
                    client.portal.call(app.state.devices._disconnect, identity, app.state.devices.connections[identity])
                # Wait for the socket's finally block before registering the next generation.
                import time
                for _ in range(50):
                    if identity not in app.state.devices.connections: break
                    time.sleep(.02)
    await asyncio.to_thread(run)


async def test_macos_signed_update_downloads_are_platform_bound(app_client, signed_mac_release):
    app, client, actor, headers, windows, _ = await pair(app_client)
    code = (await client.post('/api/devices/pairings', headers=headers, json={})).json()['code']
    mac = (await client.post('/device/pair', json={'code': code, 'name': 'Mac', 'platform': 'macos', 'clientVersion': '0.6.0'})).json()
    envelope, metadata, package, manifest = signed_mac_release
    auth = {'Authorization': 'Bearer ' + mac['token']}
    assert (await client.get('/device/update/arm64')).status_code == 401
    assert (await client.get('/device/update/arm64', headers=auth)).json() == envelope
    assert (await client.get('/device/update/amd64', headers=auth)).status_code == 400
    downloaded = await client.get(metadata['path'], headers=auth)
    assert downloaded.status_code == 200 and downloaded.headers['content-type'] == 'application/zip'
    assert hashlib.sha256(downloaded.content).hexdigest() == metadata['sha256']
    assert (await client.get(metadata['path'], headers={'Authorization': 'Bearer ' + windows['token']})).status_code == 404
    assert (await client.get(metadata['path'].replace('.zip', '.exe'), headers=auth)).status_code == 404
    assert (await client.get('/device/update/arm64', headers={**auth, 'Origin': ORIGIN})).status_code == 403
    assert (await client.get(metadata['path'] + '?token=x', headers=auth)).status_code == 403
    manifest.write_text(json.dumps({**envelope, 'signature': base64.b64encode(b'x' * 64).decode()}))
    assert (await client.get('/device/update/arm64', headers=auth)).status_code == 503
    await client.delete('/api/devices/' + mac['deviceId'], headers=headers)
    assert (await client.get(metadata['path'], headers=auth)).status_code == 401


async def test_macos_web_update_negotiation_authorization_and_state(app_client, signed_mac_release):
    schema = app_client[0].state.db.schema
    actor, password = app_client[2:]
    def run():
        app = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(app, base_url=ORIGIN) as client:
            login = client.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password})
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': login.json()['csrfToken']}
            code = client.post('/api/devices/pairings', headers=headers, json={}).json()['code']
            mac = client.post('/device/pair', json={'code': code, 'name': 'Update Mac', 'platform': 'macos', 'clientVersion': '0.7.0'}).json()
            route = '/api/devices/' + mac['deviceId'] + '/update'
            with client.websocket_connect('/device/connect', headers={'Authorization': 'Bearer ' + mac['token']}) as ws:
                updater = {'protocol': 1, 'autoUpdate': False, 'arch': 'arm64', 'state': 'idle', 'message': ''}
                ws.send_json({'type': 'hello', 'protocol': 1, 'name': 'Update Mac', 'platform': 'macos', 'clientVersion': '0.7.0', 'enabled': False, 'running': [], 'updater': updater, 'network': {'protocol': 1, 'enabled': True}})
                assert ws.receive_json()['type'] == 'welcome'
                listed = client.get('/api/devices').json()['devices'][0]
                assert listed['supportsUpdate'] and listed['networkEnabled'] and not listed['enabled']
                assert client.post(route, headers=headers, json={}).json()['error']['code'] == 'CLIENT_UPDATE_DISABLED'
                ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': [], 'updater': {**updater, 'autoUpdate': True}})
                assert ws.receive_json()['type'] == 'heartbeat_ack'
                result = client.post(route, headers=headers, json={})
                assert result.status_code == 200 and result.json()['version'] == '0.8.0'
                command = ws.receive_json()
                assert command['type'] == 'client_update' and command['version'] == '0.8.0' and 'url' not in command
                ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': [], 'updater': {**updater, 'autoUpdate': True, 'state': 'restarting', 'message': '正在更新'}})
                assert ws.receive_json()['type'] == 'heartbeat_ack'
                assert client.get('/api/devices').json()['devices'][0]['updateState'] == 'restarting'
    await asyncio.wait_for(asyncio.to_thread(run), 30)
