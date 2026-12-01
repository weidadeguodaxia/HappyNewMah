#!/usr/bin/env python3
"""Sign a staged Windows or macOS release. Run on the trusted host, never in the web service.

The private key is NOT an application secret: do not mount it into the manager.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mac_release_check import require_verified_mac_archive

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'clients/windows/internal/client/release-public-key.txt'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--key', type=Path, required=True)
    parser.add_argument('--dist', type=Path)
    parser.add_argument('--platform', choices=('windows', 'macos'), default='windows')
    parser.add_argument('--init-key', action='store_true')
    args = parser.parse_args()
    if args.init_key:
        args.key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = Ed25519PrivateKey.generate()
        fd = os.open(args.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as target:
            target.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        PUBLIC.write_text(base64.b64encode(key.public_key().public_bytes_raw()).decode() + '\n')
        print('Release key initialized; only its public key is included in the client.')
        return
    if args.key.is_symlink() or args.key.stat().st_mode & 0o077:
        raise SystemExit('Private key must be a regular file with mode 0600')
    key = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey) or base64.b64decode(PUBLIC.read_text()) != key.public_key().public_bytes_raw():
        raise SystemExit('Signing key does not match the pinned client public key')
    dist = args.dist.resolve(strict=True)
    metadata = json.loads((dist / 'manifest.json').read_text())
    version = metadata['version']
    if not re.fullmatch(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})', version):
        raise SystemExit('Release version must be a stable semantic version')
    releases = dist / 'releases'
    releases.mkdir(exist_ok=True)
    extension = 'zip' if args.platform == 'macos' else 'exe'
    for arch in (('arm64',) if args.platform == 'macos' else ('amd64', 'arm64')):
        filename = f'HappyNewMah-macOS-{arch}.zip' if args.platform == 'macos' else f'HappyNewMah-Windows-{arch}.exe'
        data = (dist / filename).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if args.platform == 'macos':
            require_verified_mac_archive(metadata, filename, sha, len(data))
        immutable = releases / f'{sha}.{extension}'
        if immutable.exists() and immutable.read_bytes() != data:
            raise SystemExit('Immutable release collision')
        immutable.write_bytes(data)
        payload = json.dumps({'format': 'HNM-CLIENT-UPDATE-1', 'version': version, 'platform': args.platform,
                              'arch': arch, 'size': len(data), 'sha256': sha,
                              'path': f'/device/releases/{sha}.{extension}'}, separators=(',', ':'), sort_keys=True).encode()
        envelope = {'payload': base64.b64encode(payload).decode(),
                    'signature': base64.b64encode(key.sign(payload)).decode()}
        (dist / f'update-{arch}.json').write_text(json.dumps(envelope) + '\n')
    print(f'{args.platform} packages signed; private key remains outside the application.')


if __name__ == '__main__':
    main()
