"""Signed device bridge: protocol boundaries and real PostgreSQL ownership."""
import base64
import hashlib
import hmac
import json
import time
from uuid import uuid4

import pytest

from backend import device_agent, site_agent
from backend.devices import LiveConnection
from backend.domain import DomainError, digest
from backend.security import token

KEY = b'2' * 64
INSTANCE = str(uuid4())
CONTAINER = 'a' * 64


def encoded(action='whoami', params=None, **changes):
    return json.dumps({'instance': INSTANCE, 'containerId': CONTAINER,
                      'request': {'action': action, 'params': params or {}}, **changes},
                     separators=(',', ':')).encode()


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / 'device-key'
    path.write_bytes(KEY + b'\n')
    path.chmod(0o600)
    monkeypatch.setenv('HM_DEVICE_AGENT_BRIDGE_KEY_FILE', str(path))
    return path


def test_private_key_and_signature_domain_are_independent(key_file, monkeypatch):
    monkeypatch.setenv('HM_SITE_AGENT_BRIDGE_KEY_FILE', '/missing-site-key')
    assert device_agent.bridge_key() == KEY
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    expected = hmac.new(KEY, f'hnm-device-agent-v1\n{stamp}\n{owner}\n{hashlib.sha256(raw).hexdigest()}'.encode(), hashlib.sha256).hexdigest()
    assert device_agent.signature(KEY, stamp, owner, raw) == expected
    assert expected != site_agent.signature(KEY, stamp, owner, raw)
    device_agent.Bridge().verify(owner, stamp, expected, raw)
    key_file.chmod(0o644)
    with pytest.raises(DomainError):
        device_agent.bridge_key()
    key_file.chmod(0o600)
    key_file.write_bytes(b'z' * 64)
    with pytest.raises(DomainError):
        device_agent.bridge_key()


@pytest.mark.parametrize('change', ['body', 'owner', 'signature', 'stale', 'future', 'stamp', 'upper', 'site'])
def test_signature_rejects_tampering_and_other_bridge_protocol(key_file, change):
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    supplied = device_agent.signature(KEY, stamp, owner, raw)
    if change == 'body': raw += b' '
    if change == 'owner': owner = str(uuid4())
    if change == 'signature': supplied = '0' * 64
    if change == 'stale': stamp = str(time.time_ns() - 31_000_000_000)
    if change == 'future': stamp = str(time.time_ns() + 31_000_000_000)
    if change == 'stamp': stamp = 'bad'
    if change == 'upper': supplied = supplied.upper()
    if change == 'site': supplied = site_agent.signature(KEY, stamp, owner, raw)
    with pytest.raises(DomainError) as caught:
        device_agent.Bridge().verify(owner, stamp, supplied, raw)
    assert caught.value.status == 401


def test_replay_and_full_cache_reject_without_evicting_live_signatures(key_file):
    bridge = device_agent.Bridge()
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    supplied = device_agent.signature(KEY, stamp, owner, raw)
    bridge.verify(owner, stamp, supplied, raw)
    with pytest.raises(DomainError) as caught:
        bridge.verify(owner, stamp, supplied, raw)
    assert caught.value.code == 'DEVICE_AGENT_REPLAY_REJECTED'
    bridge.seen.update({str(number): time.monotonic() for number in range(4095)})
    second = str(int(stamp) + 1)
    with pytest.raises(DomainError) as caught:
        bridge.verify(owner, second, device_agent.signature(KEY, second, owner, raw), raw)
    assert caught.value.code == 'DEVICE_AGENT_BUSY'
    assert supplied in bridge.seen
    bridge.seen = {supplied: time.monotonic() - 61}
    bridge.verify(owner, second, device_agent.signature(KEY, second, owner, raw), raw)
    assert supplied not in bridge.seen


@pytest.mark.parametrize('raw', [
    encoded(owner=str(uuid4())), encoded(instance='../other'), encoded(containerId='short'),
    encoded('exec'), encoded('whoami', {'ownerId': str(uuid4())}),
    encoded('whoami', {'instance': str(uuid4())}), encoded('list', {'url': 'http://localhost'}),
    encoded('task', {'deviceId': str(uuid4())}), encoded('file.read', {'transferId': str(uuid4()), 'offset': 0}),
    b'{"instance":1,"instance":2}', b'{"x":NaN}', b'\xff', b'null', b'[' * 2000 + b']' * 2000,
])
def test_envelope_rejects_identity_destination_and_ambiguous_json(raw):
    with pytest.raises(DomainError) as caught:
        device_agent.envelope(raw)
    assert caught.value.code == 'DEVICE_AGENT_INVALID_REQUEST'


@pytest.fixture
async def agent(app_client, key_file, tmp_path, monkeypatch):
    app, client, actor, _ = app_client
    monkeypatch.setenv('HM_DEVICE_FILES_ROOT', str(tmp_path))
    app.state.device_files.root = tmp_path
    owner, identity, credential = str(actor['id']), str(uuid4()), token()
    await app.state.db.query('''INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash)
        VALUES($1,$2,'Agent test','windows','0.1.0',$3)''', [identity, actor['id'], digest(credential)])

    async def call(action='whoami', params=None, *, owner_id=owner, raw=None):
        raw = encoded(action, params) if raw is None else raw
        stamp = str(time.time_ns())
        return await client.post('/internal/device-agent/' + owner_id, content=raw,
            headers={'x-hm-timestamp': stamp, 'x-hm-signature': device_agent.signature(KEY, stamp, owner_id, raw)})

    class Socket:
        def __init__(self): self.sent = []
        async def send_json(self, value): self.sent.append(value)
        async def close(self, **_): pass
    socket = Socket()
    app.state.devices.connections[identity] = LiveConnection(socket, digest(credential), enabled=True)
    return app, client, actor, identity, credential, call, socket


async def test_signed_no_session_and_bounded_route(agent):
    app, client, actor, identity, _, call, _ = agent
    assert (await client.get('/api/devices')).status_code == 401
    assert not await app.state.db.query('SELECT * FROM sessions')
    assert (await call()).json() == {'ownerId': str(actor['id']), 'instance': INSTANCE}
    response = await call('list')
    assert response.status_code == 200, response.text
    assert response.json()['devices'][0]['id'] == identity
    assert (await call(raw=b'x' * (device_agent.MAX_BODY + 1))).status_code == 413
    assert (await client.post('/internal/device-agent/' + str(actor['id']), content=encoded())).status_code == 401


async def test_task_idempotency_status_cancel_and_results_through_signed_route(agent):
    app, _, _, identity, _, call, socket = agent
    request = {'deviceId': identity, 'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}
    created = await call('task', request)
    assert created.status_code == 200, created.text
    task = created.json()['task']
    assert socket.sent == [{'type': 'command', 'taskId': task['id'], 'action': 'system.info',
                            'params': {}, 'expiresAt': task['expiresAt'],
                            'approvalExpiresAt': socket.sent[0]['approvalExpiresAt']}]
    from datetime import datetime
    assert (datetime.fromisoformat(socket.sent[0]['approvalExpiresAt']) - datetime.fromisoformat(task['createdAt'])).total_seconds() == 60
    assert (await call('task', request)).json()['replayed']
    assert len(socket.sent) == 1
    params = {'deviceId': identity, 'taskId': task['id']}
    assert (await call('status', params)).json()['task']['id'] == task['id']
    assert (await call('tasks', {'deviceId': identity})).json()['tasks'][0]['id'] == task['id']
    assert (await call('cancel', params)).json()['task']['cancelRequested']
    assert socket.sent[-1] == {'type': 'cancel', 'taskId': task['id']}
    await app.state.devices._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'cancelled'})
    assert (await call('status', params)).json()['task']['state'] == 'cancelled'


async def test_even_admin_cannot_access_another_owners_devices_tasks_or_files(agent):
    app, _, actor, identity, _, call, socket = agent
    response = await call('task', {'deviceId': identity, 'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})
    task_id = response.json()['task']['id']
    other = await app.state.db.one('''INSERT INTO users(username,display_name,password_hash,role,group_id)
        VALUES('device_other','Other','unused','user',$1) RETURNING id''', [actor['group_id']])
    transfer_id = str(uuid4())
    await app.state.db.query('''INSERT INTO device_file_transfers(id,owner_id,device_id,direction,name,size,sha256)
        VALUES($1,$2,$3,'from_device','data.txt',0,$4)''',
        [transfer_id, other['id'], identity, hashlib.sha256(b'').hexdigest()])
    await app.state.db.query('UPDATE devices SET owner_id=$2 WHERE id=$1', [identity, other['id']])
    await app.state.db.query('UPDATE device_tasks SET owner_id=$2 WHERE id=$1', [task_id, other['id']])
    assert not (await call('list')).json()['devices']
    for action, params in [
        ('task', {'deviceId': identity, 'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}),
        ('tasks', {'deviceId': identity}), ('status', {'deviceId': identity, 'taskId': task_id}),
        ('cancel', {'deviceId': identity, 'taskId': task_id}), ('file.meta', {'transferId': transfer_id}),
        ('file.read', {'transferId': transfer_id, 'offset': 0, 'length': 1}),
    ]:
        response = await call(action, params)
        assert response.status_code == 404, (action, response.text)
    assert len(socket.sent) == 1


async def test_signed_file_metadata_and_bounded_read(agent):
    app, client, _, identity, credential, call, _ = agent
    data = bytes(range(256)) * 4096 + b'final file content via device bridge'
    auth = {'Authorization': 'Bearer ' + credential}
    response = await client.post('/files', headers=auth, json={
        'name': 'read.txt', 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    assert response.status_code == 200, response.text
    transfer_id = response.json()['transfer']['id']
    assert (await client.put(f'/files/{transfer_id}/chunks?offset=0',
        headers={**auth, 'Content-Type': 'application/octet-stream'}, content=data)).status_code == 200
    assert (await client.post(f'/files/{transfer_id}/complete', headers=auth, json={})).status_code == 200
    response = await call('file.meta', {'transferId': transfer_id})
    assert response.status_code == 200, response.text
    assert response.json()['transfer']['status'] == 'complete'
    assert response.json()['readChunkSize'] == 1024 * 1024
    response = await call('file.read', {'transferId': transfer_id, 'offset': 5, 'length': 7})
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()['data']) == data[5:12]
    response = await call('file.read', {'transferId': transfer_id, 'offset': 0, 'length': 1024 * 1024})
    assert response.status_code == 200
    assert base64.b64decode(response.json()['data']) == data[:1024 * 1024]
    response = await call('file.read', {'transferId': transfer_id, 'offset': 1024 * 1024, 'length': 1024 * 1024})
    assert base64.b64decode(response.json()['data']) == data[1024 * 1024:]
    for change in ({'offset': True}, {'offset': -1}, {'length': 1024 * 1024 + 1}, {'length': False}):
        assert (await call('file.read', {'transferId': transfer_id, 'offset': 0, 'length': 1, **change})).status_code == 400


async def test_history_response_is_bounded_but_status_preserves_full_detail(agent):
    app, _, actor, identity, _, call, _ = agent
    result = {'text': 'x' * 48000}
    params = {'command': 'x' * 15000}
    task_ids = [str(uuid4()) for _ in range(50)]
    for task_id in task_ids:
        await app.state.db.query('''INSERT INTO device_tasks
            (id,device_id,owner_id,request_id,request_hash,action,params,state,result,error,expires_at)
            VALUES($1,$2,$3,$4,$5,'shell.exec',$6,'failed',$7,$8,now())''',
            [task_id, identity, actor['id'], str(uuid4()), 'a' * 64, params, result, '\n' * 2048])
    response = await call('tasks', {'deviceId': identity})
    assert response.status_code == 200, response.text
    assert len(response.content) < 192 * 1024
    tasks = response.json()['tasks']
    assert len(tasks) == 50
    assert all(task['summary'] and task['params'] is None and task['result'] is None
               and len(task['error']) == 256 for task in tasks)
    response = await call('status', {'deviceId': identity, 'taskId': task_ids[0]})
    assert response.status_code == 200, response.text
    assert response.json()['task']['result'] == result
    assert response.json()['task']['params'] == params
    assert len(response.json()['task']['error']) == 2048


@pytest.mark.parametrize('kind', ['account', 'permission'])
async def test_disabled_account_or_group_denies_agent_immediately(agent, kind):
    app, _, actor, identity, _, call, socket = agent
    if kind == 'account':
        await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [actor['id']])
    else:
        await app.state.db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false'::jsonb) WHERE id=$1", [actor['group_id']])
    assert (await call()).status_code == 403
    assert (await call('task', {'deviceId': identity, 'requestId': str(uuid4()), 'action': 'system.info', 'params': {}})).status_code == 403
    assert not socket.sent


@pytest.mark.parametrize('kind', ['authorization', 'group_policy', 'disabled'])
async def test_agent_rechecks_revocation_after_service_io(agent, monkeypatch, kind):
    app, _, actor, _, _, call, _ = agent
    original = app.state.devices.list_devices

    async def revoked(principal):
        result = await original(principal)
        if kind == 'group_policy':
            await app.state.db.query('UPDATE user_groups SET policy_version=policy_version+1 WHERE id=$1', [actor['group_id']])
        else:
            assignment = 'authorization_version=authorization_version+1' if kind == 'authorization' else "status='disabled'"
            await app.state.db.query('UPDATE users SET ' + assignment + ' WHERE id=$1', [actor['id']])
        return result
    monkeypatch.setattr(app.state.devices, 'list_devices', revoked)
    response = await call('list')
    assert response.status_code == 403, response.text
    assert 'Agent test' not in response.text


@pytest.mark.parametrize('platform,root,child,wrong_os', [
    ('ubuntu', '/private', '/private/secret', r'C:\secret'), ('macos', '/private', '/private/secret', r'C:\secret'),
    ('windows', r'C:\private', r'C:\private\secret', '/private/secret')])
async def test_management_browse_never_exposed_to_signed_assistant(agent, platform, root, child, wrong_os):
    app, _, actor, identity, _, call, socket = agent
    from backend.device_permissions import BROWSE
    live = app.state.devices.connections[identity]
    await app.state.db.query('UPDATE devices SET platform=$2 WHERE id=$1', [identity, platform])
    live.platform = platform
    live.permissions_capable = True
    live.offered_revision = live.permissions_revision = 1
    request = {'deviceId': identity, 'requestId': str(uuid4()), 'action': BROWSE, 'params': {'path': root}}
    assert (await call('task', request)).status_code == 400
    for action in ('permissions', 'permission-directories', BROWSE):
        assert (await call(action, {'deviceId': identity})).status_code == 400
    assert not socket.sent
    service = app.state.devices
    owner_task = await service.handle(actor, 'POST', f'/api/devices/{identity}/permission-directories', {'path': root})
    task_id = owner_task['task']['id']
    query = {'deviceId': identity, 'taskId': task_id}
    assert (await call('cancel', query)).status_code == 404
    assert not (await service.get_task(actor, identity, task_id))['task']['cancelRequested']
    for result in ({'files': []}, *({'directories': [{'name': 'secret', 'path': path}], 'truncated': False}
                                   for path in ('../secret', wrong_os))):
        with pytest.raises(DomainError):
            await service._update_task(identity, {'type': 'task', 'taskId': task_id, 'state': 'succeeded', 'result': result})
    result = {'directories': [{'name': 'secret', 'path': child}], 'truncated': True}
    await service._update_task(identity, {'type': 'task', 'taskId': task_id, 'state': 'succeeded', 'result': result})
    assert (await service.get_task(actor, identity, task_id))['task']['result'] == result
    assert (await call('tasks', {'deviceId': identity})).json() == {'tasks': []}
    assert (await call('status', query)).status_code == 404
