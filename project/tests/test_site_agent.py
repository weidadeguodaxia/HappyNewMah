"""Separate signed Agent entry: live ownership, revocation and bounded probing."""
import asyncio
import hashlib
import hmac
import json
import ssl
import time
from uuid import uuid4

import pytest

from backend import site_agent, sites
from backend.domain import DomainError
from backend.models import bridge_signature as model_signature
from test_sites import Host, authenticated, valid


KEY = b'1' * 64
INSTANCE = str(uuid4())
CONTAINER = 'a' * 64


def payload(action='whoami', params=None, **changes):
    return dict(instance=INSTANCE, containerId=CONTAINER,
                request={'action': action, 'params': params or {}}, **changes)


def encoded(action='whoami', params=None):
    return json.dumps(payload(action, params), separators=(',', ':')).encode()


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / 'site-key'
    path.write_bytes(KEY + b'\n')
    path.chmod(0o600)
    monkeypatch.setenv('HM_SITE_AGENT_BRIDGE_KEY_FILE', str(path))
    return path


def test_key_is_ascii_hex_owner_only_and_separate_from_model_bridge(key_file, monkeypatch):
    assert site_agent.bridge_key() == KEY
    monkeypatch.setenv('HM_MODEL_BRIDGE_KEY_FILE', '/missing-model-key')
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    digest = hashlib.sha256(raw).hexdigest()
    expected = hmac.new(KEY, f'hnm-site-agent-v1\n{stamp}\n{owner}\n{digest}'.encode(), hashlib.sha256).hexdigest()
    assert site_agent.signature(KEY, stamp, owner, raw) == expected
    assert expected != model_signature(KEY, stamp, owner, 'POST', '/site-agent', raw)
    site_agent.Bridge().verify(owner, stamp, expected, raw)
    key_file.chmod(0o644)
    with pytest.raises(DomainError, match='尚未配置'):
        site_agent.bridge_key()
    key_file.chmod(0o600)
    key_file.write_bytes(b'z' * 64)
    with pytest.raises(DomainError):
        site_agent.bridge_key()


@pytest.mark.parametrize('change', ['body', 'owner', 'signature', 'stale', 'future', 'stamp', 'upper', 'model'])
def test_bridge_rejects_tampering_and_wrong_protocol(key_file, change):
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    supplied = site_agent.signature(KEY, stamp, owner, raw)
    if change == 'body': raw += b' '
    if change == 'owner': owner = str(uuid4())
    if change == 'signature': supplied = '0' * 64
    if change == 'stale': stamp = str(time.time_ns() - 31_000_000_000)
    if change == 'future': stamp = str(time.time_ns() + 31_000_000_000)
    if change == 'stamp': stamp = 'not-a-time'
    if change == 'upper': supplied = supplied.upper()
    if change == 'model': supplied = model_signature(KEY, stamp, owner, 'POST', '/site-agent', raw)
    with pytest.raises(DomainError) as caught:
        site_agent.Bridge().verify(owner, stamp, supplied, raw)
    assert caught.value.status == 401


def test_replay_cache_is_bounded_and_does_not_evict_live_signatures(key_file, monkeypatch):
    bridge = site_agent.Bridge()
    owner, stamp, raw = str(uuid4()), str(time.time_ns()), encoded()
    supplied = site_agent.signature(KEY, stamp, owner, raw)
    bridge.verify(owner, stamp, supplied, raw)
    with pytest.raises(DomainError) as caught:
        bridge.verify(owner, stamp, supplied, raw)
    assert caught.value.code == 'SITE_AGENT_REPLAY_REJECTED'
    monkeypatch.setattr(site_agent, 'MAX_REPLAYS', 1)
    second = str(int(stamp) + 1)
    with pytest.raises(DomainError) as caught:
        bridge.verify(owner, second, site_agent.signature(KEY, second, owner, raw), raw)
    assert caught.value.code == 'SITE_AGENT_BUSY'
    bridge.seen[supplied] = time.monotonic() - 61
    bridge.verify(owner, second, site_agent.signature(KEY, second, owner, raw), raw)
    assert supplied not in bridge.seen and len(bridge.seen) == 1


@pytest.mark.parametrize('value', [
    {'owner': str(uuid4()), **payload()},
    {**payload(), 'instance': '../other'},
    {**payload(), 'instance': INSTANCE.upper()},
    {**payload(), 'containerId': 'short'},
    {**payload(), 'request': {'action': 'exec', 'params': {}}},
    {**payload(), 'request': {'action': 'whoami', 'params': {'ownerId': str(uuid4())}}},
    {**payload(), 'request': {'action': 'whoami', 'params': {'instance': str(uuid4())}}},
    {**payload(), 'request': {'action': 'probe', 'params': {'siteId': str(uuid4()), 'url': 'http://localhost'}}},
    {**payload(), 'request': {'action': 'publish', 'params': {'slug': 'demo', 'port': 3000}}},
    {**payload(), 'request': {'action': 'update', 'params': {'siteId': str(uuid4())}}},
    {**payload(), 'request': {'action': 'list', 'params': []}},
    [], None,
])
def test_envelope_rejects_identity_and_destination_injection(value):
    with pytest.raises(DomainError) as caught:
        site_agent.envelope(json.dumps(value).encode())
    assert caught.value.code == 'SITE_AGENT_INVALID_REQUEST'


@pytest.mark.parametrize('raw', [b'{"instance":1,"instance":2}', b'{"port":NaN}', b'\xff', b'null'])
def test_envelope_rejects_ambiguous_json(raw):
    with pytest.raises(DomainError):
        site_agent.envelope(raw)


def test_envelope_rejects_excessive_json_depth():
    with pytest.raises(DomainError) as caught:
        site_agent.envelope(b'[' * 2000 + b']' * 2000)
    assert caught.value.code == 'SITE_AGENT_INVALID_REQUEST'


class AgentHost(Host):
    def __init__(self):
        super().__init__()
        self.project_response = {'projects': [{'id': str(uuid4()), 'name': 'Example',
            'workspace': '/runtime/workspaces/projects/' + str(uuid4())}], 'hasMore': False}

    async def call(self, value):
        if value['op'] == 'codex_chat':
            self.calls.append(value)
            return {'user_id': value['user_id'], 'chat': {'ok': True, **self.project_response}}
        return await super().call(value)


@pytest.fixture
async def agent(app_client, key_file):
    app, client, actor, _ = app_client
    host = AgentHost()
    app.state.worker.runtime = app.state.sites.runtime = host
    owner = str(actor['id'])

    async def call(action='whoami', params=None, *, owner_id=owner, raw=None):
        raw = encoded(action, params) if raw is None else raw
        stamp = str(time.time_ns())
        headers = {'x-hm-timestamp': stamp, 'x-hm-signature': site_agent.signature(KEY, stamp, owner_id, raw)}
        return await client.post('/internal/site-agent/' + owner_id, content=raw, headers=headers)

    return app, client, actor, host, call


async def publish(call, **changes):
    params = valid(id=str(uuid4()), **changes)
    response = await call('publish', params)
    assert response.status_code == 200, response.text
    return params, response.json()['site']


async def test_signed_agent_without_browser_session_and_project_pagination(agent):
    app, client, actor, host, call = agent
    assert (await client.get('/api/sites')).status_code == 401
    assert not await app.state.db.query('SELECT * FROM sessions')
    response = await call()
    assert response.status_code == 200 and response.json() == {
        'ownerId': str(actor['id']), 'instance': INSTANCE, 'siteSuffix': sites.SITE_SUFFIX}
    response = await call('projects', {'offset': 30})
    assert response.status_code == 200, response.text
    assert response.json() == {**host.project_response, 'offset': 30}
    assert host.calls[-1]['chat'] == {'action': 'projects', 'offset': 30}
    assert (await call('projects', {'offset': True})).status_code == 400
    assert (await call('projects', {'offset': -1})).status_code == 400
    assert (await call(raw=b'x' * (site_agent.MAX_BODY + 1))).status_code == 413
    assert (await client.post('/internal/site-agent/' + str(actor['id']), content=encoded())).status_code == 401


@pytest.mark.parametrize('change', [
    {'workspace': '/etc'}, {'workspace': '/runtime/workspaces/../secret'},
    {'workspace': '/runtime/workspaces/x//y'}, {'workspace': '/runtime/workspaces/x/./y'},
    {'workspace': '/runtime/workspaces-evil/x'}, {'id': 'bad'}, {'name': '\0secret'},
])
async def test_projects_reject_untrusted_runtime_paths(agent, change):
    _, _, _, host, call = agent
    host.project_response['projects'][0].update(change)
    response = await call('projects')
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'INVALID_SITE_PROJECTS_RESPONSE'


async def test_agent_publish_idempotency_versions_operations_and_audit(agent):
    app, _, actor, host, call = agent
    body, row = await publish(call, command='python -m http.server 3000', autostart=True)
    assert row['status'] == 'running'
    responses = await asyncio.gather(call('publish', body), call('publish', body))
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()['site']['id'] == row['id'] for response in responses)
    assert (await call('publish', {**body, 'port': 3001})).status_code == 409
    assert (await call('publish', {**body, 'id': str(uuid4())})).status_code == 409
    assert (await call('status', {'siteId': row['id']})).json()['site']['id'] == row['id']
    assert len((await call('list')).json()['sites']) == 1
    for action in ('start', 'stop', 'restart'):
        assert (await call(action, {'siteId': row['id'], 'version': row['version']})).status_code == 200
    assert (await call('logs', {'siteId': row['id']})).json()['logs'] == 'application started\n'
    response = await call('update', {'siteId': row['id'], 'version': row['version'], 'port': 3001})
    assert response.status_code == 200, response.text
    current = response.json()['site']
    assert current['version'] == row['version'] + 1
    assert (await call('update', {'siteId': row['id'], 'version': row['version'], 'port': 3002})).status_code == 409
    response = await call('disable', {'siteId': row['id'], 'version': current['version']})
    assert response.status_code == 200, response.text
    current = response.json()['site']
    assert not current['enabled']
    response = await call('enable', {'siteId': row['id'], 'version': current['version']})
    assert response.status_code == 200, response.text
    current = response.json()['site']
    response = await call('delete', {'siteId': row['id'], 'version': current['version']})
    assert response.status_code == 200 and response.json()['deleted']
    assert not (await call('list')).json()['sites']
    events = await app.state.db.query("SELECT * FROM audit_events WHERE action LIKE 'site.%'")
    assert len([event for event in events if event['action'] == 'site.create']) == 1
    assert all(str(event['actor_id']) == str(actor['id']) for event in events)
    assert all(event['details'].get('source') == 'site_agent' and event['details'].get('instance') == INSTANCE for event in events)
    assert all('python' not in str(event['details']) for event in events)


async def test_concurrent_first_publish_uses_one_durable_site_and_claim(agent):
    app, _, _, _, call = agent
    body = valid(id=str(uuid4()))
    responses = await asyncio.gather(*(call('publish', body) for _ in range(3)))
    assert all(response.status_code == 200 for response in responses), [response.text for response in responses]
    assert {response.json()['site']['id'] for response in responses} == {body['id']}
    assert len(await app.state.db.query('SELECT * FROM published_sites')) == 1
    assert len(await app.state.db.query('SELECT * FROM site_slug_claims')) == 1
    assert len(await app.state.db.query("SELECT * FROM audit_events WHERE action='site.create'")) == 1


async def test_agent_admin_cannot_cross_owner_boundary(agent):
    app, _, actor, _, call = agent
    _, row = await publish(call, command='python -m http.server 3000')
    group = await app.state.db.one('SELECT id FROM user_groups WHERE is_default')
    other = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('other_agent','Other','unusable','user',$1) RETURNING id", [group['id']])
    await app.state.db.query('UPDATE published_sites SET owner_id=$2 WHERE id=$1', [row['id'], other['id']])
    assert not (await call('list')).json()['sites']
    for action in ('status', 'logs', 'probe'):
        assert (await call(action, {'siteId': row['id']})).status_code == 404
    for action in ('enable', 'disable', 'delete', 'start', 'stop', 'restart', 'update'):
        assert (await call(action, {'siteId': row['id'], 'version': row['version']})).status_code == 404
    principal = await site_agent.principal(app.state.db, str(actor['id']), INSTANCE)
    async with app.state.db.transaction() as connection:
        with pytest.raises(DomainError) as caught:
            await sites.current_actor(connection, principal, administrative=True)
    assert caught.value.status == 403
    with pytest.raises(DomainError):
        await sites.listing(app.state.db, principal, administrative=True)
    with pytest.raises(DomainError) as caught:
        await sites.find(app.state.db, principal, row['id'], admin_read=True)
    assert caught.value.status == 404


@pytest.mark.parametrize('kind', ['account', 'permission'])
async def test_agent_refuses_disabled_account_or_group(agent, kind):
    app, _, actor, _, call = agent
    if kind == 'account':
        await app.state.db.query("UPDATE users SET status='disabled' WHERE id=$1", [actor['id']])
    else:
        await app.state.db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false'::jsonb) WHERE id=$1", [actor['group_id']])
    assert (await call()).status_code == 403
    assert (await call('publish', valid(id=str(uuid4())))).status_code == 403


@pytest.mark.parametrize('kind', ['authorization', 'group_policy', 'permission', 'disabled', 'role'])
@pytest.mark.parametrize('stage', ['projects', 'project', 'logs'])
async def test_agent_rechecks_revocation_during_host_io(agent, kind, stage):
    app, _, actor, host, call = agent
    if stage == 'logs':
        _, row = await publish(call, command='python -m http.server 3000')
    original = host.call
    operations = {'projects': 'codex_chat', 'project': 'site_project', 'logs': 'site_logs'}

    async def revoked(value):
        result = await original(value)
        if value['op'] == operations[stage]:
            if kind == 'group_policy':
                await app.state.db.query('UPDATE user_groups SET policy_version=policy_version+1 WHERE id=$1', [actor['group_id']])
            elif kind == 'permission':
                await app.state.db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false'::jsonb) WHERE id=$1", [actor['group_id']])
            else:
                assignments = {'authorization': 'authorization_version=authorization_version+1', 'disabled': "status='disabled'", 'role': "role='user'"}
                await app.state.db.query('UPDATE users SET ' + assignments[kind] + ' WHERE id=$1', [actor['id']])
        return result

    host.call = revoked
    if stage == 'logs':
        response = await call('logs', {'siteId': row['id']})
        assert 'application started' not in response.text
    elif stage == 'projects':
        response = await call('projects')
        assert 'workspace' not in response.text
    else:
        response = await call('publish', valid(id=str(uuid4())))
        assert not await app.state.db.query('SELECT id FROM published_sites')
    assert response.status_code == 403, response.text


async def test_disconnect_during_project_io_blocks_uncommitted_publish(agent):
    app, _, actor, host, _ = agent
    closed = False
    original = host.call
    async def host_call(value):
        nonlocal closed
        response = await original(value)
        if value['op'] == 'site_project': closed = True
        return response
    async def disconnected(): return closed
    host.call = host_call
    with pytest.raises(DomainError) as caught:
        await site_agent.handle(app.state.db, host, app.state.sites, str(actor['id']),
                                encoded('publish', valid(id=str(uuid4()))), disconnected)
    assert caught.value.code == 'SITE_AGENT_REQUEST_REVOKED'
    assert not await app.state.db.query('SELECT * FROM published_sites')


class Writer:
    def __init__(self): self.data, self.closed = bytearray(), False
    def write(self, data): self.data.extend(data)
    async def drain(self): pass
    def close(self): self.closed = True
    async def wait_closed(self): pass


@pytest.mark.parametrize('status,expected', [(200, True), (302, False), (404, False), (503, False)])
async def test_probe_verifies_tls_no_redirect_and_does_not_read_body(monkeypatch, status, expected):
    reader, writer, calls = asyncio.StreamReader(limit=site_agent.PROBE_HEADERS), Writer(), []
    reader.feed_data(f'HTTP/1.1 {status} Test\r\nLocation: https://evil.invalid\r\n\r\n'.encode() + b'SECRET_BODY')

    async def connect(host, port, **options):
        calls.append((host, port, options))
        assert options['ssl'].verify_mode == ssl.CERT_REQUIRED and options['ssl'].check_hostname
        assert options['server_hostname'] == host
        return reader, writer

    monkeypatch.setattr(asyncio, 'open_connection', connect)
    result = await site_agent.https_probe('demo.' + sites.SITE_SUFFIX)
    assert result['ok'] is expected and result['statusCode'] == status and result['tlsVerified']
    assert 'SECRET' not in str(result) and bytes(reader._buffer) == b'SECRET_BODY'
    assert len(calls) == 1 and calls[0][:2] == ('demo.' + sites.SITE_SUFFIX, 443)
    assert writer.closed and b'GET / HTTP/1.1' in writer.data


async def test_probe_tls_failure_is_not_reported_as_verified(monkeypatch):
    async def connect(*args, **kwargs):
        raise ssl.SSLCertVerificationError('certificate failed')
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    result = await site_agent.https_probe('demo.' + sites.SITE_SUFFIX)
    assert not result['ok'] and not result['tlsVerified'] and result['statusCode'] is None


@pytest.mark.parametrize('kind', ['oversize', 'slow', 'truncated', 'invalid'])
async def test_probe_bounded_header_and_deadline_close_connection(monkeypatch, kind):
    reader, writer = asyncio.StreamReader(limit=site_agent.PROBE_HEADERS), Writer()
    if kind == 'oversize': reader.feed_data(b'a' * (site_agent.PROBE_HEADERS + 1))
    if kind == 'truncated':
        reader.feed_data(b'HTTP/1.1 200')
        reader.feed_eof()
    if kind == 'invalid': reader.feed_data(b'Not HTTP\r\n\r\n')
    async def connect(*args, **kwargs): return reader, writer
    monkeypatch.setattr(asyncio, 'open_connection', connect)
    monkeypatch.setattr(site_agent, 'PROBE_TIMEOUT', .01)
    result = await site_agent.https_probe('demo.' + sites.SITE_SUFFIX)
    assert not result['ok'] and result['statusCode'] is None and result['tlsVerified']
    assert writer.closed


async def test_probe_requires_owned_applied_enabled_site_and_audits(agent, monkeypatch):
    app, _, actor, _, call = agent
    _, row = await publish(call)
    calls = []
    async def checked(hostname):
        calls.append(hostname)
        return {'ok': True, 'statusCode': 200, 'tlsVerified': True, 'checkedAt': '2026-11-07T00:00:00+00:00'}
    monkeypatch.setattr(site_agent, 'https_probe', checked)
    response = await call('probe', {'siteId': row['id']})
    assert response.status_code == 200 and response.json()['probe']['ok']
    assert calls == ['demo.' + sites.SITE_SUFFIX]
    event = await app.state.db.one("SELECT details FROM audit_events WHERE action='site.probe'")
    assert event['details'] == {'source': 'site_agent', 'instance': INSTANCE, 'statusCode': 200, 'ok': True}
    await app.state.db.query('UPDATE published_sites SET observed_version=0 WHERE id=$1', [row['id']])
    assert (await call('probe', {'siteId': row['id']})).status_code == 409
    await app.state.db.query('UPDATE published_sites SET observed_version=version,enabled=false WHERE id=$1', [row['id']])
    assert (await call('probe', {'siteId': row['id']})).status_code == 409
    assert len(calls) == 1


async def test_probe_revocation_during_network_io_does_not_return_result(agent, monkeypatch):
    app, _, actor, _, call = agent
    _, row = await publish(call)
    async def revoked(hostname):
        await app.state.db.query('UPDATE users SET authorization_version=authorization_version+1 WHERE id=$1', [actor['id']])
        return {'ok': True, 'statusCode': 200, 'tlsVerified': True, 'checkedAt': 'now'}
    monkeypatch.setattr(site_agent, 'https_probe', revoked)
    response = await call('probe', {'siteId': row['id']})
    assert response.status_code == 403, response.text
    assert 'checkedAt' not in response.text
    assert not await app.state.db.query("SELECT * FROM audit_events WHERE action='site.probe'")


async def test_existing_browser_sites_remain_session_and_csrf_protected(app_client, key_file):
    app, client, _, _, headers = await authenticated(app_client)
    response = await client.post('/api/sites', headers=headers, json=valid())
    assert response.status_code == 200, response.text
    assert (await client.get('/api/sites')).json()['sites'][0]['id'] == response.json()['site']['id']
    event = await app.state.db.one("SELECT details FROM audit_events WHERE action='site.create'")
    assert 'source' not in event['details'] and 'instance' not in event['details']
    assert (await client.post('/api/sites', json=valid(slug='without-csrf'))).status_code == 403
