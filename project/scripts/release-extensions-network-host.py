#!/usr/bin/env python3
"""Publish tested extension/network components without recreating user containers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT.parent
RELEASE = ROOT / 'deployment-archives/extensions-network-20261107'
HOST = Path('/usr/local/lib/happynewmah-runtime')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def manager(action):
    run(['docker', 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', action], capture_output=True)


def atomic(source, target, mode=0o644, owner=0, group=0):
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name('.' + target.name + '-network-release')
    with pending.open('xb') as output:
        output.write(source if isinstance(source, bytes) else source.read_bytes())
        output.flush(); os.fsync(output.fileno())
    os.chown(pending, owner, group); pending.chmod(mode); pending.replace(target)


def prepare_keys():
    folder = Path('/etc/happynewmah-network')
    folder.mkdir(mode=0o700, exist_ok=True)
    host = folder / 'bridge.key'
    app = ROOT / '.lion-home/.config/happynewmah/network-bridge.key'
    values = []
    for target, owner in ((host, 0), (app, 3122)):
        if os.path.lexists(target):
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o600:
                raise RuntimeError('Unsafe existing network key')
            value = target.read_bytes().strip()
            if len(value) != 64 or any(c not in b'0123456789abcdef' for c in value):
                raise RuntimeError('Invalid network key')
            values.append(value)
    if len(set(values)) > 1:
        raise RuntimeError('Network keys differ; existing keys preserved')
    value = values[0] if values else secrets.token_hex(32).encode()
    for target, owner in ((host, 0), (app, 3122)):
        if not os.path.lexists(target):
            atomic(value + b'\n', target, 0o600, owner, owner)


def activate(candidate, cache):
    backup = RELEASE / 'backup'
    state = RELEASE / 'release.json'
    if os.geteuid() != 0 or not (backup / 'host/host_controller.py').is_file() and not (backup / 'host/happynewmah-runtime/host_controller.py').is_file():
        raise RuntimeError('Host root and pre-edit recovery materials required')
    if state.exists():
        raise RuntimeError('Release already attempted; inspect saved state before continuing')
    if not (candidate / 'index.html').is_file():
        raise RuntimeError('Candidate frontend missing')
    proof = json.loads((RELEASE / 'verification.json').read_text())
    if not proof.get('passed'):
        raise RuntimeError('Successful necessary verification required')
    catalog = json.loads((cache / 'manifest.json').read_text())
    for item in catalog:
        name = hashlib.sha256((item['repository'].lower() + '@' + item['commit']).encode()).hexdigest() + '.zip'
        if hashlib.sha256((cache / name).read_bytes()).hexdigest() != item['archiveSha256']:
            raise RuntimeError('Extension package integrity mismatch')
    record = {'activated': False, 'tenantRebuild': False, 'migration': '015_network_policy.sql'}
    state.write_text(json.dumps(record, indent=2)); state.chmod(0o600)
    before = run(['docker', 'ps', '--format', '{{.Names}} {{.ID}}'], capture_output=True, text=True).stdout
    (backup / 'containers-before.txt').write_text(before)
    try:
        manager('stop')
        with (backup / 'platform-before-activate.dump').open('wb') as output:
            run(['docker', 'exec', '-u', 'postgres', 'happynewmah-postgresql', 'pg_dump', '-Fc', '--no-owner', '--no-acl', '-d', 'happynewmah'], stdout=output)
        with (backup / 'platform-before-activate.dump').open('rb') as source:
            run(['docker', 'exec', '-i', '-u', 'postgres', 'happynewmah-postgresql', 'pg_restore', '--list'], stdin=source, stdout=subprocess.DEVNULL)
        shutil.copytree('/var/lib/happynewmah-runtime', backup / 'registry', symlinks=True)
        prepare_keys()
        destination = Path('/var/cache/happynewmah-extensions')
        if destination.exists():
            shutil.copytree(destination, backup / 'previous-extension-cache')
        destination.mkdir(mode=0o700, exist_ok=True)
        for source in cache.iterdir():
            if source.is_symlink() or not source.is_file():
                raise RuntimeError('Unexpected extension cache entry')
            atomic(source, destination / source.name, 0o600)
        for name in ('runtime.py', 'packages.py', 'contract.py'):
            atomic(PROJECT / 'deployment/extensions' / name, PROJECT / 'codex/extensions' / name)
        atomic(PROJECT / 'deployment/network/tenant_proxy.py', PROJECT / 'codex/bin/hnm-network-proxy', 0o755)
        for source, name in (('host_extensions.py', 'extensions_host.py'), ('packages.py', 'extensions_packages.py'), ('contract.py', 'extensions_contract.py')):
            atomic(PROJECT / 'deployment/extensions' / source, HOST / name)
        atomic(PROJECT / 'deployment/environment/host_environment.py', HOST / 'host_environment.py')
        run(['systemctl', 'stop', 'happynewmah-runtime.service'])
        atomic(ROOT / 'docker/controller/host_controller.py', HOST / 'host_controller.py')
        run(['systemctl', 'start', 'happynewmah-runtime.service'])
        atomic(PROJECT / 'deployment/network/broker.py', Path('/usr/local/lib/happynewmah-network/broker.py'))
        atomic(PROJECT / 'deployment/network/happynewmah-network.service', Path('/etc/systemd/system/happynewmah-network.service'))
        run(['docker', 'exec', '-u', 'lion', '-w', '/workspace/HappyNewMah',
             '-e', 'HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env', 'happynewmah-manager', '.venv/bin/python', '-m', 'backend.cli', 'migrate'], capture_output=True)
        staged = PROJECT / 'frontend/.dist-network-publish'
        shutil.copytree(candidate, staged)
        previous = RELEASE / 'frontend-before-activate'
        (PROJECT / 'frontend/dist').rename(previous)
        staged.rename(PROJECT / 'frontend/dist')
        manager('check'); manager('start')
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', '--now', 'happynewmah-network.service'], capture_output=True)
        run(['systemctl', 'is-active', '--quiet', 'happynewmah-network.service', 'happynewmah-runtime.service'])
        after = run(['docker', 'ps', '--format', '{{.Names}} {{.ID}}'], capture_output=True, text=True).stdout
        if before != after:
            raise RuntimeError('Container identity or running set changed during publication')
        record['activated'] = True
        record['sourceHashes'] = {str(path.relative_to(PROJECT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for folder in ('backend', 'deployment/network', 'deployment/extensions', 'frontend/src')
            for path in (PROJECT / folder).rglob('*') if path.is_file() and path.suffix in ('.py', '.ts', '.tsx', '.css', '.json')}
        state.write_text(json.dumps(record, indent=2))
        print(json.dumps({'activated': True, 'tenantRebuild': False, 'migration': record['migration']}))
    except BaseException:
        record['activationFailed'] = True
        state.write_text(json.dumps(record, indent=2))
        # Preserve the migration, keys, runtime files and all new business writes.
        # Restore service availability from the compatible current version first.
        subprocess.run(['systemctl', 'start', 'happynewmah-runtime.service'], capture_output=True)
        subprocess.run(['docker', 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', 'start'], capture_output=True)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--cache', type=Path, required=True)
    args = parser.parse_args()
    activate(args.candidate.resolve(strict=True), args.cache.resolve(strict=True))
