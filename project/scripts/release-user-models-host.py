#!/usr/bin/env python3
"""Root-only model-routing release, using existing managerctl and host proxy services.

prepare captures current runtime state. backup requires the manager stopped.
install changes only the host proxy extension and private bridge credentials.
verify compares user runtimes and configuration files without model inference.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys

D=['/usr/bin/docker','--host','unix:///var/run/docker.sock']
BASELINE='57b222dc5602dff0185b3e7fb3f7ee40744eb9de8780146580407f77b8d5c1db'
PROXY=Path('/usr/local/lib/happynewmah-model-proxy')
PROJECT=Path('/opt/HappyNewMah/project')
PRIVATE=Path('/opt/HappyNewMah/.lion-home/.config/happynewmah')


def run(args,stdin=None,stdout=subprocess.PIPE):
    r=subprocess.run(args,input=stdin,stdout=stdout,stderr=subprocess.PIPE,timeout=50)
    if r.returncode:raise RuntimeError('Deployment command failed; private diagnostics required')
    return r.stdout


def runtime_snapshot():
    sys.path.insert(0,'/usr/local/lib/happynewmah-runtime')
    import host_controller as hc
    c=hc.Controller(hc.load_config('/etc/happynewmah-runtime/config.json'))
    result=[]
    with c.locked():
        for path in sorted(c.root.glob('*.json')):
            if not re.fullmatch(r'[a-f0-9-]{36}',path.stem):continue
            rec=c.load(path.stem)
            if not rec.get('container_id'):continue
            obj=c.owned(rec,'container');c.owned(rec,'volume')
            hashes={}
            for profile in rec['profiles']:
                home=Path(rec['storage_path'])/'home/.hermes'
                if profile!='default':home=home/'profiles'/profile
                for filename in ('config.yaml','.env'):
                    p=home/filename;hashes[profile+'/'+filename]=hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
            result.append({'owner':rec['user_id'],'containerId':rec['container_id'],'image':rec['image'],
                           'network':obj['HostConfig']['NetworkMode'],'running':obj['State']['Running'],
                           'health':obj['State'].get('Health',{}).get('Status'),'configurationHashes':hashes,
                           'observations':c.profile(rec,{'operation':'list'})['runtime_observations'] if obj['State']['Running'] else []})
    return result


def no_inflight():
    cfg=json.loads(Path('/etc/happynewmah-model-proxy/config.json').read_bytes())
    with sqlite3.connect('file:'+cfg['usage_db']+'?mode=ro',uri=True) as db:
        if db.execute('SELECT count(*) FROM requests WHERE finished_at IS NULL').fetchone()[0]:
            raise RuntimeError('Model requests still in flight; retry after completion')


def prepare(root):
    if root.exists():raise ValueError('Release directory must be new')
    if hashlib.sha256((PROXY/'host_model_proxy.py').read_bytes()).hexdigest()!=BASELINE:raise ValueError('Proxy baseline changed')
    no_inflight();root.mkdir(mode=0o700)
    (root/'runtime-before.json').write_text(json.dumps(runtime_snapshot(),indent=2)+'\n')
    run(['systemctl','is-active','happynewmah-model-proxy','happynewmah-runtime'])
    print(json.dumps({'releaseRoot':str(root),'runtimeSnapshotCaptured':True,'modelRequestsInFlight':0}))


def backup(root):
    status=subprocess.run([*D,'exec','--user','3122:3122','happynewmah-manager','managerctl','status'],capture_output=True,timeout=20)
    if b'STOPPED' not in status.stdout:raise RuntimeError('Stop the manager before backup')
    with (root/'before-005.dump').open('xb') as f:
        run([*D,'exec','--user','postgres','happynewmah-postgresql','sh','-ec',
             'exec pg_dump --format=custom --no-owner --no-acl --username="${POSTGRES_USER:-postgres}" --dbname=happynewmah'],stdout=f)
    with (root/'before-005.dump').open('rb') as f:
        p=subprocess.run([*D,'exec','-i','--user','postgres','happynewmah-postgresql','pg_restore','--list'],stdin=f,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=20)
        if p.returncode:raise RuntimeError('Database backup unreadable')
    with (root/'validated-application.tar').open('xb') as f:
        run([*D,'exec','--user','3122:3122','happynewmah-manager','tar','--exclude=__pycache__','--exclude=*.pyc','-cpf','-',
             '-C','/workspace/HappyNewMah','AGENTS.md','backend','frontend/src','frontend/dist','migrations','scripts/release-user-models-host.py','requirements.txt','requirements.lock','pyproject.toml','package.json','package-lock.json'],stdout=f)
    shutil.copy2(PROXY/'host_model_proxy.py',root/'host_model_proxy.before.py')
    shutil.copy2('/etc/happynewmah-model-proxy/config.json',root/'model-proxy-config.before.json')
    previous=Path('/root/happynewmah-releases/feishu-wizard-20261101T012145Z/application-source.tar')
    shutil.copy2(previous,root/'rollback-known-good.tar')
    key_backup=Path('/root/happynewmah-channel-key-backups')/(root.name+'.key')
    if key_backup.exists():raise ValueError('Key backup already exists')
    shutil.copyfile(PRIVATE/'channel-credentials.key',key_backup);key_backup.chmod(0o600)
    result={'databaseBackupReadable':True,'databaseBackupBytes':(root/'before-005.dump').stat().st_size,
            'validatedApplicationSnapshot':True,'previousKnownGoodSnapshot':True,'proxyBackup':True,
            'masterKeyBackupSeparate':True,'keyMaterialPrinted':False}
    (root/'backup.json').write_text(json.dumps(result,indent=2)+'\n')
    (root/'ROLLBACK.md').write_text('''Stop managerctl and the model proxy before restoring. Restore host_model_proxy.before.py to the original host path and remove the routing extension import. Restore rollback-known-good.tar into the manager project while retaining migrations/005_user_models.sql: the additive 005 tables can remain unused, so existing post-release data is preserved. Rebuild the frontend, run managerctl check and start the manager; restart happynewmah-model-proxy. Verify existing Gateway health and user data. Retain private bridge keys. before-005.dump is a validated disaster recovery backup; restoring it discards subsequent database writes and requires a deliberate recovery decision. Never print or move credentials into the source tree.\n''')
    print(json.dumps(result))


def install(root):
    no_inflight()
    source=PROXY/'host_model_proxy.py'
    if hashlib.sha256(source.read_bytes()).hexdigest()!=BASELINE:raise ValueError('Proxy changed since prepare')
    bridge_key=Path('/etc/happynewmah-model-proxy/platform-bridge.key')
    local_key=PRIVATE/'model-bridge.key'
    if bridge_key.exists() or local_key.exists():raise ValueError('Bridge key already exists; preserve and inspect')
    import secrets
    key=secrets.token_hex(32).encode()+b'\n'
    for path,owner in ((bridge_key,0),(local_key,3122)):
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'wb') as f:f.write(key);f.flush();os.fsync(f.fileno())
        os.chown(path,owner,owner)
    config=Path('/etc/happynewmah-model-proxy/platform-routing.json')
    config.write_text(json.dumps({'socket':'/opt/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock','key_file':str(bridge_key)})+'\n');config.chmod(0o600)
    extension=PROXY/'host_model_routing.py'
    shutil.copyfile(PROJECT/'deployment/p2/host_model_routing.py',extension);extension.chmod(0o644);os.chown(extension,0,0)
    marker="if __name__ == '__main__':"
    text=source.read_text()
    if text.count(marker)!=1:raise ValueError('Proxy entrypoint mismatch')
    injected='''import importlib.util
_routing_spec = importlib.util.spec_from_file_location('host_model_routing', '/usr/local/lib/happynewmah-model-proxy/host_model_routing.py')
_routing_module = importlib.util.module_from_spec(_routing_spec)
_routing_spec.loader.exec_module(_routing_module)
_routing_module.install(sys.modules[__name__])

'''
    text=text.replace(marker,injected+marker)
    compile(text,str(source),'exec');compile(extension.read_text(),str(extension),'exec')
    temp=PROXY/'host_model_proxy.py.new';temp.write_text(text);temp.chmod(0o644);os.chown(temp,0,0);os.replace(temp,source)
    result={'hostProxyExtensionInstalled':True,'modelBridgeKeysPrivate':True,'proxyRestarted':False,'runtimeNetworkChanged':False,
            'proxySha256':hashlib.sha256(source.read_bytes()).hexdigest(),'extensionSha256':hashlib.sha256(extension.read_bytes()).hexdigest()}
    (root/'installed.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))


def verify(root):
    before=json.loads((root/'runtime-before.json').read_bytes());after=runtime_snapshot()
    if before!=after:raise RuntimeError('Runtime or native configuration changed')
    run(['systemctl','is-active','happynewmah-model-proxy','happynewmah-runtime'])
    sock=PRIVATE/'model-routing.sock';info=sock.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=3122 or stat.S_IMODE(info.st_mode)!=0o600:raise ValueError('Bridge socket unavailable')
    sys.path.insert(0,'/usr/local/lib/happynewmah-runtime')
    import host_controller as hc
    c=hc.Controller(hc.load_config('/etc/happynewmah-runtime/config.json'))
    health=[]
    with c.locked():
        for item in after:
            if not item['running']:continue
            rec=c.load(item['owner'])
            for profile in item['observations']:
                if profile['state']!='running':continue
                code="""import json,sys,urllib.request
from pathlib import Path
sys.path.insert(0,'/usr/local/lib/happynewmah')
from runtime_online import local_endpoint
home=Path('/runtime/home/.hermes')
if sys.argv[1]!='default':home=home/'profiles'/sys.argv[1]
_,port,key=local_endpoint(home)
r=urllib.request.Request('http://127.0.0.1:'+str(port)+'/health',headers={'Authorization':'Bearer '+key})
with urllib.request.urlopen(r,timeout=5) as response:print(json.dumps({'httpStatus':response.status,'port':port}))
"""
                status=json.loads(c.command(['exec','--user','10000:10000',rec['container_id'],hc.PYTHON,'-I','-B','-c',code,profile['name']]))
                if status['httpStatus']!=200:raise RuntimeError('Gateway health failed')
                health.append({'owner':rec['user_id'],'profile':profile['name'],**status})
    result={'existingRuntimesUnchanged':True,'nativeConfigurationAndSecretsUnchanged':True,'runtimeNetwork':'none',
            'hostProxyServiceActive':True,'hostRuntimeServiceActive':True,'privateBridgeSocketMode':'0600','gatewayHealth':health,
            'modelInferenceRequested':False,'realNewVendorCredentialsUsed':False}
    (root/'verified.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('phase',choices=['prepare','backup','install','verify']);p.add_argument('release',type=Path);args=p.parse_args()
    if os.geteuid()!=0 or args.release.parent!=Path('/root/happynewmah-releases') or args.release.is_symlink():raise RuntimeError('Invalid root release context')
    os.umask(0o077)
    {'prepare':prepare,'backup':backup,'install':install,'verify':verify}[args.phase](args.release)
