#!/usr/bin/python3 -I
"""Chrome Native Messaging ↔ private desktop Unix socket; no network or shell."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading

LIMIT = 65536


def exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise EOFError
    return data


def main():
    manifest = json.loads(Path(__file__).with_name('xyz.hnm.tab.json').read_text())
    if sys.argv[1:2] != manifest['allowed_origins']:
        return 1
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect(os.path.join(os.environ['XDG_RUNTIME_DIR'], 'hnm-tab.sock'))

        def upstream():
            try:
                while True:
                    n, = struct.unpack('=I', exact(sys.stdin.buffer, 4))
                    if not 0 < n <= LIMIT:
                        raise ValueError
                    msg = json.loads(exact(sys.stdin.buffer, n))
                    conn.sendall(json.dumps(msg, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
            except (OSError, EOFError, ValueError):
                conn.shutdown(socket.SHUT_RDWR)

        threading.Thread(target=upstream, daemon=True).start()
        with conn.makefile('rb') as f:
            while line := f.readline(LIMIT + 1):
                if len(line) > LIMIT or not line.endswith(b'\n'):
                    return 1
                sys.stdout.buffer.write(struct.pack('=I', len(line)) + line)
                sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    try:
        status = main()
    except (ValueError, KeyError, OSError):
        status = 1
    os._exit(status)  # stdin reader may still be blocked when desktop revokes access
