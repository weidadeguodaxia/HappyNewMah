"""Run only in an isolated Codex chat image with tmpfs /runtime and /run/hm-model.

Uses real Codex App Server and a deterministic local Responses provider. No
production credentials, files, models or network are used by this test.
"""
import contextlib
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import socketserver
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, '/usr/local/lib/happynewmah')
import runtime_codex as runtime

calls = []
class Vendor(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        calls.append(body)
        text = 'native-reply-' + str(len(calls))
        item = {'type': 'message', 'id': 'msg_' + uuid4().hex, 'status': 'completed', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
        response = {'id': 'resp_' + uuid4().hex, 'object': 'response', 'status': 'completed', 'output': [item],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
        self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(('data: ' + json.dumps({'type': 'response.created', 'response': dict(response, output=[], status='in_progress')}) + '\n\n').encode()); self.wfile.flush()
            if 'NATIVE_SLOW' in json.dumps(body):
                time.sleep(6)
            for event in [
                {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(item, content=[], status='in_progress')},
                {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'item_id': item['id'], 'delta': text},
                {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                {'type': 'response.completed', 'response': response},
            ]:
                self.wfile.write(('data: ' + json.dumps(event) + '\n\n').encode()); self.wfile.flush()

class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

server = Server('/run/hm-model/model.sock', Vendor)
threading.Thread(target=server.serve_forever, daemon=True).start()

def call(value):
    result = runtime.rpc('chat', payload={'chat': value})
    assert result['ok'], result
    return result

def wait(key):
    values, cursor = [], 0
    for _ in range(200):
        result = call({'action': 'poll', 'requestId': key, 'cursor': cursor})
        cursor = result['cursor']; values += result['events']
        if result['state'] in ('completed', 'failed', 'interrupted') and not result['hasMore']:
            return result, values
        time.sleep(.1)
    raise AssertionError('turn timeout')

operation = str(uuid4())
settings = {'operation_id': operation, 'alias': 'hm-codex-' + operation.replace('-', ''), 'model': 'smoke-model', 'token': 'x'*64,
            'expected_revision': __import__('hashlib').sha256(b'').hexdigest()}
result = runtime.rpc('configure', operation, {k:v for k,v in settings.items() if k!='operation_id'})
assert result['ok'], result
sid, key = str(uuid4()), str(uuid4())
project_id = str(uuid4())
call({'action': 'create_project', 'projectId': project_id, 'name': 'native-project'})
call({'action': 'create', 'sessionId': sid, 'projectId': project_id})
request = {'action': 'send', 'sessionId': sid, 'requestId': key, 'message': 'native hello'}
call(request); call(request)
result, events = wait(key)
assert result['state'] == 'completed', (result, events)
assert any(e.get('text') == 'native-reply-1' for e in events), events
assert len(calls) == 1
project = Path('/runtime/workspaces/projects')/project_id
(project/'persistent.txt').write_text('project persistence proof')
import sqlite3
with sqlite3.connect('/runtime/codex/web-chat.sqlite3') as db:
    native = db.execute('SELECT native FROM sessions WHERE id=?', (sid,)).fetchone()[0]
from runtime_codex_chat import RPC
rpc = RPC()
try:
    assert rpc.call('thread/read', {'threadId': native})['thread']['cwd'] == str(project)
finally:
    rpc.close()
history = call({'action': 'messages', 'sessionId': sid, 'offset': 0})
assert [m['role'] for m in history['messages']] == ['user', 'assistant'], history
key2 = str(uuid4()); call(dict(request, requestId=key2, message='native second'))
result, events = wait(key2)
assert result['state'] == 'completed', (result, events)
assert 'native-reply-1' in json.dumps(calls[1]), 'resumed conversation missing first assistant output'
history = call({'action': 'messages', 'sessionId': sid, 'offset': 0})
assert history['messages'][-1]['text'] == 'native-reply-2', history
slow = str(uuid4()); call(dict(request, requestId=slow, message='NATIVE_SLOW'))
for _ in range(100):
    if len(calls) == 3: break
    time.sleep(.05)
call({'action': 'stop', 'requestId': slow})
result, events = wait(slow)
assert result['state'] == 'interrupted', result
restart = runtime.rpc('restart', str(uuid4())); assert restart['ok'], restart
assert call(request)['state'] == 'completed'
assert (project/'persistent.txt').read_text() == 'project persistence proof'
assert next(s for s in call({'action': 'list', 'offset': 0})['sessions'] if s['id'] == sid)['projectId'] == project_id
assert call({'action': 'messages', 'sessionId': sid, 'offset': 0})['messages']
unicode_sid, unicode_key = str(uuid4()), str(uuid4())
call({'action': 'create', 'sessionId': unicode_sid})
call({'action': 'send', 'sessionId': unicode_sid, 'requestId': unicode_key, 'message': '😀'*8000})
result, _ = wait(unicode_key)
assert result['state'] == 'completed', result
assert '😀'*8000 in json.dumps(calls[-1], ensure_ascii=False)
assert next(s for s in call({'action': 'list', 'offset': 0})['sessions'] if s['id'] == unicode_sid)['workspace'] == '/runtime/workspaces/default'
with sqlite3.connect('/runtime/codex/web-chat.sqlite3') as db:
    default_native = db.execute('SELECT native FROM sessions WHERE id=?', (unicode_sid,)).fetchone()[0]
rpc = RPC()
try:
    assert rpc.call('thread/read', {'threadId': default_native})['thread']['cwd'] == '/runtime/workspaces/default'
finally:
    rpc.close()
Path('/runtime/workspaces/default/default-proof.txt').write_text('default persistence proof')
Path('/runtime/probe-proof.json').write_text(json.dumps({'projectId': project_id, 'sessionId': sid, 'defaultSessionId': unicode_sid}))
print(json.dumps({'realAppServer': True, 'localResponsesProvider': True, 'deduplicated': True, 'nativeResumeContext': True,
                  'defaultChatCwd': True, 'projectCwd': True, 'projectBindingAfterRestart': True, 'projectFileAfterRestart': True, 'history': True, 'stop': True, 'restartHistoryAndDedup': True, 'unicode8000': True, 'network': 'none'}))
server.shutdown(); server.server_close()
