"""Owner-only snapshots, push delivery, idle work and live session revocation."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.devices import LiveConnection
from backend.domain import digest
from backend.events import stream_events
from test_devices import login, pair


def request_for(client):
    async def connected():
        return False
    return SimpleNamespace(cookies={'hm_session': client.cookies.get('hm_session')}, is_disconnected=connected)


async def read(stream, name):
    frame = await asyncio.wait_for(anext(stream), 2)
    assert frame.startswith('event: ' + name + '\n'), frame
    return json.loads(frame.split('\ndata: ', 1)[1])


async def test_stream_requires_login_and_keeps_health_probe(app_client):
    _, client, _, _ = app_client
    assert (await client.get('/api/events')).status_code == 401
    assert (await client.get('/api/health')).json()['ok'] is True


async def test_stream_pushes_committed_changes_and_isolates_owners(app_client):
    app, client, actor, _, paired, _ = await pair(app_client)
    service = app.state.devices
    identity = paired['deviceId']

    class Socket:
        async def send_json(self, value): pass
        async def close(self, **kwargs): pass

    service.connections[identity] = LiveConnection(Socket(), digest(paired['token']), enabled=True)
    stream = (await stream_events(app.state.db, service, request_for(client))).body_iterator
    other = str(uuid4())
    with service.watch_authorization(other) as unrelated:
        try:
            assert (await read(stream, 'platform'))['ok']
            assert (await read(stream, 'authorization-waits'))['waits'] == []
            task = (await service.create_task(actor, identity, {
                'requestId': str(uuid4()), 'action': 'shell.exec', 'params': {'command': 'Get-Date'}}))['task']
            await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'awaiting_approval'})
            value = await read(stream, 'authorization-waits')
            assert value['waits'][0]['taskId'] == task['id']
            assert not unrelated.is_set()
            await service.rename(actor, identity, {'name': 'Renamed during approval'})
            assert (await read(stream, 'authorization-waits'))['waits'][0]['deviceName'] == 'Renamed during approval'
            # Coalesce rapid updates instead of retaining a queue of old states.
            await service.rename(actor, identity, {'name': 'Intermediate name'})
            await service.rename(actor, identity, {'name': 'Latest name'})
            assert (await read(stream, 'authorization-waits'))['waits'][0]['deviceName'] == 'Latest name'
            await service.cancel_task(actor, identity, task['id'])
            assert (await read(stream, 'authorization-waits'))['waits'][0]['cancelRequested']
            await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'cancelled'})
            assert (await read(stream, 'authorization-waits'))['waits'] == []
            task = (await service.create_task(actor, identity, {
                'requestId': str(uuid4()), 'action': 'system.info', 'params': {}}))['task']
            await service._update_task(identity, {'type': 'task', 'taskId': task['id'], 'state': 'awaiting_approval'})
            assert len((await read(stream, 'authorization-waits'))['waits']) == 1
            await app.state.db.query("UPDATE device_tasks SET created_at=now()-interval '61 seconds' WHERE id=$1", [task['id']])
            await service.expire_approvals()
            assert (await read(stream, 'authorization-waits'))['waits'][0]['cancelRequested']
            await service._disconnect(identity, service.connections[identity])
            assert (await read(stream, 'authorization-waits'))['waits'] == []
        finally:
            await stream.aclose()
    assert service.authorization_watchers == {}


async def test_idle_heartbeats_dont_query_waits_and_logout_closes_stream(app_client, monkeypatch):
    import backend.events as events
    monkeypatch.setattr(events, 'HEARTBEAT_SECONDS', .05)
    app, client, _, headers = await login(app_client)
    service = app.state.devices
    calls = []
    original = service.authorization_waits
    async def snapshot(actor):
        calls.append(actor['id'])
        return await original(actor)
    monkeypatch.setattr(service, 'authorization_waits', snapshot)
    stream = (await stream_events(app.state.db, service, request_for(client))).body_iterator
    try:
        await read(stream, 'platform')
        await read(stream, 'authorization-waits')
        for _ in range(3):
            assert (await read(stream, 'platform'))['ok']
        assert len(calls) == 1
        await client.post('/api/logout', headers=headers, json={})
        assert (await read(stream, 'auth-error'))['status'] == 401
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()
    assert service.authorization_watchers == {}


@pytest.mark.parametrize('change', ['permission', 'expiry', 'disabled', 'outage'])
async def test_stream_rechecks_policy_expiry_and_fails_closed(app_client, monkeypatch, change):
    import backend.events as events
    monkeypatch.setattr(events, 'HEARTBEAT_SECONDS', .05)
    app, client, actor, _ = await login(app_client)
    stream = (await stream_events(app.state.db, app.state.devices, request_for(client))).body_iterator
    try:
        await read(stream, 'platform')
        await read(stream, 'authorization-waits')
        if change == 'permission':
            await app.state.db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false'),policy_version=policy_version+1 WHERE id=$1", [actor['group_id']])
            await read(stream, 'platform')
            value = await read(stream, 'authorization-waits')
            assert not value['available'] and value['waits'] == []
        elif change == 'outage':
            async def unavailable(*args):
                raise RuntimeError('private database details must never enter events')
            monkeypatch.setattr(events, 'authenticate', unavailable)
            assert await read(stream, 'platform') == {'ok': False}
        else:
            if change == 'expiry':
                await app.state.db.query('UPDATE sessions SET expires_at=$1 WHERE user_id=$2', [datetime(2000, 1, 1, tzinfo=timezone.utc), actor['id']])
            else:
                await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [actor['id']])
            assert (await read(stream, 'auth-error'))['status'] == 401
    finally:
        await stream.aclose()
    assert app.state.devices.authorization_watchers == {}
