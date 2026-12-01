"""Isolated native adapter acceptance; run in a throwaway network=none container.

Requires candidate modules in /usr/local/lib/happynewmah and an official native
package mounted read-only at /package. /runtime and /tmp must be empty tmpfs.
Uses a deterministic loopback Responses fixture, never production credentials.
"""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, '/usr/local/lib/happynewmah')
from runtime_codex_chat import Manager, RPC
from runtime_protocol import Observer

assert os.geteuid() == 10000
home = Path('/runtime/home/.codex')
home.mkdir(parents=True)
Path('/runtime/workspaces/codex').mkdir(parents=True)
Path('/runtime/codex').mkdir()
Path('/runtime/codex/current').symlink_to('/package')
version = subprocess.check_output(['/package/bin/codex', '--version'], text=True).strip().split()[-1]
# Explicit version avoids relying on the name of this test's package mount.
calls = []
fail_next = False
concurrent_mode = False
concurrent_gate = threading.Event()
class Vendor(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        global fail_next
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        calls.append(body)
        if concurrent_mode:
            concurrent_gate.wait(15)
        if fail_next:
            fail_next = False
            self.send_response(429)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'error': {'message': 'isolated quota limit', 'type': 'rate_limit_error'}}).encode())
            return
        text = 'isolated-native-' + str(len(calls))
        item = {'type': 'message', 'id': 'msg_' + uuid4().hex, 'status': 'completed', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
        if len(calls) == 3:
            names = [tool.get('name') for tool in body.get('tools', [])]
            assert 'exec_command' in names, names
            item = {'type': 'function_call', 'id': 'fc_' + uuid4().hex, 'call_id': 'call_' + uuid4().hex,
                'status': 'completed', 'name': 'exec_command', 'arguments': json.dumps({
                    'cmd': 'printf isolated-command-approved', 'sandbox_permissions': 'require_escalated',
                    'justification': 'Isolated approval acceptance'})}
        response = {'id': 'resp_' + uuid4().hex, 'object': 'response', 'status': 'completed', 'output': [item],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
        self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
        events = [{'type': 'response.created', 'response': dict(response, output=[], status='in_progress')}]
        if item['type'] == 'function_call':
            events.extend([
                {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(item, arguments='', status='in_progress')},
                {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'item_id': item['id'], 'delta': item['arguments']},
                {'type': 'response.function_call_arguments.done', 'output_index': 0, 'item_id': item['id'], 'arguments': item['arguments']},
            ])
        else:
            events.extend([
                {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(item, content=[], status='in_progress')},
                {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'item_id': item['id'], 'delta': text},
            ])
        events.extend([
            {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
            {'type': 'response.completed', 'response': response},
        ])
        if len(calls) == 5:
            time.sleep(3)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for event in events:
                self.wfile.write(('data: ' + json.dumps(event) + '\n\n').encode()); self.wfile.flush()

server = ThreadingHTTPServer(('127.0.0.1', 19889), Vendor)
threading.Thread(target=server.serve_forever, daemon=True).start()
process = None
observer = Observer(Path('/runtime/codex'), version=version)
manager = Manager(model=lambda: {'model': 'smoke-model'}, observer=observer)

def start_server():
    global process
    config = {'model_provider': 'happynewmah', 'model': 'smoke-model',
        'model_providers.happynewmah.name': 'Isolated local fixture',
        'model_providers.happynewmah.base_url': 'http://127.0.0.1:19889/v1',
        'model_providers.happynewmah.wire_api': 'responses',
        'model_providers.happynewmah.requires_openai_auth': False,
        'model_providers.happynewmah.supports_websockets': False,
        'model_providers.happynewmah.request_max_retries': 0,
        'model_providers.happynewmah.stream_max_retries': 0}
    flags = [part for key,value in config.items() for part in ['-c', key+'='+json.dumps(value)]]
    process = subprocess.Popen(['/package/bin/codex', *flags, 'app-server', '--listen', 'unix:///tmp/hm-codex-app.sock'],
        env=dict(os.environ, CODEX_HOME=str(home), HOME='/runtime/home'),
        cwd='/runtime/workspaces/codex', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(200):
        try:
            rpc = RPC(observer=observer); rpc.close(); return
        except (OSError, TimeoutError): time.sleep(.05)
    raise AssertionError('App Server did not become ready')

def handle(value):
    result = manager.handle(value)
    assert result.get('ok'), (value['action'], result)
    return result

def wait(request):
    for _ in range(200):
        result = handle({'action': 'poll', 'requestId': request, 'cursor': 0})
        if result['state'] in ('completed', 'failed', 'interrupted', 'reconciliation_required'):
            manager.worker.join(2)
            return result
        time.sleep(.1)
    raise AssertionError('native turn timed out')

def restart():
    manager.stop(); process.terminate(); process.wait(timeout=10)
    start_server()
    manager.closing = False

try:
    start_server()
    project, alias = str(uuid4()), str(uuid4())
    handle({'action': 'create_project', 'projectId': project, 'name': 'Native acceptance'})
    created = handle({'action': 'create', 'sessionId': alias, 'projectId': project})
    native = created['id']
    assert native != alias and created['aliasIds'] == [alias]
    assert handle({'action': 'create', 'sessionId': alias, 'projectId': project})['id'] == native
    assert len(calls) == 0
    assert handle({'action': 'list', 'offset': 0})['sessions'][0]['id'] == native
    handle({'action': 'rename', 'sessionId': native, 'title': 'Saved empty native'})
    handle({'action': 'archive', 'sessionId': alias})
    restart()
    archived = handle({'action': 'list', 'offset': 0, 'archived': True})['sessions']
    assert archived[0]['id'] == native and archived[0]['title'] == 'Saved empty native'
    assert handle({'action': 'messages', 'sessionId': alias, 'offset': 0})['messages'] == []
    handle({'action': 'restore', 'sessionId': native})
    first = str(uuid4())
    request = {'action': 'send', 'sessionId': native, 'requestId': first, 'message': 'native first', 'effort': 'high'}
    handle(request)
    assert wait(first)['state'] == 'completed'
    history = handle({'action': 'messages', 'sessionId': alias, 'offset': 0})
    assert [m['role'] for m in history['messages']] == ['user', 'assistant']
    assert history['sessionId'] == native
    assert handle(dict(request, sessionId=alias))['state'] == 'completed'
    assert len(calls) == 1
    second = str(uuid4()); handle(dict(request, requestId=second, message='native second', model='second-model'))
    assert wait(second)['state'] == 'completed'
    assert 'isolated-native-1' in json.dumps(calls[1])
    assert calls[1]['model'] == 'second-model'
    # Production grants full container access. Explicitly tighten the fixture's
    # sandbox to exercise native approval forwarding before escalation.
    original_settings = manager.settings
    manager.settings = lambda session: dict(original_settings(session), sandbox='workspace-write')
    approval_key = str(uuid4())
    handle(dict(request, requestId=approval_key, message='isolated command approval'))
    approval = None
    for _ in range(100):
        update = handle({'action': 'poll', 'requestId': approval_key, 'cursor': 0})
        if update.get('approvals'):
            approval = update['approvals'][0]; break
        if update['state'] in ('completed', 'failed', 'interrupted', 'reconciliation_required'):
            break
        time.sleep(.1)
    assert approval, update
    assert approval['kind'] == 'command' and approval['canApprove']
    handle({'action': 'approve', 'requestId': approval_key, 'approvalId': approval['id'], 'decision': 'accept'})
    assert wait(approval_key)['state'] == 'completed'
    assert 'isolated-command-approved' in json.dumps(calls[3])
    manager.settings = original_settings
    stop_key = str(uuid4())
    handle(dict(request, requestId=stop_key, message='isolated slow stop'))
    for _ in range(100):
        if len(calls) >= 5: break
        time.sleep(.05)
    assert len(calls) == 5
    handle({'action': 'stop', 'requestId': stop_key})
    assert wait(stop_key)['state'] == 'interrupted'
    fail_next = True
    failed_key = str(uuid4())
    handle(dict(request, requestId=failed_key, message='isolated native failure'))
    assert wait(failed_key)['state'] == 'failed'
    rpc = RPC(observer=observer)
    assert rpc.call('thread/read', {'threadId': native, 'includeTurns': False})['thread']['status']['type'] == 'systemError'
    rpc.close()
    continued_key = str(uuid4())
    handle(dict(request, requestId=continued_key, message='continue after failure without replay'))
    assert wait(continued_key)['state'] == 'completed'
    assert manager.row('SELECT state FROM runs WHERE id=?', (failed_key,))['state'] == 'failed'
    assert len(calls) == 7
    rpc = RPC(observer=observer)
    rpc.call('thread/name/set', {'threadId': native, 'name': 'Native title authority'})
    rpc.call('thread/archive', {'threadId': native}); rpc.close()
    manager.write("UPDATE sessions SET title='stale cache',status='active' WHERE id=?", (alias,))
    assert handle({'action': 'list', 'offset': 0})['sessions'] == []
    archived = handle({'action': 'list', 'offset': 0, 'archived': True})['sessions']
    assert archived[0]['title'] == 'Native title authority'
    assert handle({'action': 'projects', 'offset': 0})['projects'][0]['sessionCount'] == 0
    assert manager.handle(dict(request, requestId=str(uuid4())))['code'] == 'CHAT_SESSION_ARCHIVED'
    handle({'action': 'restore', 'sessionId': alias})
    assert handle({'action': 'projects', 'offset': 0})['projects'][0]['sessionCount'] == 1
    legacy, legacy_native = str(uuid4()), None
    rpc = RPC(observer=observer)
    legacy_native = rpc.call('thread/start', manager.settings(manager.session(native)))['thread']['id']
    rpc.close()
    manager.write("INSERT INTO sessions(id,native,title,created,updated,project,project_id,managed,status) VALUES(?,?,?,?,?,?,?,?,?)",
        (legacy, legacy_native, 'Legacy preserved', time.time(), time.time(), 'projects/'+project, project, 1, 'archived'))
    assert manager.handle({'action': 'list', 'offset': 0})['code'] == 'CODEX_CHAT_MIGRATION_REQUIRED'
    assert handle({'action': 'migrate_native'})['done']
    assert handle({'action': 'migrate_native'})['migrated'] == 0
    legacy_view = next(s for s in handle({'action': 'list', 'offset': 0, 'archived': True})['sessions'] if s['id'] == legacy_native)
    assert legacy_view['title'] == 'Legacy preserved' and legacy_view['aliasIds'] == [legacy]
    proof = Path(created['workspace'])/'native-proof.txt'; proof.write_text('preserved')
    handle({'action': 'delete', 'sessionId': alias})
    assert manager.handle({'action': 'messages', 'sessionId': native, 'offset': 0})['code'] == 'CHAT_NOT_FOUND'
    assert manager.handle({'action': 'create', 'sessionId': alias, 'projectId': project})['code'] == 'CHAT_NOT_FOUND'
    rpc = RPC(observer=observer)
    assert rpc.call('thread/read', {'threadId': native})['thread']['id'] == native
    rpc.close()
    restart()
    assert proof.read_text() == 'preserved'
    assert manager.handle({'action': 'messages', 'sessionId': alias, 'offset': 0})['code'] == 'CHAT_NOT_FOUND'
    assert len(calls) == 7
    diagnostics = observer.export()
    assert not diagnostics['records'], diagnostics
    parallel = []
    concurrent_mode = True
    for _ in range(6):
        sid, key = str(uuid4()), str(uuid4())
        handle({'action': 'create', 'sessionId': sid})
        parallel.append(dict(action='send', sessionId=sid, requestId=key,
                             message='isolated concurrent reply', maxConcurrentSessions=5))
    for request in parallel[:5]:
        handle(request)
    assert manager.handle(parallel[5])['code'] == 'CHAT_CONCURRENCY_LIMIT'
    assert manager.handle(dict(parallel[0], requestId=str(uuid4())))['code'] == 'CHAT_SESSION_BUSY'
    assert len(handle({'action': 'list', 'offset': 0})['activeRuns']) == 5
    concurrent_gate.set()
    for request in parallel[:5]:
        assert wait(request['requestId'])['state'] == 'completed'
    concurrent_mode = False
    handle(parallel[5])
    assert wait(parallel[5]['requestId'])['state'] == 'completed'
    print(json.dumps({'version':version, 'realAppServer':True,'network':'none', 'localResponses':True,
        'nativeIdsAndAliases':True, 'emptyThreadPersistenceAndArchive':True, 'nativeTitleAndArchiveAuthority':True,
        'nativeHistoryAndResume':True, 'aliasDeduplication':True, 'legacyMigrationIdempotent':True,
        'logicalDeletionAndFiles':True, 'commandApproval':True, 'nativeStop':True,
        'strictProtocolCompatible':True, 'failedThreadResume':True, 'concurrentSessions':5,
        'sameSessionSerialized':True, 'concurrencyReleased':True, 'upstreamCalls':len(calls)}))
finally:
    manager.stop()
    if process and process.poll() is None:
        process.terminate(); process.wait(timeout=10)
    server.shutdown(); server.server_close()
