"""Seal a freshly assembled app and validate what actually went into the ZIP."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import zipfile

BUNDLE = 'xyz.hnm.happynewmah.device-client'


def run(*args):
    subprocess.run(args, check=True)


def package(root, diagnostic):
    app = root / 'HappyNewMah.app'
    plist = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    version = plist['CFBundleShortVersionString']
    if plist['CFBundleIdentifier'] != BUNDLE or not plist.get('NSLocalNetworkUsageDescription'):
        raise SystemExit('Incorrect bundle identity or missing LAN usage description')
    native = sys.platform == 'darwin'
    if not diagnostic:
        team = os.environ.get('MACOS_TEAM_ID', '')
        identity = os.environ.get('MACOS_SIGN_IDENTITY')
        if not native or not identity or identity == '-' or not re.fullmatch('[A-Z0-9]{10}', team):
            raise SystemExit('Release requires macOS, MACOS_SIGN_IDENTITY and MACOS_TEAM_ID')
    filename = 'HappyNewMah-macOS-arm64.zip' if not diagnostic else f'HappyNewMah-macOS-{version}-LAN-diagnostic.zip'
    if (root / filename).exists() or (root / 'manifest.json').exists():
        raise SystemExit('Output already exists; use a new staging directory')
    if native:
        run('/usr/bin/codesign', '--force', '--sign', '-' if diagnostic else identity,
            *([] if diagnostic else ['--timestamp']), '--identifier', BUNDLE, app)
    else:
        rcodesign = os.environ.get('RCODESIGN', 'rcodesign')
        run(rcodesign, 'sign', '-C', '/dev/null', app)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        work = Path(temp)
        archive = work / filename
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as out:
            for path in sorted(app.rglob('*')):
                if path.is_symlink():
                    raise SystemExit('Update format cannot preserve symlinks')
                out.write(path, path.relative_to(root).as_posix())
        # Use unzip: Python extractall does not restore executable modes.
        run('/usr/bin/unzip', '-q', archive, '-d', work)
        unpacked = work / app.name
        exe = unpacked / 'Contents/MacOS/HappyNewMah'
        seal = unpacked / 'Contents/_CodeSignature/CodeResources'
        if not os.access(exe, os.X_OK) or not seal.is_file():
            raise SystemExit('Missing executable mode or resource seal in ZIP')
        if native:
            requirement = f'identifier "{BUNDLE}"'
            if not diagnostic:
                # The leaf must be Developer ID Application, issued to the expected team.
                requirement += (f' and anchor apple generic and certificate leaf[subject.OU] = "{team}"'
                                ' and certificate 1[field.1.2.840.113635.100.6.2.6] exists'
                                ' and certificate leaf[field.1.2.840.113635.100.6.1.13] exists')
            run('/usr/bin/codesign', '--verify', '--strict', '--verbose=2', '-R=' + requirement, unpacked)
        else:
            # rcodesign does not implement Apple's strict bundle verification.
            # Check the sealed resource separately for this diagnostic-only build.
            details = subprocess.check_output([rcodesign, 'print-signature-info', '-C', '/dev/null', exe], text=True)
            fields = (f'identifier: {BUNDLE}', 'Info (1): ' + hashlib.sha256((unpacked / 'Contents/Info.plist').read_bytes()).hexdigest(),
                      'Resources (3): ' + hashlib.sha256(seal.read_bytes()).hexdigest())
            if any(field not in details for field in fields):
                raise SystemExit('Diagnostic ZIP code directory does not match its bundle metadata')
            seals = plistlib.loads(seal.read_bytes())['files2']
            resource = 'Resources/README.txt'
            if seals[resource]['hash2'] != hashlib.sha256((unpacked / 'Contents' / resource).read_bytes()).digest():
                raise SystemExit('Resource digest mismatch in diagnostic ZIP')
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        archive.rename(root / filename)
    (root / 'SHA256SUMS').write_text(f'{sha}  {filename}\n')
    if not diagnostic:
        artifact = {'name': filename, 'size': (root / filename).stat().st_size, 'sha256': sha,
                    'signed': True, 'teamID': team, 'strictVerified': True, 'notarized': False,
                    'platform': 'macos', 'arch': 'arm64', 'version': version,
                    'minimumMacOS': plist['LSMinimumSystemVersion']}
        (root / 'manifest.json').write_text(json.dumps({'version': version,
            'builtAt': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'macOSRuntimeVerified': False,
            'artifacts': [artifact]}, indent=2) + '\n')
    print(f'{sha}  {filename}')


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[2] not in ('release', '--diagnostic'):
        raise SystemExit('usage: package.py STAGING release|--diagnostic')
    package(Path(sys.argv[1]).resolve(strict=True), sys.argv[2] == '--diagnostic')
