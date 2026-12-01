#!/usr/bin/env python3
"""Activate the chat extension with stopped-runtime backup and retain-data rollback."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_base', PROJECT/'scripts/release-profile-configuration-host.py')
base = importlib.util.module_from_spec(spec); spec.loader.exec_module(base)
INSTALLED = base.INSTALLED


def controller_module():
    sys.path.insert(0, str(INSTALLED))
    import host_controller
    return host_controller


def prepare(root, image):
    root.mkdir(mode=0o700); (root/'backup').mkdir(mode=0o700)
    hc = controller_module(); controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    with controller.locked():
        records = [controller.load(p.stem) for p in Path(controller.config['registry']).glob('*.json')]
        active = [r for r in records if r['state'] not in ('purged','retained')]
        if len(active) != 1 or active[0]['user_id'] != base.EXPECTED_OWNER:
            raise RuntimeError('Runtime inventory changed')
        rec = active[0]
        if rec['state'] != 'ready' or not controller.status(rec)['running']:
            raise RuntimeError('Expected active runtime')
        digest = base.run([*base.DOCKER,'image','inspect','--format','{{.Id}}',image]).decode().strip()
        info = {'owner':rec['user_id'],'oldImage':rec['image'],'newImage':digest,'container':rec['container_id'],
                'observations':base.observe(controller,rec),'hashes':base.file_hashes(controller,rec)}
        shutil.copyfile(base.CONFIG,root/'backup/config.json')
        shutil.copyfile(INSTALLED/'host_controller.py',root/'backup/host_controller.py')
        shutil.copytree(Path(controller.config['registry']),root/'backup/registry')
    for name in ('host_web_chat.py','chat_contract.py'):
        if (INSTALLED/name).exists():shutil.copyfile(INSTALLED/name,root/'backup'/name)
    shutil.copytree(PROJECT/'backend',root/'backup/backend')
    shutil.copytree(PROJECT/'frontend/dist',root/'backup/frontend-dist')
    base.write_private(root/'release.json',json.dumps(info).encode())
    print(json.dumps({'phase':'prepared','candidateImage':digest,'runtimeChanged':False}))


def rollback(root):
    info = json.loads((root/'release.json').read_bytes())
    base.run(['systemctl','stop','happynewmah-runtime.service'])
    hc = controller_module(); controller = hc.Controller(hc.load_config(str(base.CONFIG)))
    with controller.locked():
        rec=controller.load(info['owner'])
        if rec.get('container_id'): controller.delete(rec,False)
        rec=controller.load(info['owner']);rec['image']=info['oldImage'];controller.save(rec)
        base.write_private(base.CONFIG,(root/'backup/config.json').read_bytes())
        base.write_private(INSTALLED/'host_controller.py',(root/'backup/host_controller.py').read_bytes(),0o644)
        for name in ('host_web_chat.py','chat_contract.py'):
            if (root/'backup'/name).exists():base.write_private(INSTALLED/name,(root/'backup'/name).read_bytes(),0o644)
        previous=hc.Controller(hc.load_config(str(base.CONFIG)))
        previous.create(info['owner']);base.restore_processes(previous,info['owner'],info['observations'])
        if base.file_hashes(previous,previous.load(info['owner'])) != info['hashes']:
            raise RuntimeError('Rollback configuration mismatch')
    base.run(['systemctl','start','happynewmah-runtime.service'])
    print(json.dumps({'phase':'runtime_rolled_back','configurationBytesPreserved':True}))


def activate(root):
    info=json.loads((root/'release.json').read_bytes())
    state=subprocess.run([*base.DOCKER,'exec','-u','lion','happynewmah-manager','managerctl','status'],capture_output=True,timeout=30)
    if state.returncode not in (0,3):raise RuntimeError('Platform status unavailable')
    status=state.stdout.decode()
    if 'STOPPED' not in status: raise RuntimeError('Stop platform before activation')
    base.backup_database(root)
    hc=controller_module()
    base.run(['systemctl','stop','happynewmah-runtime.service'])
    changed=False
    try:
        controller=hc.Controller(hc.load_config(str(base.CONFIG)))
        with controller.locked():
            rec=controller.load(info['owner'])
            if rec['container_id'] != info['container'] or base.file_hashes(controller,rec) != info['hashes']:
                raise RuntimeError('Runtime changed since prepare')
            if base.observe(controller,rec) != info['observations']: raise RuntimeError('Gateway state changed')
            for entry in info['observations']:
                if entry['state']=='running':controller.profile(controller.load(info['owner']),{'operation':'stop','profile':entry['name']})
            controller.dispatch({'op':'stop_user','user_id':info['owner']})
            rec=controller.load(info['owner'])
            base.run(['tar','--numeric-owner','--acls','--xattrs','-cpf',str(root/'backup/runtime.tar'),'-C',str(Path(rec['storage_path']).parent),info['owner']])
            os.chmod(root/'backup/runtime.tar',0o600)
            if base.file_hashes(controller,rec) != info['hashes']: raise RuntimeError('Configuration changed while stopping')
            for name in ('host_web_chat.py','contract.py'):
                target='chat_contract.py' if name=='contract.py' else name
                base.write_private(INSTALLED/target,(PROJECT/'deployment/chat'/name).read_bytes(),0o644)
            source=(INSTALLED/'host_controller.py').read_text()
            # Existing extension loads the refreshed root-owned module on restart.
            if '\nimport host_web_chat\n' not in source:
                source=source.replace("\nif __name__ == \"__main__\":",'\nimport host_web_chat\nhost_web_chat.install(sys.modules[__name__])\n\nif __name__ == "__main__":')
            if 'host_web_chat.install' not in source: raise RuntimeError('Host extension insertion failed')
            base.write_private(INSTALLED/'host_controller.py',source.encode(),0o644)
            config=json.loads(base.CONFIG.read_bytes());config['image']=info['newImage']
            base.write_private(base.CONFIG,json.dumps(config).encode())
            changed=True
            controller.delete(rec,False)
            rec=controller.load(info['owner']);rec['image']=info['newImage'];controller.save(rec)
            updated=hc.Controller(hc.load_config(str(base.CONFIG)))
            updated.create(info['owner']);base.restore_processes(updated,info['owner'],info['observations'])
            if base.file_hashes(updated,updated.load(info['owner'])) != info['hashes']:
                raise RuntimeError('Configuration preservation failed')
        base.run(['systemctl','start','happynewmah-runtime.service'])
        info['activated']=True;base.write_private(root/'release.json',json.dumps(info).encode())
        print(json.dumps({'phase':'activated','configurationBytesPreserved':True,'originalGatewayStatesRestored':True,'network':'none'}))
    except Exception:
        if changed: rollback(root)
        else:
            base.run(['systemctl','start','happynewmah-runtime.service'])
            current=hc.Controller(hc.load_config(str(base.CONFIG)))
            with current.locked():
                rec=current.load(info['owner'])
                if not current.status(rec)['running']:current.dispatch({'op':'start_user','user_id':info['owner']})
                base.restore_processes(current,info['owner'],info['observations'])
        raise


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['prepare','activate','rollback']);parser.add_argument('release',type=Path)
    parser.add_argument('--image',default='local/happynewmah-online-chat:20261104')
    args=parser.parse_args();os.umask(0o077)
    if os.geteuid()!=0 or args.release.parent!=Path('/opt/HappyNewMah/deployment-archives') or args.release.is_symlink():
        raise SystemExit('Invalid release identity/location')
    try:
        if args.phase=='prepare':prepare(args.release,args.image)
        elif args.phase=='activate':activate(args.release)
        else:rollback(args.release)
    except Exception as error:
        print(json.dumps({'ok':False,'errorType':type(error).__name__,'code':getattr(error,'code','RELEASE_FAILED')}))
        sys.exit(1)
