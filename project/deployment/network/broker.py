#!/usr/bin/env python3
"""Kernel-authenticated tenant network streams; root has no TCP capability.

Reuses the deployed, root-owned device broker's container identity verifier.
Only owner-bound signed handshakes are sent to the platform. The platform,
never this root process, opens network connections or chooses a client route.
"""
from __future__ import annotations
import asyncio
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

IDENTITY_PATH = Path('/usr/local/lib/happynewmah-device-agent/broker.py')
PLATFORM_SOCKET = Path('/opt/HappyNewMah/.lion-home/.config/happynewmah/network-routing.sock')
KEY = Path('/etc/happynewmah-network/bridge.key')
MAX_HEADER = 8192
CHUNK = 32768
MAX_OWNER = 12
MAX_GLOBAL = 96
LOCK = Path('/run/happynewmah-network/broker.lock')


def load_identity(path=IDENTITY_PATH):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('Unsafe trusted identity module')
    spec = importlib.util.spec_from_file_location('hnm_network_identity', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def signature(key, stamp, raw):
    message = b'hnm-network-v1\n' + stamp.encode() + b'\n' + hashlib.sha256(raw).hexdigest().encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'host', 'port'} or type(value['port']) is not int
            or value['port'] not in (80, 443) or not isinstance(value['host'], str)
            or not 1 <= len(value['host']) <= 253 or not re.fullmatch(r'[A-Za-z0-9.:-]+', value['host'])):
        raise ValueError('Invalid target')
    return value


def make_broker(identity):
    class Broker(identity.Broker):
        def __init__(self, **kwargs):
            super().__init__(None, **kwargs)
            self.proxy_ensured = {}

        async def ensure_proxy(self, value):
            now = time.monotonic()
            if now - self.proxy_ensured.get(value.owner, 0) < 30:
                return
            self.proxy_ensured[value.owner] = now
            await asyncio.to_thread(identity.docker,
                ['exec', '--detach', '--user', '10000:10000', value.container_id,
                 '/usr/local/bin/python', '-I', '-B', '/etc/codex/bin/hnm-network-proxy'], 5)

        async def add(self, value):
            identity.safe_directory(self.client_root)
            folder = self.client_root / value.owner
            identity.safe_directory(folder)
            identity.safe_directory(folder / 'client')
            path = folder / 'client/network.sock'
            try:
                old = path.lstat()
                if not stat.S_ISSOCK(old.st_mode) or old.st_uid != 0:
                    raise ValueError('Unsafe existing network socket')
                path.unlink()
            except FileNotFoundError:
                pass
            listener = identity.Listener(value, path)
            listener.server = await asyncio.start_unix_server(lambda r, w: self.handle(listener, r, w),
                path=str(path), limit=MAX_HEADER + 1, backlog=16)
            os.chown(path, 0, identity.TENANT_UID)
            os.chmod(path, 0o660)
            listener.inode = path.stat().st_ino
            self.listeners[value.owner] = listener
            await self.ensure_proxy(value)

        async def reconcile(self):
            await super().reconcile()
            for listener in list(self.listeners.values()):
                try:
                    await self.ensure_proxy(listener.identity)
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass

        async def guard(self, listener, peer):
            while True:
                await asyncio.sleep(2)
                if not self.current(listener) or not identity.same_peer(peer, listener.identity):
                    raise ValueError('Revoked tenant identity')

        async def handle(self, listener, reader, writer):
            task = asyncio.current_task()
            remote = None
            tracked = False
            acknowledged = False
            try:
                async with asyncio.timeout(3600):
                    if not self.current(listener):
                        raise ValueError('Revoked tenant identity')
                    if self.active >= MAX_GLOBAL or len(listener.tasks) >= MAX_OWNER:
                        writer.write(b'{"ok":false,"status":429}\n')
                        await writer.drain()
                        return
                    pid, peer_uid = identity.peer_credentials(writer)
                    if peer_uid != identity.TENANT_UID:
                        raise PermissionError('Wrong peer UID')
                    listener.tasks.add(task)
                    self.active += 1
                    tracked = True
                    raw = await asyncio.wait_for(reader.readline(), 10)
                    if len(raw) > MAX_HEADER or not raw.endswith(b'\n'):
                        raise ValueError('Invalid handshake')
                    value = validate(identity.json_object(raw))
                    try:
                        peer = await asyncio.to_thread(identity.authenticate_peer, pid, peer_uid, listener.identity, self.client_root)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        raise PermissionError('Invalid kernel peer') from None
                    if not self.current(listener) or not identity.same_peer(peer, listener.identity):
                        raise PermissionError('Revoked tenant identity')
                    initial = identity.platform_socket(PLATFORM_SOCKET, identity.PLATFORM_UID)
                    remote_reader, remote = await asyncio.wait_for(asyncio.open_unix_connection(str(PLATFORM_SOCKET), limit=MAX_HEADER + 1), 10)
                    _, remote_uid = identity.peer_credentials(remote)
                    if remote_uid != identity.PLATFORM_UID or initial != identity.platform_socket(PLATFORM_SOCKET, identity.PLATFORM_UID):
                        raise PermissionError('Invalid platform identity')
                    key = identity.secure_read(KEY, 128).strip()
                    if not re.fullmatch(b'[a-f0-9]{64}', key):
                        raise ValueError('Invalid private key')
                    request = {'owner': listener.identity.owner, 'instance': listener.identity.instance,
                               'containerId': listener.identity.container_id, **value}
                    raw_request = json.dumps(request, separators=(',', ':'), sort_keys=True).encode()
                    stamp = str(time.time_ns())
                    envelope = {'timestamp': stamp, 'signature': signature(key, stamp, raw_request), 'request': request}
                    remote.write(json.dumps(envelope, separators=(',', ':')).encode() + b'\n')
                    await remote.drain()
                    answer = await asyncio.wait_for(remote_reader.readline(), 25)
                    if len(answer) > MAX_HEADER or not answer.endswith(b'\n'):
                        raise ValueError('Invalid platform response')
                    response = identity.json_object(answer)
                    if response.get('ok') is not True:
                        writer.write(answer)
                        await writer.drain()
                        return
                    if not self.current(listener) or not identity.same_peer(peer, listener.identity):
                        raise PermissionError('Revoked tenant identity')
                    writer.write(b'{"ok":true}\n')
                    await writer.drain()
                    acknowledged = True
                    async def copy(source, target):
                        while True:
                            data = await asyncio.wait_for(source.read(CHUNK), 120)
                            if not data:
                                if target.can_write_eof():
                                    target.write_eof()
                                    await target.drain()
                                return
                            target.write(data)
                            await asyncio.wait_for(target.drain(), 120)
                    children = [asyncio.create_task(copy(reader, remote)), asyncio.create_task(copy(remote_reader, writer)),
                                asyncio.create_task(self.guard(listener, peer))]
                    try:
                        pumps = set(children[:2])
                        while pumps:
                            done, _ = await asyncio.wait(pumps | {children[2]}, return_when=asyncio.FIRST_COMPLETED)
                            if children[2] in done:
                                children[2].result()
                                raise ConnectionError('Identity watcher stopped')
                            for child in done:
                                child.result()
                                pumps.discard(child)
                    finally:
                        for child in children:
                            child.cancel()
                        await asyncio.gather(*children, return_exceptions=True)
            except PermissionError:
                if not acknowledged:
                    writer.write(b'{"ok":false,"status":403,"error":{"code":"NETWORK_PEER_REJECTED"}}\n')
                    with contextlib.suppress(Exception):
                        await writer.drain()
            except (OSError, ValueError, TypeError, RecursionError, TimeoutError, subprocess.SubprocessError, asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError):
                if not acknowledged:
                    writer.write(b'{"ok":false,"status":503,"error":{"code":"NETWORK_BRIDGE_UNAVAILABLE"}}\n')
                    with contextlib.suppress(Exception):
                        await writer.drain()
            finally:
                if tracked:
                    listener.tasks.discard(task)
                    self.active -= 1
                if remote:
                    remote.close()
                    with contextlib.suppress(Exception):
                        await remote.wait_closed()
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
    return Broker


def main():
    import fcntl
    LOCK.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('Network broker is already running')
    identity = load_identity()
    asyncio.run(make_broker(identity)().run())


if __name__ == '__main__':
    main()
