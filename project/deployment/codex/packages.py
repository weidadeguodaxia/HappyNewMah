"""Official npm distribution only; bounded download, integrity and exact member checks."""
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile
from urllib.request import build_opener, HTTPRedirectHandler, Request

try:
    from codex_approved_versions import approved, integrity as approved_integrity
except ImportError:
    from deployment.codex.approved_versions import approved, integrity as approved_integrity

VERSION = re.compile(r'0\.[0-9]+\.[0-9]+\Z')
REGISTRY = 'https://registry.npmjs.org/@openai/codex/'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Unexpected package redirect')


def fetch(url, limit):
    # Do not permit npm metadata or redirects to choose arbitrary network targets.
    with build_opener(NoRedirect).open(Request(url, headers={'User-Agent': 'HappyNewMah-Codex/0.1'}), timeout=30) as response:
        if not response.url.startswith('https://registry.npmjs.org/'):
            raise ValueError('Unexpected package origin')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Package size exceeded')
    return data


def resolve(version='latest'):
    # "latest" is a legacy spelling of the published platform recommendation.
    # Never allow npm metadata to select a different version at execution time.
    return approved(version, allow_latest=True)


def download(version, cache):
    approved(version)
    expected_integrity = approved_integrity(version)
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = cache / ('codex-' + version + '.tgz')
    metadata = json.loads(fetch(REGISTRY + version + '-linux-x64', 262144))
    url = 'https://registry.npmjs.org/@openai/codex/-/codex-' + version + '-linux-x64.tgz'
    if metadata['dist']['tarball'] != url:
        raise ValueError('Unexpected package URL')
    integrity = metadata['dist']['integrity']
    if integrity != expected_integrity:
        raise ValueError('Package integrity differs from approved release')
    archive = target.read_bytes() if target.exists() else fetch(url, 200 * 1024 * 1024)
    if len(archive) > 200 * 1024 * 1024:
        raise ValueError('Package size exceeded')
    if base64.b64encode(hashlib.sha512(archive).digest()).decode() != integrity[7:]:
        raise ValueError('Package integrity mismatch')
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        members = tar.getmembers()
        prefix = 'package/vendor/x86_64-unknown-linux-musl/'
        if not any(m.name == prefix + 'bin/codex' and m.isfile() for m in members):
            raise ValueError('Unexpected native package')
        if sum(m.size for m in members) > 768 * 1024 * 1024:
            raise ValueError('Unpacked package too large')
        if any(not m.isfile() or '..' in Path(m.name).parts or m.name.startswith('/') for m in members):
            raise ValueError('Unsafe package member')
    data = archive
    temporary = cache / ('.codex-' + version + '.tmp')
    try:
        temporary.write_bytes(data)
        temporary.chmod(0o700)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
