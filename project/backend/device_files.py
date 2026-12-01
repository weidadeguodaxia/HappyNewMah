"""Owner/device scoped, resumable file transfer over the direct HTTPS entry.

The public file API never accepts filesystem paths. Native device credentials and
short-lived Web tickets are independently revalidated; no platform cookie is
sent to the direct origin. All buffering is bounded by one 4 MiB chunk.
"""
from .changes import publish
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time
import urllib.parse
from uuid import uuid4

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .domain import DomainError, audit, fail, fields, uid
from .security import equal_token
from .service import authenticate

CHUNK_SIZE = 4 * 1024 * 1024
READ_SIZE = 64 * 1024
OWNER_READ_SIZE = 1024 * 1024
MAX_FILE_SIZE = 2 * 1024 ** 3
MAX_OWNER_BYTES = 4 * 1024 ** 3
MAX_OWNER_FILES = 64
DISK_RESERVE = 256 * 1024 ** 2
ENDPOINT = 'https://c.device.hnm.151051.xyz:23989'
ALLOWED_ORIGINS = frozenset(('https://hnm.151051.xyz', 'http://10.88.2.8:4174'))
SHA256 = re.compile(r'[a-f0-9]{64}\Z')
UUID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\Z')


def now():
    return datetime.now(timezone.utc)


def transfer_view(row):
    return {'id': str(row['id']), 'deviceId': str(row['device_id']), 'direction': row['direction'],
            'name': row['name'], 'size': row['size'], 'sha256': row['sha256'],
            'offset': row['confirmed_offset'], 'status': row['status'],
            'expiresAt': row['expires_at']}


def body_metadata(body, *, allow_id):
    fields(body, ['id', 'name', 'size', 'sha256'] if allow_id else ['name', 'size', 'sha256'])
    name = body.get('name')
    try:
        encoded_length = len(name.encode('utf-8')) if isinstance(name, str) else 0
    except UnicodeError:
        fail(400, 'FILE_NAME_INVALID', '文件名称须为有效的 UTF-8 文本')
    if (not isinstance(name, str) or not name or name != name.strip()
            or encoded_length > 240 or name in ('.', '..')
            or re.search(r'[\x00-\x1f\x7f/\\:]', name)):
        fail(400, 'FILE_NAME_INVALID', '文件名称须为不含路径的普通文件名')
    size, digest = body.get('size'), body.get('sha256')
    if type(size) is not int or not 0 <= size <= MAX_FILE_SIZE:
        fail(400, 'FILE_SIZE_INVALID', '单个文件不能超过 2 GiB')
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        fail(400, 'FILE_HASH_INVALID', '须提供完整文件的 SHA-256')
    identity = body.get('id') if allow_id else None
    if identity is not None and (not isinstance(identity, str) or not UUID.fullmatch(identity)):
        fail(400, 'INVALID_ID', '文件标识无效')
    return identity or str(uuid4()), name, size, digest


def range_bounds(value, size):
    if not value:
        return 0, size, False
    match = re.fullmatch(r'bytes=([0-9]{0,20})-([0-9]{0,20})', value)
    if not match or not any(match.groups()) or size == 0:
        fail(416, 'FILE_RANGE_INVALID', '不支持此下载范围')
    first, last = match.groups()
    if first:
        start, end = int(first), int(last) + 1 if last else size
        if start >= size or end <= start:
            fail(416, 'FILE_RANGE_INVALID', '下载范围超出文件')
        return start, min(end, size), True
    suffix = int(last)
    if suffix == 0:
        fail(416, 'FILE_RANGE_INVALID', '下载范围无效')
    return max(0, size - suffix), size, True


class FileService:
    def __init__(self, db, root=None, *, devices=None):
        self.db = db
        self.devices = devices
        self.root = Path(root or os.getenv('HM_DEVICE_FILES_ROOT', '/opt/HappyNewMah-device-files'))
        self.cleanup_task = None
        self.active = asyncio.Semaphore(8)

    def start(self):
        if self.cleanup_task is None:
            self.cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def close(self):
        if self.cleanup_task:
            self.cleanup_task.cancel()
            try:
                await self.cleanup_task
            except asyncio.CancelledError:
                pass
            self.cleanup_task = None

    def root_fd(self):
        try:
            # Deployment prepares this private persistent directory. Requests
            # must not silently create a folder on an ephemeral root disk.
            if self.root.absolute() != self.root.resolve():
                raise ValueError()
            descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                os.close(descriptor)
                raise ValueError()
            return descriptor
        except (OSError, ValueError):
            fail(503, 'FILE_STORAGE_UNAVAILABLE', '文件暂存目录尚未准备好')

    @contextmanager
    def locked(self, identity):
        if not UUID.fullmatch(str(identity)):
            fail(400, 'INVALID_ID', '文件标识无效')
        root = self.root_fd()
        descriptor = None
        try:
            descriptor = os.open(str(identity) + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=root)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                fail(503, 'FILE_STORAGE_UNAVAILABLE', '文件暂存状态无效')
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail(409, 'FILE_BUSY', '文件正在传输，请稍后重试')
            yield root
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(root)

    def file_fd(self, root, identity, *, create=False, write=False):
        flags = (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        try:
            descriptor = os.open(str(identity) + '.data', flags, 0o600, dir_fd=root)
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                os.close(descriptor)
                raise ValueError()
            return descriptor
        except FileNotFoundError:
            fail(409, 'FILE_DATA_MISSING', '文件数据不存在，请重新发起传输')
        except (OSError, ValueError):
            fail(503, 'FILE_STORAGE_UNAVAILABLE', '文件数据状态无效')

    async def live_device(self, device_id, owner_id, client=None, *, native_grant=None):
        row = await (client or self.db).one('''SELECT d.id,d.owner_id,d.platform,d.client_version,d.permission_protocol_seen,
            d.permission_policy,d.permission_configured,u.status,g.permissions
            FROM devices d JOIN users u ON u.id=d.owner_id JOIN user_groups g ON g.id=u.group_id
            WHERE d.id=$1 AND d.owner_id=$2 AND d.revoked_at IS NULL'''
            + (' FOR SHARE OF d' if client and native_grant is not None else ''), [device_id, owner_id])
        if not row or row['status'] != 'active' or not row['permissions'].get('startProfile'):
            fail(403, 'FILE_ACCESS_REVOKED', '设备或账户授权已撤销')
        if native_grant is not None:
            live = self.require_native_io(row)
            revision, generation = native_grant
            if revision != row['permission_policy']['revision'] or live is not generation:
                fail(409, 'DEVICE_PERMISSIONS_CHANGED', '传输期间权限策略已变更，请重新开始')
        return row

    def require_native_io(self, row):
        # Browser tickets and assistant reads only access already staged platform
        # data. A device bearer cannot use that surface as an alternate transfer.
        from .device_permissions import require_action, requires_handshake, protected
        live = self.devices and self.devices.connections.get(str(row['id']))
        if live and live.permissions_capable:
            if time.monotonic() - live.last_seen >= 65:
                fail(409, 'DEVICE_PERMISSIONS_PENDING', '请等待客户端重新连接并确认策略')
            require_action(live, row, 'files.upload', {})
            if not live.enabled:
                fail(403, 'DEVICE_DISABLED', '请先在电脑客户端打开允许操作开关')
            return live  # Pin a native request to this acknowledged socket, not just the revision.
        elif requires_handshake(row, live):
            fail(409, 'DEVICE_PERMISSIONS_PENDING', '设备文件传输需要本次连接确认权限策略')
        elif row['permission_configured'] and protected(row['permission_policy']):
            fail(403, 'DEVICE_PERMISSION_DENIED', '当前电脑权限不允许客户端传输文件')

    async def native(self, request, *, ticket_override=None):
        authorization = request.headers.get('authorization', '')
        value = ticket_override
        if value is None and authorization.startswith('Bearer file_'):
            value = authorization[7:]
        if value is not None:
            if not isinstance(value, str) or not re.fullmatch(r'file_[A-Za-z0-9_-]{43}', value):
                fail(401, 'FILE_TICKET_INVALID', '文件票据无效或已过期')
            row = await self.db.one('''SELECT t.operation,t.transfer_id,f.owner_id,f.device_id
                FROM device_file_tickets t JOIN device_file_transfers f ON f.id=t.transfer_id
                WHERE t.token_hash=$1 AND t.expires_at>now()''', [hashlib.sha256(value.encode()).hexdigest()])
            if not row:
                fail(401, 'FILE_TICKET_INVALID', '文件票据无效或已过期')
            await self.live_device(row['device_id'], row['owner_id'])
            return {**row, 'role': 'ticket'}
        from .devices import authenticate_device
        row = await authenticate_device(self.db, request)
        live = self.require_native_io(row)
        return {'owner_id': row['owner_id'], 'device_id': row['id'], 'role': 'device',
                'native_grant': (row['permission_policy']['revision'], live)}

    async def web(self, request, device_id, *, origin, mutation=False):
        if mutation and request.headers.get('origin') != origin:
            fail(403, 'ORIGIN_INVALID', '请求来源无效')
        async with self.db.transaction() as client:
            actor = await authenticate(client, request)
            if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            await self.live_device(uid(device_id), actor['id'], client)
        return {'owner_id': actor['id'], 'device_id': uid(device_id), 'role': 'web'}

    async def row(self, principal, identity, operation=None, *, client=None, expired_ok=False):
        identity = uid(identity)
        if principal['role'] == 'ticket':
            if str(principal['transfer_id']) != identity or (operation and principal['operation'] != operation):
                fail(404, 'FILE_NOT_FOUND', '未找到文件')
        row = await (client or self.db).one('''SELECT * FROM device_file_transfers
            WHERE id=$1 AND owner_id=$2 AND device_id=$3''',
            [identity, principal['owner_id'], principal['device_id']])
        if not row:
            fail(404, 'FILE_NOT_FOUND', '未找到文件')
        if not expired_ok and (row['expires_at'] <= now() or row['status'] == 'expired'):
            fail(410, 'FILE_EXPIRED', '文件暂存已过期')
        return row

    async def create(self, principal, body):
        if principal['role'] not in ('device', 'web'):
            fail(403, 'FILE_TICKET_SCOPE', '文件票据不能创建传输')
        identity, name, size, digest = body_metadata(body, allow_id=principal['role'] == 'device')
        direction = 'from_device' if principal['role'] == 'device' else 'to_device'
        root = self.root_fd()
        os.close(root)
        async with self.db.transaction() as client:
            await client.query('SELECT pg_advisory_xact_lock(hashtext($1))', ['device-files:' + str(principal['owner_id'])])
            await self.live_device(principal['device_id'], principal['owner_id'], client, native_grant=principal.get('native_grant'))
            existing = await client.one('SELECT * FROM device_file_transfers WHERE id=$1', [identity])
            if existing:
                if (str(existing['owner_id']) != str(principal['owner_id'])
                        or str(existing['device_id']) != str(principal['device_id'])):
                    fail(404, 'FILE_NOT_FOUND', '未找到文件')
                if any(existing[k] != v for k, v in {'direction': direction, 'name': name, 'size': size, 'sha256': digest}.items()):
                    fail(409, 'FILE_METADATA_CONFLICT', '此文件编号已用于不同内容')
                if existing['expires_at'] <= now() or existing['status'] == 'expired':
                    fail(410, 'FILE_EXPIRED', '文件暂存已过期')
                return existing
            quota = await client.one('''SELECT count(*) AS count,coalesce(sum(size),0) AS bytes
                FROM device_file_transfers WHERE owner_id=$1 AND status<>'expired' ''', [principal['owner_id']])
            if int(quota['count']) >= MAX_OWNER_FILES or int(quota['bytes']) + size > MAX_OWNER_BYTES:
                fail(409, 'FILE_QUOTA_EXCEEDED', '暂存文件已达到数量或 4 GiB 容量上限')
            if shutil.disk_usage(self.root).free < size + DISK_RESERVE:
                fail(507, 'FILE_DISK_FULL', '文件暂存空间不足')
            row = await client.one('''INSERT INTO device_file_transfers
                (id,owner_id,device_id,direction,name,size,sha256) VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING *''',
                [identity, principal['owner_id'], principal['device_id'], direction, name, size, digest])
            await audit(client, principal['owner_id'], 'device.file.create', identity,
                        {'deviceId': str(principal['device_id']), 'direction': direction, 'size': size})
        publish(self.db, {'files'}, row['owner_id'])
        return row

    def uploader(self, principal, row):
        expected = 'from_device' if principal['role'] == 'device' else 'to_device'
        if row['direction'] != expected:
            fail(403, 'FILE_DIRECTION_INVALID', '不允许从此入口写入文件')

    async def chunk(self, principal, identity, offset, request):
        identity = uid(identity)
        await self.row(principal, identity, 'upload')
        async with self.active:
            return await self._chunk(principal, identity, offset, request)

    async def _chunk(self, principal, identity, offset, request):
        if type(offset) is not int or offset < 0 or offset > MAX_FILE_SIZE:
            fail(400, 'FILE_OFFSET_INVALID', '文件偏移无效')
        if request.headers.get('content-type', '').split(';', 1)[0].lower() != 'application/octet-stream':
            fail(415, 'FILE_BINARY_REQUIRED', '文件块须使用二进制请求')
        length = request.headers.get('content-length')
        if length is not None and (not length.isdigit() or not 1 <= int(length) <= CHUNK_SIZE):
            fail(413, 'FILE_CHUNK_TOO_LARGE', '每个文件块须为 1 字节至 4 MiB')
        # At most 4 MiB, regardless of whether Content-Length was supplied.
        payload = bytearray()
        async for part in request.stream():
            if len(payload) + len(part) > CHUNK_SIZE:
                fail(413, 'FILE_CHUNK_TOO_LARGE', '每个文件块不能超过 4 MiB')
            payload.extend(part)
        if not payload or (length is not None and len(payload) != int(length)):
            fail(400, 'FILE_CHUNK_INVALID', '文件块长度无效')
        digest = hashlib.sha256(payload).hexdigest()
        with self.locked(uid(identity)) as root:
            async with self.db.transaction() as client:
                await self.live_device(principal['device_id'], principal['owner_id'], client, native_grant=principal.get('native_grant'))
                row = await self.row(principal, identity, 'upload', client=client)
                self.uploader(principal, row)
                if row['status'] != 'uploading':
                    fail(409, 'FILE_NOT_UPLOADING', '文件不处于上传状态')
                if offset < row['confirmed_offset']:
                    previous = await client.one('''SELECT size,sha256 FROM device_file_chunks
                        WHERE transfer_id=$1 AND chunk_offset=$2''', [identity, offset])
                    if not previous or previous['size'] != len(payload) or previous['sha256'] != digest:
                        fail(409, 'FILE_CHUNK_CONFLICT', '重复文件块与已接收内容不同')
                    return row, True
                if offset != row['confirmed_offset'] or offset + len(payload) > row['size']:
                    fail(409, 'FILE_OFFSET_CONFLICT', '文件偏移与服务端不同，请查询已确认进度')
                if shutil.disk_usage(self.root).free < len(payload) + DISK_RESERVE:
                    fail(507, 'FILE_DISK_FULL', '文件暂存空间不足')
                try:
                    descriptor = self.file_fd(root, identity, write=True)
                except DomainError as error:
                    if error.code != 'FILE_DATA_MISSING' or offset != 0:
                        raise
                    descriptor = self.file_fd(root, identity, create=True, write=True)
                try:
                    # A crash after fsync but before DB commit can leave a tail;
                    # discard only bytes beyond the last confirmed offset.
                    if os.fstat(descriptor).st_size < offset:
                        fail(409, 'FILE_DATA_MISSING', '已确认的文件数据不完整')
                    await asyncio.to_thread(os.ftruncate, descriptor, offset)
                    os.lseek(descriptor, offset, os.SEEK_SET)
                    remaining = memoryview(payload)
                    while remaining:
                        written = await asyncio.to_thread(os.write, descriptor, remaining)
                        if written <= 0:
                            raise OSError('Short file write')
                        remaining = remaining[written:]
                    await asyncio.to_thread(os.fsync, descriptor)
                finally:
                    os.close(descriptor)
                await client.query('''INSERT INTO device_file_chunks(transfer_id,chunk_offset,size,sha256)
                    VALUES($1,$2,$3,$4)''', [identity, offset, len(payload), digest])
                await self.live_device(principal['device_id'], principal['owner_id'], client, native_grant=principal.get('native_grant'))
                row = await client.one('''UPDATE device_file_transfers SET confirmed_offset=$2,updated_at=now()
                    WHERE id=$1 RETURNING *''', [identity, offset + len(payload)])
            publish(self.db, {'files'}, row['owner_id'])
            return row, False

    async def complete(self, principal, identity):
        identity = uid(identity)
        await self.row(principal, identity, 'upload')
        async with self.active:
            with self.locked(uid(identity)) as root:
                row = await self.row(principal, identity, 'upload')
                self.uploader(principal, row)
                await self.live_device(principal['device_id'], principal['owner_id'], native_grant=principal.get('native_grant'))
                if row['status'] == 'complete':
                    return row
                if row['status'] != 'uploading' or row['confirmed_offset'] != row['size']:
                    fail(409, 'FILE_INCOMPLETE', '文件尚未完整上传')
                if row['size'] == 0:
                    try:
                        descriptor = self.file_fd(root, identity, create=True, write=True)
                    except DomainError:
                        descriptor = self.file_fd(root, identity)
                else:
                    descriptor = self.file_fd(root, identity)
                try:
                    def file_hash():
                        digest = hashlib.sha256()
                        count = 0
                        while True:
                            block = os.read(descriptor, READ_SIZE)
                            if not block:
                                return count, digest.hexdigest()
                            count += len(block)
                            if count > row['size']:
                                return count, ''
                            digest.update(block)
                    count, digest = await asyncio.to_thread(file_hash)
                finally:
                    os.close(descriptor)
                async with self.db.transaction() as client:
                    await self.live_device(principal['device_id'], principal['owner_id'], client, native_grant=principal.get('native_grant'))
                    row = await self.row(principal, identity, 'upload', client=client)
                    if count != row['size'] or digest != row['sha256']:
                        await client.query("UPDATE device_file_transfers SET status='failed',updated_at=now() WHERE id=$1", [identity])
                        # Commit failed state before returning an error below.
                        mismatch = True
                    else:
                        row = await client.one('''UPDATE device_file_transfers SET status='complete',completed_at=now(),updated_at=now()
                            WHERE id=$1 RETURNING *''', [identity])
                        await audit(client, principal['owner_id'], 'device.file.complete', identity, {'size': row['size']})
                        mismatch = False
                publish(self.db, {'files'}, row['owner_id'])
                if mismatch:
                    fail(409, 'FILE_HASH_MISMATCH', '文件大小或 SHA-256 校验不一致，请重新传输')
                return row

    async def ticket(self, principal, identity, operation):
        row = await self.row(principal, identity)
        if operation not in ('upload', 'download'):
            fail(400, 'FILE_TICKET_SCOPE', '文件票据用途无效')
        if operation == 'upload' and (row['direction'] != 'to_device' or row['status'] != 'uploading'):
            fail(409, 'FILE_NOT_UPLOADING', '文件不处于可上传状态')
        if operation == 'download' and row['status'] != 'complete':
            fail(409, 'FILE_INCOMPLETE', '文件尚未完成校验')
        value = 'file_' + secrets.token_urlsafe(32)
        seconds = 900 if operation == 'upload' else 60
        async with self.db.transaction() as client:
            await self.live_device(principal['device_id'], principal['owner_id'], client, native_grant=principal.get('native_grant'))
            await client.query('DELETE FROM device_file_tickets WHERE expires_at<=now()')
            await client.query('''INSERT INTO device_file_tickets(token_hash,transfer_id,operation,expires_at)
                VALUES($1,$2,$3,now()+make_interval(secs=>$4))''',
                [hashlib.sha256(value.encode()).hexdigest(), identity, operation, seconds])
        return {'ticket': value, 'expiresIn': seconds, 'expiresAt': now() + timedelta(seconds=seconds), 'baseUrl': ENDPOINT + '/files/' + str(row['id']),
                'downloadUrl': ENDPOINT + '/files/' + str(row['id']) + '/download',
                'transfer': transfer_view(row), 'chunkSize': CHUNK_SIZE}

    async def download(self, principal, identity, request, *, head=False):
        row = await self.row(principal, identity, 'download')
        if row['status'] != 'complete':
            fail(409, 'FILE_INCOMPLETE', '文件尚未完成校验')
        try:
            start, end, partial = range_bounds(request.headers.get('range'), row['size'])
        except DomainError as error:
            return JSONResponse({'error': {'code': error.code, 'message': error.message}}, status_code=416,
                                headers={'Content-Range': 'bytes */' + str(row['size'])})
        root = self.root_fd()
        try:
            descriptor = self.file_fd(root, identity)
        finally:
            os.close(root)
        if os.fstat(descriptor).st_size != row['size']:
            os.close(descriptor)
            fail(409, 'FILE_DATA_MISSING', '文件数据不完整')
        headers = {'Content-Length': str(end-start), 'Accept-Ranges': 'bytes', 'ETag': '"' + row['sha256'] + '"',
                   'Content-Disposition': "attachment; filename=download; filename*=UTF-8''" + urllib.parse.quote(row['name'], safe=''),
                   'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if partial:
            headers['Content-Range'] = f'bytes {start}-{end-1}/{row["size"]}'
        if head:
            os.close(descriptor)
            return Response(status_code=206 if partial else 200, headers=headers, media_type='application/octet-stream')
        async def content():
            remaining, checked = end-start, 0
            try:
                os.lseek(descriptor, start, os.SEEK_SET)
                while remaining:
                    block = await asyncio.to_thread(os.read, descriptor, min(READ_SIZE, remaining))
                    if not block:
                        break
                    if principal['role'] == 'device' or checked >= CHUNK_SIZE:
                        # Recheck each native response block before releasing it.
                        # A PUT cannot recall bytes already given to the transport.
                        await self.live_device(principal['device_id'], principal['owner_id'],
                                               native_grant=principal.get('native_grant'))
                        checked = 0
                    remaining -= len(block)
                    checked += len(block)
                    yield block
            finally:
                os.close(descriptor)
        return StreamingResponse(content(), status_code=206 if partial else 200,
                                 headers=headers, media_type='application/octet-stream')

    async def owner_metadata(self, owner_id, identity):
        row = await self.db.one('SELECT * FROM device_file_transfers WHERE id=$1 AND owner_id=$2', [uid(identity), uid(owner_id)])
        if not row:
            fail(404, 'FILE_NOT_FOUND', '未找到文件')
        await self.live_device(row['device_id'], owner_id)
        if row['expires_at'] <= now() or row['status'] == 'expired':
            fail(410, 'FILE_EXPIRED', '文件暂存已过期')
        return transfer_view(row)

    async def owner_read(self, owner_id, identity, offset=0, length=READ_SIZE):
        if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= OWNER_READ_SIZE:
            fail(400, 'FILE_RANGE_INVALID', '单次读取不能超过 1 MiB')
        info = await self.owner_metadata(owner_id, identity)
        if info['status'] != 'complete' or offset > info['size']:
            fail(409, 'FILE_INCOMPLETE', '文件尚未完成校验或偏移无效')
        root = self.root_fd()
        try:
            descriptor = self.file_fd(root, uid(identity))
        finally:
            os.close(root)
        try:
            os.lseek(descriptor, offset, os.SEEK_SET)
            result = await asyncio.to_thread(os.read, descriptor, min(length, info['size']-offset))
        finally:
            os.close(descriptor)
        return result

    async def cleanup(self):
        rows = await self.db.query("SELECT id FROM device_file_transfers WHERE expires_at<=now() AND status<>'expired' LIMIT 64")
        count = 0
        for row in rows:
            identity = str(row['id'])
            try:
                with self.locked(identity) as root:
                    async with self.db.transaction() as client:
                        current = await client.one('SELECT * FROM device_file_transfers WHERE id=$1 AND expires_at<=now() FOR UPDATE', [identity])
                        if not current:
                            continue
                        try:
                            os.unlink(identity + '.data', dir_fd=root)
                        except FileNotFoundError:
                            pass
                        await client.query("UPDATE device_file_transfers SET status='expired',updated_at=now() WHERE id=$1", [identity])
                        await client.query('DELETE FROM device_file_chunks WHERE transfer_id=$1', [identity])
                        await client.query('DELETE FROM device_file_tickets WHERE transfer_id=$1', [identity])
                        count += 1
                    publish(self.db, {'files'}, current['owner_id'])
            except DomainError as error:
                if error.code not in ('FILE_BUSY', 'FILE_STORAGE_UNAVAILABLE'):
                    raise
        await self.db.query('DELETE FROM device_file_tickets WHERE expires_at<=now()')
        return count

    async def _cleanup_loop(self):
        while True:
            try:
                await self.cleanup()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Do not log paths, user file names or credentials.
                logging.getLogger('happynewmah').error('Device file cleanup unavailable')
            await asyncio.sleep(300)


async def small_json(request):
    if request.headers.get('content-type', '').split(';', 1)[0].lower() != 'application/json':
        fail(415, 'JSON_REQUIRED', '请使用 JSON 请求')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            fail(413, 'BODY_TOO_LARGE', '请求内容过大')
        data.extend(chunk)
    try:
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, UnicodeError):
        fail(400, 'JSON_INVALID', 'JSON 格式无效')


def response(row, **extra):
    return JSONResponse(jsonable_encoder({'transfer': transfer_view(row), 'chunkSize': CHUNK_SIZE, **extra}))


def register(app, db, *, origin):
    service = FileService(db, devices=app.state.devices)
    app.state.device_files = service

    @app.middleware('http')
    async def file_cors(request, call_next):
        if not (request.url.path == '/files' or request.url.path.startswith('/files/')):
            return await call_next(request)
        supplied = request.headers.get('origin')
        parts = request.url.path.split('/')
        # no-referrer may give native cross-origin attachment forms Origin:null.
        # Only this exact form can proceed to its body-only, read-only ticket
        # authentication; it does not receive permission for cross-origin JS.
        null_download = (supplied == 'null' and request.method == 'POST'
                         and len(parts) == 4 and parts[1] == 'files' and parts[3] == 'download'
                         and UUID.fullmatch(parts[2]) is not None
                         and request.headers.get('content-type', '').split(';', 1)[0].lower()
                         == 'application/x-www-form-urlencoded')
        if supplied and supplied not in ALLOWED_ORIGINS and not null_download:
            return JSONResponse({'error': {'code': 'ORIGIN_INVALID', 'message': '请求来源无效'}}, status_code=403)
        if request.method == 'OPTIONS':
            requested = {part.strip().lower() for part in request.headers.get('access-control-request-headers', '').split(',') if part.strip()}
            if (not supplied or request.headers.get('access-control-request-method') not in ('GET', 'HEAD', 'PUT', 'POST')
                    or requested - {'authorization', 'content-type', 'range'}):
                return Response(status_code=403)
            result = Response(status_code=204)
        else:
            result = await call_next(request)
        if supplied in ALLOWED_ORIGINS:
            result.headers['Access-Control-Allow-Origin'] = supplied
            result.headers['Vary'] = 'Origin'
            result.headers['Access-Control-Allow-Methods'] = 'GET, HEAD, PUT, POST, OPTIONS'
            result.headers['Access-Control-Allow-Headers'] = 'Authorization, Content-Type, Range'
            result.headers['Access-Control-Expose-Headers'] = 'Content-Range, Accept-Ranges, Content-Length, ETag'
            result.headers['Access-Control-Max-Age'] = '300'
        return result

    @app.post('/files')
    async def native_create(request: Request):
        principal = await service.native(request)
        return response(await service.create(principal, await small_json(request)))

    @app.get('/files/{identity}')
    async def native_metadata(identity: str, request: Request):
        principal = await service.native(request)
        return response(await service.row(principal, identity))

    @app.put('/files/{identity}/chunks')
    async def native_chunk(identity: str, request: Request):
        value = request.query_params.get('offset', '')
        if not re.fullmatch(r'[0-9]{1,10}', value):
            fail(400, 'FILE_OFFSET_INVALID', '文件偏移无效')
        principal = await service.native(request)
        row, replayed = await service.chunk(principal, identity, int(value), request)
        return response(row, replayed=replayed)

    @app.post('/files/{identity}/complete')
    async def native_complete(identity: str, request: Request):
        principal = await service.native(request)
        fields(await small_json(request), [])
        return response(await service.complete(principal, identity))

    @app.api_route('/files/{identity}/content', methods=['GET', 'HEAD'])
    async def native_download(identity: str, request: Request):
        principal = await service.native(request)
        return await service.download(principal, identity, request, head=request.method == 'HEAD')

    @app.post('/files/{identity}/download')
    async def browser_download(identity: str, request: Request):
        if request.headers.get('content-type', '').split(';', 1)[0].lower() != 'application/x-www-form-urlencoded':
            fail(415, 'FILE_TICKET_REQUIRED', '请使用文件下载票据')
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 1024:
                fail(413, 'BODY_TOO_LARGE', '请求内容过大')
            payload.extend(chunk)
        try:
            values = urllib.parse.parse_qs(payload.decode(), strict_parsing=True)
            if set(values) != {'ticket'} or len(values['ticket']) != 1:
                raise ValueError()
        except (ValueError, UnicodeError):
            fail(400, 'FILE_TICKET_INVALID', '文件票据无效')
        principal = await service.native(request, ticket_override=values['ticket'][0])
        if principal['role'] != 'ticket' or principal['operation'] != 'download':
            fail(403, 'FILE_TICKET_SCOPE', '仅允许使用只读下载票据')
        return await service.download(principal, identity, request)

    @app.api_route('/api/devices/{device_id}/files', methods=['GET', 'POST'])
    async def web_files(device_id: str, request: Request):
        principal = await service.web(request, device_id, origin=origin, mutation=request.method == 'POST')
        if request.method == 'GET':
            rows = await db.query('''SELECT * FROM device_file_transfers WHERE owner_id=$1 AND device_id=$2
                AND status<>'expired' AND expires_at>now() ORDER BY created_at DESC LIMIT 64''',
                [principal['owner_id'], principal['device_id']])
            return JSONResponse(jsonable_encoder({'transfers': [transfer_view(row) for row in rows], 'chunkSize': CHUNK_SIZE}))
        return response(await service.create(principal, await small_json(request)))

    @app.post('/api/devices/{device_id}/files/{identity}/ticket')
    async def web_ticket(device_id: str, identity: str, request: Request):
        principal = await service.web(request, device_id, origin=origin, mutation=True)
        body = await small_json(request)
        fields(body, ['operation'])
        return JSONResponse(jsonable_encoder(await service.ticket(principal, identity, body.get('operation'))))

    @app.get('/api/devices/{device_id}/files/{identity}')
    async def web_metadata(device_id: str, identity: str, request: Request):
        principal = await service.web(request, device_id, origin=origin)
        return response(await service.row(principal, identity))

    return service
