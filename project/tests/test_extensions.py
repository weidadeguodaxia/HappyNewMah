"""Real archive and filesystem lifecycle checks; never runs source package code."""
import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import zipfile
from uuid import uuid4

import pytest

from deployment.extensions import packages, contract

ROOT = Path(__file__).resolve().parents[1]


def archive(files=None):
    output = io.BytesIO()
    files = files or {'repo/skills/example/SKILL.md': b'---\nname: example\ndescription: Useful test workflow\n---\n# Example\n',
                      'repo/skills/example/scripts/test.py': b'print("not executed")\n'}
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as handle:
        for key, value in files.items():
            handle.writestr(key, value)
    return output.getvalue()


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('hnm_extension_runtime_test', ROOT / 'deployment/extensions/runtime.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    monkeypatch.setattr(result, 'ROOT', tmp_path / 'runtime/extensions')
    monkeypatch.setattr(result, 'SKILLS', tmp_path / 'home/.agents/skills')
    monkeypatch.setattr(result, 'discovery', lambda: None)
    return result


def source(raw, commit='a' * 40):
    return {'repository': 'test/repo', 'commit': commit, 'paths': ['skills/example'],
            'archiveSha256': hashlib.sha256(raw).hexdigest(), 'archive': base64.b64encode(raw).decode()}


def install(runtime, raw=None, **extra):
    current = runtime.perform({'action': 'list'})
    return runtime.perform({'action': 'install_many', 'expectedRevision': current['revision'],
                            'sources': [source(raw or archive())], **extra})


def test_preview_keeps_metadata_and_resource_files():
    raw = archive()
    preview = packages.inspect(raw)
    assert preview['skills'] == [{'name': 'example', 'description': 'Useful test workflow', 'path': 'skills/example'}]
    assert preview['archiveSha256'] == hashlib.sha256(raw).hexdigest()
    files, meta = packages.skill_files(raw, 'skills/example')
    assert files['scripts/test.py'] == b'print("not executed")\n'
    assert meta['name'] == 'example'


@pytest.mark.parametrize('bad', ['../outside/SKILL.md', '/tmp/skill/SKILL.md', 'repo/../outside', 'repo\\outside', 'repo/a:b'])
def test_archive_rejects_traversal_and_special_paths(bad):
    with pytest.raises(ValueError):
        packages.inspect(archive({bad: b'evil'}))


def test_symlink_is_never_extracted_and_unrelated_link_does_not_break_repo():
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as handle:
        handle.writestr('repo/skills/example/SKILL.md', '---\nname: example\ndescription: test\n---\n')
        link = zipfile.ZipInfo('repo/outside')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        handle.writestr(link, '/etc/passwd')
    assert packages.inspect(out.getvalue())['skills'][0]['name'] == 'example'
    files, _ = packages.skill_files(out.getvalue(), 'skills/example')
    assert set(files) == {'SKILL.md'}
    with pytest.raises(ValueError, match='UNSAFE_ARCHIVE'):
        packages.skill_files(out.getvalue(), '.')


def test_selected_symlink_and_duplicate_members_rejected():
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as handle:
        handle.writestr('repo/skills/example/SKILL.md', '---\nname: example\ndescription: test\n---\n')
        link = zipfile.ZipInfo('repo/skills/example/secrets')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        handle.writestr(link, '/etc/passwd')
    with pytest.raises(ValueError, match='UNSAFE_ARCHIVE'):
        packages.skill_files(out.getvalue(), 'skills/example')
    with pytest.warns(UserWarning):
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, 'w') as handle:
            handle.writestr('repo/x', '1'); handle.writestr('repo/x', '2')
    with pytest.raises(ValueError, match='UNSAFE_ARCHIVE'):
        packages.inspect(bad.getvalue())


@pytest.mark.parametrize('repo', ['http://github.com/a/b', 'https://github.com/a/b?token=secret', 'https://evil/a/b', 'a/b/c', '../repo', 'a/b;id', 'a./b'])
def test_only_canonical_github_repositories(repo):
    with pytest.raises(ValueError): contract.repository(repo)


def test_download_rechecks_offline_checksum(tmp_path, monkeypatch):
    raw = archive()
    monkeypatch.setattr(packages, 'fetch', lambda *args: raw)
    first = packages.download('test/repo', 'a' * 40, tmp_path, hashlib.sha256(raw).hexdigest())
    assert first == raw
    target = next(tmp_path.glob('*.zip'))
    target.write_bytes(b'tampered')
    with pytest.raises(ValueError, match='INTEGRITY_FAILED'):
        packages.download('test/repo', 'a' * 40, tmp_path, hashlib.sha256(raw).hexdigest())


def test_real_install_toggle_readme_update_uninstall_preserves_project(runtime):
    result = install(runtime)
    item = result['installed'][0]
    assert item['present'] and item['recognized'] is None and item['state'] == 'installed'
    path = runtime.SKILLS / ('hnm-' + item['id'])
    assert (path / 'scripts/test.py').is_file()
    assert not (runtime.ROOT / 'auth.json').exists()
    notes = runtime.perform({'action': 'readme', 'id': item['id']})
    assert '# Example' in notes['content']
    disabled = runtime.perform({'action': 'toggle', 'id': item['id'], 'enabled': False, 'expectedRevision': result['revision']})
    assert disabled['installed'][0]['state'] == 'disabled' and not path.exists()
    active = runtime.perform({'action': 'toggle', 'id': item['id'], 'enabled': True, 'expectedRevision': disabled['revision']})
    assert path.is_dir()
    new_raw = archive({'repo/skills/example/SKILL.md': b'---\nname: example\ndescription: Updated workflow\n---\n# New\n'})
    updated = runtime.perform({'action': 'install_many', 'sources': [source(new_raw, 'b' * 40)], 'replaceExisting': True, 'expectedRevision': active['revision']})
    assert updated['installed'][0]['description'] == 'Updated workflow'
    project = runtime.ROOT.parent / 'project.txt'; project.write_text('keep')
    removed = runtime.perform({'action': 'uninstall', 'id': item['id'], 'expectedRevision': updated['revision']})
    assert not removed['installed'] and not path.exists() and project.read_text() == 'keep'


def test_revision_conflict_does_not_mutate_and_modified_source_not_overwritten(runtime):
    result = install(runtime)
    item = result['installed'][0]
    with pytest.raises(ValueError, match='CONFLICT'):
        runtime.perform({'action': 'uninstall', 'id': item['id'], 'expectedRevision': '0' * 64})
    path = runtime.SKILLS / ('hnm-' + item['id'])
    (path / 'SKILL.md').write_text('my local changes')
    with pytest.raises(ValueError, match='LOCAL_CHANGES'):
        runtime.perform({'action': 'install_many', 'sources': [source(archive(), 'c' * 40)], 'replaceExisting': True, 'expectedRevision': result['revision']})
    assert (path / 'SKILL.md').read_text() == 'my local changes'


def test_atomic_multi_skill_failure_preserves_old_install(runtime):
    result = install(runtime)
    item = result['installed'][0]
    bad = source(archive(), 'b' * 40); bad['paths'] = ['skills/missing']
    with pytest.raises(ValueError, match='NOT_FOUND'):
        runtime.perform({'action': 'install_many', 'sources': [source(archive(), 'b' * 40), bad], 'replaceExisting': True, 'expectedRevision': result['revision']})
    assert runtime.perform({'action': 'list'})['revision'] == result['revision']
    assert (runtime.SKILLS / ('hnm-' + item['id']) / 'SKILL.md').is_file()


def test_default_bootstrap_is_idempotent_and_never_overwrites_existing(runtime):
    result = runtime.perform({'action': 'install_many', 'sources': [source(archive())], 'bootstrap': True, 'defaults': True})
    assert result['defaultsInitialized']
    again = runtime.perform({'action': 'install_many', 'sources': [source(archive(), 'b' * 40)], 'bootstrap': True, 'defaults': True})
    assert again['revision'] == result['revision']
    explicit = runtime.perform({'action': 'install_many', 'sources': [source(archive(), 'b' * 40)], 'defaults': True, 'expectedRevision': result['revision']})
    assert explicit['installed'][0]['commit'] == 'a' * 40


def test_chunk_upload_has_replay_protection_and_install_is_bounded(runtime):
    raw = archive()
    identity = str(uuid4())
    req = {'action': 'upload', 'uploadId': identity, 'offset': 0, 'data': base64.b64encode(raw).decode()}
    assert runtime.perform(req)['offset'] == len(raw)
    assert runtime.perform(req)['offset'] == len(raw)
    with pytest.raises(ValueError, match='CONFLICT'):
        runtime.perform({**req, 'data': base64.b64encode(b'not-the-same').decode()})
    preview = runtime.perform({'action': 'upload_preview', 'uploadId': identity})
    assert preview['skills'][0]['name'] == 'example'
    current = runtime.perform({'action': 'list'})
    installed = runtime.perform({'action': 'upload_install', 'uploadId': identity, 'paths': ['skills/example'], 'expectedRevision': current['revision']})
    assert installed['installed'][0]['repository'] == 'upload/' + identity
    assert not list((runtime.ROOT / 'uploads').glob('*.zip'))


def test_managed_directory_symlink_cannot_delete_target(runtime, tmp_path):
    result = install(runtime)
    item = result['installed'][0]
    path = runtime.SKILLS / ('hnm-' + item['id'])
    import shutil
    shutil.rmtree(path)
    target = tmp_path / 'protected'; target.mkdir(); (target / 'keep').write_text('safe')
    path.symlink_to(target)
    with pytest.raises(ValueError, match='UNSAFE_PATH'):
        runtime.perform({'action': 'uninstall', 'id': item['id'], 'expectedRevision': result['revision']})
    assert (target / 'keep').read_text() == 'safe'


async def test_only_brand_new_environment_gets_bootstrap(monkeypatch):
    from backend import extensions, network
    calls = []
    class Runtime:
        async def call(self, req):
            calls.append(req)
            return {'ok': True, 'user_id': req['user_id'], 'extensions': {'defaultsInitialized': True}}
    async def policy(db, owner): return {'active': True, 'installExtensions': True}
    monkeypatch.setattr(network, 'policy', policy)
    owner = str(uuid4())
    assert not await extensions.initialize_defaults(None, Runtime(), owner, new_environment=False)
    assert not calls
    assert await extensions.initialize_defaults(None, Runtime(), owner, new_environment=True)
    assert len(calls) == 1 and calls[0]['extension'] == {'action': 'bootstrap'}
    async def denied(db, owner): return {'active': True, 'installExtensions': False}
    monkeypatch.setattr(network, 'policy', denied)
    assert not await extensions.initialize_defaults(None, Runtime(), owner, new_environment=True)
    assert len(calls) == 1


async def test_failed_bootstrap_does_not_prevent_codex_use(monkeypatch, caplog):
    from backend import extensions, network
    from backend.runtime_client import RuntimeError
    async def policy(db, owner): return {'active': True, 'installExtensions': True}
    monkeypatch.setattr(network, 'policy', policy)
    class Runtime:
        async def call(self, req): raise RuntimeError('HOST_EXTENSIONS_DEFAULTS_UNAVAILABLE')
    assert not await extensions.initialize_defaults(None, Runtime(), str(uuid4()), new_environment=True)
    assert 'initialization incomplete' in caplog.text


@pytest.mark.parametrize('operation', ['toggle', 'uninstall'])
def test_index_write_failure_restores_files(runtime, monkeypatch, operation):
    result = install(runtime)
    item = result['installed'][0]
    location = runtime.SKILLS / ('hnm-' + item['id'])
    original = (location / 'SKILL.md').read_bytes()
    def unavailable(*args): raise OSError('simulated full disk')
    monkeypatch.setattr(runtime, 'atomic', unavailable)
    request = {'action': operation, 'id': item['id'], 'expectedRevision': result['revision']}
    if operation == 'toggle': request['enabled'] = False
    with pytest.raises(OSError, match='full disk'):
        runtime.perform(request)
    assert (location / 'SKILL.md').read_bytes() == original
    assert runtime.perform({'action': 'list'})['revision'] == result['revision']


@pytest.mark.parametrize('registry_state', ['ready', 'retained'])
async def test_codex_reinitialization_never_bootstraps_existing_user(monkeypatch, registry_state):
    from backend import codex, extensions
    owner = str(uuid4())
    calls = []
    async def forbidden(*args, **kwargs): raise AssertionError('existing user must not get defaults')
    monkeypatch.setattr(extensions, 'initialize_defaults', forbidden)
    class Runtime:
        async def call(self, payload):
            assert payload['op'] == 'list_users'
            return {'ok': True, 'users': [{'user_id': owner, 'state': registry_state, 'container_id': 'fixture'}]}
    class Worker:
        runtime = Runtime()
        async def stage(self, *args): pass
        async def read_container(self, *args): return {'running': True}
        async def host(self, job, payload):
            calls.append(payload)
            if payload['op'] == 'create_user': return {'ok': True}
            assert payload['op'] == 'codex' and payload['action'] == 'status'
            return {'ok': True, 'user_id': owner, 'codex': {'running': True, 'version': '0.166.0'}}
    await codex.execute(Worker(), {'owner_id': owner, 'kind': 'codex_initialize'})
    assert bool([c for c in calls if c['op'] == 'create_user']) == (registry_state == 'retained')


async def test_extension_routes_enforce_owner_csrf_and_install_policy(app_client, runtime):
    app, client, admin, password = app_client
    db = app.state.db; owner = str(admin['id']); base = f'/api/codex/{owner}/extensions'
    calls = []
    class Host:
        async def call(self, payload):
            calls.append(payload)
            assert payload['op'] == 'extensions'
            req = payload['extension']
            if req['action'] == 'preview':
                result = {**packages.inspect(archive()), 'repository': 'test/repo', 'commit': 'a' * 40}
            elif req['action'] == 'install':
                result = runtime.perform({'action': 'install_many', 'sources': [source(archive())], 'expectedRevision': req['expectedRevision']})
            else: result = runtime.perform(req)
            return {'ok': True, 'user_id': payload['user_id'], 'extensions': result}
    app.state.worker.runtime = Host()
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    first = await client.get(base)
    assert first.status_code == 200 and first.json()['canManage']
    assert not (await db.one('SELECT * FROM network_group_policies'))
    denied = await client.post(base + '/preview', json={'repository': 'test/repo'})
    assert denied.status_code == 403
    preview = await client.post(base + '/preview', headers=headers, json={'repository': 'https://github.com/test/repo'})
    assert preview.status_code == 200 and preview.json()['commit'] == 'a' * 40
    installed = await client.post(base + '/install', headers=headers, json={'repository': 'test/repo', 'commit': 'a' * 40,
        'paths': ['skills/example'], 'expectedRevision': first.json()['revision'], 'archiveSha256': preview.json()['archiveSha256']})
    assert installed.status_code == 200 and len(installed.json()['installed']) == 1
    assert await db.one("SELECT id FROM audit_events WHERE action='codex.extensions.install'")
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'extension_other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    assert (await client.get(f"/api/codex/{other['id']}/extensions")).status_code == 200
    assert (await client.post(f"/api/codex/{other['id']}/extensions/defaults", headers=headers, json={'expectedRevision': installed.json()['revision']})).status_code == 403
    await db.query('INSERT INTO network_user_policies(owner_id,install_extensions) VALUES($1,false)', [admin['id']])
    count = len(calls)
    assert (await client.post(base + '/defaults', headers=headers, json={'expectedRevision': installed.json()['revision']})).status_code == 403
    assert len(calls) == count
    assert (await client.get(base)).json()['canManage'] is False


def test_dependency_contract_rejects_commands_and_unexpected_arguments():
    assert contract.validate({'action': 'resolve_dependencies'})
    with pytest.raises(ValueError):
        contract.validate({'action': 'resolve_dependencies', 'command': 'id'})


def test_dependency_status_uses_actual_capabilities(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    monkeypatch.setattr(dependencies, 'node_ready', lambda: False)
    monkeypatch.setattr(dependencies, 'browser_ready', lambda root: False)
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: False)
    installed = install(runtime)
    index = runtime.read_json(runtime.ROOT / 'index.json', {})
    index['skills'][0]['name'] = 'design-taste-frontend'
    result = runtime.status(index)
    assert result['installed'][0]['state'] == 'needs_dependency'
    assert len(result['installed'][0]['dependencies']) == 2
    monkeypatch.setattr(dependencies, 'node_ready', lambda: True)
    monkeypatch.setattr(dependencies, 'browser_ready', lambda root: True)
    assert not runtime.status(index)['installed'][0]['dependencies']
    index['skills'][0]['name'] = 'imagegen-frontend-web'
    assert runtime.status(index)['installed'][0]['state'] == 'needs_dependency'
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: True)
    assert not runtime.status(index)['installed'][0]['dependencies']
    index['skills'][0]['enabled'] = False
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: False)
    assert runtime.status(index)['installed'][0]['state'] == 'disabled'
    assert not runtime.status(index)['installed'][0]['dependencies']


def test_repair_start_is_idempotent_and_blocks_mutations(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    calls = []
    monkeypatch.setattr(dependencies.subprocess, 'Popen', lambda *args, **kwargs: calls.append((args, kwargs)))
    current = runtime.perform({'action': 'list'})
    first = runtime.perform({'action': 'resolve_dependencies'})
    second = runtime.perform({'action': 'resolve_dependencies'})
    assert first == second and len(calls) == 1
    assert first['dependencyRepair']['state'] == 'queued'
    assert calls[0][0][0][-1] == '--repair-dependencies'
    assert calls[0][1]['close_fds'] and calls[0][1]['start_new_session']
    with pytest.raises(ValueError, match='EXTENSIONS_REPAIR_BUSY'):
        runtime.perform({'action': 'install_many', 'sources': [source(archive())], 'expectedRevision': current['revision']})
    assert runtime.perform({'action': 'list'})['dependencyRepair']['state'] == 'queued'


def test_repair_preserves_partial_success_and_deduplicates(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    runtime.perform({'action': 'list'})
    monkeypatch.setattr(dependencies, 'node_ready', lambda: True)
    monkeypatch.setattr(dependencies, 'browser_ready', lambda: False)
    monkeypatch.setattr(dependencies, 'enable_browser', lambda: True)
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: False)
    calls = []
    monkeypatch.setattr(dependencies, 'run', lambda *args, **kwargs: (calls.append(args) or False, b'secret-upstream-body'))
    dependencies.repair(runtime.ROOT, [{'name': name, 'enabled': True} for name in
                                     ('imagegen-frontend-web', 'imagegen-frontend-mobile', 'design-taste-frontend')])
    result = dependencies.progress(runtime.ROOT)
    assert result['state'] == 'failed' and len(calls) == 1
    assert [step['state'] for step in result['steps']] == ['completed', 'completed', 'unresolved']
    assert 'secret-upstream-body' not in json.dumps(result)
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: True)
    dependencies.repair(runtime.ROOT, [{'name': 'imagegen-frontend-web', 'enabled': True}])
    assert dependencies.progress(runtime.ROOT)['state'] == 'completed'
    assert len(calls) == 1


def test_repair_stale_progress_and_spawn_failure(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    runtime.perform({'action': 'list'})
    dependencies.save(runtime.ROOT, {'state': 'running', 'updatedAt': 1, 'steps': [], 'message': 'old'})
    assert dependencies.progress(runtime.ROOT)['state'] == 'failed'
    def unavailable(*args, **kwargs):
        raise OSError('private path')
    monkeypatch.setattr(dependencies.subprocess, 'Popen', unavailable)
    assert dependencies.start(runtime.ROOT, Path('helper.py'))['state'] == 'failed'
    assert 'private path' not in (runtime.ROOT / 'dependency-repair.json').read_text()


def test_browser_and_node_checks_do_not_trust_presence(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    monkeypatch.setattr(dependencies.shutil, 'which', lambda name: dependencies.sys.executable)
    monkeypatch.setattr(dependencies, 'run', lambda *args, **kwargs: (True, b'v18.0.0'))
    assert not dependencies.node_ready()
    monkeypatch.setattr(dependencies, 'run', lambda *args, **kwargs: (True, b'v22.0.0'))
    assert dependencies.node_ready()
    monkeypatch.setattr(dependencies, 'run', lambda *args, **kwargs: (False, b''))
    assert not dependencies.browser_ready()


def test_dependency_subprocess_output_and_time_are_bounded(runtime):
    dependencies = runtime.dependencies_module
    success, output = dependencies.run([dependencies.sys.executable, '-c', 'print("ready")'])
    assert success and output == b'ready\n'
    assert dependencies.run([dependencies.sys.executable, '-c', 'print("x" * 70000)']) == (False, b'')
    assert dependencies.run([dependencies.sys.executable, '-c', 'import time;time.sleep(2)'], timeout=.05) == (False, b'')


def test_image_check_does_not_trust_only_exit_status(runtime, monkeypatch):
    dependencies = runtime.dependencies_module
    monkeypatch.setattr(dependencies, 'image_ready', lambda root: False)
    monkeypatch.setattr(dependencies, 'run', lambda *args, **kwargs: (True, b'{"ok":true}'))
    assert not dependencies.check_image(runtime.ROOT)


async def test_dependency_repair_route_authorizes_and_audits(app_client, runtime, monkeypatch):
    app, client, admin, password = app_client
    owner = str(admin['id'])
    base = f'/api/codex/{owner}/extensions/resolve-dependencies'
    calls = []
    class Host:
        async def call(self, payload):
            calls.append(payload)
            return {'ok': True, 'user_id': owner, 'extensions': {'dependencyRepair': {'state': 'queued', 'steps': [], 'message': 'queued'}}}
    app.state.worker.runtime = Host()
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    assert (await client.post(base, json={})).status_code == 403
    assert (await client.post(base, headers=headers, json={'command': 'id'})).status_code == 400
    response = await client.post(base, headers=headers, json={})
    assert response.status_code == 200 and response.json()['dependencyRepair']['state'] == 'queued'
    assert calls == [{'op': 'extensions', 'user_id': owner, 'extension': {'action': 'resolve_dependencies'}}]
    assert await app.state.db.one("SELECT id FROM audit_events WHERE action='codex.extensions.resolve_dependencies'")
    other = str(uuid4())
    assert (await client.post(f'/api/codex/{other}/extensions/resolve-dependencies', headers=headers, json={})).status_code == 403
    await app.state.db.query('INSERT INTO network_user_policies(owner_id,install_extensions) VALUES($1,false)', [owner])
    assert (await client.post(base, headers=headers, json={})).status_code == 403
    assert len(calls) == 1
