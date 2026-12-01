"""Policy contract, owner-only HTTP, negotiated WSS and concurrent dispatch barriers."""
import asyncio
import json
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import device_permissions as perms
from backend.app import create_app
from backend.db import Database
from backend.device_files import FileService
from backend.device_network import open_device_tunnel, receive_network_message
from backend.devices import DeviceService, LiveConnection
from backend.domain import DomainError, digest
from test_devices import ORIGIN, pair

DEFAULT = {'noDeleteMove': True, 'protect': False, 'directories': [], 'revision': 1}
CONTROL = {'protocol': 1, 'approvalSeconds': 60, 'fullControl': False, 'permissionsRevision': 0}


@pytest.mark.parametrize('platform', ['ubuntu', 'macos'])
@pytest.mark.parametrize('path', ['relative', '//x', '/a/./b', '/a//b', '/a/ ..', '/a/../b', '/a/',
                                 '', '/x\x00', '/x\x85', '/x\x7f', '/\ud800', '/' + '界' * 683])
def test_only_clean_bounded_absolute_paths(platform, path):
    with pytest.raises(DomainError):
        perms.path_key(path, platform)
    assert str(perms.path_key('/' + 'a' * 2047, platform)).startswith('/')
    assert str(perms.path_key('/', platform)) == '/'


@pytest.mark.parametrize('path', ['C:', 'C:x', r'\x', '/x', 'C:/x', r'C:\\x', 'C:\\x\\',
    r'\\server\share\x', r'\\?\C:\x', r'\\.\C:\x', r'C:\.\x', r'C:\x\..\y', r'C:\x:y',
    r'C:\CON', r'C:\con .txt', r'C:\conout$.log', r'C:\Lpt².txt', r'C:\a\b.', 'C:\\a ',
    r'C:\PROGRA~1\file', r'C:\ab1234~2.txt', r'C:\x*', r'C:\x?', 'C:\\a\x7f'])
def test_windows_policy_and_browse_reject_noncanonical_paths(path):
    with pytest.raises(DomainError):
        perms.policy_update({**DEFAULT, 'directories': [{'path': path, 'access': 'none'}]}, DEFAULT, 'windows', False)
    with pytest.raises(DomainError):
        perms.browse_result({'directories': [{'name': 'x', 'path': path}], 'truncated': False}, 'windows')


def test_windows_local_drive_paths_and_case_insensitive_rules():
    assert str(perms.path_key('D:\\', 'windows')) == 'D:\\'
    assert str(perms.path_key(r'C:\My Folder\相册', 'windows')) == r'C:\My Folder\相册'
    with pytest.raises(DomainError):
        perms.policy_update({**DEFAULT, 'directories': [{'path': p, 'access': 'none'} for p in
                            (r'c:\Private', r'C:\PRIVATE')]}, DEFAULT, 'windows', False)


@pytest.mark.parametrize('patch', [{'revision': True}, {'revision': 0}, {'protect': 1}, {'noDeleteMove': None},
    {'directories': [{'path': '/x', 'access': 'readwrite'}]}, {'directories': [{'path': '/a', 'access': 'none'}] * 2},
    {'directories': [{'path': f'/{i}', 'access': 'none'} for i in range(129)]}, {'owner_id': 'x'}])
def test_policy_types_and_limits(patch):
    with pytest.raises(DomainError):
        perms.policy_update({**DEFAULT, **patch}, DEFAULT, 'ubuntu', False)


@pytest.mark.parametrize('platform', ['windows', 'macos', 'ubuntu'])
def test_hello_negotiates_but_never_acknowledges(platform):
    live = LiveConnection(None, '', platform=platform)
    service = DeviceService(None)
    for revision in (1, True):
        with pytest.raises(DomainError):
            service._control(live, {**CONTROL, 'permissionsRevision': revision}, initial=True)
    if platform != 'ubuntu':
        for key in ('desktopAuthorized', 'browserAuthorized', 'diskDiagnostics'):
            with pytest.raises(DomainError):
                service._control(live, {**CONTROL, key: True}, initial=True)
    service._control(live, CONTROL, initial=True)
    assert live.permissions_capable and not perms.applied(live, DEFAULT)


@pytest.mark.parametrize('platform,old,new', [('windows', '0.9.5', '0.10.0'), ('macos', '0.8.11', '0.8.12')])
def test_version_floor_only_denies_without_a_negotiation(platform, old, new):
    row = dict(platform=platform, client_version=old, permission_protocol_seen=False,
               permission_configured=False, permission_policy=DEFAULT)
    live = LiveConnection(None, '', platform=platform, unattended=True)
    perms.require_action(live, row, 'shell.exec', {})
    assert perms.network_allowed(live, row)  # do not retroactively enable the policy on old installs
    for version, hello, seen in ((new, '', False), (old, new, False), (old, '', True), ('unknown', '', True)):
        row.update(client_version=version, permission_protocol_seen=seen)
        live.version = hello
        with pytest.raises(DomainError) as caught:
            perms.require_action(live, row, 'system.info', {})
        assert caught.value.code == 'DEVICE_PERMISSIONS_PENDING'
        assert not perms.network_allowed(live, row)


def test_legacy_mac_unattended_upload_respects_saved_protection_and_handshake():
    row = dict(id='mac', platform='macos', client_version='0.8.9', permission_protocol_seen=False,
               permission_configured=False, permission_policy=DEFAULT)
    service = DeviceService(None)
    live = service.connections['mac'] = LiveConnection(None, '', platform='macos', enabled=True, unattended=True)
    files = FileService(None, devices=service)
    params = {'path': '/Users/example/project.zip', 'transferId': str(uuid4())}
    service.check_dispatch('mac', live, row, 'files.upload', params)
    files.require_native_io(row)
    for seen, dispatch_error, io_error in (
        (False, 'DEVICE_PERMISSIONS_UNSUPPORTED', 'DEVICE_PERMISSION_DENIED'),
        (True, 'DEVICE_PERMISSIONS_PENDING', 'DEVICE_PERMISSIONS_PENDING'),
    ):
        row.update(permission_configured=True, permission_protocol_seen=seen)
        with pytest.raises(DomainError) as dispatch:
            service.check_dispatch('mac', live, row, 'files.upload', params)
        with pytest.raises(DomainError) as io:
            files.require_native_io(row)
        assert (dispatch.value.code, io.value.code) == (dispatch_error, io_error)


@pytest.mark.parametrize('platform,path', [('windows', r'C:\Private'), ('macos', '/Private')])
@pytest.mark.parametrize('mode', ['protect', 'noDeleteMove', 'unattended'])
def test_bounded_desktop_actions(platform, path, mode):
    policy = {**DEFAULT, 'noDeleteMove': mode == 'noDeleteMove', 'protect': mode == 'protect',
              'directories': [{'path': path, 'access': 'readonly'}]}
    row = dict(platform=platform, permission_policy=policy)
    service = DeviceService(None)
    live = service.connections['device'] = LiveConnection(None, '', platform=platform, enabled=True,
        permissions_capable=True, offered_revision=1, permissions_revision=1, unattended=mode == 'unattended')
    for action in ('system.info', perms.BROWSE, 'fs.read', 'fs.list'):
        service.check_dispatch('device', live, row, action, {'path': path})
    for action in ('browser.snapshot', 'desktop.screenshot', 'desktop.click', 'shell.exec', 'browser.type',
                   'files.upload', 'files.download', 'disk.diagnose', 'future.action'):
        with pytest.raises(DomainError):
            service.check_dispatch('device', live, row, action, {})
    with pytest.raises(DomainError):
        service.check_dispatch('device', live, row, 'fs.read', {'path': 'relative'})
    if mode == 'protect':
        with pytest.raises(DomainError):
            service.check_dispatch('device', live, row, 'fs.write', {'path': path.swapcase() if platform == 'windows' else path})
    if platform == 'macos':
        with pytest.raises(DomainError) as caught:
            service.check_dispatch('device', live, row, 'fs.write', {'path': '/outside/file'})
        assert caught.value.code == 'DEVICE_PERMISSION_DENIED'
    else:
        service.check_dispatch('device', live, row, 'fs.write', {'path': r'C:\outside\file'})
    assert not perms.network_allowed(live, row)
    policy.update(noDeleteMove=False, protect=False)
    live.unattended = False
    service.check_dispatch('device', live, row, 'browser.snapshot', {})
    service.check_dispatch('device', live, row, 'fs.write', {'path': path})
    with pytest.raises(DomainError):
        service.check_dispatch('device', live, row, 'disk.diagnose', {})


def test_restricted_ubuntu_paths_and_unattended_are_deny_by_default():
    row = {'platform': 'ubuntu', 'permission_configured': True, 'permission_policy': {
        **DEFAULT, 'protect': True, 'directories': [{'path': '/a', 'access': 'readonly'}, {'path': '/a/b', 'access': 'none'}]}}
    live = LiveConnection(None, '', platform='ubuntu', offered_revision=1, permissions_revision=1, permissions_capable=True)
    def check(action, path='/a/b'):
        return perms.require_action(live, row, action, {'path': path})
    for action in ('desktop.click', 'browser.open', 'shell.exec', 'files.download', 'files.upload', 'future.action', 'fs.write', 'fs.list', 'fs.read'):
        with pytest.raises(DomainError):
            check(action)
    with pytest.raises(DomainError): check('fs.write', '/a/new.txt')
    check('fs.write', '/abc/new.txt')
    check('fs.read', '/a/read.txt')
    for action in (*perms.SAFE_ACTIONS, 'browser.snapshot', perms.BROWSE): check(action)
    row['permission_policy'].update(noDeleteMove=False, protect=False)
    for action in ('fs.write', 'files.download', 'files.upload', 'desktop.click'): check(action)
    live.unattended = True
    check('fs.write')  # directory table retained, not enabled
    for action in ('files.download', 'files.upload', 'desktop.click', 'browser.type'):
        with pytest.raises(DomainError): check(action)


async def test_policy_api_offline_cas_ownership_size_and_native_boundary(app_client):
    app, client, actor, headers, binding, _ = await pair(app_client)
    identity = binding['deviceId']
    base = '/api/devices/' + identity
    route = base + '/permissions'
    assert (await client.get(route)).json() == {'policy': DEFAULT, 'supported': False, 'applied': False}
    for path in ('/device/permissions', '/device/permission-directories', '/device/' + identity + '/permissions'):
        assert (await client.get(path, headers={'Authorization': 'Bearer ' + binding['token']})).status_code == 404
    assert (await client.put(route, json=DEFAULT)).status_code == 403
    assert (await client.post(base + '/permission-directories', json={'path': ''})).status_code == 403
    assert (await client.put(route, json=DEFAULT, headers={**headers, 'Origin': 'https://invalid.test'})).status_code == 403
    assert (await client.put(route, json={k:v for k,v in DEFAULT.items() if k != 'revision'}, headers=headers)).status_code == 400
    assert (await client.put(route, content=json.dumps(DEFAULT) + ' ' * 16384,
                             headers={**headers, 'Content-Type': 'application/json'})).status_code == 413
    race = await asyncio.gather(*(client.put(route, json=DEFAULT, headers=headers) for _ in range(2)))
    assert sorted(r.status_code for r in race) == [200, 409]
    saved = next(r.json() for r in race if r.status_code == 200)
    assert saved == {'policy': {**DEFAULT, 'revision': 2}, 'supported': False, 'applied': False}
    other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('other_policy','Other','x','admin',$1) RETURNING *", [actor['group_id']])
    for method, path, body in [('GET', route, {}), ('PUT', route, saved['policy']), ('POST', base + '/permission-directories', {'path': ''})]:
        with pytest.raises(DomainError) as caught: await app.state.devices.handle(other, method, path, body)
        assert caught.value.status == 404
    client.cookies.clear()
    assert (await client.get(route, headers={'Authorization': 'Bearer ' + binding['token']})).status_code == 401


@pytest.mark.parametrize('platform,root,child', [
    ('ubuntu', '/', '/private'), ('windows', 'C:\\', r'C:\private'), ('macos', '/', '/private')])
async def test_ws_policy_order_approval_fence_reconnect_and_browse(app_client, platform, root, child):
    app, _, actor, password = app_client
    def run():
        isolated = create_app(Database(schema=app.state.db.schema), runtime_enabled=True, run_worker=False)
        with TestClient(isolated, base_url=ORIGIN) as c:
            login = c.post('/api/login', headers={'Origin': ORIGIN}, json={'username': actor['username'], 'password': password})
            headers = {'Origin': ORIGIN, 'X-CSRF-Token': login.json()['csrfToken']}
            code = c.post('/api/devices/pairings', headers=headers, json={}).json()['code']
            binding = c.post('/device/pair', json={'name': 'PC', 'platform': platform, 'clientVersion': 'test', 'code': code}).json()
            base = '/api/devices/' + binding['deviceId']
            auth = {'Authorization': 'Bearer ' + binding['token']}
            hello = {'type': 'hello', 'protocol': 1, 'name': 'PC', 'platform': platform, 'clientVersion': 'test',
                     'enabled': True, 'running': [], 'control': CONTROL, 'network': {'protocol': 1, 'enabled': True}}
            def task(action, params):
                return c.post(base + '/tasks', headers=headers, json={'action': action, 'params': params, 'requestId': str(uuid4())})
            def beat(ws, revision):
                ws.send_json({'type': 'heartbeat', 'enabled': True, 'running': [], 'control': {**CONTROL, 'permissionsRevision': revision}})
                assert ws.receive_json()['type'] == 'heartbeat_ack'
            def state(ws, tid, value, **extra):
                ws.send_json({'type': 'task', 'taskId': tid, 'state': value, **extra})
                assert ws.receive_json()['type'] == 'task_ack'
            with c.websocket_connect('/device/connect', headers=auth) as ws:
                ws.send_json(hello)
                assert ws.receive_json()['type'] == 'welcome'
                assert ws.receive_json() == {'type': 'permissions', 'policy': DEFAULT}
                assert task('fs.list', {'path': root}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
                beat(ws, 1)
                view = c.get('/api/devices').json()['devices'][0]
                assert view['supportsPermissions'] and view['permissionsApplied'] and view['permissionsRevision'] == 1
                assert not view['networkEnabled']
                expected = 'DEVICE_ACTION_UNSUPPORTED' if platform == 'ubuntu' else 'DEVICE_PERMISSION_DENIED'
                assert task('browser.snapshot', {}).json()['error']['code'] == expected
                if platform == 'macos':
                    assert task('fs.write', {'path': '/outside/file', 'content': 'x'}).json()['error']['code'] == 'DEVICE_PERMISSION_DENIED'
                assert task(perms.BROWSE, {'path': ''}).status_code == 400
                assert c.post(base + '/permission-directories', headers=headers, json={'path': '../x'}).status_code == 400
                reply = c.post(base + '/permission-directories', headers=headers, json={'path': ''})
                tid = reply.json()['task']['id']
                command = ws.receive_json()
                assert (command['action'], command['params']) == (perms.BROWSE, {'path': ''})
                state(ws, tid, 'awaiting_approval')
                assert c.put(base + '/permissions', headers=headers, json=DEFAULT).json()['error']['code'] == 'DEVICE_BUSY'
                result = {'directories': [{'name': 'private', 'path': child}], 'truncated': False}
                state(ws, tid, 'succeeded', result=result)
                assert c.get(base + '/tasks/' + tid).json()['task']['result'] == result
                updated = c.put(base + '/permissions', headers=headers, json={**DEFAULT, 'noDeleteMove': False}).json()
                assert updated['supported'] and not updated['applied'] and updated['policy']['revision'] == 2
                assert ws.receive_json() == {'type': 'permissions', 'policy': updated['policy']}
                beat(ws, 1)
                assert not c.get(base + '/permissions').json()['applied']
                assert not c.get('/api/devices').json()['devices'][0]['networkEnabled']
                assert c.post('/files', headers=auth, json={}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
                beat(ws, 2)
                assert c.get(base + '/permissions').json()['applied']
                assert c.get('/api/devices').json()['devices'][0]['networkEnabled']
                tid = task('fs.list', {'path': root}).json()['task']['id']
                assert ws.receive_json()['taskId'] == tid
                state(ws, tid, 'awaiting_approval')
            offline = c.get(base + '/permissions').json()
            assert not offline['supported'] and not offline['applied']
            # Even an opaque version which the manager cannot classify has a
            # durable deny-only floor after a real negotiated hello.
            assert c.post('/files', headers=auth, json={}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
            saved = c.put(base + '/permissions', headers=headers, json={**updated['policy'], 'protect': True}).json()['policy']
            with c.websocket_connect('/device/connect', headers=auth) as ws:
                ws.send_json(hello)
                assert tid in ws.receive_json()['unknownTaskIds']
                assert ws.receive_json() == {'type': 'permissions', 'policy': saved}
                assert ws.receive_json() == {'type': 'cancel', 'taskId': tid}
                assert not c.get('/api/devices').json()['devices'][0]['networkEnabled']
                assert task('system.info', {}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
                beat(ws, saved['revision'])
                assert task('system.info', {}).json()['error']['code'] == 'DEVICE_BUSY'
                state(ws, tid, 'interrupted')
                ws.send_json({'type': 'heartbeat', 'enabled': True, 'running': [], 'control': {**CONTROL, 'permissionsRevision': 999}})
                with pytest.raises(WebSocketDisconnect): ws.receive_json()
            # Omitting negotiation on a later socket must not restore legacy access.
            with c.websocket_connect('/device/connect', headers=auth) as ws:
                ws.send_json({k: v for k, v in hello.items() if k != 'control'})
                assert ws.receive_json()['type'] == 'welcome'
                view = c.get('/api/devices').json()['devices'][0]
                assert not view['supportsPermissions'] and not view['networkEnabled']
                assert task('system.info', {}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
                assert c.post('/files', headers=auth, json={}).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
    await asyncio.wait_for(asyncio.to_thread(run), 30)


async def test_legacy_saved_policy_closes_real_device_egress_and_fences_buffered_bytes(app_client):
    from backend.network import status
    app, client, actor, headers, binding, _ = await pair(app_client)
    identity = binding['deviceId']
    service = app.state.devices
    class Socket:
        def __init__(self): self.messages = asyncio.Queue()
        async def send_json(self, value): await self.messages.put(value)
        async def close(self, **_): pass
    socket = Socket()
    live = LiveConnection(socket, digest(binding['token']), enabled=True, network_capable=True, network_enabled=True)
    service.connections[identity] = live
    async def open_tunnel(device):
        return await open_device_tunnel(app.state.db, service, str(actor['id']), device, 'example.com', 443)
    opening = asyncio.create_task(open_tunnel(None))
    frame = await asyncio.wait_for(socket.messages.get(), 2)
    await receive_network_message(live, {'type': 'proxy.opened', 'streamId': frame['streamId']})
    stream = await opening
    await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1, 'data': 'eHl6'})
    assert await stream.read(1) == b'x'
    assert (await socket.messages.get())['type'] == 'proxy.ack'
    policy = (await client.put('/api/devices/' + identity + '/permissions', headers=headers, json=DEFAULT)).json()
    assert not policy['applied'] and not policy['supported']
    assert (await socket.messages.get())['type'] == 'proxy.close'
    with pytest.raises(ConnectionError): await stream.read()
    with pytest.raises(ConnectionError): await stream.write(b'x')
    for device in (identity, None):
        with pytest.raises(DomainError): await open_tunnel(device)
    assert not (await status(app.state.db, service, str(actor['id'])))['network']['devices'][0]['networkEnabled']
    assert socket.messages.empty()
    for action, params in [('desktop.click', {'x': 1, 'y': 2}), ('shell.exec', {'command': 'noop'}), ('fs.read', {'path': 'x'})]:
        response = await client.post(f'/api/devices/{identity}/tasks', headers=headers, json={'action': action, 'params': params, 'requestId': str(uuid4())})
        assert response.json()['error']['code'] == 'DEVICE_PERMISSIONS_UNSUPPORTED'
    assert (await client.post(f'/api/devices/{identity}/permission-directories', headers=headers, json={'path': ''})).json()['error']['code'] == 'DEVICE_PERMISSIONS_UNSUPPORTED'
    assert socket.messages.empty()


async def test_cancel_winning_admission_to_send_race_never_dispatches(app_client):
    app, _, actor, _, binding, _ = await pair(app_client)
    identity = binding['deviceId']
    service = app.state.devices
    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, value): self.sent.append(value)
        async def close(self, **_): pass
    socket = Socket()
    service.connections[identity] = LiveConnection(socket, digest(binding['token']), enabled=True)
    async with service.connection_lock:
        creating = asyncio.create_task(service.create_task(actor, identity, {
            'action': 'shell.exec', 'params': {'command': 'noop'}, 'requestId': str(uuid4())}))
        async with asyncio.timeout(3):
            while not (pending := await app.state.db.one('SELECT id FROM device_tasks WHERE device_id=$1', [identity])):
                await asyncio.sleep(.005)
        task_id = str(pending['id'])
        await service.cancel_task(actor, identity, task_id)
    with pytest.raises(DomainError) as exc: await creating
    assert exc.value.code == 'DEVICE_TASK_CANCELLED'
    assert socket.sent == [{'type': 'cancel', 'taskId': task_id}]
    assert (await service.get_task(actor, identity, task_id))['task']['state'] == 'cancelled'


async def test_migration_preserves_existing_binding_and_never_fabricates_an_ack(app_client, monkeypatch, tmp_path):
    from backend import db as db_module
    db = Database(schema='hm_py_' + uuid4().hex)
    root = db_module.ROOT
    old = tmp_path / 'migrations'
    old.mkdir()
    for path in (root / 'migrations').glob('*.sql'):
        if path.name < '024_': (old / path.name).symlink_to(path)
    await db.open()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(db_module, 'ROOT', tmp_path)
            await db.migrate()
        owner = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'legacy','Legacy','x',id FROM user_groups WHERE is_default RETURNING id")
        identity = str(uuid4())
        await db.query("INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash) VALUES($1,$2,'PC','windows','0.9.5',$3)", [identity, owner['id'], 'a' * 64])
        with pytest.raises(ValueError, match='migrations'): await db.readiness()
        await db.migrate()
        await db.migrate()  # immutable migration ledger: no extra update
        await db.readiness()
        row = await db.one('SELECT * FROM devices WHERE id=$1', [identity])
        assert row['owner_id'] == owner['id'] and row['token_hash'] == 'a' * 64 and row['name'] == 'PC'
        assert row['permission_policy'] == DEFAULT and not row['permission_configured'] and not row['permission_protocol_seen']
    finally:
        await db.query(f'DROP SCHEMA IF EXISTS "{db.schema}" CASCADE')
        await db.close()


def test_heartbeat_cannot_confirm_an_unoffered_or_regressed_revision():
    service = DeviceService(None)
    live = LiveConnection(None, '', platform='ubuntu')
    service._control(live, CONTROL, initial=True)
    live.first_offered_revision = live.offered_revision = 5
    for rev in (1, 4, 6):
        with pytest.raises(DomainError): service._control(live, {**CONTROL, 'permissionsRevision': rev})
    service._control(live, {**CONTROL, 'permissionsRevision': 5})
    with pytest.raises(DomainError): service._control(live, CONTROL)
