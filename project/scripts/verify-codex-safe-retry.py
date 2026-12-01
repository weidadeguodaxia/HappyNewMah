"""Real Codex + real HTTP bridge in a disposable network=none container.

Mount the official package at /package, this script at /verify.py, and use an
empty writable /runtime. No production credentials or conversations are used.
"""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, '/usr/local/lib/happynewmah')
import runtime_codex_bridge as bridge
import runtime_codex_retry as retry
from runtime_codex_chat import failure_code

assert os.geteuid() == 10000
Path('/runtime/home/.codex').mkdir(parents=True)
root = Path('/runtime/acceptance')
root.mkdir(parents=True)
times, bodies = [], []
mode = 'recover'


class Vendor(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        times.append(time.monotonic()); bodies.append(body)
        count = len(times)
        if mode in ('unsupported', 'missing_context'):
            payload = {'detail': '自动路由的任务续接尚未支持；private-token'} if mode == 'unsupported' else {
                'error': {'code': 'context_missing', 'message': 'private-token'}}
            raw = json.dumps(payload).encode()
            self.send_response(501 if mode == 'unsupported' else 503)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        if mode == 'fail':
            return  # Clean HTTP EOF without response.completed.
        item = {'type': 'function_call', 'id': 'fc_'+uuid4().hex, 'call_id': 'call_'+uuid4().hex,
                'status': 'completed', 'name': 'exec_command', 'arguments': json.dumps({
                    'cmd': 'printf x >> '+str(root/('failed-effect' if count == 1 else 'effect'))})}
        if count > 2:
            item = {'type': 'message', 'id': 'msg_'+uuid4().hex, 'status': 'completed', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': 'safe-retry-accepted', 'annotations': []}]}
        response = {'id': 'resp_'+uuid4().hex, 'object': 'response', 'status': 'completed', 'output': [item],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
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
                {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'item_id': item['id'], 'delta': 'safe-retry-accepted'},
            ])
        events.append({'type': 'response.output_item.done', 'output_index': 0, 'item': item})
        if count != 1:
            events.append({'type': 'response.completed', 'response': response})
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for event in events:
                self.wfile.write(('data: '+json.dumps(event)+'\n\n').encode()); self.wfile.flush()


vendor = ThreadingHTTPServer(('127.0.0.1', 0), Vendor)
threading.Thread(target=vendor.serve_forever, daemon=True).start()
bridge.UnixConnection = lambda path: http.client.HTTPConnection('127.0.0.1', vendor.server_port, timeout=10)
server = bridge.BridgeServer('/unused.sock', 0)
server.RequestHandlerClass = bridge.Handler
threading.Thread(target=server.serve_forever, daemon=True).start()
binary = '/package/bin/codex'
version = subprocess.check_output([binary, '--version'], text=True).strip()


def execute(name):
    home = root/name
    home.mkdir()
    config = {'model': 'fixture', 'model_provider': 'happynewmah',
        'model_providers.happynewmah.name': 'Isolated safe retry',
        'model_providers.happynewmah.base_url': 'http://127.0.0.1:'+str(server.server_port)+'/hm-codex-'+'a'*32+'/v1',
        'model_providers.happynewmah.wire_api': 'responses',
        'model_providers.happynewmah.env_key': 'FIXTURE_API_KEY',
        'model_providers.happynewmah.requires_openai_auth': False,
        'model_providers.happynewmah.supports_websockets': False,
        'model_providers.happynewmah.request_max_retries': 0,
        'model_providers.happynewmah.stream_max_retries': 0}
    flags = [part for key, value in config.items() for part in ('-c', key+'='+json.dumps(value))]
    return subprocess.run([binary, *flags, 'exec', '--skip-git-repo-check', '--sandbox', 'danger-full-access',
        '-C', str(root), 'Perform the isolated acceptance task.'],
        env=dict(os.environ, CODEX_HOME=str(home), FIXTURE_API_KEY='isolated-fixture'),
        capture_output=True, text=True, timeout=50)


try:
    result = execute('recover-home')
    assert result.returncode == 0, (result.stderr[-2000:], [{'type': tool.get('type'), 'name': tool.get('name')} for tool in bodies[0].get('tools', [])], bodies[0].get('tool_choice'))
    assert len(times) == 3 and bodies[0] == bodies[1], (len(times), bodies)
    assert times[1]-times[0] >= 5, times
    assert not (root/'failed-effect').exists()
    assert (root/'effect').read_text() == 'x'
    assert 'safe-retry-accepted' in result.stdout
    recovered_delay = times[1]-times[0]
    mode = 'fail'; times.clear(); bodies.clear()
    result = execute('failure-home')
    assert result.returncode != 0 and len(times) == 6, (result.returncode, len(times), result.stderr[-1500:])
    assert all(b-a >= 5 for a, b in zip(times, times[1:])), times
    assert 'CODEX_UPSTREAM_RETRIES_EXHAUSTED' in result.stderr, result.stderr[-2000:]
    assert failure_code(result.stderr) == 'CODEX_UPSTREAM_RETRIES_EXHAUSTED'
    assert (root/'effect').read_text() == 'x'
    retry_intervals = [b-a for a, b in zip(times, times[1:])]
    deterministic = []
    for mode, code in [('unsupported', 'MODEL_CAPABILITY_UNSUPPORTED'), ('missing_context', 'context_missing')]:
        times.clear(); bodies.clear()
        result = execute(mode + '-home')
        assert result.returncode != 0 and len(times) == 1, (result.returncode, len(times), result.stderr[-1500:])
        assert failure_code(result.stderr) == code, result.stderr[-2000:]
        assert 'private-token' not in result.stderr
        deterministic.append({'code': code, 'attempts': len(times)})
    print(json.dumps({'version': version, 'recovered': True, 'failedToolExecutions': 0,
        'successfulToolExecutions': 1, 'recoveryDelaySeconds': recovered_delay,
        'exhaustedAttempts': 6, 'retryIntervalsSeconds': retry_intervals, 'deterministicErrors': deterministic,
        'classifiedError': True, 'network': 'none', 'vendor': 'local fixture'}))
finally:
    server.shutdown(); server.server_close(); vendor.shutdown(); vendor.server_close()
