#!/usr/bin/env python3
"""Prepare pinned, content-addressed packages for offline user bootstrap.

Run as an operator on the deployment host. Never executes package code. The
result must be copied to a root-owned directory not writable by the manager.
"""
import argparse
import hashlib
import json
from pathlib import Path
from packages import download


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    target = Path(args.output)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    catalog = json.loads(Path(__file__).with_name('defaults.json').read_text())
    for item in catalog:
        print('Preparing', item['repository'], flush=True)
        raw = download(item['repository'], item['commit'], target, item.get('archiveSha256'))
        item['archiveSha256'] = hashlib.sha256(raw).hexdigest()
    temporary = target / '.manifest.tmp'
    temporary.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(target / 'manifest.json')


if __name__ == '__main__':
    main()
