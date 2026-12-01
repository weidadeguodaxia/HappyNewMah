"""Real authorization/transaction boundaries with a deterministic native transport."""
from pathlib import Path
import importlib.util
import sys
from uuid import uuid4

import pytest
from backend.runtime_client import RuntimeClient, RuntimeError
from deployment.chat.contract import validate

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('chat_contract', ROOT/'deployment/chat/contract.py')
contract = importlib.util.module_from_spec(spec); spec.loader.exec_module(contract)
sys.modules['chat_contract'] = contract
spec = importlib.util.spec_from_file_location('gateway_web_chat_test', ROOT/'deployment/chat/gateway_web_chat.py')
bridge = importlib.util.module_from_spec(spec); spec.loader.exec_module(bridge)


def test_run_deduplication_conflicts_and_restart_do_not_resend(tmp_path):
    store = bridge.RunStore(tmp_path/'runs.sqlite')
    key, other = str(uuid4()), str(uuid4())
    assert store.submit(key, 'session1', 'hello') is True
    assert store.submit(key, 'session1', 'hello') is False
    with pytest.raises(bridge.ChatError, match='CONFLICT'):
        store.submit(key, 'session1', 'changed')
    with pytest.raises(bridge.ChatError, match='BUSY'):
        store.submit(other, 'session2', 'hello')
    store.event(key, {'type': 'delta', 'text': 'hi'})
    assert store.poll(key, 0)['events'][0]['text'] == 'hi'
    assert not store.poll(key, 1)['events']
    store.db.close()
    recovered = bridge.RunStore(tmp_path/'runs.sqlite')
    assert recovered.poll(key, 0)['state'] == 'interrupted'
    assert recovered.submit(key, 'session1', 'hello') is False
    assert recovered.submit(other, 'session2', 'hello') is True


@pytest.mark.parametrize('value', [
    {'action': 'messages', 'sessionId': '../other', 'offset': 0},
    {'action': 'list', 'offset': -1}, {'action': 'list', 'offset': True},
    {'action': 'send', 'sessionId': 's', 'requestId': str(uuid4()), 'message': ' '},
    {'action': 'list', 'offset': 0, 'url': 'http://other'},
    {'action': 'create', 'sessionId': 'other'},
])
def test_contract_rejects_path_url_and_unbounded_input(value):
    with pytest.raises(ValueError): validate(value)


async def test_runtime_client_rejects_unmanaged_target_before_io():
    with pytest.raises(RuntimeError):
        await RuntimeClient('/does-not-exist').call({'op': 'web_chat', 'user_id': str(uuid4()),
            'profile': '../other', 'chat': {'action': 'list', 'offset': 0}})


class Native:
    def __init__(self):
        self.calls = []
        self.before_return = None

    async def call(self, payload):
        self.calls.append(payload)
        chat = payload['chat']
        if self.before_return: await self.before_return()
        if chat['action'] == 'list':
            result = {'ok': True, 'sessions': [], 'hasMore': False, 'activeRun': None}
        elif chat['action'] == 'poll':
            result = {'ok': True, 'sessionId': 'native-session', 'requestId': chat['requestId'],
                      'state': 'completed', 'cursor': 1, 'hasMore': False,
                      'events': [{'seq': 1, 'type': 'final', 'text': 'real transport result', 'start': True}]}
        else:
            result = {'ok': True, 'sessionId': chat.get('sessionId'), 'requestId': chat.get('requestId'),
                      'state': 'queued', 'events': [], 'cursor': 0, 'hasMore': False}
        return {'ok': True, 'user_id': payload['user_id'], 'profile': payload['profile'], 'chat': result}


async def setup(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    owner = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'online_owner','Owner',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'online_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    profiles = []
    for user in (owner, other):
        await db.query('INSERT INTO user_runtimes(owner_id) VALUES($1)', [user['id']])
        name = 'p-'+uuid4().hex
        profiles.append(await db.one("INSERT INTO profiles(owner_id,runtime_owner_id,display_name,status,native_name,workspace,memory_mode,memory_version) VALUES($1,$1,'Chat','running',$2,$3,'independent',1) RETURNING *", [user['id'], name, '/runtime/workspaces/'+name]))
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'online_owner', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    native = Native(); app.state.worker.runtime = native
    return db, client, owner, profiles, headers, native


async def test_real_chat_routes_enforce_ownership_csrf_and_permissions(app_client):
    db, client, owner, profiles, headers, native = await setup(app_client)
    base = f"/api/profiles/{profiles[0]['id']}/chat"
    assert (await client.get(base+'/sessions')).status_code == 200
    assert native.calls[-1]['user_id'] == str(owner['id'])
    assert (await client.get(f"/api/profiles/{profiles[1]['id']}/chat/sessions")).status_code == 404
    count = len(native.calls)
    assert (await client.post(base+'/sessions', json={'sessionId': str(uuid4())})).status_code == 403
    assert len(native.calls) == count
    assert (await client.post(base+'/sessions', headers=headers, json={'sessionId': str(uuid4()), 'url': 'http://bad'})).status_code == 400
    assert (await client.get(base+'/sessions?offset=-1')).status_code == 400
    payload = {'requestId': str(uuid4()), 'message': 'Hello'}
    assert (await client.post(base+'/sessions/native-session/runs', headers=headers, json=payload)).status_code == 200
    assert native.calls[-1]['chat']['sessionId'] == 'native-session'
    stream = await client.get(base+f"/runs/{payload['requestId']}/events")
    assert stream.status_code == 200 and 'event: update' in stream.text and 'real transport result' in stream.text
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{invokeModel}','false') WHERE id=$1", [owner['group_id']])
    count = len(native.calls)
    assert (await client.post(base+'/sessions/native-session/runs', headers=headers, json=payload)).status_code == 403
    assert len(native.calls) == count
    assert (await client.post(base+f"/runs/{payload['requestId']}/stop", headers=headers, json={})).status_code == 200
    await db.query("UPDATE profiles SET status='stopped' WHERE id=$1", [profiles[0]['id']])
    assert (await client.get(base+'/sessions')).status_code == 409


async def test_authorization_rechecked_after_native_io_without_holding_transaction(app_client):
    db, client, owner, profiles, headers, native = await setup(app_client)
    async def revoke():
        await db.query("UPDATE users SET status='disabled',authorization_version=authorization_version+1 WHERE id=$1", [owner['id']])
    native.before_return = revoke
    response = await client.get(f"/api/profiles/{profiles[0]['id']}/chat/sessions")
    assert response.status_code in (401, 403)
    assert 'sessions' not in response.json()

async def test_web_and_channel_turns_share_lock_and_invalidate_channel_cache(monkeypatch, tmp_path):
    """Exercise installed bridge hooks with controlled channel and HTTP lifecycles."""
    import asyncio
    import types
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('API_SERVER_PORT', '19000')
    monkeypatch.setenv('API_SERVER_KEY', 'isolated-key')
    trace, tasks = [], []
    channel_entered, channel_release, web_entered, web_release = (asyncio.Event() for _ in range(4))
    entry = types.SimpleNamespace(session_key='feishu-thread', session_id='shared-session')
    class Runner:
        def __init__(self):
            self.session_store = types.SimpleNamespace(list_sessions=lambda: [entry])
        def _evict_cached_agent(self, key): trace.append('evict:'+key)
    class Inbound:
        async def _handle_message(self, event):
            trace.append('channel:'+event)
            if event == 'first':
                channel_entered.set(); await channel_release.wait()
            return event
    class DB:
        def resolve_resume_session_id(self, sid): return sid
    class Adapter:
        _inflight_agent_runs = 0
        _active_run_agents = {}
        async def _ensure_session_db_async(self): return DB()
        def _track_background_task(self, task): tasks.append(task)
        def _http_route_table(self): return []
    class Response:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def json(self): return {'session': {'id': 'shared-session'}}
        @property
        def content(self):
            async def stream():
                trace.append('web'); web_entered.set(); await web_release.wait()
                for name, value in [('assistant.delta', {'delta':'reply'}), ('run.completed', {'session_id':'shared-session'})]:
                    yield ('event: '+name+'\n').encode()
                    yield ('data: '+__import__('json').dumps(value)+'\n').encode()
                    yield b'\n'
            return stream()
    class Client(Response):
        def __init__(self, *args, **kwargs): pass
        def request(self, *args, **kwargs): return Response()
        def post(self, *args, **kwargs): return Response()
    class Request:
        async def json(self): return {'action':'send','sessionId':'shared-session','requestId':str(uuid4()),'message':'continue'}
    modules = {
        'aiohttp': types.SimpleNamespace(ClientSession=Client,ClientTimeout=lambda **kwargs:None,web=types.SimpleNamespace(json_response=lambda value:value)),
        'gateway': types.ModuleType('gateway'), 'gateway.run': types.SimpleNamespace(GatewayRunner=Runner),
        'gateway.run_inbound':types.SimpleNamespace(GatewayInboundMixin=Inbound),
        'gateway.platforms':types.ModuleType('gateway.platforms'),
        'gateway.platforms.api_server':types.SimpleNamespace(APIServerAdapter=Adapter,_require_auth=lambda fn:fn),
    }
    for key, module in modules.items(): monkeypatch.setitem(sys.modules,key,module)
    bridge.install()
    Runner(); inbound = Inbound(); adapter = Adapter()
    first=asyncio.create_task(inbound._handle_message('first'))
    await channel_entered.wait()
    result=await adapter._http_route_table()[0][2](Request())
    assert result['ok'] and result['state']=='queued'
    await asyncio.sleep(.01)
    assert trace==['channel:first']
    channel_release.set(); await first; await web_entered.wait()
    second=asyncio.create_task(inbound._handle_message('second'))
    await asyncio.sleep(.01)
    assert 'channel:second' not in trace
    web_release.set(); await asyncio.gather(*tasks); await second
    assert trace.index('web') < trace.index('evict:feishu-thread') < trace.index('channel:second')

async def test_admin_can_read_other_owners_chat_with_audit(app_client):
    db, client, owner, profiles, headers, native = await setup(app_client)
    _, _, _, password = app_client
    origin={'Origin':'http://127.0.0.1:4174'}
    assert (await client.post('/api/login',headers=origin,json={'username':'test_admin','password':password})).status_code==200
    base=f"/api/profiles/{profiles[0]['id']}/chat"
    assert (await client.get(base+'/sessions')).status_code==200
    async def messages(payload):
        return {'ok':True,'user_id':str(owner['id']),'profile':profiles[0]['native_name'],
                'chat':{'ok':True,'sessionId':'native-session','messages':[],'nextOffset':0,'hasMore':False}}
    app_client[0].state.worker.runtime.call=messages
    assert (await client.get(base+'/sessions/native-session/messages')).status_code==200
    rows=await db.query("SELECT action FROM audit_events WHERE action LIKE 'chat.%read' ORDER BY action")
    assert [row['action'] for row in rows]==['chat.messages.read','chat.sessions.read']

async def test_large_unicode_message_survives_browser_json_limit(app_client):
    import json
    db, client, owner, profiles, headers, native = await setup(app_client)
    message='😀'*8000
    payload={'requestId':str(uuid4()),'message':message}
    response=await client.post(f"/api/profiles/{profiles[0]['id']}/chat/sessions/native-session/runs",
        headers={**headers,'Content-Type':'application/json'}, content=json.dumps(payload,ensure_ascii=False).encode())
    assert response.status_code==200,response.text
    assert native.calls[-1]['chat']['message']==message


def test_unicode_event_replay_is_bounded_after_wire_escaping(tmp_path):
    import json
    store=bridge.RunStore(tmp_path/'unicode.sqlite')
    key=str(uuid4());store.submit(key,'s','hello')
    for _ in range(5):store.event(key,{'type':'delta','text':'😀'*6000})
    value=store.poll(key,0)
    assert len(json.dumps(value,ensure_ascii=True).encode())<120000
    assert value['hasMore'] and value['cursor']==1
