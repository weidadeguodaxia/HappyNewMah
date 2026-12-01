"""Bounded control messages for managed, user-owned Codex skills."""
import base64
import re
from pathlib import PurePosixPath
from uuid import UUID

MAX_UPLOAD = 64 * 1024 * 1024
MAX_CHUNK = 24576
REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
ID = re.compile(r'[a-f0-9]{20}\Z')
REVISION = re.compile(r'[a-f0-9]{64}\Z')


def repository(value):
    if not isinstance(value, str):
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    if value.startswith('https://github.com/'):
        value = value[len('https://github.com/'):].rstrip('/')
    value = value.removesuffix('.git')
    if not REPO.fullmatch(value) or any(part in ('.', '..') or part.endswith('.') for part in value.split('/')):
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    return value


def path(value, empty=False):
    if not isinstance(value, str) or len(value) > 300 or '\\' in value or '\x00' in value or any(ord(c) < 32 for c in value):
        raise ValueError('EXTENSIONS_INVALID_PATH')
    if (not value or value == '.') and empty:
        return value
    parts = value.split('/')
    if not value or value.startswith('/') or any(p in ('', '.', '..') or ':' in p for p in parts):
        raise ValueError('EXTENSIONS_INVALID_PATH')
    return str(PurePosixPath(value))


def validate(value):
    if not isinstance(value, dict) or not isinstance(value.get('action'), str):
        raise ValueError('EXTENSIONS_INVALID_REQUEST')
    action = value['action']
    required = {'list': (), 'resolve_dependencies': (), 'preview': ('repository',), 'install': ('repository', 'commit', 'paths', 'expectedRevision'),
                'defaults': ('expectedRevision',), 'bootstrap': (), 'toggle': ('id', 'enabled', 'expectedRevision'),
                'uninstall': ('id', 'expectedRevision'), 'readme': ('id',), 'upload': ('uploadId', 'offset', 'data'),
                'upload_preview': ('uploadId',), 'upload_install': ('uploadId', 'paths', 'expectedRevision')}
    optional = {'preview': ('ref', 'path'), 'install': ('archiveSha256',), 'upload': ('final',)}
    if action not in required or set(value) != {'action', *required[action], *(k for k in optional.get(action, ()) if k in value)}:
        raise ValueError('EXTENSIONS_INVALID_REQUEST')
    if 'repository' in value and repository(value['repository']) != value['repository']:
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    if 'ref' in value and (not isinstance(value['ref'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]{0,149}', value['ref']) or '..' in value['ref']):
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    for key in ('commit',):
        if key in value and (not isinstance(value[key], str) or not COMMIT.fullmatch(value[key])):
            raise ValueError('EXTENSIONS_INVALID_SOURCE')
    for key in ('expectedRevision', 'archiveSha256'):
        if key in value and (not isinstance(value[key], str) or not REVISION.fullmatch(value[key])):
            raise ValueError('EXTENSIONS_INVALID_REVISION')
    if 'id' in value and (not isinstance(value['id'], str) or not ID.fullmatch(value['id'])):
        raise ValueError('EXTENSIONS_INVALID_ID')
    if 'enabled' in value and type(value['enabled']) is not bool:
        raise ValueError('EXTENSIONS_INVALID_REQUEST')
    if 'path' in value:
        path(value['path'], empty=True)
    if 'paths' in value:
        if not isinstance(value['paths'], list) or not 1 <= len(value['paths']) <= 24 or len(set(value['paths'])) != len(value['paths']):
            raise ValueError('EXTENSIONS_INVALID_PATH')
        for item in value['paths']:
            path(item, empty=True)
    if 'uploadId' in value and (not isinstance(value['uploadId'], str) or str(UUID(value['uploadId'])) != value['uploadId']):
        raise ValueError('EXTENSIONS_INVALID_UPLOAD')
    if action == 'upload':
        if type(value['offset']) is not int or not 0 <= value['offset'] <= MAX_UPLOAD:
            raise ValueError('EXTENSIONS_INVALID_UPLOAD')
        if not isinstance(value['data'], str) or len(value['data']) > MAX_CHUNK * 4 // 3:
            raise ValueError('EXTENSIONS_INVALID_UPLOAD')
        try:
            raw = base64.b64decode(value['data'], validate=True)
        except Exception:
            raise ValueError('EXTENSIONS_INVALID_UPLOAD') from None
        if not raw or len(raw) > MAX_CHUNK or value['offset'] + len(raw) > MAX_UPLOAD or 'final' in value and type(value['final']) is not bool:
            raise ValueError('EXTENSIONS_INVALID_UPLOAD')
    return value
