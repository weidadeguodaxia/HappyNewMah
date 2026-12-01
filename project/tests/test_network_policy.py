"""Real PostgreSQL policy inheritance, revision conflicts and owner-bound routes."""
from uuid import uuid4

import pytest

from backend import network
from backend.domain import DomainError

ORIGIN = 'http://127.0.0.1:4174'


async def login(app_client):
    app, client, actor, password = app_client
    response = await client.post('/api/login', headers={'Origin': ORIGIN},
                                 json={'username': actor['username'], 'password': password})
    assert response.status_code == 200
    return app, client, actor, {'Origin': ORIGIN, 'X-CSRF-Token': response.json()['csrfToken']}


@pytest.mark.parametrize('mutation', ['PUT', 'PATCH'])
async def test_policy_defaults_and_individual_override_survive_group_changes(app_client, mutation):
    app, client, actor, headers = await login(app_client)
    owner, group = str(actor['id']), str(actor['group_id'])
    response = await client.get(f'/api/network/{owner}/status')
    assert response.status_code == 200, response.text
    value = response.json()['network']
    assert value['installExtensions'] and not value['platformNetwork']
    assert value['route'] == 'auto' and value['effectiveRoute'] is None
    assert value['groupRevision'] == value['userRevision'] == value['revision'] == 0
    response = await client.request(mutation, f'/api/admin/network/groups/{group}/policy', headers=headers,
                                json={'installExtensions': True, 'platformNetwork': True, 'expectedRevision': 0})
    assert response.status_code == 200, response.text
    assert (await network.policy(app.state.db, owner))['platformNetwork']
    response = await client.request(mutation, f'/api/admin/network/users/{owner}/policy', headers=headers,
                                json={'installExtensions': None, 'platformNetwork': False, 'expectedRevision': 0})
    assert response.status_code == 200, response.text
    current = await network.policy(app.state.db, owner)
    assert not current['platformNetwork'] and current['installExtensions']
    response = await client.get('/api/admin/network')
    assert response.status_code == 200, response.text
    own = next(u for u in response.json()['users'] if u['id'] == owner)
    assert own['installExtensions'] is None and own['platformNetwork'] is False
    assert own['revision'] == 1 and not own['effective']['platformNetwork']
    # A stale overwrite never silently grants network access.
    response = await client.request(mutation, f'/api/admin/network/users/{owner}/policy', headers=headers,
                                json={'installExtensions': None, 'platformNetwork': True, 'expectedRevision': 0})
    assert response.status_code == 409
    assert not (await network.policy(app.state.db, owner))['platformNetwork']
    # Returning to inherit uses the latest group setting.
    response = await client.request(mutation, f'/api/admin/network/users/{owner}/policy', headers=headers,
                                json={'installExtensions': None, 'platformNetwork': None, 'expectedRevision': 1})
    assert response.status_code == 200, response.text
    assert (await network.policy(app.state.db, owner))['platformNetwork']


@pytest.mark.parametrize('mutation', ['PUT', 'PATCH'])
async def test_route_revision_and_other_user_device_are_checked(app_client, mutation):
    app, client, actor, headers = await login(app_client)
    owner = str(actor['id'])
    body = {'route': 'platform', 'deviceId': None, 'expectedRevision': 0}
    response = await client.request(mutation, f'/api/network/{owner}/settings', headers=headers, json=body)
    assert response.status_code == 403
    other = await app.state.db.one('''INSERT INTO users(username,display_name,password_hash,group_id)
        VALUES('network_other','Other','unused',$1) RETURNING id''', [actor['group_id']])
    device = await app.state.db.one('''INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash)
        VALUES($1,$2,'Other PC','windows','0.4.0',$3) RETURNING id''', [uuid4(), other['id'], uuid4().hex * 2])
    response = await client.request(mutation, f'/api/network/{owner}/settings', headers=headers,
                                json={'route': 'device', 'deviceId': str(device['id']), 'expectedRevision': 0})
    assert response.status_code == 404
    response = await client.request(mutation, f'/api/network/{owner}/settings', headers=headers,
                                json={'route': 'device', 'deviceId': None, 'expectedRevision': 0})
    assert response.status_code == 200, response.text
    assert response.json()['network']['route'] == 'device'
    response = await client.request(mutation, f'/api/network/{owner}/settings', headers=headers,
                                json={'route': 'auto', 'deviceId': None, 'expectedRevision': 0})
    assert response.status_code == 409
    # Administrator can read, but cannot change another user's chosen device.
    response = await client.request(mutation, f'/api/network/{other["id"]}/settings', headers=headers,
                                json={'route': 'auto', 'deviceId': None, 'expectedRevision': 0})
    assert response.status_code == 403


async def test_disabled_account_and_extension_policy_do_not_leak_permissions(app_client):
    app, _, actor, _ = await login(app_client)
    owner = str(actor['id'])
    assert (await network.authorize_extensions(app.state.db, actor, owner))['installExtensions']
    await app.state.db.query('INSERT INTO network_user_policies(owner_id,install_extensions) VALUES($1,false)', [owner])
    with pytest.raises(DomainError):
        await network.authorize_extensions(app.state.db, actor, owner)
    await app.state.db.query('UPDATE network_user_policies SET install_extensions=true,platform_network=true WHERE owner_id=$1', [owner])
    await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [owner])
    value = await network.policy(app.state.db, owner)
    assert not value['active'] and not value['installExtensions'] and not value['platformNetwork']


async def test_network_mutation_requires_csrf_and_admin(app_client):
    app, client, actor, headers = await login(app_client)
    owner = str(actor['id'])
    response = await client.put(f'/api/network/{owner}/settings', headers={'Origin': ORIGIN},
        json={'route': 'device', 'deviceId': None, 'expectedRevision': 0})
    assert response.status_code == 403
    ordinary = {**actor, 'role': 'user'}
    with pytest.raises(DomainError) as error:
        await network.handle(app.state.db, ordinary, 'PUT', f'/api/admin/network/users/{owner}/policy',
            {'installExtensions': None, 'platformNetwork': True, 'expectedRevision': 0}, app.state.devices)
    assert error.value.status == 403
