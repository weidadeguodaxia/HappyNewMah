"""DNS failure preservation, certificate rollback, and real bounded WS transport."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
from http import HTTPStatus
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deployment.device_ingress import deploy_certificate as certificate
from deployment.device_ingress import dns_sync as dns


ADDRESS = '223.72.111.91'


def record(**changes):
    return {'id': 'b' * 32, 'type': 'A', 'name': dns.NAME, 'content': ADDRESS,
            'ttl': 120, 'proxied': False, **changes}


class Cloudflare:
    def __init__(self, records=()):
        self.current = list(records)
        self.calls = []

    def records(self):
        return '/zones/' + 'a' * 32 + '/dns_records', self.current

    def api(self, method, path, data):
        self.calls.append((method, path, data))
        return {'id': 'b' * 32, **data}


class DNSTests(unittest.TestCase):
    def test_equal_address_makes_no_write(self):
        client = Cloudflare([record()])
        self.assertEqual(dns.synchronize(client, lambda: ADDRESS)['action'], 'unchanged')
        self.assertFalse(client.calls)

    def test_new_record_is_direct_a_with_short_ttl(self):
        client = Cloudflare()
        result = dns.synchronize(client, lambda: ADDRESS)
        self.assertEqual(result['action'], 'created')
        method, path, data = client.calls[0]
        self.assertEqual(method, 'POST')
        self.assertEqual(data, {key: record()[key] for key in ('type', 'name', 'content', 'ttl', 'proxied')})
        self.assertNotIn('u.device', path)

    def test_changed_address_updates_only_existing_record(self):
        client = Cloudflare([record(content='1.1.1.1')])
        self.assertEqual(dns.synchronize(client, lambda: ADDRESS)['action'], 'updated')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], 'PATCH')
        self.assertTrue(client.calls[0][1].endswith('/' + 'b' * 32))

    def test_orange_cloud_is_disabled_even_when_ip_unchanged(self):
        client = Cloudflare([record(proxied=True)])
        dns.synchronize(client, lambda: ADDRESS)
        self.assertFalse(client.calls[0][2]['proxied'])

    def test_conflicts_are_not_deleted(self):
        for existing in ([record(type='CNAME')], [record(type='AAAA')], [record(), record()]):
            with self.subTest(existing=existing):
                client = Cloudflare(existing)
                with self.assertRaises(dns.SyncError):
                    dns.synchronize(client, lambda: ADDRESS)
                self.assertFalse(client.calls)

    def test_failed_lookup_preserves_record(self):
        client = Cloudflare([record()])
        def fail():
            raise dns.SyncError('DNS failed')
        with self.assertRaises(dns.SyncError):
            dns.synchronize(client, fail)
        self.assertFalse(client.calls)

    def test_private_ipv4_and_ipv6_are_rejected(self):
        for value in ('127.0.0.1', '10.88.2.10', '::1', '2606:4700:4700::1111'):
            client = Cloudflare([record()])
            with self.subTest(address=value), self.assertRaises(dns.SyncError):
                dns.synchronize(client, lambda: value)
            self.assertFalse(client.calls)

    def test_empty_or_ambiguous_source_answer_is_rejected(self):
        for value in ('', '127.0.0.1\n', '1.1.1.1\n8.8.8.8\n'):
            with self.subTest(answer=value), patch.object(dns.subprocess, 'run') as run:
                run.return_value.stdout = value
                with self.assertRaises(dns.SyncError):
                    dns.resolve_source()

    def test_source_cname_is_resolved_to_ipv4_not_copied(self):
        with patch.object(dns.subprocess, 'run') as run:
            run.return_value.stdout = 'another.ddns.example.\n' + ADDRESS + '\n'
            self.assertEqual(dns.resolve_source(), ADDRESS)

    def test_unconfirmed_update_does_not_report_success(self):
        client = Cloudflare([record(content='1.1.1.1')])
        client.api = lambda *_: record(content='1.1.1.1')
        with self.assertRaises(dns.SyncError):
            dns.synchronize(client, lambda: ADDRESS)

    def test_api_errors_do_not_leak_token_or_body(self):
        client = dns.Cloudflare('private-token-not-for-logs')
        with patch.object(dns.urllib.request, 'urlopen', side_effect=OSError('private-token-not-for-logs')):
            with self.assertRaises(dns.SyncError) as caught:
                client.api('GET', '/zones')
        self.assertNotIn('private-token', str(caught.exception))


class DualDNSTests(unittest.TestCase):
    def test_unicom_uses_separate_allowlisted_a_record(self):
        client = Cloudflare()
        result = dns.synchronize(client, lambda: '111.192.24.202', name='u.device.hnm.151051.xyz')
        self.assertEqual(result['source'], 'home.ddns.151051.com')
        self.assertEqual(client.calls[0][2]['name'], 'u.device.hnm.151051.xyz')
        self.assertFalse(client.calls[0][2]['proxied'])

    def test_unapproved_name_or_source_is_rejected_before_io(self):
        for name in ('hnm.151051.xyz', 'evil.invalid'):
            with self.assertRaises(dns.SyncError): dns.synchronize(Cloudflare(), lambda: ADDRESS, name=name)
        with patch.object(dns.subprocess, 'run') as run:
            with self.assertRaises(dns.SyncError): dns.resolve_source('evil.invalid')
            run.assert_not_called()


class CertificateTests(unittest.TestCase):
    def test_failed_deployment_restores_exact_previous_pair(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            old, new = root / 'tls', root / 'new'
            old.mkdir(); new.mkdir()
            for item in certificate.FILES:
                (old / item).write_bytes(('old-' + item).encode())
                (new / item).write_bytes(('new-' + item).encode())
            with self.assertRaises(RuntimeError):
                with certificate.replace_pair(new, old):
                    self.assertEqual((old / 'privkey.pem').read_bytes(), b'new-privkey.pem')
                    raise RuntimeError('reload failed')
            for item in certificate.FILES:
                self.assertEqual((old / item).read_bytes(), ('old-' + item).encode())
                self.assertEqual(stat.S_IMODE((old / item).stat().st_mode), 0o600)

    def test_failed_first_deployment_removes_incomplete_pair(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            new = root / 'new'; new.mkdir()
            for item in certificate.FILES:
                (new / item).write_text('candidate')
            with self.assertRaises(RuntimeError):
                with certificate.replace_pair(new, root / 'tls'):
                    raise RuntimeError('invalid configuration')
            self.assertEqual(list((root / 'tls').iterdir()), [])

    def test_other_certificate_lineage_is_ignored(self):
        with patch.object(certificate.os, 'geteuid', return_value=0), \
             patch.dict(certificate.os.environ, {'RENEWED_LINEAGE': '/etc/letsencrypt/live/happynewmah'}), \
             patch.object(certificate, 'validate') as validate:
            certificate.main()
            validate.assert_not_called()


@unittest.skipUnless(importlib.util.find_spec('websockets'), 'Run transport tests in the dedicated device host runtime')
class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from websockets.asyncio.server import serve
        from deployment.device_ingress import transport
        self.transport = transport
        self.server = await serve(transport.probe, '127.0.0.1', 0, process_request=transport.process_request,
                                  max_size=1024, max_queue=1, compression=None, close_timeout=0.2)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def request(self, path, method='GET'):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        writer.write(f'{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'.encode())
        await writer.drain()
        result = await asyncio.wait_for(reader.read(), 3)
        writer.close(); await writer.wait_closed()
        return result

    async def test_health_reports_only_transport_probe_scope(self):
        response = await self.request('/health')
        self.assertIn(b'200 OK', response)
        payload = json.loads(response.split(b'\r\n\r\n', 1)[1])
        self.assertEqual(payload, {'ok': True, 'scope': 'transport-probe'})

    async def test_real_websocket_ping_and_clean_close(self):
        from websockets.asyncio.client import connect
        async with connect(f'ws://127.0.0.1:{self.port}/transport/probe') as client:
            await client.send('ping')
            self.assertEqual(json.loads(await client.recv()), {'type': 'pong', 'scope': 'transport-probe'})
            await client.wait_closed()
            self.assertEqual(client.close_code, 1000)

    async def test_commands_are_rejected_instead_of_executed(self):
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosedError
        async with connect(f'ws://127.0.0.1:{self.port}/transport/probe') as client:
            await client.send('{"command":"whoami"}')
            with self.assertRaises(ConnectionClosedError):
                await client.recv()
            self.assertEqual(client.close_code, 1008)

    async def test_oversized_frame_is_rejected(self):
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosedError
        async with connect(f'ws://127.0.0.1:{self.port}/transport/probe') as client:
            await client.send('x' * 2048)
            with self.assertRaises(ConnectionClosedError):
                await client.recv()
            self.assertEqual(client.close_code, 1009)

    async def test_device_binding_and_files_remain_closed(self):
        for path in ('/device/connect', '/files'):
            response = await self.request(path)
            self.assertIn(b'503 Service Unavailable', response)

    async def test_unknown_path_is_not_a_websocket_endpoint(self):
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus
        with self.assertRaises(InvalidStatus) as caught:
            async with connect(f'ws://127.0.0.1:{self.port}/other'):
                pass
        self.assertEqual(caught.exception.response.status_code, HTTPStatus.NOT_FOUND)

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_actual_nginx_tls_health_and_websocket_proxy(self):
        from websockets.asyncio.client import connect
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                            '-subj', '/CN=' + dns.NAME, '-addext', 'subjectAltName=DNS:' + dns.NAME,
                            '-keyout', str(root / 'privkey.pem'), '-out', str(root / 'fullchain.pem')],
                           check=True, capture_output=True, timeout=15)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
            source = Path(__file__).resolve().parents[1] / 'deployment/device_ingress/nginx.conf'
            config = source.read_text().replace('user www-data;', '')
            config = config.replace('/etc/happynewmah-devices/tls', str(root))
            config = config.replace('/run/happynewmah-devices-nginx.pid', str(root / 'nginx.pid'))
            config = config.replace('/var/log/nginx/happynewmah-devices-error.log', str(root / 'error.log'))
            config = config.replace('0.0.0.0:23989', f'127.0.0.1:{port}')
            config = config.replace('127.0.0.1:23988', f'127.0.0.1:{self.port}')
            (root / 'nginx.conf').write_text(config)
            process = subprocess.Popen([shutil.which('nginx'), '-p', str(root), '-c', str(root / 'nginx.conf'),
                                        '-g', 'daemon off; master_process off;'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            context = ssl.create_default_context(cafile=str(root / 'fullchain.pem'))
            try:
                for attempt in range(100):
                    try:
                        reader, writer = await asyncio.open_connection('127.0.0.1', port,
                                                                       ssl=context, server_hostname=dns.NAME)
                        break
                    except ConnectionRefusedError:
                        if process.poll() is not None:
                            self.fail('Isolated Nginx failed: ' + (root / 'error.log').read_text())
                        await asyncio.sleep(0.01)
                else:
                    self.fail('Isolated Nginx did not start')
                writer.write(f'GET /health HTTP/1.1\r\nHost: {dns.NAME}:{port}\r\nConnection: close\r\n\r\n'.encode())
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 5)
                writer.close(); await writer.wait_closed()
                self.assertIn(b'200 OK', response)
                self.assertIn(b'"scope": "transport-probe"', response)
                async with connect(f'wss://{dns.NAME}:{port}/transport/probe', ssl=context,
                                   host='127.0.0.1', port=port, proxy=None) as client:
                    await client.send('ping')
                    self.assertEqual(json.loads(await client.recv()), {'type': 'pong', 'scope': 'transport-probe'})
            finally:
                process.terminate()
                await asyncio.to_thread(process.wait, 5)

    @asynccontextmanager
    async def device_nginx(self, root, *, request_handler=None, connection_handler=None, large_test_burst=False):
        """Use real Nginx/TLS and a real Unix HTTP/WS backend, never production."""
        from websockets.asyncio.server import unix_serve
        backend_socket = root / 'backend.sock'
        backend = None
        if request_handler:
            backend = await asyncio.start_unix_server(request_handler, path=backend_socket)
        elif connection_handler:
            backend = await unix_serve(connection_handler, str(backend_socket), compression=None,
                                       max_size=65536, close_timeout=0.2)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=' + dns.NAME, '-addext', 'subjectAltName=DNS:' + dns.NAME,
                        '-keyout', str(root / 'privkey.pem'), '-out', str(root / 'fullchain.pem')],
                       check=True, capture_output=True, timeout=15)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        source = Path(__file__).resolve().parents[1] / 'deployment/device_ingress/nginx.conf'
        config = source.read_text().replace('user www-data;', '')
        config = config.replace('/etc/happynewmah-devices/tls', str(root))
        config = config.replace('/run/happynewmah-devices-nginx.pid', str(root / 'nginx.pid'))
        config = config.replace('/var/log/nginx/happynewmah-devices-error.log', str(root / 'error.log'))
        config = config.replace('0.0.0.0:23989', f'127.0.0.1:{port}')
        config = config.replace('127.0.0.1:23988', f'127.0.0.1:{self.port}')
        config = config.replace('/opt/HappyNewMah/project/.device-ingress/device.sock', str(backend_socket))
        if large_test_burst:  # Exercise connection counts without tripping the separate request-rate limiter.
            config = config.replace('burst=20 nodelay', 'burst=80 nodelay')
        (root / 'nginx.conf').write_text(config)
        process = subprocess.Popen([shutil.which('nginx'), '-p', str(root), '-c', str(root / 'nginx.conf'),
                                    '-g', 'daemon off; master_process off;'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        context = ssl.create_default_context(cafile=str(root / 'fullchain.pem'))
        try:
            for attempt in range(100):
                try:
                    reader, writer = await asyncio.open_connection('127.0.0.1', port,
                                                                   ssl=context, server_hostname=dns.NAME)
                    writer.close(); await writer.wait_closed()
                    break
                except ConnectionRefusedError:
                    if process.poll() is not None:
                        self.fail('Isolated Nginx failed: ' + (root / 'error.log').read_text())
                    await asyncio.sleep(0.01)
            else:
                self.fail('Isolated Nginx did not start')
            yield port, context
        finally:
            process.terminate()
            await asyncio.to_thread(process.wait, 5)
            if backend:
                backend.close()
                await backend.wait_closed()

    async def tls_request(self, port, context, path, *, method='GET', headers=None, body=b''):
        reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=context, server_hostname=dns.NAME)
        supplied = {'Host': dns.NAME + ':' + str(port), 'Connection': 'close', 'Content-Length': str(len(body)), **(headers or {})}
        writer.write((method + ' ' + path + ' HTTP/1.1\r\n' + ''.join(key + ': ' + value + '\r\n' for key, value in supplied.items()) + '\r\n').encode() + body)
        await writer.drain()
        result = await asyncio.wait_for(reader.read(), 5)
        writer.close(); await writer.wait_closed()
        return result

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_device_uds_routes_strip_proxy_identity_and_cookies(self):
        captured = []
        async def handle(reader, writer):
            raw = await reader.readuntil(b'\r\n\r\n')
            lines = raw.decode().split('\r\n')
            headers = {key.lower(): value for line in lines[1:] if ': ' in line for key, value in [line.split(': ', 1)]}
            body = await reader.readexactly(int(headers.get('content-length', '0')))
            captured.append((lines[0], headers, body))
            payload = json.dumps({'proxied': True}).encode()
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ' + str(len(payload)).encode() + b'\r\nConnection: close\r\n\r\n' + payload)
            await writer.drain(); writer.close(); await writer.wait_closed()
        with tempfile.TemporaryDirectory() as name:
            async with self.device_nginx(Path(name), request_handler=handle) as (port, context):
                supplied = {'Authorization': 'Bearer native-device-token', 'Origin': 'https://hnm.151051.xyz',
                            'Cookie': 'hm_session=must-not-reach-backend', 'Forwarded': 'for=198.51.100.10',
                            'X-Forwarded-For': '198.51.100.10', 'X-Forwarded-Host': 'evil.invalid',
                            'X-Forwarded-Proto': 'http', 'X-Forwarded-Port': '1234', 'X-Real-IP': '198.51.100.11',
                            'X-Forwarded-Server':'evil.invalid', 'X-Forwarded-Ssl':'off',
                            'X-Forwarded-Client-Cert':'untrusted-certificate-assertion',
                            'X-Original-Forwarded-For': '198.51.100.12', 'X-HNM-Device-Client-IP': '198.51.100.13'}
                requests = [('/device/pair', 'POST', b'{"code":"test"}'), ('/device/self', 'DELETE', b''),
                            ('/files', 'POST', b'{}'), ('/files/example/chunks?offset=123', 'PUT', b'abc'),
                            ('/files/example/content', 'GET', b''), ('/files/example/content', 'HEAD', b''),
                            ('/files/example/complete', 'POST', b'{}'), ('/files/example/content', 'OPTIONS', b'')]
                for path, method, body in requests:
                    with self.subTest(path=path, method=method):
                        result = await self.tls_request(port, context, path, method=method, headers=supplied, body=body)
                        self.assertIn(b'200 OK', result)
                        line, headers, received = captured[-1]
                        self.assertEqual(line, f'{method} {path} HTTP/1.1')
                        self.assertEqual(received, body)
                        self.assertEqual(headers['authorization'], supplied['Authorization'])
                        self.assertEqual(headers['origin'], supplied['Origin'])
                        self.assertEqual(headers['x-hnm-device-client-ip'], '127.0.0.1')
                        for forbidden in ('cookie','forwarded','x-forwarded-for','x-forwarded-host',
                                          'x-forwarded-proto','x-forwarded-port','x-real-ip','x-original-forwarded-for',
                                          'x-forwarded-server','x-forwarded-ssl','x-forwarded-client-cert'):
                            self.assertNotIn(forbidden, headers)
                count = len(captured)
                for path in ('/device/other', '/device/pair/extra', '/files-other', '/api/devices', '/internal/site-agent/x'):
                    result = await self.tls_request(port, context, path)
                    self.assertIn(b'404 Not Found', result)
                self.assertEqual(len(captured), count)
                for path, method in (('/device/pair','GET'),('/device/self','POST'),('/files','DELETE'),('/files/x','DELETE')):
                    result = await self.tls_request(port, context, path, method=method)
                    self.assertIn(b'403 Forbidden', result)
                self.assertEqual(len(captured), count)

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_updates_have_separate_bounded_connection_slots(self):
        admitted = asyncio.Queue()
        release = asyncio.Event()
        async def handle(reader, writer):
            headers = await reader.readuntil(b'\r\n\r\n')
            if b'X-Test-Hold: yes' in headers:
                admitted.put_nowait(True)
                await release.wait()
            writer.write(b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n')
            await writer.drain(); writer.close(); await writer.wait_closed()

        with tempfile.TemporaryDirectory() as name:
            async with self.device_nginx(Path(name), request_handler=handle, large_test_burst=True) as (port, ctx):
                held = []
                manifest = '/device/update/amd64'
                package = '/device/releases/' + 'a' * 64 + '.exe'
                try:
                    for path in ('/device/connect', package):
                        held.extend(asyncio.create_task(self.tls_request(port, ctx, path, headers={'X-Test-Hold': 'yes'})) for _ in range(32))
                        for _ in range(32):
                            await asyncio.wait_for(admitted.get(), 3)
                        self.assertIn(b'503 Service', await self.tls_request(port, ctx, path))
                        expected = b'204 No Content' if path == '/device/connect' else b'503 Service'
                        self.assertIn(expected, await self.tls_request(port, ctx, manifest))
                finally:
                    release.set()
                    await asyncio.gather(*held)

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_device_websocket_uses_uds_with_bearer_and_real_peer(self):
        from websockets.asyncio.client import connect
        captured = {}
        async def handler(connection):
            captured.update({key.lower(): value for key, value in connection.request.headers.raw_items()})
            captured['path'] = connection.request.path
            payload = await connection.recv()
            await connection.send(payload)
        with tempfile.TemporaryDirectory() as name:
            async with self.device_nginx(Path(name), connection_handler=handler) as (port, context):
                async with connect(f'wss://{dns.NAME}:{port}/device/connect', ssl=context, host='127.0.0.1', port=port,
                                   proxy=None, additional_headers={'Authorization':'Bearer device-token',
                                   'Cookie':'not-for-backend','X-HNM-Device-Client-IP':'198.51.100.3',
                                   'X-Forwarded-For':'198.51.100.4'}) as client:
                    await client.send('{"type":"heartbeat"}')
                    self.assertEqual(await client.recv(), '{"type":"heartbeat"}')
                self.assertEqual(captured['authorization'], 'Bearer device-token')
                self.assertEqual(captured['x-hnm-device-client-ip'], '127.0.0.1')
                self.assertEqual(captured['path'], '/device/connect')
                self.assertNotIn('cookie', captured)
                self.assertNotIn('x-forwarded-for', captured)

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_file_chunk_streams_to_uds_before_request_finishes(self):
        started = asyncio.Event()
        data = b'x' * (4 * 1024 * 1024)
        expected = hashlib.sha256(data).hexdigest()
        captured = {}
        async def handle(reader, writer):
            raw = await reader.readuntil(b'\r\n\r\n')
            headers = {key.lower(): value for line in raw.decode().split('\r\n')[1:] if ': ' in line for key, value in [line.split(': ', 1)]}
            first = await reader.readexactly(4096)
            started.set()
            digest = hashlib.sha256(first)
            remaining = int(headers['content-length']) - len(first)
            while remaining:
                part = await reader.read(min(65536, remaining))
                if not part:
                    break
                digest.update(part); remaining -= len(part)
            captured.update(remaining=remaining, sha256=digest.hexdigest())
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
            await writer.drain(); writer.close(); await writer.wait_closed()
        with tempfile.TemporaryDirectory() as name:
            async with self.device_nginx(Path(name), request_handler=handle) as (port, context):
                reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=context, server_hostname=dns.NAME)
                writer.write((f'PUT /files/example/chunks?offset=0 HTTP/1.1\r\nHost: {dns.NAME}:{port}\r\n'
                              f'Content-Type: application/octet-stream\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n').encode() + data[:8192])
                await writer.drain()
                await asyncio.wait_for(started.wait(), 3)
                writer.write(data[8192:]); await writer.drain()
                result = await asyncio.wait_for(reader.read(), 5)
                writer.close(); await writer.wait_closed()
                self.assertIn(b'200 OK', result)
                self.assertEqual(captured, {'remaining':0, 'sha256':expected})

    @unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'Nginx and OpenSSL required')
    async def test_file_download_streams_before_backend_finishes(self):
        release = asyncio.Event()
        total = 65536
        async def handle(reader, writer):
            await reader.readuntil(b'\r\n\r\n')
            writer.write((f'HTTP/1.1 200 OK\r\nContent-Length: {total}\r\nContent-Type: application/octet-stream\r\n'
                          'Connection: close\r\n\r\n').encode() + b'file')
            await writer.drain()
            await release.wait()
            writer.write(b'x' * (total-4))
            await writer.drain(); writer.close(); await writer.wait_closed()
        with tempfile.TemporaryDirectory() as name:
            async with self.device_nginx(Path(name), request_handler=handle) as (port, context):
                reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=context, server_hostname=dns.NAME)
                writer.write((f'GET /files/example/content HTTP/1.1\r\nHost: {dns.NAME}:{port}\r\n'
                              'Connection: close\r\n\r\n').encode())
                await writer.drain()
                try:
                    headers = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 3)
                    self.assertIn(b'200 OK', headers)
                    self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 3), b'file')
                finally:
                    release.set()
                rest = await asyncio.wait_for(reader.read(), 5)
                self.assertEqual(len(rest), total-4)
                writer.close(); await writer.wait_closed()
                # The proxy accepts each 4 MiB chunk, but not an oversized body.
                reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=context, server_hostname=dns.NAME)
                writer.write((f'PUT /files/example/chunks?offset=0 HTTP/1.1\r\nHost: {dns.NAME}:{port}\r\n'
                              f'Content-Length: {5 * 1024 * 1024 + 1}\r\nConnection: close\r\n\r\n').encode())
                await writer.drain()
                response = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
                self.assertIn(b'413 Request Entity Too Large', response)
                writer.close(); await writer.wait_closed()


if __name__ == '__main__':
    unittest.main()
