"""Real isolated PostgreSQL + ASGI transfer/authorization and disk recovery tests."""
import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend import device_files as files
from backend.domain import DomainError, digest
from backend.security import token


def metadata(data=b'hello file', **changes):
    return {'name': 'report.txt', 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), **changes}


@pytest.mark.parametrize('change', [
    {'name': '../x'}, {'name': 'C:\\Windows\\x'}, {'name': '/etc/passwd'},
    {'name': 'a\x00b'}, {'name': '..'}, {'name': ' x'}, {'name': 'x\r\ny'},
    {'name': 'x' * 241}, {'size': True}, {'size': -1}, {'size': files.MAX_FILE_SIZE + 1},
    {'sha256': 'A' * 64}, {'sha256': 'short'}, {'id': '../other'}, {'name':'bad\ud800'},
])
def test_metadata_rejects_paths_and_ambiguous_values(change):
    with pytest.raises(DomainError):
        files.body_metadata(metadata(**change), allow_id=True)


@pytest.mark.parametrize('value', ['bytes=10-20', 'bytes=-0', 'bytes=2-1', 'bytes=0-1,3-4', 'other=0-', 'bytes=-', 'bytes='+'9'*5000+'-'])
def test_invalid_ranges_are_not_silently_served(value):
    with pytest.raises(DomainError) as caught:
        files.range_bounds(value, 10)
    assert caught.value.status == 416


@pytest.fixture
async def file_client(app_client, tmp_path):
    app, client, admin, password = app_client
    app.state.device_files.root = tmp_path
    tmp_path.chmod(0o700)
    origin = 'http://127.0.0.1:4174'
    login = await client.post('/api/login', headers={'Origin': origin}, json={'username': admin['username'], 'password': password})
    assert login.status_code == 200, login.text
    session = (await client.get('/api/session')).json()
    web = {'Origin': origin, 'X-CSRF-Token': session['csrfToken']}
    identity, value = str(uuid4()), token()
    await app.state.db.query('''INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash)
        VALUES($1,$2,'File test','windows','0.1.0',$3)''', [identity, admin['id'], digest(value)])
    return app, client, admin, identity, {'Authorization': 'Bearer ' + value}, web, tmp_path


async def create_native(ctx, data, **changes):
    _, client, _, _, native, _, _ = ctx
    result = await client.post('/files', headers=native, json=metadata(data, **changes))
    assert result.status_code == 200, result.text
    return result.json()['transfer']


async def upload(ctx, row, data, *, headers=None):
    _, client, _, _, native, _, _ = ctx
    headers = headers or native
    for offset in range(0, len(data), files.CHUNK_SIZE):
        result = await client.put(f'/files/{row["id"]}/chunks?offset={offset}',
            headers={**headers, 'Content-Type': 'application/octet-stream'}, content=data[offset:offset+files.CHUNK_SIZE])
        assert result.status_code == 200, result.text
    result = await client.post(f'/files/{row["id"]}/complete', headers=headers, json={})
    assert result.status_code == 200, result.text
    return result.json()['transfer']


async def test_native_resumable_multichunk_hash_and_range(file_client):
    app, client, admin, device, native, web, root = file_client
    data = b'a' * files.CHUNK_SIZE + b'finished-contents'
    row = await create_native(file_client, data, id=str(uuid4()))
    assert row['direction'] == 'from_device' and row['offset'] == 0
    assert (await client.get(f'/files/{row["id"]}/content', headers=native)).status_code == 409
    chunk_headers = {**native, 'Content-Type': 'application/octet-stream'}
    first = await client.put(f'/files/{row["id"]}/chunks?offset=0', headers=chunk_headers, content=data[:files.CHUNK_SIZE])
    assert first.status_code == 200, first.text
    assert first.json()['transfer']['offset'] == files.CHUNK_SIZE
    assert (await client.get(f'/files/{row["id"]}', headers=native)).json()['transfer']['offset'] == files.CHUNK_SIZE
    repeated = await client.put(f'/files/{row["id"]}/chunks?offset=0', headers=chunk_headers, content=data[:files.CHUNK_SIZE])
    assert repeated.status_code == 200 and repeated.json()['replayed']
    wrong = await client.put(f'/files/{row["id"]}/chunks?offset=0', headers=chunk_headers, content=b'wrong')
    assert wrong.status_code == 409
    gap = await client.put(f'/files/{row["id"]}/chunks?offset={files.CHUNK_SIZE+1}', headers=chunk_headers, content=b'x')
    assert gap.status_code == 409
    second = await client.put(f'/files/{row["id"]}/chunks?offset={files.CHUNK_SIZE}', headers=chunk_headers, content=data[files.CHUNK_SIZE:])
    assert second.status_code == 200, second.text
    complete = await client.post(f'/files/{row["id"]}/complete', headers=native, json={})
    assert complete.status_code == 200 and complete.json()['transfer']['status'] == 'complete'
    result = await client.get(f'/files/{row["id"]}/content', headers={**native, 'Range': f'bytes={files.CHUNK_SIZE}-'})
    assert result.status_code == 206 and result.content == b'finished-contents'
    assert result.headers['content-range'] == f'bytes {files.CHUNK_SIZE}-{len(data)-1}/{len(data)}'
    result = await client.get(f'/files/{row["id"]}/content', headers={**native, 'Range': 'bytes=-8'})
    assert result.content == data[-8:]
    result = await client.head(f'/files/{row["id"]}/content', headers=native)
    assert result.status_code == 200 and result.content == b'' and int(result.headers['content-length']) == len(data)
    result = await client.get(f'/files/{row["id"]}/content', headers={**native, 'Range': f'bytes={len(data)}-'})
    assert result.status_code == 416 and result.headers['content-range'] == 'bytes */' + str(len(data))
    assert await app.state.device_files.owner_read(str(admin['id']), row['id'], files.CHUNK_SIZE, 32) == data[files.CHUNK_SIZE:]
    assert (root / (row['id'] + '.data')).stat().st_size == len(data)


async def test_create_idempotency_and_cross_device_owner_isolation(file_client):
    app, client, admin, device, native, web, root = file_client
    identity = str(uuid4())
    row = await create_native(file_client, b'abc', id=identity)
    result = await client.post('/files', headers=native, json=metadata(b'abc', id=identity))
    assert result.status_code == 200 and result.json()['transfer']['id'] == identity
    result = await client.post('/files', headers=native, json=metadata(b'different', id=identity))
    assert result.status_code == 409
    other_device, other_token = str(uuid4()), token()
    await app.state.db.query('''INSERT INTO devices(id,owner_id,name,platform,client_version,token_hash)
        VALUES($1,$2,'Other','windows','0.1.0',$3)''', [other_device, admin['id'], digest(other_token)])
    other = {'Authorization': 'Bearer ' + other_token}
    assert (await client.get(f'/files/{identity}', headers=other)).status_code == 404
    assert (await client.put(f'/files/{identity}/chunks?offset=0', headers={**other, 'Content-Type': 'application/octet-stream'}, content=b'abc')).status_code == 404
    assert not (root / (str(uuid4()) + '.lock')).exists()
    # Even an administrator cannot use a different user's device in Web routes.
    group = await app.state.db.one('SELECT id FROM user_groups WHERE is_default')
    stranger = await app.state.db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,'Other',$2,'user',$3) RETURNING id",
        ['other_' + uuid4().hex[:12], admin['password_hash'], group['id']])
    await app.state.db.query('UPDATE devices SET owner_id=$2 WHERE id=$1', [other_device, stranger['id']])
    assert (await client.get(f'/api/devices/{other_device}/files')).status_code == 403
    with pytest.raises(DomainError):
        await app.state.device_files.owner_metadata(str(stranger['id']), identity)


async def test_web_ticket_upload_form_download_and_ticket_scopes(file_client):
    app, client, admin, device, native, web, root = file_client
    data = b'web to computer'
    path = f'/api/devices/{device}/files'
    assert (await client.post(path, json=metadata(data))).status_code == 403
    created = await client.post(path, headers=web, json=metadata(data))
    assert created.status_code == 200, created.text
    row = created.json()['transfer']
    assert row['direction'] == 'to_device'
    result = await client.post(path + '/' + row['id'] + '/ticket', headers=web, json={'operation': 'upload'})
    assert result.status_code == 200, result.text
    ticket = result.json()
    assert ticket['expiresIn'] == 900 and ticket['expiresAt']
    direct = {'Authorization': 'Bearer ' + ticket['ticket'], 'Origin': 'https://hnm.151051.xyz'}
    assert (await client.post('/files', headers=direct, json=metadata(b'other'))).status_code == 403
    assert (await client.put(f'/files/{row["id"]}/chunks?offset=0', headers={**native,'Content-Type':'application/octet-stream'}, content=data)).status_code == 403
    complete = await upload(file_client, row, data, headers=direct)
    assert complete['status'] == 'complete'
    result = await client.get(f'/files/{row["id"]}/content', headers=native)
    assert result.status_code == 200 and result.content == data
    result = await client.post(path + '/' + row['id'] + '/ticket', headers=web, json={'operation': 'download'})
    readonly = result.json()['ticket']
    assert result.json()['expiresIn'] == 60
    form = await client.post(f'/files/{row["id"]}/download', data={'ticket': readonly}, headers={'Origin':'https://hnm.151051.xyz'})
    assert form.status_code == 200 and form.content == data and 'attachment' in form.headers['content-disposition']
    assert (await client.get(f'/files/{row["id"]}/content?ticket={readonly}')).status_code == 401
    assert (await client.post(f'/files/{row["id"]}/download', data={'ticket': ticket['ticket']})).status_code == 403
    listed = (await client.get(path)).json()['transfers']
    assert any(item['id'] == row['id'] for item in listed)


async def test_expired_tickets_and_revocation_are_checked_live(file_client):
    app, client, admin, device, native, web, root = file_client
    row = await create_native(file_client, b'abc')
    await upload(file_client, row, b'abc')
    path = f'/api/devices/{device}/files/{row["id"]}/ticket'
    readonly = (await client.post(path, headers=web, json={'operation':'download'})).json()['ticket']
    await app.state.db.query("UPDATE device_file_tickets SET expires_at=now()-interval '1 second'")
    assert (await client.get(f'/files/{row["id"]}/content', headers={'Authorization':'Bearer '+readonly})).status_code == 401
    readonly = (await client.post(path, headers=web, json={'operation':'download'})).json()['ticket']
    await app.state.db.query('UPDATE devices SET revoked_at=now() WHERE id=$1', [device])
    assert (await client.get(f'/files/{row["id"]}', headers=native)).status_code == 401
    assert (await client.get(f'/files/{row["id"]}/content', headers={'Authorization':'Bearer '+readonly})).status_code == 403


async def test_null_origin_attachment_form_uses_ticket_without_cors_access(file_client):
    app, client, admin, device, native, web, root = file_client
    data = b'native attachment with opaque origin'
    row = await create_native(file_client, data)
    await upload(file_client, row, data)
    issued = await client.post(f'/api/devices/{device}/files/{row["id"]}/ticket',
        headers=web, json={'operation': 'download'})
    assert issued.status_code == 200 and issued.json()['expiresIn'] == 60
    result = await client.post(f'/files/{row["id"]}/download', headers={'Origin': 'null'},
        data={'ticket': issued.json()['ticket']})
    assert result.status_code == 200 and result.content == data
    assert 'attachment' in result.headers['content-disposition']
    assert 'access-control-allow-origin' not in result.headers
    assert 'access-control-allow-credentials' not in result.headers
    malicious = await client.post(f'/files/{row["id"]}/download', headers={'Origin': 'https://evil.invalid'},
        data={'ticket': issued.json()['ticket']})
    assert malicious.status_code == 403 and 'access-control-allow-origin' not in malicious.headers


async def test_null_origin_attachment_requires_live_bound_readonly_body_ticket(file_client):
    app, client, admin, device, native, web, root = file_client
    data = b'readonly attachment'
    created = await client.post(f'/api/devices/{device}/files', headers=web, json=metadata(data))
    assert created.status_code == 200
    row = created.json()['transfer']
    tickets = f'/api/devices/{device}/files/{row["id"]}/ticket'
    upload_ticket = (await client.post(tickets, headers=web, json={'operation': 'upload'})).json()['ticket']
    await upload(file_client, row, data, headers={'Authorization': 'Bearer ' + upload_ticket})
    readonly = (await client.post(tickets, headers=web, json={'operation': 'download'})).json()['ticket']
    path = f'/files/{row["id"]}/download'
    headers = {'Origin': 'null', 'Content-Type': 'application/x-www-form-urlencoded'}
    for body, status in (({}, 400), ({'ticket': 'file_' + 'A' * 43}, 401),
                         ({'ticket': upload_ticket}, 403), ({'ticket': readonly, 'extra': 'x'}, 400)):
        result = await client.post(path, headers=headers, data=body)
        assert result.status_code == status, result.text
        assert 'access-control-allow-origin' not in result.headers
        assert 'access-control-allow-credentials' not in result.headers
    # Neither an authenticated Web cookie nor an Authorization header replaces
    # the body ticket on this form-only route.
    result = await client.post(path, headers={**headers, **native}, data={})
    assert result.status_code == 400
    result = await client.post(path + '?ticket=' + readonly, headers=headers, data={})
    assert result.status_code == 400
    other = await create_native(file_client, b'other')
    result = await client.post(f'/files/{other["id"]}/download', headers=headers, data={'ticket': readonly})
    assert result.status_code == 404
    await app.state.db.query("UPDATE device_file_tickets SET expires_at=now()-interval '1 second'")
    result = await client.post(path, headers=headers, data={'ticket': readonly})
    assert result.status_code == 401


async def test_null_origin_exception_cannot_reach_other_file_methods_or_paths(file_client):
    _, client, _, _, native, _, _ = file_client
    row = await create_native(file_client, b'abc')
    path = f'/files/{row["id"]}'
    form = 'application/x-www-form-urlencoded'
    for method, target, content_type in (
            ('GET', path, form), ('GET', path + '/content', form), ('HEAD', path + '/content', form),
            ('POST', '/files', 'application/json'), ('PUT', path + '/chunks?offset=0', 'application/octet-stream'),
            ('POST', path + '/complete', 'application/json'), ('OPTIONS', path + '/download', form),
            ('GET', path + '/download', form), ('POST', path + '/download/', form),
            ('POST', '/files/AAAAAAAA-AAAA-4AAA-AAAA-AAAAAAAAAAAA/download', form),
            ('POST', '/files/not-a-uuid/download', form), ('POST', path + '/download', 'application/json')):
        result = await client.request(method, target, content=b'ticket=file_invalid',
            headers={**native, 'Origin': 'null', 'Content-Type': content_type,
                     'Access-Control-Request-Method': 'POST'})
        assert result.status_code == 403, (method, target, result.text)
        assert 'access-control-allow-origin' not in result.headers
        assert 'access-control-allow-credentials' not in result.headers
    result = await client.post(path + '/download', data={'ticket': 'file_invalid'},
        headers={'Origin': 'https://evil.invalid'})
    assert result.status_code == 403 and 'access-control-allow-origin' not in result.headers


async def test_sha_mismatch_is_committed_as_failed_and_empty_file_works(file_client):
    app, client, admin, device, native, web, root = file_client
    row = await create_native(file_client, b'abc', sha256='0'*64)
    result = await client.put(f'/files/{row["id"]}/chunks?offset=0', headers={**native,'Content-Type':'application/octet-stream'}, content=b'abc')
    assert result.status_code == 200
    result = await client.post(f'/files/{row["id"]}/complete', headers=native, json={})
    assert result.status_code == 409 and result.json()['error']['code'] == 'FILE_HASH_MISMATCH'
    assert (await client.get(f'/files/{row["id"]}', headers=native)).json()['transfer']['status'] == 'failed'
    assert (await client.get(f'/files/{row["id"]}/content', headers=native)).status_code == 409
    empty = await create_native(file_client, b'', name='empty.txt')
    assert (await upload(file_client, empty, b''))['status'] == 'complete'
    assert (await client.get(f'/files/{empty["id"]}/content', headers=native)).content == b''


async def test_crash_tail_is_discarded_and_symlinks_cannot_overwrite_files(file_client):
    app, client, admin, device, native, web, root = file_client
    row = await create_native(file_client, b'abcdef')
    headers = {**native,'Content-Type':'application/octet-stream'}
    assert (await client.put(f'/files/{row["id"]}/chunks?offset=0', headers=headers, content=b'abc')).status_code == 200
    path = root / (row['id'] + '.data')
    with path.open('ab') as handle:
        handle.write(b'uncommitted-tail')
    assert (await client.put(f'/files/{row["id"]}/chunks?offset=3', headers=headers, content=b'def')).status_code == 200
    assert path.read_bytes() == b'abcdef'
    other = await create_native(file_client, b'overwrite', name='other.txt')
    target = root / 'outside.txt'; target.write_text('preserve')
    (root / (other['id'] + '.data')).symlink_to(target)
    result = await client.put(f'/files/{other["id"]}/chunks?offset=0', headers=headers, content=b'overwrite')
    assert result.status_code == 503
    assert target.read_text() == 'preserve'


async def test_limits_and_cleanup_reclaim_expired_data(file_client, monkeypatch):
    app, client, admin, device, native, web, root = file_client
    row = await create_native(file_client, b'abc')
    await upload(file_client, row, b'abc')
    monkeypatch.setattr(files, 'MAX_OWNER_BYTES', 4)
    result = await client.post('/files', headers=native, json=metadata(b'zz'))
    assert result.status_code == 409 and result.json()['error']['code'] == 'FILE_QUOTA_EXCEEDED'
    oversized = await client.put(f'/files/{row["id"]}/chunks?offset=0', headers={**native,'Content-Type':'application/octet-stream'}, content=b'x'*(files.CHUNK_SIZE+1))
    assert oversized.status_code == 413
    await app.state.db.query("UPDATE device_file_transfers SET expires_at=now()-interval '1 second' WHERE id=$1", [row['id']])
    assert (await client.get(f'/files/{row["id"]}', headers=native)).status_code == 410
    assert await app.state.device_files.cleanup() == 1
    assert not (root / (row['id'] + '.data')).exists()
    assert not await app.state.db.one('SELECT * FROM device_file_chunks WHERE transfer_id=$1',[row['id']])
    result = await client.post('/files', headers=native, json=metadata(b'zz'))
    assert result.status_code == 200, result.text


async def test_cors_is_exact_and_has_no_cross_origin_cookies(file_client):
    _, client, _, _, native, _, _ = file_client
    good = await client.options('/files', headers={'Origin':'https://hnm.151051.xyz','Access-Control-Request-Method':'PUT','Access-Control-Request-Headers':'authorization,content-type'})
    assert good.status_code == 204 and good.headers['access-control-allow-origin'] == 'https://hnm.151051.xyz'
    assert 'access-control-allow-credentials' not in good.headers
    bad = await client.options('/files', headers={'Origin':'https://evil.invalid','Access-Control-Request-Method':'PUT'})
    assert bad.status_code == 403 and 'access-control-allow-origin' not in bad.headers
    bad = await client.options('/files', headers={'Origin':'https://hnm.151051.xyz','Access-Control-Request-Method':'DELETE'})
    assert bad.status_code == 403


@pytest.mark.parametrize('platform', ['ubuntu', 'windows', 'macos'])
async def test_policy_device_bearer_vs_owner_platform_staging(file_client, platform, monkeypatch):
    from backend.devices import LiveConnection
    app, client, actor, device, native, headers, _ = file_client
    base = f'/api/devices/{device}'
    data = b'content already staged by owner'
    staged = (await client.post(base + '/files', headers=headers, json=metadata(data))).json()['transfer']
    path = f'/files/{staged["id"]}'
    # A browser ticket only writes platform-owned staging; it never dispatches
    # a device command or accepts a destination on the computer.
    ticket_path = base + f'/files/{staged["id"]}/ticket'
    policy = (await client.get(base + '/permissions')).json()['policy']
    policy = (await client.put(base + '/permissions', headers=headers, json=policy)).json()['policy']
    ticket = (await client.post(ticket_path, headers=headers, json={'operation': 'upload'})).json()['ticket']
    await upload(file_client, staged, data, headers={'Authorization': 'Bearer ' + ticket})
    assert (await client.get(path + '/content', headers=native)).status_code == 403
    assert (await client.post('/files', headers=native, json=metadata(data))).status_code == 403
    assert (await app.state.device_files.owner_read(actor['id'], staged['id'])) == data
    assert not await app.state.db.query('SELECT id FROM device_tasks')
    # Explicitly unrestricted, acknowledged and attended retains transfer support.
    policy = (await client.put(base + '/permissions', headers=headers, json={**policy, 'noDeleteMove': False})).json()['policy']
    await app.state.db.query('UPDATE devices SET platform=$2 WHERE id=$1', [device, platform])
    live = LiveConnection(None, digest(native['Authorization'][7:]), enabled=True, platform=platform,
                          permissions_capable=True, offered_revision=policy['revision'])
    app.state.devices.connections[device] = live
    assert (await client.get(path + '/content', headers=native)).status_code == 409
    live.permissions_revision = policy['revision']
    assert (await client.get(path + '/content', headers=native)).content == data
    live.unattended = True
    assert (await client.get(path + '/content', headers=native)).status_code == 403
    # An already authenticated HTTP request cannot inherit a later socket's
    # ACK, even if the owner hasn't changed the policy between connections.
    live.unattended = False
    service = app.state.device_files
    request = SimpleNamespace(headers={'authorization': native['Authorization']})
    monkeypatch.setattr(files, 'READ_SIZE', 4)
    for change in ('reconnect', 'revision'):
        principal = await service.native(request)
        body = (await service.download(principal, staged['id'], request)).body_iterator
        assert await anext(body) == data[:4]
        if change == 'reconnect':
            live = app.state.devices.connections[device] = replace(live)
        else:
            policy = {**policy, 'revision': policy['revision'] + 1}
            await app.state.db.query('UPDATE devices SET permission_policy=$2 WHERE id=$1', [device, policy])
            live.permissions_revision = live.offered_revision = policy['revision']
        with pytest.raises(DomainError) as exc:
            await anext(body)
        assert exc.value.code == 'DEVICE_PERMISSIONS_CHANGED'
    assert (await client.get(path + '/content', headers=native)).content == data


@pytest.mark.parametrize('platform,version,seen', [('ubuntu', '0.5.0', False), ('ubuntu', '0.4.0', True),
    ('windows', '0.10.0', False), ('windows', '0.9.5', True), ('macos', '0.8.12', False), ('macos', '0.8.11', True)])
async def test_disconnected_new_or_previously_negotiated_device_cannot_use_native_io(file_client, platform, version, seen):
    app, client, actor, device, native, headers, _ = file_client
    await app.state.db.query('UPDATE devices SET platform=$2,client_version=$3,permission_protocol_seen=$4 WHERE id=$1',
                             [device, platform, version, seen])
    url = f'/api/devices/{device}/permissions'
    policy = (await client.get(url)).json()['policy']
    for configured in (False, True):
        if configured:
            assert (await client.put(url, headers=headers, json={**policy, 'noDeleteMove': False})).status_code == 200
        assert (await client.post('/files', headers=native, json=metadata())).json()['error']['code'] == 'DEVICE_PERMISSIONS_PENDING'
        assert not await app.state.db.query('SELECT id FROM device_file_transfers')
        assert not (await client.get(url)).json()['supported']
