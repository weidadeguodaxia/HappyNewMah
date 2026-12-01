"""Launch Hermes with per-process Feishu egress and verified WS observations.

No service credentials appear in the connection marker, arguments or logs.
The installed Hermes/Lark version is verified by deployment tests.
"""
import json
import os
from pathlib import Path
import selectors
import socket
import socketserver
import sys
import threading
import time

SOCKET = '/run/hm-model/feishu.sock'


class Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        remote = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            remote.connect(SOCKET)
            with selectors.DefaultSelector() as sel:
                sel.register(self.request, selectors.EVENT_READ, remote)
                sel.register(remote, selectors.EVENT_READ, self.request)
                while True:
                    for key, _ in sel.select(300):
                        data = key.fileobj.recv(65536)
                        if not data:
                            return
                        key.data.sendall(data)
        except OSError:
            pass
        finally:
            remote.close()


class Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False


def main():
    home = Path(os.environ['HERMES_HOME'])
    marker = home / '.hm-feishu-applied.json'
    if marker.is_file():
        from runtime_profiles import atomic_write, read_regular, decode_request
        applied = decode_request(read_regular(marker))
        proxy = Proxy(('127.0.0.1', 0), Tunnel)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        proxy_url = 'http://127.0.0.1:' + str(proxy.server_address[1])
        os.environ.update(HTTPS_PROXY=proxy_url, HTTP_PROXY=proxy_url, NO_PROXY='127.0.0.1,localhost,::1')
        import lark_oapi.ws.client as sdk
        sdk._ws_connect_kwargs = lambda: {'proxy': proxy_url}
        clients = []
        original_init = sdk.Client.__init__
        def init(client, *args, **kwargs):
            original_init(client, *args, **kwargs)
            clients.append(client)
        sdk.Client.__init__ = init
        def monitor():
            while True:
                connected = any(getattr(getattr(client, '_conn', None), 'state', None) == 1 for client in clients)
                state = {'operationId': applied['operationId'], 'pid': os.getpid(),
                         'connected': connected, 'checkedAt': time.time()}
                try:
                    atomic_write(home / '.hm-feishu-connection.json', json.dumps(state).encode())
                except OSError:
                    pass
                time.sleep(2)
        threading.Thread(target=monitor, daemon=True).start()
    from gateway_web_chat import install as install_web_chat
    install_web_chat()
    from hermes_cli.main import main as hermes_main
    return hermes_main()


if __name__ == '__main__':
    sys.exit(main())
