#!/usr/bin/env python3
"""Disposable UID3122 raw stream peer; no production key or public connection."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time


async def main(config):
    key = config['key'].encode()
    seen = set()
    async def handle(reader, writer):
        try:
            value = json.loads(await reader.readline())
            stamp, request = value['timestamp'], value['request']
            raw = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
            expected = hmac.new(key, b'hnm-network-v1\n' + stamp.encode() + b'\n' + hashlib.sha256(raw).hexdigest().encode(), hashlib.sha256).hexdigest()
            assert hmac.compare_digest(expected, value['signature'])
            assert abs(time.time_ns() - int(stamp)) < 30_000_000_000
            assert expected not in seen
            seen.add(expected)
            if request['host'] == 'deny.example':
                writer.write(b'{"ok":false,"status":403,"error":{"code":"TEST_POLICY_DENIED"}}\n')
                await writer.drain()
                return
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            if request['host'] == 'identity.example':
                assert await reader.readline() == b'IDENTITY\n'
                writer.write(json.dumps({**request, 'signatureVerified': True, 'platformUid': os.getuid()}).encode() + b'\n')
                await writer.drain()
            elif request['host'] == 'halfclose.example':
                data = await reader.read()
                assert data == b'request-body'
                await asyncio.sleep(.05)
                writer.write(b'r' * 131072)
                await writer.drain()
                writer.write_eof()
            else:
                while part := await reader.read(32768):
                    writer.write(part)
                    await writer.drain()
        except (ValueError, TypeError, KeyError, AssertionError, OSError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
    path = Path(config['socket'])
    server = await asyncio.start_unix_server(handle, path=str(path), limit=8193)
    os.chmod(path, 0o600)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main(json.loads(sys.stdin.buffer.read(4096))))
