"""Real HTTP bridge: failed tools never reach the caller, bounded retries/cancel."""
import http.client
import importlib
import io
import json
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest


def frame(event, newline=b'\n'):
    return b'data: ' + json.dumps(event).encode() + newline + newline


def completed(text='success', newline=b'\n'):
    return frame({'type': 'response.output_text.delta', 'delta': text}, newline) + frame({
        'type': 'response.completed', 'response': {'status': 'completed'}}, newline)


@pytest.fixture
def retry(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'deployment/codex'))
    module = importlib.import_module('runtime_codex_retry')
    bridge = importlib.import_module('runtime_codex_bridge')
    return SimpleNamespace(module=module, bridge=bridge, monkeypatch=monkeypatch)


class Response:
    def __init__(self, body, status=200, media='text/event-stream'):
        self.status, self.media, self.data = status, media, io.BytesIO(body)
        self.closed = False

    def getheader(self, *args):
        return self.media

    def read1(self, size):
        return self.data.read(min(size, 17))  # Split JSON, delimiters and CRLF.

    def read(self, size):
        return self.data.read(size)

    def close(self):
        self.closed = True


def run(retry, responses, payload=None, wait=None):
    calls, connections, waits = [], [], []
    class Connection:
        def __init__(self, *args):
            self.closed = False
            connections.append(self)

        def request(self, method, path, body, headers):
            calls.append((method, path, body, headers))

        def getresponse(self):
            response = responses[min(len(calls)-1, len(responses)-1)]
            if isinstance(response, Exception):
                raise response
            return response

        def close(self):
            self.closed = True
    retry.monkeypatch.setattr(retry.bridge, 'UnixConnection', Connection)
    original = retry.module.threading.Event.wait
    def event_wait(event, timeout=None):
        if timeout == 5:
            waits.append(timeout)
            if wait:
                wait(event)
            return event.is_set()
        return original(event, timeout)
    retry.monkeypatch.setattr(retry.module.threading.Event, 'wait', event_wait)
    server = retry.bridge.BridgeServer('/unused.sock', 0)
    server.RequestHandlerClass = retry.bridge.Handler
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
    try:
        raw = json.dumps(payload or {'model': 'test-model', 'stream': True, 'input': 'test'}).encode()
        client.request('POST', '/hm-codex-'+'a'*32+'/v1/responses', raw,
            {'Authorization': 'Bearer fixture', 'Content-Type': 'application/json'})
        response = client.getresponse()
        body = response.read()
        return response.status, body, calls, waits, connections
    finally:
        client.close(); server.shutdown(); server.server_close(); thread.join(2)


@pytest.mark.parametrize('newline', [b'\n', b'\r\n', b'\r'])
def test_truncated_tool_is_discarded_before_success(retry, newline):
    partial = frame({'type': 'response.output_item.done', 'item': {'type': 'function_call', 'name': 'exec_command',
        'arguments': '{"cmd":"DUPLICATE_SIDE_EFFECT"}'}}, newline)
    responses = [Response(partial), Response(completed(newline=newline))]
    status, body, calls, waits, connections = run(retry, responses)
    assert status == 200 and b'response.completed' in body
    assert b'DUPLICATE_SIDE_EFFECT' not in body
    assert len(calls) == 2 and calls[0] == calls[1] and waits == [5]
    assert all(c.closed for c in connections) and all(r.closed for r in responses)


@pytest.mark.parametrize('failure', [TimeoutError(), ConnectionResetError(), http.client.IncompleteRead(b'partial'),
    Response(b'', 429), Response(b'', 503), Response(frame({'type': 'response.failed'})),
    Response(frame({'type': 'error', 'message': 'private-vendor-error'})), Response(b'data: [DONE]\n\n')])
def test_six_failures_wait_five_times_then_sanitized_error(retry, failure):
    status, body, calls, waits, connections = run(retry, [failure])
    assert status == (failure.status if isinstance(failure, Response) and failure.status >= 400 else 502)
    assert b'CODEX_UPSTREAM_RETRIES_EXHAUSTED' in body
    assert len(calls) == 6 and waits == [5]*5
    assert b'private-vendor-error' not in body
    assert all(c.closed for c in connections)


def test_fifth_retry_can_succeed(retry):
    responses = [Response(b'') for _ in range(5)] + [Response(completed())]
    status, body, calls, waits, _ = run(retry, responses)
    assert status == 200 and b'success' in body and len(calls) == 6 and waits == [5]*5


@pytest.mark.parametrize('status', [400, 401, 402, 403, 404, 409, 413, 422, 501, 505])
def test_permanent_request_rejection_does_not_retry(retry, status):
    result, body, calls, waits, _ = run(retry, [Response(b'private', status)])
    assert result == status and len(calls) == 1 and not waits and b'private' not in body


@pytest.mark.parametrize('status,payload,code', [
    (501, {'detail': '自动路由的任务续接尚未支持；private-token'}, 'MODEL_CAPABILITY_UNSUPPORTED'),
    (409, {'detail': '自动优选未找到可关联的工具结果；private-token'}, 'MODEL_CONTEXT_REQUIRED'),
    (503, {'error': {'code': 'continuation_not_supported', 'message': 'private-token'}}, 'continuation_not_supported'),
    (502, {'error': {'code': 'context_missing', 'message': 'private-token'}}, 'context_missing'),
])
def test_deterministic_errors_keep_status_and_safe_code_without_retry(retry, status, payload, code):
    result, body, calls, waits, connections = run(retry, [Response(json.dumps(payload).encode(), status, 'application/json')])
    assert result == status and json.loads(body)['error']['code'] == code
    assert len(calls) == 1 and not waits and all(connection.closed for connection in connections)
    assert b'private-token' not in body


@pytest.mark.parametrize('event', [
    {'type': 'error', 'code': 'context_missing', 'message': 'private-token'},
    {'type': 'response.failed', 'response': {'error': {'code': 'context_missing', 'message': 'private-token'}}},
])
def test_streamed_deterministic_errors_do_not_retry_or_release_failed_tools(retry, event):
    partial = frame({'type': 'response.output_item.done', 'item': {'type': 'function_call', 'arguments': 'DO_NOT_EXECUTE'}})
    status, body, calls, waits, _ = run(retry, [Response(partial + frame(event))])
    assert status == 502 and json.loads(body)['error']['code'] == 'context_missing'
    assert len(calls) == 1 and not waits
    assert b'DO_NOT_EXECUTE' not in body and b'private-token' not in body


def test_status_and_code_are_not_reused_after_a_later_connection_failure(retry):
    status, body, calls, waits, _ = run(retry, [Response(b'', 429), TimeoutError()])
    assert status == 502 and b'CODEX_UPSTREAM_RETRIES_EXHAUSTED' in body
    assert len(calls) == 6 and waits == [5] * 5


def test_retries_never_replay_hosted_image_generation(retry):
    status, _, calls, waits, _ = run(retry, [Response(b'')], payload={
        'model': 'test', 'stream': True, 'tool_choice': {'type': 'image_generation'}})
    assert status == 502 and len(calls) == 1 and not waits


def test_native_namespace_and_readonly_search_keep_retries_enabled(retry):
    assert retry.module.retries_for({'tools': [{'type': 'namespace', 'name': 'multi_agent_v1'},
        {'type': 'web_search'}, {'type': 'function', 'name': 'exec_command'}]}) == 5


def test_cancellation_during_wait_prevents_another_attempt(retry):
    status, _, calls, waits, _ = run(retry, [Response(b'')], wait=lambda event: event.set())
    assert status == 502 and len(calls) == 1 and waits == [5]


def test_response_size_is_bounded_without_retry(retry, monkeypatch):
    monkeypatch.setattr(retry.module, 'MAX_RESPONSE', 20)
    status, _, calls, waits, _ = run(retry, [Response(completed())])
    assert status == 502 and len(calls) == 1 and not waits


def test_retry_delay_is_real_and_cancellable(retry, monkeypatch):
    monkeypatch.setattr(retry.module, 'RETRY_DELAY', .15)
    calls = []
    class Connection:
        def request(self, *args, **kwargs): calls.append(time.monotonic())
        def getresponse(self): raise TimeoutError()
        def close(self): pass
    pending = retry.module.PendingResponse(Connection, b'{}', 'Bearer fixture', retries=1)
    pending.worker.start(); pending.worker.join(2)
    assert pending.done.is_set() and len(calls) == 2
    assert calls[1]-calls[0] >= .15


def test_disconnect_interrupts_blocking_upstream_and_never_retries(retry, monkeypatch):
    upstream, peer = socket.socketpair()
    started, closed = threading.Event(), threading.Event()
    calls = []
    class Connection:
        sock = upstream
        def __init__(self, *args): pass
        def request(self, *args, **kwargs): calls.append(1)
        def getresponse(self):
            started.set(); upstream.recv(1); raise OSError('cancelled')
        def close(self): upstream.close(); closed.set()
    monkeypatch.setattr(retry.bridge, 'UnixConnection', Connection)
    server = retry.bridge.BridgeServer('/unused.sock', 0)
    server.RequestHandlerClass = retry.bridge.Handler
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    client = socket.create_connection(('127.0.0.1', server.server_port))
    body = b'{"model":"test","stream":true}'
    client.sendall(b'POST /hm-codex-'+b'a'*32+b'/v1/responses HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer fixture\r\nContent-Type: application/json\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
    try:
        assert started.wait(2)
        client.shutdown(socket.SHUT_RDWR); client.close()
        assert closed.wait(2) and calls == [1]
    finally:
        client.close(); peer.close(); server.shutdown(); server.server_close(); thread.join(2)
