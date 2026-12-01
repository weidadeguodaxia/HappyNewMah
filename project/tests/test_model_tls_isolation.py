from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import http.client
import socket
import ssl
import struct
import threading
import time
from types import SimpleNamespace

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest

from backend.model_transport import UpstreamConnection, UpstreamDeadline


@pytest.fixture
def tls_peers(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
        .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    server_context.num_tickets = 0
    client_context = ssl.create_default_context(cafile=str(cert_path))
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(2)
    listener.settimeout(3)
    release, reset_done = threading.Event(), threading.Event()
    workers, clients, errors = [], [], []

    def serve(raw):
        try:
            with server_context.wrap_socket(raw, server_side=True) as peer:
                peer.settimeout(3)
                command = peer.recv(16)
                if command == b'reset':
                    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                else:
                    peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n')
                    if release.wait(3):
                        peer.sendall(b'OK')
            if command == b'reset':
                reset_done.set()
        except OSError as error:
            errors.append(error)

    def accept():
        try:
            for _ in range(2):
                raw, _ = listener.accept()
                worker = threading.Thread(target=serve, args=(raw,), daemon=True)
                workers.append(worker)
                worker.start()
        except OSError as error:
            errors.append(error)

    acceptor = threading.Thread(target=accept, daemon=True)
    acceptor.start()

    def connect(command):
        raw = socket.create_connection(listener.getsockname(), timeout=2)
        peer = client_context.wrap_socket(raw, server_hostname='localhost')
        clients.append(peer)
        peer.sendall(command)
        return peer

    try:
        yield SimpleNamespace(connect=connect, release=release, reset_done=reset_done)
    finally:
        release.set()
        for client in clients:
            client.close()
        listener.close()
        acceptor.join(4)
        for worker in workers:
            worker.join(4)
        assert not errors


@pytest.mark.parametrize('method', ['read', 'read1'])
def test_healthy_tls_read_survives_another_connections_error(tls_peers, method):
    healthy = tls_peers.connect(b'healthy')
    response = http.client.HTTPResponse(healthy)
    response.begin()
    deadline = UpstreamDeadline(5)
    deadline.track(healthy)
    connection = UpstreamConnection(SimpleNamespace(sock=healthy, close=healthy.close), response, deadline)
    broken = tls_peers.connect(b'reset')
    assert tls_peers.reset_done.wait(2)

    def fail_then_read():
        until = time.monotonic() + 1
        while not broken.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) and time.monotonic() < until:
            time.sleep(.001)
        with pytest.raises(OSError):
            broken.send(b'fail')
        release = threading.Timer(.05, tls_peers.release.set)
        release.start()
        try:
            return getattr(connection, method)(2)
        finally:
            release.join(1)

    try:
        with ThreadPoolExecutor(max_workers=1) as shared:
            assert shared.submit(fail_then_read).result(timeout=3) == b'OK'
    finally:
        connection.close()


def test_close_interrupts_tls_read_and_releases_its_thread(tls_peers):
    healthy = tls_peers.connect(b'healthy')
    response = http.client.HTTPResponse(healthy)
    response.begin()
    tls_peers.connect(b'reset')
    assert tls_peers.reset_done.wait(2)
    reading, done = threading.Event(), threading.Event()
    readers = []
    original_read = response.read1

    def observed_read(size):
        readers.append(threading.current_thread())
        reading.set()
        return original_read(size)

    response.read1 = observed_read
    deadline = UpstreamDeadline(5)
    deadline.track(healthy)
    connection = UpstreamConnection(SimpleNamespace(sock=healthy, close=healthy.close), response, deadline)

    def read():
        try:
            connection.read1(2)
        except OSError:
            pass
        finally:
            done.set()

    caller = threading.Thread(target=read, daemon=True)
    caller.start()
    try:
        assert reading.wait(1)
        connection.close()
        assert done.wait(1)
        assert readers and not readers[0].is_alive()
        assert not deadline.timer.is_alive()
        connection.close()
        with pytest.raises(OSError):
            connection.read1(2)
    finally:
        connection.close()
        caller.join(2)
