#!/usr/bin/env python3
"""Publish session lifecycle support using the existing retain-data controller.

Stopped user data, user PostgreSQL files, platform DB, code, registry, controller
and prior image IDs remain in a root-only release directory. Never restore old
database/runtime archives over new conversations. Rollback after lifecycle writes
requires an image/backend which understands archived/deleted session states.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('sessions_release_base', PROJECT/'scripts/release-hermes-retirement-host.py')
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
run = base.run


def manager(action):
    run(['docker', 'exec', 'happynewmah-manager', 'managerctl', action], capture_output=True)


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def database_hashes(root):
    return {str(p.relative_to(root)): digest(p) for p in sorted((root/'data').rglob('*')) if p.is_file()}


def inventory(service):
    users = []
    with service.locked():
        for path in sorted(base.REGISTRY.glob('*.json')):
            rec = service.load(path.stem)
            if rec['state'] == 'purged':
                continue
            if rec['state'] not in ('ready', 'retained'):
                raise RuntimeError('Unreconciled runtime blocks release')
            service.owned(rec, 'volume')
            obj = service.owned(rec, 'container', allow_missing=True)
            running = bool(obj and obj['State']['Running'])
            if running:
                chat = service.dispatch({'op': 'codex_chat', 'user_id': rec['user_id'], 'chat': {'action': 'list', 'offset': 0}})['chat']
                if not chat.get('ok') or chat.get('activeRun'):
                    raise RuntimeError('Active or unconfirmed chat blocks release')
            users.append({'owner': rec['user_id'], 'state': rec['state'], 'image': rec['image'], 'running': running})
    return users


def restore(root, info):
    backup = root/'backup'
    service = base.controller()
    # Older images ignore lifecycle states and would expose deleted conversations.
    for saved in info['users']:
        rec = service.load(saved['owner'])
        path = Path(rec['storage_path'])/'codex/web-chat.sqlite3'
        base.require_native_compatible_image(path, saved['image'])
        if path.exists():
            with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
                columns = {r[1] for r in db.execute('PRAGMA table_info(sessions)')}
                changed = 'status' in columns and db.execute("SELECT 1 FROM sessions WHERE status!='active' LIMIT 1").fetchone()
            if changed:
                label = run(['docker', 'image', 'inspect', '--format', '{{index .Config.Labels "happynewmah.chat-sessions"}}', saved['image']], capture_output=True, text=True).stdout.strip()
                if label != 'sessions-v1':
                    raise RuntimeError('Lifecycle writes require a compatible recovery image; refusing unsafe rollback')
    with service.locked():
        for saved in info['users']:
            rec = service.load(saved['owner'])
            if rec['image'] != saved['image']:
                if rec['state'] == 'ready':
                    service.delete(rec, False)
                rec = service.load(saved['owner'])
                rec['image'] = saved['image']
                service.save(rec)
            if saved['state'] == 'ready' and rec['state'] != 'ready':
                service.create(saved['owner'])
            if saved['state'] == 'ready':
                service.dispatch({'op': 'start_user' if saved['running'] else 'stop_user', 'user_id': saved['owner']})
    shutil.copy2(backup/'runtime-config.json', base.CONFIG)
    shutil.copy2(backup/'host-runtime/codex_chat_contract.py', base.INSTALLED/'codex_chat_contract.py')
    shutil.copy2(backup/'backend/chat.py', PROJECT/'backend/chat.py')
    shutil.copy2(backup/'frontend-dist/index.html', PROJECT/'frontend/dist/index.html')
    info['rolledBack'] = True
    base.write(root/'release.json', info)


def activate(root, image_tag, candidate):
    backup = root/'backup'
    if (root/'release.json').exists() or root.is_symlink():
        raise RuntimeError('Release already attempted or unsafe release location')
    for source in [backup/'backend/chat.py', backup/'frontend-dist/index.html', candidate/'index.html']:
        if not source.is_file() or source.is_symlink():
            raise RuntimeError('Pre-edit recovery material or candidate missing')
    image = run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image_tag], capture_output=True, text=True).stdout.strip()
    label = run(['docker', 'image', 'inspect', '--format', '{{index .Config.Labels "happynewmah.chat-sessions"}}', image], capture_output=True, text=True).stdout.strip()
    if label != 'sessions-v1':
        raise RuntimeError('Image lacks lifecycle support')
    inventory(base.controller())
    info = None
    manager('stop')
    run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    try:
        service = base.controller()
        users = inventory(service)
        shutil.copytree(base.INSTALLED, backup/'host-runtime')
        shutil.copytree(base.REGISTRY, backup/'registry')
        shutil.copy2(base.CONFIG, backup/'runtime-config.json')
        shutil.copytree(candidate, root/'candidate-dist')
        for relative in ['backend/chat.py', 'deployment/codex/chat_contract.py', 'deployment/codex/runtime_codex_chat.py']:
            target = root/'candidate-source'/relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(PROJECT/relative, target)
        with (backup/'platform.dump').open('wb') as output:
            run(['docker', 'exec', '-u', 'postgres', 'happynewmah-postgresql', 'pg_dump', '-Fc', '--no-owner', '--no-acl', '-d', 'happynewmah'], stdout=output)
        run(['docker', 'exec', '-i', '-u', 'postgres', 'happynewmah-postgresql', 'pg_restore', '--list'], input=(backup/'platform.dump').read_bytes(), stdout=subprocess.DEVNULL)
        info = {'image': image, 'users': users, 'activated': False, 'platformMigration': False, 'sqliteMigration': 'sessions.status default active'}
        base.write(root/'release.json', info)
        with service.locked():
            for saved in users:
                owner = saved['owner']
                rec = service.load(owner)
                if saved['running']:
                    service.dispatch({'op': 'stop_user', 'user_id': owner})
                saved['hashes'] = base.hashes(Path(rec['storage_path']))
                run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cpf', str(backup/f'runtime-{owner}.tar'), '-C', str(Path(rec['storage_path']).parent), owner])
                pg = Path('/opt/HappyNewMah-user-postgresql')/owner
                if pg.is_dir():
                    service.databases().stop(owner)
                    before = database_hashes(pg)
                    # The mounted ext4 journal changes its backing image even
                    # when PostgreSQL is stopped; archive stable files instead.
                    run(['tar', '--numeric-owner', '--acls', '--xattrs', '--exclude=./data.ext4', '--exclude=./socket', '-cpf', str(backup/f'postgresql-{owner}.tar'), '-C', str(pg), '.'])
                    if database_hashes(pg) != before:
                        raise RuntimeError('Stopped PostgreSQL files changed')
                    saved['databaseFileHashes'] = before
                base.write(root/'release.json', info)
            for saved in users:
                rec = service.load(saved['owner'])
                if base.hashes(Path(rec['storage_path'])) != saved['hashes']:
                    raise RuntimeError('Stopped user files changed')
                service.delete(rec, False)
                rec = service.load(saved['owner'])
                rec['image'] = image
                service.save(rec)
                if saved['state'] == 'ready':
                    service.create(saved['owner'])
                    if not saved['running']:
                        service.dispatch({'op': 'stop_user', 'user_id': saved['owner']})
        shutil.copy2(PROJECT/'deployment/codex/chat_contract.py', base.INSTALLED/'codex_chat_contract.py')
        (base.INSTALLED/'codex_chat_contract.py').chmod(0o644)
        config = json.loads(base.CONFIG.read_bytes())
        config['image'] = image
        base.write(base.CONFIG, config)
        dist = PROJECT/'frontend/dist'
        shutil.copytree(candidate/'assets', dist/'assets', dirs_exist_ok=True)
        for file in (dist/'assets').iterdir():
            if file.is_file():
                file.chmod(0o644)
        shutil.copy2(candidate/'index.html', dist/'index.html.next')
        (dist/'index.html.next').chmod(0o644)
        (dist/'index.html.next').replace(dist/'index.html')
        info['activated'] = True
        base.write(root/'release.json', info)
    except Exception:
        if info:
            restore(root, info)
        raise
    finally:
        run(['systemctl', 'start', 'happynewmah-runtime.service'])
        manager('start')
    print(json.dumps({'activated': True, 'userEnvironments': len(users), 'userDataPreserved': True, 'platformMigration': False}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release', type=Path)
    parser.add_argument('--image', default='local/happynewmah-chat-sessions:20261107')
    parser.add_argument('--candidate', type=Path, default=Path('/tmp/hm-chat-sessions-candidate'))
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() != 0 or args.release.parent != PROJECT.parent/'deployment-archives':
        raise SystemExit('Invalid release identity/location')
    activate(args.release, args.image, args.candidate)
