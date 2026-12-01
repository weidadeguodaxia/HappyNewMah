"""Transient network sharing: separate consent, owner binding, and flow control."""
import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.devices import LiveConnection, DeviceService
from backend.device_network import (CHUNK, configure_network, open_device_tunnel,
                                    receive_network_message, validate_destination, close_device_tunnels)
from backend.domain import DomainError

OWNER = '11111111-1111-4111-8111-111111111111'
DEVICE = '22222222-2222-4222-8222-222222222222'


class DB:
    def __init__(self):
        self.row = {'id': DEVICE, 'owner_id': OWNER, 'permissions': {'startProfile': True}, 'revoked_at': None,
                    'platform': 'windows', 'client_version': '0.4.0', 'permission_protocol_seen': False, 'permission_configured': False, 'permission_policy': {'noDeleteMove': True, 'protect': False, 'directories': [], 'revision': 1}}
    async def one(self, sql, params):
        if "d.token_hash" in sql:
            return self.row if self.row['permissions']['startProfile'] and not self.row['revoked_at'] else None
        raise AssertionError('Unexpected SQL')
    async def query(self, sql, params=()):
        return [self.row]


class Socket:
    def __init__(self):
        self.messages = asyncio.Queue()
    async def send_json(self, value):
        await self.messages.put(value)


async def connection():
    db = DB()
    service = DeviceService(db)
    ws = Socket()
    live = LiveConnection(ws, 'hash', enabled=False)
    configure_network(live, {'protocol': 1, 'enabled': True}, initial=True)
    service.connections[DEVICE] = live
    return db, service, live, ws


async def opened_tunnel():
    db, service, live, ws = await connection()
    pending = asyncio.create_task(open_device_tunnel(db, service, OWNER, DEVICE, 'example.com', 443))
    opening = await asyncio.wait_for(ws.messages.get(), 1)
    assert opening['type'] == 'proxy.open'
    await receive_network_message(live, {'type': 'proxy.opened', 'streamId': opening['streamId']})
    return db, service, live, ws, await pending


@pytest.mark.parametrize('host,port', [('127.0.0.1', 443), ('169.254.169.254', 80), ('10.1.2.3', 80),
    ('100.100.100.200', 443), ('::1', 443), ('::ffff:127.0.0.1', 443), ('64:ff9b::a00:1', 443),
    ('localhost', 443), ('server.local', 443), ('example.com/path', 443), ('user@example.com', 443),
    ('example.com', 22), ('example.com', True), ('example.com\r\n', 443)])
def test_proxy_target_rejects_private_and_ambiguous_values(host, port):
    with pytest.raises(DomainError):
        validate_destination(host, port)


def test_network_protocol_is_independent_of_desktop_control_and_legacy_default_off():
    live = LiveConnection(None, 'hash', enabled=False)
    assert not live.network_enabled and not live.network_capable
    configure_network(live, {'protocol': 1, 'enabled': True}, initial=True)
    assert live.network_enabled and not live.enabled
    for value in ({'protocol': True, 'enabled': True}, {'protocol': 1, 'enabled': 1}, {'protocol': 1, 'enabled': True, 'host': 'x'}):
        with pytest.raises(DomainError): configure_network(live, value)


async def test_network_stream_roundtrip_chunk_ack_and_normal_eof():
    _, _, live, ws, stream = await opened_tunnel()
    try:
        # Desktop consent is off; explicit network consent suffices.
        assert not live.enabled and live.network_enabled
        writing = asyncio.create_task(stream.write(b'x' * (CHUNK + 7)))
        first = await ws.messages.get()
        assert first['seq'] == 1 and len(base64.b64decode(first['data'])) == CHUNK
        await asyncio.sleep(0)
        assert not writing.done() and ws.messages.empty()
        await receive_network_message(live, {'type': 'proxy.ack', 'streamId': stream.id, 'seq': 1})
        second = await ws.messages.get()
        assert second['seq'] == 2 and base64.b64decode(second['data']) == b'x' * 7
        await receive_network_message(live, {'type': 'proxy.ack', 'streamId': stream.id, 'seq': 2})
        await writing
        await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1,
                                             'data': base64.b64encode(b'response').decode()})
        assert await stream.read(3) == b'res'
        assert (await ws.messages.get())['type'] == 'proxy.ack'
        await receive_network_message(live, {'type': 'proxy.close', 'streamId': stream.id})
        assert await stream.read() == b'ponse'
        assert await stream.read() == b''
    finally:
        await stream.close()


async def test_wrong_owner_disabled_and_revoked_device_do_not_open_streams():
    db, service, live, ws = await connection()
    with pytest.raises(DomainError) as error:
        await open_device_tunnel(db, service, str(uuid4()), DEVICE, 'example.com', 443)
    assert error.value.status == 404 and ws.messages.empty()
    live.network_enabled = False
    with pytest.raises(DomainError) as error:
        await open_device_tunnel(db, service, OWNER, DEVICE, 'example.com', 443)
    assert error.value.code == 'DEVICE_PROXY_DISABLED' and ws.messages.empty()
    live.network_enabled = True
    db.row['revoked_at'] = 'revoked'
    with pytest.raises(DomainError):
        await open_device_tunnel(db, service, OWNER, DEVICE, 'example.com', 443)
    assert ws.messages.empty()


@pytest.mark.parametrize('platform,version', [('windows', '0.10.0'), ('macos', '0.8.12')])
async def test_device_egress_requires_current_socket_ack_even_for_unrestricted_policy(platform, version):
    db, service, live, ws = await connection()
    db.row.update(platform=platform, client_version=version)
    db.row['permission_policy'].update(noDeleteMove=False)
    live.platform = platform

    async def denied():
        for selected, code in ((DEVICE, 'DEVICE_PERMISSION_DENIED'), (None, 'DEVICE_PROXY_UNAVAILABLE')):
            with pytest.raises(DomainError) as exc:
                await open_device_tunnel(db, service, OWNER, selected, 'example.com', 443)
            assert exc.value.code == code
        assert ws.messages.empty()

    await denied()  # version is not a capability
    live.permissions_capable = True
    live.offered_revision = 1
    await denied()
    live.permissions_revision = 1
    opening = asyncio.create_task(open_device_tunnel(db, service, OWNER, None, 'example.com', 443))
    frame = await asyncio.wait_for(ws.messages.get(), 1)
    await receive_network_message(live, {'type': 'proxy.opened', 'streamId': frame['streamId']})
    await (await opening).close(notify=False)
    db.row['permission_policy']['revision'] = live.offered_revision = 2
    await denied()
    live.permissions_revision = 2
    live.unattended = True
    await denied()
    service.connections[DEVICE] = LiveConnection(ws, 'hash', platform=platform, permissions_capable=True,
        offered_revision=2, network_capable=True, network_enabled=True)
    await denied()  # the new connection cannot inherit the old ACK


async def test_network_revocation_unblocks_pending_reader_and_writer_without_replay():
    _, service, live, ws, stream = await opened_tunnel()
    reading = asyncio.create_task(stream.read())
    writing = asyncio.create_task(stream.write(b'request'))
    await ws.messages.get()
    live.network_enabled = False
    await close_device_tunnels(live, 'DEVICE_PROXY_DISABLED')
    with pytest.raises(ConnectionError): await reading
    with pytest.raises(ConnectionError): await writing
    assert not live.network_streams
    # An in-flight late ACK cannot recreate a revoked stream.
    await receive_network_message(live, {'type': 'proxy.ack', 'streamId': stream.id, 'seq': 1})
    assert not live.network_streams
    assert service.connections[DEVICE] is live


async def test_invalid_stream_sequence_and_limit_fail_closed():
    _, _, live, _, stream = await opened_tunnel()
    try:
        with pytest.raises(DomainError):
            await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 2, 'data': 'eA=='})
        with pytest.raises(DomainError):
            await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1, 'data': 'not base64!'})
        stream.received_bytes = 512 * 1024 * 1024
        await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1, 'data': 'eA=='})
        assert stream.closed and stream.error == 'DEVICE_PROXY_LIMIT'
    finally:
        await stream.close()


async def test_real_websocket_network_only_consent_and_switch_revocation(app_client):
    """Real PostgreSQL/ASGI WSS flow, with a bounded device protocol peer."""
    from backend.app import create_app
    from backend.db import Database
    from starlette.testclient import TestClient
    app, _, actor, password = app_client
    schema = app.state.db.schema
    def run():
        service_app = create_app(Database(schema=schema), runtime_enabled=True, run_worker=False)
        with TestClient(service_app, base_url='http://127.0.0.1:4174') as client:
            response = client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'},
                                   json={'username': actor['username'], 'password': password})
            assert response.status_code == 200
            headers = {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': response.json()['csrfToken']}
            pairing = client.post('/api/devices/pairings', headers=headers, json={}).json()
            paired = client.post('/device/pair', json={'code': pairing['code'], 'name': 'Network-only PC',
                                 'platform': 'windows', 'clientVersion': '0.4.0'}).json()
            device = paired['deviceId']
            with client.websocket_connect('/device/connect', headers={'Authorization': 'Bearer ' + paired['token']}) as ws:
                ws.send_json({'type': 'hello', 'protocol': 1, 'name': 'Network-only PC', 'platform': 'windows',
                              'clientVersion': '0.4.0', 'enabled': False, 'running': [],
                              'network': {'protocol': 1, 'enabled': True}})
                assert ws.receive_json()['type'] == 'welcome'
                view = client.get('/api/devices').json()['devices'][0]
                assert view['networkEnabled'] and view['supportsNetwork'] and not view['enabled']
                future = client.portal.start_task_soon(open_device_tunnel, service_app.state.db,
                                                      service_app.state.devices, str(actor['id']), device, 'example.com', 443)
                opening = ws.receive_json()
                assert opening['type'] == 'proxy.open'
                ws.send_json({'type': 'proxy.opened', 'streamId': opening['streamId']})
                stream = future.result(timeout=3)
                writing = client.portal.start_task_soon(stream.write, b'opaque TLS bytes')
                request = ws.receive_json()
                assert base64.b64decode(request['data']) == b'opaque TLS bytes'
                ws.send_json({'type': 'proxy.ack', 'streamId': stream.id, 'seq': 1})
                writing.result(timeout=3)
                reading = client.portal.start_task_soon(stream.read)
                ws.send_json({'type': 'proxy.data', 'streamId': stream.id, 'seq': 1, 'data': 'cmVzcG9uc2U='})
                assert ws.receive_json()['type'] == 'proxy.ack'
                assert reading.result(timeout=3) == b'response'
                waiting = client.portal.start_task_soon(stream.read)
                ws.send_json({'type': 'heartbeat', 'enabled': False, 'running': [], 'network': {'protocol': 1, 'enabled': False}})
                closed = ws.receive_json()
                assert closed['type'] == 'proxy.close' and closed['streamId'] == stream.id
                assert ws.receive_json()['type'] == 'heartbeat_ack'
                with pytest.raises(ConnectionError): waiting.result(timeout=3)
                assert not client.get('/api/devices').json()['devices'][0]['networkEnabled']
    await asyncio.wait_for(asyncio.to_thread(run), 20)


async def test_half_close_request_still_receives_delayed_response():
    _, _, live, ws, stream = await opened_tunnel()
    try:
        await stream.write_eof()
        assert (await ws.messages.get())['type'] == 'proxy.eof'
        assert not stream.closed
        reading = asyncio.create_task(stream.read())
        await asyncio.sleep(.02)
        assert not reading.done()
        await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1,
                                             'data': base64.b64encode(b'delayed response').decode()})
        assert await reading == b'delayed response'
        assert (await ws.messages.get())['type'] == 'proxy.ack'
        await receive_network_message(live, {'type': 'proxy.eof', 'streamId': stream.id})
        assert await stream.read() == b'' and stream.closed
        with pytest.raises(ConnectionError): await stream.write(b'more')
    finally:
        await stream.close()


async def test_remote_half_close_preserves_upload_and_final_buffer():
    _, _, live, ws, stream = await opened_tunnel()
    try:
        await receive_network_message(live, {'type': 'proxy.data', 'streamId': stream.id, 'seq': 1,
                                             'data': base64.b64encode(b'final bytes').decode()})
        assert await stream.read(2) == b'fi'
        assert (await ws.messages.get())['type'] == 'proxy.ack'
        await receive_network_message(live, {'type': 'proxy.eof', 'streamId': stream.id})
        writing = asyncio.create_task(stream.write(b'upload after remote EOF'))
        data = await ws.messages.get()
        assert base64.b64decode(data['data']) == b'upload after remote EOF'
        await receive_network_message(live, {'type': 'proxy.ack', 'streamId': stream.id, 'seq': 1})
        await writing
        assert not stream.closed
        await stream.write_eof()
        assert (await ws.messages.get())['type'] == 'proxy.eof'
        assert await stream.read() == b'nal bytes'
        assert await stream.read() == b''
    finally:
        await stream.close()
