"""Real PostgreSQL ownership, durable task state, and ASGI WebSocket integration."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app import create_app
from backend.db import Database
from backend.devices import DeviceService, LiveConnection, authenticate_device, device_view, pair_source, validate_action
from backend.db import ROOT
from backend.domain import DomainError, digest

ORIGIN = 'http://127.0.0.1:4174'


async def login(app_client):
    app, client, actor, password = app_client
    response = await client.post('/api/login', headers={'Origin': ORIGIN},
                                 json={'username': actor['username'], 'password': password})
    assert response.status_code == 200
    return app, client, actor, {'Origin': ORIGIN, 'X-CSRF-Token': response.json()['csrfToken']}


async def pair(app_client):
    app, client, actor, headers = await login(app_client)
    pairing = await client.post('/api/devices/pairings', headers=headers, json={})
    assert pairing.status_code == 200, pairing.text
    response = await client.post('/device/pair', json={
        'code': pairing.json()['code'], 'name': 'Windows test', 'platform': 'windows', 'clientVersion': '0.1.0'})
    assert response.status_code == 200, response.text
    return app, client, actor, headers, response.json(), pairing.json()['code']


async def test_authorization_wait_owner_deadline_and_confirmed_cancellation(app_client):
    app, client, actor, headers, paired, _ = await pair(app_client)
    identity = paired['deviceId']
    class Socket:
        sent = []
        async def send_json(self, value): self.sent.append(value)
    socket = Socket()
    service = app.state.devices
    service.connections[identity] = LiveConnection(socket, digest(paired['token']), enabled=True)
    task = (await service.create_task(actor, identity, {
        'requestId': str(uuid4()), 'action': 'shell.exec', 'params': {'command': 'Get-Date'}}))['task']
    await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'awaiting_approval'})
    response = await client.get('/api/devices/authorization-waits')
    assert response.status_code == 200
    wait = response.json()['waits'][0]
    assert wait['taskId'] == task['id'] and wait['deviceName'] == 'Windows test'
    assert datetime.fromisoformat(wait['deadline']) - task['createdAt'] == timedelta(seconds=60)
    other = await app.state.db.one("""INSERT INTO users(username,display_name,password_hash,group_id)
        VALUES('wait_other','Other','unused',$1) RETURNING *""", [actor['group_id']])
    assert (await service.authorization_waits(other))['waits'] == []
    await app.state.db.query("UPDATE device_tasks SET created_at=now()-interval '61 seconds' WHERE id=$1", [task['id']])
    await service.expire_approvals()
    await service.expire_approvals()
    assert socket.sent.count({'type': 'cancel', 'taskId': task['id']}) == 1
    stored = await service.get_task(actor, identity, task['id'])
    assert stored['task']['cancelRequested'] and stored['task']['state'] == 'awaiting_approval'
    await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'cancelled'})
    assert (await client.get('/api/devices/authorization-waits')).json()['waits'] == []
    # One minute is the approval deadline; already running operations keep their execution limit.
    task = (await service.create_task(actor, identity, {
        'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}))['task']
    await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'running'})
    await app.state.db.query("UPDATE device_tasks SET created_at=now()-interval '61 seconds' WHERE id=$1", [task['id']])
    await service.expire_approvals()
    assert not (await service.get_task(actor, identity, task['id']))['task']['cancelRequested']
    client.cookies.clear()
    assert (await client.get('/api/devices/authorization-waits')).status_code == 401


def test_control_hello_compatibility_and_main_switch_are_independent():
    service = DeviceService(None)
    live = LiveConnection(None, 'unused', enabled=True)
    assert not live.control_capable and not live.full_control
    control = {'protocol': 1, 'fullControl': True, 'approvalSeconds': 60}
    service._control(live, control, initial=True)
    assert live.full_control and not live.unattended
    before = service._visible_state(live)
    service._control(live, {**control, 'unattended': True})
    assert live.unattended and before != service._visible_state(live)
    row = {'id': uuid4(), 'name': 'Test', 'platform': 'windows', 'client_version': '0.6.0',
           'revoked_at': None, 'last_seen_at': None, 'created_at': None}
    assert device_view(row, live)['unattended']
    assert not device_view(row)['unattended']
    row['revoked_at'] = datetime.now(timezone.utc)
    assert not device_view(row, live)['unattended']
    service._control(live, control)
    assert not live.unattended  # Older clients omit the optional flag.
    live.enabled = False
    service._control(live, control)
    service._control(live, {**control, 'unattended': True})
    assert not live.full_control and not live.unattended
    for invalid in ({**control, 'fullControl': 1}, {**control, 'approvalSeconds': 120},
                    {**control, 'unattended': 1}, {**control, 'unattended': None}):
        with pytest.raises(DomainError): service._control(live, invalid)


@pytest.mark.parametrize('action,params', [
    ('system.info', {'ownerId': str(uuid4())}), ('shell.exec', {'command': 'x', 'timeoutSeconds': True}),
    ('shell.exec', {'command': 'x', 'timeoutSeconds': 601}), ('shell.exec', {'command': ''}),
    ('fs.list', {'path': 'x\x00y'}), ('fs.read', {'path': 'x', 'maxBytes': 100000}),
    ('browser.open', {'url': 'file:///C:/Windows'}), ('browser.open', {'url': 'https://u:p@example.com'}),
    ('desktop.click', {'x': True, 'y': 1}), ('desktop.key', {'keys': []}),
    ('desktop.move', {'x': 1}), ('desktop.move', {'x': 1.5, 'y': 2}),
    ('desktop.move', {'x': 1, 'y': 2, 'button': 'left'}),
    ('desktop.drag', {'x': 1, 'y': 2, 'toX': 3}),
    ('desktop.drag', {'x': 1, 'y': 2, 'toX': None, 'toY': 4}),
    ('desktop.drag', {'x': 1, 'y': 2, 'toX': True, 'toY': 4}),
    ('desktop.drag', {'x': 1, 'y': 2, 'toX': 3, 'toY': 65537}),
    ('desktop.key', {'keys': ['ALT', 'bad\nkey']}), ('arbitrary', {}),
    ('files.upload', {'path': 'x', 'transferId': '../other'}),
])
def test_operation_schema_rejects_ambiguous_or_privileged_fields(action, params):
    with pytest.raises(DomainError):
        validate_action(action, params)


def test_safe_and_sensitive_operation_parameters_stay_explicit():
    assert validate_action('system.info', {}) == ('system.info', {})
    assert validate_action('shell.exec', {'command': 'Get-Date'})[1] == {'command': 'Get-Date'}
    assert validate_action('desktop.key', {'keys': ['CTRL', 'A']})[1]['keys'] == ['CTRL', 'A']
    for action, params in [('desktop.session.start', {}), ('desktop.session.end', {}),
                           ('desktop.move', {'x': -100, 'y': 20}),
                           ('desktop.drag', {'x': 1, 'y': 2, 'toX': 300, 'toY': 400})]:
        assert validate_action(action, params) == (action, params)


@pytest.mark.parametrize('action,params', [
    ('desktop.session.start', {}),
    ('desktop.session.end', {}),
    ('desktop.move', {'x': 100, 'y': 200}),
    ('desktop.drag', {'x': 100, 'y': 200, 'toX': 300, 'toY': 400}),
])
async def test_pointer_commands_are_dispatched_and_cancelled(app_client, action, params):
    app, client, actor, headers, value, _ = await pair(app_client)
    identity = value['deviceId']
    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, value): self.sent.append(value)
        async def close(self, **_): pass
    socket = Socket()
    app.state.devices.connections[identity] = LiveConnection(socket, digest(value['token']), enabled=True)
    route = '/api/devices/' + identity + '/tasks'
    request = {'requestId': str(uuid4()), 'action': action, 'params': params}
    response = await client.post(route, headers=headers, json=request)
    assert response.status_code == 200, response.text
    task = response.json()['task']
    assert socket.sent[0]['action'] == action and socket.sent[0]['params'] == params
    assert (await client.post(route, headers=headers, json=request)).json()['replayed']
    assert len(socket.sent) == 1
    assert (await client.post(route + '/' + task['id'] + '/cancel', headers=headers, json={})).status_code == 200
    assert socket.sent[-1] == {'type': 'cancel', 'taskId': task['id']}


def test_pair_limit_proxy_identity_is_trusted_only_on_the_fixed_ingress_socket():
    request = SimpleNamespace(scope={'server': ('127.0.0.1', 4174)},
                              headers={'x-hnm-device-client-ip': '1.1.1.1'},
                              client=SimpleNamespace(host='10.88.2.10'))
    assert pair_source(request) == '10.88.2.10'
    request.scope['server'] = ('/another/platform.sock', None)
    assert pair_source(request) == '10.88.2.10'
    request.scope['server'] = (str(ROOT / '.device-ingress/device.sock'), None)
    assert pair_source(request) == '1.1.1.1'
    request.headers['x-hnm-device-client-ip'] = 'not-an-ip'
    assert pair_source(request) == '10.88.2.10'


async def test_pairing_auth_csrf_expiry_single_use_and_credentials_are_digests(app_client):
    app, client, actor, _ = app_client
    assert (await client.get('/api/devices')).status_code == 401
    app, client, actor, headers = await login(app_client)
    assert (await client.post('/api/devices/pairings', json={})).status_code == 403
    assert (await client.post('/api/devices/pairings', headers={**headers, 'Origin': 'https://evil.invalid'}, json={})).status_code == 403
    assert (await client.post('/api/devices/pairings', headers=headers, json={'ownerId': str(uuid4())})).status_code == 400
    pairing = (await client.post('/api/devices/pairings', headers=headers, json={})).json()
    body = {'code': pairing['code'], 'name': 'My PC', 'platform': 'windows', 'clientVersion': '0.1.0'}
    assert (await client.post('/device/pair', headers={'Origin': ORIGIN}, json=body)).status_code == 403
    response = await client.post('/device/pair', json=body)
    assert response.status_code == 200
    value = response.json()
    saved = await app.state.db.one('SELECT * FROM devices WHERE id=$1', [value['deviceId']])
    assert saved['token_hash'] == digest(value['token']) and saved['token_hash'] != value['token']
    stored_code = await app.state.db.one('SELECT * FROM device_pairings WHERE owner_id=$1', [actor['id']])
    assert stored_code['code_hash'] == digest(pairing['code']) and stored_code['consumed_at'] is not None
    assert (await client.post('/device/pair', json=body)).status_code == 401
    listing = (await client.get('/api/devices')).json()
    assert listing['devices'][0]['id'] == value['deviceId']
    assert 'token' not in json.dumps(listing) and not listing['devices'][0]['online']
    expired = (await client.post('/api/devices/pairings', headers=headers, json={})).json()
    await app.state.db.query("UPDATE device_pairings SET expires_at=now()-interval '1 second' WHERE code_hash=$1", [digest(expired['code'])])
    assert (await client.post('/device/pair', json={**body, 'code': expired['code']})).status_code == 401


async def test_replacement_pairing_invalidates_previous_code(app_client):
    app, client, actor, headers = await login(app_client)
    first = (await client.post('/api/devices/pairings', headers=headers, json={})).json()
    second = (await client.post('/api/devices/pairings', headers=headers, json={})).json()
    assert first['code'] != second['code']
    body = {'name': 'PC', 'platform': 'windows', 'clientVersion': '0.1'}
    assert (await client.post('/device/pair', json={**body, 'code': first['code']})).status_code == 401
    assert (await client.post('/device/pair', json={**body, 'code': second['code']})).status_code == 200


async def test_admin_is_not_another_devices_owner_and_token_tracks_revocation(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    group = await app.state.db.one('SELECT group_id FROM users WHERE id=$1', [actor['id']])
    other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('other_device_owner','Other','not-used','admin',$1) RETURNING *", [group['group_id']])
    for operation in (
        lambda: app.state.devices.list_tasks(other, value['deviceId']),
        lambda: app.state.devices.revoke(other, value['deviceId']),
        lambda: app.state.devices.create_task(other, value['deviceId'], {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}),
    ):
        with pytest.raises(DomainError) as caught:
            await operation()
        assert caught.value.status == 404
    device = await authenticate_device(app.state.db, 'Bearer ' + value['token'])
    assert str(device['owner_id']) == str(actor['id'])
    assert (await client.delete('/api/devices/' + value['deviceId'], headers=headers)).status_code == 200
    with pytest.raises(DomainError) as caught:
        await authenticate_device(app.state.db, 'Bearer ' + value['token'])
    assert caught.value.status == 401


async def test_native_unbind_revokes_server_credential_and_rejects_browser_origin(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    auth = {'Authorization': 'Bearer ' + value['token']}
    assert (await client.delete('/device/self', headers={**auth, 'Origin': ORIGIN})).status_code == 403
    assert (await client.delete('/device/self', headers=auth)).json() == {'ok': True}
    assert (await client.delete('/device/self', headers=auth)).status_code == 401
    row = await app.state.db.one('SELECT revoked_at FROM devices WHERE id=$1', [value['deviceId']])
    assert row['revoked_at'] is not None


async def test_owner_disabling_and_group_policy_revoke_device_access(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    auth = 'Bearer ' + value['token']
    await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [actor['id']])
    with pytest.raises(DomainError):
        await authenticate_device(app.state.db, auth)
    await app.state.db.query("UPDATE users SET status='active' WHERE id=$1", [actor['id']])
    await app.state.db.query("UPDATE user_groups SET permissions=permissions || '{\"startProfile\":false}'::jsonb WHERE id=$1", [actor['group_id']])
    with pytest.raises(DomainError):
        await authenticate_device(app.state.db, auth)


async def test_offline_disabled_and_busy_prevent_new_operations_and_idempotency_is_stable(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    identity = value['deviceId']
    request = {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}
    route = '/api/devices/' + identity + '/tasks'
    assert (await client.post(route, headers=headers, json=request)).json()['error']['code'] == 'DEVICE_OFFLINE'
    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, value): self.sent.append(value)
        async def close(self, **_): pass
    socket = Socket()
    live = LiveConnection(socket, digest(value['token']))
    app.state.devices.connections[identity] = live
    assert (await client.post(route, headers=headers, json=request)).json()['error']['code'] == 'DEVICE_DISABLED'
    live.enabled = True
    first = await client.post(route, headers=headers, json=request)
    assert first.status_code == 200, first.text
    assert socket.sent[0]['type'] == 'command'
    replay = await client.post(route, headers=headers, json=request)
    assert replay.json()['replayed'] and replay.json()['task']['id'] == first.json()['task']['id']
    assert len(socket.sent) == 1
    conflict = await client.post(route, headers=headers, json={**request, 'action': 'browser.snapshot'})
    assert conflict.status_code == 409
    busy = await client.post(route, headers=headers, json={**request, 'requestId': str(uuid4())})
    assert busy.json()['error']['code'] == 'DEVICE_BUSY'
    task_id = first.json()['task']['id']
    cancelled = await client.post(route + '/' + task_id + '/cancel', headers=headers, json={})
    assert cancelled.json()['task']['state'] == 'queued' and cancelled.json()['task']['cancelRequested']
    assert socket.sent[-1] == {'type': 'cancel', 'taskId': task_id}
    await app.state.devices._update_task(identity, {'type': 'task', 'taskId': task_id, 'state': 'cancelled'})
    state = (await client.get(route)).json()['tasks'][0]
    assert state['state'] == 'cancelled'


async def test_socket_disconnect_keeps_unknown_until_reconciled_and_terminal_result_is_immutable(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    identity = value['deviceId']
    class Socket:
        async def send_json(self, value): pass
        async def close(self, **_): pass
    live = LiveConnection(Socket(), digest(value['token']), enabled=True)
    app.state.devices.connections[identity] = live
    request = {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}
    created = await app.state.devices.create_task(actor, identity, request)
    task_id = created['task']['id']
    await app.state.devices._disconnect(identity, live)
    row = await app.state.db.one('SELECT * FROM device_tasks WHERE id=$1', [task_id])
    assert row['state'] == 'unknown'
    app.state.devices.connections[identity] = LiveConnection(Socket(), digest(value['token']), enabled=True)
    with pytest.raises(DomainError) as caught:
        await app.state.devices.create_task(actor, identity, {**request, 'requestId': str(uuid4())})
    assert caught.value.code == 'DEVICE_BUSY'
    result = {'type': 'task', 'taskId': task_id, 'state': 'succeeded', 'result': {'os': 'windows'}}
    await app.state.devices._update_task(identity, result)
    await app.state.devices._update_task(identity, result)
    with pytest.raises(DomainError):
        await app.state.devices._update_task(identity, {**result, 'result': {'os': 'tampered'}})
    assert (await app.state.devices.get_task(actor, identity, task_id))['task']['state'] == 'succeeded'


@pytest.mark.parametrize('action,params,seconds', [
    ('system.info', {}, 600),
    ('files.upload', {'path': 'C:\\Users\\test\\large.bin', 'transferId': str(uuid4())}, 86400),
    ('files.download', {'path': 'C:\\Users\\test\\large.bin', 'transferId': str(uuid4())}, 86400),
])
async def test_file_transfer_task_deadline_is_24_hours_other_actions_ten_minutes(app_client, action, params, seconds):
    app, _, actor, _, value, _ = await pair(app_client)
    identity = value['deviceId']
    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, value): self.sent.append(value)
        async def close(self, **_): pass
    socket = Socket()
    app.state.devices.connections[identity] = LiveConnection(socket, digest(value['token']), enabled=True)
    created = await app.state.devices.create_task(actor, identity,
        {'requestId': str(uuid4()), 'action': action, 'params': params})
    task = created['task']
    assert (task['expiresAt'] - task['createdAt']).total_seconds() == seconds
    assert socket.sent[0]['expiresAt'] == task['expiresAt'].isoformat()


async def test_real_asgi_websocket_handshake_heartbeat_command_result_and_revocation(app_client):
    app, _, actor, password = app_client
    schema = app.state.db.schema
    def run():
        app = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(app, base_url=ORIGIN) as client:
            logged = client.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password})
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': logged.json()['csrfToken']}
            code = client.post('/api/devices/pairings', headers=headers, json={}).json()['code']
            paired = client.post('/device/pair', json={'code': code, 'name': 'WS PC', 'platform': 'windows', 'clientVersion': '0.1.0'}).json()
            identity = paired['deviceId']
            auth = {'Authorization': 'Bearer ' + paired['token']}
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect('/device/connect?token=' + paired['token']):
                    pass
            with client.websocket_connect('/device/connect', headers=auth) as ws:
                ws.send_json({'type': 'hello', 'protocol': 1, 'name': 'WS PC', 'platform': 'windows',
                              'clientVersion': '0.1.0', 'enabled': True, 'running': [],
                              'control': {'protocol': 1, 'fullControl': False, 'unattended': True, 'approvalSeconds': 60}})
                assert ws.receive_json() == {'type': 'welcome', 'deviceId': identity, 'heartbeatSeconds': 20, 'unknownTaskIds': []}
                ws.send_json({'type': 'heartbeat', 'enabled': True, 'running': []})
                assert ws.receive_json() == {'type': 'heartbeat_ack'}
                listed = client.get('/api/devices').json()['devices'][0]
                assert listed['online'] and listed['enabled'] and listed['unattended']
                created = client.post('/api/devices/' + identity + '/tasks', headers=headers,
                                      json={'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})
                assert created.status_code == 200, created.text
                message = ws.receive_json()
                assert message['type'] == 'command' and message['action'] == 'system.info'
                ws.send_json({'type': 'task', 'taskId': message['taskId'], 'state': 'succeeded', 'result': {'os': 'Windows'}})
                assert ws.receive_json() == {'type': 'task_ack', 'taskId': message['taskId'], 'state': 'succeeded'}
                ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': []})
                assert ws.receive_json() == {'type': 'heartbeat_ack'}
                assert not client.get('/api/devices').json()['devices'][0]['unattended']
                tasks = client.get('/api/devices/' + identity + '/tasks').json()['tasks']
                assert tasks[0]['state'] == 'succeeded' and tasks[0]['result'] == {'os': 'Windows'}
                response = client.delete('/api/devices/' + identity, headers=headers)
                assert response.status_code == 200
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_json()
                assert closed.value.code == 1008
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect('/device/connect', headers=auth):
                    pass
    await asyncio.wait_for(asyncio.to_thread(run), 30)


async def test_pair_rate_limit_is_persistent_and_malformed_attempts_count(app_client):
    app = app_client[0]
    for _ in range(60):
        with pytest.raises(DomainError) as caught:
            await app.state.devices.pair({}, 'bounded-test-ip')
        assert caught.value.status == 400
    with pytest.raises(DomainError) as caught:
        await app.state.devices.pair({}, 'bounded-test-ip')
    assert caught.value.status == 429


async def test_unseen_report_only_reconciles_unknown_without_replaying(app_client):
    app, client, actor, headers, value, _ = await pair(app_client)
    identity = value['deviceId']
    class Socket:
        async def send_json(self, value): pass
        async def close(self, **_): pass
    live = LiveConnection(Socket(), digest(value['token']), enabled=True)
    app.state.devices.connections[identity] = live
    created = await app.state.devices.create_task(actor, identity,
        {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})
    task_id = created['task']['id']
    report = {'type': 'task', 'taskId': task_id, 'state': 'interrupted',
              'unseen': True, 'error': '本机未收到此任务，未执行'}
    with pytest.raises(DomainError) as caught:
        await app.state.devices._update_task(identity, report)
    assert caught.value.code == 'DEVICE_STATE_CONFLICT'
    await app.state.devices._disconnect(identity, live)
    with pytest.raises(DomainError):
        await app.state.devices._update_task(identity, {**report, 'result': {'executed': True}})
    schema = app.state.db.schema
    def reconnect():
        service = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(service, base_url=ORIGIN) as native:
            with native.websocket_connect('/device/connect', headers={'Authorization': 'Bearer ' + value['token']}) as ws:
                ws.send_json({'type': 'hello', 'protocol': 1, 'name': 'Recovered PC', 'platform': 'windows',
                              'clientVersion': '0.1.0', 'enabled': True, 'running': []})
                welcome = ws.receive_json()
                assert welcome['unknownTaskIds'] == [task_id]
                for _ in range(2):
                    ws.send_json(report)
                    assert ws.receive_json() == {'type': 'task_ack', 'taskId': task_id, 'state': 'interrupted'}
                ws.send_json({'type': 'heartbeat', 'enabled': True, 'running': []})
                assert ws.receive_json() == {'type': 'heartbeat_ack'}
    await asyncio.wait_for(asyncio.to_thread(reconnect), 30)
    row = await app.state.db.one('SELECT state,result FROM device_tasks WHERE id=$1', [task_id])
    assert row['state'] == 'interrupted' and row['result'] is None
    with pytest.raises(DomainError):
        await app.state.devices._update_task(identity, {**report, 'state': 'succeeded'})


async def test_download_requires_login_and_exact_built_file(app_client):
    app, client, actor, password = app_client
    assert (await client.get('/api/device-client/windows')).status_code == 401
    await login(app_client)
    response = await client.get('/api/device-client/windows/manifest')
    assert response.status_code in (200, 503)
    if response.status_code == 200:
        assert response.json()['filename'] == 'HappyNewMah-Windows-amd64.exe'
        assert len(response.json()['sha256']) == 64
    else:
        assert response.json()['error']['code'] == 'DEVICE_CLIENT_NOT_BUILT'
