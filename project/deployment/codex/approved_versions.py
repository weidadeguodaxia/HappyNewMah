"""Developer-published Codex releases. This file is deployed with a trusted manifest.

No upstream latest lookup, environment override or user/admin writable approval API.
The host copy and the backend copy must come from the same release snapshot.
"""
import json
from pathlib import Path
import re

VERSION = re.compile(r'0\.[0-9]+\.[0-9]+\Z')
MANIFEST = Path(__file__).with_name('approved-versions.json')


def releases():
    if MANIFEST.is_symlink():
        raise ValueError('Invalid approved release manifest')
    with MANIFEST.open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError('Invalid approved release manifest')
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {'schemaVersion', 'releaseId', 'recommendedVersion', 'versions'}
            or type(value['schemaVersion']) is not int or value['schemaVersion'] != 1 or not isinstance(value['releaseId'], str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value['releaseId'])
            or not isinstance(value['versions'], list) or not 1 <= len(value['versions']) <= 32):
        raise ValueError('Invalid approved release manifest')
    seen = set()
    for item in value['versions']:
        if (not isinstance(item, dict) or set(item) != {'version', 'integrity'}
                or not isinstance(item['version'], str) or not VERSION.fullmatch(item['version'])
                or item['version'] in seen or not isinstance(item['integrity'], str)
                or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', item['integrity'])):
            raise ValueError('Invalid approved release manifest')
        seen.add(item['version'])
    if not isinstance(value['recommendedVersion'], str) or value['recommendedVersion'] not in seen:
        raise ValueError('Invalid approved release manifest')
    return value


def approved(version, *, allow_latest=False):
    manifest = releases()
    if allow_latest and version == 'latest':
        version = manifest['recommendedVersion']
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError('Codex version is not approved')
    if not any(item['version'] == version for item in manifest['versions']):
        raise ValueError('Codex version is not approved')
    return version


def integrity(version):
    manifest = releases()
    item = next((item for item in manifest['versions'] if item['version'] == version), None)
    if item is None:
        raise ValueError('Codex version is not approved')
    return item['integrity']


def projection(current):
    manifest = releases()
    recommended = manifest['recommendedVersion']
    versions = sorted((item['version'] for item in manifest['versions']), key=version_key, reverse=True)
    return {'releaseId': manifest['releaseId'], 'recommendedVersion': recommended, 'versions': versions,
            'currentSupported': current in versions,
            'upgradeAvailable': bool(isinstance(current, str) and VERSION.fullmatch(current)
                                     and version_key(current) < version_key(recommended))}


def version_key(version):
    return tuple(int(part) for part in version.split('.'))
