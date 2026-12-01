"""Published releases are pinned at submission and checked again at execution."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from backend import codex
from backend.runtime_client import RuntimeError
from deployment.codex import approved_versions as versions
from deployment.codex import packages

ROOT = Path(__file__).resolve().parents[1]


def test_platform_latest_never_queries_upstream(monkeypatch):
    monkeypatch.setattr(packages, 'fetch', lambda *_: pytest.fail('No network during release selection'))
    assert packages.resolve('latest') == versions.releases()['recommendedVersion']
    assert packages.resolve('0.164.0') == '0.164.0'
    for invalid in ['0.167.0', 'https://example.com/package', None, '0.166.0;id']:
        with pytest.raises(ValueError):
            packages.resolve(invalid)


@pytest.mark.parametrize('current,available', [('0.164.0', True), ('0.166.0', True), ('0.170.0', False), ('0.171.0', False), (None, False)])
def test_only_newer_published_recommendation_prompts_upgrade(monkeypatch, current, available):
    monkeypatch.setattr(versions, 'MANIFEST', ROOT/'deployment/codex/releases/0.170.0.json')
    assert packages.resolve('latest') == '0.170.0'
    status = versions.projection(current)
    assert status['upgradeAvailable'] is available
    assert status['versions'] == ['0.170.0', '0.166.0', '0.164.0']
    assert status['currentSupported'] == (current in status['versions'])


def test_manifest_fails_closed_on_duplicate_missing_or_unpublished_recommendation(tmp_path, monkeypatch):
    original = versions.releases()
    path = tmp_path/'approved-versions.json'
    monkeypatch.setattr(versions, 'MANIFEST', path)
    for changed in [dict(original, recommendedVersion='0.999.0'), dict(original, versions=[]),
                    dict(original, versions=original['versions']*2)]:
        path.write_text(json.dumps(changed))
        with pytest.raises(ValueError):
            versions.approved('latest', allow_latest=True)
    path.unlink()
    with pytest.raises(OSError):
        versions.projection('0.166.0')


def test_rejected_package_is_not_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, 'fetch', lambda *_: pytest.fail('Unpublished package must not be fetched'))
    with pytest.raises(ValueError):
        packages.download('0.167.0', tmp_path)


def test_worker_rejects_legacy_latest_and_revoked_version_before_host_calls():
    for value in ['latest', '0.167.0', None]:
        with pytest.raises(RuntimeError) as error:
            codex.job_version({'input': {'version': value}})
        assert error.value.code == ('CODEX_VERSION_NOT_APPROVED' if value == '0.167.0' else 'CODEX_VERSION_NOT_PINNED')


def test_worker_rechecks_published_manifest_after_submission(tmp_path, monkeypatch):
    manifest = versions.releases()
    path = tmp_path/'approved-versions.json'
    path.write_text(json.dumps({**manifest, 'recommendedVersion': '0.164.0',
                                'versions': [item for item in manifest['versions'] if item['version'] == '0.164.0']}))
    monkeypatch.setattr(versions, 'MANIFEST', path)
    with pytest.raises(RuntimeError) as error:
        codex.job_version({'input': {'version': '0.166.0'}})
    assert error.value.code == 'CODEX_VERSION_NOT_APPROVED'


@pytest.mark.parametrize('value', ['latest', '0.167.0'])
async def test_unapproved_job_stops_before_any_runtime_side_effect(value):
    async def forbidden(*_):
        pytest.fail('Unapproved job must not reach runtime')
    worker = SimpleNamespace(runtime=SimpleNamespace(call=forbidden), stage=forbidden, host=forbidden)
    with pytest.raises(RuntimeError):
        await codex.execute(worker, {'owner_id': str(uuid4()), 'kind': 'codex_upgrade', 'input': {'version': value}})


@pytest.mark.parametrize('other', [False, True])
def test_only_platform_cli_link_is_removed(tmp_path, monkeypatch, other):
    spec = importlib.util.spec_from_file_location('versions_runtime', ROOT/'deployment/codex/runtime_codex.py')
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    monkeypatch.setattr(native, 'ROOT', tmp_path)
    (tmp_path/'bin').mkdir()
    link = tmp_path/'bin/codex'
    link.symlink_to('/user/own/tool' if other else native.CLI)
    native.remove_user_cli()
    assert link.is_symlink() is other
    link.unlink(missing_ok=True)
    link.write_text('user-created executable')
    native.remove_user_cli()
    assert link.read_text() == 'user-created executable'


def host_controller(tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'codex_packages', packages)
    spec = importlib.util.spec_from_file_location('versions_host', ROOT/'deployment/codex/host_codex.py')
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    class Failure(Exception):
        pass
    def fail(code, _):
        raise Failure(code)
    calls = []
    class Controller:
        def load(self, owner):
            return {'user_id': owner, 'container_id': 'fixed-container'}
        def owned(self, _, kind, **kwargs):
            return {'State': {'Running': True}, 'Config': {'Labels': {'happynewmah.codex': '1'}}}
        docker = SimpleNamespace(run=lambda argv, data: (calls.append(argv) or 0,
             json.dumps({'ok': True, 'codex': {'running': True, 'version': argv[-2]}}).encode(), b''))
    container = SimpleNamespace(Controller=Controller, canonical_uuid=UUID, fail=fail)
    host.install(container)
    monkeypatch.setattr(host, 'CACHE', tmp_path)
    archive = tmp_path/'fixture.tgz'
    archive.write_bytes(b'fixture')
    monkeypatch.setattr(host, 'download', lambda version, cache: archive)
    return host, container.Controller(), Failure, calls


def test_host_rejects_unpublished_and_saved_revoked_plan(tmp_path, monkeypatch):
    host, controller, Failure, calls = host_controller(tmp_path, monkeypatch)
    owner, operation = str(uuid4()), str(uuid4())
    request = {'op': 'codex', 'user_id': owner, 'action': 'upgrade', 'operation_id': operation, 'version': '0.167.0'}
    with pytest.raises(Failure, match='codex_version_not_approved'):
        controller.validate_request(request)
    request['version'] = 'latest'
    (tmp_path/(operation + '.json')).write_text(json.dumps({'owner': owner, 'requested': 'latest', 'version': '0.167.0'}))
    with pytest.raises(Failure, match='codex_version_not_approved'):
        controller.dispatch(request)
    assert not calls


def test_host_keeps_legacy_latest_plan_pinned_and_accepts_same_explicit_version(tmp_path, monkeypatch):
    _, controller, _, calls = host_controller(tmp_path, monkeypatch)
    owner, operation = str(uuid4()), str(uuid4())
    (tmp_path/(operation + '.json')).write_text(json.dumps({'owner': owner, 'requested': 'latest', 'version': '0.164.0'}))
    request = {'op': 'codex', 'user_id': owner, 'action': 'upgrade', 'operation_id': operation, 'version': 'latest'}
    assert controller.dispatch(request)['codex']['version'] == '0.164.0'
    assert calls[-1][-2] == '0.164.0'
    assert controller.dispatch(dict(request, version='0.164.0'))['codex']['version'] == '0.164.0'


async def login_headers(client, admin, password):
    response = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'},
                                json={'username': admin['username'], 'password': password})
    return {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': response.json()['csrfToken'], 'Idempotency-Key': str(uuid4())}


@pytest.mark.parametrize('action', ['initialize', 'upgrade'])
async def test_submission_pins_version_and_idempotency_survives_recommendation_change(app_client, monkeypatch, action):
    app, client, admin, password = app_client
    headers = await login_headers(client, admin, password)
    path = f"/api/codex/{admin['id']}/{action}"
    body = {'version': 'latest'} if action == 'upgrade' else {}
    response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    operation = response.json()['operation']['id']
    row = await app.state.db.one('SELECT input FROM operations WHERE id=$1', [operation])
    assert row['input']['version'] == versions.releases()['recommendedVersion']
    monkeypatch.setattr(versions, 'approved', lambda *_args, **_kwargs: pytest.fail('Replay must not reselect version'))
    replay = await client.post(path, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()['replayed']
    assert replay.json()['operation']['id'] == operation


async def test_api_rejects_unpublished_even_for_administrator(app_client):
    app, client, admin, password = app_client
    headers = await login_headers(client, admin, password)
    response = await client.post(f"/api/codex/{admin['id']}/upgrade", headers=headers, json={'version': '0.167.0'})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'CODEX_VERSION_NOT_APPROVED'
    assert not await app.state.db.one("SELECT id FROM operations WHERE kind='codex_upgrade'")


async def test_broken_release_manifest_does_not_hide_running_service_status(app_client, monkeypatch):
    app, client, admin, password = app_client
    owner = str(admin['id'])
    async def runtime(payload):
        if payload['op'] == 'list_users':
            return {'users': [{'user_id': owner, 'state': 'ready', 'container_id': 'fixed'}]}
        if payload['op'] == 'status_user':
            return {'user_id': owner, 'state': 'ready', 'container_id': 'fixed', 'container_present': True,
                    'running': True, 'volume_present': True}
        if payload['op'] == 'codex':
            return {'user_id': owner, 'codex': {'running': True, 'version': '0.166.0'}}
        raise AssertionError(payload)
    app.state.worker.runtime = SimpleNamespace(call=runtime)
    def unavailable(_):
        raise ValueError('manifest broken')
    monkeypatch.setattr(versions, 'projection', unavailable)
    await login_headers(client, admin, password)
    response = await client.get(f'/api/codex/{owner}/status')
    assert response.status_code == 200, response.text
    status = response.json()['codex']
    assert status['running'] is True and status['version'] == '0.166.0'
    assert status['releases'] is None and status['releasesError'] == 'CODEX_RELEASES_UNAVAILABLE'
