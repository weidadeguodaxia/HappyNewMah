"""Codex loopback endpoint translates owner-bound route aliases, never provider keys."""
import json
import hmac
import re
import select
import socket
import threading
from runtime_model_bridge import BridgeHandler, BridgeServer, UnixConnection, MODEL_CONNECTION_TIMEOUT
from runtime_codex_retry import PendingResponse, retries_for

CODEX_REQUEST_MAX_BYTES = 16 * 1024 * 1024


class Handler(BridgeHandler):
    def proxy(self):
        self.close_connection = True
        target = self.requestline.split()[1]
        match = re.fullmatch(r'/(hm-codex-[a-f0-9]{32})/v1/(responses|models)', target)
        if not match or (self.command, match[2]) not in {('GET', 'models'), ('POST', 'responses')}:
            return self.send_error(404)
        if self.headers.get_all('Transfer-Encoding') or self.headers.get_all('Content-Encoding'):
            return self.send_error(400)
        auth = self.headers.get_all('Authorization', [])
        lengths = self.headers.get_all('Content-Length', [])
        if len(auth) != 1:
            return self.send_error(401)
        if (len(lengths) > 1 or self.command == 'POST' and len(lengths) != 1
                or lengths and (not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 12)):
            return self.send_error(411)
        size = int(lengths[0]) if lengths else 0
        if size > CODEX_REQUEST_MAX_BYTES or self.command == 'GET' and size:
            return self.send_error(413)
        if self.command == 'POST' and self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            return self.send_error(415)
        if self.command == 'GET':
            import runtime_codex_model
            config = runtime_codex_model.read()
            if not config or config['alias'] != match[1]:
                return self.send_error(404)
            if not hmac.compare_digest(auth[0], 'Bearer ' + config['token']):
                return self.send_error(401)
            body = json.dumps({'object': 'list', 'data': [{'id': config['model'], 'object': 'model', 'owned_by': 'user-configuration'}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers(); self.wfile.write(body)
            return
        pending = None
        try:
            body = None
            if self.command == 'POST':
                raw = self.rfile.read(size)
                value = json.loads(raw)
                if len(raw) != size or not isinstance(value, dict) or not isinstance(value.get('model'), str):
                    return self.send_error(400)
                # Preserve the requested model inside the signed body. The
                # platform checks it against this alias's provider catalogue.
                value['_hmCodexModel'] = value['model']
                value['model'] = match[1]
                body = json.dumps(value, allow_nan=False, separators=(',', ':')).encode()
            pending = PendingResponse(lambda: UnixConnection(self.server.socket_path), body, auth[0], retries_for(value))
            pending.worker.start()
            while not pending.done.wait(.1):
                readable, _, _ = select.select([self.connection], [], [], 0)
                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                    return  # User stopped the turn; cancel, never retry it.
            result = pending.result
            if result is None:
                code = 'CODEX_UPSTREAM_RETRIES_EXHAUSTED' if pending.exhausted else pending.error_code
                data = json.dumps({'error': {'message': code, 'code': code}}).encode()
                self.send_response(pending.error_status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Connection', 'close')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers(); self.wfile.write(data)
                return
            self.connection.settimeout(MODEL_CONNECTION_TIMEOUT)
            self.send_response(result.status)
            self.send_header('Content-Type', result.content_type)
            self.send_header('Content-Length', str(result.size))
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            while chunk := result.file.read(65536):
                self.wfile.write(chunk)
            self.wfile.flush()
        except (OSError, ValueError):
            # No upstream body or vendor error is copied into the public error.
            if pending is None:
                self.send_error(400)
        finally:
            if pending is not None:
                pending.cancel()
                pending.worker.join(timeout=3)
                if pending.result is not None:
                    pending.result.close()


def serve():
    server = BridgeServer('/run/hm-model/model.sock', 18889)
    server.RequestHandlerClass = Handler
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
    thread.start()
    return server, thread
