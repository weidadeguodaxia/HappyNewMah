"""Hermes 0.21.0 bridge: durable web runs and serialized channel/web turns.

Installed alongside Hermes; upstream source and profile configuration are unchanged.
Only sanitized presentation events cross this bridge. Hermes owns the transcript.
"""
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from chat_contract import validate

TERMINAL = {'completed', 'failed', 'interrupted'}


class RunStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS runs(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, digest TEXT NOT NULL,
                state TEXT NOT NULL, native_id TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(
                run_id TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(run_id,seq));
        ''')
        # A restart never silently resends an accepted model/tool invocation.
        self.db.execute("UPDATE runs SET state='interrupted' WHERE state NOT IN ('completed','failed','interrupted')")
        self.db.commit()

    def get(self, key):
        row = self.db.execute('SELECT * FROM runs WHERE id=?', (key,)).fetchone()
        return dict(row) if row else None

    def submit(self, key, sid, text):
        digest = hashlib.sha256(json.dumps([sid, text], ensure_ascii=False).encode()).hexdigest()
        old = self.get(key)
        if old:
            if old['digest'] != digest:
                raise ChatError('CHAT_IDEMPOTENCY_CONFLICT')
            return False
        if self.db.execute("SELECT 1 FROM runs WHERE state NOT IN ('completed','failed','interrupted') LIMIT 1").fetchone():
            raise ChatError('CHAT_BUSY')
        self.db.execute("DELETE FROM events WHERE run_id IN (SELECT id FROM runs WHERE state IN ('completed','failed','interrupted') ORDER BY created DESC LIMIT -1 OFFSET 100)")
        self.db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)', (key, sid, digest, 'queued', None, time.time()))
        self.db.commit()
        return True

    def state(self, key, state, sid=None, native=None):
        self.db.execute('UPDATE runs SET state=?,session_id=COALESCE(?,session_id),native_id=COALESCE(?,native_id) WHERE id=?',
                        (state, sid, native, key))
        self.db.commit()

    def event(self, key, value):
        raw = json.dumps(value, ensure_ascii=False)
        size = self.db.execute('SELECT COALESCE(SUM(length(payload)),0) FROM events WHERE run_id=?', (key,)).fetchone()[0]
        if size + len(raw) > 4000000:
            raise ChatError('CHAT_OUTPUT_LIMIT')
        self.db.execute('INSERT INTO events SELECT ?,COALESCE(MAX(seq),0)+1,? FROM events WHERE run_id=?', (key, raw, key))
        self.db.commit()

    def poll(self, key, cursor):
        run = self.get(key)
        if not run:
            raise ChatError('CHAT_NOT_FOUND')
        rows = self.db.execute('SELECT seq,payload FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 40', (key, cursor))
        events, size = [], 0
        for row in rows:
            size += len(json.dumps(json.loads(row['payload']), ensure_ascii=True).encode())
            if events and size > 100000:
                break
            events.append({'seq': row['seq'], **json.loads(row['payload'])})
        position = events[-1]['seq'] if events else cursor
        more = bool(self.db.execute('SELECT 1 FROM events WHERE run_id=? AND seq>? LIMIT 1', (key, position)).fetchone())
        return {'ok': True, 'requestId': key, 'sessionId': run['session_id'], 'state': run['state'],
                'events': events, 'cursor': position, 'hasMore': more}


class ChatError(Exception):
    pass


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(c.get('text', '') for c in content if isinstance(c, dict) and c.get('type') in ('text', 'input_text', 'output_text'))
    return ''


def install():
    import aiohttp
    from aiohttp import web
    from gateway.platforms.api_server import APIServerAdapter, _require_auth
    from gateway.run import GatewayRunner
    from gateway.run_inbound import GatewayInboundMixin

    lock = asyncio.Lock()
    runners, jobs, stopping = [], {}, set()
    store = None
    original_init = GatewayRunner.__init__
    def runner_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        runners.append(self)
    GatewayRunner.__init__ = runner_init

    inbound = GatewayInboundMixin._handle_message
    async def channel_turn(self, event):
        async with lock:
            return await inbound(self, event)
    GatewayInboundMixin._handle_message = channel_turn

    def get_store():
        nonlocal store
        if store is None:
            path = Path(os.environ['HERMES_HOME']) / '.hm-web-chat.sqlite3'
            if path.is_symlink():
                raise ChatError('CHAT_UNAVAILABLE')
            store = RunStore(path)
            os.chmod(path, 0o600)
        return store

    def client():
        port = int(os.environ['API_SERVER_PORT'])
        if not 19000 <= port <= 19004:
            raise ChatError('CHAT_UNAVAILABLE')
        return aiohttp.ClientSession(base_url=f'http://127.0.0.1:{port}',
            headers={'Authorization': 'Bearer ' + os.environ['API_SERVER_KEY']},
            timeout=aiohttp.ClientTimeout(total=600, sock_read=90), trust_env=False, read_bufsize=1048576)

    async def native(http, method, path, body=None):
        async with http.request(method, path, json=body) as response:
            if response.status >= 400:
                if response.status == 404: raise ChatError('CHAT_NOT_FOUND')
                raise ChatError('CHAT_NATIVE_REJECTED')
            return await response.json()

    def interrupt(adapter, native_id):
        from gateway.platforms.api_server import request_hard_interrupt, _reap_disconnected_agent_processes
        agent = adapter._active_run_agents.get(native_id)
        if agent is not None:
            request_hard_interrupt(agent, 'Stop requested by web user')
            _reap_disconnected_agent_processes(agent, source='api_server_run_stop')

    async def stop_when_ready(adapter, key):
        while key in stopping:
            run = get_store().get(key)
            if not run or run['state'] in TERMINAL:
                return
            if run['native_id']:
                with suppress(Exception):
                    interrupt(adapter, run['native_id'])
            await asyncio.sleep(.15)

    async def execute(adapter, key, sid, message):
        runs = get_store()
        entries = []
        await lock.acquire()
        try:
            if key in stopping:
                runs.state(key, 'interrupted')
                return
            db = await adapter._ensure_session_db_async()
            resolved = await asyncio.to_thread(db.resolve_resume_session_id, sid)
            entries = [(runner, entry) for runner in runners for entry in runner.session_store.list_sessions()
                       if entry.session_id in (sid, resolved)]
            runs.state(key, 'running', sid=resolved)
            async with client() as http:
                async with http.post(f'/api/sessions/{resolved}/chat/stream', json={'message': message}) as response:
                    if response.status != 200:
                        raise ChatError('CHAT_NATIVE_REJECTED')
                    name, data = '', []
                    async for raw in response.content:
                        if len(raw) > 2000000:
                            raise ChatError('CHAT_OUTPUT_LIMIT')
                        line = raw.decode().rstrip('\r\n')
                        if line.startswith('event:'): name = line[6:].strip()
                        elif line.startswith('data:'): data.append(line[5:].strip())
                        elif not line and data:
                            value = json.loads('\n'.join(data)); data = []
                            native_id = value.get('run_id')
                            if native_id and runs.get(key)['state'] not in TERMINAL:
                                runs.state(key, 'stopping' if key in stopping else 'running', native=native_id)
                            if key in stopping and native_id:
                                interrupt(adapter, native_id)
                            if name == 'assistant.delta':
                                delta = value.get('delta', '')
                                if isinstance(delta, str):
                                    for start in range(0, len(delta), 6000):
                                        runs.event(key, {'type': 'delta', 'text': delta[start:start+6000]})
                            elif name in ('tool.started', 'tool.completed', 'tool.failed'):
                                tool = str(value.get('tool_name') or '工具')[:80]
                                runs.event(key, {'type': 'tool', 'name': tool, 'state': name.split('.')[1]})
                            elif name == 'assistant.completed':
                                final = text_content(value.get('content'))
                                # The completed content is authoritative (some providers do not emit deltas).
                                for start in range(0, len(final), 6000):
                                    runs.event(key, {'type': 'final', 'text': final[start:start+6000], 'start': start == 0})
                                resolved = value.get('session_id') or resolved
                            elif name == 'run.completed':
                                runs.state(key, 'interrupted' if key in stopping else 'completed', sid=value.get('session_id') or resolved)
                            elif name == 'error':
                                raise ChatError('CHAT_INFERENCE_FAILED')
                    if runs.get(key)['state'] not in TERMINAL:
                        raise ChatError('CHAT_STREAM_INCOMPLETE')
            # Both entrances reload the same native transcript after a web write.
            for runner, entry in entries:
                runner._evict_cached_agent(entry.session_key)
                tip = runs.get(key)['session_id']
                if tip != entry.session_id:
                    runner.session_store.switch_session(entry.session_key, tip)
        except Exception:
            runs.state(key, 'interrupted' if key in stopping else 'failed')
            with suppress(Exception):
                runs.event(key, {'type': 'error', 'code': 'CHAT_INFERENCE_FAILED'})
        finally:
            # Closing native SSE interrupts the executor asynchronously. Keep the
            # shared turn lock until it drains, including timeouts and cancellation.
            while adapter._inflight_agent_runs:
                await asyncio.sleep(.2)
            for runner, entry in entries:
                runner._evict_cached_agent(entry.session_key)
            lock.release()
            stopping.discard(key)
            jobs.pop(key, None)

    @_require_auth
    async def handle(adapter, request):
        try:
            data = validate(await request.json())
            runs = get_store()
            action = data['action']
            if action in ('poll', 'stop'):
                run = runs.get(data['requestId'])
                if not run: raise ChatError('CHAT_NOT_FOUND')
                if action == 'stop' and run['state'] not in TERMINAL:
                    stopping.add(run['id'])
                    runs.state(run['id'], 'stopping')
                    adapter._track_background_task(asyncio.create_task(stop_when_ready(adapter, run['id'])))
                    return web.json_response({'ok': True, 'state': 'stopping'})
                return web.json_response(runs.poll(data['requestId'], data.get('cursor', 0)))
            async with client() as http:
                if action == 'list':
                    value = await native(http, 'GET', f"/api/sessions?limit=30&offset={data['offset']}")
                    sessions = [{'id': s['id'], 'title': str(s.get('title') or s.get('preview') or '未命名会话')[:80],
                                 'source': str(s.get('source') or 'web')[:40], 'messageCount': s.get('message_count', 0)}
                                for s in value.get('data', [])]
                    active = runs.db.execute("SELECT id,session_id,state FROM runs WHERE state NOT IN ('completed','failed','interrupted') ORDER BY created DESC LIMIT 1").fetchone()
                    result = {'ok': True, 'sessions': sessions, 'hasMore': value.get('has_more') is True,
                              'activeRun': {'requestId': active['id'], 'sessionId': active['session_id'], 'state': active['state']} if active else None}
                elif action == 'create':
                    sid = data['sessionId']
                    try:
                        await native(http, 'GET', f'/api/sessions/{sid}')
                    except ChatError as error:
                        if str(error) != 'CHAT_NOT_FOUND': raise
                        await native(http, 'POST', '/api/sessions', {'session_id': sid, 'source': 'web'})
                    result = {'ok': True, 'sessionId': sid}
                elif action == 'messages':
                    value = await native(http, 'GET', f"/api/sessions/{data['sessionId']}/messages?limit=30&offset={data['offset']}&order=latest")
                    rows = value.get('data', [])
                    messages, size, consumed = [], 0, 0
                    for i, m in enumerate(reversed(rows)):
                        text = text_content(m.get('content'))
                        if m.get('role') in ('user', 'assistant') and text:
                            shortened = text[:18000]
                            if len(text) > 18000:
                                shortened += '\n［消息较长，此处显示前 18000 个字符］'
                            item = {'id': str(m.get('id', i)), 'role': m['role'], 'text': shortened}
                            item_size = len(json.dumps(item, ensure_ascii=True).encode())
                            if messages and size + item_size > 170000:
                                break
                            size += item_size
                            messages.insert(0, item)
                        consumed += 1
                    result = {'ok': True, 'sessionId': value['session_id'], 'messages': messages,
                              'nextOffset': data['offset'] + consumed, 'hasMore': consumed < len(rows) or len(rows) == 30}
                else:
                    sid = data['sessionId']
                    await native(http, 'GET', f'/api/sessions/{sid}')
                    if runs.submit(data['requestId'], sid, data['message']):
                        task = asyncio.create_task(execute(adapter, data['requestId'], sid, data['message']))
                        jobs[data['requestId']] = task
                        adapter._track_background_task(task)
                    result = runs.poll(data['requestId'], 0)
            return web.json_response(result)
        except (ValueError, TypeError, KeyError):
            return web.json_response({'ok': False, 'code': 'CHAT_INVALID_REQUEST'})
        except ChatError as error:
            return web.json_response({'ok': False, 'code': str(error)})
        except Exception:
            return web.json_response({'ok': False, 'code': 'CHAT_UNAVAILABLE'})

    routes = APIServerAdapter._http_route_table
    def route_table(self):
        async def handler(request):
            return await handle(self, request)
        return [*routes(self), ('POST', '/api/hm-chat', handler)]
    APIServerAdapter._http_route_table = route_table
