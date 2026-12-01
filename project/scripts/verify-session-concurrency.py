"""Real Codex concurrency check in a disposable network=none container.

Mount an approved official package read-only at /package, with empty writable
tmpfs mounts at /runtime and /run/hm-model. No real credentials or vendor calls.
"""
import contextlib
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import socketserver
import subprocess
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, '/usr/local/lib/happynewmah')
import runtime_codex as runtime

gates = {}
received = []
lock = threading.Lock()


class Vendor(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        with lock:
            index = len(received)
            key = next(key for key in gates if 'CONCURRENCY_'+key in body)
            gate = gates[key]
            received.append(key)
        if not gate.wait(30):
            self.send_error(500)
            return
        text = f'isolated-concurrency-reply-{index}'
        item = {'type': 'message', 'id': 'msg_'+uuid4().hex, 'status': 'completed', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
        response = {'id': 'resp_'+uuid4().hex, 'object': 'response', 'status': 'completed', 'output': [item],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for event in [
                {'type': 'response.created', 'response': dict(response, output=[], status='in_progress')},
                {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(item, content=[], status='in_progress')},
                {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'item_id': item['id'], 'delta': text},
                {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                {'type': 'response.completed', 'response': response},
            ]:
                self.wfile.write(('data: '+json.dumps(event)+'\n\n').encode())
                self.wfile.flush()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def until(predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError('isolated concurrency check timed out')


def call(payload):
    value = runtime.rpc('chat', payload={'chat': payload})
    assert value.get('ok'), value
    return value


server = Server('/run/hm-model/model.sock', Vendor)
threading.Thread(target=server.serve_forever, daemon=True).start()
Path('/runtime/codex').mkdir(parents=True)
version = subprocess.check_output(['/package/bin/codex', '--version'], text=True).strip().removeprefix('codex-cli ')
release = Path('/runtime/codex/releases')/version
release.mkdir(parents=True)
for item in Path('/package').iterdir():
    (release/item.name).symlink_to(item)
Path('/runtime/codex/current').symlink_to(release)
service = subprocess.Popen([sys.executable, '-I', '-B', '/usr/local/lib/happynewmah/runtime_codex.py', 'serve'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    until(lambda: Path(runtime.CONTROL).exists() and Path(runtime.APP).exists())
    operation = str(uuid4())
    configured = runtime.rpc('configure', operation, {'alias': 'hm-codex-'+operation.replace('-', ''),
        'model': 'smoke-model', 'token': 'x'*64,
        'expected_revision': __import__('hashlib').sha256(b'').hexdigest()})
    assert configured.get('ok'), configured
    for limit in (3, 5):
        start = len(received)
        requests = []
        for _ in range(limit+1):
            created = call({'action': 'create', 'sessionId': str(uuid4())})
            key = str(uuid4())
            gates[key] = threading.Event()
            requests.append({'action': 'send', 'sessionId': created['sessionId'], 'requestId': key,
                             'message': 'Reply briefly. Do not use tools. CONCURRENCY_'+key, 'maxConcurrentSessions': limit})
        for request in requests[:limit]:
            call(request)
        until(lambda: len(received) == start+limit)
        assert len(call({'action': 'list', 'offset': 0})['activeRuns']) == limit
        assert runtime.rpc('chat', payload={'chat': requests[-1]})['code'] == 'CHAT_CONCURRENCY_LIMIT'
        call(requests[0])  # Idempotent even when all slots are occupied.
        assert runtime.rpc('chat', payload={'chat': dict(requests[0], requestId=str(uuid4()))})['code'] == 'CHAT_SESSION_BUSY'
        gates[requests[0]['requestId']].set()
        until(lambda: call({'action': 'poll', 'requestId': requests[0]['requestId'], 'cursor': 0})['state'] == 'completed')
        # The native completion event can precede worker teardown slightly.
        until(lambda: len(call({'action': 'list', 'offset': 0})['activeRuns']) == limit-1)
        time.sleep(.1)
        call(requests[-1])
        until(lambda: len(received) == start+limit+1)
        for request in requests:
            gates[request['requestId']].set()
        for request in requests:
            until(lambda: call({'action': 'poll', 'requestId': request['requestId'], 'cursor': 0})['state'] == 'completed')
            history = call({'action': 'messages', 'sessionId': request['sessionId'], 'offset': 0})
            assert len([item for item in history['messages'] if item['role'] == 'assistant']) == 1
        until(lambda: not call({'action': 'list', 'offset': 0})['activeRuns'])
    print(json.dumps({'realAppServer': True, 'limits': [3, 5], 'simultaneousModelRequests': True,
        'overflowRejected': True, 'completionReleasesSlot': True, 'sameSessionExclusive': True,
        'idempotency': True, 'separateHistories': True, 'network': 'none'}))
finally:
    for gate in gates.values():
        gate.set()
    service.terminate()
    service.wait(timeout=15)
    server.shutdown()
    server.server_close()
