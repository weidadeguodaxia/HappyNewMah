"""Rollback must never interpret managed sessions using the old cwd layout."""
import importlib.util
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('managed,label,blocked', [(True, '', True), (True, 'projects-v1', False), (False, '', False)])
def test_rollback_requires_compatible_workspace_image(tmp_path, monkeypatch, managed, label, blocked):
    path = Path(__file__).resolve().parents[1]/'scripts/release-hermes-retirement-host.py'
    spec = importlib.util.spec_from_file_location('project_release', path)
    release = importlib.util.module_from_spec(spec); spec.loader.exec_module(release)
    (tmp_path/'codex').mkdir()
    with sqlite3.connect(tmp_path/'codex/web-chat.sqlite3') as db:
        if managed:
            db.execute('CREATE TABLE sessions(managed INTEGER)')
            db.execute('INSERT INTO sessions VALUES(1)')
        else:
            db.execute('CREATE TABLE sessions(id TEXT)')
    (tmp_path/'release.json').write_text(json.dumps({'users': [{'owner': 'owner', 'image': 'previous'}]}))
    monkeypatch.setattr(release, 'controller', lambda: SimpleNamespace(load=lambda _: {'storage_path': str(tmp_path)}))
    calls = []
    class BeforeMutation(Exception): pass
    def run(args, **kwargs):
        calls.append(args)
        if args[:3] == ['docker','image','inspect']:
            return SimpleNamespace(stdout=label)
        raise BeforeMutation()
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError if blocked else BeforeMutation):
        release.rollback(tmp_path)
    assert any(args[0] == 'systemctl' for args in calls) == (not blocked)


@pytest.mark.parametrize('status,label,blocked', [
    ('active', '', False), ('archived', '', True), ('deleted', '', True),
    ('archived', 'sessions-v1', False), ('deleted', 'sessions-v1', False),
])
def test_rollback_cannot_resurrect_archived_or_deleted_sessions(tmp_path, monkeypatch, status, label, blocked):
    path = Path(__file__).resolve().parents[1]/'scripts/release-hermes-retirement-host.py'
    spec = importlib.util.spec_from_file_location('session_release', path)
    release = importlib.util.module_from_spec(spec); spec.loader.exec_module(release)
    (tmp_path/'codex').mkdir()
    with sqlite3.connect(tmp_path/'codex/web-chat.sqlite3') as db:
        db.execute('CREATE TABLE sessions(status TEXT)')
        db.execute('INSERT INTO sessions VALUES(?)', (status,))
    (tmp_path/'release.json').write_text(json.dumps({'users': [{'owner': 'owner', 'image': 'previous'}]}))
    monkeypatch.setattr(release, 'controller', lambda: SimpleNamespace(load=lambda _: {'storage_path': str(tmp_path)}))
    calls = []
    class BeforeMutation(Exception): pass
    def run(args, **kwargs):
        calls.append(args)
        if args[:3] == ['docker', 'image', 'inspect']:
            return SimpleNamespace(stdout=label)
        raise BeforeMutation()
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError if blocked else BeforeMutation):
        release.rollback(tmp_path)
    assert any(args[0] == 'systemctl' for args in calls) == (not blocked)


@pytest.mark.parametrize('label,blocked', [('', True), ('native-v1', False)])
def test_native_metadata_blocks_incompatible_rollback_before_mutation(tmp_path, monkeypatch, label, blocked):
    path = Path(__file__).resolve().parents[1]/'scripts/release-hermes-retirement-host.py'
    spec = importlib.util.spec_from_file_location('native_metadata_release', path)
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    (tmp_path/'codex').mkdir()
    with sqlite3.connect(tmp_path/'codex/web-chat.sqlite3') as db:
        db.execute('CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)')
        db.execute("INSERT INTO schema_meta VALUES('native_chat_version','1')")
        db.execute('CREATE TABLE sessions(id TEXT)')
    (tmp_path/'release.json').write_text(json.dumps({'users': [{'owner': 'owner', 'image': 'previous'}]}))
    monkeypatch.setattr(release, 'controller', lambda: SimpleNamespace(load=lambda _: {'storage_path': str(tmp_path)}))
    calls = []
    class BeforeMutation(Exception):
        pass
    def run(args, **kwargs):
        calls.append(args)
        if args[:3] == ['docker', 'image', 'inspect']:
            return SimpleNamespace(stdout=label)
        raise BeforeMutation()
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError if blocked else BeforeMutation):
        release.rollback(tmp_path)
    assert any(args[0] == 'systemctl' for args in calls) == (not blocked)


@pytest.mark.parametrize('native,managed,status,labels,blocked', [
    (True, False, 'active', {}, True),
    (True, False, 'active', {'native-chat': 'native-v1'}, False),
    (False, True, 'active', {}, True),
    (False, True, 'active', {'workspaces': 'projects-v1'}, False),
    (False, False, 'archived', {}, True),
    (False, False, 'deleted', {}, True),
    (False, False, 'deleted', {'chat-sessions': 'sessions-v1'}, False),
    (True, True, 'archived', {'native-chat': 'native-v1', 'workspaces': 'projects-v1'}, True),
    (True, True, 'archived', {'native-chat': 'native-v1', 'workspaces': 'projects-v1', 'chat-sessions': 'sessions-v1'}, False),
])
def test_direct_restore_checks_all_metadata_before_registry_or_service_changes(tmp_path, monkeypatch, native, managed, status, labels, blocked):
    from contextlib import nullcontext
    path = Path(__file__).resolve().parents[1]/'scripts/release-hermes-retirement-host.py'
    spec = importlib.util.spec_from_file_location('direct_restore_release', path)
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    storage = tmp_path/'storage'
    (storage/'codex').mkdir(parents=True)
    with sqlite3.connect(storage/'codex/web-chat.sqlite3') as db:
        db.execute('CREATE TABLE sessions(managed INTEGER,status TEXT)')
        db.execute('INSERT INTO sessions VALUES(?,?)', (int(managed), status))
        if native:
            db.execute('CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO schema_meta VALUES('native_chat_version','1')")
    (tmp_path/'release.json').write_text(json.dumps({'users': [{'owner': 'owner', 'image': 'previous', 'state': 'ready', 'running': False}]}))
    registry = tmp_path/'backup/registry'
    registry.mkdir(parents=True)
    (registry/'owner.json').write_text(json.dumps({'profiles': {}}))
    mutations, inspections = [], []
    service = SimpleNamespace(load=lambda _: {'storage_path': str(storage), 'image': 'current'},
        locked=nullcontext, save=lambda rec: mutations.append(('save', rec)),
        create=lambda owner: mutations.append(('create', owner)), dispatch=lambda value: mutations.append(('dispatch', value)))
    monkeypatch.setattr(release, 'controller', lambda: service)
    def run(args, **kwargs):
        if args[:3] == ['docker', 'image', 'inspect']:
            inspections.append(args)
            matched = next((value for key,value in labels.items() if f'happynewmah.{key}' in args[4]), '')
            return SimpleNamespace(stdout=matched)
        mutations.append(('service', args))
        return SimpleNamespace(stdout='')
    monkeypatch.setattr(release, 'run', run)
    if blocked:
        with pytest.raises(RuntimeError):
            release.restore(tmp_path)
        assert mutations == []
    else:
        release.restore(tmp_path)
        assert [kind for kind,_ in mutations] == ['save', 'create', 'dispatch', 'service']
    assert bool(inspections) == bool(native or managed or status != 'active')


def test_direct_restore_preflights_every_user_before_first_registry_write(tmp_path, monkeypatch):
    from contextlib import nullcontext
    path = Path(__file__).resolve().parents[1]/'scripts/release-hermes-retirement-host.py'
    spec = importlib.util.spec_from_file_location('restore_inventory_release', path)
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    first, second = tmp_path/'first', tmp_path/'second'
    for storage in (first, second):
        (storage/'codex').mkdir(parents=True)
        with sqlite3.connect(storage/'codex/web-chat.sqlite3') as db:
            db.execute('CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO schema_meta VALUES('native_chat_version','1')")
            db.execute('CREATE TABLE sessions(id TEXT)')
    (tmp_path/'release.json').write_text(json.dumps({'users': [
        {'owner': 'first', 'image': 'compatible', 'state': 'ready', 'running': True},
        {'owner': 'second', 'image': 'old', 'state': 'ready', 'running': True},
    ]}))
    mutations, inspected = [], []
    service = SimpleNamespace(load=lambda owner: {'storage_path': str(tmp_path/owner), 'image': 'current'},
        locked=nullcontext, save=lambda rec: mutations.append(('save', rec)),
        create=lambda owner: mutations.append(('create', owner)), dispatch=lambda value: mutations.append(('dispatch', value)))
    monkeypatch.setattr(release, 'controller', lambda: service)
    def run(args, **kwargs):
        if args[:3] == ['docker', 'image', 'inspect']:
            inspected.append(args[-1])
            return SimpleNamespace(stdout='native-v1' if args[-1] == 'compatible' else '')
        mutations.append(('service', args))
        return SimpleNamespace(stdout='')
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError, match='Native thread metadata'):
        release.restore(tmp_path)
    assert inspected == ['compatible', 'old']
    assert mutations == []
