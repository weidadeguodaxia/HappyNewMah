#!/usr/bin/env python3
"""Publish the Codex Web chat helper with stopped-data backup and retain-data rollback."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('models_release', PROJECT/'scripts/release-codex-models-host.py')
models = importlib.util.module_from_spec(spec); spec.loader.exec_module(models)
base, runtime = models.base, models.runtime


def managed_hashes(owner):
    import hashlib
    hc = runtime.previous.controller_module()
    controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    rec = controller.load(owner); controller.owned(rec, 'volume')
    root = Path(rec['storage_path'])/'codex'
    path = root/'model.json'
    return {'model': hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None,
            'version': os.readlink(root/'current') if (root/'current').is_symlink() else None}


def prepare(root, image):
    models.prepare(root, image)
    info = json.loads((root/'release.json').read_bytes())
    info['managedHashes'] = managed_hashes(info['owner'])
    base.write_private(root/'release.json', json.dumps(info).encode())
    contract = base.INSTALLED/'codex_chat_contract.py'
    if contract.exists(): shutil.copyfile(contract, root/'backup/codex_chat_contract.py')
    (root/'ROLLBACK.md').write_text('Stop managerctl, then run release-codex-chat-host.py rollback with this release directory. Restore the matching deployed backend snapshot (backend-deployed when supplied) and frontend-dist backup before managerctl start; backup/backend may be the already-mounted candidate source. No database migration is needed. Rollback preserves new user conversations and never restores the database/runtime archives over subsequent writes. Archives contain private user data and credentials; keep root-only.\n')


def rollback(root):
    base.run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    base.write_private(base.INSTALLED/'host_codex.py', (root/'backup/host_codex.py').read_bytes(), 0o644)
    if (root/'backup/codex_chat_contract.py').exists():
        base.write_private(base.INSTALLED/'codex_chat_contract.py', (root/'backup/codex_chat_contract.py').read_bytes(), 0o644)
    base.run([sys.executable, str(PROJECT/'scripts/release-codex-runtime-host.py'), 'rollback', str(root)])


def activate(root):
    info = json.loads((root/'release.json').read_bytes())
    status = subprocess.run([*base.DOCKER, 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', 'status'], capture_output=True, timeout=30)
    if status.returncode not in (0, 3) or b'STOPPED' not in status.stdout:
        raise RuntimeError('Stop platform before activation')
    base.backup_database(root)
    hc = runtime.previous.controller_module()
    base.run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    try:
        controller = hc.Controller(hc.load_config(str(base.CONFIG)))
        with controller.locked():
            rec = controller.load(info['owner'])
            if rec['container_id'] != info['container'] or base.file_hashes(controller, rec) != info['hashes'] or managed_hashes(info['owner']) != info['managedHashes']:
                raise RuntimeError('Runtime configuration changed since prepare')
            if base.observe(controller, rec) != info['observations']:
                raise RuntimeError('Gateway state changed')
            for entry in info['observations']:
                if entry['state'] == 'running':
                    controller.profile(controller.load(info['owner']), {'operation': 'stop', 'profile': entry['name']})
            controller.dispatch({'op': 'stop_user', 'user_id': info['owner']})
            rec = controller.load(info['owner'])
            base.run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(root/'backup/runtime.tar'), '-C', str(Path(rec['storage_path']).parent), info['owner']])
            os.chmod(root/'backup/runtime.tar', 0o600)
            for source, target in [('host_codex.py', 'host_codex.py'), ('chat_contract.py', 'codex_chat_contract.py')]:
                base.write_private(base.INSTALLED/target, (PROJECT/'deployment/codex'/source).read_bytes(), 0o644)
            config = json.loads(base.CONFIG.read_bytes()); config['image'] = info['newImage']
            base.write_private(base.CONFIG, json.dumps(config).encode())
            controller.delete(rec, False)
            rec = controller.load(info['owner']); rec['image'] = info['newImage']; controller.save(rec)
        base.run([sys.executable, str(PROJECT/'scripts/release-codex-runtime-host.py'), 'restore', str(root)])
        if models.codex_hashes(info['owner']) != info['codexHashes'] or managed_hashes(info['owner']) != info['managedHashes']:
            raise RuntimeError('Codex configuration changed')
        base.run(['systemctl', 'start', 'happynewmah-runtime.service'])
        info['activated'] = True
        base.write_private(root/'release.json', json.dumps(info).encode())
        print(json.dumps({'phase': 'activated', 'codexConfigurationPreserved': True, 'hermesConfigurationPreserved': True,
                          'originalGatewayStatesRestored': True, 'network': 'none'}))
    except Exception:
        rollback(root)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'activate', 'rollback'])
    parser.add_argument('release', type=Path)
    parser.add_argument('--image', default='local/happynewmah-codex-chat:20261105')
    args = parser.parse_args(); os.umask(0o077)
    if os.geteuid() != 0 or args.release.parent != Path('/opt/HappyNewMah/deployment-archives') or args.release.is_symlink():
        raise SystemExit('Invalid release identity/location')
    try:
        if args.phase == 'prepare': prepare(args.release, args.image)
        elif args.phase == 'activate': activate(args.release)
        else: rollback(args.release)
    except Exception as error:
        print(json.dumps({'ok': False, 'errorType': type(error).__name__, 'code': getattr(error, 'code', 'RELEASE_FAILED')}))
        sys.exit(1)
