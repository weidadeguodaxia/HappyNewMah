#!/usr/bin/env python3
"""Replace every owned user runtime with the Codex-only image; retain all user data.

Run as root after tests/build. The private release directory retains stopped-data,
registry, installed-controller and database backups. Rollback recreates containers
with their previous image without restoring old data over subsequent user writes.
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
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
INSTALLED = Path('/usr/local/lib/happynewmah-runtime')
CONFIG = Path('/etc/happynewmah-runtime/config.json')
REGISTRY = Path('/var/lib/happynewmah-runtime')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def controller():
    spec = importlib.util.spec_from_file_location('retirement_controller', INSTALLED/'host_controller.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.Controller(module.load_config(str(CONFIG)))


def write(path, value):
    path.write_text(json.dumps(value, indent=2)); path.chmod(0o600)


def hashes(root):
    result = {}
    for folder in ('home', 'codex', 'workspaces'):
        path = root/folder
        if not path.exists(): continue
        for entry in path.rglob('*'):
            relative = str(entry.relative_to(root))
            if entry.is_symlink(): result[relative] = 'link:'+os.readlink(entry)
            elif entry.is_file():
                with entry.open('rb') as file:
                    result[relative] = hashlib.file_digest(file, 'sha256').hexdigest()
    return result


def require_native_compatible_image(db_path, image):
    """Refuse before stopping services if an old image cannot read new metadata."""
    if not db_path.exists():
        return
    with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'").fetchone()
        migrated = table and db.execute("SELECT 1 FROM schema_meta WHERE key='native_chat_version' AND value='1'").fetchone()
    if migrated:
        label = run(['docker', 'image', 'inspect', '--format', '{{index .Config.Labels "happynewmah.native-chat"}}', image],
                    capture_output=True, text=True).stdout.strip()
        if label != 'native-v1':
            raise RuntimeError('Native thread metadata requires a compatible recovery image; old runtime data must not overwrite new conversations.')


def require_recovery_compatible_images(users, service):
    """Check every tenant before rollback or direct restore mutates any state."""
    # Older images interpret every relative path below the old codex root.
    # Never silently run a new managed session in a different directory.
    for saved in users:
        rec = service.load(saved['owner'])
        db_path = Path(rec['storage_path'])/'codex/web-chat.sqlite3'
        require_native_compatible_image(db_path, saved['image'])
        if not db_path.exists(): continue
        with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
            columns = {r[1] for r in db.execute('PRAGMA table_info(sessions)')}
            managed = 'managed' in columns and db.execute('SELECT 1 FROM sessions WHERE managed=1 LIMIT 1').fetchone()
            lifecycle = 'status' in columns and db.execute("SELECT 1 FROM sessions WHERE status!='active' LIMIT 1").fetchone()
        if lifecycle:
            label = run(['docker','image','inspect','--format','{{index .Config.Labels "happynewmah.chat-sessions"}}',saved['image']],capture_output=True,text=True).stdout.strip()
            if label != 'sessions-v1':
                raise RuntimeError('Rollback requires a lifecycle-aware image after archiving or deleting sessions; retain current data and use a compatible recovery image.')
        if managed:
            label = run(['docker','image','inspect','--format','{{index .Config.Labels "happynewmah.workspaces"}}',saved['image']],capture_output=True,text=True).stdout.strip()
            if label != 'projects-v1':
                raise RuntimeError('Rollback requires a workspace-aware image after managed sessions have been created; retain current data and apply a compatible recovery image.')


def rollback(root):
    info = json.loads((root/'release.json').read_bytes())
    current = controller()
    require_recovery_compatible_images(info['users'], current)
    run(['systemctl','stop','happynewmah-runtime.service'])
    with current.locked():
        for saved in info['users']:
            rec = current.load(saved['owner'])
            if rec['state'] == 'ready': current.delete(rec, False)
    shutil.copyfile(root/'backup/runtime-config.json', CONFIG)
    for entry in (root/'backup/host-runtime').glob('*.py'):
        shutil.copyfile(entry, INSTALLED/entry.name)
    # Start a clean interpreter so all restored extension classes are reloaded.
    run([sys.executable, __file__, 'restore', str(root)])


def restore(root):
    info = json.loads((root/'release.json').read_bytes()); service = controller()
    with service.locked():
        # `restore` is an exposed entrypoint, not only a rollback subprocess.
        # Preflight the complete inventory before the first registry write.
        require_recovery_compatible_images(info['users'], service)
        for saved in info['users']:
            rec = service.load(saved['owner']); rec['image'] = saved['image']
            previous = json.loads((root/'backup/registry'/(saved['owner']+'.json')).read_bytes())
            rec['profiles'] = previous['profiles']; service.save(rec)
            if saved['state'] == 'retained': continue
            service.create(saved['owner'])
            if not saved['running']: service.dispatch({'op':'stop_user','user_id':saved['owner']})
    if info.get('feishuActive'): run(['systemctl','enable','--now','happynewmah-feishu-egress.service'])
    run(['systemctl','start','happynewmah-runtime.service'])


def activate(root, image):
    if (root/'release.json').exists(): raise RuntimeError('Release already prepared')
    root.mkdir(mode=0o700, parents=True, exist_ok=True); (root/'backup').mkdir(exist_ok=True)
    image_id = run(['docker','image','inspect','--format','{{.Id}}',image],capture_output=True,text=True).stdout.strip()
    run(['docker','exec','-u','lion','happynewmah-manager','managerctl','stop'],capture_output=True)
    run(['systemctl','stop','happynewmah-runtime.service'])
    service = controller()
    try:
        shutil.copyfile(CONFIG,root/'backup/runtime-config.json')
        if not (root/'backup/host-runtime').exists(): shutil.copytree(INSTALLED,root/'backup/host-runtime')
        shutil.copytree(REGISTRY,root/'backup/registry')
        with (root/'backup/platform.dump').open('wb') as output:
            run(['docker','exec','-u','postgres','happynewmah-postgresql','pg_dump','-Fc','--no-owner','--no-acl','-d','happynewmah'],stdout=output)
        (root/'backup/platform.dump').chmod(0o600)
        run(['docker','exec','-i','-u','postgres','happynewmah-postgresql','pg_restore','--list'],input=(root/'backup/platform.dump').read_bytes(),stdout=subprocess.DEVNULL)
        info = {'newImage':image_id,'feishuActive':subprocess.run(['systemctl','is-active','--quiet','happynewmah-feishu-egress.service']).returncode == 0,'users':[]}
        with service.locked():
            for path in sorted(REGISTRY.glob('*.json')):
                rec = service.load(path.stem)
                if rec['state'] not in ('ready','retained'): continue
                if rec.get('storage_backend') != 'bind': raise RuntimeError('Unsupported storage backend')
                service.owned(rec,'volume')
                obj = service.owned(rec,'container',allow_missing=True)
                version = service.dispatch({'op':'codex','user_id':rec['user_id'],'action':'status'})['codex'].get('version') if obj and obj['State']['Running'] else None
                info['users'].append({'codexVersion':version,'owner':rec['user_id'],'state':rec['state'],'image':rec['image'],'running':bool(obj and obj['State']['Running'])})
            write(root/'release.json',info)
            for saved in info['users']:
                rec = service.load(saved['owner'])
                if saved['running']: service.dispatch({'op':'stop_user','user_id':saved['owner']})
                saved['hashes'] = hashes(Path(rec['storage_path']))
                archive = root/'backup'/('runtime-'+saved['owner']+'.tar')
                run(['tar','--numeric-owner','--acls','--xattrs','-cpf',str(archive),'-C',str(Path(rec['storage_path']).parent),saved['owner']])
                archive.chmod(0o600)
                service.delete(service.load(saved['owner']),False)
                rec = service.load(saved['owner']); rec['image']=image_id
                # Legacy conservative profile state has no active process after retirement.
                for value in rec['profiles'].values(): value.update(running=False,enabled=False,uncertain=False)
                service.save(rec)
            write(root/'release.json',info)
        shutil.copyfile(PROJECT/'deployment/codex/host_codex.py',INSTALLED/'host_codex.py')
        shutil.copyfile(PROJECT/'deployment/codex/chat_contract.py',INSTALLED/'codex_chat_contract.py')
        shutil.copyfile(PROJECT/'deployment/codex/packages.py',INSTALLED/'codex_packages.py')
        source=(INSTALLED/'host_controller.py').read_text()
        for name in ('host_configuration','host_feishu','host_web_chat'):
            source=source.replace('\nimport '+name+'\n'+name+'.install(sys.modules[__name__])\n','\n')
        (INSTALLED/'host_controller.py').write_text(source)
        config=json.loads(CONFIG.read_bytes());config['image']=image_id;write(CONFIG,config)
        run([sys.executable,__file__,'recreate',str(root)])
        run(['systemctl','disable','--now','happynewmah-feishu-egress.service'],capture_output=True)
        run(['systemctl','start','happynewmah-runtime.service'])
        if (root/'candidate-dist').is_dir():
            # Publish the matching frontend only while the platform is stopped.
            shutil.copytree(root/'candidate-dist', PROJECT/'frontend/dist', dirs_exist_ok=True)
        run(['docker','exec','-u','lion','happynewmah-manager','managerctl','start'],capture_output=True)
        info['activated']=True;write(root/'release.json',info)
        print(json.dumps({'activated':True,'userContainers':len(info['users']),'image':image_id,'dataPreserved':True}))
    except Exception:
        # Preserve diagnostics and recovery materials; don't silently roll back application code.
        print('Activation failed; keep platform stopped and use rollback with this release directory.',file=sys.stderr)
        raise


def recreate(root):
    info=json.loads((root/'release.json').read_bytes());service=controller()
    with service.locked():
        for saved in info['users']:
            rec=service.load(saved['owner'])
            if hashes(Path(rec['storage_path'])) != saved['hashes']: raise RuntimeError('Stopped data changed')
            if saved['state'] == 'retained': continue
            service.create(saved['owner'])
            if saved.get('codexVersion') and not (Path(rec['storage_path'])/'codex/current/bin/codex').is_file():
                import uuid
                # Wait only for the control socket; installation is performed once.
                deadline = time.monotonic()+30
                while True:
                    try:
                        service.dispatch({'op':'codex','user_id':saved['owner'],'action':'status'}); break
                    except Exception:
                        if time.monotonic() >= deadline: raise
                        time.sleep(.5)
                service.dispatch({'op':'codex','user_id':saved['owner'],'action':'upgrade','operation_id':str(uuid.uuid4()),'version':saved['codexVersion']})
            if not saved['running']: service.dispatch({'op':'stop_user','user_id':saved['owner']})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['activate','recreate','rollback','restore'])
    parser.add_argument('release',type=Path)
    parser.add_argument('--image',default='local/happynewmah-codex-minimal:20261105')
    args=parser.parse_args();os.umask(0o077)
    if os.geteuid()!=0 or args.release.parent!=PROJECT.parent/'deployment-archives' or args.release.is_symlink(): raise SystemExit('Invalid release location or identity')
    if args.phase=='activate': activate(args.release,args.image)
    elif args.phase=='recreate': recreate(args.release)
    elif args.phase=='restore': restore(args.release)
    else: rollback(args.release)
