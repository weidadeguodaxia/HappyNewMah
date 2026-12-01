#!/usr/bin/env python3
"""Small manager-side client; no Docker dependency or Docker socket access.

The manager must derive user_id from its authenticated server-side session, never
trust a browser-supplied owner ID. Mount only the control socket directory, not
/var/run/docker.sock. Run the manager as UID 3122 (GID alone is insufficient).
"""
import json
import socket
import sys
import time

SOCKET_PATH = "/run/happynewmah-runtime/control.sock"
MAX_REQUEST = 65536
MAX_RESPONSE = 1024 * 1024
TIMEOUT = 180
MAX_STREAM = 4 * 1024 * 1024
MAX_FRAME = 65536


def request(payload, socket_path=SOCKET_PATH, timeout=TIMEOUT):
    """socket_path is an application/testing parameter, never part of wire JSON."""
    try:
        wire = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    except (ValueError, TypeError, RecursionError):
        return {"ok": False, "error": {"code": "invalid_json", "message": "Invalid request JSON"}}
    if len(wire) > MAX_REQUEST:
        return {"ok": False, "error": {"code": "request_too_large", "message": "Request exceeds size limit"}}
    try:
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(socket_path)
            connection.sendall(wire)
            data = bytearray()
            while b"\n" not in data:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                connection.settimeout(remaining)
                chunk = connection.recv(min(8192, MAX_RESPONSE + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise ValueError()
            # One JSON response; no transport errors or raw bytes are printed.
            response = json.loads(data)
            if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                raise ValueError()
            return response
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {"ok": False, "error": {"code": "controller_unavailable", "message": "Controller unavailable or invalid response"}}


def request_stream(payload, socket_path=SOCKET_PATH, timeout=TIMEOUT + 10):
    """Yield bounded NDJSON immediately. Caller must close on browser disconnect."""
    try:
        if not isinstance(payload, dict) or payload.get('op') != 'chat':
            raise ValueError()
        wire = json.dumps(payload, separators=(',', ':'), allow_nan=False).encode() + b'\n'
        if len(wire) > MAX_REQUEST:
            raise ValueError()
        deadline, total, pending = time.monotonic() + timeout, 0, bytearray()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(socket_path)
            connection.sendall(wire)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                connection.settimeout(remaining)
                block = connection.recv(8192)
                if not block:
                    raise ValueError()
                total += len(block)
                if total > MAX_STREAM:
                    raise ValueError()
                pending.extend(block)
                while b'\n' in pending:
                    line, _, rest = pending.partition(b'\n')
                    pending = bytearray(rest)
                    if len(line) > MAX_FRAME:
                        raise ValueError()
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise ValueError()
                    if frame.get('type') == 'delta' and isinstance(frame.get('text'), str):
                        yield {'type': 'delta', 'text': frame['text']}
                    elif frame.get('type') == 'done' and isinstance(frame.get('usage'), dict):
                        usage = {k: v for k, v in frame['usage'].items()
                                 if k in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                                 and type(v) is int and 0 <= v <= 10**12}
                        yield {'type': 'done', 'usage': usage}
                        return
                    elif frame.get('type') == 'error' or frame.get('ok') is False:
                        error = frame.get('error', {})
                        if not isinstance(error, dict) or not isinstance(error.get('code'), str) or not isinstance(error.get('message'), str):
                            raise ValueError()
                        yield {'type': 'error', 'ok': False, 'error': {'code': error['code'], 'message': error['message']}}
                        return
                    else:
                        raise ValueError()
                if len(pending) > MAX_FRAME:
                    raise ValueError()
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        yield {'type': 'error', 'ok': False, 'error': {'code': 'controller_unavailable', 'message': 'Controller unavailable or invalid stream'}}


def main():
    streaming = sys.argv[1:] == ['--stream']
    try:
        if sys.argv[1:] not in ([], ['--stream']):
            raise ValueError()
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ValueError()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError()
        if streaming:
            last = None
            for frame in request_stream(payload):
                print(json.dumps(frame, separators=(',', ':')), flush=True)
                last = frame
            return 0 if last and last.get('type') == 'done' else 1
        response = request(payload)
    except (ValueError, UnicodeError, RecursionError):
        response = {"ok": False, "error": {"code": "invalid_json", "message": "Invalid or oversized request JSON"}}
    if streaming:
        response['type'] = 'error'
    print(json.dumps(response, separators=(",", ":")), flush=True)
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
