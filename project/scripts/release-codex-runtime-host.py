#!/usr/bin/env python3
"""Back up and replace user runtime images while preserving all existing data."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('chat_release',PROJECT/'scripts/release-online-chat-host.py')
previous = importlib.util.module_from_spec(spec); spec.loader.exec_module(previous)
base = previous.base
INSTALLED = base.INSTALLED


def install_host():
    source = (INSTALLED/'host_controller.py').read_text()
    old = '                require(len(volumes) == (2 if proxy else 1))'
    new_source = (PROJECT.parent/'docker/controller/host_controller.py').read_text()
    start = new_source.index('                codex = not helper')
    end = new_source.index('                runtime_mounts =',start)
    if old not in source: raise RuntimeError('Unexpected host ownership code')
    source = source.replace(old+'\n',new_source[start:end])
    anchor = '\nif __name__ == "__main__":'
    source = source.replace(anchor,'\nimport host_codex\nhost_codex.install(sys.modules[__name__])\n'+anchor)
    for name,target in [('host_codex.py','host_codex.py'),('packages.py','codex_packages.py'),('chat_contract.py','codex_chat_contract.py')]:
        base.write_private(INSTALLED/target,(PROJECT/'deployment/codex'/name).read_bytes(),0o644)
    base.write_private(INSTALLED/'host_controller.py',source.encode(),0o644)


def activate(root):
    info=json.loads((root/'release.json').read_bytes())
    status=subprocess.run([*base.DOCKER,'exec','-u','lion','happynewmah-manager','managerctl','status'],capture_output=True,timeout=30)
    if status.returncode not in (0,3):raise RuntimeError('Platform status unavailable')
    state=status.stdout.decode()
    if 'STOPPED' not in state: raise RuntimeError('Stop platform before activation')
    base.backup_database(root)
    hc=previous.controller_module()
    base.run(['systemctl','stop','happynewmah-runtime.service'])
    try:
        controller=hc.Controller(hc.load_config(str(base.CONFIG)))
        with controller.locked():
            rec=controller.load(info['owner'])
            if rec['container_id'] != info['container'] or base.file_hashes(controller,rec) != info['hashes']:
                raise RuntimeError('Runtime changed since prepare')
            if base.observe(controller,rec) != info['observations']:raise RuntimeError('Process state changed')
            for entry in info['observations']:
                if entry['state']=='running':controller.profile(controller.load(info['owner']),{'operation':'stop','profile':entry['name']})
            controller.dispatch({'op':'stop_user','user_id':info['owner']})
            rec=controller.load(info['owner'])
            base.run(['tar','--numeric-owner','--acls','--xattrs','-cpf',str(root/'backup/runtime.tar'),'-C',str(Path(rec['storage_path']).parent),info['owner']])
            os.chmod(root/'backup/runtime.tar',0o600)
            install_host()
            config=json.loads(base.CONFIG.read_bytes());config['image']=info['newImage']
            base.write_private(base.CONFIG,json.dumps(config).encode())
            controller.delete(rec,False)
            rec=controller.load(info['owner']);rec['image']=info['newImage'];controller.save(rec)
        # Fresh Python process is necessary to load the new ownership checks.
        base.run([sys.executable,str(Path(__file__)),'restore',str(root)])
        base.run(['systemctl','start','happynewmah-runtime.service'])
        info['activated'] = True
        base.write_private(root/'release.json', json.dumps(info).encode())
        print(json.dumps({'phase':'activated','configurationBytesPreserved':True,'originalGatewayStatesRestored':True,'network':'none'}))
    except Exception:
        # Rollback uses the previous immutable image, never deletes user storage.
        base.run([sys.executable,str(Path(__file__)),'rollback',str(root)])
        raise


def restore(root):
    info=json.loads((root/'release.json').read_bytes())
    hc=previous.controller_module();controller=hc.Controller(hc.load_config(str(base.CONFIG)))
    with controller.locked():
        controller.create(info['owner']);base.restore_processes(controller,info['owner'],info['observations'])
        if base.file_hashes(controller,controller.load(info['owner'])) != info['hashes']:
            raise RuntimeError('Configuration preservation failed')
        result=controller.dispatch({'op':'codex','user_id':info['owner'],'action':'status'})
        if result['codex']['running'] is not True:raise RuntimeError('Codex readiness failed')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['prepare','activate','rollback','restore']);parser.add_argument('release',type=Path)
    parser.add_argument('--image',default='local/happynewmah-codex:20261104')
    args=parser.parse_args();os.umask(0o077)
    if os.geteuid()!=0 or args.release.parent!=Path('/opt/HappyNewMah/deployment-archives') or args.release.is_symlink():
        raise SystemExit('Invalid release location')
    try:
        if args.phase=='prepare':previous.prepare(args.release,args.image)
        elif args.phase=='activate':activate(args.release)
        elif args.phase=='restore':restore(args.release)
        else:previous.rollback(args.release)
    except Exception as error:
        print(json.dumps({'ok':False,'errorType':type(error).__name__,'code':getattr(error,'code','RELEASE_FAILED')}))
        sys.exit(1)
