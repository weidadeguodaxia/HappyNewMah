"""Committed invalidation, owner isolation, coalescing, and real async producers."""
import asyncio
from uuid import uuid4

import pytest

from backend.changes import Changes
from backend.events import stream_events
from backend.runtime_client import RuntimeError as HostError
from backend.devices import LiveConnection
from backend.domain import digest
from test_devices import login, pair
from test_platform_events import read, request_for
from test_device_files import file_client, create_native


def topics(subscription, admin=False):
    return {notice['topic'] for notice in subscription.take(admin)}


def test_owner_filter_coalescing_demotion_overflow_and_cleanup():
    bus = Changes()
    with bus.watch('a') as a, bus.watch('b') as b, bus.watch('root', True) as admin:
        for _ in range(100):
            bus.publish({'chat'}, 'a')
        assert a.take(False) == [{'topic': 'chat', 'owner': 'a'}]
        assert not b.changed.is_set()
        assert admin.take(True) == [{'topic': 'chat', 'owner': 'a'}]
        bus.publish({'devices'}, 'b')
        bus.publish({'session'}, everyone=True)
        assert topics(a) == {'session'}
        assert topics(b) == {'devices', 'session'}
        # Queued events are filtered again against the freshly read role.
        assert topics(admin, False) == {'session'}
        admin.admin = True
        for index in range(300):
            bus.publish({'chat'}, str(index))
            assert len(admin.pending) <= 128
        assert 'all' in topics(admin, True)
    assert not bus.listeners


async def test_shared_stream_session_invalidation_idle_logout_and_demotion(app_client, monkeypatch):
    import backend.events as events
    monkeypatch.setattr(events, 'HEARTBEAT_SECONDS', .03)
    app, client, actor, headers = await login(app_client)
    bus = app.state.changes
    stream = (await stream_events(app.state.db, app.state.devices, request_for(client), changes=bus)).body_iterator
    try:
        await read(stream, 'platform')
        assert (await read(stream, 'session'))['user']['role'] == 'admin'
        await read(stream, 'authorization-waits')
        # Idle heartbeat does not repeat any resource snapshot or invalidation.
        for _ in range(3):
            await read(stream, 'platform')
        bus.publish({'chat'}, actor['id'])
        assert (await read(stream, 'invalidate'))['changes'] == [{'topic': 'chat', 'owner': str(actor['id'])}]
        await app.state.db.query("UPDATE users SET role='user' WHERE id=$1", [actor['id']])
        # It was queued while still considered admin; it must not be delivered.
        bus.publish({'chat'}, str(uuid4()))
        bus.publish({'runtime'}, actor['id'])
        assert (await read(stream, 'session'))['user']['role'] == 'user'
        assert (await read(stream, 'invalidate'))['changes'] == [{'topic': 'runtime', 'owner': str(actor['id'])}]
        await client.post('/api/logout', headers=headers, json={})
        assert (await read(stream, 'auth-error'))['status'] == 401
    finally:
        await stream.aclose()
    assert not bus.listeners and not app.state.devices.authorization_watchers


async def test_failed_requests_do_not_invalidate_and_worker_phases_do(app_client, monkeypatch):
    app, client, actor, headers = await login(app_client)
    owner = str(actor['id'])
    with app.state.changes.watch(owner) as notice:
        assert (await client.post('/api/codex/' + owner + '/initialize', json={})).status_code == 403
        assert not notice.changed.is_set()
        response = await client.post('/api/codex/' + owner + '/initialize', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={})
        assert response.status_code == 200
        assert {'operations', 'runtime'} <= topics(notice)
        async def execute(job):
            await app.state.worker.stage(job, 'checking')
            assert topics(notice) == {'operations'}
        monkeypatch.setattr(app.state.worker, 'execute', execute)
        await app.state.worker.run_owner(owner)
        assert {'operations', 'runtime'} <= topics(notice)
        assert (await app.state.db.one('SELECT status FROM operations WHERE id=$1', [response.json()['operation']['id']]))['status'] == 'succeeded'


async def test_device_tasks_push_running_terminal_and_ignore_replay(app_client):
    app, _, actor, _, paired, _ = await pair(app_client)
    service = app.state.devices
    class Socket:
        async def send_json(self, value): pass
        async def close(self, **kwargs): pass
    identity = paired['deviceId']
    service.connections[identity] = LiveConnection(Socket(), digest(paired['token']), enabled=True)
    with app.state.changes.watch(actor['id']) as notice:
        task = (await service.create_task(actor, identity, {'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}))['task']
        assert topics(notice) == {'devices'}
        for state in ('received', 'running', 'succeeded'):
            value = {'type': 'task', 'taskId': task['id'], 'state': state}
            await service._update_task(identity, value)
            assert topics(notice) == {'devices'}
            await service._update_task(identity, value)
            assert not notice.changed.is_set()
        await service._disconnect(identity, service.connections[identity])
        assert topics(notice) == {'devices'}


async def test_device_socket_visible_changes_only(app_client):
    import json
    from starlette.websockets import WebSocketDisconnect
    app, _, actor, _, paired, _ = await pair(app_client)
    class Socket:
        query_params = {}
        headers = {'authorization': 'Bearer ' + paired['token']}
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        async def accept(self): pass
        async def close(self, **kwargs): pass
        async def send_json(self, value): await self.outgoing.put(value)
        async def receive_text(self):
            value = await self.incoming.get()
            if value is None: raise WebSocketDisconnect()
            return json.dumps(value)
    socket = Socket()
    await socket.incoming.put({'type': 'hello', 'protocol': 1, 'platform': 'windows', 'name': 'test', 'clientVersion': '0.1.0', 'running': [], 'enabled': True})
    with app.state.changes.watch(actor['id']) as notice:
        task = asyncio.create_task(app.state.devices.websocket(socket))
        try:
            assert (await asyncio.wait_for(socket.outgoing.get(), 2))['type'] == 'welcome'
            assert topics(notice) == {'devices'}
            for enabled, expected in ((True, set()), (False, {'devices'}), (False, set())):
                await socket.incoming.put({'type': 'heartbeat', 'running': [], 'enabled': enabled})
                assert (await asyncio.wait_for(socket.outgoing.get(), 2))['type'] == 'heartbeat_ack'
                assert topics(notice) == expected
        finally:
            await socket.incoming.put(None)
            await asyncio.wait_for(task, 2)
        assert topics(notice) == {'devices'}


async def test_native_file_progress_failure_expiry_and_replay(file_client):
    app, client, actor, _, native, _, _ = file_client
    with app.state.changes.watch(actor['id']) as notice:
        row = await create_native(file_client, b'abc', id=str(uuid4()))
        assert topics(notice) == {'files'}
        url = f'/files/{row["id"]}/chunks?offset=0'
        for expected in ({'files'}, set()):
            assert (await client.put(url, headers={**native, 'Content-Type': 'application/octet-stream'}, content=b'abc')).status_code == 200
            assert topics(notice) == expected
        assert (await client.post(f'/files/{row["id"]}/complete', headers=native, json={})).status_code == 200
        assert topics(notice) == {'files'}
        # Failed verification is a committed state even though HTTP returns 409.
        bad = await create_native(file_client, b'xyz', id=str(uuid4()))
        notice.take(False)
        await client.put(f'/files/{bad["id"]}/chunks?offset=0', headers={**native, 'Content-Type': 'application/octet-stream'}, content=b'abc')
        notice.take(False)
        assert (await client.post(f'/files/{bad["id"]}/complete', headers=native, json={})).status_code == 409
        assert topics(notice) == {'files'}
        await app.state.db.query("UPDATE device_file_transfers SET expires_at=now()-interval '1 second' WHERE id=$1", [row['id']])
        await app.state.device_files.cleanup()
        assert topics(notice) == {'files'}


async def test_sites_host_failure_recovery_and_unchanged_sync(app_client):
    from test_sites import authenticated, valid
    app, client, actor, host, headers = await authenticated(app_client)
    with app.state.changes.watch(actor['id']) as notice:
        assert (await client.post('/api/sites', headers=headers, json=valid(id=str(uuid4())))).status_code == 200
        assert topics(notice) == {'sites'}
        await app.state.sites.sync(str(actor['id']))
        assert not notice.changed.is_set()
        host.fail_sync = True
        with pytest.raises(HostError): await app.state.sites.sync(str(actor['id']))
        assert topics(notice) == {'sites'}
        with pytest.raises(HostError): await app.state.sites.sync(str(actor['id']))
        assert not notice.changed.is_set()
        host.fail_sync = False
        await app.state.sites.sync(str(actor['id']))
        assert topics(notice) == {'sites'}


async def test_protocol_health_ingestion_and_idempotent_ack(app_client, tmp_path):
    from test_codex_protocol import Observer
    from backend.codex_protocol import ingest
    app, _, actor, _ = app_client
    collector = app.state.codex_protocol
    with app.state.changes.watch(actor['id'], True) as notice:
        await collector._health('RUNTIME_UNAVAILABLE')
        assert topics(notice, True) == {'protocol'}
        await collector._health('RUNTIME_UNAVAILABLE')
        assert not notice.changed.is_set()
        await collector._health()
        assert topics(notice, True) == {'protocol', 'runtime'}
        observer = Observer(tmp_path, '0.166.0')
        try:
            observer.notification({'method': 'unknown/vendor', 'params': {}})
            await ingest(app.state.db, str(actor['id']), observer.export())
            assert topics(notice, True) == {'protocol'}
            await ingest(app.state.db, str(actor['id']), observer.export())
            assert not notice.changed.is_set()
        finally:
            observer.close()


async def test_existing_host_reconciliation_pushes_runtime_changes(app_client, tmp_path):
    from test_codex_protocol import Observer
    from backend.codex_protocol import ProtocolCollector
    app, _, actor, _ = app_client
    owner = str(actor['id'])
    observer = Observer(tmp_path, '0.166.0')
    class Host:
        running, registered = True, True
        async def call(self, payload):
            if payload['op'] == 'list_users':
                return {'users': [{'user_id': owner, 'state': 'ready', 'container_id': 'fixture'}] if self.registered else []}
            if payload['op'] == 'status_user':
                return {'user_id': owner, 'state': 'ready', 'container_present': True,
                        'running': self.running, 'volume_present': True, 'container_id': 'fixture'}
            assert payload['chat']['action'] == 'diagnostics'
            return {'user_id': owner, 'chat': {'ok': True, 'protocol': observer.export()}}
    host = Host()
    collector = ProtocolCollector(app.state.db, host)
    try:
        with app.state.changes.watch(owner) as notice:
            await collector.sync()
            notice.take(False)
            await collector.sync()
            assert not notice.changed.is_set()
            for running in (False, True):
                host.running = running
                await collector.sync()
                assert topics(notice) == {'runtime'}
            host.registered = False
            await collector.sync()
            assert topics(notice) == {'runtime'}
    finally:
        observer.close()
