"""History SSE delivery, bounded idle work, cancellation and real authorization."""
import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.datastructures import QueryParams

from backend.chat import handle
from backend.chat_history import HistoryUpdates, stream_history
from backend.service import authenticate
from test_devices import login


async def frame(stream, expected):
    async with asyncio.timeout(3):
        while True:
            value = await anext(stream)
            if expected != 'heartbeat' and value.startswith('event: heartbeat\n'):
                continue
            break
    assert value.startswith('event: ' + expected + '\n'), value
    return json.loads(value.split('\ndata: ', 1)[1])


def request(client=None, query='nativeIds=true&follow=true'):
    async def connected(): return False
    return SimpleNamespace(method='GET', query_params=QueryParams(query),
                           headers={'accept': 'text/event-stream'},
                           cookies={'hm_session': client.cookies.get('hm_session')} if client else {},
                           is_disconnected=connected)


async def test_slow_read_sends_heartbeats_and_cancels_pending_work(monkeypatch):
    import backend.chat_history as module
    monkeypatch.setattr(module, 'HEARTBEAT_SECONDS', .02)
    hub = HistoryUpdates()
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def read():
        started.set()
        try: await asyncio.Event().wait()
        finally: cancelled.set()
    async def authorize(): pass
    stream = stream_history(request(), hub, 'owner', read, authorize).body_iterator
    await frame(stream, 'heartbeat')  # Response body starts before the slow RPC.
    await frame(stream, 'heartbeat')
    assert started.is_set()
    await stream.aclose()
    assert cancelled.is_set() and hub.listeners == {}


async def test_idle_is_cheap_coalesces_changes_and_suppresses_duplicates(monkeypatch):
    import backend.chat_history as module
    monkeypatch.setattr(module, 'HEARTBEAT_SECONDS', .02)
    hub = HistoryUpdates()
    calls, checks = [], []
    state = {'messages': ['first']}
    async def read(): calls.append(1); return dict(state)
    async def authorize(): checks.append(1)
    stream = stream_history(request(), hub, 'owner', read, authorize, follow=True).body_iterator
    try:
        await frame(stream, 'heartbeat')
        assert (await frame(stream, 'messages'))['messages'] == ['first']
        with hub.watch('other') as unrelated:
            for _ in range(3): await frame(stream, 'heartbeat')
            assert len(calls) == 1 and len(checks) >= 4
            state['messages'] = ['second']
            hub.notify('owner'); hub.notify('owner')
            assert not unrelated.is_set()
            await frame(stream, 'heartbeat')
            assert (await frame(stream, 'messages'))['messages'] == ['second']
            assert len(calls) == 2
            hub.notify('owner')
            await frame(stream, 'heartbeat')
            await frame(stream, 'heartbeat')
            # Same history is read once but not resent.
            await frame(stream, 'heartbeat')
            assert len(calls) == 3
    finally:
        await stream.aclose()
    assert hub.listeners == {}


async def test_periodic_reconciliation_reads_latest_without_browser_polling(monkeypatch):
    import backend.chat_history as module
    monkeypatch.setattr(module, 'HEARTBEAT_SECONDS', .02)
    monkeypatch.setattr(module, 'RECONCILE_SECONDS', .03)
    count = 0
    async def read():
        nonlocal count
        count += 1
        return {'revision': count}
    async def authorize(): pass
    stream = stream_history(request(), HistoryUpdates(), 'owner', read, authorize, follow=True).body_iterator
    try:
        await frame(stream, 'heartbeat')
        assert (await frame(stream, 'messages'))['revision'] == 1
        while True:
            raw = await asyncio.wait_for(anext(stream), 2)
            if raw.startswith('event: messages'):
                assert '"revision": 2' in raw
                break
    finally:
        await stream.aclose()


async def test_history_api_json_compatibility_pages_ids_and_errors(app_client):
    app, client, actor, _ = await login(app_client)
    owner, sid, native = str(actor['id']), str(uuid4()), str(uuid4())
    calls = []
    class Runtime:
        async def call(self, payload):
            calls.append(payload)
            if payload['chat']['action'] == 'poll':
                return {'user_id': owner, 'chat': {'ok': True, 'sessionId': native,
                        'state': 'completed', 'events': [], 'cursor': 0, 'hasMore': False}}
            if payload['chat']['sessionId'] != sid:
                return {'user_id': owner, 'chat': {'ok': False, 'code': 'CHAT_NOT_FOUND'}}
            return {'user_id': owner, 'chat': {'ok': True, 'sessionId': native, 'aliasSessionId': sid,
                    'messages': [{'id': 'm', 'role': 'assistant', 'text': '历史中文'}],
                    'hasMore': True, 'nextOffset': 'opaque_cursor', 'lastRun': None}}
    app.state.worker.runtime = Runtime()
    path = f'/api/codex/{owner}/chat/sessions/{sid}/messages'
    assert (await client.get(path)).json()['sessionId'] == sid
    response = await client.get(path+'?nativeIds=true&offset=opaque_cursor', headers={'Accept': 'text/event-stream'})
    assert response.status_code == 200 and response.headers['x-accel-buffering'] == 'no'
    assert 'event: messages' in response.text and 'event: done' in response.text and native in response.text
    assert calls[-1]['chat']['offset'] == 'opaque_cursor'
    assert (await client.get(path+'?follow=true&offset=opaque_cursor', headers={'Accept': 'text/event-stream'})).status_code == 400
    assert (await client.get(path+'?offset=../bad', headers={'Accept': 'text/event-stream'})).status_code == 400
    missing = await client.get(path.replace(sid, str(uuid4())), headers={'Accept': 'text/event-stream'})
    assert 'event: error' in missing.text and '"status": 404' in missing.text
    assert app.state.history_updates.listeners == {}
    with app.state.history_updates.watch(owner) as changed, app.state.history_updates.watch(str(uuid4())) as unrelated:
        completed = await client.get(f'/api/codex/{owner}/chat/runs/{uuid4()}/events')
        assert completed.status_code == 200 and changed.is_set() and not unrelated.is_set()
    client.cookies.clear()
    assert (await client.get(path, headers={'Accept': 'text/event-stream'})).status_code == 401


@pytest.mark.parametrize('change', ['logout', 'expiry', 'disabled', 'authorization', 'admin_demoted'])
async def test_open_history_stream_rechecks_access_and_cleans_up(app_client, monkeypatch, change):
    import backend.chat_history as module
    monkeypatch.setattr(module, 'HEARTBEAT_SECONDS', .02)
    app, client, actor, headers = await login(app_client)
    owner, sid = str(actor['id']), str(uuid4())
    if change == 'admin_demoted':
        other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'history_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id", [owner])
        owner = str(other['id'])
    class Runtime:
        calls = 0
        async def call(self, payload):
            self.calls += 1
            return {'user_id': owner, 'chat': {'ok': True, 'sessionId': sid, 'messages': [], 'hasMore': False, 'nextOffset': 0}}
    runtime = Runtime()
    stream = (await handle(app.state.db, runtime, request(client), owner, f'/sessions/{sid}/messages', {},
                          authenticate, codex_owner=owner, history_updates=app.state.history_updates)).body_iterator
    try:
        await frame(stream, 'heartbeat')
        await frame(stream, 'messages')
        if change == 'logout': await client.post('/api/logout', headers=headers, json={})
        elif change == 'expiry': await app.state.db.query("UPDATE sessions SET expires_at=now()-interval '1 second' WHERE user_id=$1", [actor['id']])
        elif change == 'disabled': await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [actor['id']])
        elif change == 'authorization': await app.state.db.query('UPDATE users SET authorization_version=authorization_version+1 WHERE id=$1', [actor['id']])
        else: await app.state.db.query("UPDATE users SET role='user' WHERE id=$1", [actor['id']])
        error = await frame(stream, 'error')
        assert error['status'] in (401, 403)
        with pytest.raises(StopAsyncIteration): await anext(stream)
        assert runtime.calls == 1
    finally:
        await stream.aclose()
    assert app.state.history_updates.listeners == {}


async def test_authorization_lost_during_initial_read_never_sends_history(app_client):
    app, client, actor, _ = await login(app_client)
    owner, sid = str(actor['id']), str(uuid4())
    class Runtime:
        async def call(self, payload):
            await app.state.db.query('DELETE FROM sessions WHERE user_id=$1', [owner])
            return {'user_id': owner, 'chat': {'ok': True, 'messages': ['must-not-leak']}}
    response = await handle(app.state.db, Runtime(), request(client), owner, f'/sessions/{sid}/messages', {},
                            authenticate, codex_owner=owner, history_updates=app.state.history_updates)
    stream = response.body_iterator
    try:
        await frame(stream, 'heartbeat')
        assert (await frame(stream, 'error'))['status'] == 401
    finally:
        await stream.aclose()


async def test_batch_stream_skips_hidden_pages_without_another_http_request():
    offsets = []
    async def read_at(offset):
        offsets.append(offset)
        index = int(str(offset).replace('cursor-', ''))
        messages = [{'id': 'newest', 'text': 'newest'}] if index == 0 else (
            [{'id': f'old-{i}', 'text': 'older'} for i in range(9)] if index == 8 else [])
        return {'messages': messages, 'hasMore': index < 8, 'nextOffset': f'cursor-{index+1}' if index < 8 else 0}
    async def authorize(): pass
    stream = stream_history(request(), HistoryUpdates(), 'owner', lambda: read_at(0), authorize,
                            read_next=read_at, batch=True).body_iterator
    try:
        first = await frame(stream, 'messages')
        assert first['loadingMore'] and first['messages'][0]['id'] == 'newest'
        last = await frame(stream, 'messages')
        assert not last['loadingMore'] and len(last['messages']) == 10
        assert last['messages'][-1]['id'] == 'newest'
        assert last['nativePages'] == 9
        assert last['coveredOffsets'] == offsets
        await frame(stream, 'done')
        assert offsets == [0] + [f'cursor-{i}' for i in range(1, 9)]
    finally:
        await stream.aclose()


async def test_batch_stops_at_visible_target_and_retains_older_cursor():
    offsets = []
    async def read_at(offset):
        offsets.append(offset)
        index = int(offset)
        return {'messages': [{'id': f'{index}-{i}'} for i in range(5)], 'hasMore': True, 'nextOffset': str(index+1)}
    async def authorize(): pass
    stream = stream_history(request(), HistoryUpdates(), 'owner', lambda: read_at('10'), authorize,
                            read_next=read_at, offset='10', batch=True).body_iterator
    try:
        assert (await frame(stream, 'messages'))['loadingMore']
        last = await frame(stream, 'messages')
        assert len(last['messages']) == 10 and last['nextOffset'] == '12'
        assert last['hasMore'] and not last['loadingMore']
        assert offsets == ['10', '11']
        await frame(stream, 'done')
    finally:
        await stream.aclose()


async def test_batch_work_is_bounded_and_can_resume_after_empty_budget(monkeypatch):
    import backend.chat_history as module
    monkeypatch.setattr(module, 'MAX_NATIVE_PAGES', 3)
    async def read_at(offset):
        return {'messages': [], 'hasMore': True, 'nextOffset': str(int(offset)+1)}
    async def authorize(): pass
    stream = stream_history(request(), HistoryUpdates(), 'owner', lambda: read_at(0), authorize,
                            read_next=read_at, batch=True).body_iterator
    try:
        assert (await frame(stream, 'messages'))['loadingMore']
        last = await frame(stream, 'messages')
        assert last['nativePages'] == 3 and last['nextOffset'] == '3'
        assert last['hasMore'] and not last['loadingMore']
        await frame(stream, 'done')
    finally:
        await stream.aclose()


async def test_repeated_native_cursor_is_rejected_without_busy_loop():
    calls = []
    async def read_at(offset):
        calls.append(offset)
        return {'messages': [], 'hasMore': True, 'nextOffset': 'same'}
    async def authorize(): pass
    stream = stream_history(request(), HistoryUpdates(), 'owner', lambda: read_at(0), authorize,
                            read_next=read_at, batch=True).body_iterator
    try:
        await frame(stream, 'messages')
        assert (await frame(stream, 'error'))['status'] == 409
        assert calls == [0, 'same']
    finally:
        await stream.aclose()


async def test_batch_rechecks_authorization_between_native_pages(app_client):
    app, client, actor, _ = await login(app_client)
    owner, sid = str(actor['id']), str(uuid4())
    calls = []
    class Runtime:
        async def call(self, payload):
            offset = payload['chat']['offset']; calls.append(offset)
            if offset:
                await app.state.db.query('UPDATE users SET authorization_version=authorization_version+1 WHERE id=$1', [owner])
            return {'user_id': owner, 'chat': {'ok': True, 'messages': [{'id': 'message', 'text': 'must-not-leak' if offset else 'authorized'}],
                    'hasMore': True, 'nextOffset': 'cursor-1' if not offset else 'cursor-2'}}
    app.state.worker.runtime = Runtime()
    response = await client.get(f'/api/codex/{owner}/chat/sessions/{sid}/messages?batch=true', headers={'Accept': 'text/event-stream'})
    assert 'authorized' in response.text and 'must-not-leak' not in response.text
    assert '"status": 403' in response.text and calls == [0, 'cursor-1']
