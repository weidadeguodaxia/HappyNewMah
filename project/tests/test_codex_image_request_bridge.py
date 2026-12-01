"""Real loopback HTTP ingress for inline-image Codex Responses requests."""
import base64
import http.client
import importlib
import io
import json
from pathlib import Path
import random
import struct
import threading
from types import SimpleNamespace
import zlib

import pytest


ALIAS = 'hm-codex-' + 'a' * 32
PATH = '/' + ALIAS + '/v1/responses'


def test_unix_model_connection_allows_full_upstream_budget(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'deployment/codex'))
    base = importlib.import_module('runtime_model_bridge')
    assert base.UnixConnection('/unused-test-model.sock').timeout > 900


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'deployment/codex'))
    module = importlib.import_module('runtime_codex_bridge')
    base = importlib.import_module('runtime_model_bridge')
    forwarded, reads, connections = [], [], []
    original_read = base.BoundedReader.read

    def read(reader, size):
        reads.append(size)
        return original_read(reader, size)

    class Connection:
        def __init__(self, socket_path):
            connections.append(socket_path)
            self.response = io.BytesIO(b'{"ok":true}')

        def request(self, method, target, body, headers):
            forwarded.append({'method': method, 'target': target, 'body': body, 'headers': headers})

        def getresponse(self):
            return SimpleNamespace(status=200, getheader=lambda *_: 'application/json', read1=self.response.read,
                                   close=self.response.close)

        def close(self):
            pass

    monkeypatch.setattr(base.BoundedReader, 'read', read)
    monkeypatch.setattr(module, 'UnixConnection', Connection)
    server = module.BridgeServer('/unused-test-model.sock', 0)
    server.RequestHandlerClass = module.Handler
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(module=module, port=server.server_port, forwarded=forwarded,
                              reads=reads, connections=connections)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(bridge, headers, body=None, target=PATH, method='POST'):
    connection = http.client.HTTPConnection('127.0.0.1', bridge.port, timeout=3)
    try:
        # putrequest/putheader allow deliberate missing and duplicate headers.
        connection.putrequest(method, target)
        for key, value in headers:
            connection.putheader(key, value)
        connection.endheaders(body)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def png():
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))

    width, height = 768, 768
    pixels = random.Random(0).randbytes(width * height * 3)
    rows = b''.join(b'\0' + pixels[i:i + width * 3] for i in range(0, len(pixels), width * 3))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def test_inline_png_larger_than_one_mib_is_forwarded_losslessly_with_bound_alias(bridge):
    image = png()
    data_url = 'data:image/png;base64,' + base64.b64encode(image).decode()
    payload = {'model': 'client-selected-model', 'stream': True, 'input': [{'role': 'user', 'content': [
        {'type': 'input_text', 'text': 'Inspect this image'}, {'type': 'input_image', 'image_url': data_url}]}]}
    body = json.dumps(payload).encode()
    assert 1024 * 1024 < len(body) < bridge.module.CODEX_REQUEST_MAX_BYTES
    status, response = request(bridge, [('Authorization', 'Bearer fixture-only'),
        ('Content-Type', 'application/json'), ('Content-Length', str(len(body)))], body)
    assert status == 200 and json.loads(response) == {'ok': True}
    assert bridge.reads == [len(body)] and len(bridge.forwarded) == 1
    forwarded = bridge.forwarded[0]
    assert forwarded['method'] == 'POST' and forwarded['target'] == '/v1/responses'
    assert forwarded['headers']['Authorization'] == 'Bearer fixture-only'
    transformed = json.loads(forwarded['body'])
    assert transformed == dict(payload, model=ALIAS, _hmCodexModel=payload["model"])
    assert base64.b64decode(transformed['input'][0]['content'][1]['image_url'].split(',', 1)[1]) == image


def test_more_than_sixteen_mib_rejects_headers_without_reading_body_or_forwarding(bridge):
    assert bridge.module.CODEX_REQUEST_MAX_BYTES == 16 * 1024 * 1024
    status, _ = request(bridge, [('Authorization', 'Bearer fixture-only'),
        ('Content-Type', 'application/json'), ('Content-Length', str(bridge.module.CODEX_REQUEST_MAX_BYTES + 1))])
    assert status == 413
    assert bridge.reads == [] and bridge.connections == [] and bridge.forwarded == []


@pytest.mark.parametrize('auth,lengths,status', [
    ([], ['2'], 401),
    (['Bearer one', 'Bearer two'], ['2'], 401),
    (['Bearer fixture-only'], [], 411),
    (['Bearer fixture-only'], ['2', '2'], 411),
    (['Bearer fixture-only'], ['-1'], 411),
    (['Bearer fixture-only'], ['+2'], 411),
    (['Bearer fixture-only'], ['2.0'], 411),
    (['Bearer fixture-only'], ['1000000000000'], 411),
])
def test_authentication_and_content_length_requirements_remain_strict(bridge, auth, lengths, status):
    headers = [('Content-Type', 'application/json')]
    headers += [('Authorization', value) for value in auth]
    headers += [('Content-Length', value) for value in lengths]
    actual, _ = request(bridge, headers)
    assert actual == status
    assert bridge.reads == [] and bridge.connections == [] and bridge.forwarded == []


@pytest.mark.parametrize('header,value,status', [
    ('Transfer-Encoding', 'chunked', 400), ('Content-Encoding', 'gzip', 400),
    ('Content-Type', 'text/plain', 415),
])
def test_encoding_and_media_type_are_not_relaxed(bridge, header, value, status):
    headers = [('Authorization', 'Bearer fixture-only'), ('Content-Length', '2'), (header, value)]
    if header != 'Content-Type':
        headers.append(('Content-Type', 'application/json'))
    actual, _ = request(bridge, headers)
    assert actual == status
    assert bridge.reads == [] and bridge.connections == [] and bridge.forwarded == []


def test_unbound_request_path_is_rejected_before_body_read(bridge):
    status, _ = request(bridge, [('Authorization', 'Bearer fixture-only'),
        ('Content-Type', 'application/json'), ('Content-Length', '2')], target='/v1/responses')
    assert status == 404
    assert bridge.reads == [] and bridge.connections == [] and bridge.forwarded == []
