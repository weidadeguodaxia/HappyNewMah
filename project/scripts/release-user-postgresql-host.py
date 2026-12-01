#!/usr/bin/env python3
"""Deploy per-environment databases using the existing broker/manager entrypoints.

No platform migration. Back up stopped user data and platform DB before rebuild.
Rollback keeps current runtime and PostgreSQL data; never restores old DB writes.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
INSTALLED = Path('/usr/local/lib/happynewmah-runtime')
CONFIG = Path('/etc/happynewmah-runtime/config.json')
PGCONFIG = CONFIG.with_name('postgresql.json')
REGISTRY = Path('/var/lib/happynewmah-runtime')
spec = importlib.util.spec_from_file_location('existing_release', PROJECT/'scripts/release-hermes-retirement-host.py')
base = importlib.util.module_from_spec(spec); spec.loader.exec_module(base)
run, write, controller, hashes = base.run, base.write, base.controller, base.hashes


def platform(action):
    run(['docker','exec','-u','lion','happynewmah-manager','managerctl',action], capture_output=True)


def activate(root):
    if (root/'release.json').exists() or PGCONFIG.exists():
        raise RuntimeError('Already prepared; inspect recovery materials before retry')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = root/'backup'; backup.mkdir(mode=0o700)
    image = run(['docker','image','inspect','--format','{{.Id}}','local/happynewmah-user-database:20261106'],capture_output=True,text=True).stdout.strip()
    pgimage = run(['docker','image','inspect','--format','{{.Id}}','local/happynewmah-user-postgresql:20261106'],capture_output=True,text=True).stdout.strip()
    proof=json.loads((root/'isolated-verification.json').read_bytes())
    if proof.get('cleanupErrors') or len(proof.get('checks', [])) != 6:
        raise RuntimeError('Real isolated verification must pass before release')
    preflight = controller()
    with preflight.locked():
        for path in sorted(REGISTRY.glob('*.json')):
            if preflight.load(path.stem)['state'] not in ('ready', 'retained', 'purged'):
                raise RuntimeError('Unreconciled runtime blocks release')
    platform('stop'); run(['systemctl','stop','happynewmah-runtime.service'])
    service = controller()
    shutil.copytree(INSTALLED, backup/'host-runtime')
    shutil.copyfile(CONFIG, backup/'runtime-config.json')
    shutil.copytree(REGISTRY, backup/'registry')
    # The pre-change backend snapshot was compared against current source: only
    # this release's database projection differs. No unrelated edits are reverted.
    previous = PROJECT.parent/'deployment-archives/user-resources-20261106/backup/candidate-backend/codex.py'
    shutil.copyfile(previous, backup/'codex.py.before')
    shared = (PROJECT/'codex/AGENTS.md').read_text()
    (backup/'AGENTS.md.before').write_text('\n'.join(line for line in shared.split('\n') if not line.startswith('- 本用户环境配备独立 PostgreSQL。')))
    with (backup/'platform.dump').open('wb') as output:
        run(['docker','exec','-u','postgres','happynewmah-postgresql','pg_dump','-Fc','--no-owner','--no-acl','-d','happynewmah'],stdout=output)
    run(['docker','exec','-i','-u','postgres','happynewmah-postgresql','pg_restore','--list'],
        input=(backup/'platform.dump').read_bytes(), stdout=subprocess.DEVNULL)
    info = {'image':image, 'postgresqlImage':pgimage, 'users':[], 'activated':False}
    with service.locked():
        for path in sorted(REGISTRY.glob('*.json')):
            rec = service.load(path.stem)
            if rec['state'] == 'purged':
                continue
            if rec['state'] not in ('ready','retained'):
                raise RuntimeError('Unreconciled runtime blocks release')
            service.owned(rec,'volume')
            obj = service.owned(rec,'container',allow_missing=True)
            info['users'].append({'owner':rec['user_id'], 'state':rec['state'], 'image':rec['image'],
                                  'running':bool(obj and obj['State']['Running'])})
        write(root/'release.json',info)
        for saved in info['users']:
            owner=saved['owner'];rec=service.load(owner)
            if saved['running']:service.dispatch({'op':'stop_user','user_id':owner})
            saved['hashes']=hashes(Path(rec['storage_path']))
            archive=backup/('runtime-'+owner+'.tar')
            run(['tar','--numeric-owner','--acls','--xattrs','-cpf',str(archive),'-C',str(Path(rec['storage_path']).parent),owner])
            service.delete(service.load(owner),False)
            rec=service.load(owner);rec['image']=image;service.save(rec)
            write(root/'release.json',info)
    shutil.copyfile(PROJECT.parent/'docker/controller/host_controller.py',INSTALLED/'host_controller.py')
    for name in ('host_postgresql.py','README.assistant.md'):
        shutil.copyfile(PROJECT/'deployment/postgresql'/name, INSTALLED/name)
        (INSTALLED/name).chmod(0o644)
    write(PGCONFIG, {'enabled':True,'image':pgimage})
    config=json.loads(CONFIG.read_bytes());config['image']=image;write(CONFIG,config)
    # Fresh interpreter loads the newly installed root-owned modules.
    run([sys.executable,__file__,'recreate',str(root)])
    run(['systemctl','start','happynewmah-runtime.service'])
    platform('start')
    info=json.loads((root/'release.json').read_bytes());info['activated']=True;write(root/'release.json',info)
    print(json.dumps({'activated':True,'environments':len(info['users']),'databasePerEnvironment':True,'dataPreserved':True}))


def recreate(root, rollback=False):
    info=json.loads((root/'release.json').read_bytes());service=controller()
    with service.locked():
        for saved in info['users']:
            rec=service.load(saved['owner'])
            if not rollback and hashes(Path(rec['storage_path'])) != saved['hashes']:
                raise RuntimeError('Stopped runtime data changed')
            if rollback:
                rec['image']=saved['image'];service.save(rec)
            if saved['state']=='retained': continue
            service.create(saved['owner'])
            if not saved['running']:service.dispatch({'op':'stop_user','user_id':saved['owner']})


def rollback(root):
    info=json.loads((root/'release.json').read_bytes())
    platform('stop');run(['systemctl','stop','happynewmah-runtime.service'])
    service=controller()
    with service.locked():
        for saved in info['users']:
            rec=service.load(saved['owner'])
            if rec['state']=='ready':service.delete(rec,False)
    for source in (root/'backup/host-runtime').iterdir():
        if source.is_file():shutil.copyfile(source,INSTALLED/source.name)
    shutil.copyfile(root/'backup/runtime-config.json',CONFIG)
    # PG disks and credentials remain retained. Old controller doesn't mount them.
    if PGCONFIG.exists():PGCONFIG.unlink()
    shutil.copyfile(root/'backup/codex.py.before',PROJECT/'backend/codex.py')
    shutil.copyfile(root/'backup/AGENTS.md.before',PROJECT/'codex/AGENTS.md')
    run([sys.executable,__file__,'restore',str(root)])
    run(['systemctl','start','happynewmah-runtime.service']);platform('start')
    print(json.dumps({'rolledBack':True,'postgresqlDataRetained':True}))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['activate','recreate','rollback','restore'])
    parser.add_argument('release',type=Path)
    args=parser.parse_args();os.umask(0o077)
    if os.geteuid()!=0 or args.release.parent != PROJECT.parent/'deployment-archives' or args.release.is_symlink():
        raise SystemExit('Invalid release directory or identity')
    if args.phase=='activate':activate(args.release)
    elif args.phase=='rollback':rollback(args.release)
    else:recreate(args.release,rollback=args.phase=='restore')
