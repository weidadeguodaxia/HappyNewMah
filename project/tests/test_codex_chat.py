import importlib.util
import json
from pathlib import Path
import queue
import sys
import time
import threading
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]


async def configured_codex_model(db, owner):
    from backend.runtime import insert_operation
    provider = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','test','https://example.com/v1','encrypted','[\"ui-only\"]'::jsonb) RETURNING id", [owner])
    async with db.transaction() as c:
        operation = await insert_operation(c, owner, owner, None, str(uuid4()), 'fixture', 'codex_configure')
        await c.query('INSERT INTO codex_model_bindings(id,owner_id,provider_id,model) VALUES($1,$2,$3,$4)', [operation['id'], owner, provider['id'], 'ui-only'])
        await c.query("UPDATE operations SET status='succeeded' WHERE id=$1", [operation['id']])
    return str(provider['id']), 'hm-codex-' + str(operation['id']).replace('-', '')


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT/'deployment/codex'/f'{name}.py')
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/'deployment/codex'))
    monkeypatch.setitem(sys.modules, 'codex_chat_contract', load('chat_contract'))
    module = load('runtime_codex_chat')
    # These tests exercise manager semantics with a deterministic RPC, not the
    # full native protocol. Real generated schemas are covered independently.
    class Observer:
        def __init__(self, root): pass
        def notification(self, value): return True
        def response(self, method, value): return True
        def refresh_version(self): pass
    monkeypatch.setattr(module, 'Observer', Observer)
    folder = tmp_path/'workspaces'
    folder.mkdir()
    monkeypatch.setattr(module, 'WORKSPACE', str(folder))
    calls, incoming, threads, current = [], queue.Queue(), {}, {}
    class WS:
        def recv(self, timeout):
            try:
                value = incoming.get(timeout=timeout)
                if value.get('params', {}).get('threadId') == 'native-thread':
                    value['params']['threadId'] = current.get('id')
                if value.get('method') == 'turn/completed':
                    value['params']['turn'].setdefault('id', 'native-turn')
                if value.get('method', '').startswith('item/'):
                    value.setdefault('params', {}).setdefault('turnId', 'native-turn')
                return json.dumps(value)
            except queue.Empty: raise TimeoutError()
    class RPC:
        def __init__(self, event=lambda _: None, observer=None): self.event = event; self.ws = WS()
        def call(self, method, params):
            calls.append((method, params))
            if method == 'thread/start':
                native = str(uuid4())
                threads[native] = {'id': native, 'cwd': params['cwd'], 'name': None, 'preview': '',
                    'status': {'type': 'idle'}, 'updatedAt': time.time(), 'createdAt': time.time(),
                    'path': str(module.CODEX_HOME/'sessions'/f'{native}.jsonl'), 'populated': False}
                return {'thread': dict(threads[native])}
            if method == 'thread/name/set':
                threads[params['threadId']]['name'] = params['name']; return {}
            if method == 'thread/read':
                identity = params['threadId']
                if identity not in threads:
                    row = manager.session(identity)
                    threads[identity] = {'id': identity, 'cwd': module.workspace_path(row['project'], row['managed']),
                        'path': str(module.CODEX_HOME/'sessions'/f'{identity}.jsonl'), 'status': {'type': 'idle'},
                        'name': row['title'], 'populated': False}
                return {'thread': dict(threads[identity])}
            if method == 'thread/list':
                return {'data': [dict(t) for t in threads.values() if t.get('populated') and
                    module.Manager.archived_thread(t) == params['archived']], 'nextCursor': None}
            if method in ('thread/archive', 'thread/unarchive'):
                thread = threads[params['threadId']]
                thread['path'] = str(module.CODEX_HOME/('archived_sessions' if method == 'thread/archive' else 'sessions')/(params['threadId']+'.jsonl'))
                return {'thread': dict(thread)} if method == 'thread/unarchive' else {}
            if method == 'thread/resume': return {'thread': {'id': params['threadId']}}
            if method == 'turn/start':
                current['id'] = params['threadId']; threads[current['id']]['populated'] = True
                return {'turn': {'id': 'native-turn'}}
            if method == 'turn/interrupt':
                incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'interrupted'}}})
                return {}
            if method == 'thread/items/list': return {'data': [{'item': {'id': 'a', 'type': 'agentMessage', 'text': 'reply'}}], 'nextCursor': None}
            raise AssertionError(method)
        def send(self, value): calls.append(('response', value))
        def receive(self, timeout): self.event(json.loads(self.ws.recv(timeout=timeout)))
        def close(self): pass
    manager = module.Manager(tmp_path, connect=RPC, model=lambda: {'model': 'api-model'})
    yield module, manager, calls, incoming
    manager.stop()
    manager.db.close()


def wait(predicate):
    end = time.monotonic() + 4
    while time.monotonic() < end:
        if predicate(): return
        time.sleep(.01)
    raise AssertionError('timed out')


def test_long_history_messages_are_not_truncated(native, monkeypatch):
    _, manager, _, _ = native
    text = '长消息😀' * 12000
    sid = str(uuid4())
    assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    rpc_type = manager.connect
    original_call = rpc_type.call
    def call(rpc, method, params):
        if method == 'thread/items/list':
            return {'data': [
                {'item': {'id': 'assistant', 'type': 'agentMessage', 'text': text}, 'turnId': 'long-turn'},
                {'item': {'id': 'user', 'type': 'userMessage', 'content': [{'type': 'text', 'text': text}]}, 'turnId': 'long-turn'},
            ], 'nextCursor': None}
        return original_call(rpc, method, params)
    monkeypatch.setattr(rpc_type, 'call', call)
    result = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert result['ok'] and not result['hasMore']
    assert [message['role'] for message in result['messages']] == ['user', 'assistant']
    assert all(message['text'] == text and message['turnId'] == 'long-turn' for message in result['messages'])
    size = len(json.dumps({'ok': True, 'user_id': str(uuid4()), 'chat': result}, ensure_ascii=True).encode()) + 1
    assert 262144 < size < 1048576


def send(manager, message='Hello'):
    sid, key = str(uuid4()), str(uuid4())
    assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': message}
    assert manager.handle(request)['ok']
    wait(lambda: manager.row('SELECT turn FROM runs WHERE id=?', (key,))['turn'])
    return sid, key, request


def test_per_turn_model_and_idempotency(native):
    _, manager, calls, incoming = native
    sid, key = str(uuid4()), str(uuid4())
    assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'Choose model', 'model': 'second-model'}
    assert manager.handle(request)['ok']
    wait(lambda: any(m == 'turn/start' for m, _ in calls))
    assert next(p for m, p in calls if m == 'turn/start')['model'] == 'second-model'
    assert manager.handle(request)['ok']
    assert manager.handle(dict(request, model='other-model'))['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    assert manager.handle(dict(request, model='bad model'))['code'] == 'CHAT_INVALID_REQUEST'
    incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
    manager.worker.join(3)


def test_session_pin_and_rename_persist_and_sort(native):
    _, manager, _, incoming = native
    first, second = str(uuid4()), str(uuid4())
    for sid in (first, second):
        assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    assert manager.handle({'action': 'rename', 'sessionId': first, 'title': '自定义名称'})['title'] == '自定义名称'
    assert manager.handle({'action': 'pin', 'sessionId': first, 'pinned': True})['pinned'] is True
    assert manager.handle({'action': 'pin', 'sessionId': first, 'pinned': 1})['code'] == 'CHAT_INVALID_REQUEST'
    assert manager.handle({'action': 'rename', 'sessionId': first, 'title': ' '})['code'] == 'CHAT_INVALID_REQUEST'
    assert manager.handle({'action': 'list', 'offset': 0})['sessions'][0]['id'] == manager.session(first)['native']
    key = str(uuid4())
    assert manager.handle({'action': 'send', 'sessionId': first, 'requestId': key, 'message': '第一条消息'})['ok']
    wait(lambda: manager.row('SELECT turn FROM runs WHERE id=?', (key,))['turn'])
    incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
    manager.worker.join(3)
    listed = manager.handle({'action': 'list', 'offset': 0})['sessions']
    assert listed[0]['id'] == manager.session(first)['native'] and listed[0]['title'] == '自定义名称' and listed[0]['pinned']
    assert manager.handle({'action': 'pin', 'sessionId': first, 'pinned': False})['pinned'] is False


@pytest.mark.parametrize('limit', [3, 5])
def test_concurrent_sessions_admission_idempotency_and_release(native, monkeypatch, limit):
    _, manager, _, _ = native
    gates = {}
    def execute(key, session, *_):
        manager.write("UPDATE runs SET state='running' WHERE id=?", (key,))
        gates[key].wait(4)
        manager.write("UPDATE runs SET state='completed' WHERE id=?", (key,))
    monkeypatch.setattr(manager, 'execute', execute)
    sessions = [str(uuid4()) for _ in range(limit + 1)]
    requests = []
    try:
        for sid in sessions:
            assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
            request = dict(action='send', sessionId=sid, requestId=str(uuid4()), message='work', maxConcurrentSessions=limit)
            gates[request['requestId']] = threading.Event()
            requests.append(request)
        for request in requests[:limit]:
            assert manager.handle(request)['ok']
        assert manager.handle(requests[-1])['code'] == 'CHAT_CONCURRENCY_LIMIT'
        assert manager.handle(requests[0])['ok']
        assert manager.handle(dict(requests[0], requestId=str(uuid4())))['code'] == 'CHAT_SESSION_BUSY'
        assert len(manager.handle({'action': 'list', 'offset': 0})['activeRuns']) == limit
        gates[requests[0]['requestId']].set()
        manager.workers[requests[0]['requestId']].join(2)
        assert manager.handle(requests[-1])['ok']
    finally:
        for gate in gates.values(): gate.set()
        for worker in list(manager.workers.values()): worker.join(2)


def test_dedup_workspace_serialization_stream_history_and_native_resume(native):
    module, manager, calls, incoming = native
    sid, key, request = send(manager)
    assert manager.handle(request)['ok']
    assert manager.handle(dict(request, message='different'))['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    sid2 = str(uuid4()); manager.handle({'action': 'create', 'sessionId': sid2})
    assert manager.handle(dict(request, sessionId=sid2, requestId=str(uuid4())))['code'] == 'CHAT_BUSY'
    for method, params in [('item/agentMessage/delta', {'itemId': 'a', 'delta': 'reply'}), ('item/completed', {'item': {'id': 'a', 'type': 'agentMessage', 'text': 'reply'}}), ('turn/completed', {'turn': {'status': 'completed'}})]:
        incoming.put({'method': method, 'params': dict(params, threadId='native-thread')})
    manager.worker.join(3)
    result = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert result['state'] == 'completed' and [e['type'] for e in result['events']] == ['delta', 'final']
    history = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert history['messages'][0]['text'] == 'reply'
    assert manager.handle(request)['state'] == 'completed'
    assert len([c for c in calls if c[0] == 'turn/start']) == 1
    second = dict(request, requestId=str(uuid4()), message='Continue')
    manager.handle(second)
    wait(lambda: len([c for c in calls if c[0] == 'turn/start']) == 2)
    assert ('thread/resume', next(p for m,p in calls if m == 'thread/resume')) in calls
    assert manager.handle({'action': 'stop', 'requestId': second['requestId']})['ok']
    manager.worker.join(3)
    assert manager.row('SELECT state FROM runs WHERE id=?', (second['requestId'],))['state'] == 'interrupted'


def test_reasoning_summary_streamed_bounded_and_raw_reasoning_ignored(native):
    _, manager, _, incoming = native
    _, key, _ = send(manager)
    for method, params in [
        ('item/reasoning/summaryTextDelta', {'itemId': 'r', 'summaryIndex': 0, 'delta': '正在分析需求'}),
        ('item/reasoning/textDelta', {'itemId': 'r', 'contentIndex': 0, 'delta': 'raw private reasoning'}),
        ('item/reasoning/summaryTextDelta', {'itemId': 'r', 'summaryIndex': 0, 'delta': '并检查代码' + 'x' * 700}),
        ('item/completed', {'item': {'id': 'r', 'type': 'reasoning'}}),
        ('turn/completed', {'turn': {'status': 'completed'}}),
    ]:
        incoming.put({'method': method, 'params': dict(params, threadId='native-thread')})
    manager.worker.join(3)
    events = [json.loads(row['data']) for row in manager.db.execute('SELECT data FROM events WHERE run=? ORDER BY seq', (key,))]
    assert events[0]['type'] == 'progress' and events[0]['text'] == '正在分析需求'
    assert events[-1]['type'] == 'progress' and len(events[-1]['text']) == 500
    assert 'raw private reasoning' not in json.dumps(events)


@pytest.mark.parametrize('text,count', [('small delta', 3350), ('中文', 300), ('😀' * 3000, 20)])
def test_poll_drains_backlog_with_bounded_wire_size_and_resumable_cursor(native, text, count):
    _, manager, _, _ = native
    sid, key = str(uuid4()), str(uuid4())
    assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    manager.write('INSERT INTO runs(id,session,hash,state,turn,created) VALUES(?,?,?,?,?,?)',
                  (key, sid, 'fixture', 'completed', 'native-turn', time.time()))
    events = [{'seq': i, 'type': 'delta', 'text': text} for i in range(1, count)]
    events.append({'seq': count, 'type': 'final', 'text': text, 'start': True})
    with manager.lock, manager.db:
        manager.db.executemany('INSERT INTO events(run,seq,data) VALUES(?,?,?)',
                              [(key, event['seq'], json.dumps(event)) for event in events])
    # Approval descriptions also travel inside the host's 256 KiB envelope.
    for _ in range(2):
        identity = str(uuid4())
        manager.pending[identity] = {'run': key, 'view': {'id': identity, 'description': '😀' * 3900}}
    cursor, received, calls = 0, [], 0
    while True:
        result = manager.handle({'action': 'poll', 'requestId': key, 'cursor': cursor})
        assert result['ok'] and result['state'] == 'completed'
        assert len(json.dumps({'ok': True, 'user_id': str(uuid4()), 'chat': result}, ensure_ascii=True).encode()) < 262144
        assert result['events'] and result['events'][0]['seq'] == cursor + 1
        received.extend(result['events'])
        cursor = result['cursor']
        assert cursor == received[-1]['seq']
        calls += 1
        if not result['hasMore']:
            break
    assert received == events
    if count == 3350:
        assert calls <= 20  # A token-heavy reply must not require hundreds of docker exec calls.
    empty = manager.handle({'action': 'poll', 'requestId': key, 'cursor': cursor})
    assert empty['events'] == [] and empty['cursor'] == cursor and not empty['hasMore']


@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'max'])
def test_reasoning_effort_reaches_turn_and_is_part_of_dedup(native, effort):
    _, manager, calls, _ = native
    sid, key = str(uuid4()), str(uuid4())
    manager.handle({'action': 'create', 'sessionId': sid})
    request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'hello', 'effort': effort}
    assert manager.handle(request)['ok']
    wait(lambda: any(m == 'turn/start' for m, _ in calls))
    assert next(p for m, p in calls if m == 'turn/start')['effort'] == effort
    assert manager.handle(request)['ok']
    assert manager.handle(dict(request, effort='invalid' if effort != 'invalid' else 'low'))['code'] == 'CHAT_INVALID_REQUEST'
    other = 'high' if effort != 'high' else 'low'
    assert manager.handle(dict(request, effort=other))['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'


def test_main_turn_keeps_effort_and_receives_isolated_image_instruction(native):
    _, manager, calls, incoming = native
    sid = str(uuid4()); manager.handle({'action': 'create', 'sessionId': sid})
    key = str(uuid4())
    manager.handle({'action': 'send', 'sessionId': sid, 'requestId': key, 'message': '开发网站并生成配图', 'effort': 'high'})
    wait(lambda: any(m == 'turn/start' for m, _ in calls))
    start = next(p for m, p in calls if m == 'thread/start')
    turn = next(p for m, p in calls if m == 'turn/start')
    assert turn['effort'] == 'high'
    assert '/etc/codex/bin/hnm-imagegen' in start['developerInstructions']
    incoming.put({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
    manager.worker.join(3)


def test_failure_reason_is_classified_and_survives_listing_and_history(native):
    _, manager, _, incoming = native
    sid, key, _ = send(manager)
    incoming.put({'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': {'message': "Complexity 'high' is not supported for this image model. private-token"}}}})
    manager.worker.join(3)
    run = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert run['error']['code'] == 'CODEX_IMAGE_COMPLEXITY_UNSUPPORTED'
    listing = manager.handle({'action': 'list', 'offset': 0})['sessions']
    assert listing[0]['lastRun']['error'] == run['error']
    history = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert history['lastRun']['error'] == run['error']
    assert 'private-token' not in json.dumps([run, listing, history], ensure_ascii=False)


def test_upstream_retries_exhausted_reason_survives_history(native):
    _, manager, _, incoming = native
    sid, key, _ = send(manager)
    incoming.put({'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': {
        'message': '503 Service Unavailable: CODEX_UPSTREAM_RETRIES_EXHAUSTED private-token',
        'codexErrorInfo': 'other'}}}})
    manager.worker.join(3)
    run = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert run['error']['code'] == 'CODEX_UPSTREAM_RETRIES_EXHAUSTED'
    assert '重试 5 次' in run['error']['message']
    history = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert history['lastRun']['error'] == run['error']
    assert 'private-token' not in json.dumps([run, history], ensure_ascii=False)


@pytest.mark.parametrize('code', ['MODEL_CAPABILITY_UNSUPPORTED', 'MODEL_CONTEXT_REQUIRED', 'continuation_not_supported', 'context_missing'])
def test_deterministic_model_error_reason_survives_history(native, code):
    _, manager, _, incoming = native
    sid, key, _ = send(manager)
    incoming.put({'method': 'turn/completed', 'params': {'turn': {'status': 'failed', 'error': {
        'message': '501 Service Unavailable: ' + code + ' private-token',
        'codexErrorInfo': 'httpConnectionFailed'}}}})
    manager.worker.join(3)
    run = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert run['error']['code'] == code
    assert '未自动重试' in run['error']['message']
    history = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert history['lastRun']['error'] == run['error']
    assert 'private-token' not in json.dumps([run, history], ensure_ascii=False)


@pytest.mark.parametrize('status,allowed', [
    ('systemError', True), ('active', False), ('unknown', False),
])
def test_continue_after_native_failure_preserves_prior_run(native, monkeypatch, status, allowed):
    _, manager, calls, incoming = native
    sid, key, request = send(manager)
    incoming.put({'method': 'turn/completed', 'params': {'turn': {
        'status': 'failed', 'error': {'message': 'exceeded retry limit, last status: 429 Too Many Requests'},
    }}})
    manager.worker.join(3)
    assert manager.latest_run(sid)['state'] == 'failed'
    original_call = manager.connect.call
    def call(rpc, method, params):
        result = original_call(rpc, method, params)
        if method == 'thread/read':
            result['thread']['status'] = {'type': status}
        return result
    monkeypatch.setattr(manager.connect, 'call', call)
    fresh = dict(request, requestId=str(uuid4()), message='Continue with saved files')
    result = manager.handle(fresh)
    if not allowed:
        assert result['code'] == 'CHAT_SESSION_BUSY'
        assert len([m for m, _ in calls if m == 'turn/start']) == 1
        return
    assert result['ok']
    wait(lambda: len([m for m, _ in calls if m == 'turn/start']) == 2)
    incoming.put({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
    manager.worker.join(3)
    assert manager.latest_run(sid)['state'] == 'completed'
    assert manager.handle(request)['state'] == 'failed'
    assert manager.row('SELECT state FROM runs WHERE id=?', (key,))['state'] == 'failed'
    assert len([m for m, _ in calls if m == 'turn/start']) == 2


def test_history_requests_ten_items_and_preserves_native_cursor(native):
    import base64
    _, manager, calls, _ = native
    sid = str(uuid4())
    manager.handle({'action': 'create', 'sessionId': sid})
    manager.write('UPDATE sessions SET native=? WHERE id=?', ('native-history', sid))
    first = manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})
    assert first['ok'] and first['messages'][0]['text'] == 'reply'
    assert calls[-1] == ('thread/items/list', {
        'threadId': 'native-history', 'limit': 10, 'sortDirection': 'desc', 'cursor': None,
    })
    cursor = base64.urlsafe_b64encode(json.dumps('native-older-cursor').encode()).decode()
    manager.handle({'action': 'messages', 'sessionId': sid, 'offset': cursor})
    assert calls[-1][1]['limit'] == 10 and calls[-1][1]['cursor'] == 'native-older-cursor'


def test_approval_bound_to_request_and_expiry(native):
    _, manager, calls, incoming = native
    sid, key, request = send(manager)
    incoming.put({'id': 91, 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'native-thread', 'turnId': 'native-turn', 'command': 'echo approval'}})
    wait(lambda: manager.pending)
    approval = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})['approvals'][0]
    other = str(uuid4())
    assert manager.handle({'action': 'approve', 'requestId': other, 'approvalId': approval['id'], 'decision': 'accept'})['code'] == 'CHAT_NOT_FOUND'
    assert manager.handle({'action': 'approve', 'requestId': key, 'approvalId': approval['id'], 'decision': 'decline'})['ok']
    wait(lambda: ('response', {'id': 91, 'result': {'decision': 'decline'}}) in calls)
    assert manager.handle({'action': 'approve', 'requestId': key, 'approvalId': approval['id'], 'decision': 'accept'})['code'] == 'CODEX_APPROVAL_EXPIRED'


def test_restart_preserves_dedup_and_marks_inflight_interrupted(native, tmp_path):
    module, manager, _, _ = native
    sid, key, request = send(manager)
    manager.stop()
    restored = module.Manager(tmp_path, connect=manager.connect, model=manager.model)
    assert restored.handle(request)['state'] == 'interrupted'
    assert restored.handle({'action': 'list', 'offset': 0})['sessions'][0]['id'] == manager.canonical(manager.session(sid))
    restored.db.close()


@pytest.mark.parametrize('status,released', [
    ('idle', True), ('notLoaded', True), ('active', False), ('unknown', False), (None, False),
])
def test_restart_reconciles_actual_native_state_without_replaying(native, tmp_path, status, released):
    module, manager, calls, _ = native
    sid, key = str(uuid4()), str(uuid4())
    assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
    manager.write('INSERT INTO runs(id,session,hash,state,created) VALUES(?,?,?,?,?)',
                  (key, sid, 'pre-crash-fingerprint', 'running', time.time()))
    actual = {'type': status} if status else {}
    original = manager.connect
    class StateRPC(original):
        def call(self, method, params):
            value = super().call(method, params)
            if method == 'thread/read':
                value['thread']['status'] = dict(actual)
            return value
    restored = module.Manager(tmp_path, connect=StateRPC, model=manager.model)
    try:
        assert restored.latest_run(sid)['state'] == 'reconciliation_required'
        migration = restored.handle({'action': 'migrate_native'})
        assert migration.get('done', False) == released
        assert restored.latest_run(sid)['state'] == ('interrupted' if released else 'reconciliation_required')
        if not released:
            assert migration['code'] == 'CHAT_BUSY'
            fresh = {'action': 'send', 'sessionId': sid, 'requestId': str(uuid4()), 'message': 'new work'}
            assert restored.handle(fresh)['code'] == 'CODEX_CHAT_RECONCILIATION_REQUIRED'
            actual['type'] = 'idle'
            assert restored.handle({'action': 'migrate_native'})['done']
            assert restored.latest_run(sid)['state'] == 'interrupted'
        assert not [method for method, _ in calls if method == 'turn/start']
    finally:
        restored.stop(); restored.db.close()


def test_lost_turn_start_response_blocks_workspace_without_replay(native):
    _, manager, calls, _ = native
    original = manager.connect
    class LostRPC(original):
        def call(self, method, params):
            if method == 'turn/start':
                calls.append((method, params))
                raise TimeoutError('response lost after possible acceptance')
            return super().call(method, params)
    manager.connect = LostRPC
    sid, key = str(uuid4()), str(uuid4())
    manager.handle({'action': 'create', 'sessionId': sid})
    request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'do work'}
    assert manager.handle(request)['ok']
    manager.worker.join(3)
    assert manager.handle(request)['state'] == 'reconciliation_required'
    assert manager.handle(dict(request, requestId=str(uuid4())))['code'] == 'CODEX_CHAT_RECONCILIATION_REQUIRED'
    assert len([m for m,p in calls if m == 'turn/start']) == 1


@pytest.mark.parametrize('data', [
    {'action': 'rpc', 'method': 'thread/start'},
    {'action': 'messages', 'sessionId': '../../other', 'offset': 0},
    {'action': 'send', 'sessionId': str(uuid4()), 'requestId': str(uuid4()), 'message': 'x', 'cwd': '/etc'},
    {'action': 'poll', 'requestId': str(uuid4()), 'cursor': -1},
])
def test_contract_rejects_arbitrary_targets(data):
    with pytest.raises(ValueError): load('chat_contract').validate(data)


@pytest.mark.parametrize('value', [1, 0, 'true', None, []])
def test_archive_filter_requires_boolean(value):
    with pytest.raises(ValueError):
        load('chat_contract').validate({'action': 'list', 'offset': 0, 'archived': value})


def test_session_archive_restore_delete_persistence_and_files(native, tmp_path):
    module, manager, _, _ = native
    pid, sid = str(uuid4()), str(uuid4())
    assert manager.handle({'action': 'create_project', 'projectId': pid, 'name': 'Keep files'})['ok']
    created = manager.handle({'action': 'create', 'sessionId': sid, 'projectId': pid})
    proof = Path(created['workspace'])/'proof.txt'
    proof.write_text('preserved')
    assert not created['archived']
    for _ in range(2):
        assert manager.handle({'action': 'archive', 'sessionId': sid})['status'] == 'archived'
    assert manager.handle({'action': 'list', 'offset': 0})['sessions'] == []
    assert manager.handle({'action': 'projects', 'offset': 0})['projects'][0]['sessionCount'] == 0
    archived = manager.handle({'action': 'list', 'offset': 0, 'archived': True})['sessions']
    assert len(archived) == 1 and archived[0]['id'] == manager.canonical(manager.session(sid)) and archived[0]['archived']
    assert manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})['ok']
    assert manager.handle({'action': 'send', 'sessionId': sid, 'requestId': str(uuid4()), 'message': 'no'})['code'] == 'CHAT_SESSION_ARCHIVED'
    restarted = module.Manager(tmp_path, connect=manager.connect, model=manager.model)
    try:
        assert restarted.handle({'action': 'list', 'offset': 0, 'archived': True})['sessions'][0]['id'] == manager.canonical(manager.session(sid))
        for _ in range(2):
            assert restarted.handle({'action': 'restore', 'sessionId': sid})['status'] == 'active'
        assert restarted.handle({'action': 'projects', 'offset': 0})['projects'][0]['sessionCount'] == 1
        for _ in range(2):
            assert restarted.handle({'action': 'delete', 'sessionId': sid})['status'] == 'deleted'
        assert restarted.handle({'action': 'list', 'offset': 0})['sessions'] == []
        assert restarted.handle({'action': 'list', 'offset': 0, 'archived': True})['sessions'] == []
        for request in [
            {'action': 'messages', 'sessionId': sid, 'offset': 0},
            {'action': 'create', 'sessionId': sid, 'projectId': pid},
            {'action': 'send', 'sessionId': sid, 'requestId': str(uuid4()), 'message': 'no'},
            {'action': 'archive', 'sessionId': sid}, {'action': 'restore', 'sessionId': sid},
        ]:
            assert restarted.handle(request)['code'] == 'CHAT_NOT_FOUND'
        assert proof.read_text() == 'preserved'
        assert restarted.row('SELECT status FROM sessions WHERE id=?', (sid,))['status'] == 'deleted'
    finally:
        restarted.stop(); restarted.db.close()


def test_active_and_uncertain_sessions_block_lifecycle_and_deleted_events(native):
    _, manager, _, incoming = native
    sid, key, request = send(manager)
    for action in ('archive', 'restore', 'delete'):
        assert manager.handle({'action': action, 'sessionId': sid})['code'] == 'CHAT_SESSION_BUSY'
    incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
    manager.worker.join(3)
    manager.write("UPDATE runs SET state='reconciliation_required' WHERE id=?", (key,))
    assert manager.handle({'action': 'delete', 'sessionId': sid})['code'] == 'CHAT_SESSION_BUSY'
    manager.write("UPDATE runs SET state='completed' WHERE id=?", (key,))
    assert manager.handle({'action': 'delete', 'sessionId': sid})['ok']
    assert manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})['code'] == 'CHAT_NOT_FOUND'
    assert manager.handle(request)['code'] == 'CHAT_NOT_FOUND'


def test_archive_pagination_excludes_deleted_and_preserves_empty_sessions(native):
    _, manager, _, _ = native
    archived = []
    for i in range(67):
        sid = str(uuid4())
        assert manager.handle({'action': 'create', 'sessionId': sid})['ok']
        if i < 35:
            archived.append(sid)
            manager.handle({'action': 'archive', 'sessionId': sid})
        elif i == 66:
            manager.handle({'action': 'delete', 'sessionId': sid})
    active = manager.handle({'action': 'list', 'offset': 0})
    assert len(active['sessions']) == 30 and active['hasMore']
    tail = manager.handle({'action': 'list', 'offset': 30})
    assert len(tail['sessions']) == 1 and not tail['hasMore']
    first = manager.handle({'action': 'list', 'offset': 0, 'archived': True})
    second = manager.handle({'action': 'list', 'offset': 30, 'archived': True})
    assert len(first['sessions']) == 30 and first['hasMore']
    assert len(second['sessions']) == 5 and not second['hasMore']
    assert {s['id'] for s in first['sessions'] + second['sessions']} == {manager.session(s)['native'] for s in archived}


async def test_api_owner_csrf_admin_readonly_and_stream_authorization(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    owner = str(admin['id'])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    foreign = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'codex_foreign','Foreign',password_hash,group_id FROM users WHERE id=$1 RETURNING id", [owner])
    calls = []
    class Runtime:
        alias = None
        model_id = 'ui-only'
        open_sessions = []
        async def call(self, payload):
            calls.append(payload)
            if payload['op'] == 'codex':
                return {'user_id': owner, 'codex': {'running': True, 'version': '0.166.0',
                    'modelConfigured': self.alias is not None, 'modelAlias': self.alias, 'modelId': self.model_id if self.alias else None}}
            action = payload['chat']['action']
            result = {'projects': {'ok': True, 'projects': [], 'hasMore': False}, 'create_project': {'ok': True, 'project': {'id': payload['chat'].get('projectId')}}, 'list': {'ok': True, 'sessions': [{'id': sid, 'aliasIds': []} for sid in self.open_sessions] if not payload['chat'].get('archived') else [], 'hasMore': False, 'activeRun': None}, 'create': {'ok': True},
                      'send': {'ok': True, 'state': 'queued'}, 'stop': {'ok': True},
                      'archive': {'ok': True}, 'restore': {'ok': True}, 'delete': {'ok': True}, 'rename': {'ok': True}, 'pin': {'ok': True},
                      'poll': {'ok': True, 'requestId': str(uuid4()), 'sessionId': str(uuid4()), 'state': 'completed', 'events': [], 'cursor': 0, 'hasMore': False}}[action]
            if action == 'create' and payload['chat']['sessionId'] not in self.open_sessions:
                self.open_sessions.append(payload['chat']['sessionId'])
            return {'ok': True, 'user_id': payload['user_id'], 'chat': result}
    runtime = app.state.worker.runtime = Runtime()
    base = '/api/codex/' + owner + '/chat'
    assert (await client.get(base+'/sessions')).status_code == 200
    assert (await client.get(base+'/sessions?archived=true')).status_code == 200
    assert calls[-1]['chat'] == {'action': 'list', 'offset': 0, 'archived': True}
    assert (await client.get(base+'/sessions?archived=1')).status_code == 400
    lifecycle_sid = str(uuid4())
    for action, body in [('rename', {'title': '新的名称'}), ('pin', {'pinned': True})]:
        path = base + '/sessions/' + lifecycle_sid + '/' + action
        assert (await client.post(path, json=body)).status_code == 403
        assert (await client.post(path, headers=headers, json={})).status_code == 400
        assert (await client.post(path, headers=headers, json=body)).status_code == 200
        assert calls[-1]['chat'] == {'action': action, 'sessionId': lifecycle_sid, **body}
    assert (await client.post(base+'/sessions/'+lifecycle_sid+'/pin', headers=headers, json={'pinned': 1})).status_code == 400
    for action, method, suffix in [('archive', 'POST', '/archive'), ('restore', 'POST', '/restore'), ('delete', 'DELETE', '')]:
        path = base + '/sessions/' + lifecycle_sid + suffix
        assert (await client.request(method, path, json={})).status_code == 403
        assert (await client.request(method, path, headers=headers, json={'cwd': '/etc'})).status_code == 400
        assert (await client.request(method, path, headers=headers, json={})).status_code == 200
        assert calls[-1]['chat'] == {'action': action, 'sessionId': lifecycle_sid}
        assert await db.one('SELECT id FROM audit_events WHERE target_id=$1 AND action=$2', [owner, 'codex.chat.session.' + action])
    assert (await client.post(base+'/sessions', json={'sessionId': str(uuid4())})).status_code == 403
    project_id = str(uuid4())
    assert (await client.get(base+'/projects')).status_code == 200
    assert (await client.post(base+'/projects', json={'projectId': project_id, 'name': 'test'})).status_code == 403
    assert (await client.post(base+'/projects', headers=headers, json={'projectId': project_id, 'name': '\n'})).status_code == 400
    assert (await client.post(base+'/projects', headers=headers, json={'projectId': project_id, 'name': 'API project'})).status_code == 200
    assert calls[-1]['chat'] == {'action': 'create_project', 'projectId': project_id, 'name': 'API project'}
    session_id = str(uuid4())
    rejected = await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id})
    assert rejected.status_code == 409 and rejected.json()['error']['code'] == 'CODEX_MODEL_REQUIRED'
    assert '大模型管理' in rejected.json()['error']['message']
    assert (await client.post(base+f'/sessions/{session_id}/runs', headers=headers, json={'requestId': str(uuid4()), 'message': 'Hi'})).status_code == 409
    provider, alias = await configured_codex_model(db, owner)
    rejected = await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id})
    assert rejected.status_code == 409 and '运行环境' in rejected.json()['error']['message']
    runtime.alias = alias
    runtime.model_id = 'different-model'
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id})).status_code == 409
    runtime.model_id = 'ui-only'
    await db.query("UPDATE users SET role='user' WHERE id=$1", [owner])
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id, 'projectPath': '../other'})).status_code == 400
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id, 'projectPath': 'api-project'})).status_code == 200
    assert calls[-1]['chat']['projectPath'] == 'api-project'
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4()), 'projectId': project_id})).status_code == 200
    assert calls[-1]['chat']['projectId'] == project_id
    for _ in range(1):
        assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4())})).status_code == 200
    for _ in range(4):
        assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4())})).status_code == 200
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': session_id, 'projectPath': 'api-project'})).status_code == 200
    await db.query("UPDATE users SET role='admin' WHERE id=$1", [owner])
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4()), 'projectId': project_id, 'projectPath': 'ambiguous'})).status_code == 400
    assert (await client.post(base+f'/sessions/{session_id}/runs', headers=headers, json={'requestId': str(uuid4()), 'message': 'Hi'})).status_code == 200
    await db.query('UPDATE model_providers SET models=$2::jsonb WHERE id=$1', [provider, '["ui-only","second-model"]'])
    assert (await client.post(base+f'/sessions/{session_id}/runs', headers=headers, json={'requestId': str(uuid4()), 'message': 'Hi', 'model': 'second-model'})).status_code == 200
    assert calls[-1]['chat']['model'] == 'second-model'
    before = len(calls)
    assert (await client.post(base+f'/sessions/{session_id}/runs', headers=headers, json={'requestId': str(uuid4()), 'message': 'Hi', 'model': 'unlisted'})).status_code == 409
    assert not any(p['op'] == 'codex_chat' for p in calls[before:])
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1', [provider])
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4())})).status_code == 409
    assert (await client.post(base+f'/sessions/{session_id}/runs', headers=headers, json={'requestId': str(uuid4()), 'message': 'Hi'})).status_code == 409
    assert (await client.get(base+'/sessions')).status_code == 200
    assert (await client.post(base+f'/runs/{uuid4()}/stop', headers=headers, json={})).status_code == 200
    await db.query('UPDATE model_providers SET enabled=true WHERE id=$1', [provider])
    other = '/api/codex/' + str(foreign['id']) + '/chat'
    assert (await client.get(other+'/projects')).status_code == 200
    assert (await client.post(other+'/projects', headers=headers, json={'projectId': str(uuid4()), 'name': 'forbidden'})).status_code == 403
    assert (await client.get(other+'/sessions')).status_code == 200
    assert await db.one("SELECT id FROM audit_events WHERE target_id=$1 AND action='chat.sessions.read'", [str(foreign['id'])])
    assert (await client.post(other+'/sessions', headers=headers, json={'sessionId': str(uuid4())})).status_code == 403
    for method, suffix in [('POST', '/archive'), ('POST', '/restore'), ('DELETE', '')]:
        assert (await client.request(method, other+'/sessions/'+lifecycle_sid+suffix, headers=headers, json={})).status_code == 403
    assert (await client.post(other+'/sessions/'+lifecycle_sid+'/rename', headers=headers, json={'title': '禁止'})).status_code == 403
    assert (await client.post(other+'/sessions/'+lifecycle_sid+'/pin', headers=headers, json={'pinned': True})).status_code == 403
    key = str(uuid4())
    response = await client.get(base+f'/runs/{key}/events')
    assert response.status_code == 200 and 'event: update' in response.text
    await db.query("UPDATE users SET role='user' WHERE id=$1", [owner])
    assert (await client.get(other+'/projects')).status_code == 403
    assert (await client.get(other+'/sessions')).status_code == 403
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{invokeModel}','false')")
    assert (await client.post(base+'/sessions/'+lifecycle_sid+'/archive', headers=headers, json={})).status_code == 200
    assert (await client.post(base+f'/sessions/{uuid4()}/runs', headers=headers, json={'requestId': key, 'message': 'Hi'})).status_code == 403
    assert all(p['op'] in ('codex', 'codex_chat') and 'profile' not in p for p in calls)


@pytest.mark.parametrize('path', ['', '/etc', '../other', 'a/../b', './a', 'a//b', 'a/', 'a\\b', ' a', 'a/ ', 'a\n', 'a'*65])
def test_project_contract_rejects_unsafe_paths(path):
    with pytest.raises(ValueError):
        load('chat_contract').validate({'action': 'create', 'sessionId': str(uuid4()), 'projectPath': path})


def test_project_binding_resume_and_persistent_files(native, tmp_path):
    module, manager, calls, incoming = native
    sid, key = str(uuid4()), str(uuid4())
    create = {'action': 'create', 'sessionId': sid, 'projectPath': '团队/website'}
    assert manager.handle(create)['ok']
    project = Path(module.WORKSPACE)/'团队/website'
    (project/'keep.txt').write_text('persistent user file')
    assert manager.handle(create)['ok']
    assert manager.handle(dict(create, projectPath='other'))['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'hello'}
    assert manager.handle(request)['ok']
    wait(lambda: any(m == 'turn/start' for m, _ in calls))
    assert next(p for m,p in calls if m == 'thread/start')['cwd'] == str(project)
    incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
    manager.worker.join(3)
    manager.stop()
    restored = module.Manager(tmp_path, connect=manager.connect, model=manager.model)
    listing = restored.handle({'action': 'list', 'offset': 0})['sessions'][0]
    assert listing['projectPath'] == '团队/website' and listing['workspace'] == str(project)
    assert (project/'keep.txt').read_text() == 'persistent user file'
    assert restored.handle(dict(request, requestId=str(uuid4())))['ok']
    wait(lambda: any(m == 'thread/resume' for m, _ in calls))
    assert next(p for m,p in calls if m == 'thread/resume')['cwd'] == str(project)
    restored.stop()
    restored.db.close()


def test_project_symlink_and_file_rejected(native, tmp_path):
    module, manager, _, _ = native
    outside = tmp_path/'outside'; outside.mkdir()
    (Path(module.WORKSPACE)/'link').symlink_to(outside, target_is_directory=True)
    (Path(module.WORKSPACE)/'file').write_text('keep')
    for path in ('link/sub', 'file/sub'):
        result = manager.handle({'action': 'create', 'sessionId': str(uuid4()), 'projectPath': path})
        assert result['code'] == 'CODEX_PROJECT_UNAVAILABLE'
    assert not (outside/'sub').exists()
    assert not manager.handle({'action': 'list', 'offset': 0})['sessions']


def test_legacy_sessions_keep_original_directory(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setitem(sys.modules, 'codex_chat_contract', load('chat_contract'))
    module = load('runtime_codex_chat')
    sid = str(uuid4())
    with sqlite3.connect(tmp_path/'web-chat.sqlite3') as db:
        db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,native TEXT,title TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,count INTEGER NOT NULL DEFAULT 0)')
        db.execute('INSERT INTO sessions VALUES(?,NULL,?,0,0,0)', (sid, 'legacy'))
    manager = module.Manager(tmp_path, model=lambda: None)
    saved = manager.handle({'action': 'list', 'offset': 0})['sessions'][0]
    assert saved['id'] == sid and saved['projectPath'] == '' and saved['workspace'] == module.WORKSPACE
    manager.db.close()


def test_default_chat_and_project_sessions_use_separate_persistent_directories(native, tmp_path):
    module, manager, calls, incoming = native
    default = str(uuid4())
    created = manager.handle({'action': 'create', 'sessionId': default})
    assert created['ok'] and created['projectId'] is None
    assert created['workspace'] == str(Path(module.WORKSPACE).parent/'default')
    pid = str(uuid4())
    project_request = {'action': 'create_project', 'projectId': pid, 'name': '网站开发'}
    result = manager.handle(project_request)
    assert result['ok'] and result['project']['name'] == '网站开发'
    project_path = Path(module.WORKSPACE).parent/'projects'/pid
    assert result['project']['workspace'] == str(project_path)
    assert manager.handle(project_request) == result
    assert manager.handle(dict(project_request, name='different'))['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    sessions = [str(uuid4()), str(uuid4())]
    for sid in sessions:
        value = manager.handle({'action': 'create', 'sessionId': sid, 'projectId': pid})
        assert value['ok'] and value['workspace'] == str(project_path)
    assert manager.handle({'action': 'create', 'sessionId': sessions[0]})['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    assert manager.handle({'action': 'create', 'sessionId': default, 'projectId': pid})['code'] == 'CHAT_IDEMPOTENCY_CONFLICT'
    assert manager.handle({'action': 'create', 'sessionId': str(uuid4()), 'projectId': str(uuid4())})['code'] == 'CHAT_NOT_FOUND'
    (project_path/'project.txt').write_text('project data')
    (Path(created['workspace'])/'chat.txt').write_text('chat data')
    for sid in (default, *sessions):
        key = str(uuid4())
        assert manager.handle({'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'hi'})['ok']
        wait(lambda: manager.row('SELECT turn FROM runs WHERE id=?', (key,))['turn'])
        incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
        manager.worker.join(3)
    assert [params['cwd'] for method,params in calls if method == 'thread/start'] == [created['workspace'], str(project_path), str(project_path)]
    manager.stop()
    restored = module.Manager(tmp_path, connect=manager.connect, model=manager.model)
    saved = restored.handle({'action': 'projects', 'offset': 0})['projects']
    assert len(saved) == 1 and saved[0]['sessionCount'] == 2
    assert saved[0]['workspace'] == str(project_path)
    assert (project_path/'project.txt').read_text() == 'project data'
    assert (Path(created['workspace'])/'chat.txt').read_text() == 'chat data'
    assert next(s for s in restored.handle({'action': 'list', 'offset': 0})['sessions'] if s['id'] == manager.canonical(manager.session(default)))['projectId'] is None
    restored.db.close()


def test_directory_only_sessions_are_registered_as_projects_without_moving_files(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setitem(sys.modules, 'codex_chat_contract', load('chat_contract'))
    module = load('runtime_codex_chat')
    root = tmp_path/'codex'; root.mkdir()
    monkeypatch.setattr(module, 'WORKSPACE', str(root))
    (root/'legacy').mkdir(); (root/'legacy/keep.txt').write_text('legacy')
    old, direct = str(uuid4()), str(uuid4())
    with sqlite3.connect(tmp_path/'web-chat.sqlite3') as db:
        db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY,native TEXT,title TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,count INTEGER NOT NULL DEFAULT 0,project TEXT NOT NULL DEFAULT '')")
        db.executemany('INSERT INTO sessions(id,title,created,updated,project) VALUES(?,?,0,0,?)', [(old,'old','legacy'),(direct,'chat','')])
    manager = module.Manager(tmp_path, model=lambda: None)
    projects = manager.handle({'action': 'projects', 'offset': 0})['projects']
    assert len(projects) == 1 and projects[0]['workspace'] == str(root/'legacy')
    rows = {s['id']:s for s in manager.handle({'action': 'list', 'offset': 0})['sessions']}
    assert rows[old]['projectId'] == projects[0]['id']
    assert rows[direct]['projectId'] is None and rows[direct]['workspace'] == str(root)
    assert manager.handle({'action': 'create', 'sessionId': direct})['workspace'] == str(root)
    manager.db.close()
    restored = module.Manager(tmp_path, model=lambda: None)
    assert restored.handle({'action': 'projects', 'offset': 0})['projects'] == projects
    assert (root/'legacy/keep.txt').read_text() == 'legacy'
    restored.db.close()


def test_project_pagination_includes_empty_projects(native):
    _, manager, _, _ = native
    for number in range(33):
        assert manager.handle({'action': 'create_project', 'projectId': str(uuid4()), 'name': f'project {number}'})['ok']
    first = manager.handle({'action': 'projects', 'offset': 0})
    second = manager.handle({'action': 'projects', 'offset': 30})
    assert first['hasMore'] and len(first['projects']) == 30
    assert not second['hasMore'] and len(second['projects']) == 3
    assert len({p['id'] for p in first['projects'] + second['projects']}) == 33


@pytest.mark.parametrize('name', ['', '  ', ' bad', 'bad ', 'bad\nname', 'bad\x00name', 'x'*65])
def test_project_names_are_validated(name):
    with pytest.raises(ValueError):
        load('chat_contract').validate({'action': 'create_project', 'projectId': str(uuid4()), 'name': name})


def test_native_ids_aliases_and_native_metadata_are_authoritative(native):
    _, manager, calls, _ = native
    alias = str(uuid4())
    created = manager.handle({'action': 'create', 'sessionId': alias})
    identity = created['id']
    assert identity != alias and created['aliasIds'] == [alias]
    assert manager.handle({'action': 'create', 'sessionId': alias})['id'] == identity
    assert len([m for m, _ in calls if m == 'thread/start']) == 1
    rpc = manager.open_rpc()
    rpc.call('thread/name/set', {'threadId': identity, 'name': 'Native source'})
    rpc.call('thread/archive', {'threadId': identity})
    rpc.close()
    manager.write("UPDATE sessions SET title='stale',status='active' WHERE id=?", (alias,))
    assert manager.handle({'action': 'list', 'offset': 0})['sessions'] == []
    value = manager.handle({'action': 'list', 'offset': 0, 'archived': True})['sessions'][0]
    assert value['id'] == identity and value['title'] == 'Native source' and value['archived']
    assert manager.handle({'action': 'restore', 'sessionId': identity})['ok']
    assert manager.handle({'action': 'delete', 'sessionId': alias})['ok']
    for sid in (alias, identity):
        assert manager.handle({'action': 'messages', 'sessionId': sid, 'offset': 0})['code'] == 'CHAT_NOT_FOUND'
        assert manager.handle({'action': 'create', 'sessionId': sid})['code'] == 'CHAT_NOT_FOUND'
    assert not any(m == 'thread/delete' for m, _ in calls)


def test_legacy_native_migration_preserves_alias_and_archive_and_is_idempotent(native):
    _, manager, calls, _ = native
    alias = str(uuid4())
    identity = manager.handle({'action': 'create', 'sessionId': alias})['id']
    manager.write("UPDATE sessions SET native_synced=0,title='Legacy title',status='archived' WHERE id=?", (alias,))
    assert manager.handle({'action': 'list', 'offset': 0})['code'] == 'CODEX_CHAT_MIGRATION_REQUIRED'
    first = manager.handle({'action': 'migrate_native'})
    assert first['migrated'] == 1 and first['done']
    before = len(calls)
    second = manager.handle({'action': 'migrate_native'})
    assert second['migrated'] == 0 and len(calls) == before
    listed = manager.handle({'action': 'list', 'offset': 0, 'archived': True})['sessions'][0]
    assert listed['id'] == identity and listed['aliasIds'] == [alias] and listed['title'] == 'Legacy title'
    assert manager.row("SELECT value FROM schema_meta WHERE key='native_chat_version'")['value'] == '1'


def test_lost_thread_creation_reply_does_not_create_another_native_thread(native):
    _, manager, calls, _ = native
    original = manager.connect
    class LostCreation(original):
        def call(self, method, params):
            value = super().call(method, params)
            if method == 'thread/start':
                raise TimeoutError('lost native creation reply')
            return value
    manager.connect = LostCreation
    alias = str(uuid4())
    assert not manager.handle({'action': 'create', 'sessionId': alias})['ok']
    assert manager.handle({'action': 'create', 'sessionId': alias})['code'] == 'CODEX_CHAT_CREATION_UNCONFIRMED'
    assert manager.row('SELECT creation_state FROM sessions WHERE id=?', (alias,))['creation_state'] == 'unconfirmed'
    assert len([m for m, _ in calls if m == 'thread/start']) == 1
    assert not any(m == 'turn/start' for m, _ in calls)
    assert manager.handle({'action': 'delete', 'sessionId': alias})['ok']


def test_alias_and_native_retry_share_the_same_run_without_replay(native):
    _, manager, calls, incoming = native
    alias, key, request = send(manager)
    identity = manager.session(alias)['native']
    assert manager.handle(dict(request, sessionId=identity))['requestId'] == key
    incoming.put({'method': 'turn/completed', 'params': {'threadId': identity, 'turn': {'id': 'native-turn', 'status': 'completed'}}})
    manager.worker.join(3)
    assert manager.handle(dict(request, sessionId=identity))['state'] == 'completed'
    assert len([m for m, _ in calls if m == 'turn/start']) == 1


def test_other_turn_completion_and_approval_cannot_finish_or_authorize_current_run(native):
    _, manager, calls, incoming = native
    alias, key, _ = send(manager)
    identity = manager.session(alias)['native']
    incoming.put({'method': 'turn/completed', 'params': {'threadId': identity, 'turn': {'id': 'old-turn', 'status': 'completed'}}})
    incoming.put({'id': 314, 'method': 'item/commandExecution/requestApproval',
        'params': {'threadId': identity, 'turnId': 'old-turn', 'command': 'do not authorize'}})
    wait(lambda: any(m == 'response' and p.get('id') == 314 for m, p in calls))
    assert not manager.pending
    assert manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})['state'] == 'running'
    reply = next(p for m, p in calls if m == 'response' and p.get('id') == 314)
    assert 'error' in reply and 'result' not in reply
    incoming.put({'method': 'turn/completed', 'params': {'threadId': identity, 'turn': {'id': 'native-turn', 'status': 'completed'}}})
    manager.worker.join(3)
    assert manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})['state'] == 'completed'


def test_starting_events_wait_for_the_actual_turn_id_and_resume_events_are_ignored(native):
    _, manager, _, _ = native
    original = manager.connect
    class EarlyEvents(original):
        def call(self, method, params):
            value = super().call(method, params)
            if method == 'thread/resume':
                self.event({'method': 'turn/completed', 'params': {'threadId': params['threadId'], 'turn': {'id': 'old-turn', 'status': 'completed'}}})
            if method == 'turn/start':
                for turn_id in ('old-turn', 'native-turn'):
                    self.event({'method': 'turn/completed', 'params': {'threadId': params['threadId'], 'turn': {'id': turn_id, 'status': 'completed'}}})
            return value
    manager.connect = EarlyEvents
    alias = str(uuid4())
    identity = manager.handle({'action': 'create', 'sessionId': alias})['id']
    key = str(uuid4())
    assert manager.handle({'action': 'send', 'sessionId': identity, 'requestId': key, 'message': 'early notifications'})['ok']
    manager.worker.join(3)
    result = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert result['state'] == 'completed' and result['turnId'] == 'native-turn'


def test_read_rpc_rejects_unhandled_requests_and_reports_invalid_frames(native):
    module, _, _, _ = native
    sent, observed = [], []
    class Observer:
        def notification(self, value): observed.append(value); return False
        def response(self, method, value): return True
    frames = iter([
        json.dumps({'id': 991, 'method': 'new/interactive', 'params': {'private': 'not stored'}}),
        json.dumps({'id': 'hm-1', 'result': {}}),
    ])
    class WS:
        def send(self, value): sent.append(json.loads(value))
        def recv(self, timeout): return next(frames)
    rpc = module.RPC.__new__(module.RPC)
    rpc.ws, rpc.handler, rpc.observer, rpc.serial = WS(), None, Observer(), 0
    rpc.ready, rpc.unsupported_interactions = True, 0
    assert rpc.call('thread/read', {'threadId': str(uuid4())}) == {}
    assert any(v.get('id') == 991 and v.get('error', {}).get('code') == -32601 for v in sent)
    assert rpc.unsupported_interactions == 1
    observed.clear()
    with pytest.raises(module.ChatError, match='CODEX_PROTOCOL_INCOMPATIBLE'):
        rpc.decode('invalid-json-private-token')
    assert observed == [None]


def test_rpc_initialization_failure_closes_transport(native, monkeypatch):
    module, _, _, _ = native
    closed = []
    class WS:
        def send(self, value): pass
        def recv(self, timeout): return '{"id":"hm-1","result":{}}'
        def close(self): closed.append(True)
    class Observer:
        def refresh_version(self): pass
        def response(self, method, value): return False
    import websockets.sync.client
    monkeypatch.setattr(websockets.sync.client, 'unix_connect', lambda *args, **kwargs: WS())
    with pytest.raises(module.ChatError, match='CODEX_PROTOCOL_INCOMPATIBLE'):
        module.RPC(observer=Observer())
    assert closed == [True]


async def test_native_create_permissions_pending_jobs_and_legacy_id_presentation(app_client):
    app, client, administrator, password = app_client
    db, owner = app.state.db, str(administrator['id'])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'},
        json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    _, model_alias = await configured_codex_model(db, owner)
    old_id, native_id, request_id = str(uuid4()), str(uuid4()), str(uuid4())
    calls = []
    class Runtime:
        async def call(self, payload):
            calls.append(payload)
            if payload['op'] == 'codex':
                return {'user_id': owner, 'codex': {'running': True, 'version': '0.166.0',
                    'modelConfigured': True, 'modelAlias': model_alias, 'modelId': 'ui-only'}}
            action = payload['chat']['action']
            run = {'requestId': request_id, 'sessionId': native_id, 'aliasSessionId': old_id,
                'state': 'completed', 'turnId': 'native-turn'}
            value = {'id': native_id, 'aliasIds': [old_id], 'source': 'native', 'title': 'Native',
                'messageCount': 2, 'lastRun': run}
            if action == 'list':
                result = {'sessions': [value], 'activeRun': None, 'hasMore': False}
            elif action == 'create':
                result = dict(value, sessionId=native_id, aliasSessionId=old_id)
            elif action == 'send':
                result = run
            else:
                raise AssertionError(action)
            return {'ok': True, 'user_id': owner, 'chat': dict(result, ok=True)}
    app.state.worker.runtime = Runtime()
    base = f'/api/codex/{owner}/chat'
    legacy = (await client.get(base+'/sessions')).json()['sessions'][0]
    current = (await client.get(base+'/sessions?nativeIds=true')).json()['sessions'][0]
    assert legacy['id'] == old_id and legacy['lastRun']['sessionId'] == old_id
    assert current['id'] == native_id and current['lastRun']['sessionId'] == native_id
    for query, expected in [('', old_id), ('?nativeIds=true', native_id)]:
        response = await client.post(base+'/sessions'+query, headers=headers, json={'sessionId': old_id})
        assert response.status_code == 200 and response.json()['id'] == expected
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false')")
    before = len(calls)
    response = await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4())})
    assert response.status_code == 403 and len(calls) == before
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','true')")
    from backend.runtime import insert_operation
    async with db.transaction() as c:
        pending = await insert_operation(c, owner, owner, None, str(uuid4()), 'native-pending', 'codex_restart')
    response = await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4())})
    assert response.status_code == 409 and response.json()['error']['code'] == 'RUNTIME_BUSY'
    await db.query("UPDATE operations SET status='succeeded' WHERE id=$1", [pending['id']])
    before = len(calls)
    for action in ('diagnostics', 'diagnostics_ack', 'migrate_native'):
        response = await client.post(base+'/'+action, headers=headers, json={})
        assert response.status_code == 404
    assert len(calls) == before


def test_native_list_cursors_merge_archive_pin_and_deletion_and_reject_cycles(native):
    _, manager, _, _ = native
    identities = []
    for _ in range(4):
        alias = str(uuid4())
        identities.append((alias, manager.handle({'action': 'create', 'sessionId': alias})['id']))
    manager.handle({'action': 'pin', 'sessionId': identities[1][1], 'pinned': True})
    manager.handle({'action': 'delete', 'sessionId': identities[2][1]})
    manager.handle({'action': 'archive', 'sessionId': identities[3][1]})
    original = manager.connect
    seen = []
    class Paginated(original):
        def call(self, method, params):
            if method != 'thread/list':
                return super().call(method, params)
            seen.append((params['archived'], params['cursor']))
            ids = [identities[3][1]] if params['archived'] else [pair[1] for pair in identities[:3]]
            offset = int(params['cursor'] or 0)
            items = [super(Paginated, self).call('thread/read', {'threadId': ids[offset]})['thread']]
            return {'data': items, 'nextCursor': str(offset+1) if offset+1 < len(ids) else None}
    manager.connect = Paginated
    listing = manager.handle({'action': 'list', 'offset': 0})
    assert listing['ok'] and [s['id'] for s in listing['sessions']] == [identities[1][1], identities[0][1]]
    assert (False, '2') in seen and (True, None) in seen
    archived = manager.handle({'action': 'list', 'offset': 0, 'archived': True})
    assert [s['id'] for s in archived['sessions']] == [identities[3][1]]
    class Cyclic(Paginated):
        def call(self, method, params):
            value = super().call(method, params)
            if method == 'thread/list': value['nextCursor'] = '1'
            return value
    manager.connect = Cyclic
    assert manager.handle({'action': 'list', 'offset': 0})['code'] == 'CODEX_PROTOCOL_INCOMPATIBLE'


@pytest.mark.parametrize('thread_status,turn_status,identity,expected', [
    ('notLoaded', 'completed', 'native-turn', 'completed'),
    ('idle', 'interrupted', 'native-turn', 'interrupted'),
    ('systemError', 'failed', 'native-turn', 'failed'),
    ('active', 'completed', 'native-turn', 'reconciliation_required'),
    ('idle', 'inProgress', 'native-turn', 'reconciliation_required'),
    ('idle', 'completed', 'other-turn', 'reconciliation_required'),
    ('wrong-cwd', 'completed', 'native-turn', 'reconciliation_required'),
    ('rpc-offline', 'completed', 'native-turn', 'reconciliation_required'),
])
def test_web_recovers_exact_native_turn_without_replaying(native, monkeypatch, thread_status, turn_status, identity, expected):
    import runpy
    module, manager, calls, _ = native
    monkeypatch.setitem(sys.modules, 'runtime_codex_chat', module)
    helper = runpy.run_path(str(ROOT/'codex/bin/hnm-chat'))
    sid, key = str(uuid4()), str(uuid4())
    session = manager.handle({'action': 'create', 'sessionId': sid})
    manager.write("INSERT INTO runs(id,session,hash,state,turn,stopping,error_code,created) VALUES(?,?,?,'reconciliation_required',?,1,'CODEX_INFERENCE_FAILED',?)",
                  (key, sid, 'fingerprint', 'native-turn', time.time()))
    class Probe(manager.connect):
        def call(self, method, params):
            if method == 'thread/read':
                if thread_status == 'rpc-offline':
                    raise TimeoutError()
                value = super().call(method, params)
                value['thread']['status'] = {'type': 'idle' if thread_status == 'wrong-cwd' else thread_status}
                if thread_status == 'wrong-cwd':
                    value['thread']['cwd'] += '/other'
                return value
            assert method == 'thread/turns/list' and params['itemsView'] == 'notLoaded'
            if not params['cursor']:
                return {'data': [{'id': 'newer', 'status': 'completed'}], 'nextCursor': 'older'}
            return {'data': [{'id': identity, 'status': turn_status, 'error': {'codexErrorInfo': 'usageLimitExceeded'}}]}
    helper['reconcile'](manager.db, {'action': 'poll', 'requestId': key}, Probe)
    result = manager.handle({'action': 'poll', 'requestId': key, 'cursor': 0})
    assert result['state'] == expected
    if expected == 'failed':
        assert result['error']['code'] == 'CODEX_USAGE_LIMIT'
    row = manager.row('SELECT stopping,error_code FROM runs WHERE id=?', (key,))
    assert bool(row['stopping']) == (expected == 'reconciliation_required')
    if expected in ('completed', 'interrupted'):
        assert row['error_code'] is None
    assert not [method for method, _ in calls if method in ('turn/start', 'turn/interrupt')]
    assert session['sessionId'] == result['sessionId']


def test_lost_completion_releases_next_send_without_restarting_or_replaying(native, monkeypatch):
    import runpy
    module, manager, calls, incoming = native
    monkeypatch.setitem(sys.modules, 'runtime_codex_chat', module)
    helper = runpy.run_path(str(ROOT/'codex/bin/hnm-chat'))
    class Disconnected(manager.connect):
        def receive(self, timeout):
            raise ConnectionError('stream lost')
        def call(self, method, params):
            if method == 'turn/interrupt':
                raise RuntimeError('turn already finished')
            if method == 'thread/turns/list':
                return {'data': [{'id': 'native-turn', 'status': 'completed'}]}
            return super().call(method, params)
    original = manager.connect
    manager.connect = Disconnected
    sid, key, request = send(manager)
    manager.worker.join(3)
    assert manager.latest_run(sid)['state'] == 'reconciliation_required'
    retry = dict(request, requestId=str(uuid4()), message='a new message')
    helper['reconcile'](manager.db, retry, Disconnected)
    assert manager.handle(request)['state'] == 'completed'
    assert len([m for m, _ in calls if m == 'turn/start']) == 1
    manager.connect = original
    assert manager.handle(retry)['ok']
    wait(lambda: manager.row('SELECT turn FROM runs WHERE id=?', (retry['requestId'],))['turn'])
    incoming.put({'method': 'turn/completed', 'params': {'threadId': 'native-thread', 'turn': {'status': 'completed'}}})
    manager.worker.join(3)
    assert manager.latest_run(sid)['state'] == 'completed'
    assert len([m for m, _ in calls if m == 'turn/start']) == 2
