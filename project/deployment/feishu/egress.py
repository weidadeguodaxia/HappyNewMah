"""Per-user Feishu HTTPS CONNECT gateway, no arbitrary network access.

The runtime remains in network=none and reaches this socket through its own
read-only bind mount. The TLS handshake and certificate checks stay in the
Hermes process; the proxy never receives Feishu credentials in plaintext.
"""
import asyncio
import ipaddress
import os
from pathlib import Path
import re
import socket
import stat

USERS = Path('/run/happynewmah-model-proxy/users')
USER_ID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\Z')
HOSTS = frozenset({'open.feishu.cn', 'msg-frontier.feishu.cn'})
AUTHORIZED = Path('/var/lib/happynewmah-feishu/users')
MAX_HEADER = 8192
MAX_CONNECTIONS = 64


def allowed_host(value):
    return value in HOSTS if isinstance(value, str) else False


def public_address(value):
    ip = ipaddress.ip_address(value)
    return ip.is_global and not (ip.is_reserved or ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local)


def tls_server_name(record):
    """Read the unencrypted ClientHello SNI; fail closed on unusual framing."""
    if len(record) < 9 or record[0] != 22 or record[5] != 1:
        raise ValueError('TLS client hello required')
    length = int.from_bytes(record[6:9], 'big')
    if length + 9 > len(record):
        raise ValueError('fragmented hello')
    hello = memoryview(record)[9:9 + length]
    i = 34
    i += 1 + hello[i]
    i += 2 + int.from_bytes(hello[i:i+2], 'big')
    i += 1 + hello[i]
    end = i + 2 + int.from_bytes(hello[i:i+2], 'big')
    i += 2
    if end > len(hello):
        raise ValueError('invalid extensions')
    while i + 4 <= end:
        kind = int.from_bytes(hello[i:i+2], 'big')
        size = int.from_bytes(hello[i+2:i+4], 'big')
        i += 4
        if i + size > end:
            raise ValueError('invalid extension')
        if kind == 0:
            data = hello[i:i+size]
            if len(data) < 5 or data[2] != 0:
                raise ValueError('invalid SNI')
            n = int.from_bytes(data[3:5], 'big')
            if n + 5 > len(data):
                raise ValueError('invalid SNI')
            return bytes(data[5:5+n]).decode('ascii')
        i += size
    raise ValueError('missing SNI')


async def relay(source, target):
    try:
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
    finally:
        target.close()


class Egress:
    def __init__(self):
        self.semaphore = asyncio.Semaphore(MAX_CONNECTIONS)
        self.servers = {}
        self.user_connections = {}
        self.writers = {}

    async def handle(self, uid, reader, writer):
        if not self.authorized(uid) or self.semaphore.locked() or self.user_connections.get(uid, 0) >= 16:
            writer.close()
            return
        async with self.semaphore:
            self.user_connections[uid] = self.user_connections.get(uid, 0) + 1
            self.writers.setdefault(uid, set()).add(writer)
            remote = None
            try:
                raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 10)
                if len(raw) > MAX_HEADER:
                    raise ValueError('header')
                lines = raw.decode('ascii').split('\r\n')
                method, target, version = lines[0].split(' ')
                host, port = target.rsplit(':', 1)
                if method != 'CONNECT' or version not in ('HTTP/1.0', 'HTTP/1.1') or port != '443' or not allowed_host(host):
                    raise ValueError('destination')
                # Resolve once, reject the entire answer if any result is private,
                # then connect to the selected numeric IP to prevent rebinding.
                infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), 5)
                addresses = list(dict.fromkeys(item[4][0] for item in infos))
                if not addresses or not all(public_address(ip) for ip in addresses):
                    raise ValueError('address')
                for address in addresses:
                    try:
                        remote_reader, remote = await asyncio.wait_for(asyncio.open_connection(address, 443), 8)
                        break
                    except (OSError, TimeoutError):
                        continue
                if remote is None:
                    raise OSError('unavailable')
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await writer.drain()
                header = await asyncio.wait_for(reader.readexactly(5), 10)
                length = int.from_bytes(header[3:5], 'big')
                if header[0] != 22 or length > 18432:
                    raise ValueError('invalid TLS record')
                hello = header + await asyncio.wait_for(reader.readexactly(length), 10)
                if tls_server_name(hello) != host:
                    raise ValueError('TLS name mismatch')
                remote.write(hello)
                await remote.drain()
                tasks = [asyncio.create_task(relay(reader, remote)), asyncio.create_task(relay(remote_reader, writer))]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            except (ValueError, OSError, TimeoutError, UnicodeError, IndexError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                if remote is None:
                    writer.write(b'HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n')
                    try:
                        await writer.drain()
                    except OSError:
                        pass
            finally:
                self.user_connections[uid] -= 1
                self.writers[uid].discard(writer)
                writer.close()
                if remote:
                    remote.close()

    @staticmethod
    def authorized(uid):
        try:
            directory = AUTHORIZED.lstat()
            entry = (AUTHORIZED / uid).lstat()
            return (stat.S_ISDIR(directory.st_mode) and directory.st_uid == 0 and not directory.st_mode & 0o077
                    and stat.S_ISREG(entry.st_mode) and entry.st_uid == 0 and not entry.st_mode & 0o077)
        except OSError:
            return False

    async def refresh(self):
        for folder in USERS.iterdir():
            if not USER_ID.fullmatch(folder.name) or folder.name in self.servers or not self.authorized(folder.name):
                continue
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 10000 or info.st_mode & 0o007:
                continue
            path = folder / 'feishu.sock'
            try:
                if os.path.lexists(path):
                    existing = path.lstat()
                    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != 0:
                        continue
                    path.unlink()
                server = await asyncio.start_unix_server(lambda reader, writer, uid=folder.name: self.handle(uid, reader, writer), path=str(path), limit=MAX_HEADER + 1)
                os.chown(path, 0, 10000)
                os.chmod(path, 0o660)
                self.servers[folder.name] = (server, info.st_ino)
            except OSError:
                continue
        for uid, (server, inode) in list(self.servers.items()):
            try:
                current = (USERS / uid).lstat()
                valid = stat.S_ISDIR(current.st_mode) and current.st_ino == inode and self.authorized(uid)
            except OSError:
                valid = False
            if not valid:
                for writer in list(self.writers.get(uid, ())):
                    writer.close()
                server.close()
                await server.wait_closed()
                del self.servers[uid]
                try:
                    (USERS / uid / 'feishu.sock').unlink(missing_ok=True)
                except OSError:
                    pass

    async def serve(self):
        while True:
            try:
                await self.refresh()
            except OSError:
                pass
            await asyncio.sleep(2)


if __name__ == '__main__':
    asyncio.run(Egress().serve())
