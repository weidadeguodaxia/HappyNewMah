"""Personal instructions: real filesystem boundaries and isolated API ownership."""
import base64
import importlib.machinery
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from backend.runtime_client import RuntimeClient, RuntimeError
from deployment.codex.personalization_contract import validate, MAX_BYTES

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def helper(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader('personalization_helper', str(ROOT / 'codex/bin/hnm-personalization'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    home = tmp_path / 'home/.codex'
    home.mkdir(parents=True)
    shared = tmp_path / 'shared.md'
    shared.write_text('公共默认指引\n')
    monkeypatch.setattr(module, 'HOME', home)
    monkeypatch.setattr(module, 'SHARED', shared)
    return module


def save(content, revision):
    return {'action': 'save', 'contentBase64': base64.b64encode(content.encode()).decode(), 'expectedRevision': revision}


def test_save_replaces_reference_without_changing_shared_or_credentials(helper):
    path = helper.HOME / 'AGENTS.md'
    path.symlink_to(helper.SHARED)
    for name in ('config.toml', 'auth.json'):
        (helper.HOME / name).write_text('unchanged')
    first = helper.perform({'action': 'read'})
    assert first['source'] == 'missing' and first['content'] == ''
    assert '公共默认指引' not in json.dumps(first, ensure_ascii=False)
    result = helper.perform(save('请用中文回答。\n', first['revision']))
    assert result['source'] == 'personal' and result['content'] == '请用中文回答。\n'
    assert not path.is_symlink() and path.stat().st_mode & 0o777 == 0o600
    assert helper.SHARED.read_text() == '公共默认指引\n'
    assert all((helper.HOME / name).read_text() == 'unchanged' for name in ('config.toml', 'auth.json'))
    assert not list(helper.HOME.glob('.agents-*'))
    # Re-reading emulates a new helper process after reconnect or reload.
    assert helper.perform({'action': 'read'}) == result


def test_missing_empty_override_and_concurrent_edits(helper):
    first = helper.perform({'action': 'read'})
    assert first['source'] == 'missing' and first['content'] == ''
    (helper.HOME / 'AGENTS.override.md').write_text('override')
    with pytest.raises(ValueError, match='CONFLICT'):
        helper.perform(save('stale', first['revision']))
    current = helper.perform({'action': 'read'})
    assert current['overridePresent']
    helper.perform(save('personal', current['revision']))
    (helper.HOME / 'AGENTS.md').write_text('changed by Codex')
    with pytest.raises(ValueError, match='CONFLICT'):
        helper.perform(save('must not overwrite', current['revision']))
    assert (helper.HOME / 'AGENTS.md').read_text() == 'changed by Codex'
    current = helper.perform({'action': 'read'})
    assert helper.perform(save('', current['revision']))['content'] == ''


@pytest.mark.parametrize('kind', ['file_link', 'directory_link', 'fifo', 'lock_link'])
def test_unsafe_paths_cannot_read_or_modify_other_files(helper, tmp_path, kind):
    protected = tmp_path / 'protected'
    protected.write_text('private')
    path = helper.HOME / 'AGENTS.md'
    if kind == 'file_link':
        path.symlink_to(protected)
    elif kind == 'directory_link':
        original = helper.HOME
        target = tmp_path / 'elsewhere'
        original.rename(target)
        original.symlink_to(target, target_is_directory=True)
    elif kind == 'fifo':
        helper.os.mkfifo(path)
    else:
        (helper.HOME / '.personalization.lock').symlink_to(protected)
    with pytest.raises((ValueError, OSError)):
        helper.perform({'action': 'read'})
    assert protected.read_text() == 'private'


@pytest.mark.parametrize('content', ['x' * 8192, '中' * 2730 + 'ab'])
def test_utf8_size_and_wire_bounds(helper, content):
    current = helper.perform({'action': 'read'})
    assert MAX_BYTES == 8192 and len(content.encode('utf-8')) == MAX_BYTES
    value = save(content, current['revision'])
    validate(value)
    assert len(json.dumps({'op': 'codex_personalization', 'user_id': str(uuid4()), 'personalization': value}).encode()) < 65536
    assert helper.perform(value)['content'] == content
    with pytest.raises(ValueError, match='TOO_LARGE'):
        validate(save('中' * (MAX_BYTES // 3 + 1), current['revision']))
    with pytest.raises(ValueError, match='TOO_LARGE'):
        helper.perform(save('x' * (MAX_BYTES + 1), current['revision']))


def test_existing_larger_personal_file_can_be_read_and_shortened(helper):
    path = helper.HOME / 'AGENTS.md'
    path.write_text('x' * 9000)
    current = helper.perform({'action': 'read'})
    assert len(current['content']) == 9000 and current['maxBytes'] == 8192
    with pytest.raises(ValueError, match='TOO_LARGE'):
        helper.perform(save(current['content'], current['revision']))
    assert path.read_text() == current['content']
    assert helper.perform(save('shortened', current['revision']))['content'] == 'shortened'


@pytest.mark.parametrize('value', [
    {'action': 'read', 'path': '/etc/passwd'},
    {'action': 'save', 'contentBase64': '', 'expectedRevision': 'bad'},
    {'action': 'save', 'contentBase64': '!!!', 'expectedRevision': 'a' * 64},
    {'action': 'save', 'contentBase64': 'AA==', 'expectedRevision': 'a' * 64},
    {'action': 'save', 'contentBase64': '/w==', 'expectedRevision': 'a' * 64},
])
async def test_transport_rejects_invalid_personalization_before_socket(value):
    with pytest.raises(RuntimeError) as error:
        await RuntimeClient('/missing.sock').call({'op': 'codex_personalization', 'user_id': str(uuid4()), 'personalization': value})
    assert error.value.code == 'INVALID_RUNTIME_TARGET'


def test_host_uses_owned_container_fixed_helper_and_tenant_uid(helper, monkeypatch):
    import sys
    from types import SimpleNamespace
    from uuid import UUID
    from deployment.codex import packages, personalization_contract
    monkeypatch.setitem(sys.modules, 'codex_packages', packages)
    monkeypatch.setitem(sys.modules, 'codex_personalization_contract', personalization_contract)
    spec = importlib.util.spec_from_file_location('personalization_host', ROOT / 'deployment/codex/host_codex.py')
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    class Failure(Exception):
        pass
    def fail(code, message):
        raise Failure(code)
    checks, calls = [], []
    class Controller:
        def load(self, owner):
            return {'user_id': owner, 'container_id': 'owned-container'}
        def owned(self, rec, kind):
            checks.append(kind)
            return {'State': {'Running': True}, 'Config': {'Labels': {'happynewmah.codex': '1'}}}
        def execute(self, argv, raw):
            calls.append(argv)
            return 0, json.dumps({'ok': True, 'personalization': helper.perform(json.loads(raw))}).encode(), b''
        @property
        def docker(self):
            return SimpleNamespace(run=self.execute)
    module = SimpleNamespace(Controller=Controller, canonical_uuid=UUID, fail=fail)
    host.install(module)
    controller = module.Controller()
    request = {'op': 'codex_personalization', 'user_id': str(uuid4()), 'personalization': {'action': 'read'}}
    result = controller.dispatch(controller.validate_request(request))
    assert result['user_id'] == request['user_id'] and result['personalization']['source'] == 'missing'
    assert checks == ['volume', 'container']
    assert calls == [['exec', '-i', '--user', '10000:10000', 'owned-container', '/usr/local/bin/python', '-I', '-B', '/etc/codex/bin/hnm-personalization']]
    with pytest.raises(Failure, match='invalid_request'):
        controller.validate_request({**request, 'command': 'anything'})


async def test_api_owner_csrf_revision_permissions_and_audit(app_client, helper):
    app, client, admin, password = app_client
    db = app.state.db
    owner = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'personal_owner','Owner',password_hash,group_id FROM users WHERE id=$1 RETURNING *", [admin['id']])
    calls = []
    class Runtime:
        async def call(self, value):
            calls.append(value)
            assert value['user_id'] == str(owner['id'])
            try:
                state = helper.perform(value['personalization'])
            except ValueError as error:
                raise RuntimeError('HOST_' + str(error)) from None
            return {'user_id': value['user_id'], 'personalization': state}
    app.state.worker.runtime = Runtime()
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'personal_owner', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken']}
    base = f"/api/codex/{owner['id']}/personalization"
    (helper.HOME / 'AGENTS.md').write_text('x' * 9000)
    first = await client.get(base)
    assert first.status_code == 200 and first.json()['canEdit'], first.text
    assert first.json()['maxBytes'] == 8192
    assert len(first.json()['personalization']['content']) == 9000
    revision = first.json()['personalization']['revision']
    body = {'content': '用中文回答', 'expectedRevision': revision}
    count = len(calls)
    oversized = await client.put(base, headers=headers, json={**body, 'content': 'x' * 8193})
    assert oversized.status_code == 413 and '8192' in oversized.json()['error']['message']
    assert len(calls) == count
    assert (await client.put(base, json=body)).status_code == 403
    assert (await client.put(base, headers={**headers, 'Origin': 'https://untrusted.example'}, json=body)).status_code == 403
    assert (await client.get(f"/api/codex/{admin['id']}/personalization")).status_code == 403
    assert (await client.put(base, headers=headers, json={**body, 'path': '/etc/passwd'})).status_code == 400
    invalid_text = json.dumps({**body, 'content': '\ud800'})
    assert (await client.put(base, headers={**headers, 'Content-Type': 'application/json'}, content=invalid_text)).status_code == 400
    result = await client.put(base, headers=headers, json=body)
    assert result.status_code == 200 and result.json()['personalization']['content'] == body['content'], result.text
    assert (await client.put(base, headers=headers, json=body)).status_code == 409
    event = await db.one("SELECT details FROM audit_events WHERE action='codex.personalization.saved' AND target_id=$1", [str(owner['id'])])
    assert 'content' not in event['details'] and event['details']['revision'] == result.json()['personalization']['revision']
    await db.query("UPDATE user_groups SET permissions=permissions || '{\"editProfile\":false}'::jsonb WHERE id=$1", [owner['group_id']])
    assert not (await client.get(base)).json()['canEdit']
    assert (await client.put(base, headers=headers, json=body)).status_code == 403
    # Admin may inspect another user but cannot write their personal instructions.
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    admin_headers = {'X-CSRF-Token': login.json()['csrfToken']}
    assert not (await client.get(base)).json()['canEdit']
    assert (await client.put(base, headers=admin_headers, json=body)).status_code == 403


async def test_cross_owner_host_response_is_rejected(app_client):
    app, client, admin, password = app_client
    class Runtime:
        async def call(self, value):
            return {'user_id': str(uuid4()), 'personalization': {'content': 'private', 'source': 'personal', 'revision': 'a' * 64, 'overridePresent': False}}
    app.state.worker.runtime = Runtime()
    await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    response = await client.get(f"/api/codex/{admin['id']}/personalization")
    assert response.status_code == 503 and 'private' not in response.text
