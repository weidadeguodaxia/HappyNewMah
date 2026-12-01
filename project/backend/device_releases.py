"""Read signed immutable artifacts; the API process never holds a signing key."""
import base64
import json
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .db import ROOT
from .domain import fail

DIST = ROOT / 'clients/windows/dist'
MAC_DIST = ROOT / 'clients/macos/dist'
PUBLIC = ROOT / 'clients/windows/internal/client/release-public-key.txt'
VERSION = re.compile(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})')


def version_tuple(value):
    return tuple(map(int, value.split('.'))) if isinstance(value, str) and VERSION.fullmatch(value) else None


def release(arch='amd64', platform='windows'):
    if platform not in ('windows', 'macos') or arch not in ('amd64', 'arm64') or (platform == 'macos' and arch != 'arm64'):
        fail(400, 'CLIENT_ARCH_INVALID', '客户端架构无效')
    directory = MAC_DIST if platform == 'macos' else DIST
    extension = '.zip' if platform == 'macos' else '.exe'
    try:
        envelope = json.loads((directory / f'update-{arch}.json').read_text())
        payload = base64.b64decode(envelope['payload'], validate=True)
        Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC.read_text().strip(), validate=True)).verify(
            base64.b64decode(envelope['signature'], validate=True), payload)
        value = json.loads(payload)
        assert value['format'] == 'HNM-CLIENT-UPDATE-1' and value['platform'] == platform and value['arch'] == arch
        assert version_tuple(value['version']) and re.fullmatch('[a-f0-9]{64}', value['sha256'])
        assert value['path'] == '/device/releases/' + value['sha256'] + extension
        path = directory / 'releases' / (value['sha256'] + extension)
        assert not path.is_symlink() and not path.parent.is_symlink() and path.is_file() and path.stat().st_size == value['size']
        return envelope, value, path
    except Exception:
        fail(503, 'CLIENT_RELEASE_UNAVAILABLE', '新版客户端暂不可用，请稍后重试')
