"""Chinese model IDs survive discovery, selection and the runtime boundaries."""
import asyncio
import hashlib
import json
from uuid import uuid4

import pytest

from backend.domain import DomainError
from backend.models import model_id
from backend.runtime_client import RuntimeClient, RuntimeError
from test_codex_runtime import module
from test_codex_approved_versions import host_controller
from test_user_models import credential_key, bridge, login, provider, invoke, respond


@pytest.mark.parametrize('value,valid', [
    ('自动优选', True), ('厂商/自动优选_v2.1:fast@beta+1', True),
    ('𠮷模型', True), ('model-a', True), ('模' * 200, True),
    ('模' * 201, False), ('', False), (None, False), (1, False),
    ('_模型', False), (' 自动优选', False), ('自动 优选', False),
    ('自动优选\n', False), ('自动\x00优选', False), ('自动\x7f优选', False),
    ('自动\u200b优选', False), ('自动\u202e优选', False),
    ('自动"优选', False), ('自动\\优选', False), ('自动;优选', False),
])
async def test_model_validation_agrees_across_boundaries(value, valid, tmp_path, monkeypatch):
    _, host, HostError, _ = host_controller(tmp_path, monkeypatch)
    native = module('runtime_codex_model')
    contract = module('chat_contract')
    operation = str(uuid4())
    request = {'op': 'codex', 'user_id': str(uuid4()), 'action': 'configure',
               'operation_id': operation, 'expected_revision': '0' * 64,
               'alias': 'hm-codex-' + operation.replace('-', ''), 'model': value}
    overlay = {'alias': request['alias'], 'model': value, 'token': 'x' * 64}
    chat = {'action': 'send', 'sessionId': str(uuid4()), 'requestId': str(uuid4()),
            'message': 'Hi', 'model': value}
    checks = [(lambda: model_id(value), DomainError),
              (lambda: native.validate(overlay), ValueError),
              (lambda: contract.validate(chat), ValueError),
              (lambda: host.validate_request(request), HostError)]
    for check, error in checks:
        if valid:
            check()
        else:
            with pytest.raises(error):
                check()
    reached_socket = []
    async def connect(*args, **kwargs):
        reached_socket.append(True)
        raise OSError('test socket unavailable')
    monkeypatch.setattr(asyncio, 'open_unix_connection', connect)
    with pytest.raises(RuntimeError) as caught:
        await RuntimeClient().call(request)
    assert bool(reached_socket) is valid
    if not valid:
        assert caught.value.code == 'INVALID_RUNTIME_TARGET'


@pytest.mark.parametrize('manual', [False, True])
async def test_chinese_catalog_selection_and_forwarding(app_client, credential_key, bridge, monkeypatch, manual):
    db, client, headers, user = await login(app_client)
    def upstream_catalog(url, key, method, suffix, body=None):
        if manual:
            assert method == 'POST' and suffix == '/chat/completions'
            assert json.loads(body)['model'] == '自动优选'
            return 200, {'choices': [{'message': {'content': 'ok'}}]}
        assert method == 'GET' and suffix == '/models'
        return 200, {'data': [{'id': '自动优选'}, {'id': 'Sol'}, {'id': '自动优选'},
                             {'id': 'bad\n'}, {'id': None}, None]}
    monkeypatch.setattr('backend.models.request_json', upstream_catalog)
    response = await provider(client, headers, modelIds=['自动优选'] if manual else [])
    assert response.status_code == 200, response.text
    state = response.json()
    p = state['providers'][0]
    assert p['models'] == (['自动优选'] if manual else ['Sol', '自动优选'])
    assert (await db.one('SELECT models FROM model_providers'))['models'] == p['models']
    result = await client.post('/api/codex/' + str(user['id']) + '/configure',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        json={'providerId': p['id'], 'model': '自动优选', 'expectedRevision': hashlib.sha256(b'').hexdigest()})
    assert result.status_code == 200, result.text
    alias = 'hm-codex-' + result.json()['operation']['id'].replace('-', '')
    calls = []
    def inference(url, key, method, suffix, body, timeout):
        data = json.loads(body)
        assert data['model'] == '自动优选' and '_hmCodexModel' not in data
        calls.append(data)
        return respond(200, b'{"ok":true}')
    monkeypatch.setattr('backend.models.open_upstream', inference)
    for extra in ({}, {'_hmCodexModel': '自动优选'}):
        response = await invoke(client, user['id'], bridge, suffix='/responses',
                                body={'model': alias, 'input': 'Hi', **extra})
        assert response.status_code == 200, response.text
    assert len(calls) == 2


@pytest.mark.parametrize('model', ['自动优选', '𠮷模型'])
def test_chinese_model_launch_round_trips_toml(tmp_path, monkeypatch, model):
    import tomllib
    native = module('runtime_codex_model')
    native.ROOT = tmp_path
    value = {'alias': 'hm-codex-' + uuid4().hex, 'model': model, 'token': 'x' * 64}
    native.write(json.dumps(value).encode())
    (tmp_path / 'current/bin').mkdir(parents=True)
    (tmp_path / 'current/bin/codex').touch()
    captured = []
    monkeypatch.setattr(native.os, 'execvpe', lambda *args: captured.append(args))
    native.launch(['app-server'])
    args = captured[0][1]
    option = next(arg for arg in args if arg.startswith('model='))
    assert tomllib.loads(option)['model'] == model
