#!/usr/bin/env python3
"""Publish the device feature without rebuilding tenants or restoring old data."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess

PROJECT=Path(__file__).resolve().parents[1]
ROOT=PROJECT.parent
RELEASE=ROOT/'deployment-archives/device-client-20261107'
BACKUP=RELEASE/'backup'
CONFIG=Path('/etc/happynewmah-devices')
MANAGER=ROOT/'.lion-home/.config/happynewmah'
TRANSPORT=Path('/usr/local/lib/happynewmah-devices/transport.py')

def run(args, **kw):return subprocess.run(args,check=True,**kw)
def manager(verb):run(['docker','exec','-u','lion','happynewmah-manager','managerctl',verb],capture_output=True)
def atomic(path,data,mode=0o644,uid=0,gid=0):
    pending=path.with_name(path.name+'.device-new')
    fd=os.open(pending,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,mode)
    try:
        with os.fdopen(fd,'wb') as out:out.write(data);out.flush();os.fsync(out.fileno())
        os.chown(pending,uid,gid);pending.chmod(mode);pending.replace(path)
    finally:pending.unlink(missing_ok=True)
def private_key(path,uid):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno());value=stream.read(129).strip()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or stat.S_IMODE(info.st_mode)!=0o600 or len(value)!=64 or any(c not in b'0123456789abcdef' for c in value):raise ValueError('Invalid private device key')
    return value

def main():
    if os.geteuid()!=0:raise RuntimeError('Host root required')
    marker=RELEASE/'release.json'
    if marker.exists():raise RuntimeError('Inspect previous release record before retry')
    for name in ('backend/app.py','backend/__main__.py','frontend-dist/index.html','device-nginx.conf'):
        if not (BACKUP/name).is_file():raise RuntimeError('Pre-edit restore material missing')
    proof=json.loads((RELEASE/'verification.json').read_text())
    if not proof.get('passed'):raise RuntimeError('Verification required')
    if 'deployment/device_ingress/transport.py' not in proof.get('sourceHashes',{}):raise RuntimeError('Transport source must be included in verification')
    for name,digest in proof['sourceHashes'].items():
        if hashlib.sha256((PROJECT/name).read_bytes()).hexdigest()!=digest:raise RuntimeError('Verified source changed')
    env=MANAGER/'postgresql.env'
    shutil.copy2(env,BACKUP/'manager-before.env')
    for src,name in ((Path('/etc/systemd/system/happynewmah-devices-nginx.service'),'device-nginx.service'),):
        shutil.copy2(src,BACKUP/name)
    old_transport=BACKUP/'device-transport.py'
    if old_transport.exists() or old_transport.is_symlink():raise RuntimeError('Transport restore copy already exists; inspect before retry')
    if TRANSPORT.is_symlink() or not TRANSPORT.is_file() or TRANSPORT.stat().st_uid!=0:raise RuntimeError('Installed transport probe is not a root-owned regular file')
    shutil.copy2(TRANSPORT,old_transport)
    state={'activated':False,'tenantRebuild':False,'migrations':['013_devices.sql','014_device_files.sql'],'sourceHashes':proof['sourceHashes']}
    marker.write_text(json.dumps(state,indent=2));marker.chmod(0o600)
    try:
        manager('stop')
        with (BACKUP/'platform-before-activate.dump').open('wb') as out:
            run(['docker','exec','-u','postgres','happynewmah-postgresql','pg_dump','-Fc','--no-owner','--no-acl','-d','happynewmah'],stdout=out)
        with (BACKUP/'platform-before-activate.dump').open('rb') as inp:
            run(['docker','exec','-i','-u','postgres','happynewmah-postgresql','pg_restore','--list'],stdin=inp,stdout=subprocess.DEVNULL)
        for path,uid,gid,mode in ((PROJECT/'.device-ingress',3122,33,0o2750),(ROOT/'.lion-home/.local/share/happynewmah/device-files',3122,3122,0o700)):
            path.mkdir(parents=True,exist_ok=True)
            if path.is_symlink() or not path.is_dir():raise RuntimeError('Unsafe device storage')
            os.chown(path,uid,gid);path.chmod(mode)
        values={'HM_DEVICE_INGRESS_ENABLED':'true','HM_DEVICE_FILES_ROOT':'/home/lion/.local/share/happynewmah/device-files'}
        lines=env.read_text().splitlines()
        lines=[line for line in lines if not any(line.startswith(key+'=') or line.startswith('export '+key+'=') for key in values)]
        atomic(env, ('\n'.join(lines)+'\n'+''.join(key+'='+value+'\n' for key,value in values.items())).encode(),0o600,3122,3122)
        hostkey=CONFIG/'agent-bridge.key';clientkey=MANAGER/'device-agent-bridge.key'
        value=private_key(hostkey,0) if hostkey.exists() else private_key(clientkey,3122) if clientkey.exists() else secrets.token_hex(32).encode()
        for path,uid in ((hostkey,0),(clientkey,3122)):
            if os.path.lexists(path):
                if private_key(path,uid)!=value:raise RuntimeError('Device keys differ')
            else:atomic(path,value+b'\n',0o600,uid,uid)
        broker=Path('/usr/local/lib/happynewmah-device-agent/broker.py');broker.parent.mkdir(mode=0o755,exist_ok=True)
        atomic(broker,(PROJECT/'deployment/device_agent/broker.py').read_bytes())
        atomic(Path('/etc/systemd/system/happynewmah-device-agent.service'),(PROJECT/'deployment/device_agent/happynewmah-device-agent.service').read_bytes())
        atomic(CONFIG/'agent.json',json.dumps({'socket':str(MANAGER/'model-routing.sock'),'key_file':str(hostkey)}).encode(),0o600)
        (PROJECT/'codex/bin/hnm-devices').chmod(0o755)
        run(['docker','exec','-u','lion','happynewmah-manager','/bin/sh','-c','set -a; . /home/lion/.config/happynewmah/postgresql.env; set +a; cd /workspace/HappyNewMah; .venv/bin/python -m backend.cli migrate'],capture_output=True)
        manager('check');manager('start')
        atomic(TRANSPORT,(PROJECT/'deployment/device_ingress/transport.py').read_bytes())
        run(['systemctl','restart','happynewmah-device-transport.service'],capture_output=True)
        run(['systemctl','is-active','--quiet','happynewmah-device-transport.service'])
        nginx_data=(PROJECT/'deployment/device_ingress/nginx.conf').read_bytes()
        candidate=CONFIG/'nginx.conf.device-check'
        try:
            atomic(candidate,nginx_data)
            run(['nginx','-t','-c',str(candidate)],capture_output=True)
            atomic(CONFIG/'nginx.conf',nginx_data)
        finally:candidate.unlink(missing_ok=True)
        run(['systemctl','reload','happynewmah-devices-nginx.service'])
        run(['systemctl','daemon-reload']);run(['systemctl','enable','happynewmah-device-agent.service'],capture_output=True)
        run(['systemctl','restart','happynewmah-device-agent.service'],capture_output=True)
        run(['systemctl','is-active','--quiet','happynewmah-device-agent.service'])
        state['activated']=True
        marker.write_text(json.dumps(state,indent=2));print(json.dumps({'activated':True,'tenantRebuild':False,'migrations':state['migrations']}))
    except BaseException:
        state['activationFailed']=True;marker.write_text(json.dumps(state,indent=2))
        # Preserve new records and credentials; do not import the historical dump.
        # A failed activation needs compatibility-aware recovery with this record.
        raise
if __name__=='__main__':main()
