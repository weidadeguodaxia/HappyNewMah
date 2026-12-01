"""Frozen candidate identity and resumable native migration release checks."""
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT = Path(__file__).resolve().parents[1]


def release_module():
    spec = importlib.util.spec_from_file_location('native_release_test', PROJECT/'scripts/release-native-chat-host.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def frozen(tmp_path, release, image='sha256:candidate'):
    (tmp_path/'candidate-source/backend').mkdir(parents=True)
    (tmp_path/'candidate-source/backend/app.py').write_text('verified-backend')
    (tmp_path/'candidate-dist/assets').mkdir(parents=True)
    (tmp_path/'candidate-dist/index.html').write_text('verified-frontend')
    (tmp_path/'candidate-dist/assets/app.js').write_text('verified-script')
    proof = {key: True for key in release.PROOF_KEYS}
    proof.update(sourceDigest=release.tree_digest(tmp_path/'candidate-source'),
        frontendDigest=release.tree_digest(tmp_path/'candidate-dist'), imageId=image,
        releaseScriptDigest=release.file_digest(release.__file__))
    (tmp_path/'verification.json').write_text(json.dumps(proof))
    return proof


@pytest.mark.parametrize('tamper', ['source', 'frontend', 'image', 'proof', 'label', 'symlink'])
def test_frozen_candidate_tampering_rejected_before_any_operation(tmp_path, monkeypatch, tamper):
    release = release_module()
    frozen(tmp_path, release)
    if tamper == 'source':
        (tmp_path/'candidate-source/backend/app.py').write_text('unverified-change')
    elif tamper == 'frontend':
        (tmp_path/'candidate-dist/assets/app.js').write_text('unverified-change')
    elif tamper == 'proof':
        proof = json.loads((tmp_path/'verification.json').read_text())
        proof['realNativePassed'] = False
        (tmp_path/'verification.json').write_text(json.dumps(proof))
    elif tamper == 'symlink':
        (tmp_path/'candidate-source/backend/extra.py').symlink_to(tmp_path/'candidate-dist/index.html')
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert args[:3] == ['docker', 'image', 'inspect']
        image = 'sha256:changed' if tamper == 'image' else 'sha256:candidate'
        labels = {} if tamper == 'label' else {'happynewmah.native-chat': 'native-v1'}
        return SimpleNamespace(stdout=json.dumps([{'Id': image, 'Config': {'Labels': labels}}]))
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError):
        release.verified_image(tmp_path, 'candidate-tag')
    assert all(args[:3] == ['docker', 'image', 'inspect'] for args in calls)


def test_completed_first_user_is_not_hash_checked_or_migrated_again_after_second_user_failure(tmp_path, monkeypatch):
    release = release_module()
    candidate = 'sha256:candidate'
    users = []
    records = {}
    for owner in ('first', 'second'):
        storage = tmp_path/owner
        storage.mkdir()
        records[owner] = {'user_id': owner, 'storage_path': str(storage), 'state': 'retained', 'image': candidate}
        users.append({'owner': owner, 'state': 'ready', 'image': 'previous', 'running': True,
            'codexVersion': '0.166.0', 'phase': 'pending', 'hashes': {'snapshot': owner}})
    release.save(tmp_path, {'image': candidate, 'stage': 'recreating', 'users': users})
    monkeypatch.setattr(release, 'verified_image', lambda root, image: candidate)
    checked, created, migrated = [], [], []
    fail = {'second': True}
    def hashes(storage):
        checked.append(storage.name)
        # A migration changes the SQLite journal; using its old snapshot after
        # successful migration would fail every recovery attempt.
        return {'snapshot': 'changed'} if storage.name in migrated else {'snapshot': storage.name}
    monkeypatch.setattr(release.base, 'hashes', hashes)
    def create(owner):
        created.append(owner)
        records[owner]['state'] = 'ready'
    def owned(rec, kind, allow_missing=False):
        return {'Image': candidate, 'State': {'Running': rec['state'] == 'ready'}}
    def dispatch(payload):
        owner = payload['user_id']
        if payload['op'] == 'codex':
            return {'codex': {'running': True, 'version': '0.166.0'}}
        assert payload['op'] == 'codex_chat' and payload['chat']['action'] == 'migrate_native'
        migrated.append(owner)
        if owner == 'second' and fail['second']:
            raise RuntimeError('Second user migration response lost')
        return {'chat': {'ok': True, 'done': True}}
    service = SimpleNamespace(load=lambda owner: records[owner], locked=nullcontext,
        create=create, owned=owned, dispatch=dispatch)
    monkeypatch.setattr(release.base, 'controller', lambda: service)
    with pytest.raises(RuntimeError, match='Second user'):
        release.recreate(tmp_path)
    interrupted = json.loads((tmp_path/'release.json').read_text())
    assert [row['phase'] for row in interrupted['users']] == ['migrated', 'migrating']
    assert checked == ['first', 'second']
    assert created == ['first', 'second']
    fail['second'] = False
    release.recreate(tmp_path)
    completed = json.loads((tmp_path/'release.json').read_text())
    assert completed['stage'] == 'runtime_ready' and completed['nativeMigrationCompleted'] is True
    assert [row['phase'] for row in completed['users']] == ['migrated', 'migrated']
    assert checked == ['first', 'second']
    assert created == ['first', 'second']
    assert migrated == ['first', 'second', 'second']


def test_new_host_contract_starts_before_user_recreation_and_manager_starts_last(tmp_path, monkeypatch):
    release = release_module()
    candidate = 'sha256:candidate'
    (tmp_path/'candidate-dist/assets').mkdir(parents=True)
    (tmp_path/'candidate-dist/index.html').write_text('index')
    (tmp_path/'candidate-dist/assets/app.js').write_text('app')
    (tmp_path/'release.json').write_text(json.dumps({'image': candidate, 'stage': 'recreating', 'users': [],
        'nativeMigrationCompleted': False, 'deferredUsers': []}))
    project = tmp_path/'project'
    (project/'frontend/dist/assets').mkdir(parents=True)
    monkeypatch.setattr(release, 'PROJECT', project)
    monkeypatch.setattr(release, 'verified_image', lambda root, image: candidate)
    monkeypatch.setattr(release, 'require_matching_live_source', lambda root: None)
    order = []
    def run(args, **kwargs):
        order.append(('run', args))
        if len(args) >= 4 and args[1].endswith('release-native-chat-host.py') and args[-2] == 'recreate':
            value = json.loads((tmp_path/'release.json').read_text())
            value.update(stage='runtime_ready', nativeMigrationCompleted=True, deferredUsers=[])
            (tmp_path/'release.json').write_text(json.dumps(value))
        return None
    monkeypatch.setattr(release, 'run', run)
    monkeypatch.setattr(release, 'manager', lambda action: order.append(('manager', action)))
    release.publish(tmp_path)
    recreation = next(i for i, item in enumerate(order) if item[0] == 'run' and 'recreate' in item[1])
    host_start = next(i for i, item in enumerate(order) if item == ('run', ['systemctl', 'start', 'happynewmah-runtime.service']))
    assert host_start < recreation
    assert order[-1] == ('manager', 'start')


def test_originally_stopped_user_remains_deferred_without_start_or_false_completion(tmp_path, monkeypatch):
    release = release_module()
    candidate = 'sha256:candidate'
    storage = tmp_path/'stopped-storage'
    storage.mkdir()
    release.save(tmp_path, {'image': candidate, 'stage': 'recreating', 'users': [{
        'owner': 'stopped', 'state': 'retained', 'image': 'previous', 'running': False,
        'codexVersion': None, 'phase': 'pending', 'hashes': {'snapshot': 'stopped'},
    }]})
    record = {'user_id': 'stopped', 'state': 'retained', 'storage_path': str(storage), 'image': candidate}
    actions = []
    service = SimpleNamespace(load=lambda owner: record, locked=nullcontext,
        create=lambda owner: actions.append(('create', owner)),
        dispatch=lambda payload: actions.append(('dispatch', payload)),
        owned=lambda rec, kind, allow_missing=False: None)
    monkeypatch.setattr(release.base, 'controller', lambda: service)
    monkeypatch.setattr(release.base, 'hashes', lambda storage: {'snapshot': 'stopped'})
    monkeypatch.setattr(release, 'verified_image', lambda root, image: candidate)
    release.recreate(tmp_path)
    result = json.loads((tmp_path/'release.json').read_text())
    assert result['stage'] == 'runtime_ready'
    assert result['nativeMigrationCompleted'] is False
    assert result['deferredUsers'] == ['stopped']
    assert result['users'][0]['phase'] == 'deferred'
    assert actions == []
    release.recreate(tmp_path)
    assert actions == []


def test_changed_completed_environment_blocks_resume_without_mutation(tmp_path, monkeypatch):
    release = release_module()
    release.save(tmp_path, {'image': 'sha256:candidate', 'stage': 'recreating', 'users': [{
        'owner': 'changed', 'phase': 'migrated', 'running': True,
    }]})
    monkeypatch.setattr(release, 'verified_image', lambda root, image: image)
    service = SimpleNamespace(load=lambda _: {'image': 'sha256:candidate'},
        owned=lambda rec, kind, allow_missing=False: {'Image': 'sha256:other', 'State': {'Running': True}})
    monkeypatch.setattr(release.base, 'controller', lambda: service)
    with pytest.raises(RuntimeError, match='Completed user phase'):
        release.recreate(tmp_path)
    assert json.loads((tmp_path/'release.json').read_text())['stage'] == 'recreating'


@pytest.mark.parametrize('change', ['modified', 'added', 'removed'])
def test_live_source_changes_after_freeze_block_before_image_or_service_calls(tmp_path, monkeypatch, change):
    release = release_module()
    project = tmp_path/'project'
    root = tmp_path/'deployment-archives/release'
    root.mkdir(parents=True)
    monkeypatch.setattr(release, 'PROJECT', project)
    monkeypatch.setattr(release, 'SOURCE_DIRS', ('backend', 'migrations'))
    for folder in release.SOURCE_DIRS:
        (project/folder).mkdir(parents=True)
        (root/'candidate-source'/folder).mkdir(parents=True)
        for location in (project/folder, root/'candidate-source'/folder):
            (location/'verified.txt').write_text('verified-source')
    for relative in ('backup/source/backend/app.py', 'backup/frontend-dist/index.html', 'candidate-dist/index.html'):
        target = root/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('recovery')
    if change == 'modified':
        (project/'backend/verified.txt').write_text('changed')
    elif change == 'added':
        (project/'backend/extra.py').write_text('untested-code')
    else:
        (project/'migrations/verified.txt').unlink()
    calls = []
    monkeypatch.setattr(release.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(release, 'verified_image', lambda root, image: calls.append(('inspect', image)))
    monkeypatch.setattr(release, 'manager', lambda action: calls.append(('manager', action)))
    with pytest.raises(RuntimeError, match='Live source differs'):
        release.preflight(root, 'candidate')
    assert calls == []


def test_live_source_check_ignores_only_build_cache_and_native_diagnostic_package(tmp_path, monkeypatch):
    release = release_module()
    project, root = tmp_path/'project', tmp_path/'release'
    monkeypatch.setattr(release, 'PROJECT', project)
    monkeypatch.setattr(release, 'SOURCE_DIRS', ('deployment/codex',))
    for base in (project, root/'candidate-source'):
        (base/'deployment/codex').mkdir(parents=True)
        (base/'deployment/codex/runtime.py').write_text('verified')
    (project/'deployment/codex/__pycache__').mkdir()
    (project/'deployment/codex/__pycache__/runtime.pyc').write_bytes(b'generated')
    (project/'deployment/codex/codex-native').mkdir()
    (project/'deployment/codex/codex-native/codex').write_bytes(b'diagnostic-binary')
    release.require_matching_live_source(root)


@pytest.mark.parametrize('installed,codex_running,blocked', [(False, False, False), (True, False, True), (True, True, False)])
def test_inventory_accepts_uninitialized_container_and_rejects_installed_stopped_codex(tmp_path, monkeypatch, installed, codex_running, blocked):
    release = release_module()
    registry = tmp_path/'registry'
    registry.mkdir()
    (registry/'owner.json').write_text('{}')
    monkeypatch.setattr(release.base, 'REGISTRY', registry)
    actions = []
    def dispatch(payload):
        actions.append(payload['op'])
        if payload['op'] == 'codex':
            return {'codex': {'installed': installed, 'running': codex_running, 'version': '0.166.0' if installed else None}}
        return {'chat': {'ok': True, 'activeRun': None}}
    service = SimpleNamespace(locked=nullcontext,
        load=lambda _: {'user_id': 'owner', 'state': 'ready', 'image': 'old'},
        owned=lambda rec, kind, allow_missing=False: {'State': {'Running': True}} if kind == 'container' else None,
        dispatch=dispatch)
    if blocked:
        with pytest.raises(RuntimeError, match='Installed but stopped'):
            release.inventory(service)
    else:
        rows = release.inventory(service)
        assert rows[0]['codexInstalled'] is installed
        assert rows[0]['codexVersion'] == ('0.166.0' if installed else None)
    assert actions == (['codex', 'codex_chat'] if installed and codex_running else ['codex'])


def test_running_uninitialized_user_is_recreated_without_initialization_or_false_migration(tmp_path, monkeypatch):
    release = release_module()
    candidate = 'sha256:candidate'
    storage = tmp_path/'uninitialized-storage'
    storage.mkdir()
    release.save(tmp_path, {'image': candidate, 'stage': 'recreating', 'users': [{
        'owner': 'new-user', 'state': 'ready', 'image': 'previous', 'running': True,
        'codexInstalled': False, 'codexVersion': None, 'phase': 'pending', 'hashes': {'snapshot': 'uninitialized'},
    }]})
    record = {'user_id': 'new-user', 'state': 'retained', 'storage_path': str(storage), 'image': candidate}
    actions = []
    def create(owner):
        actions.append(('create', owner))
        record['state'] = 'ready'
    service = SimpleNamespace(load=lambda owner: record, locked=nullcontext, create=create,
        dispatch=lambda payload: actions.append(('dispatch', payload)),
        owned=lambda rec, kind, allow_missing=False: {'Image': candidate, 'State': {'Running': rec['state'] == 'ready'}})
    monkeypatch.setattr(release.base, 'controller', lambda: service)
    monkeypatch.setattr(release.base, 'hashes', lambda storage: {'snapshot': 'uninitialized'})
    monkeypatch.setattr(release, 'verified_image', lambda root, image: candidate)
    release.recreate(tmp_path)
    result = json.loads((tmp_path/'release.json').read_text())
    assert result['nativeMigrationCompleted'] is False
    assert result['users'][0]['phase'] == 'deferred'
    assert result['users'][0]['deferredReason'] == 'not_initialized'
    assert actions == [('create', 'new-user')]
    release.recreate(tmp_path)
    assert actions == [('create', 'new-user')]


def test_shutdown_failure_has_durable_stopping_checkpoint(tmp_path, monkeypatch):
    release = release_module()
    monkeypatch.setattr(release, 'preflight', lambda root, image: 'sha256:candidate')
    monkeypatch.setattr(release.base, 'controller', lambda: object())
    monkeypatch.setattr(release, 'inventory', lambda service: [])
    installed, registry, config = tmp_path/'installed', tmp_path/'registry', tmp_path/'config/runtime.json'
    installed.mkdir(); registry.mkdir(); config.parent.mkdir()
    config.write_text('{}')
    monkeypatch.setattr(release.base, 'INSTALLED', installed)
    monkeypatch.setattr(release.base, 'REGISTRY', registry)
    monkeypatch.setattr(release.base, 'CONFIG', config)
    actions = []
    monkeypatch.setattr(release, 'manager', lambda action: actions.append(('manager', action)))
    def run(args, **kwargs):
        actions.append(('command', args))
        raise RuntimeError('platform backup unavailable')
    monkeypatch.setattr(release, 'run', run)
    with pytest.raises(RuntimeError, match='platform backup unavailable'):
        release.activate(tmp_path, 'candidate')
    result = json.loads((tmp_path/'release.json').read_text())
    assert result['stage'] == 'backing_up' and result['failed'] is True and result['activated'] is False
    assert actions[0] == ('manager', 'stop')


@pytest.mark.parametrize('side,link_kind', [('live', 'file'), ('live', 'directory'), ('candidate', 'file'), ('candidate', 'directory')])
def test_matching_source_content_still_rejects_file_or_directory_symlinks(tmp_path, monkeypatch, side, link_kind):
    release = release_module()
    project, root = tmp_path/'project', tmp_path/'release'
    monkeypatch.setattr(release, 'PROJECT', project)
    monkeypatch.setattr(release, 'SOURCE_DIRS', ('backend',))
    for base in (project, root/'candidate-source'):
        (base/'backend/package').mkdir(parents=True)
        (base/'backend/verified.py').write_text('same-verified-bytes')
        (base/'backend/package/module.py').write_text('same-module-bytes')
    target_root = project if side == 'live' else root/'candidate-source'
    if link_kind == 'file':
        outside = tmp_path/'outside.py'
        outside.write_text('same-verified-bytes')
        (target_root/'backend/verified.py').unlink()
        (target_root/'backend/verified.py').symlink_to(outside)
    else:
        outside = tmp_path/'outside-package'
        outside.mkdir()
        (outside/'module.py').write_text('same-module-bytes')
        (target_root/'backend/package/module.py').unlink()
        (target_root/'backend/package').rmdir()
        (target_root/'backend/package').symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError, match='source contains a symlink'):
        release.require_matching_live_source(root)
