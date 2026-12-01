#!/usr/bin/env python3
"""Atomically publish a signed, already tested Windows or macOS build on the Linux host.

This only publishes packages, not backend/frontend code or database changes.
Build with DIST_DIR, then sign-device-release.py, then run this as host root.
"""
import argparse
import base64
import ctypes
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from mac_release_check import require_verified_mac_archive

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, required=True)
    parser.add_argument('--platform', choices=('windows', 'macos'), default='windows')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('Run on the trusted host as root')
    source = args.dist.resolve(strict=True)
    current = ROOT / f'clients/{args.platform}/dist'
    if source == current or source.is_relative_to(current) or current.is_symlink():
        raise SystemExit('Use an independent staging directory')
    if any(path.is_symlink() for path in source.rglob('*')):
        raise SystemExit('Staged packages cannot contain symlinks')
    public = ROOT / 'clients/windows/internal/client/release-public-key.txt'
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public.read_text().strip(), validate=True))
    metadata = json.loads((source / 'manifest.json').read_text())
    version = metadata['version']
    constant = 'MacVersion' if args.platform == 'macos' else 'Version'
    declared = re.search(r'const ' + constant + r' = "([^"]+)"', (ROOT / 'clients/windows/internal/client/types.go').read_text())
    if not declared or declared.group(1) != version:
        raise SystemExit('Candidate and source versions differ')
    old_version = json.loads((current / 'manifest.json').read_text())['version']
    from packaging.version import Version
    if Version(version) <= Version(old_version):
        raise SystemExit('A release must increase the published version')
    extension = 'zip' if args.platform == 'macos' else 'exe'
    for arch in (('arm64',) if args.platform == 'macos' else ('amd64', 'arm64')):
        envelope = json.loads((source / f'update-{arch}.json').read_text())
        payload = base64.b64decode(envelope['payload'], validate=True)
        key.verify(base64.b64decode(envelope['signature'], validate=True), payload)
        release = json.loads(payload)
        if (release['version'] != version or release['arch'] != arch or release['platform'] != args.platform
                or release['format'] != 'HNM-CLIENT-UPDATE-1'):
            raise SystemExit('Release identity mismatch')
        filename = f'HappyNewMah-macOS-{arch}.zip' if args.platform == 'macos' else f'HappyNewMah-Windows-{arch}.exe'
        data = (source / filename).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if args.platform == 'macos':
            require_verified_mac_archive(metadata, filename, sha, len(data))
        if (release['sha256'] != sha or release['size'] != len(data)
                or release['path'] != f'/device/releases/{sha}.{extension}'
                or (source / 'releases' / (sha + '.' + extension)).read_bytes() != data):
            raise SystemExit('Release package mismatch')
    stage = current.with_name('.dist-publish-' + uuid4().hex)
    shutil.copytree(source, stage)
    # Preserve immutable URLs for downloads already authorized by an older manifest.
    if (current / 'releases').exists():
        shutil.copytree(current / 'releases', stage / 'releases', dirs_exist_ok=True)
    for path in (stage, *stage.rglob('*')):
        os.chown(path, current.stat().st_uid, current.stat().st_gid)
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(current), -100, os.fsencode(stage), 2) != 0:
        raise OSError(ctypes.get_errno(), 'Atomic package exchange failed; live packages unchanged')
    # The exchange left the replaced package directory at our unique staging path.
    # Its immutable downloads are already in the live tree; host snapshots cover recovery.
    shutil.rmtree(stage)
    print(json.dumps({'published': version, 'platform': args.platform, 'previousVersion': old_version}))


if __name__ == '__main__':
    main()
