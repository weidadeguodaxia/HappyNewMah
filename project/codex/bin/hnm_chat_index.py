"""Tenant-local read models. Never initialize a Manager or write its journal."""
from contextlib import closing, contextmanager, suppress
import json
from pathlib import Path
import sqlite3
import stat
import time

from runtime_codex_chat import Manager, TERMINAL, workspace_path

JOURNAL = Path('/runtime/codex/web-chat.sqlite3')
STATE = Path('/runtime/home/.codex/state_5.sqlite')
CACHE = Path('/runtime/codex/web-history-pages-v1.sqlite3')
MISS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError)


class Views(Manager):
    """Only use the existing response serializers, inside a read-only transaction."""
    def __init__(self, db):
        self.db = db

    def row(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()


@contextmanager
def snapshot():
    with closing(sqlite3.connect(JOURNAL.as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('ATTACH DATABASE ? AS codex', (STATE.as_uri() + '?mode=ro',))
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield Views(db)


JOIN = ' FROM sessions s LEFT JOIN codex.threads t ON t.id=s.native '


def listing(request):
    with snapshot() as view:
        db = view.db
        # A missing native row may be an empty/unpersisted thread, not a
        # deletion. Do not silently drop it or trust a stale project binding.
        for row in db.execute('SELECT s.native_synced,s.project,s.managed,t.cwd' + JOIN +
                              " WHERE s.native IS NOT NULL AND s.status!='deleted'"):
            if not row['native_synced'] or row['cwd'] is None:
                return None
            if row['cwd'] != workspace_path(row['project'], row['managed']):
                return {'ok': False, 'code': 'CODEX_THREAD_BINDING_CHANGED'}
        archived = "COALESCE(t.archived,s.status='archived')"
        live = JOIN + " WHERE s.status!='deleted' AND " + archived + '=? '
        offset = request['offset']
        if request['action'] == 'projects':
            counts = dict(db.execute('SELECT s.project_id,COUNT(*)' + live + 'GROUP BY s.project_id', (False,)))
            projects = db.execute('SELECT * FROM projects ORDER BY created DESC,id LIMIT 31 OFFSET ?', (offset,)).fetchall()
            return {'ok': True, 'projects': [view.project_view(row, counts) for row in projects[:30]], 'hasMore': len(projects) > 30}
        filtered = request.get('archived', False)
        rows = db.execute('SELECT s.*, t.name, substr(t.preview,1,64) AS preview,t.updated_at' + live +
                          'ORDER BY s.pinned DESC,COALESCE(t.updated_at,s.updated) DESC,COALESCE(s.native,s.id) LIMIT 31 OFFSET ?',
                          (filtered, offset)).fetchall()
        sessions = [view.session_view(row, {'name': row['name'], 'preview': row['preview'], 'updatedAt': row['updated_at']}
                    if row['native'] else None, filtered) for row in rows[:30]]
        runs = [view.run_view(row) for row in db.execute("SELECT * FROM runs WHERE state NOT IN ('completed','failed','interrupted') ORDER BY created")]
        return {'ok': True, 'sessions': sessions, 'hasMore': len(rows) > 30, 'activeRuns': runs,
                'activeRun': runs[-1] if runs else None, 'nativeChatVersion': 1}


def revision(request):
    with snapshot() as view:
        row = view.row('SELECT s.*,t.cwd,t.rollout_path,t.updated_at_ms,t.archived' + JOIN +
                       ' WHERE s.id=? OR s.native=? ORDER BY (s.id=?) DESC LIMIT 1', (request['sessionId'],)*3)
        if (not row or row['status'] == 'deleted' or not row['native_synced'] or not row['rollout_path']
                or row['cwd'] != workspace_path(row['project'], row['managed'])):
            return None
        last = view.latest_run(row['id'])
        if last and last['state'] not in TERMINAL:
            return None  # An app-server may already have items not flushed to disk.
        path = Path(row['rollout_path'])
        root = STATE.parent / ('archived_sessions' if row['archived'] else 'sessions')
        if not path.is_relative_to(root) or '..' in path.parts:
            return None
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        # New native releases can flush the rollout and its item projection at
        # different times. Never keep a page read from a lagging projection.
        view.db.execute('ATTACH DATABASE ? AS history', ((STATE.parent/'thread_history_1.sqlite').as_uri()+'?mode=ro',))
        projection = view.row('SELECT next_rollout_byte_offset,next_rollout_ordinal FROM history.thread_history_projection_state WHERE thread_id=?', (row['native'],))
        if not projection or projection[0] != info.st_size:
            return None
        version = [projection[1], row['cwd'], str(path), row['updated_at_ms'], info.st_dev, info.st_ino, info.st_size,
                   info.st_mtime_ns, info.st_ctime_ns, last]
        return row['native'], row['id'], json.dumps(version, sort_keys=True)


def cached(key, offset):
    native, alias, version = key
    with closing(sqlite3.connect(CACHE.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
        row = db.execute('SELECT body FROM pages WHERE native=? AND alias=? AND cursor=? AND version=? AND saved>?',
                         (native, alias, offset, version, time.time()-86400)).fetchone()
        return json.loads(row[0]) if row else None


def remember(key, offset, result):
    native, alias, version = key
    if result.get('sessionId') != native or result.get('aliasSessionId') != alias:
        return
    # A future adapter may add raw or transient fields. Do not silently make
    # those persistent or strip them from the response on a later cache hit.
    if (set(result) != {'ok', 'sessionId', 'aliasSessionId', 'messages', 'hasMore', 'lastRun', 'nextOffset'}
            or not isinstance(result['messages'], list)
            or any(not isinstance(m, dict) or set(m) - {'id', 'role', 'text', 'turnId'}
                   or m.get('role') not in ('assistant', 'user') for m in result['messages'])):
        return
    body = json.dumps(result, ensure_ascii=False)
    if len(body.encode()) > 256*1024:
        return  # Still deliver the untruncated original.
    with closing(sqlite3.connect(CACHE, timeout=.15)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS pages(native TEXT,alias TEXT,cursor TEXT,version TEXT,saved REAL,body TEXT,PRIMARY KEY(native,cursor))')
        db.execute('DELETE FROM pages WHERE (native=? AND version!=?) OR saved<=?', (native, version, time.time()-86400))
        db.execute('INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?)', (native, alias, offset, version, time.time(), body))
        db.execute('DELETE FROM pages WHERE rowid IN (SELECT rowid FROM pages ORDER BY saved DESC,rowid DESC LIMIT -1 OFFSET 64)')


def read(request, forward):
    action = request['action']
    key = None
    if action in ('list', 'projects'):
        with suppress(*MISS):
            result = listing(request)
            if result is not None:
                return result
    if action == 'messages':
        offset = str(request['offset'])
        with suppress(*MISS):
            key = revision(request)
            if key:
                result = cached(key, offset)
                if result is not None:
                    return result
    result = forward(request)  # Exactly once, including on a cache write failure.
    if key and result.get('ok') is True:
        with suppress(*MISS):
            if key == revision(request):
                remember(key, offset, result)
    elif action == 'delete' and result.get('ok') is True:
        with suppress(sqlite3.Error), closing(sqlite3.connect(CACHE.as_uri()+'?mode=rw', uri=True, timeout=.15)) as db, db:
            db.execute('DELETE FROM pages WHERE native=? OR alias=?', (request['sessionId'],)*2)
    return result
