#!/usr/bin/env python3
"""Prepare a read-only Chromium package in a disposable matching runtime."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


def prepare(image, output):
    output = output.resolve()
    if output.exists():
        raise ValueError('Browser package already exists; preserve it before preparing a replacement')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.browser-', dir=output.parent) as temporary:
        package = Path(temporary) / 'package'
        package.mkdir()
        script = '''set -eu
apt-get update -qq
apt-get install -y --download-only --no-install-recommends chromium fonts-liberation
for package in /var/cache/apt/archives/*.deb; do dpkg-deb --extract "$package" /out; done
cp /usr/local/bin/node /out/node
'''
        subprocess.run(['docker', 'run', '--rm', '--network', 'bridge', '--user', '0:0',
                        '--entrypoint', '/bin/sh', '-v', str(package) + ':/out', image,
                        '-c', script], check=True)
        executable = package / 'usr/lib/chromium/chromium'
        if not executable.is_file():
            raise ValueError('Chromium package incomplete')
        architecture = subprocess.check_output(['docker', 'run', '--rm', '--entrypoint',
                                                '/bin/uname', image, '-m'], text=True).strip()
        manifest = {'architecture': architecture, 'source': 'Debian authenticated apt repositories',
                    'image': image, 'executable': 'usr/lib/chromium/chromium'}
        (package / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        for directory, subdirectories, files in os.walk(package):
            Path(directory).chmod(0o755)
            for name in files:
                path = Path(directory) / name
                if not path.is_symlink():
                    path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        package.rename(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    prepare(args.image, args.output)
