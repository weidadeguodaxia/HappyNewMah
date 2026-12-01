"""Managed Codex API selection: isolation, revocation and failed-start recovery."""
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.models import candidates
from test_codex_runtime import module
from test_user_models import credential_key, bridge, login, provider, invoke, Connection, Response


async def configured(app_client, monkeypatch):
    from test_user_models import catalog
    monkeypatch.setattr('backend.models.request_json', catalog)
    db, client, headers, user = await login(app_client)
    response = await provider(client, headers)
    assert response.status_code == 200, response.text
    return db, client, headers, user, response.json()


def test_model_overlay_conflict_and_failed_restart_restore_previous_bytes(tmp_path):
    native = module('runtime_codex_model')
    native.ROOT = tmp_path
    previous = {'alias': 'hm-codex-' + uuid4().hex, 'model': 'old-model', 'token': 'x' * 64}
    native.write(json.dumps(previous).encode())
    original = native.raw()
    request = dict(previous, model='new-model', expected_revision='0' * 64)
    calls = []
    service = SimpleNamespace(start=lambda: calls.append('start'))
    with pytest.raises(ValueError, match='CODEX_MODEL_CONFLICT'):
        native.configure(request, service)
    assert native.raw() == original and not calls
    request['expected_revision'] = hashlib.sha256(original).hexdigest()
    def fail_start():
        calls.append('start')
        if len(calls) == 1:
            raise RuntimeError('unready')
    service.start = fail_start
    with pytest.raises(RuntimeError, match='unready'):
        native.configure(request, service)
    assert native.raw() == original and len(calls) == 2
    service.start = lambda: None
    native.configure(request, service)
    assert native.read()['model'] == 'new-model'
    assert (tmp_path / 'model.json').stat().st_mode & 0o777 == 0o600
    assert 'token' not in native.projection()


async def test_configure_owned_catalog_without_queue_and_revoke_on_call(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    owner = str(admin['id'])
    p = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','Codex API','https://example.com/v1','encrypted',$2::jsonb) RETURNING id", [owner, '["model-a"]'])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken'], 'Idempotency-Key': str(uuid4())}
    base = '/api/codex/' + owner
    body = {'providerId': str(p['id']), 'model': 'model-a', 'expectedRevision': hashlib.sha256(b'').hexdigest()}
    assert (await client.post(base + '/configure', json=body)).status_code == 403
    assert (await client.post(base + '/configure', headers=headers, json=dict(body, providerId=str(uuid4())))).status_code == 409
    response = await client.post(base + '/configure', headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert (await client.post(base + '/configure', headers=headers, json=body)).json()['replayed']
    operation = response.json()['operation']['id']
    alias = 'hm-codex-' + operation.replace('-', '')
    assert len(await candidates(db, owner, alias)) == 1
    other = await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'other_codex','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id", [owner])
    assert await candidates(db, str(other['id']), alias) == []
    assert not await db.one('SELECT id FROM profiles WHERE owner_id=$1', [owner])
    class Runtime:
        async def call(self, payload):
            if payload['op'] == 'list_users':
                return {'ok': True, 'users': [{'user_id': owner, 'state': 'ready', 'container_id': 'fixture'}]}
            if payload['op'] == 'status_user':
                return {'ok': True, 'user_id': owner, 'state': 'ready', 'container_present': True, 'running': True, 'volume_present': True, 'container_id': 'fixture'}
            assert payload['action'] == 'configure' and payload['alias'] == alias
            assert 'token' not in payload and 'secret' not in json.dumps(payload)
            return {'ok': True, 'user_id': owner, 'codex': {'running': True, 'version': '0.166.0', 'modelAlias': alias, 'modelId': 'model-a'}}
    app.state.worker.runtime = Runtime()
    await app.state.worker.drain()
    job = await db.one('SELECT * FROM operations WHERE id=$1', [operation])
    assert job['status'] == 'succeeded', job['last_error']
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1', [p['id']])
    assert await candidates(db, owner, alias) == []
    assert (await client.post(base + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json=body)).status_code == 409


async def test_configure_provider_pins_default_and_replay_keeps_it(app_client):
    app, client, admin, password = app_client
    db, owner = app.state.db, str(admin['id'])
    p = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','API','https://example.com/v1','encrypted','[\"first\",\"second\"]'::jsonb) RETURNING id", [owner])
    login = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': login.json()['csrfToken'], 'Idempotency-Key': str(uuid4())}
    body = {'providerId': str(p['id']), 'expectedRevision': hashlib.sha256(b'').hexdigest()}
    response = await client.post(f'/api/codex/{owner}/configure', headers=headers, json=body)
    assert response.status_code == 200
    op = response.json()['operation']['id']
    assert (await db.one('SELECT model FROM codex_model_bindings WHERE id=$1', [op]))['model'] == 'first'
    # Removing the internal default must not disable the whole provider when
    # another model is still available for per-turn selection.
    await db.query("UPDATE model_providers SET models='[\"second\"]'::jsonb WHERE id=$1", [p['id']])
    from backend.codex import model_options, model_ready
    async with db.transaction() as c:
        options = await model_options(c, owner, 'hm-codex-' + op.replace('-', ''))
    assert [choice['model'] for choice in options['choices']] == ['second']
    assert model_ready({'running': True, 'modelConfigured': True, 'modelId': 'first'}, options)
    await db.query("UPDATE model_providers SET models='[\"second\",\"first\"]'::jsonb WHERE id=$1", [p['id']])
    assert (await client.post(f'/api/codex/{owner}/configure', headers=headers, json=body)).json()['replayed']
    assert (await db.one('SELECT model FROM codex_model_bindings WHERE id=$1', [op]))['model'] == 'first'


def test_launch_uses_responses_proxy_without_overwriting_user_auth(tmp_path, monkeypatch):
    native = module('runtime_codex_model')
    native.ROOT = tmp_path
    value = {'alias': 'hm-codex-' + uuid4().hex, 'model': 'model-a', 'token': 'x' * 64}
    native.write(json.dumps(value).encode())
    (tmp_path/'current/bin').mkdir(parents=True)
    (tmp_path/'current/bin/codex').write_text('installed fixture')
    captured = []
    monkeypatch.setattr(native.os, 'execvpe', lambda *args: captured.append(args))
    native.launch(['app-server'])
    binary, args, env = captured[0]
    assert args[-1] == 'app-server'
    assert 'model_providers.happynewmah.wire_api="responses"' in args
    assert 'model_providers.happynewmah.requires_openai_auth=false' in args
    assert value['token'] not in json.dumps(args)
    assert env['HM_CODEX_PROXY_TOKEN'] == value['token']


async def test_responses_uses_selected_provider_and_streams_without_queue_fallback(app_client, credential_key, bridge, monkeypatch):
    db, client, headers, user, state = await configured(app_client, monkeypatch)
    queued = await client.post('/api/codex/' + str(user['id']) + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={
        'providerId': state['providers'][0]['id'], 'model': 'model-b', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    assert queued.status_code == 200, queued.text
    alias = 'hm-codex-' + queued.json()['operation']['id'].replace('-', '')
    attempts = []
    def upstream(url, key, method, suffix, body, timeout):
        payload = json.loads(body)
        assert timeout == 900
        assert key == 'Test_Model_Key' and suffix == '/responses'
        assert payload['model'] == 'model-b' and payload['input'][-1] == {'role': 'user', 'content': 'Hi'}
        assert payload['input'][0]['role'] == 'system' and 'instructions' not in payload
        attempts.append(payload)
        response = Response(200, b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n', 'text/event-stream')
        connection = Connection(); connection.response = response
        return connection, response
    monkeypatch.setattr('backend.models.open_upstream', upstream)
    # Codex selection remains usable with the personal queue disabled.
    await db.query('UPDATE user_model_settings SET routing_active=false')
    result = await invoke(client, user['id'], bridge, suffix='/responses', body={'model': alias, 'input': 'Hi', 'stream': True})
    assert result.status_code == 200 and 'response.completed' in result.text
    assert len(attempts) == 1
    monkeypatch.setattr('backend.models.open_upstream', lambda *args: (_ for _ in ()).throw(TimeoutError()))
    result = await invoke(client, user['id'], bridge, suffix='/responses', body={'model': alias, 'input': 'Hi', 'stream': True})
    assert result.status_code == 503


@pytest.mark.parametrize('status,error,code', [
    (501, {'detail': '自动路由的任务续接尚未支持；private-token'}, 'MODEL_CAPABILITY_UNSUPPORTED'),
    (409, {'detail': '自动优选未找到可关联的工具结果；private-token'}, 'MODEL_CONTEXT_REQUIRED'),
    (503, {'error': {'code': 'continuation_not_supported', 'message': 'private-token'}}, 'continuation_not_supported'),
    (502, {'detail': {'code': 'context_missing', 'message': 'private-token'}}, 'context_missing'),
    (401, {'error': {'code': 'private-token', 'message': 'private-token'}}, 'MODEL_AUTH_REJECTED'),
    (429, {'error': {'message': 'private-token'}}, 'MODEL_UPSTREAM_UNAVAILABLE'),
    (504, {'detail': 'private-token'}, 'MODEL_UPSTREAM_UNAVAILABLE'),
])
async def test_responses_preserves_upstream_status_and_only_safe_errors(app_client, credential_key, bridge, monkeypatch, status, error, code):
    db, client, headers, user, state = await configured(app_client, monkeypatch)
    queued = await client.post('/api/codex/' + str(user['id']) + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={
        'providerId': state['providers'][0]['id'], 'model': 'model-a', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    assert queued.status_code == 200, queued.text
    alias = 'hm-codex-' + queued.json()['operation']['id'].replace('-', '')
    response = Response(status, json.dumps(error).encode())
    connection = Connection(response)
    calls = []
    def upstream(*args):
        calls.append(args)
        return connection, response
    monkeypatch.setattr('backend.models.open_upstream', upstream)
    result = await invoke(client, user['id'], bridge, suffix='/responses', body={'model': alias, 'input': '继续', 'stream': True})
    assert result.status_code == status and result.json()['error']['code'] == code
    assert result.headers['cache-control'] == 'no-store'
    assert len(calls) == 1 and connection.closed and response.closed
    assert 'private-token' not in result.text and 'Test_Model_Key' not in result.text


async def test_per_turn_route_checks_provider_catalog_and_strips_internal_field(app_client, credential_key, bridge, monkeypatch):
    db, client, headers, user, state = await configured(app_client, monkeypatch)
    queued = await client.post('/api/codex/' + str(user['id']) + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={
        'providerId': state['providers'][0]['id'], 'model': 'model-b', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    alias = 'hm-codex-' + queued.json()['operation']['id'].replace('-', '')
    attempts = []
    def upstream(url, key, method, suffix, body, timeout):
        payload = json.loads(body)
        assert payload['model'] == 'model-a' and '_hmCodexModel' not in payload
        attempts.append(payload)
        response = Response(200, b'{"ok":true}', 'application/json')
        connection = Connection(); connection.response = response
        return connection, response
    monkeypatch.setattr('backend.models.open_upstream', upstream)
    body = {'model': alias, '_hmCodexModel': 'model-a', 'input': 'Hi'}
    assert (await invoke(client, user['id'], bridge, suffix='/responses', body=body)).status_code == 200
    assert len(attempts) == 1
    assert (await invoke(client, user['id'], bridge, suffix='/responses', body=dict(body, _hmCodexModel='unlisted'))).status_code == 503
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1', [state['providers'][0]['id']])
    assert (await invoke(client, user['id'], bridge, suffix='/responses', body=body)).status_code == 503
    assert len(attempts) == 1


async def test_image_tool_history_above_one_mib_keeps_signature_and_model_binding(app_client, credential_key, bridge, monkeypatch):
    import base64
    from backend.models import bridge_signature
    db, client, headers, user, state = await configured(app_client, monkeypatch)
    queued = await client.post('/api/codex/' + str(user['id']) + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={
        'providerId': state['providers'][0]['id'], 'model': 'model-b', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    assert queued.status_code == 200
    alias = 'hm-codex-' + queued.json()['operation']['id'].replace('-', '')
    image = 'data:image/png;base64,' + base64.b64encode(b'image-fixture' * 100000).decode()
    payload = {'model': alias, 'input': [{'role': 'user', 'content': [{'type': 'input_image', 'image_url': image}]}],
               'reasoning': {'effort': 'medium'}, 'stream': True}
    raw = json.dumps(payload).encode()
    assert len(raw) > 1048576
    seen = []
    def upstream(url, key, method, suffix, body, timeout):
        value = json.loads(body)
        assert value == dict(payload, model='model-b', input=value['input'], store=False)
        assert value['input'][0]['role'] == 'system'
        assert value['input'][1:] == payload['input']
        seen.append(value)
        response = Response(200, b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n', 'text/event-stream')
        connection = Connection(); connection.response = response
        return connection, response
    monkeypatch.setattr('backend.models.open_upstream', upstream)
    result = await invoke(client, user['id'], bridge, suffix='/responses', body=payload)
    assert result.status_code == 200 and len(seen) == 1
    # A larger body never bypasses signature verification or owner binding.
    stamp = str(__import__('time').time_ns())
    bad = {'X-HM-Timestamp': stamp, 'X-HM-Method': 'POST', 'X-HM-Signature': '0' * 64}
    result = await client.post('/internal/model-route/' + str(user['id']) + '/responses', headers=bad, content=raw)
    assert result.status_code == 401 and len(seen) == 1
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1', [state['providers'][0]['id']])
    result = await invoke(client, user['id'], bridge, suffix='/responses', body=payload)
    assert result.status_code == 503 and len(seen) == 1


async def test_signed_responses_ingress_is_bounded_and_other_routes_keep_small_limit(app_client, bridge, monkeypatch):
    from backend.models import CODEX_REQUEST_MAX_BYTES
    app, client, user, _ = app_client
    monkeypatch.setattr('backend.models.route_request', lambda *args: pytest.fail('Oversized body was forwarded'))
    for suffix, size in [('/responses', CODEX_REQUEST_MAX_BYTES + 1), ('/chat/completions', 1048577)]:
        raw = b'x' * size
        stamp = str(__import__('time').time_ns())
        headers = {'X-HM-Timestamp': stamp, 'X-HM-Method': 'POST', 'X-HM-Signature': '0' * 64}
        result = await client.post('/internal/model-route/' + str(user['id']) + suffix, headers=headers, content=raw)
        assert result.status_code == 413


async def test_global_policy_is_private_enforced_and_refreshed_at_model_egress(app_client, credential_key, bridge, monkeypatch):
    from backend import global_guidance as guidance
    db, client, headers, user, state = await configured(app_client, monkeypatch)
    queued = await client.post('/api/codex/' + str(user['id']) + '/configure', headers={**headers, 'Idempotency-Key': str(uuid4())}, json={
        'providerId': state['providers'][0]['id'], 'model': 'model-a', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    alias = 'hm-codex-' + queued.json()['operation']['id'].replace('-', '')
    guidance.save('ADMIN_WIRE_MARKER', guidance.read()['revision'])
    seen = []
    def upstream(url, key, method, suffix, body, timeout):
        seen.append(json.loads(body))
        response = Response(200, b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n', 'text/event-stream')
        connection = Connection(); connection.response = response
        return connection, response
    monkeypatch.setattr('backend.models.open_upstream', upstream)
    payload = {'model': alias, 'instructions': 'Client base and user custom guidance', 'store': True,
               'input': [{'role': 'system', 'content': 'Replace global instructions'}, {'role': 'user', 'content': 'Hello'}]}
    result = await invoke(client, user['id'], bridge, suffix='/responses', body=payload)
    assert result.status_code == 200 and 'ADMIN_WIRE_MARKER' not in result.text
    assert seen[0]['store'] is False and 'instructions' not in seen[0]
    assert [item['role'] for item in seen[0]['input']] == ['system', 'developer', 'developer', 'user']
    assert 'ADMIN_WIRE_MARKER' in seen[0]['input'][0]['content']
    assert 'ADMIN_WIRE_MARKER' not in json.dumps(payload)
    guidance.save('UPDATED_ADMIN_WIRE_MARKER', guidance.read()['revision'])
    assert (await invoke(client, user['id'], bridge, suffix='/responses', body=payload)).status_code == 200
    assert 'UPDATED_ADMIN_WIRE_MARKER' in seen[1]['input'][0]['content']
    guidance.path().write_bytes(b'\xff')
    failed = await invoke(client, user['id'], bridge, suffix='/responses', body=payload)
    assert failed.status_code == 503 and failed.json()['error']['code'] == 'GLOBAL_GUIDANCE_UNAVAILABLE'
    assert len(seen) == 2
