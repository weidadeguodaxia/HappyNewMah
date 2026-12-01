#!/usr/bin/env python3
"""Codex model bridge release, using the established stopped-data backup flow."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('codex_release', PROJECT/'scripts/release-codex-runtime-host.py')
runtime = importlib.util.module_from_spec(spec); spec.loader.exec_module(runtime)
base = runtime.base
ROUTING = Path('/usr/local/lib/happynewmah-model-proxy/host_model_routing.py')


def codex_hashes(owner):
    hc = runtime.previous.controller_module()
    controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    rec = controller.load(owner)
    controller.owned(rec, 'volume')
    home = Path(rec['storage_path'])/'home/.codex'
    result = {}
    for name in ('config.toml', 'auth.json', 'AGENTS.md', 'AGENTS.override.md'):
        path = home/name
        if path.is_symlink():
            result[name] = 'link:' + os.readlink(path)
        else:
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    return result


def prepare(root, image):
    runtime.previous.prepare(root, image)
    shutil.copyfile(base.INSTALLED/'host_codex.py', root/'backup/host_codex.py')
    shutil.copyfile(ROUTING, root/'backup/host_model_routing.py')
    shutil.copytree(PROJECT/'codex', root/'backup/shared-codex')
    info = json.loads((root/'release.json').read_bytes())
    info['codexHashes'] = codex_hashes(info['owner'])
    base.write_private(root/'release.json', json.dumps(info).encode())
    (root/'ROLLBACK.md').write_text('With the platform stopped, run release-codex-models-host.py rollback on this directory. Restore the previous frontend build and restart managerctl after runtime rollback. Migration 011 is additive and may remain. Do not restore the database or user data archives over subsequent writes without a deliberate recovery decision.\n')


def restart_proxy():
    # Docker depends on this service; retain the existing boot ordering.
    base.run(['systemctl', 'restart', 'happynewmah-model-proxy.service'])
    base.run(['systemctl', 'start', 'docker.service', 'happynewmah-feishu-egress.service'])


def rollback(root):
    base.run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    base.write_private(base.INSTALLED/'host_codex.py', (root/'backup/host_codex.py').read_bytes(), 0o644)
    base.write_private(ROUTING, (root/'backup/host_model_routing.py').read_bytes(), 0o644)
    restart_proxy()
    # Use a fresh interpreter to load the restored root-owned controller module.
    base.run([sys.executable, str(PROJECT/'scripts/release-codex-runtime-host.py'), 'rollback', str(root)])


def activate(root):
    info = json.loads((root/'release.json').read_bytes())
    status = subprocess.run([*base.DOCKER, 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', 'status'], capture_output=True, timeout=30)
    if status.returncode not in (0, 3) or b'STOPPED' not in status.stdout:
        raise RuntimeError('Stop platform before activation')
    base.backup_database(root)
    base.run([*base.DOCKER, 'exec', '-u', 'lion', '-w', '/workspace/HappyNewMah',
              '-e', 'HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env',
              'happynewmah-manager', '.venv/bin/python', '-m', 'backend.cli', 'migrate'])
    hc = runtime.previous.controller_module()
    base.run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    try:
        controller = hc.Controller(hc.load_config(str(base.CONFIG)))
        with controller.locked():
            rec = controller.load(info['owner'])
            if rec['container_id'] != info['container'] or base.file_hashes(controller, rec) != info['hashes']:
                raise RuntimeError('Runtime changed since prepare')
            if base.observe(controller, rec) != info['observations']:
                raise RuntimeError('Gateway state changed')
            for entry in info['observations']:
                if entry['state'] == 'running':
                    controller.profile(controller.load(info['owner']), {'operation': 'stop', 'profile': entry['name']})
            controller.dispatch({'op': 'stop_user', 'user_id': info['owner']})
            rec = controller.load(info['owner'])
            base.run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(root/'backup/runtime.tar'), '-C', str(Path(rec['storage_path']).parent), info['owner']])
            os.chmod(root/'backup/runtime.tar', 0o600)
            if base.file_hashes(controller, rec) != info['hashes']:
                raise RuntimeError('Configuration changed while stopping')
            base.write_private(base.INSTALLED/'host_codex.py', (PROJECT/'deployment/codex/host_codex.py').read_bytes(), 0o644)
            base.write_private(ROUTING, (PROJECT/'deployment/p2/host_model_routing.py').read_bytes(), 0o644)
            restart_proxy()
            config = json.loads(base.CONFIG.read_bytes()); config['image'] = info['newImage']
            base.write_private(base.CONFIG, json.dumps(config).encode())
            controller.delete(rec, False)
            rec = controller.load(info['owner']); rec['image'] = info['newImage']; controller.save(rec)
        base.run([sys.executable, str(PROJECT/'scripts/release-codex-runtime-host.py'), 'restore', str(root)])
        if codex_hashes(info['owner']) != info['codexHashes']:
            raise RuntimeError('Codex personal configuration changed')
        base.run(['systemctl', 'start', 'happynewmah-runtime.service'])
        info['activated'] = True
        base.write_private(root/'release.json', json.dumps(info).encode())
        print(json.dumps({'phase': 'activated', 'configurationBytesPreserved': True, 'originalGatewayStatesRestored': True, 'network': 'none'}))
    except Exception:
        rollback(root)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'activate', 'rollback'])
    parser.add_argument('release', type=Path)
    parser.add_argument('--image', default='local/happynewmah-codex-api:20261104')
    args = parser.parse_args(); os.umask(0o077)
    if os.geteuid() != 0 or args.release.parent != Path('/opt/HappyNewMah/deployment-archives') or args.release.is_symlink():
        raise SystemExit('Invalid release identity/location')
    try:
        globals()[args.phase](args.release, args.image) if args.phase == 'prepare' else globals()[args.phase](args.release)
    except Exception as error:
        print(json.dumps({'ok': False, 'errorType': type(error).__name__, 'code': getattr(error, 'code', 'RELEASE_FAILED')}))
        sys.exit(1)
