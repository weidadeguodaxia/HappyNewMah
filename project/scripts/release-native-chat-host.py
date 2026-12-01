#!/usr/bin/env python3
"""Publish a verified frozen native-thread candidate, preserving stopped data.

Prepare a private candidate snapshot before building/testing it. Bind the exact
snapshot, frontend and image to verification.json; activate never publishes live
unverified sources. Recovery resumes per-user phases without restoring old data.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('native_release_base', PROJECT/'scripts/release-hermes-retirement-host.py')
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
run = base.run
HOST_FILES = {
    'personalization_contract.py': 'codex_personalization_contract.py',
    'host_codex.py': 'host_codex.py',
    'chat_contract.py': 'codex_chat_contract.py',
    'packages.py': 'codex_packages.py',
    'approved_versions.py': 'codex_approved_versions.py',
    'approved-versions.json': 'approved-versions.json',
}
SOURCE_DIRS = ('backend', 'deployment/codex', 'migrations', 'codex', 'frontend/src')
PROOF_KEYS = ('testsPassed', 'buildPassed', 'realNativePassed', 'approvedVersionsVerified')


def file_digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def manager(action):
    run(['docker', 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', action], capture_output=True)


def inventory(service):
    users = []
    with service.locked():
        for path in sorted(base.REGISTRY.glob('*.json')):
            rec = service.load(path.stem)
            if rec['state'] == 'purged':
                continue
            if rec['state'] not in ('ready', 'retained'):
                raise RuntimeError('Unreconciled registration blocks release')
            service.owned(rec, 'volume')
            obj = service.owned(rec, 'container', allow_missing=True)
            running = bool(obj and obj['State']['Running'])
            version = None
            installed = False
            if running:
                status = service.dispatch({'op': 'codex', 'user_id': rec['user_id'], 'action': 'status'})['codex']
                installed = bool(status.get('installed'))
                version = status.get('version')
                if installed:
                    if not status.get('running'):
                        raise RuntimeError('Installed but stopped Codex needs reconciliation before release')
                    chat = service.dispatch({'op': 'codex_chat', 'user_id': rec['user_id'], 'chat': {'action': 'list', 'offset': 0}})['chat']
                    if not chat.get('ok') or chat.get('activeRun'):
                        raise RuntimeError('Active or unconfirmed chat blocks release')
            users.append({'owner': rec['user_id'], 'state': rec['state'], 'image': rec['image'],
                          'running': running, 'codexInstalled': installed, 'codexVersion': version, 'phase': 'pending'})
    return users


def atomic(source, target, mode=0o644):
    target = Path(target)
    temporary = target.with_name('.' + target.name + '.native-release')
    with temporary.open('wb') as output:
        output.write(Path(source).read_bytes())
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(mode)
    temporary.replace(target)


def save(root, info):
    temporary = root/'.release.json.tmp'
    with temporary.open('w') as output:
        json.dump(info, output, indent=2)
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(0o600)
    temporary.replace(root/'release.json')


def tree_digest(root):
    result = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if '__pycache__' in path.parts or path.suffix == '.pyc':
            continue
        relative = str(path.relative_to(root)).encode()
        if path.is_symlink():
            raise RuntimeError('Candidate contains a symlink')
        if path.is_file():
            result.update(relative + b'\0')
            with path.open('rb') as source:
                result.update(hashlib.file_digest(source, 'sha256').digest())
    return result.hexdigest()


def database_hashes(root):
    result = {}
    for path in sorted((root/'data').rglob('*')):
        if path.is_file():
            with path.open('rb') as source:
                result[str(path.relative_to(root))] = hashlib.file_digest(source, 'sha256').hexdigest()
    return result


def require_matching_live_source(root):
    # Fail before shutdown if any source was changed or added after freezing.
    # The large diagnostic native package is not a runtime image build input.
    for folder in SOURCE_DIRS:
        frozen = root/'candidate-source'/folder
        def files(directory):
            if any(p.is_symlink() for p in directory.rglob('*')):
                raise RuntimeError('Candidate or live source contains a symlink')
            return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob('*')
                    if p.is_file() and '__pycache__' not in p.parts and 'codex-native' not in p.parts and p.suffix != '.pyc'}
        if files(frozen) != files(PROJECT/folder):
            raise RuntimeError('Live source differs from verified candidate')


def prepare(root, candidate):
    if (root/'candidate-source').exists() or (root/'release.json').exists():
        raise RuntimeError('Candidate already frozen')
    for folder in SOURCE_DIRS:
        shutil.copytree(PROJECT/folder, root/'candidate-source'/folder,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', 'codex-native'))
    shutil.copytree(candidate, root/'candidate-dist')
    print(json.dumps({'sourceDigest': tree_digest(root/'candidate-source'),
                      'frontendDigest': tree_digest(root/'candidate-dist')}))


def verified_image(root, image_tag):
    proof = json.loads((root/'verification.json').read_text())
    if not all(proof.get(key) is True for key in PROOF_KEYS):
        raise RuntimeError('Necessary candidate verification is incomplete')
    if proof.get('sourceDigest') != tree_digest(root/'candidate-source') or proof.get('frontendDigest') != tree_digest(root/'candidate-dist'):
        raise RuntimeError('Candidate changed since verification')
    if proof.get('releaseScriptDigest') != file_digest(__file__):
        raise RuntimeError('Release procedure changed since verification')
    inspected = json.loads(run(['docker', 'image', 'inspect', image_tag], capture_output=True, text=True).stdout)[0]
    if inspected['Config'].get('Labels', {}).get('happynewmah.native-chat') != 'native-v1':
        raise RuntimeError('Candidate image lacks native-thread compatibility')
    if proof.get('imageId') != inspected['Id']:
        raise RuntimeError('Candidate image changed since verification')
    return inspected['Id']


def preflight(root, image_tag):
    if os.geteuid() != 0 or root.is_symlink() or root.parent != PROJECT.parent/'deployment-archives':
        raise RuntimeError('Invalid release identity/location')
    if (root/'release.json').exists():
        raise RuntimeError('Release already attempted; use resume with the saved phase')
    for path in (root/'backup/source/backend/app.py', root/'backup/frontend-dist/index.html', root/'candidate-dist/index.html'):
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('Pre-edit recovery material or candidate missing')
    require_matching_live_source(root)
    return verified_image(root, image_tag)


def recreate(root):
    info = json.loads((root/'release.json').read_text())
    verified_image(root, info['image'])
    service = base.controller()
    for saved in info['users']:
        if saved['phase'] in ('migrated', 'deferred'):
            rec = service.load(saved['owner'])
            obj = service.owned(rec, 'container', allow_missing=True)
            if rec['image'] != info['image'] or (saved['running'] and (not obj or not obj['State']['Running'] or obj['Image'] != info['image'])):
                raise RuntimeError('Completed user phase no longer matches actual environment')
            if not saved['running'] and obj and obj['State']['Running']:
                raise RuntimeError('Deferred user unexpectedly running')
            continue
        with service.locked():
            rec = service.load(saved['owner'])
            if rec['image'] != info['image']:
                raise RuntimeError('Registered image differs from frozen release')
            if saved['phase'] == 'pending':
                if base.hashes(Path(rec['storage_path'])) != saved['hashes']:
                    raise RuntimeError('Stopped user files changed before recreation')
                # Never start an originally stopped workload just to migrate it.
                # initialize completes bounded migration on its next explicit start.
                saved['phase'] = 'creating' if saved['running'] else 'deferred'
                save(root, info)
            if saved['phase'] == 'deferred':
                continue
            if saved['phase'] == 'creating':
                if rec['state'] not in ('retained', 'ready'):
                    raise RuntimeError('Partial container creation needs explicit controller reconciliation')
                service.create(saved['owner'])
                rec = service.load(saved['owner'])
                obj = service.owned(rec, 'container')
                if obj['Image'] != info['image'] or not obj['State']['Running']:
                    raise RuntimeError('Created environment does not match candidate')
                saved['phase'] = 'migrating'
                save(root, info)
        if saved.get('codexInstalled') is False:
            saved['phase'] = 'deferred'
            saved['deferredReason'] = 'not_initialized'
            save(root, info)
            continue
        deadline = time.monotonic() + 40
        while True:
            try:
                status = service.dispatch({'op': 'codex', 'user_id': saved['owner'], 'action': 'status'})['codex']
                if status.get('running'):
                    break
            except Exception:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError('Recreated Codex did not become ready')
            time.sleep(.5)
        if status.get('version') != saved['codexVersion']:
            raise RuntimeError('Recreation changed an existing Codex version')
        for _ in range(10000):
            result = service.dispatch({'op': 'codex_chat', 'user_id': saved['owner'],
                                       'chat': {'action': 'migrate_native'}})['chat']
            if result.get('ok') is not True:
                raise RuntimeError('Native metadata migration needs reconciliation')
            if result.get('done') is True:
                break
        else:
            raise RuntimeError('Native metadata migration exceeded its batch bound')
        saved['phase'] = 'migrated'
        save(root, info)
    info['nativeMigrationCompleted'] = all(user['phase'] == 'migrated' for user in info['users'])
    info['deferredUsers'] = [user['owner'] for user in info['users'] if user['phase'] == 'deferred']
    info['stage'] = 'runtime_ready'
    save(root, info)


def publish(root):
    info = json.loads((root/'release.json').read_text())
    verified_image(root, info['image'])
    require_matching_live_source(root)
    if info['stage'] in ('backing_up', 'backed_up', 'installing'):
        # The old runtime socket is required to stop/delete containers safely.
        # It stays online through consistent backups and user-container removal.
        service = base.controller()
        if info['stage'] == 'backing_up':
            with service.locked():
                for saved in info['users']:
                    rec = service.load(saved['owner'])
                    if saved['running'] and rec['state'] == 'ready':
                        obj = service.owned(rec, 'container', allow_missing=True)
                        if obj and obj['State']['Running']:
                            service.dispatch({'op': 'stop_user', 'user_id': saved['owner']})
                    path = Path(rec['storage_path'])
                    if saved.get('hashes') and base.hashes(path) != saved['hashes']:
                        raise RuntimeError('Stopped runtime data changed during backup recovery')
                    saved['hashes'] = base.hashes(path)
                    archive = root/'backup'/f"runtime-{saved['owner']}.tar"
                    run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(archive), '-C', str(path.parent), saved['owner']])
                    if base.hashes(path) != saved['hashes']:
                        raise RuntimeError('Runtime changed while backing up')
                    pg = Path('/opt/HappyNewMah-user-postgresql')/saved['owner']
                    if pg.is_dir():
                        service.databases().stop(saved['owner'])
                        saved['databaseFileHashes'] = database_hashes(pg)
                        run(['tar', '--numeric-owner', '--acls', '--xattrs', '--exclude=./data.ext4', '--exclude=./socket',
                             '-cpf', str(root/'backup'/f"postgresql-{saved['owner']}.tar"), '-C', str(pg), '.'])
                        if database_hashes(pg) != saved['databaseFileHashes']:
                            raise RuntimeError('Stopped user database files changed')
                    save(root, info)
            info['stage'] = 'backed_up'
            save(root, info)
        if info['stage'] == 'backed_up':
            with service.locked():
                for saved in info['users']:
                    rec = service.load(saved['owner'])
                    if base.hashes(Path(rec['storage_path'])) != saved['hashes']:
                        raise RuntimeError('Runtime changed after verified backup')
                    if rec['state'] == 'ready':
                        service.delete(rec, False)
                    rec = service.load(saved['owner'])
                    rec['image'] = info['image']
                    service.save(rec)
            info['stage'] = 'installing'
            save(root, info)
        if info['stage'] == 'installing':
            active = subprocess.run(['systemctl', 'is-active', '--quiet', 'happynewmah-runtime.service']).returncode == 0
            if active:
                run(['systemctl', 'stop', 'happynewmah-runtime.service'])
            for source, destination in HOST_FILES.items():
                atomic(root/'candidate-source/deployment/codex'/source, base.INSTALLED/destination)
            config = json.loads(base.CONFIG.read_text())
            config['image'] = info['image']
            base.write(base.CONFIG, config)
            info['stage'] = 'recreating'
            save(root, info)
    if info['stage'] == 'recreating':
        # Reload the newly installed root-owned contract before user operations.
        run(['systemctl', 'start', 'happynewmah-runtime.service'])
        # Fresh interpreter loads the newly installed host contract.
        run([sys.executable, __file__, 'recreate', str(root)])
        info = json.loads((root/'release.json').read_text())
    if info['stage'] != 'runtime_ready':
        raise RuntimeError('Earlier backup/detach stage needs explicit reconciliation; no old data will be restored')
    run(['docker', 'exec', '-u', 'lion', '-w', '/workspace/HappyNewMah',
         '-e', 'HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env', 'happynewmah-manager',
         '.venv/bin/python', '-m', 'backend.cli', 'migrate'], capture_output=True)
    candidate = root/'candidate-dist'
    shutil.copytree(candidate/'assets', PROJECT/'frontend/dist/assets', dirs_exist_ok=True)
    for path in (PROJECT/'frontend/dist/assets').iterdir():
        if path.is_file():
            path.chmod(0o644)
    atomic(candidate/'index.html', PROJECT/'frontend/dist/index.html')
    run(['systemctl', 'start', 'happynewmah-runtime.service'])
    manager('start')
    info.update(activated=True, stage='awaiting_production_verification', failed=False)
    save(root, info)
    print(json.dumps({'activated': True, 'migratedUsers': sum(user['phase'] == 'migrated' for user in info['users']),
                      'deferredUsers': len(info['deferredUsers']), 'userDataPreserved': True}))


def activate(root, image_tag):
    image = preflight(root, image_tag)
    inventory(base.controller())
    backup = root/'backup'
    info = {'activated': False, 'image': image, 'stage': 'stopping', 'nativeMigrationCompleted': False,
            'migration': '016_codex_protocol.sql', 'users': []}
    save(root, info)
    try:
        manager('stop')
        service = base.controller()
        info['users'] = inventory(service)
        info['stage'] = 'backing_up'
        save(root, info)
        if not (backup/'host-runtime').exists():
            shutil.copytree(base.INSTALLED, backup/'host-runtime')
        if not (backup/'host-config').exists():
            shutil.copytree(base.CONFIG.parent, backup/'host-config')
        if not (backup/'registry').exists():
            shutil.copytree(base.REGISTRY, backup/'registry')
        shutil.copy2(base.CONFIG, backup/'runtime-config.json')
        with (backup/'platform.dump').open('wb') as output:
            run(['docker', 'exec', '-u', 'postgres', 'happynewmah-postgresql', 'pg_dump', '-Fc',
                 '--no-owner', '--no-acl', '-d', 'happynewmah'], stdout=output)
        with (backup/'platform.dump').open('rb') as source:
            run(['docker', 'exec', '-i', '-u', 'postgres', 'happynewmah-postgresql', 'pg_restore', '--list'],
                stdin=source, stdout=subprocess.DEVNULL)
        with service.locked():
            for saved in info['users']:
                rec = service.load(saved['owner'])
                if saved['running']:
                    service.dispatch({'op': 'stop_user', 'user_id': saved['owner']})
                saved['hashes'] = base.hashes(Path(rec['storage_path']))
                run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(backup/f"runtime-{saved['owner']}.tar"),
                     '-C', str(Path(rec['storage_path']).parent), saved['owner']])
                if base.hashes(Path(rec['storage_path'])) != saved['hashes']:
                    raise RuntimeError('Runtime changed while backing up')
                pg = Path('/opt/HappyNewMah-user-postgresql')/saved['owner']
                if pg.is_dir():
                    service.databases().stop(saved['owner'])
                    saved['databaseFileHashes'] = database_hashes(pg)
                    run(['tar', '--numeric-owner', '--acls', '--xattrs', '--exclude=./data.ext4', '--exclude=./socket',
                         '-cpf', str(backup/f"postgresql-{saved['owner']}.tar"), '-C', str(pg), '.'])
                    if database_hashes(pg) != saved['databaseFileHashes']:
                        raise RuntimeError('Stopped user database files changed')
        info['stage'] = 'backed_up'
        save(root, info)
        publish(root)
    except Exception:
        # Do not overwrite checkpoints written by a successfully migrated user.
        info = json.loads((root/'release.json').read_text())
        info['failed'] = True
        save(root, info)
        print('Activation needs recovery from its private phase using compatible materials; no old data was restored.', file=sys.stderr)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['prepare', 'activate', 'recreate', 'resume'])
    parser.add_argument('release', type=Path)
    parser.add_argument('--image', default='local/happynewmah-native-chat:20261108')
    parser.add_argument('--candidate', type=Path, default=PROJECT/'frontend/.dist-native-candidate')
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() != 0 or args.release.parent != PROJECT.parent/'deployment-archives' or args.release.is_symlink():
        raise SystemExit('Invalid release location or identity')
    if args.phase == 'prepare':
        prepare(args.release, args.candidate)
    elif args.phase == 'recreate':
        recreate(args.release)
    elif args.phase == 'resume':
        publish(args.release)
    else:
        activate(args.release, args.image)
