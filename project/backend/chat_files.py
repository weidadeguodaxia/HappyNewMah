"""Authenticated, bounded container reads. Active documents are downloads only."""
import base64
from html import escape
from pathlib import PurePosixPath
import re
from urllib.parse import quote, urlencode

from fastapi.responses import StreamingResponse
from .domain import fail

CHUNK = 131072
INLINE = {'.wav': 'audio/wav', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.ogg': 'audio/ogg',
          '.flac': 'audio/flac', '.aac': 'audio/aac', '.mp4': 'video/mp4', '.webm': 'video/webm',
          '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
          '.gif': 'image/gif', '.txt': 'text/plain', '.md': 'text/plain', '.log': 'text/plain'}


async def response(request, sid, call):
    path = request.query_params.get('path', '')
    if (not 1 <= len(path) <= 4096 or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        fail(400, 'CHAT_INVALID_REQUEST', '文件路径无效')
    payload = {'action': 'file', 'sessionId': sid, 'path': path, 'start': 0, 'length': 0, 'revision': ''}
    meta = await call(payload)
    headers = {'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'}
    if meta['kind'] == 'directory':
        links = []
        for entry in meta['entries']:
            child = str(PurePosixPath(meta['path']) / entry['name'])
            href = request.url.path + '?' + urlencode({'path': child})
            label = entry['name'] + ('/' if entry['directory'] else '')
            links.append(f'<li><a href="{escape(href, quote=True)}">{escape(label)}</a></li>')
        content = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                   '<meta name="viewport" content="width=device-width,initial-scale=1">'
                   '<title>会话文件</title><h1>会话文件</h1><p>' + escape(meta['path']) + '</p><ul>' +
                   ''.join(links) + '</ul><p>临时文件可能随容器清理而消失。HTML 等文档以下载方式打开。</p></html>').encode()
        headers['Content-Length'] = str(len(content))
        return StreamingResponse(iter([] if request.method == 'HEAD' else [content]), media_type='text/html', headers=headers)

    size = meta['size']
    start, end, status = 0, size - 1, 200
    headers['Accept-Ranges'] = 'bytes'
    # No stable public cache validator is exposed. With If-Range, send the full representation.
    range_header = request.headers.get('range') if request.method != 'HEAD' and not request.headers.get('if-range') else None
    if range_header:
        match = re.fullmatch(r'bytes=([0-9]{0,16})-([0-9]{0,16})', range_header)
        valid = bool(match and any(match.groups()) and size)
        if valid:
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
                valid = start <= end and start < size
            else:
                suffix = int(last)
                valid = suffix > 0
                start = max(0, size - suffix)
        if not valid:
            return StreamingResponse(iter([]), status_code=416, headers={**headers, 'Content-Range': f'bytes */{size}', 'Content-Length': '0'})
        status = 206
        headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    length = max(0, end - start + 1)
    name = PurePosixPath(meta['path']).name
    media_type = INLINE.get(PurePosixPath(name).suffix.lower(), 'application/octet-stream')
    disposition = 'inline' if media_type != 'application/octet-stream' else 'attachment'
    headers.update({'Content-Length': str(length),
                    'Content-Disposition': disposition + "; filename*=UTF-8''" + quote(name, safe='')})

    async def chunk(position):
        count = min(CHUNK, end - position + 1)
        result = await call({**payload, 'start': position, 'length': count, 'revision': meta['revision']})
        content = base64.b64decode(result['data'], validate=True)
        if len(content) != count or result['revision'] != meta['revision']:
            fail(409, 'CHAT_FILE_CHANGED', '文件已变化，请重新打开')
        return content

    # Check the first read before committing HTTP headers, including changed/missing files.
    first = await chunk(start) if length and request.method != 'HEAD' else b''

    async def content():
        if request.method == 'HEAD' or not length:
            return
        yield first
        position = start + len(first)
        while position <= end:
            if await request.is_disconnected():
                return
            value = await chunk(position)
            yield value
            position += len(value)

    return StreamingResponse(content(), status_code=status, media_type=media_type, headers=headers)
