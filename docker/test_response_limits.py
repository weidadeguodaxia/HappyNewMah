"""Isolated response-boundary checks; never calls Docker or tenant operations."""
import contextlib
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent / 'controller'
sys.path.insert(0, str(ROOT))
with patch.dict(sys.modules, {name: types.SimpleNamespace(install=lambda module: None) for name in (
        'host_codex', 'host_resources', 'host_postgresql', 'host_environment', 'host_sites', 'extensions_host')}):
    import host_controller as host
import manager_client as client


class ResponseLimits(unittest.TestCase):
    def test_controller_wire_boundary(self):
        class Controller(host.Controller):
            def __init__(self, text): self.text = text
            def validate_request(self, request): return request
            def locked(self): return contextlib.nullcontext()
            def dispatch(self, request): return {'text': self.text}
        overhead = len(host.encoded({'ok': True, 'text': ''})) + 1
        for size in (1048575, 1048576, 1048577):
            with self.subTest(size=size):
                result = Controller('x' * (size - overhead)).handle({'op': 'list_users'})
                self.assertEqual(result['ok'], size <= 1048576)
                if size > 1048576:
                    self.assertEqual(result['error']['code'], 'response_too_large')

    def test_docker_capture_boundary(self):
        popen = subprocess.Popen
        for size in (1048576, 1048577):
            def process(*args, **kwargs):
                return popen([sys.executable, '-c', f'import sys; sys.stdout.buffer.write(b"x"*{size})'], **kwargs)
            with self.subTest(size=size), patch.object(host.subprocess, 'Popen', process):
                if size <= 1048576:
                    code, output, error = host.Docker().run(['unused'])
                    self.assertEqual((code, len(output), error), (0, size, b''))
                else:
                    with self.assertRaises(host.ControlError) as raised:
                        host.Docker().run(['unused'])
                    self.assertEqual(raised.exception.code, 'docker_output_limit')

    def test_manager_client_wire_boundary(self):
        for size in (1048575, 1048576, 1048577):
            wire = b'{"ok":true,"text":"' + b'x' * (size - 22) + b'"}\n'
            with self.subTest(size=size), tempfile.TemporaryDirectory() as folder:
                path = str(Path(folder) / 'control.sock')
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(path)
                    server.listen(1)
                    def respond():
                        connection, _ = server.accept()
                        with connection:
                            connection.recv(65536)
                            connection.sendall(wire)
                    thread = threading.Thread(target=respond)
                    thread.start()
                    try:
                        result = client.request({'op': 'list_users'}, socket_path=path)
                    finally:
                        thread.join(5)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(result['ok'], size <= 1048576)
                    if size <= 1048576:
                        self.assertEqual(result['text'], 'x' * (size - 22))


if __name__ == '__main__':
    unittest.main()
