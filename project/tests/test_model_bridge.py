"""Exercise the real host extension against a local signed bridge, without external models."""
import importlib.util
import http.client
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
import socket
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.models import bridge_signature

ROOT=Path(__file__).resolve().parents[1]

def module(path,name):
    spec=importlib.util.spec_from_file_location(name,path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def test_model_proxy_has_no_daily_request_limit_and_keeps_concurrency(tmp_path):
    proxy = module(ROOT/'deployment/p2/host_model_proxy.baseline.py', 'unlimited_proxy')
    quota = proxy.Quota(str(tmp_path/'usage.sqlite'), 4)
    usage = proxy.Usage(False, 1024).finish()
    owner = '11111111-1111-4111-8111-111111111111'
    other = '22222222-2222-4222-8222-222222222222'
    for _ in range(205):
        request = quota.reserve(owner)
        assert request
        quota.finish(request, 200, usage)
    active = [quota.reserve(owner) for _ in range(4)]
    assert all(active)
    assert quota.reserve(owner) is None
    assert quota.reserve(other)
    quota.finish(active[0], 200, usage)
    assert quota.reserve(owner)


def test_host_bridge_binds_owner_and_preserves_explicit_legacy_only(monkeypatch,tmp_path):
    ext=module(ROOT/'deployment/p2/host_model_routing.py','model_extension')
    original=module(ROOT/'deployment/p2/host_model_proxy.baseline.py','model_baseline')
    key=b'a'*64;owner='11111111-1111-4111-8111-111111111111'
    received=[];mode=['managed']
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            raw=self.rfile.read(int(self.headers['Content-Length']))
            suffix=self.path.split(owner,1)[1]
            assert self.headers['X-HM-Signature']==bridge_signature(key,self.headers['X-HM-Timestamp'],owner,self.headers['X-HM-Method'],suffix,raw)
            received.append((self.path,raw))
            self.send_response(409 if mode[0]=='legacy' else 200)
            self.send_header('Content-Type','application/json')
            if mode[0]=='legacy':self.send_header('X-HM-Model-Route','legacy')
            self.end_headers();self.wfile.write(b'{"ok":true}')
    class UnixServer(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
        daemon_threads=True
    sock=str(tmp_path/'bridge.sock')
    server=UnixServer(sock,Handler);os.chmod(sock,0o600)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    real_socket=socket.socket
    def socket_factory(*args,**kwargs):
        class Mapped(real_socket):
            def connect(self,path):return super().connect(sock)
        return Mapped(*args,**kwargs)
    monkeypatch.setattr(ext.socket,'socket',socket_factory)
    real_path=ext.Path
    monkeypatch.setattr(ext,'Path',lambda path:real_path(sock) if path.endswith('model-routing.sock') else real_path(path))
    def trusted(path,*args):
        return json.dumps({'socket':'/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock','key_file':'/private/key'}).encode() if path==ext.CONFIG else key
    monkeypatch.setattr(original,'trusted_file',trusted)
    transports=[]
    class Server:
        def __init__(self,path,owner,token,config,quota,transport):self.transport=transport
    original.UnixServer=Server
    ext.install(original)
    class Legacy(original.Transport):
        def __call__(self,*args,**kwargs):transports.append(args);return 'legacy','response'
    legacy=Legacy({'upstream_timeout':5},'protected-key')
    s=original.UnixServer('/unused',owner,'token',{},None,legacy)
    try:
        conn,response=s.transport('POST','/v1/chat/completions',b'{"model":"hermes-llm"}')
        assert response.status==200;assert response.read()==b'{"ok":true}';conn.close()
        assert received[0][0]=='/internal/model-route/'+owner+'/chat/completions'
        assert not transports
        mode[0]='legacy'
        assert s.transport('GET','/v1/models',None)==('legacy','response')
        assert transports==[('GET','/v1/models',None)]
    finally:
        server.shutdown();server.server_close();thread.join(timeout=3)


def test_host_alias_keeps_payload_and_tool_restrictions(monkeypatch):
    import pytest
    ext=module(ROOT/'deployment/p2/host_model_routing.py','alias_extension')
    original=module(ROOT/'deployment/p2/host_model_proxy.baseline.py','alias_baseline')
    key=b'a'*64
    monkeypatch.setattr(original,'trusted_file',lambda path,*a: json.dumps({'socket':'/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock','key_file':'/private/key'}).encode() if path==ext.CONFIG else key)
    ext.install(original)
    payload={'model':'hm-model-'+'a'*32,'messages':[{'role':'user','content':'Hi'}]}
    assert json.loads(original.validate_body(json.dumps(payload).encode(),'/v1/chat/completions','hermes-llm'))['model']==payload['model']
    for changes in [{'model':'other'},{'model':'hm-model-invalid'},{'max_tokens':999999},{'tools':[{'type':'web_search'}]},{'stream':'true'}]:
        with pytest.raises(ValueError):
            original.validate_body(json.dumps({**payload,**changes}).encode(),'/v1/chat/completions','hermes-llm')

    codex = {'model': 'hm-codex-' + 'b'*32, 'input': 'Hi', 'stream': True,
             'tools': [{'type': 'namespace', 'name': 'multi_agent_v1', 'tools': [{'type': 'function', 'name': 'spawn_agent', 'parameters': {'type': 'object'}}]}]}
    accepted = json.loads(original.validate_body(json.dumps(codex).encode(), '/v1/responses', 'hermes-llm'))
    assert accepted['tools'] == codex['tools'] and 'max_output_tokens' not in accepted
    for tools in ([{'type': 'web_search'}], [{'type': 'namespace', 'tools': [{'type': 'mcp'}]}], [{'type': 'namespace'}], [{'type': 'namespace', 'tools': 'invalid'}]):
        with pytest.raises(ValueError):
            original.validate_body(json.dumps(dict(codex, tools=tools)).encode(), '/v1/responses', 'hermes-llm')


def test_codex_output_budget_preserves_absence_explicit_limits_and_request(monkeypatch):
    import pytest
    ext = module(ROOT/'deployment/p2/host_model_routing.py', 'output_extension')
    original = module(ROOT/'deployment/p2/host_model_proxy.baseline.py', 'output_baseline')
    key = b'a'*64
    monkeypatch.setattr(original, 'trusted_file', lambda path, *a: json.dumps({'socket': '/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock', 'key_file': '/private/key'}).encode() if path == ext.CONFIG else key)
    ext.install(original)
    payload = {'model': 'hm-codex-'+'b'*32, 'input': 'write a complete file', 'stream': True,
               'reasoning': {'effort': 'high'}, 'tools': [{'type': 'function', 'name': 'write_file', 'parameters': {'type': 'object'}}]}
    def validate(value, path='/v1/responses'):
        return json.loads(original.validate_body(json.dumps(value).encode(), path, 'hermes-llm'))
    assert validate(payload) == payload
    for limit in (None, 1, 1024, 8192, 16384, 32768, 65536):
        explicit = dict(payload, max_output_tokens=limit)
        assert validate(explicit) == explicit
    for limit in (True, False, 0, -1, 65537, 8192.0, '32768'):
        with pytest.raises(ValueError):
            validate(dict(payload, max_output_tokens=limit))
    # Neither the legacy path nor its safety checks inherit this exception.
    legacy = {'model': 'hm-model-'+'a'*32, 'messages': [{'role': 'user', 'content': 'Hi'}]}
    assert validate(legacy, '/v1/chat/completions')['max_completion_tokens'] == 8192
    with pytest.raises(ValueError):
        validate(dict(legacy, max_completion_tokens=16384), '/v1/chat/completions')
    with pytest.raises(ValueError):
        validate(dict(payload, tools=[{'type': 'web_search'}]))
    with pytest.raises(ValueError):
        validate(dict(payload, stream='true'))


@pytest.fixture
def routed_baseline(monkeypatch):
    extension = module(ROOT/'deployment/p2/host_model_routing.py', 'body_limit_extension')
    baseline = module(ROOT/'deployment/p2/host_model_proxy.baseline.py', 'body_limit_baseline')
    config = {'socket': '/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock', 'key_file': '/private/key'}
    monkeypatch.setattr(baseline, 'trusted_file', lambda path, *a: json.dumps(config).encode() if path == extension.CONFIG else b'a'*64)
    extension.install(baseline)
    return baseline


def image_request(model='hm-codex-'+'b'*32):
    return {'model': model, 'stream': True, 'reasoning': {'effort': 'high'},
            'input': [{'type': 'reasoning', 'encrypted_content': 'opaque-client-state'},
                      {'role': 'user', 'content': [
                          {'type': 'input_text', 'text': 'Inspect this image'},
                          {'type': 'input_image', 'image_url': 'data:image/png;base64,'+'AAAA'*(600*1024)}]}],
            'tools': [{'type': 'namespace', 'name': 'local_tools', 'tools': [
                {'type': 'function', 'name': 'view_image', 'parameters': {'type': 'object'}},
                {'type': 'custom', 'name': 'apply_patch', 'format': {'type': 'text'}}]}]}


def test_codex_large_inline_image_preserves_request_and_strict_validation(routed_baseline):
    payload = image_request()
    raw = json.dumps(payload).encode()
    assert 1024*1024 < len(raw) < 16*1024*1024
    assert json.loads(routed_baseline.validate_body(raw, '/v1/responses', 'hermes-llm')) == payload
    for invalid in (
        raw[:-1]+b', "stream": false}',  # Duplicate keys remain forbidden.
        json.dumps(dict(payload, temperature=float('nan'))).encode(),
        json.dumps(dict(payload, tools=[{'type': 'web_search'}])).encode(),
        json.dumps(dict(payload, tools=[{'type': 'namespace', 'tools': [{'type': 'mcp'}]}])).encode(),
    ):
        with pytest.raises(ValueError):
            routed_baseline.validate_body(invalid, '/v1/responses', 'hermes-llm')


@pytest.mark.parametrize('model,path', [
    ('hm-model-'+'a'*32, '/v1/responses'),
    ('hermes-llm', '/v1/responses'),
    ('hm-codex-invalid', '/v1/responses'),
    ('hm-codex-'+'A'*32, '/v1/responses'),
    ('hm-codex-'+'b'*33, '/v1/responses'),
    ('hm-codex-'+'b'*32, '/v1/chat/completions'),
    ('hm-codex-'+'b'*32, '/v1/responses?stream=true'),
    ('hm-codex-'+'b'*32, '/v1/responses/'),
])
def test_large_body_requires_exact_codex_alias_and_responses_path(routed_baseline, model, path):
    with pytest.raises(ValueError):
        routed_baseline.validate_body(json.dumps(image_request(model)).encode(), path, 'hermes-llm')


def test_codex_and_legacy_body_size_boundaries(routed_baseline):
    payload = {'model': 'hm-codex-'+'b'*32, 'input': ''}
    raw = json.dumps(payload).encode()
    raw = raw[:-2]+b'A'*(16*1024*1024-len(raw))+raw[-2:]
    assert len(raw) == 16*1024*1024
    assert len(json.loads(routed_baseline.validate_body(raw, '/v1/responses', 'hermes-llm'))['input']) > 1024*1024
    with pytest.raises(ValueError):
        routed_baseline.validate_body(raw+b' ', '/v1/responses', 'hermes-llm')
    legacy = json.dumps({'model': 'hm-model-'+'a'*32, 'input': ''}).encode()
    legacy = legacy[:-2]+b'A'*(1024*1024-len(legacy))+legacy[-2:]
    assert len(legacy) == 1024*1024
    assert json.loads(routed_baseline.validate_body(legacy, '/v1/responses', 'hermes-llm'))['max_output_tokens'] == 8192
    with pytest.raises(ValueError):
        routed_baseline.validate_body(legacy+b' ', '/v1/responses', 'hermes-llm')


def test_body_limit_override_preserves_configured_legacy_limits(routed_baseline):
    handler = routed_baseline.Handler.__new__(routed_baseline.Handler)
    handler.server = SimpleNamespace(config={'request_max_bytes': 12345})
    assert handler.request_body_limit('/v1/responses') == 16*1024*1024
    for path in ('/v1/chat/completions', '/v1/models', '/v1/responses/', '/v1/responses?x=1'):
        assert handler.request_body_limit(path) == 12345
    baseline = module(ROOT/'deployment/p2/host_model_proxy.baseline.py', 'unextended_body_limit')
    baseline_handler = baseline.Handler.__new__(baseline.Handler)
    baseline_handler.server = handler.server
    assert baseline_handler.request_body_limit('/v1/responses') == 12345


def test_http_limits_reject_declared_oversize_before_body_read(routed_baseline):
    forwarded = []
    reservations = []
    def transport(method, path, body):
        forwarded.append((method, path, json.loads(body)))
        response_body = io.BytesIO(b'{}')
        response = SimpleNamespace(status=200, read1=response_body.read1, close=response_body.close,
                                   getheader=lambda name, default=None: {'Content-Type': 'application/json', 'Content-Length': '2'}.get(name, default))
        return SimpleNamespace(close=lambda: None), response
    def reserve(owner):
        reservations.append(owner)
        return len(reservations)
    server = ThreadingHTTPServer(('127.0.0.1', 0), routed_baseline.Handler)
    server.enabled, server.token, server.owner = True, 'test-only-token', 'test-owner'
    server.config = dict(routed_baseline.DEFAULTS, allowed_model='hermes-llm')
    server.registration_lock = threading.Lock()
    server.quota = SimpleNamespace(reserve=reserve, finish=lambda *a: None)
    server.transport = transport
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def request(path, *, body=None, lengths=None, token=server.token, method='POST'):
        connection = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            connection.putrequest(method, path)
            connection.putheader('Authorization', 'Bearer '+token)
            connection.putheader('Content-Type', 'application/json')
            for length in lengths if lengths is not None else [str(len(body or b''))]:
                connection.putheader('Content-Length', length)
            connection.endheaders()
            if body is not None:
                connection.send(body)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()
    try:
        # No body is sent: a blocking body read would time out instead of returning 413.
        assert request('/v1/chat/completions', lengths=[str(1024*1024+1)]) == 413
        assert request('/v1/responses', lengths=[str(16*1024*1024+1)]) == 413
        assert request('/v1/models', lengths=[str(1024*1024+1)], method='GET') == 413
        assert request('/v1/responses?x=1', lengths=[str(1024*1024+1)]) == 404
        assert request('/v1/responses', lengths=['1', '1']) == 411
        assert request('/v1/responses', lengths=['invalid']) == 411
        assert request('/v1/responses', lengths=[str(16*1024*1024+1)], token='invalid') == 401
        assert not forwarded and not reservations
        payload = image_request()
        assert request('/v1/responses', body=json.dumps(payload).encode()) == 200
        assert forwarded == [('POST', '/v1/responses', payload)]
        assert len(reservations) == 1
        # The shared Responses ingress ceiling does not admit oversized legacy bodies.
        assert request('/v1/responses', body=json.dumps(image_request('hm-model-'+'a'*32)).encode()) == 400
        assert len(forwarded) == len(reservations) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
