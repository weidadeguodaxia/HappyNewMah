import base64
import hashlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import zlib

import pytest


ROOT = Path(__file__).resolve().parents[1]
LOADER = importlib.machinery.SourceFileLoader('hnm_imagegen_test', str(ROOT/'codex/bin/hnm-imagegen'))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
imagegen = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(imagegen)
def png_chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


PNG = (b'\x89PNG\r\n\x1a\n'
       + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
       + png_chunk(b'IDAT', zlib.compress(b'\x00\xff\xff\xff')) + png_chunk(b'IEND', b''))
MODEL = {'model': 'model-a', 'alias': 'hm-codex-'+'a'*32, 'token': 'secret-test-token'}


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(imagegen, 'PROOF_PATH', tmp_path/'extensions/image-capability.json')
    monkeypatch.setattr(imagegen, 'WORKSPACES', tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', SimpleNamespace(
        read=lambda: dict(MODEL), raw=lambda: json.dumps(MODEL).encode()))


@pytest.fixture
def bridge(monkeypatch):
    state = SimpleNamespace(data=completed(), status=200, calls=[], closed=0, error=None)
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ('127.0.0.1', 18889, 130)
        def request(self, method, url, body, headers):
            state.calls.append((method, url, json.loads(body), headers))
            if state.error:
                raise state.error
        def getresponse(self):
            response = Response(state.data)
            response.status = state.status
            return response
        def close(self):
            state.closed += 1
    monkeypatch.setattr(imagegen.http.client, 'HTTPConnection', Connection)
    return state


def frame(value, newline=b'\n'):
    return b'data: ' + json.dumps(value).encode() + newline + newline


class Response:
    status = 200
    def __init__(self, data): self.data = io.BytesIO(data)
    def getheader(self, name, default=None): return 'text/event-stream'
    def read1(self, n): return self.data.read(min(n, 23))


def completed(data=PNG, newline=b'\n'):
    return (frame({'type': 'response.output_item.done', 'item': {'type': 'image_generation_call', 'status': 'completed', 'result': base64.b64encode(data).decode()}}, newline)
            + frame({'type': 'response.completed', 'response': {'status': 'completed'}}, newline))


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
def test_generation_uses_separate_owner_bound_request_without_reasoning(tmp_path, monkeypatch, newline):
    monkeypatch.setattr(imagegen, 'WORKSPACES', tmp_path)
    monkeypatch.chdir(tmp_path)
    calls = []
    class Connection:
        def __init__(self, host, port, timeout): assert (host, port) == ('127.0.0.1', 18889)
        def request(self, method, url, body, headers): calls.append((method, url, json.loads(body), headers))
        def getresponse(self): return Response(completed(newline=newline))
        def close(self): pass
    monkeypatch.setattr(imagegen.http.client, 'HTTPConnection', Connection)
    result = imagegen.generate('a blue circle', 'test.png')
    assert result['ok'] and (tmp_path/'test.png').read_bytes() == PNG
    assert len(calls) == 1 and calls[0][2]['input'] == 'a blue circle'
    assert calls[0][2]['tool_choice'] == {'type': 'image_generation'}
    assert calls[0][2]['tools'] == [{'type': 'image_generation'}]
    assert 'reasoning' not in calls[0][2] and 'reasoning_effort' not in calls[0][2]
    assert 'secret-test-token' not in json.dumps(result)
    proof = json.loads(imagegen.PROOF_PATH.read_bytes())
    assert proof['ok'] is True and proof['fingerprint'] == hashlib.sha256(json.dumps(MODEL).encode()).hexdigest()
    assert 'secret-test-token' not in imagegen.PROOF_PATH.read_text()
    with pytest.raises(imagegen.ImageError, match='已存在'):
        imagegen.generate('do not overwrite', 'test.png')
    assert len(calls) == 1


def test_check_without_prompt_or_output_probes_once_then_reuses_proof(bridge, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    assert imagegen.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result['ok'] is True and result['cached'] is False
    proof = json.loads(imagegen.PROOF_PATH.read_bytes())
    assert set(proof) == {'ok', 'fingerprint', 'checkedAt'}
    assert result['proof'] == proof
    assert imagegen.PROOF_PATH.stat().st_mode & 0o777 == 0o600
    assert imagegen.main() == 0
    assert json.loads(capsys.readouterr().out)['cached'] is True
    assert len(bridge.calls) == 1 and bridge.closed == 1
    method, url, body, headers = bridge.calls[0]
    assert (method, url) == ('POST', '/' + MODEL['alias'] + '/v1/responses')
    assert headers['Authorization'] == 'Bearer ' + MODEL['token']
    assert body['model'] == MODEL['model']
    assert body['tools'] == [{'type': 'image_generation', 'size': '1024x1024', 'quality': 'low', 'output_format': 'png'}]
    assert 'reasoning' not in body and 'reasoning_effort' not in body
    assert list(imagegen.WORKSPACES.rglob('*.png')) == []


def test_check_fingerprints_exact_raw_configuration(bridge, monkeypatch):
    first = imagegen.check_capability()['proof']['fingerprint']
    changed = json.dumps(dict(MODEL, token='replacement-secret'), indent=2).encode()
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', SimpleNamespace(
        read=lambda: dict(MODEL, token='replacement-secret'), raw=lambda: changed))
    result = imagegen.check_capability()
    assert result['cached'] is False
    assert result['proof']['fingerprint'] == hashlib.sha256(changed).hexdigest() != first
    assert len(bridge.calls) == 2
    assert 'replacement-secret' not in imagegen.PROOF_PATH.read_text()


@pytest.mark.parametrize('age', [86400, 86401, -1])
def test_check_expired_or_future_proof_requires_new_probe(bridge, monkeypatch, age):
    monkeypatch.setattr(imagegen.time, 'time', lambda: 2000000000)
    imagegen.check_capability()
    proof = json.loads(imagegen.PROOF_PATH.read_bytes())
    proof['checkedAt'] -= age
    imagegen.PROOF_PATH.write_text(json.dumps(proof))
    assert imagegen.check_capability()['cached'] is False
    assert len(bridge.calls) == 2


def test_check_proof_remains_valid_just_before_24_hours(bridge, monkeypatch):
    monkeypatch.setattr(imagegen.time, 'time', lambda: 2000000000)
    imagegen.check_capability()
    monkeypatch.setattr(imagegen.time, 'time', lambda: 2000086399)
    assert imagegen.check_capability()['cached'] is True
    assert len(bridge.calls) == 1


def test_check_accepts_fractional_epoch_seconds(bridge, monkeypatch):
    monkeypatch.setattr(imagegen.time, 'time', lambda: 2000000001)
    imagegen.check_capability()
    proof = imagegen.read_proof()
    proof['checkedAt'] = 2000000000.5
    imagegen.PROOF_PATH.write_text(json.dumps(proof))
    assert imagegen.check_capability()['cached'] is True
    assert len(bridge.calls) == 1


@pytest.mark.parametrize('value', [b'not-json', b'[]', b'{"ok":true}', b'x' * 4097])
def test_check_invalid_proof_is_not_reused(bridge, value):
    imagegen.check_capability()
    imagegen.PROOF_PATH.write_bytes(value)
    assert imagegen.check_capability()['cached'] is False
    assert len(bridge.calls) == 2


def test_check_does_not_trust_symlink_or_public_proof(bridge, tmp_path):
    imagegen.check_capability()
    original = imagegen.PROOF_PATH.read_bytes()
    outside = tmp_path/'outside.json'
    outside.write_bytes(original)
    imagegen.PROOF_PATH.unlink()
    imagegen.PROOF_PATH.symlink_to(outside)
    assert imagegen.check_capability()['cached'] is False
    assert not imagegen.PROOF_PATH.is_symlink() and outside.read_bytes() == original
    imagegen.PROOF_PATH.chmod(0o644)
    assert imagegen.check_capability()['cached'] is False
    assert len(bridge.calls) == 3


@pytest.mark.parametrize('failure', ['http', 'sse', 'truncated', 'fake-png', 'network', 'malformed'])
def test_failed_check_is_redacted_never_retried_and_clears_proof(bridge, monkeypatch, capsys, failure):
    imagegen.check_capability()
    monkeypatch.setattr(imagegen.time, 'time', lambda: imagegen.read_proof()['checkedAt'] + 86400)
    if failure == 'http':
        bridge.status = 400
        bridge.data = b'secret-test-token upstream failure'
    elif failure == 'sse':
        bridge.data = frame({'type': 'response.failed', 'response': {'error': {'message': 'secret-test-token'}}})
    elif failure == 'truncated':
        bridge.data = completed().split(b'\n\n')[0] + b'\n\n'
    elif failure == 'fake-png':
        bridge.data = completed(b'\x89PNG\r\n\x1a\nnot-a-real-image')
    elif failure == 'malformed':
        bridge.data = frame({'type': 'response.completed', 'response': ['secret-test-token']})
    else:
        bridge.error = OSError('secret-test-token upstream failure')
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    assert imagegen.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)['ok'] is False
    assert 'secret-test-token' not in captured.out + captured.err and not captured.err
    assert not imagegen.PROOF_PATH.exists()
    assert len(bridge.calls) == 2 and bridge.closed == 2


def test_failed_generation_clears_matching_proof(bridge):
    imagegen.check_capability()
    bridge.status = 500
    with pytest.raises(imagegen.ImageError):
        imagegen.generate('a blue circle', 'test.png')
    assert not imagegen.PROOF_PATH.exists() and not Path('test.png').exists()
    assert len(bridge.calls) == 2


def test_invalid_generation_clears_matching_proof_without_request(bridge):
    imagegen.check_capability()
    with pytest.raises(imagegen.ImageError):
        imagegen.generate('', 'test.png')
    assert not imagegen.PROOF_PATH.exists() and len(bridge.calls) == 1


def test_failure_does_not_delete_different_config_proof(bridge):
    imagegen.check_capability()
    proof = imagegen.read_proof()
    proof['fingerprint'] = 'b' * 64
    imagegen.PROOF_PATH.write_text(json.dumps(proof))
    bridge.status = 500
    with pytest.raises(imagegen.ImageError):
        imagegen.check_capability()
    assert imagegen.read_proof() == proof


def test_configuration_change_during_probe_cannot_create_proof(bridge, monkeypatch, capsys):
    raw = json.dumps(MODEL).encode()
    values = iter([raw, raw, raw + b' '])
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', SimpleNamespace(
        read=lambda: dict(MODEL), raw=lambda: next(values)))
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    assert imagegen.main() == 1
    assert '配置已变化' in json.loads(capsys.readouterr().out)['message']
    assert not imagegen.PROOF_PATH.exists() and len(bridge.calls) == 1


def test_configuration_change_during_cache_read_cannot_reuse_proof(bridge, monkeypatch, capsys):
    imagegen.check_capability()
    raw = json.dumps(MODEL).encode()
    values = iter([raw, raw, raw + b' '])
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', SimpleNamespace(
        read=lambda: dict(MODEL), raw=lambda: next(values)))
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    assert imagegen.main() == 1
    assert '配置已变化' in json.loads(capsys.readouterr().out)['message']
    assert not imagegen.PROOF_PATH.exists() and len(bridge.calls) == 1


def test_no_applied_model_fails_without_request(bridge, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', SimpleNamespace(read=lambda: None, raw=lambda: b''))
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    assert imagegen.main() == 1
    assert json.loads(capsys.readouterr().out) == {'ok': False, 'message': '尚未应用可用的 Codex 模型。'}
    assert not bridge.calls


@pytest.mark.parametrize('args', [[], ['--check', '--prompt', 'secret-test-token'],
                                 ['--check', '--output', 'secret-test-token'], ['--unknown-secret-test-token']])
def test_invalid_cli_mode_uses_redacted_json(bridge, monkeypatch, capsys, args):
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', *args])
    assert imagegen.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)['ok'] is False
    assert 'secret-test-token' not in captured.out + captured.err and not bridge.calls


def test_real_http_failure_is_not_treated_as_capability_success(monkeypatch, capsys):
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"secret-test-token native tools unsupported"}}')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = imagegen.http.client.HTTPConnection
    monkeypatch.setattr(imagegen.http.client, 'HTTPConnection', lambda host, port, timeout:
                        connection('127.0.0.1', server.server_port, timeout=timeout))
    monkeypatch.setattr(sys, 'argv', ['hnm-imagegen', '--check'])
    try:
        assert imagegen.main() == 1
        captured = capsys.readouterr()
        assert json.loads(captured.out)['ok'] is False
        assert 'secret-test-token' not in captured.out + captured.err
        assert len(received) == 1 and not imagegen.PROOF_PATH.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_image_output_rejects_truncated_invalid_and_failed_responses():
    for data in [frame({'type': 'response.failed', 'response': {'error': {'message': 'secret value'}}}),
                 completed(b'not-a-png'), completed().split(b'\n\n')[0] + b'\n\n']:
        with pytest.raises(imagegen.ImageError) as error:
            imagegen.response_image(Response(data))
        assert 'secret value' not in str(error.value)


@pytest.mark.parametrize('data', [PNG[:-1], PNG + b'extra', PNG[:40] + b'bad' + PNG[43:],
                                b'\x89PNG\r\n\x1a\nexample-test-png',
                                PNG[:33] + png_chunk(b'IDAT', zlib.compress(b'\x00')) + png_chunk(b'IEND', b''),
                                PNG[:33] + png_chunk(b'IDAT', zlib.compress(b'\x05\xff\xff\xff')) + png_chunk(b'IEND', b'')])
def test_png_requires_valid_chunks_checksum_and_pixel_data(data):
    assert not imagegen.valid_png(data)


def test_output_cannot_escape_or_overwrite_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(imagegen, 'WORKSPACES', tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path/'escape').symlink_to(tmp_path.parent, target_is_directory=True)
    (tmp_path/'existing.png').symlink_to(tmp_path/'other.png')
    for path in ('../outside.png', '/tmp/outside.png', 'escape/outside.png', 'existing.png', 'bad.txt'):
        with pytest.raises((imagegen.ImageError, OSError)):
            imagegen.output_parent(path)
