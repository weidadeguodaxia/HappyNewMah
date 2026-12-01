import importlib.util
import json
from pathlib import Path
import ssl
from uuid import uuid4

import pytest
from backend.runtime_client import RuntimeError
from test_feishu import seed, body, credential_key
from test_profile_configuration import modules, native, bootstrap, load_module

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def extended_native(native, modules):
    module = modules[0]; old = module.Supervisor
    load_module('test_runtime_feishu_extension', ROOT / 'deployment/feishu/runtime_feishu.py').install(module)
    try: yield module.Supervisor(native.root)
    finally: module.Supervisor = old


def payload():
    return {'action': 'feishu_apply', 'profile': 'default', 'operation_id': str(uuid4()), 'binding_version': 3,
        'app_id': 'cli_test01234567', 'app_secret': 'TestFeishuSecret_0123456789', 'allowed_users': [], 'group_policy': 'open'}


def test_native_scope_preserves_settings_and_secrets(extended_native):
    native = extended_native; bootstrap(native); home = native.profile_home('default')
    config = json.loads((home / 'config.yaml').read_bytes()); config['other'] = {'kept': True}
    (home / 'config.yaml').write_text(json.dumps(config))
    with (home / '.env').open('a') as env: env.write('# existing\nOTHER_SECRET=stay_secret\nFEISHU_ALLOW_ALL_USERS=false\n')
    request = payload(); result = native.handle(request)
    assert result['ok'], result
    assert result['feishu']['operationId'] == request['operation_id'] and not result['feishu']['connected']
    assert request['app_secret'] not in json.dumps(result)
    assert json.loads((home / 'config.yaml').read_bytes())['other'] == {'kept': True}
    env = (home / '.env').read_text()
    assert 'OTHER_SECRET=stay_secret' in env and '# existing' in env
    assert env.count('FEISHU_ALLOW_ALL_USERS=') == 1 and 'FEISHU_ALLOW_ALL_USERS=true' in env
    assert 'FEISHU_GROUP_POLICY=open' in env
    assert request['app_secret'] not in (home / '.hm-feishu-applied.json').read_text()
    request.update(allowed_users=['ou_userone001'], group_policy='allowlist', operation_id=str(uuid4()))
    assert native.handle(request)['ok']
    env = (home / '.env').read_text()
    assert 'FEISHU_ALLOW_ALL_USERS=false' in env and 'FEISHU_ALLOWED_USERS=ou_userone001' in env


def test_native_refuses_global_allow_all(extended_native):
    native = extended_native; bootstrap(native); home = native.profile_home('default')
    with (home / '.env').open('a') as env: env.write('\nGATEWAY_ALLOW_ALL_USERS=true\n')
    before = (home / '.env').read_bytes(), (home / 'config.yaml').read_bytes()
    assert native.handle(payload()) == {'ok': False, 'code': 'FEISHU_CUSTOM_POLICY'}
    assert before == ((home / '.env').read_bytes(), (home / 'config.yaml').read_bytes())


def test_tls_clienthello_sni_checked():
    eg = load_module('test_feishu_tls_sni', ROOT / 'deployment/feishu/egress.py')
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    connection = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname='open.feishu.cn')
    with pytest.raises(ssl.SSLWantReadError): connection.do_handshake()
    hello = outgoing.read()
    assert eg.tls_server_name(hello) == 'open.feishu.cn'
    with pytest.raises((ValueError, IndexError)): eg.tls_server_name(hello[:30])


class FakeRuntime:
    def __init__(self, owner, connect, fail):
        self.owner = str(owner); self.running = True; self.applied = None
        self.connect = connect; self.fail = fail; self.calls = []
    async def call(self, p):
        op = p['op']; self.calls.append(op if op != 'profile' else p['operation'])
        if op == 'list_users':
            return {'users': [{'user_id': self.owner, 'container_id': 'fixture', 'state': 'ready'}],
                'runtimeIntegrationAllowed': True, 'network': 'none', 'feishuConfigurationVersion': 1,
                'limits': {'max_profiles': 5, 'max_named_profiles': 4, 'max_running': 2, 'max_users': 16, 'max_running_users': 8}}
        if op == 'status_user':
            return {'user_id': self.owner, 'state': 'ready', 'container_id': 'fixture', 'container_present': True, 'running': True, 'volume_present': True}
        if op == 'profile':
            if p['operation'] == 'stop': self.running = False
            if p['operation'] == 'start': self.running = True
            return {'operation': 'list', 'user_id': self.owner,
                'profiles': [{'name': 'default', 'running': self.running, 'enabled': False, 'uncertain': False}],
                'runtime_observations': [{'name': 'default', 'state': 'running' if self.running else 'stopped', 'enabled': False}]}
        if op == 'feishu_apply':
            if self.fail: raise RuntimeError('HOST_FEISHU_EGRESS_UNAVAILABLE')
            self.applied = (p['operation_id'], p['binding_version'])
        if op in ('feishu_apply', 'feishu_status'):
            return {'user_id': self.owner, 'profile': 'default', 'feishu': {
                'state': 'running' if self.running else 'stopped', 'operationId': self.applied[0] if self.applied else None,
                'bindingVersion': self.applied[1] if self.applied else None, 'connected': self.connect and self.running and self.applied is not None}}
        raise AssertionError(op)


@pytest.mark.parametrize('connected,fail', [(True, False), (False, False), (False, True)])
async def test_setup_needs_connection_and_restores_gateway(app_client, credential_key, monkeypatch, connected, fail):
    app, client, db, profile, path, headers = await seed(app_client)
    assert (await client.post(path, headers=headers, json=body())).status_code == 200
    headers['Idempotency-Key'] = str(uuid4())
    first = await client.post(path + '/apply', headers=headers, json={'expectedVersion': 1})
    assert first.status_code == 200, first.text
    replay = await client.post(path + '/apply', headers=headers, json={'expectedVersion': 1})
    assert replay.status_code == 200 and replay.json()['replayed']
    blocked = await client.post(path, headers={**headers, 'Idempotency-Key': str(uuid4())}, json=body(1))
    assert blocked.status_code == 409
    fake = FakeRuntime(profile['owner_id'], connected, fail); app.state.worker.runtime = fake
    if not connected:
        async def no_wait(_): pass
        monkeypatch.setattr('backend.feishu_setup.asyncio.sleep', no_wait)
    await app.state.worker.drain()
    job = await db.one('SELECT * FROM operations WHERE id=$1', [first.json()['operation']['id']])
    row = await db.one('SELECT * FROM channel_bindings WHERE profile_id=$1', [profile['id']])
    assert fake.running and 'stop' in fake.calls and 'start' in fake.calls
    assert body()['appSecret'] not in json.dumps(job, default=str)
    if connected: assert job['status'] == 'succeeded' and row['connection_verified_at'] is not None
    elif fail: assert job['status'] == 'failed' and job['last_error'] == 'HOST_FEISHU_EGRESS_UNAVAILABLE' and row['applied_version'] is None
    else: assert job['status'] == 'failed' and job['last_error'] == 'FEISHU_CONNECTION_TIMEOUT' and row['applied_version'] == 1 and row['connection_verified_at'] is None


async def test_egress_forwards_only_matching_sni(tmp_path, monkeypatch):
    import asyncio, socket
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    eg = load_module('test_feishu_egress_forward', ROOT / 'deployment/feishu/egress.py')
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'open.feishu.cn')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(timezone.utc)-timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc)+timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('open.feishu.cn')]), critical=False).sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path/'cert', tmp_path/'key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert_path, key_path)
    async def reply(reader, writer):
        await reader.read(100); writer.write(b'accepted'); await writer.drain(); writer.close()
    upstream = await asyncio.start_server(reply, '127.0.0.1', 0, ssl=context)
    port = upstream.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()
    original_dns, original_connect = loop.getaddrinfo, asyncio.open_connection
    async def dns(host, port, **kwargs):
        assert host == 'open.feishu.cn'
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', port))]
    async def connect(host, ignored): return await original_connect(host, port)
    monkeypatch.setattr(loop, 'getaddrinfo', dns)
    monkeypatch.setattr(eg, 'public_address', lambda ip: True)
    monkeypatch.setattr(eg.Egress, 'authorized', staticmethod(lambda uid: True))
    monkeypatch.setattr(eg.asyncio, 'open_connection', connect)
    server = await asyncio.start_unix_server(lambda r,w: eg.Egress().handle('test',r,w), path=str(tmp_path/'egress.sock'))
    def client(sni):
        sock = socket.socket(socket.AF_UNIX); sock.settimeout(5); sock.connect(str(tmp_path/'egress.sock'))
        sock.sendall(b'CONNECT open.feishu.cn:443 HTTP/1.0\r\n\r\n')
        assert b'200 Connection Established' in sock.recv(1024)
        tls = ssl._create_unverified_context().wrap_socket(sock, server_hostname=sni)
        tls.sendall(b'hello'); result = tls.recv(100); tls.close(); return result
    try:
        assert await asyncio.to_thread(client, 'open.feishu.cn') == b'accepted'
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            await asyncio.to_thread(client, 'evil.example')
    finally:
        server.close(); upstream.close(); await server.wait_closed(); await upstream.wait_closed()
        monkeypatch.setattr(loop, 'getaddrinfo', original_dns)


async def test_setup_requires_live_permissions_csrf_and_binding_version(app_client, credential_key):
    _, client, db, profile, path, headers = await seed(app_client)
    assert (await client.post(path, headers=headers, json=body())).status_code == 200
    headers['Idempotency-Key'] = str(uuid4())
    assert (await client.post(path+'/apply', headers={**headers, 'X-CSRF-Token': 'bad'}, json={'expectedVersion': 1})).status_code == 403
    assert (await client.post(path+'/apply', headers=headers, json={'expectedVersion': 0})).status_code == 409
    await db.query("UPDATE users SET role='user' WHERE id=$1", [profile['owner_id']])
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false')")
    assert (await client.post(path+'/apply', headers=headers, json={'expectedVersion': 1})).status_code == 403
    await db.query("UPDATE user_groups SET permissions=jsonb_set(jsonb_set(permissions,'{startProfile}','true'),'{bindChannels}','false')")
    assert (await client.post(path+'/apply', headers=headers, json={'expectedVersion': 1})).status_code == 403


async def test_interrupted_stopped_gateway_is_restored_after_retry_failure(app_client, credential_key):
    app, client, db, profile, path, headers = await seed(app_client)
    assert (await client.post(path, headers=headers, json=body())).status_code == 200
    first = await client.post(path+'/apply', headers={**headers, 'Idempotency-Key':str(uuid4())}, json={'expectedVersion': 1})
    op_id = first.json()['operation']['id']
    await db.query("UPDATE operations SET input=$2,status='retry' WHERE id=$1", [op_id, {'bindingVersion': 1, 'restoreRunning': True}])
    fake = FakeRuntime(profile['owner_id'], False, True); fake.running = False; app.state.worker.runtime = fake
    await app.state.worker.drain()
    job = await db.one('SELECT status,last_error FROM operations WHERE id=$1', [op_id])
    assert fake.running and job == {'status': 'failed', 'last_error': 'HOST_FEISHU_EGRESS_UNAVAILABLE'}


@pytest.mark.parametrize('fail_apply', [False, True])
@pytest.mark.browser
async def test_browser_shows_waiting_then_result(app_client, credential_key, fail_apply):
    import asyncio, socket, uvicorn
    from playwright.async_api import async_playwright, expect
    from backend.app import create_app
    from backend.db import Database
    _, client, db, profile, path, headers = await seed(app_client)
    assert (await client.post(path, headers=headers, json=body())).status_code == 200
    _, _, admin, password = app_client
    fake = FakeRuntime(profile['owner_id'], False, fail_apply)
    listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(64)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_app(Database(schema=db.schema), origin=base, runtime_enabled=True, runtime=fake), log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started: break
            if task.done(): await task
            await asyncio.sleep(.01)
        else: raise AssertionError('Server failed to start')
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width':390,'height':844})
                errors=[]; page.on('pageerror', lambda error: errors.append(str(error)))
                await page.goto(base)
                await page.get_by_label('用户名',exact=True).fill(admin['username'])
                await page.get_by_label('密码',exact=True).fill(password)
                await page.get_by_role('button',name='进入工作台').click()
                await page.get_by_role('button',name='配置飞书验收的飞书').click()
                await page.get_by_role('button',name='查看已保存配置').click()
                await page.get_by_role('button',name='开始配置',exact=True).click()
                await expect(page.get_by_text('正在配置飞书并重启 Hermes，请稍等。系统会确认飞书连接后显示结果。')).to_be_visible()
                await expect(page.get_by_role('button',name='正在配置')).to_be_disabled()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                if fail_apply:
                    await expect(page.get_by_text('飞书网络出口尚未就绪，请联系管理员。')).to_be_visible(timeout=15000)
                    assert (await db.one('SELECT connection_verified_at FROM channel_bindings'))['connection_verified_at'] is None
                else:
                    fake.connect = True
                    await expect(page.get_by_text('飞书接入成功，Hermes 已重启并验证飞书长连接。')).to_be_visible(timeout=15000)
                    assert (await db.one('SELECT connection_verified_at FROM channel_bindings'))['connection_verified_at'] is not None
                assert not errors
            finally: await browser.close()
    finally:
        server.should_exit=True; await asyncio.wait_for(task,15); listener.close()
