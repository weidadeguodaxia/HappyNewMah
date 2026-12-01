#!/usr/bin/env python3
"""Read-only external HTTPS/WSS verification, runnable with standard Python."""
import argparse
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import struct
import time

HOST = 'c.device.hnm.151051.xyz'
PORT = 23989


def exact(connection, size):
    result = b''
    while len(result) < size:
        part = connection.recv(size - len(result))
        if not part:
            raise RuntimeError('Unexpected end of WebSocket response')
        result += part
    return result


def frame(connection):
    header = exact(connection, 2)
    if header[1] & 0x80:
        raise RuntimeError('Unexpected masked server frame')
    size = header[1] & 0x7f
    if size == 126:
        size = struct.unpack('!H', exact(connection, 2))[0]
    elif size == 127:
        size = struct.unpack('!Q', exact(connection, 8))[0]
    if size > 4096:
        raise RuntimeError('Unexpected oversized probe response')
    return header[0] & 0xf, exact(connection, size)


def websocket_check(context, address, message='ping'):
    key = base64.b64encode(os.urandom(16)).decode()
    with socket.create_connection((address, PORT), timeout=10) as tcp:
        with context.wrap_socket(tcp, server_hostname=HOST) as connection:
            connection.sendall((f'GET /transport/probe HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n'
                                'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                                f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
            header = b''
            while not header.endswith(b'\r\n\r\n'):
                header += exact(connection, 1)
                if len(header) > 8192:
                    raise RuntimeError('Oversized handshake headers')
            lines = header.decode().split('\r\n')
            if not lines[0].startswith('HTTP/1.1 101 '):
                raise RuntimeError('WebSocket upgrade failed: ' + lines[0])
            headers = dict(line.split(': ', 1) for line in lines[1:] if ': ' in line)
            headers = {name.lower(): value for name, value in headers.items()}
            expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            if headers.get('sec-websocket-accept') != expected:
                raise RuntimeError('Invalid WebSocket accept response')
            payload = message.encode()
            mask = os.urandom(4)
            connection.sendall(bytes([0x81, 0x80 | len(payload)]) + mask
                               + bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))
            opcode, result = frame(connection)
            if message == 'ping':
                if opcode != 1 or json.loads(result) != {'type': 'pong', 'scope': 'transport-probe'}:
                    raise RuntimeError('Incorrect transport ping result')
                opcode, result = frame(connection)
                expected_code = 1000
            else:
                expected_code = 1008
            if opcode != 8 or struct.unpack('!H', result[:2])[0] != expected_code:
                raise RuntimeError('Incorrect transport close result')
            mask = os.urandom(4)
            connection.sendall(bytes([0x88, 0x80 | len(result)]) + mask
                               + bytes(value ^ mask[index % 4] for index, value in enumerate(result)))
            return {'upgrade': 101, 'closeCode': expected_code}


def main():
    global HOST
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', choices=['c.device.hnm.151051.xyz','u.device.hnm.151051.xyz'], default=HOST)
    parser.add_argument('--connect-address', type=ipaddress.IPv4Address, help='Test an explicit IPv4 address while retaining hostname/SNI/TLS validation')
    args = parser.parse_args()
    HOST = args.host
    started = time.monotonic()
    context = ssl.create_default_context()
    result = {'host': HOST, 'port': PORT,
              'addresses': [str(args.connect_address)] if args.connect_address else sorted({item[4][0] for item in socket.getaddrinfo(HOST, PORT, socket.AF_INET, socket.SOCK_STREAM)})}
    # This entry intentionally has IPv4 only. Resolve it once per verification
    # and keep hostname verification/SNI for every connection, including explicit address tests.
    address = result['addresses'][0]
    def https_connection():
        connection = http.client.HTTPSConnection(HOST, PORT, timeout=10, context=context)
        tcp = socket.create_connection((address, PORT), timeout=10)
        try:
            connection.sock = context.wrap_socket(tcp, server_hostname=HOST)
        except BaseException:
            tcp.close()
            raise
        return connection
    connection = https_connection()
    connection.request('GET', '/health')
    response = connection.getresponse()
    body = json.loads(response.read(4096))
    if response.status != 200 or body != {'ok': True, 'scope': 'transport-probe'}:
        raise RuntimeError('Incorrect HTTPS transport probe status')
    result['https'] = response.status
    result['healthScope'] = body['scope']
    connection.close()
    result['wss'] = websocket_check(context, address)
    result['commandRejected'] = websocket_check(context, address, 'execute-command')
    # Check authentication on an actual file method, without creating data.
    # Other business routes have their own method and authentication rules.
    connection = https_connection()
    connection.request('POST', '/files', body=b'{}', headers={'Content-Type': 'application/json'})
    response = connection.getresponse()
    if response.status != 401:
        raise RuntimeError('Unauthenticated file creation was not rejected')
    result['unauthenticatedFileCreate'] = response.status
    response.read(4096)
    connection.close()
    connection = https_connection()
    connection.request('GET', '/unknown')
    response = connection.getresponse()
    if response.status != 404:
        raise RuntimeError('Unexpected status at unknown path')
    result['unknownPath'] = response.status
    response.read(4096)
    connection.close()
    result.update(passed=True, elapsedSeconds=round(time.monotonic() - started, 3))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
