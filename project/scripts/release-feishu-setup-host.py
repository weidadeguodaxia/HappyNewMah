#!/usr/bin/env python3
"""Backup and activate the fixed Feishu runtime extension on the existing host.

Uses the established ownership checks, native readback and retain-data rebuild.
A failed activation restores the previous runtime image/controller immediately.
Private database/runtime archives are never printed or copied into documentation.
"""
import argparse
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import time

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_base', PROJECT / 'scripts/release-profile-configuration-host.py')
base = importlib.util.module_from_spec(spec); spec.loader.exec_module(base)
OWNER = base.EXPECTED_OWNER
INSTALLED = base.INSTALLED


def runtime_module():
    sys.path.insert(0, str(INSTALLED))
    import host_controller
    return host_controller


def prepare(root, image):
    root.mkdir(mode=0o700); (root/'backup').mkdir(mode=0o700)
    hc = runtime_module(); controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    with controller.locked():
        records = [controller.load(p.stem) for p in Path(controller.config['registry']).glob('*.json')]
        active = [r for r in records if r['state'] not in ('purged', 'retained')]
        if len(active) != 1 or active[0]['user_id'] != OWNER:
            raise RuntimeError('Runtime inventory changed')
        rec = active[0]
        if rec['state'] != 'ready' or not controller.status(rec)['running']:
            raise RuntimeError('Expected active runtime')
        digest = base.run([*base.DOCKER, 'image', 'inspect', '--format', '{{.Id}}', image]).decode().strip()
        if not digest.startswith('sha256:'): raise RuntimeError('Invalid candidate image')
        info = {'owner': OWNER, 'oldImage': rec['image'], 'newImage': digest, 'container': rec['container_id'],
            'observations': base.observe(controller, rec), 'hashes': base.file_hashes(controller, rec)}
        shutil.copyfile(base.CONFIG, root/'backup/config.json')
        shutil.copyfile(INSTALLED/'host_controller.py', root/'backup/host_controller.py')
        shutil.copytree(Path(controller.config['registry']), root/'backup/registry')
    base.write_private(root/'release.json', json.dumps(info).encode())
    (root/'ROLLBACK.md').write_text('Run release-feishu-setup-host.py rollback on this directory with the platform stopped. It restores the old runtime image/controller without restoring the database or deleting user data. Migration 008 is additive and remains installed. Database and stopped runtime archives are disaster recovery materials; restoring them discards subsequent writes and requires a deliberate recovery decision.\n')
    print(json.dumps({'phase': 'prepared', 'candidateImage': digest, 'runtimeChanged': False}))


def restore_runtime(root, hc):
    info = json.loads((root/'release.json').read_bytes())
    controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    with controller.locked():
        rec = controller.load(OWNER)
        if rec.get('container_id'): controller.delete(rec, False)
        rec = controller.load(OWNER); rec['image'] = info['oldImage']; controller.save(rec)
        base.write_private(base.CONFIG, (root/'backup/config.json').read_bytes())
        base.write_private(INSTALLED/'host_controller.py', (root/'backup/host_controller.py').read_bytes(), 0o644)
        hc = importlib.reload(hc); previous = hc.Controller(hc.load_config(str(base.CONFIG)))
        previous.create(OWNER)
        base.restore_processes(previous, OWNER, info['observations'])
        if base.file_hashes(previous, previous.load(OWNER)) != info['hashes']:
            raise RuntimeError('Rollback file hashes differ; requires review')
    base.run(['systemctl', 'start', 'happynewmah-runtime.service'])


def activate(root):
    info = json.loads((root/'release.json').read_bytes())
    result = subprocess.run([*base.DOCKER, 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', 'status'], capture_output=True, timeout=30)
    if result.returncode not in (0, 3): raise RuntimeError('Platform status unavailable')
    status = result.stdout.decode()
    if 'STOPPED' not in status: raise RuntimeError('Stop platform before activation')
    base.backup_database(root)
    hc = runtime_module()
    base.run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    changed = False
    try:
        controller = hc.Controller(hc.load_config(str(base.CONFIG)))
        with controller.locked():
            rec = controller.load(OWNER)
            if rec['container_id'] != info['container'] or base.file_hashes(controller, rec) != info['hashes']:
                raise RuntimeError('Runtime changed since prepare')
            if base.observe(controller, rec) != info['observations']:
                raise RuntimeError('Gateway state changed since prepare')
            for entry in info['observations']:
                if entry['state'] == 'running': controller.profile(controller.load(OWNER), {'operation': 'stop', 'profile': entry['name']})
            controller.dispatch({'op': 'stop_user', 'user_id': OWNER})
            rec = controller.load(OWNER)
            base.run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(root/'backup/runtime.tar'), '-C', str(Path(rec['storage_path']).parent), OWNER])
            os.chmod(root/'backup/runtime.tar', 0o600)
            if base.file_hashes(controller, rec) != info['hashes']: raise RuntimeError('Files changed while stopping')
            source = (INSTALLED/'host_controller.py').read_text()
            marker = 'if __name__ == "__main__":'
            if source.count(marker) != 1 or 'host_feishu.install' in source: raise RuntimeError('Host extension baseline changed')
            source = source.replace(marker, 'import host_feishu\nhost_feishu.install(sys.modules[__name__])\n\n' + marker)
            base.write_private(INSTALLED/'host_feishu.py', (PROJECT/'deployment/feishu/host_feishu.py').read_bytes(), 0o644)
            base.write_private(INSTALLED/'host_controller.py', source.encode(), 0o644)
            config = json.loads(base.CONFIG.read_bytes()); config['image'] = info['newImage']
            base.write_private(base.CONFIG, json.dumps(config).encode())
            changed = True
            controller.delete(rec, False)
            rec = controller.load(OWNER); rec['image'] = info['newImage']; controller.save(rec)
            hc = importlib.reload(hc); updated = hc.Controller(hc.load_config(str(base.CONFIG)))
            updated.create(OWNER)
            base.restore_processes(updated, OWNER, info['observations'])
            if base.file_hashes(updated, updated.load(OWNER)) != info['hashes']:
                raise RuntimeError('Configuration preservation failed')
            for entry in info['observations']:
                probe = updated.dispatch({'op': 'feishu_status', 'user_id': OWNER, 'profile': entry['name']})
                if probe['feishu']['state'] != entry['state']:
                    raise RuntimeError('Feishu extension process observation failed')
        destination = Path('/usr/local/lib/happynewmah-feishu'); destination.mkdir(mode=0o755, exist_ok=True)
        base.write_private(destination/'egress.py', (PROJECT/'deployment/feishu/egress.py').read_bytes(), 0o644)
        base.write_private(Path('/etc/systemd/system/happynewmah-feishu-egress.service'), (PROJECT/'deployment/feishu/happynewmah-feishu-egress.service').read_bytes(), 0o644)
        base.run(['systemctl', 'daemon-reload']); base.run(['systemctl', 'enable', '--now', 'happynewmah-feishu-egress.service'])
        base.run(['systemctl', 'is-active', 'happynewmah-feishu-egress.service'])
        # No user is registered at deployment. Authorization and its socket
        # are created only by the explicitly requested apply operation.
        base.run(['systemctl', 'start', 'happynewmah-runtime.service'])
        info['activated'] = True; base.write_private(root/'release.json', json.dumps(info).encode())
        print(json.dumps({'phase': 'activated', 'originalGatewayStatesRestored': True, 'configurationBytesPreserved': True,
                          'network': 'none', 'feishuEgressServiceReady': True, 'usersAuthorizedByRelease': 0}))
    except Exception:
        if changed:
            subprocess.run(['systemctl', 'disable', '--now', 'happynewmah-feishu-egress.service'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            restore_runtime(root, hc)
        else:
            try:
                current = hc.Controller(hc.load_config(str(base.CONFIG)))
                with current.locked():
                    rec = current.load(OWNER)
                    if not current.status(rec)['running']: current.dispatch({'op': 'start_user', 'user_id': OWNER})
                    base.restore_processes(current, OWNER, info['observations'])
            finally:
                base.run(['systemctl', 'start', 'happynewmah-runtime.service'])
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'activate', 'rollback'])
    parser.add_argument('release', type=Path)
    parser.add_argument('--image', default='local/happynewmah-feishu-candidate:20261104')
    args = parser.parse_args(); os.umask(0o077)
    if os.geteuid() != 0 or args.release.parent != Path('/opt/HappyNewMah/deployment-archives') or args.release.is_symlink():
        raise SystemExit('Invalid release location or identity')
    try:
        if args.phase == 'prepare': prepare(args.release, args.image)
        elif args.phase == 'activate': activate(args.release)
        else:
            base.run(['systemctl', 'stop', 'happynewmah-runtime.service']); restore_runtime(args.release, runtime_module())
    except Exception as error:
        print(json.dumps({'ok': False, 'errorType': type(error).__name__, 'code': getattr(error, 'code', 'RELEASE_FAILED')}))
        sys.exit(1)
