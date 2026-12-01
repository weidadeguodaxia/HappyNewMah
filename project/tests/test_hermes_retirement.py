"""Retired endpoints cannot revive Hermes; Codex provider switches stay owner scoped."""
from uuid import uuid4

import pytest


@pytest.mark.parametrize('path', ['/api/profiles', '/api/profiles/'+str(uuid4())+'/start',
    '/api/profiles/'+str(uuid4())+'/chat/sessions', '/api/runtime/initialize', '/api/runtimes', '/api/models/routing'])
@pytest.mark.parametrize('method', ['GET', 'POST', 'PATCH', 'DELETE'])
async def test_retired_endpoints_never_dispatch(app_client, path, method):
    _, client, _, _ = app_client
    response = await client.request(method, path, headers={'Origin':'http://127.0.0.1:4174'}, json={})
    assert response.status_code == 410
    assert response.json()['error']['code'] == 'FEATURE_REMOVED'


async def test_provider_state_scoped_revision_and_queue_preservation(app_client):
    app, client, admin, password = app_client
    db = app.state.db
    login = await client.post('/api/login', headers={'Origin':'http://127.0.0.1:4174'}, json={'username':admin['username'],'password':password})
    headers = {'Origin':'http://127.0.0.1:4174', 'X-CSRF-Token':login.json()['csrfToken']}
    provider = await db.one("INSERT INTO model_providers(owner_id,kind,name,base_url,secret_ciphertext,models) VALUES($1,'custom','test','https://example.com/v1','encrypted','[\"model\"]') RETURNING id", [admin['id']])
    before = (await client.get('/api/models')).json()
    body = {'expectedRevision':before['revision'], 'providers':[{'id':str(provider['id']),'enabled':False}]}
    assert (await client.post('/api/models/provider-state', json=body)).status_code == 403
    wrong = dict(body, providers=[{'id':str(uuid4()),'enabled':False}])
    assert (await client.post('/api/models/provider-state', headers=headers, json=wrong)).status_code == 400
    result = await client.post('/api/models/provider-state', headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert result.json()['providers'][0]['enabled'] is False
    assert result.json()['routes'] == before['routes']
    assert (await client.post('/api/models/provider-state', headers=headers, json=body)).status_code == 409
