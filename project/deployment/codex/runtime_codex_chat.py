"""Native threads with a small Web metadata and delivery journal.

One Web turn per user workspace. Lost RPC responses never cause automatic replay.
Normalized display events include bounded model-provided reasoning summaries; raw reasoning and tool output are not retained.
"""
import base64
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4, uuid5, NAMESPACE_URL

from codex_chat_contract import validate, project_path
from runtime_protocol import Observer
from model_errors import SAFE_ERRORS

TERMINAL = ('completed', 'failed', 'interrupted')
WORKSPACE = '/runtime/workspaces/codex'
CODEX_HOME = Path('/runtime/home/.codex')

# The upstream's native image tool currently inherits the parent turn's
# reasoning setting. This local helper makes a separate Responses call without
# that setting and returns a project file; the parent turn is never replayed.
IMAGE_INSTRUCTIONS = '''For any image generation requested as part of this task, use the shell tool to run:
python3 /etc/codex/bin/hnm-imagegen --prompt <description> --output <relative-png-path>
Use normal shell quoting for the description and path, and create the parent directory first. This command invokes the native image_generation tool in a separate compatible request and writes a PNG to the current project without overwriting an existing file. The image_generation tool attached to the main request is currently incompatible with that request's reasoning setting; do not call it directly. Keep working with the returned file. If the command fails, report the failure and continue all independent work; do not pretend an image exists or automatically retry the command. This compatibility instruction does not apply to viewing existing images. The selected reasoning level remains in effect for the main task.'''

# Persist only classified public explanations, never raw vendor errors, URLs,
# credentials, tool output or internal reasoning.
FAILURES = {
    'CODEX_UPSTREAM_RETRIES_EXHAUSTED': '模型上游请求失败，已间隔 5 秒重试 5 次，请稍后继续。',
    'CODEX_IMAGE_COMPLEXITY_UNSUPPORTED': '生图模型不支持本次思考等级，请核对上游生图配置后继续。',
    'CODEX_CONTEXT_LIMIT': '会话超过模型上下文限制，请新建会话并补充必要信息。',
    'CODEX_USAGE_LIMIT': '模型额度或调用频率受限，请核对厂商额度或稍后继续。',
    'CODEX_UPSTREAM_UNAVAILABLE': '模型连接中断或暂不可用，请核对历史和已执行操作后继续。',
    'CODEX_MODEL_REQUIRED': '尚未应用可用模型，请到 Codex 运行环境检查模型配置。',
    'CODEX_INFERENCE_FAILED': '助手执行失败，请核对模型配置、历史和已执行操作后继续。',
    **SAFE_ERRORS,
}


def failure_code(error):
    if isinstance(error, dict):
        message = str(error.get('message', ''))[:16000]
        info = error.get('codexErrorInfo', error.get('codex_error_info'))
        if isinstance(info, dict):
            info = next(iter(info), '')
    else:
        message, info = str(error)[:16000], None
    if 'CODEX_UPSTREAM_RETRIES_EXHAUSTED' in message:
        return 'CODEX_UPSTREAM_RETRIES_EXHAUSTED'
    for code in SAFE_ERRORS:
        if re.search(r'(?<![\w-])' + re.escape(code) + r'(?![\w-])', message):
            return code
    if 'Complexity ' in message and 'not supported for this image model' in message:
        return 'CODEX_IMAGE_COMPLEXITY_UNSUPPORTED'
    if info == 'contextWindowExceeded':
        return 'CODEX_CONTEXT_LIMIT'
    if info == 'usageLimitExceeded':
        return 'CODEX_USAGE_LIMIT'
    if info in ('httpConnectionFailed', 'responseStreamConnectionFailed', 'responseStreamDisconnected', 'serverOverloaded') or isinstance(error, (OSError, TimeoutError)):
        return 'CODEX_UPSTREAM_UNAVAILABLE'
    return message if message in FAILURES else 'CODEX_INFERENCE_FAILED'


def workspace_path(project, managed=False):
    root = Path(WORKSPACE).parent if managed else Path(WORKSPACE)
    return str(root/project)


def workspace(project, managed=False):
    if not project:
        parts = []  # Existing sessions keep their original workspace.
    else:
        parts = project_path(project).split('/')
    descriptor = None
    try:
        descriptor = os.open(str(Path(WORKSPACE).parent) if managed else WORKSPACE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for part in parts:
            try:
                os.mkdir(part, mode=0o700, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return workspace_path(project, managed)
    except OSError:
        raise ChatError('CODEX_PROJECT_UNAVAILABLE')
    finally:
        if descriptor is not None:
            os.close(descriptor)


class ChatError(Exception):
    pass


class RPC:
    def __init__(self, event=None, observer=None):
        from websockets.sync.client import unix_connect
        self.ws = unix_connect('/tmp/hm-codex-app.sock', open_timeout=3, close_timeout=2, max_size=33554432)
        self.handler, self.serial, self.observer = event, 0, observer
        self.ready, self.unsupported_interactions = False, 0
        try:
            if self.observer:
                self.observer.refresh_version()
            self.call('initialize', {'clientInfo': {'name': 'happynewmah_web', 'version': '1.0'}})
            self.send({'method': 'initialized'})
            self.ready = True
        except Exception:
            self.ws.close()
            raise

    def send(self, value):
        self.ws.send(json.dumps(value, ensure_ascii=False, allow_nan=False))

    def decode(self, frame):
        try:
            value = json.loads(frame)
        except (ValueError, TypeError):
            if self.observer:
                self.observer.notification(None)
            raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE') from None
        if not isinstance(value, dict):
            if self.observer:
                self.observer.notification(value)
            raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
        return value

    def event(self, value):
        compatible = self.observer.notification(value) if self.observer else True
        request = 'id' in value and value.get('method')
        if request and (not compatible or not self.ready or self.handler is None):
            # Read-only/initializing connections cannot leave an interactive
            # server request unanswered, nor route it to a half-built worker.
            self.send({'id': value['id'], 'error': {'code': -32601,
                       'message': 'Web client does not support this interactive request. Ask the user in a regular message.'}})
            self.unsupported_interactions += 1
            return
        if not compatible:
            raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
        if self.handler:
            self.handler(value)

    def receive(self, timeout):
        self.event(self.decode(self.ws.recv(timeout=timeout)))

    def call(self, method, params):
        self.serial += 1
        identity = 'hm-' + str(self.serial)
        self.send({'id': identity, 'method': method, 'params': params})
        end = time.monotonic() + 15
        while True:
            value = self.decode(self.ws.recv(timeout=max(.01, end - time.monotonic())))
            if value.get('id') == identity and 'method' not in value:
                if 'error' in value:
                    if not isinstance(value['error'], dict) or type(value['error'].get('code')) is not int or not isinstance(value['error'].get('message'), str):
                        if self.observer:
                            self.observer.response(method, None)
                        raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
                    if self.observer and isinstance(value['error'], dict) and value['error'].get('code') in (-32601, -32602):
                        self.observer.response(method, None)
                    raise ChatError('CODEX_RPC_REJECTED')
                if self.observer and not self.observer.response(method, value.get('result')):
                    raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
                return value['result']
            self.event(value)
            if time.monotonic() >= end:
                raise TimeoutError()

    def close(self):
        self.ws.close()


def visible(item):
    kind = item.get('type')
    if kind == 'userMessage':
        text = '\n'.join(c.get('text', '') for c in item.get('content', []) if c.get('type') == 'text')
        role = 'user'
    elif kind == 'agentMessage':
        text, role = item.get('text', ''), 'assistant'
    else:
        return None
    return {'id': item['id'], 'role': role, 'text': text}


class Manager:
    def __init__(self, root=Path('/runtime/codex'), connect=RPC, model=None, observer=None):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(root/'web-chat.sqlite3', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,native TEXT,title TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,path TEXT NOT NULL,managed INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL,UNIQUE(path,managed));
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,session TEXT NOT NULL,hash TEXT NOT NULL,state TEXT NOT NULL,turn TEXT,stopping INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(run TEXT NOT NULL,seq INTEGER NOT NULL,data TEXT NOT NULL,PRIMARY KEY(run,seq));
            CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        ''')
        if 'project' not in {r[1] for r in self.db.execute('PRAGMA table_info(sessions)')}:
            self.db.execute("ALTER TABLE sessions ADD COLUMN project TEXT NOT NULL DEFAULT ''")
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(sessions)')}
        if 'project_id' not in columns:
            self.db.execute('ALTER TABLE sessions ADD COLUMN project_id TEXT')
        if 'managed' not in columns:
            self.db.execute('ALTER TABLE sessions ADD COLUMN managed INTEGER NOT NULL DEFAULT 0')
        if 'status' not in columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        if 'pinned' not in columns:
            self.db.execute('ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0')
        if 'title_custom' not in columns:
            self.db.execute('ALTER TABLE sessions ADD COLUMN title_custom INTEGER NOT NULL DEFAULT 0')
        if 'native_synced' not in columns:
            self.db.execute('ALTER TABLE sessions ADD COLUMN native_synced INTEGER NOT NULL DEFAULT 0')
        if 'creation_state' not in columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN creation_state TEXT NOT NULL DEFAULT 'ready'")
        if 'error_code' not in {r[1] for r in self.db.execute('PRAGMA table_info(runs)')}:
            self.db.execute('ALTER TABLE runs ADD COLUMN error_code TEXT')
        self.db.execute('CREATE INDEX IF NOT EXISTS runs_session_created ON runs(session,created DESC)')
        self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS sessions_native ON sessions(native) WHERE native IS NOT NULL')
        self.db.execute("INSERT OR REPLACE INTO schema_meta VALUES('native_chat_version','1')")
        # Register legacy named directories without moving files or changing cwd.
        for row in self.db.execute("SELECT DISTINCT project FROM sessions WHERE project!='' AND managed=0 AND project_id IS NULL").fetchall():
            path = row['project']
            identity = str(uuid5(NAMESPACE_URL, 'happynewmah:legacy-project:' + path))
            self.db.execute('INSERT OR IGNORE INTO projects(id,name,path,created) VALUES(?,?,?,?)', (identity, path, path, time.time()))
            self.db.execute('UPDATE sessions SET project_id=? WHERE project=? AND managed=0', (identity, path))
        self.db.execute("UPDATE runs SET state='reconciliation_required' WHERE state NOT IN ('completed','failed','interrupted')")
        self.db.commit()
        self.connect = connect
        self.observer = observer if observer is not None else Observer(root)
        if model is None:
            from runtime_codex_model import read
            model = read
        self.model = model
        self.worker = None
        self.workers = {}
        self.pending = {}
        self.closing = False
        self.needs_reconciliation = True

    def row(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def write(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args)

    def open_rpc(self, event=None):
        return self.connect(event, observer=self.observer)

    def session(self, identity):
        # Original Web UUIDs remain aliases. New callers use the native ID.
        return self.row('SELECT * FROM sessions WHERE id=? OR native=? ORDER BY (id=?) DESC LIMIT 1',
                        (identity, identity, identity))

    @staticmethod
    def canonical(row):
        return row['native'] or row['id']

    def settings(self, session):
        selected = self.model()
        if not selected:
            raise ChatError('CODEX_MODEL_REQUIRED')
        return {'cwd': workspace(session['project'], session['managed']), 'model': selected['model'],
                'modelProvider': 'happynewmah', 'approvalPolicy': 'on-request',
                'developerInstructions': IMAGE_INSTRUCTIONS, 'sandbox': 'danger-full-access',
                'config': {'web_search': 'disabled'}}

    def read_thread(self, session, rpc):
        thread = rpc.call('thread/read', {'threadId': session['native'], 'includeTurns': False})['thread']
        if thread.get('id') != session['native'] or thread.get('cwd') != workspace_path(session['project'], session['managed']):
            raise ChatError('CODEX_THREAD_BINDING_CHANGED')
        return thread

    @staticmethod
    def archived_thread(thread):
        # Empty threads are deliberately absent from thread/list in supported
        # versions. Their persisted native rollout path supplies archive state.
        value = thread.get('path')
        if not isinstance(value, str):
            raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
        path = Path(value)
        if path.is_relative_to(CODEX_HOME/'archived_sessions'):
            return True
        if path.is_relative_to(CODEX_HOME/'sessions'):
            return False
        raise ChatError('CODEX_THREAD_BINDING_CHANGED')

    def sync_legacy(self, session, rpc):
        if session['native_synced'] or not session['native'] or session['status'] == 'deleted':
            return
        thread = self.read_thread(session, rpc)
        if thread.get('name') != session['title']:
            rpc.call('thread/name/set', {'threadId': session['native'], 'name': session['title']})
        archived = self.archived_thread(thread)
        if (session['status'] == 'archived') != archived:
            rpc.call('thread/archive' if session['status'] == 'archived' else 'thread/unarchive',
                     {'threadId': session['native']})
        self.write("UPDATE sessions SET native_synced=1,creation_state='ready' WHERE id=?", (session['id'],))

    def ensure_native(self, session):
        if session['native']:
            if not session['native_synced']:
                rpc = self.open_rpc()
                try:
                    self.sync_legacy(session, rpc)
                finally:
                    rpc.close()
            return self.session(session['id'])
        if session['creation_state'] != 'ready':
            # A lost thread/start reply must not silently create another thread.
            raise ChatError('CODEX_CHAT_CREATION_UNCONFIRMED')
        settings = self.settings(session)
        rpc, attempted = None, False
        try:
            rpc = self.open_rpc()
            self.write("UPDATE sessions SET creation_state='creating' WHERE id=?", (session['id'],))
            attempted = True
            value = rpc.call('thread/start', settings)['thread']
            native = value.get('id')
            from codex_chat_contract import UUID
            if not isinstance(native, str) or not UUID.fullmatch(native):
                raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
            self.write('UPDATE sessions SET native=? WHERE id=?', (native, session['id']))
            session = self.session(session['id'])
            rpc.call('thread/name/set', {'threadId': native, 'name': session['title']})
            if session['status'] == 'archived':
                rpc.call('thread/archive', {'threadId': native})
            self.write("UPDATE sessions SET native_synced=1,creation_state='ready' WHERE id=?", (session['id'],))
            return self.session(session['id'])
        except Exception:
            if attempted:
                self.write("UPDATE sessions SET creation_state='unconfirmed' WHERE id=? AND native IS NULL", (session['id'],))
            raise
        finally:
            if rpc:
                rpc.close()

    def native_sessions(self):
        """Read native lists; retain only project/preferences/deletion overlays.

        Existing empty Web drafts have no thread. Empty native threads are read
        individually because App Server omits them from thread/list, including
        after a process restart. Never fabricate a missing native conversation.
        """
        with self.lock:
            rows = self.db.execute("SELECT * FROM sessions WHERE status!='deleted'").fetchall()
        if not any(row['native'] for row in rows):
            return [self.session_view(row) for row in rows]
        if any(row['native'] and not row['native_synced'] for row in rows):
            raise ChatError('CODEX_CHAT_MIGRATION_REQUIRED')
        rpc, native = self.open_rpc(), {}
        try:
            for archived in (False, True):
                cursor, seen = None, set()
                while True:
                    value = rpc.call('thread/list', {'limit': 100, 'cursor': cursor, 'archived': archived,
                        'sourceKinds': ['cli', 'vscode', 'appServer'], 'modelProviders': [],
                        'sortKey': 'updated_at', 'sortDirection': 'desc'})
                    for thread in value['data']:
                        native[thread['id']] = (thread, archived)
                    cursor = value.get('nextCursor')
                    if not cursor:
                        break
                    if cursor in seen:
                        raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
                    seen.add(cursor)
            result = []
            for row in rows:
                if not row['native']:
                    result.append(self.session_view(row))
                    continue
                entry = native.get(row['native'])
                if entry:
                    thread, archived = entry
                    if thread.get('cwd') != workspace_path(row['project'], row['managed']):
                        raise ChatError('CODEX_THREAD_BINDING_CHANGED')
                else:
                    thread = self.read_thread(row, rpc)
                    archived = self.archived_thread(thread)
                result.append(self.session_view(row, thread, archived))
            return result
        finally:
            rpc.close()

    def run_view(self, row):
        session = self.session(row['session'])
        result = {'requestId': row['id'], 'sessionId': self.canonical(session), 'aliasSessionId': session['id'],
                  'state': row['state'], 'turnId': row['turn']}
        if row['state'] == 'failed':
            code = row['error_code'] if row['error_code'] in FAILURES else 'CODEX_INFERENCE_FAILED'
            result['error'] = {'code': code, 'message': FAILURES[code]}
        return result

    def latest_run(self, session):
        row = self.row('SELECT * FROM runs WHERE session=? ORDER BY created DESC,rowid DESC LIMIT 1', (session,))
        return self.run_view(row) if row else None

    def active(self):
        return self.row("SELECT * FROM runs WHERE state NOT IN ('completed','failed','interrupted') ORDER BY created DESC LIMIT 1")

    def live_workers(self):
        self.workers = {key: worker for key, worker in self.workers.items() if worker.is_alive()}
        return self.workers

    def reconcile_runs(self):
        """A supervisor restart is not proof that a previously submitted turn
        finished. Read the actual native process state before releasing locks.
        No message or tool is replayed during reconciliation.
        """
        if not self.needs_reconciliation or self.live_workers():
            return
        rows = self.db.execute("SELECT * FROM runs WHERE state NOT IN ('completed','failed','interrupted')").fetchall()
        if not rows:
            self.needs_reconciliation = False
            return
        rpc = self.open_rpc()
        try:
            for row in rows:
                session = self.session(row['session'])
                if not session or not session['native']:
                    continue
                thread = self.read_thread(session, rpc)
                if thread.get('status', {}).get('type') in ('idle', 'notLoaded'):
                    self.write("UPDATE runs SET state='interrupted' WHERE id=?", (row['id'],))
        finally:
            rpc.close()
        self.needs_reconciliation = self.active() is not None

    def event(self, key, value):
        with self.lock, self.db:
            seq = self.db.execute('SELECT coalesce(max(seq),0)+1 FROM events WHERE run=?', (key,)).fetchone()[0]
            # A bounded cache; history remains in Codex. Stop rather than grow forever.
            size = self.db.execute('SELECT coalesce(sum(length(data)),0) FROM events WHERE run=?', (key,)).fetchone()[0]
            if size > 2000000 or seq > 50000:
                raise ChatError('CODEX_EVENT_LIMIT')
            self.db.execute('INSERT INTO events VALUES(?,?,?)', (key, seq, json.dumps(dict(value, seq=seq), ensure_ascii=False)))

    def handle(self, data):
        try:
            validate(data)
            return dict(self.dispatch(data), ok=True)
        except ChatError as error:
            return {'ok': False, 'code': str(error)}
        except (ValueError, TypeError):
            return {'ok': False, 'code': 'CHAT_INVALID_REQUEST'}
        except Exception:
            return {'ok': False, 'code': 'CODEX_CHAT_UNAVAILABLE'}

    def project_view(self, row, counts=None):
        return {'id': row['id'], 'name': row['name'], 'workspace': workspace_path(row['path'], row['managed']),
                'sessionCount': counts.get(row['id'], 0) if counts is not None else self.row("SELECT count(*) AS n FROM sessions WHERE project_id=? AND status='active'", (row['id'],))['n']}

    def session_view(self, row, thread=None, archived=None):
        title = ((thread.get('name') or thread.get('preview') or '新会话')[:64] if thread else row['title'])
        return {'id': self.canonical(row), 'aliasIds': [row['id']] if row['native'] else [],
                'title': title, 'source': 'native' if row['native'] else 'web-draft', 'messageCount': row['count'],
                'lastRun': self.latest_run(row['id']),
                'projectId': row['project_id'], 'projectPath': row['project'], 'archived': row['status'] == 'archived' if archived is None else archived,
                'pinned': bool(row['pinned']), 'titleCustom': bool(row['title_custom']),
                'nativeStatus': thread.get('status', {}).get('type') if thread else None,
                'updatedAt': thread.get('updatedAt', row['updated']) if thread else row['updated'],
                'workspace': workspace_path(row['project'], row['managed'])}

    def dispatch(self, data):
        action = data['action']
        # Internal controller actions: deliberately have no public Web routes.
        if action == 'diagnostics':
            return {'protocol': self.observer.export()}
        if action == 'diagnostics_ack':
            self.observer.ack(data['records'])
            return {'acknowledged': True}
        if action == 'migrate_native':
            with self.lock:
                self.reconcile_runs()
                if self.active() or self.live_workers():
                    raise ChatError('CHAT_BUSY')
                rows = self.db.execute("SELECT * FROM sessions WHERE native IS NOT NULL AND native_synced=0 AND status!='deleted' ORDER BY created,id LIMIT 8").fetchall()
                if rows:
                    rpc = self.open_rpc()
                    try:
                        for row in rows:
                            self.sync_legacy(row, rpc)
                    finally:
                        rpc.close()
                remaining = self.row("SELECT count(*) AS n FROM sessions WHERE native IS NOT NULL AND native_synced=0 AND status!='deleted'")['n']
                return {'migrated': len(rows), 'remaining': remaining, 'done': remaining == 0, 'nativeChatVersion': 1}
        if action == 'projects':
            counts = {}
            for item in self.native_sessions():
                if not item['archived']:
                    counts[item['projectId']] = counts.get(item['projectId'], 0) + 1
            with self.lock:
                rows = self.db.execute('SELECT * FROM projects ORDER BY created DESC,id LIMIT 31 OFFSET ?', (data['offset'],)).fetchall()
                return {'projects': [self.project_view(row, counts) for row in rows[:30]], 'hasMore': len(rows) > 30}
        if action == 'create_project':
            with self.lock:
                old = self.row('SELECT * FROM projects WHERE id=?', (data['projectId'],))
                if old:
                    if old['name'] != data['name']:
                        raise ChatError('CHAT_IDEMPOTENCY_CONFLICT')
                    return {'project': self.project_view(old)}
                path = 'projects/' + data['projectId']
                workspace(path, True)
                self.write('INSERT INTO projects(id,name,path,managed,created) VALUES(?,?,?,1,?)',
                           (data['projectId'], data['name'], path, time.time()))
                return {'project': self.project_view(self.row('SELECT * FROM projects WHERE id=?', (data['projectId'],)))}
        if action == 'list':
            values = [item for item in self.native_sessions() if item['archived'] == data.get('archived', False)]
            values.sort(key=lambda item: (not item['pinned'], -item['updatedAt'], item['id']))
            values = values[data['offset']:data['offset'] + 31]
            active = self.active()
            active_runs = self.db.execute("SELECT * FROM runs WHERE state NOT IN ('completed','failed','interrupted') ORDER BY created").fetchall()
            return {'sessions': values[:30], 'hasMore': len(values) > 30,
                    'activeRun': self.run_view(active) if active else None,
                    'activeRuns': [self.run_view(row) for row in active_runs], 'nativeChatVersion': 1}
        if action == 'create':
            with self.lock:
                old = self.session(data['sessionId'])
                if old and old['status'] == 'deleted':
                    raise ChatError('CHAT_NOT_FOUND')
                identity = data.get('projectId')
                if identity:
                    project = self.row('SELECT * FROM projects WHERE id=?', (identity,))
                    if project is None:
                        raise ChatError('CHAT_NOT_FOUND')
                    path, managed = project['path'], project['managed']
                elif 'projectPath' in data:
                    # Compatibility with the previously released directory API.
                    path, managed = data['projectPath'], 0
                    identity = str(uuid5(NAMESPACE_URL, 'happynewmah:legacy-project:' + path))
                elif old and old['project_id'] is None:
                    # Replaying old default creation must not rebind its cwd.
                    path, managed = old['project'], old['managed']
                else:
                    path, managed = 'default', 1
                if old:
                    if old['project'] != path or old['managed'] != managed or (identity is not None and old['project_id'] != identity):
                        raise ChatError('CHAT_IDEMPOTENCY_CONFLICT')
                    if not old['native'] and old['creation_state'] != 'ready':
                        raise ChatError('CODEX_CHAT_CREATION_UNCONFIRMED')
                    return {'sessionId': self.canonical(old), 'aliasSessionId': old['id'], **self.session_view(old)}
                workspace(path, managed)
                if 'projectPath' in data:
                    self.write('INSERT OR IGNORE INTO projects(id,name,path,created) VALUES(?,?,?,?)', (identity, path, path, time.time()))
                self.write('INSERT INTO sessions(id,title,created,updated,project,project_id,managed) VALUES(?,?,?,?,?,?,?)',
                           (data['sessionId'], '新会话', time.time(), time.time(), path, identity, managed))
                created = self.ensure_native(self.session(data['sessionId']))
                return {'sessionId': self.canonical(created), 'aliasSessionId': created['id'], **self.session_view(created)}
        if 'sessionId' in data:
            session = self.session(data['sessionId'])
            if session is None or session['status'] == 'deleted' and action != 'delete':
                raise ChatError('CHAT_NOT_FOUND')
        if action in ('rename', 'pin'):
            with self.lock:
                session = self.session(data['sessionId'])
                if not session or session['status'] == 'deleted':
                    raise ChatError('CHAT_NOT_FOUND')
                if action == 'rename':
                    if session['native']:
                        rpc = self.open_rpc()
                        try:
                            self.sync_legacy(session, rpc)
                            self.read_thread(session, rpc)
                            rpc.call('thread/name/set', {'threadId': session['native'], 'name': data['title']})
                        finally:
                            rpc.close()
                    self.write('UPDATE sessions SET title=?,title_custom=1 WHERE id=?', (data['title'], session['id']))
                else:
                    self.write('UPDATE sessions SET pinned=? WHERE id=?', (int(data['pinned']), session['id']))
                return self.session_view(self.row('SELECT * FROM sessions WHERE id=?', (session['id'],)))
        if action in ('archive', 'restore', 'delete'):
            with self.lock:
                session = self.session(data['sessionId'])
                if session['status'] == 'deleted' and action != 'delete':
                    raise ChatError('CHAT_NOT_FOUND')
                if self.row("SELECT 1 FROM runs WHERE session=? AND state NOT IN ('completed','failed','interrupted') LIMIT 1", (session['id'],)):
                    raise ChatError('CHAT_SESSION_BUSY')
                status = {'archive': 'archived', 'restore': 'active', 'delete': 'deleted'}[action]
                if action != 'delete' and session['native']:
                    rpc = self.open_rpc()
                    try:
                        self.sync_legacy(session, rpc)
                        thread = self.read_thread(session, rpc)
                        archived = self.archived_thread(thread)
                        if archived != (action == 'archive'):
                            rpc.call('thread/archive' if action == 'archive' else 'thread/unarchive', {'threadId': session['native']})
                    finally:
                        rpc.close()
                # Keep a tombstone so delayed creates/sends cannot resurrect a
                # deleted UUID. Native history and project files are untouched.
                if session['status'] != status:
                    self.write('UPDATE sessions SET status=?,updated=? WHERE id=?', (status, time.time(), session['id']))
                return {'sessionId': self.canonical(session), 'aliasSessionId': session['id'], 'status': status}
        if action == 'messages':
            if not session['native']:
                return {'sessionId': session['id'], 'messages': [], 'hasMore': False, 'nextOffset': 0, 'lastRun': self.latest_run(session['id'])}
            cursor = None if data['offset'] in (0, '0') else json.loads(base64.urlsafe_b64decode(data['offset']))
            rpc = self.open_rpc()
            try:
                self.read_thread(session, rpc)
                value = rpc.call('thread/items/list', {'threadId': session['native'], 'limit': 10, 'sortDirection': 'desc', 'cursor': cursor})
            finally:
                rpc.close()
            messages = [dict(m, turnId=item.get('turnId')) for item in reversed(value['data']) if (m := visible(item['item'])) is not None]
            cursor = value.get('nextCursor')
            return {'sessionId': self.canonical(session), 'aliasSessionId': session['id'], 'messages': messages, 'hasMore': bool(cursor), 'lastRun': self.latest_run(session['id']),
                    'nextOffset': base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode() if cursor else 0}
        if action == 'send':
            with self.lock:
                self.reconcile_runs()
                # Re-read under the same lock used by lifecycle mutations.
                session = self.session(data['sessionId'])
                if session['status'] == 'deleted':
                    raise ChatError('CHAT_NOT_FOUND')
                if not session['native'] and session['status'] == 'archived':
                    raise ChatError('CHAT_SESSION_ARCHIVED')
                def hashed(identity):
                    values = [identity, data['message']]
                    if 'effort' in data:
                        values.append(data['effort'])
                    if 'model' in data:
                        values.append({'model': data['model']})
                    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()
                # Accept pre-migration fingerprints when a retry switches from
                # the original Web alias to the canonical native ID.
                accepted = {hashed(identity) for identity in (data['sessionId'], session['id'], session['native']) if identity}
                fingerprint = hashed(self.canonical(session))
                old = self.row('SELECT * FROM runs WHERE id=?', (data['requestId'],))
                if old:
                    if old['session'] != session['id'] or old['hash'] not in accepted:
                        raise ChatError('CHAT_IDEMPOTENCY_CONFLICT')
                    return self.run_view(old)
                workers = self.live_workers()
                active = self.row("SELECT * FROM runs WHERE session=? AND state NOT IN ('completed','failed','interrupted') LIMIT 1", (session['id'],))
                if active and active['state'] == 'reconciliation_required':
                    raise ChatError('CODEX_CHAT_RECONCILIATION_REQUIRED')
                if active or any(self.row('SELECT session FROM runs WHERE id=?', (key,))['session'] == session['id'] for key in workers):
                    raise ChatError('CHAT_SESSION_BUSY')
                occupied = {row['id'] for row in self.db.execute("SELECT id FROM runs WHERE state NOT IN ('completed','failed','interrupted')").fetchall()} | set(workers)
                if len(occupied) >= data.get('maxConcurrentSessions', 1):
                    raise ChatError('CHAT_CONCURRENCY_LIMIT' if 'maxConcurrentSessions' in data else 'CHAT_BUSY')
                if not self.model():
                    raise ChatError('CODEX_MODEL_REQUIRED')
                session = self.ensure_native(session)
                rpc = self.open_rpc()
                try:
                    thread = self.read_thread(session, rpc)
                    if self.archived_thread(thread):
                        raise ChatError('CHAT_SESSION_ARCHIVED')
                    # Native failures leave a loaded thread in systemError.
                    # The run and worker guards above still prevent overlap.
                    if thread.get('status', {}).get('type') not in ('idle', 'notLoaded', 'systemError'):
                        raise ChatError('CHAT_SESSION_BUSY')
                    if session['count'] == 0 and not session['title_custom']:
                        rpc.call('thread/name/set', {'threadId': session['native'], 'name': data['message'][:60]})
                finally:
                    rpc.close()
                self.write('INSERT INTO runs(id,session,hash,state,created) VALUES(?,?,?,?,?)', (data['requestId'], session['id'], fingerprint, 'queued', time.time()))
                self.write('UPDATE sessions SET title=CASE WHEN count=0 AND title_custom=0 THEN ? ELSE title END,updated=? WHERE id=?', (data['message'][:60], time.time(), session['id']))
                self.worker = threading.Thread(target=self.execute, args=(data['requestId'], session, data['message'], data.get('effort'), data.get('model')), daemon=True)
                self.workers[data['requestId']] = self.worker
                self.worker.start()
                return self.run_view(self.row('SELECT * FROM runs WHERE id=?', (data['requestId'],)))
        row = self.row('SELECT * FROM runs WHERE id=?', (data['requestId'],))
        if row is None or self.row('SELECT status FROM sessions WHERE id=?', (row['session'],))['status'] == 'deleted':
            raise ChatError('CHAT_NOT_FOUND')
        if action == 'stop':
            self.write('UPDATE runs SET stopping=1 WHERE id=?', (row['id'],))
            return self.run_view(row)
        if action == 'approve':
            with self.lock:
                pending = self.pending.get(data['approvalId'])
                if not pending or pending['run'] != row['id'] or row['state'] in TERMINAL:
                    raise ChatError('CODEX_APPROVAL_EXPIRED')
                if data['decision'] == 'accept' and not pending['view'].get('canApprove', True):
                    raise ChatError('CHAT_INVALID_REQUEST')
                if pending.get('decision') and pending['decision'] != data['decision']:
                    raise ChatError('CHAT_IDEMPOTENCY_CONFLICT')
                pending['decision'] = data['decision']
            return self.run_view(row)
        if action == 'poll':
            with self.lock:
                events = self.db.execute('SELECT data FROM events WHERE run=? AND seq>? ORDER BY seq LIMIT 256', (row['id'], data['cursor'])).fetchall()
                approvals = [p['view'] for p in self.pending.values() if p['run'] == row['id'] and not p.get('decision')][:2]
            values, size = [], 0
            for event in events:
                value = json.loads(event['data'])
                # Each poll crosses docker exec. Drain queued deltas together,
                # bounded by the host protocol's ASCII-escaped wire size (not
                # UTF-8 text length), leaving room for approvals and metadata.
                event_size = len(json.dumps(value, ensure_ascii=True))
                if values and size + event_size > 100000:
                    break
                values.append(value)
                size += event_size
            cursor = values[-1]['seq'] if values else data['cursor']
            has_more = self.row('SELECT 1 FROM events WHERE run=? AND seq>? LIMIT 1', (row['id'], cursor)) is not None
            return dict(self.run_view(row), events=values, cursor=cursor, hasMore=has_more, approvals=approvals)
        raise ChatError('CHAT_INVALID_REQUEST')

    def execute(self, key, session, message, effort=None, model=None):
        rpc = None
        native, turn, stopped = session['native'], None, False
        text_parts = {}
        item_previews = {}
        summary_text, summary_identity, summary_last_emit = "", None, 0.0
        finished, attempted = False, False
        starting_events, starting_size = [], 0

        def notification(value):
            nonlocal finished, starting_size, summary_text, summary_identity, summary_last_emit
            method, params = value.get('method', ''), value.get('params', {})
            request = 'id' in value and method
            if not (request or method.startswith(('item/', 'turn/')) or method == 'serverRequest/resolved'):
                return
            def stale_request():
                if request:
                    rpc.send({'id': value['id'], 'error': {'code': -32000, 'message': 'Request is not associated with the active Web turn.'}})
            if params.get('threadId') and params['threadId'] != native:
                return
            if not attempted:
                # thread/resume may publish already-finished turns. They must
                # never terminate or authorize a turn which has not started.
                stale_request()
                return
            if turn is None:
                # Native notifications may precede the turn/start RPC reply.
                # Keep a bounded in-memory buffer until its actual ID is known.
                starting_size += len(json.dumps(value, ensure_ascii=False))
                if len(starting_events) >= 128 or starting_size > 131072:
                    raise ChatError('CODEX_PROTOCOL_INCOMPATIBLE')
                starting_events.append(value)
                return
            event_turn = params.get('turnId') or (params.get('turn') or {}).get('id')
            if event_turn is not None and event_turn != turn:
                stale_request()
                return
            if method == 'turn/completed' and event_turn != turn:
                return
            if request:
                if method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
                    identity = str(uuid4())
                    # Explicitly show the bounded action being approved; never auto-accept.
                    description = str(params.get('command') or item_previews.get(params.get('itemId')) or params.get('reason') or 'Codex 请求修改文件')
                    if params.get('networkApprovalContext'):
                        description += '\n网络访问：' + json.dumps(params['networkApprovalContext'], ensure_ascii=False)
                    complete = len(description) <= 3900
                    view = {'id': identity, 'kind': 'command' if 'commandExecution' in method else 'file', 'canApprove': complete,
                            'description': description[:3900] + ('' if complete else '\n[操作过长，无法完整显示；请拒绝后让助手拆分操作]')}
                    with self.lock:
                        if len(self.pending) >= 16:
                            raise ChatError('CODEX_APPROVAL_LIMIT')
                        self.pending[identity] = {'run': key, 'rpcId': value['id'], 'view': view}
                    self.write("UPDATE runs SET state='awaiting_approval' WHERE id=?", (key,))
                else:
                    # Unsupported interactive tools fail explicitly instead of hanging.
                    rpc.send({'id': value['id'], 'error': {'code': -32601, 'message': 'Web client does not support this interactive request. Ask the user in a regular message.'}})
                    self.event(key, {'type': 'notice', 'text': '当前网页暂不支持此交互，请在消息中补充说明后继续。'})
                return
            if method == 'serverRequest/resolved':
                with self.lock:
                    for identity, pending in list(self.pending.items()):
                        if pending['rpcId'] == params.get('requestId'):
                            self.pending.pop(identity)
            if method == 'item/reasoning/summaryTextDelta':
                identity = (params.get('itemId'), params.get('summaryIndex'))
                delta = params.get('delta')
                if isinstance(delta, str):
                    if identity != summary_identity:
                        summary_identity, summary_text, summary_last_emit = identity, '', 0.0
                    summary_text = (summary_text + delta)[-500:]
                    now = time.monotonic()
                    if now - summary_last_emit >= .3:
                        self.event(key, {'type': 'progress', 'text': summary_text})
                        summary_last_emit = now
            elif method == 'item/agentMessage/delta':
                identity, delta = params['itemId'], params['delta']
                text_parts[identity] = text_parts.get(identity, '') + delta
                for i in range(0, len(delta), 3000):
                    self.event(key, {'type': 'delta', 'text': delta[i:i+3000]})
            elif method in ('item/started', 'item/completed'):
                item = params.get('item', {})
                kind = item.get('type')
                if kind == 'reasoning' and method == 'item/completed' and summary_text:
                    self.event(key, {'type': 'progress', 'text': summary_text})
                if kind == 'fileChange' and method == 'item/started':
                    item_previews[item['id']] = json.dumps(item.get('changes', []), ensure_ascii=False)
                if kind == 'agentMessage' and method == 'item/completed':
                    text_parts[item['id']] = item.get('text', '')
                    combined = '\n\n'.join(text_parts.values())
                    for i in range(0, max(1, len(combined)), 3000):
                        self.event(key, {'type': 'final', 'text': combined[i:i+3000], 'start': i == 0})
                elif kind in ('commandExecution', 'fileChange', 'mcpToolCall', 'dynamicToolCall', 'collabAgentToolCall'):
                    self.event(key, {'type': 'tool', 'name': {'commandExecution': '执行命令', 'fileChange': '修改文件'}.get(kind, '调用工具'),
                                     'state': 'started' if method == 'item/started' else 'failed' if item.get('status') in ('failed', 'declined') else 'completed'})
            elif method == 'turn/completed':
                status = params['turn']['status']
                code = failure_code(params['turn'].get('error')) if status != 'completed' and status != 'interrupted' else None
                self.write('UPDATE runs SET state=?,error_code=? WHERE id=?', (status if status in TERMINAL else 'failed', code, key))
                finished = True

        try:
            rpc = self.open_rpc(notification)
            selected = self.model()
            if not selected:
                raise ChatError('CODEX_MODEL_REQUIRED')
            settings = self.settings(session)
            if self.row('SELECT stopping FROM runs WHERE id=?', (key,))['stopping'] or self.closing:
                self.write("UPDATE runs SET state='interrupted' WHERE id=?", (key,))
                return
            if native:
                rpc.call('thread/resume', dict(settings, threadId=native, excludeTurns=True))
            else:
                value = rpc.call('thread/start', settings)
                native = value['thread']['id']
                self.write('UPDATE sessions SET native=? WHERE id=?', (native, session['id']))
            self.write("UPDATE runs SET state='running' WHERE id=?", (key,))
            attempted = True
            turn_params = {'threadId': native, 'model': model or selected['model'], 'input': [{'type': 'text', 'text': message}], 'clientUserMessageId': key}
            if effort is not None:
                turn_params['effort'] = effort
            value = rpc.call('turn/start', turn_params)
            turn = value['turn']['id']
            self.write('UPDATE runs SET turn=? WHERE id=?', (turn, key))
            self.write('UPDATE sessions SET count=count+1 WHERE id=?', (session['id'],))
            for event in starting_events:
                notification(event)
            starting_events.clear()
            deadline = time.monotonic() + 1800
            interrupt_at = None
            reported_interactions = 0
            while not finished:
                unsupported = getattr(rpc, 'unsupported_interactions', 0)
                if unsupported > reported_interactions:
                    self.event(key, {'type': 'notice', 'text': '当前网页暂不支持此交互，已通知管理员；请在消息中补充说明。'})
                    reported_interactions = unsupported
                row = self.row('SELECT * FROM runs WHERE id=?', (key,))
                if (row['stopping'] or self.closing or time.monotonic() >= deadline) and not stopped:
                    stopped, interrupt_at = True, time.monotonic()
                    rpc.call('turn/interrupt', {'threadId': native, 'turnId': turn})
                if interrupt_at and time.monotonic() - interrupt_at > 20:
                    raise ChatError('CODEX_INTERRUPT_UNCONFIRMED')
                with self.lock:
                    decisions = [(i, p.copy()) for i, p in self.pending.items() if p['run'] == key and p.get('decision')]
                for identity, pending in decisions:
                    rpc.send({'id': pending['rpcId'], 'result': {'decision': pending['decision']}})
                    with self.lock:
                        self.pending.pop(identity, None)
                    self.write("UPDATE runs SET state='running' WHERE id=?", (key,))
                try:
                    rpc.receive(timeout=.3)
                except TimeoutError:
                    pass
            self.write('UPDATE sessions SET count=count+?,updated=? WHERE id=?', (len(text_parts), time.time(), session['id']))
        except Exception as error:
            # If the transport dies, interrupt using a fresh connection before
            # allowing another Web turn. A failed interrupt blocks new work.
            confirmed = not attempted
            if native and turn and not finished:
                try:
                    control = self.open_rpc()
                    try:
                        control.call('turn/interrupt', {'threadId': native, 'turnId': turn})
                        # Interrupt acknowledgement is not proof that tools have
                        # exited. Keep the workspace blocked until native idle.
                        for _ in range(20):
                            status = control.call('thread/read', {'threadId': native, 'includeTurns': False})['thread'].get('status', {}).get('type')
                            if status == 'idle':
                                confirmed = True
                                break
                            time.sleep(.2)
                    finally:
                        control.close()
                except Exception:
                    pass
            self.write('UPDATE runs SET state=?,error_code=? WHERE id=?', ('interrupted' if stopped and confirmed else 'failed' if confirmed else 'reconciliation_required', failure_code(error), key))
        finally:
            if rpc:
                with contextlib.suppress(Exception):
                    rpc.close()
            with self.lock:
                self.pending = {i: p for i, p in self.pending.items() if p['run'] != key}
            # Prune only event caches, retaining idempotency and native history.
            self.write('DELETE FROM events WHERE run IN (SELECT id FROM runs WHERE state IN (\'completed\',\'failed\',\'interrupted\') ORDER BY created DESC LIMIT -1 OFFSET 100)')

    def stop(self):
        self.closing = True
        deadline = time.monotonic() + 22
        for worker in list(self.live_workers().values()):
            worker.join(timeout=max(0, deadline-time.monotonic()))

    def reset(self):
        deadline = time.monotonic() + 35
        for worker in list(self.live_workers().values()):
            worker.join(timeout=max(0, deadline-time.monotonic()))
        if self.live_workers():
            raise ChatError('CODEX_CHAT_UNAVAILABLE')
        self.write("UPDATE runs SET state='reconciliation_required' WHERE state NOT IN ('completed','failed','interrupted')")
        self.needs_reconciliation = True
        self.closing = False
