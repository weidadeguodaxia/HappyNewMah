"""Exercise the mounted tenant helper without opening any production journal."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import pytest

from test_codex_chat import native, ROOT


@pytest.fixture
def index(native, tmp_path, monkeypatch):
    module, manager, *_ = native
    monkeypatch.setitem(sys.modules, 'runtime_codex_chat', module)
    spec = importlib.util.spec_from_file_location('index', ROOT/'codex/bin/hnm_chat_index.py')
    index = importlib.util.module_from_spec(spec); spec.loader.exec_module(index)
    index.JOURNAL, index.STATE, index.CACHE = (tmp_path/name for name in ('web-chat.sqlite3', 'state_5.sqlite', 'cache.sqlite'))
    identity, project = str(uuid4()), str(uuid4())
    assert manager.handle({'action':'create_project','projectId':project,'name':'Project'})['ok']
    sid = manager.handle({'action':'create','sessionId':identity,'projectId':project})['id']
    path = tmp_path/'sessions'/(sid+'.jsonl'); path.parent.mkdir(); path.write_text('data')
    with closing(sqlite3.connect(index.STATE)) as db, db:
        db.execute('CREATE TABLE threads(id PRIMARY KEY,cwd,name,preview,updated_at,updated_at_ms,archived,rollout_path)')
        db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?)',(sid,module.workspace_path('projects/'+project,True),'native title','preview',20,20000,0,str(path)))
    with closing(sqlite3.connect(tmp_path/'thread_history_1.sqlite')) as db, db:
        db.execute('CREATE TABLE thread_history_projection_state(thread_id PRIMARY KEY,next_rollout_byte_offset,next_rollout_ordinal)')
        db.execute('INSERT INTO thread_history_projection_state VALUES(?,?,?)',(sid,4,1))
    return index, manager, identity, sid, path


def test_lists_read_sqlite_only(index):
    i, manager, alias, sid, _ = index
    def read(action, **extra):
        return i.read(dict(action=action,offset=0,**extra), lambda _: pytest.fail('unexpected native scan'))
    assert read('list')['sessions'][0]['title'] == 'native title'
    assert read('projects')['projects'][0]['sessionCount'] == 1
    manager.write('UPDATE sessions SET pinned=1 WHERE id=?',(alias,))
    with closing(sqlite3.connect(i.STATE)) as db, db:
        db.execute('UPDATE threads SET name=?,archived=1',('new title',))
    assert read('projects')['projects'][0]['sessionCount'] == 0
    assert not read('list')['sessions']
    item = read('list',archived=True)['sessions'][0]
    assert (item['id'],item['aliasIds'],item['pinned'],item['title']) == (sid,[alias],True,'new title')
    with closing(sqlite3.connect(i.STATE)) as db, db: db.execute("UPDATE threads SET cwd='/wrong'")
    assert read('list')['code'] == 'CODEX_THREAD_BINDING_CHANGED'
    manager.write("UPDATE sessions SET status='deleted'")
    assert not read('list',archived=True)['sessions']


def test_message_pages_revision_and_fallback(index):
    i, manager, alias, sid, path = index
    calls = []
    def forward(request):
        calls.append(request.copy())
        return manager.handle(request)
    def read(offset=0, identity=alias):
        return i.read({'action':'messages','sessionId':identity,'offset':offset}, forward)
    first = read(); assert first['ok'] and first['messages']
    assert read('0',sid) == first and len(calls) == 1
    assert read('IjEi')['ok'] and read('IjEi',sid)['ok'] and len(calls) == 2
    # A new rollout, including the interval before its native projection catches up.
    path.write_text('new data'); assert read()['ok'] and read()['ok'] and len(calls) == 4
    with closing(sqlite3.connect(i.STATE.parent/'thread_history_1.sqlite')) as db, db:
        db.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=8,next_rollout_ordinal=2')
    assert read()['ok'] and read()['ok'] and len(calls) == 5
    manager.write("INSERT INTO runs(id,session,hash,state,created) VALUES(?,?,?,'running',100)",(str(uuid4()),alias,'x'))
    assert read()['lastRun']['state'] == 'running' and len(calls) == 6
    manager.write("UPDATE runs SET state='completed'")
    assert read()['lastRun']['state'] == 'completed' and read()['ok'] and len(calls) == 7
    assert i.read({'action':'delete','sessionId':sid},forward)['ok']
    assert read()['code'] == 'CHAT_NOT_FOUND'
    with closing(sqlite3.connect(i.CACHE)) as db: assert not db.execute('SELECT 1 FROM pages').fetchall()


def test_incomplete_index_and_failed_fill(index):
    i, manager, alias, sid, _ = index
    def change(request):
        page = manager.handle(request)
        manager.write("UPDATE sessions SET status='deleted'")
        return page
    assert i.read({'action':'messages','sessionId':alias,'offset':0},change)['ok']
    assert not i.CACHE.exists()
    manager.write("UPDATE sessions SET status='active'")
    with closing(sqlite3.connect(i.STATE)) as db, db: db.execute('DELETE FROM threads')
    for action in ('list','projects','messages'):
        request = {'action':action,'offset':0}
        if action == 'messages': request['sessionId'] = alias
        calls = []
        assert i.read(request, lambda q: calls.append(q) or {'ok':False}) == {'ok':False} and calls == [request]


def test_cache_is_bounded_and_only_keeps_display_pages(index):
    i, manager, alias, _, _ = index
    q = {'action':'messages','sessionId':alias,'offset':0}
    key, page = i.revision(q), manager.handle(q)
    for offset in range(66):
        i.remember(key,str(offset),page)
    assert i.cached(key,'0') is None and i.cached(key,'65') == page
    i.remember(key,'raw',{**page,'messages':[{'role':'tool','text':'not display data'}]})
    i.remember(key,'large',{**page,'messages':[{'role':'assistant','text':'x'*262145}]})
    assert not i.cached(key,'raw') and not i.cached(key,'large')
