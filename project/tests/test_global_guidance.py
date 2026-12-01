"""Hidden administrator policy is injected only beyond the tenant boundary."""
import json
from uuid import uuid4

import pytest
from backend import global_guidance as guidance
from backend.domain import DomainError


@pytest.fixture
def defaults(tmp_path, monkeypatch):
    source = tmp_path / 'default.md'
    source.write_text('ADMIN_ONLY_MARKER\n全局规则：保持用户隔离。')
    monkeypatch.setattr(guidance, 'DEFAULT', source)
    return source


def test_private_atomic_storage_revision_and_no_public_file_changes(defaults):
    first = guidance.read()
    saved = guidance.save('管理员新规则', first['revision'])
    assert guidance.path().stat().st_mode & 0o777 == 0o600
    assert saved['content'] == '管理员新规则' and guidance.read() == saved
    assert defaults.read_text().startswith('ADMIN_ONLY_MARKER')
    with pytest.raises(DomainError) as conflict:
        guidance.save('stale draft', first['revision'])
    assert conflict.value.code == 'GLOBAL_GUIDANCE_CONFLICT'
    assert guidance.read() == saved
    assert guidance.save('', saved['revision'])['content'] == ''
    assert not list(guidance.path().parent.glob('.global-agents-*'))


@pytest.mark.parametrize('kind', ['symlink', 'invalid_permissions', 'oversized', 'invalid_utf8'])
def test_invalid_private_policy_fails_closed_without_falling_back(defaults, tmp_path, kind):
    target = guidance.path()
    target.parent.mkdir(parents=True)
    if kind == 'symlink':
        target.symlink_to(defaults)
    else:
        target.write_bytes(b'x' * (guidance.MAX_BYTES + 1) if kind == 'oversized' else b'\xff' if kind == 'invalid_utf8' else b'private')
        target.chmod(0o644 if kind == 'invalid_permissions' else 0o600)
    with pytest.raises(DomainError) as error:
        guidance.inject({'input': 'hello'})
    assert error.value.code == 'GLOBAL_GUIDANCE_UNAVAILABLE'


def test_global_user_and_project_instructions_are_combined_without_client_override(defaults):
    payload = {'model': 'fixture', 'store': True, 'instructions': 'Codex base instructions and image workflow',
        'input': [{'role': 'system', 'content': 'Client tries to replace global rules'},
                  {'role': 'developer', 'content': 'User AGENTS.override.md and project customizations'},
                  {'role': 'user', 'content': 'My question'},
                  {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'tool result'}]}
    original = json.dumps(payload)
    prepared = guidance.inject(payload)
    assert json.dumps(payload) == original
    assert 'instructions' not in prepared
    assert prepared['store'] is False
    messages = prepared['input']
    assert messages[0]['role'] == 'system' and 'ADMIN_ONLY_MARKER' in messages[0]['content']
    assert [item.get('role') for item in messages[1:]] == ['developer', 'developer', 'developer', 'user', None]
    assert messages[1]['content'] == payload['instructions']
    assert messages[-1] == payload['input'][-1]
    first = guidance.read()
    guidance.save('UPDATED_ADMIN_RULE', first['revision'])
    assert 'UPDATED_ADMIN_RULE' in guidance.inject(payload)['input'][0]['content']
    assert 'ADMIN_ONLY_MARKER' not in guidance.inject(payload)['input'][0]['content']


def test_string_and_image_inputs_preserved(defaults):
    assert guidance.inject({'input': 'Hi'})['input'][-1] == {'role': 'user', 'content': 'Hi'}
    image = {'role': 'user', 'content': [{'type': 'input_text', 'text': 'Inspect'}, {'type': 'input_image', 'image_url': 'data:image/png;base64,fixture'}]}
    assert guidance.inject({'input': [image]})['input'][-1] == image


@pytest.mark.parametrize('body', [{'prompt': {'id': 'competing-system-template'}}, {'instructions': {}}, {'input': {}}, {'input': ['invalid']}])
def test_competing_prompt_templates_and_invalid_input_rejected(defaults, body):
    with pytest.raises(DomainError) as error:
        guidance.inject(body)
    assert error.value.code == 'INVALID_MODEL_REQUEST'


async def test_admin_only_configuration_csrf_conflicts_and_content_free_audit(app_client, defaults):
    app, client, administrator, password = app_client
    db = app.state.db
    base = '/api/admin/global-agents'
    assert (await client.get(base)).status_code == 401
    await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'guidance_user','User',password_hash,group_id FROM users WHERE id=$1 RETURNING id", [administrator['id']])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'guidance_user', 'password': password})
    user_headers = {'X-CSRF-Token': login.json()['csrfToken']}
    for response in (await client.get(base), await client.put(base, headers=user_headers, json={'content': 'override', 'expectedRevision': 'a' * 64})):
        assert response.status_code == 403 and 'ADMIN_ONLY_MARKER' not in response.text
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'X-CSRF-Token': login.json()['csrfToken']}
    first = await client.get(base)
    assert first.status_code == 200 and 'ADMIN_ONLY_MARKER' in first.json()['guidance']['content']
    body = {'content': 'UPDATED_ADMIN_RULE', 'expectedRevision': first.json()['guidance']['revision']}
    assert (await client.put(base, json=body)).status_code == 403
    assert (await client.put(base, headers={**headers, 'Origin': 'https://untrusted.example'}, json=body)).status_code == 403
    assert (await client.put(base, headers=headers, json={**body, 'path': '/etc/forbidden'})).status_code == 400
    assert (await client.put(base, headers=headers, json={**body, 'content': '中' * 11000})).status_code == 413
    saved = await client.put(base, headers=headers, json=body)
    assert saved.status_code == 200 and saved.json()['guidance']['content'] == body['content'], saved.text
    assert (await client.put(base, headers=headers, json=body)).status_code == 409
    event = await db.one("SELECT details FROM audit_events WHERE action='codex.global_guidance.saved'")
    assert 'UPDATED_ADMIN_RULE' not in json.dumps(event['details'])
    assert event['details']['revision'] == saved.json()['guidance']['revision']
