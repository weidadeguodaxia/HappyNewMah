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
MAX_RESPONSE = 262144
TIMEOUT = 180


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


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ValueError()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError()
        response = request(payload)
    except (ValueError, UnicodeError, RecursionError):
        response = {"ok": False, "error": {"code": "invalid_json", "message": "Invalid or oversized request JSON"}}
    print(json.dumps(response, separators=(",", ":")))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
