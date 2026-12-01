#!/usr/bin/env python3
"""Production acceptance using only dedicated temporary accounts and containers.

The private metadata file contains short-lived sessions; this script never prints
those sessions, pairing codes, or device credentials. Incremental stages retain
fixtures and the diagnostic client for the main agent's Chrome acceptance.
"""
import argparse
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT.parent
PRIVATE = ROOT / '.lion-home/.config/happynewmah/network-acceptance-private.json'
EVIDENCE = ROOT / 'deployment-archives/extensions-network-20261107/production-acceptance.json'
BASE = 'http://10.88.2.8:4174'
CLIENT = Path('/tmp/hnm-network-client-040/protocol-check-linux-amd64')


def run(args, data=None, timeout=45):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=True, timeout=timeout)


def metadata():
    info = PRIVATE.lstat()
    if info.st_uid != 3122 or info.st_mode & 0o077 or not PRIVATE.is_file():
        raise RuntimeError('Unsafe private acceptance metadata')
    return json.loads(PRIVATE.read_text())


def save_private(value):
    pending = PRIVATE.with_name('.network-acceptance.pending')
    pending.write_text(json.dumps(value, indent=2)+'\n')
    os.chown(pending, 3122, 3122)
    pending.chmod(0o600)
    pending.replace(PRIVATE)


def evidence(**value):
    result = json.loads(EVIDENCE.read_text()) if EVIDENCE.exists() else {}
    result.update(value)
    result['updatedAtUtc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
    result['production'] = True
    result['originalContainersRebuilt'] = False
    EVIDENCE.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    pending=EVIDENCE.with_name('.production-acceptance.pending')
    pending.write_text(json.dumps(result,indent=2)+'\n');pending.chmod(0o600);pending.replace(EVIDENCE)


def prepare():
    """Create fresh fixture accounts via the protected manager DB environment."""
    script = '''import asyncio,json,secrets,os
from pathlib import Path
from dotenv import load_dotenv
from backend.db import Database
from backend.security import hash_password,token
from backend.domain import digest
load_dotenv(os.environ['HM_ENV_FILE'])
async def main():
 p=Path('/home/lion/.config/happynewmah/network-acceptance-private.json')
 if p.exists(): raise SystemExit('Acceptance fixtures already exist; inspect rather than duplicate')
 d=Database(); await d.open()
 try:
  tag=secrets.token_hex(4); perms={x:True for x in ['createProfile','editProfile','startProfile','deleteProfile','invokeModel','bindChannels','shareMemory']}
  g=await d.one("INSERT INTO user_groups(name,profile_limit,permissions,is_default) VALUES($1,3,$2,false) RETURNING id",['临时网络验收_'+tag,perms])
  meta={'tag':tag,'groupId':str(g['id']),'state':'prepared'}
  for key,role,suffix in [('browser','admin','admin'),('user','user','user')]:
   password=await hash_password(secrets.token_urlsafe(32))
   u=await d.one('INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$2,$3,$4,$5) RETURNING id',['net_'+suffix+'_'+tag,'网络验收 '+suffix,password,role,g['id']])
   secret,csrf=token(),token()
   await d.query("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval '2 hours')",[digest(secret),u['id'],csrf])
   meta[key]={'owner':str(u['id']),'secret':secret,'csrf':csrf}
  p.write_text(json.dumps(meta,indent=2)+'\\n'); p.chmod(0o600); print('metadata_ready')
 finally: await d.close()
asyncio.run(main())
'''
    result = run(['docker','exec','-i','-u','lion','-w','/workspace/HappyNewMah',
                  '-e','HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env',
                  'happynewmah-manager','.venv/bin/python','-'],data=script.encode(),timeout=60)
    if result.stdout.strip()!=b'metadata_ready':raise RuntimeError('Private fixtures were not prepared')
    evidence(fixturesPrepared=True,shortLivedSessionsHours=2)
    print('metadata_ready: /home/lion/.config/happynewmah/network-acceptance-private.json')


def api(who,method,path,body=None):
    import urllib.parse
    parsed=urllib.parse.urlsplit(BASE)
    c=http.client.HTTPConnection(parsed.hostname,parsed.port,timeout=60)
    headers={'Cookie':'hm_session='+who['secret']}
    if body is not None:
        headers.update({'Content-Type':'application/json','Origin':BASE,'X-CSRF-Token':who['csrf'],
                        'Idempotency-Key':str(uuid4())})
    c.request(method,path.replace('{owner}',who['owner']),json.dumps(body).encode() if body is not None else None,headers)
    r=c.getresponse();data=r.read();status=r.status;c.close()
    result=json.loads(data) if data else {}
    if status not in (200,201,202):
        raise RuntimeError('Acceptance API '+str(status)+' '+str(result.get('error',{}).get('code','unknown')))
    return result


def initialize(meta):
    reports={}
    for key in ('user','browser'):
        who=meta[key]
        state=api(who,'GET','/api/codex/{owner}/status')['codex']
        if not state.get('initialized'):
            operation=api(who,'POST','/api/codex/{owner}/initialize',{})['operation']
            end=time.monotonic()+600
            while time.monotonic()<end:
                items=api(who,'GET','/api/operations')['operations']
                match=next((i for i in items if i['id']==operation['id']),None)
                if match and match['status'] in ('succeeded','failed','cancelled'):
                    if match['status']!='succeeded':
                        raise RuntimeError('Temporary initialize failed: '+str(match.get('lastError')))
                    break
                time.sleep(2)
            else: raise TimeoutError('Temporary initialize exceeded ten minutes')
        result=api(who,'GET','/api/codex/{owner}/extensions')
        installed=result.get('installed',[])
        if len(installed)!=14: raise RuntimeError('Expected 14 Skills, found '+str(len(installed)))
        recognized=sum(1 for i in installed if i.get('recognized') is True)
        if recognized!=14: raise RuntimeError('Codex did not recognize all 14 default Skills')
        dependencies=[{'name':i['name'],'dependencies':i.get('dependencies',[])} for i in installed if i.get('state')=='needs_dependency']
        if not any(i['name'].startswith('imagegen-') for i in dependencies):
            raise RuntimeError('Real image-generation dependency not displayed')
        container='happynewmah-runtime-'+who['owner']
        inspected=json.loads(run(['docker','inspect',container]).stdout)[0]
        if inspected['HostConfig']['NetworkMode']!='none': raise RuntimeError('Temporary container is not network=none')
        reports[key]={'operationSucceeded':True,'installedSkills':len(installed),'recognizedSkills':recognized,'dependencyWarnings':dependencies,'network':'none'}
        meta[key]['containerId']=inspected['Id']
        save_private(meta)
    meta['state']='initialized';save_private(meta);evidence(initialization=reports)
    print(json.dumps({'initialized':True,'users':reports}),flush=True)


PROBE = r"""import sys,json,urllib.request,hashlib
p='http://127.0.0.1:18890';o=urllib.request.build_opener(urllib.request.ProxyHandler({'http':p,'https':p}))
try:
 r=o.open(sys.argv[1],timeout=25);d=r.read(65536);print(json.dumps({'ok':True,'status':r.status,'bytes':len(d),'sha256':hashlib.sha256(d).hexdigest()}))
except Exception as e:
 reason=str(e);print(json.dumps({'ok':False,'type':type(e).__name__,'denied':('403' in reason),'reason':reason[:160]}))
"""
PERSIST = r"""import socket,ssl,json
s=socket.create_connection(('127.0.0.1',18890),timeout=20);s.settimeout(30)
s.sendall(b'CONNECT www.example.com:443 HTTP/1.1\r\nHost: www.example.com:443\r\n\r\n');h=b''
while not h.endswith(b'\r\n\r\n'):
 d=s.recv(1)
 if not d:raise RuntimeError('EOF during CONNECT')
 h+=d
if b' 200 ' not in h:print(json.dumps({'opened':False}),flush=True);raise SystemExit(0)
s=ssl.create_default_context().wrap_socket(s,server_hostname='www.example.com')
# Keep a real validated TLS session idle. A GET response may advertise or enact
# remote Connection: close and could falsely appear to prove revocation.
print(json.dumps({'opened':True}),flush=True)
try:
 while s.recv(16384):pass
except (TimeoutError,socket.timeout):print(json.dumps({'closed':False}),flush=True);raise SystemExit(0)
print(json.dumps({'closed':True}),flush=True)
"""


def proxy(meta,url):
    return json.loads(run(['docker','exec','--user','10000:10000','happynewmah-runtime-'+meta['user']['owner'],
                           '/usr/local/bin/python','-I','-B','-c',PROBE,url],timeout=40).stdout)


def persistent(meta):
    return subprocess.Popen(['docker','exec','--user','10000:10000','happynewmah-runtime-'+meta['user']['owner'],
                             '/usr/local/bin/python','-I','-B','-c',PERSIST],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)


def line(p,timeout=45):
    selector=selectors.DefaultSelector();selector.register(p.stdout,selectors.EVENT_READ)
    try:
        if not selector.select(timeout):raise TimeoutError('Acceptance probe did not report')
        data=p.stdout.readline()
        if not data:raise RuntimeError('Acceptance probe exited before reporting')
        return json.loads(data)
    finally:selector.close()


def set_group(meta,enabled):
    listing=api(meta['browser'],'GET','/api/admin/network')
    group=next(g for g in listing['groups'] if g['id']==meta['groupId'])
    return api(meta['browser'],'PATCH','/api/admin/network/groups/'+meta['groupId']+'/policy',
               {'installExtensions':True,'platformNetwork':enabled,'expectedRevision':group['revision']})


def platform(meta):
    initial=api(meta['user'],'GET','/api/network/{owner}/status')['network']
    if initial['platformNetwork'] or initial['effectiveRoute'] is not None:raise RuntimeError('Default route must be denied')
    denied=proxy(meta,'https://www.example.com/')
    if denied.get('ok') or not denied.get('denied'):raise RuntimeError('Default request was not refused by policy')
    set_group(meta,True)
    results={}
    try:
        for name,url in [('http','http://example.com/'),('https','https://www.example.com/')]:
            result=proxy(meta,url)
            if not result.get('ok') or result['status']!=200:raise RuntimeError('Real platform '+name+' request failed: '+str(result))
            results[name]=result
        ongoing=persistent(meta)
        if not line(ongoing).get('opened'):raise RuntimeError('Persistent HTTPS tunnel unavailable')
        set_group(meta,False)
        if not line(ongoing,10).get('closed'):raise RuntimeError('Existing CONNECT survived permission withdrawal')
        ongoing.wait(timeout=5)
        after=proxy(meta,'https://www.example.com/')
        if after.get('ok') or not after.get('denied'):raise RuntimeError('New request survived withdrawal')
        results.update(defaultDenied=True,connectClosedOnRevocation=True,newRequestsDeniedAfterRevocation=True)
    finally:set_group(meta,False)
    evidence(platform=results);print(json.dumps({'platform':results}),flush=True)


def devices(meta):
    return api(meta['user'],'GET','/api/devices')['devices']


def pair(meta):
    pair=api(meta['user'],'POST','/api/devices/pairings',{})
    p=subprocess.Popen([str(CLIENT),'--network','--duration=30m'],stdin=subprocess.PIPE,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    p.stdin.write(pair['code'].encode()+b'\n');p.stdin.flush()
    for _ in range(60):
        device=next((d for d in devices(meta) if d.get('online') and d.get('networkEnabled')),None)
        if device:
            if device['enabled']:raise RuntimeError('Desktop control unexpectedly enabled')
            meta.update(deviceId=device['id'],protocolProcessPid=p.pid,state='client_online')
            save_private(meta)
            setting=api(meta['user'],'GET','/api/network/{owner}/status')['network']
            api(meta['user'],'PATCH','/api/network/{owner}/settings',
                {'route':'device','deviceId':device['id'],'expectedRevision':setting['revision']})
            return p,device
        if p.poll() is not None:raise RuntimeError('Real diagnostic exited while pairing')
        time.sleep(.5)
    p.terminate();raise TimeoutError('Real TLS/WSS diagnostic not online')


def client(meta):
    if api(meta['user'],'GET','/api/network/{owner}/status')['network']['platformNetwork']:
        raise RuntimeError('Client test requires platform egress disabled')
    p,device=pair(meta);retained=False
    try:
        result=proxy(meta,'https://www.example.com/')
        if not result.get('ok') or result['status']!=200:raise RuntimeError('Real client HTTPS failed: '+str(result))
        ongoing=persistent(meta)
        if not line(ongoing).get('opened'):raise RuntimeError('Real client CONNECT unavailable')
        p.stdin.write(b'network off\n');p.stdin.flush()
        for _ in range(40):
            current=next(d for d in devices(meta) if d['id']==device['id'])
            if not current['networkEnabled']:break
            time.sleep(.25)
        else:raise TimeoutError('Local network switch did not turn off')
        if not line(ongoing,10).get('closed'):raise RuntimeError('Client opt-out did not close existing CONNECT')
        ongoing.wait(timeout=5)
        denied=proxy(meta,'https://www.example.com/')
        if denied.get('ok') or not denied.get('denied'):raise RuntimeError('Client opt-out did not deny new requests')
        p.stdin.write(b'network on\n');p.stdin.flush()
        for _ in range(40):
            current=next(d for d in devices(meta) if d['id']==device['id'])
            if current['networkEnabled']:break
            time.sleep(.25)
        else:raise TimeoutError('Local network switch did not recover')
        if not proxy(meta,'https://www.example.com/').get('ok'):raise RuntimeError('Client proxy did not recover')
        p.send_signal(signal.SIGINT);p.wait(timeout=15)
        for _ in range(40):
            network=api(meta['user'],'GET','/api/network/{owner}/status')['network']
            if network['effectiveRoute'] is None:break
            time.sleep(.25)
        offline=proxy(meta,'https://www.example.com/')
        if offline.get('ok') or not offline.get('denied'):raise RuntimeError('Offline client remained usable')
        p,device=pair(meta)
        retained=True
        evidence(client={'realGoClient':True,'TLSWSS':True,'desktopControlEnabled':False,'networkSharingEnabled':True,
                         'platformNetworkPermission':False,'https':result,'switchOffClosesExistingConnect':True,
                         'switchOffDeniesNewRequests':True,'switchOnRestoresHTTPS':True,'offlineDenied':True,
                         'onlineForChrome':True,'protocolClient':'linux-amd64 0.4.0 diagnostic, not Windows UI'})
        print(json.dumps({'clientAcceptance':True,'onlineForChrome':True,'deviceIdStoredPrivately':True}),flush=True)
    finally:
        if not retained and p.poll() is None:
            p.terminate()
            with contextlib.suppress(Exception):p.wait(timeout=5)


def shell(meta):
    """Real App Server command/exec, without a model or hand-set proxy env."""
    code = '''import json
from websockets.sync.client import unix_connect
with unix_connect('/tmp/hm-codex-app.sock',open_timeout=5,close_timeout=1) as w:
 def rpc(i,method,params):
  w.send(json.dumps({'id':i,'method':method,'params':params}))
  while True:
   x=json.loads(w.recv())
   if x.get('id')==i:return x
 rpc(1,'initialize',{'clientInfo':{'name':'network_acceptance','version':'1'}})
 w.send(json.dumps({'method':'initialized'}))
 config=rpc(2,'config/read',{'includeLayers':True}).get('result',{}).get('config',{})
 policy=config.get('shell_environment_policy',{}).get('set',{})
 expected={'HTTP_PROXY':'http://127.0.0.1:18890','HTTPS_PROXY':'http://127.0.0.1:18890','http_proxy':'http://127.0.0.1:18890','https_proxy':'http://127.0.0.1:18890','NO_PROXY':'localhost,127.0.0.1,::1','no_proxy':'localhost,127.0.0.1,::1'}
 assert all(policy.get(k)==v for k,v in expected.items())
 command=['/usr/local/bin/python','-c','import urllib.request,json,os; r=urllib.request.urlopen("https://www.example.com/",timeout=20); data=r.read(65536); print(json.dumps({"status":r.status,"bytes":len(data),"proxy":os.environ.get("HTTPS_PROXY")}))']
 result=rpc(3,'command/exec',{'command':command,'cwd':'/runtime','timeoutMs':30000,'sandboxPolicy':{'type':'dangerFullAccess'}}).get('result',{})
 assert result.get('exitCode')==0
 verified=json.loads(result['stdout']);assert verified['status']==200 and verified['proxy']==expected['HTTPS_PROXY']
 print(json.dumps({'shellEnvironmentReadBack':True,'realAppServerCommandExec':True,'https':verified,'modelInvoked':False}))
'''
    result = run(['docker','exec','--user','10000:10000','happynewmah-runtime-'+meta['user']['owner'],
                  '/usr/local/bin/python','-I','-B','-c',code],timeout=40)
    report = json.loads(result.stdout)
    evidence(codexShellProxy=report)
    print(json.dumps(report),flush=True)


def isolation(meta):
    import urllib.parse
    parsed = urllib.parse.urlsplit(BASE)
    def rejected(who, method, path, expected, body=None):
        c=http.client.HTTPConnection(parsed.hostname,parsed.port,timeout=20)
        headers={'Cookie':'hm_session='+who['secret']}
        if body is not None:
            headers.update({'Content-Type':'application/json','Origin':BASE,'X-CSRF-Token':who['csrf']})
        c.request(method,path,json.dumps(body).encode() if body is not None else None,headers)
        response=c.getresponse();response.read();status=response.status;c.close()
        if status!=expected:raise RuntimeError('Cross-owner access did not return expected denial')
    rejected(meta['user'],'GET','/api/network/'+meta['browser']['owner']+'/status',404)
    rejected(meta['user'],'GET','/api/codex/'+meta['browser']['owner']+'/extensions',403)
    revision=api(meta['browser'],'GET','/api/network/{owner}/status')['network']['revision']
    rejected(meta['browser'],'PATCH','/api/network/'+meta['browser']['owner']+'/settings',404,
             {'route':'device','deviceId':meta['deviceId'],'expectedRevision':revision})
    denied=[]
    for url in ('https://127.0.0.1/','http://169.254.169.254/','http://10.88.2.8/'):
        result=proxy(meta,url)
        if result.get('ok') or not result.get('denied'):raise RuntimeError('Private target not refused')
        denied.append(url)
    # A host process with the same numeric UID is not a member of the user's cgroup.
    code='''import socket,json,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(10)
try:s.connect(sys.argv[1])
except PermissionError:print(json.dumps({'hostSameUidRejected':True,'boundary':'filesystem'}));sys.exit(0)
s.sendall(b'{"host":"www.example.com","port":443}\\n')
f=s.makefile('rb');r=json.loads(f.readline());assert r.get('status')==403;print(json.dumps({'hostSameUidRejected':True,'boundary':'kernel-cgroup'}));s.close()
'''
    path='/opt/HappyNewMah-user-postgresql/'+meta['user']['owner']+'/client/network.sock'
    result=run(['/usr/bin/setpriv','--reuid=10000','--regid=10000','--clear-groups',
                '/usr/bin/python3','-I','-B','-c',code,path])
    host_denial=json.loads(result.stdout)
    assert host_denial['hostSameUidRejected']
    report={'otherUserNetworkReadDenied':True,'otherUserExtensionsReadDenied':True,
            'otherUserDeviceSelectionDenied':True,'privateTargetsDenied':denied,'hostSameUidRejected':True,
            'hostSameUidBoundary':host_denial['boundary']}
    evidence(isolation=report);print(json.dumps(report),flush=True)


def cleanup(meta):
    """Remove only the exact fixture IDs created by this acceptance run."""
    owners=[meta[key]['owner'] for key in ('browser','user')]
    if len(set(owners))!=2 or not meta.get('tag'):
        raise RuntimeError('Cleanup fixture identity is ambiguous')
    before=json.loads(run(['docker','ps','--no-trunc','--format','{{json .}}']).stdout.decode().replace('\n',',').rstrip(',').join(['[',']']))
    preserved={item['Names']:item['ID'] for item in before if not any(owner in item['Names'] for owner in owners)}
    manager_script='''import asyncio,json,os,sys
from pathlib import Path
from dotenv import load_dotenv
from backend.db import Database
load_dotenv(os.environ['HM_ENV_FILE'])
async def main():
 p=Path('/home/lion/.config/happynewmah/network-acceptance-private.json');m=json.loads(p.read_text())
 ids=[m[k]['owner'] for k in ('browser','user')];d=Database();await d.open()
 try:
  rows=await d.query('SELECT id,username,group_id FROM users WHERE id=ANY($1::uuid[])',[ids])
  assert len(rows)==2 and all(str(r['group_id'])==m['groupId'] and r['username'].endswith('_'+m['tag']) and r['username'].startswith('net_') for r in rows)
  group=await d.one('SELECT name FROM user_groups WHERE id=$1',[m['groupId']]);assert group and group['name']=='临时网络验收_'+m['tag']
  assert not await d.one('SELECT id FROM users WHERE group_id=$1 AND NOT(id=ANY($2::uuid[]))',[m['groupId'],ids])
  if sys.argv[1]=='validate':
   assert not await d.one('SELECT id FROM published_sites WHERE owner_id=ANY($1::uuid[])',[ids])
   assert not await d.one('SELECT id FROM model_providers WHERE owner_id=ANY($1::uuid[])',[ids])
   print('validated');return
  async with d.transaction(policy=True) as c:
   await c.query('DELETE FROM device_file_transfers WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM device_tasks WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM device_pairings WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM devices WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM sessions WHERE user_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM audit_events WHERE actor_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM operations WHERE owner_id=ANY($1::uuid[]) AND actor_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM user_runtimes WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM network_preferences WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM network_user_policies WHERE owner_id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM users WHERE id=ANY($1::uuid[])',[ids])
   await c.query('DELETE FROM user_groups WHERE id=$1',[m['groupId']])
  assert not await d.one('SELECT id FROM users WHERE id=ANY($1::uuid[])',[ids])
  assert not await d.one('SELECT id FROM user_groups WHERE id=$1',[m['groupId']])
  assert not await d.one('SELECT id FROM devices WHERE owner_id=ANY($1::uuid[])',[ids])
  assert not await d.one('SELECT user_id FROM sessions WHERE user_id=ANY($1::uuid[])',[ids])
  print('cleaned')
 finally:await d.close()
asyncio.run(main())
'''
    def manager_action(action):
        return run(['docker','exec','-i','-u','lion','-w','/workspace/HappyNewMah',
                    '-e','HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env','happynewmah-manager',
                    '.venv/bin/python','-',action],data=manager_script.encode(),timeout=60).stdout.strip()
    assert manager_action('validate')==b'validated'
    pid=meta.get('protocolProcessPid')
    if type(pid) is int and Path('/proc',str(pid)).exists():
        command=Path('/proc',str(pid),'cmdline').read_bytes().split(b'\x00')
        if command[0]!=str(CLIENT).encode():raise RuntimeError('Recorded diagnostic PID was reused')
        os.kill(pid,signal.SIGINT)
        for _ in range(80):
            if not Path('/proc',str(pid)).exists():break
            time.sleep(.1)
        else:
            # A completed orphan can remain a zombie until its original parent reaps it.
            marker=Path('/proc',str(pid),'stat').read_text().split(') ',1)[1].split()[0]
            if marker!='Z':raise RuntimeError('Diagnostic process did not stop')
    for key in ('browser','user'):
        owner=meta[key]['owner'];record=Path('/var/lib/happynewmah-runtime')/(owner+'.json')
        current=json.loads(record.read_text())
        if current['container_id']!=meta[key]['containerId'] or current['user_id']!=owner:
            raise RuntimeError('Fixture container identity changed; refusing cleanup')
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(180);connection.connect('/run/happynewmah-runtime/control.sock')
            connection.sendall(json.dumps({'op':'delete_user','user_id':owner,'purge_data':True}).encode()+b'\n')
            response=json.loads(connection.makefile('rb').readline())
        if not response.get('ok'):raise RuntimeError('Fixture controller purge failed')
        state=json.loads(record.read_text())
        if state['state']!='purged' or state.get('container_id') or Path(current['storage_path']).exists():
            raise RuntimeError('Fixture runtime purge not confirmed')
        if Path('/opt/HappyNewMah-user-postgresql',owner).exists():raise RuntimeError('Fixture database files remain')
        record.unlink()
        policy=Path('/var/lib/happynewmah-environment')/(owner+'.json')
        if policy.exists():
            info=policy.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=0:raise RuntimeError('Unexpected fixture policy cache')
            policy.unlink()
    config=json.loads(Path('/etc/happynewmah-runtime/config.json').read_text())
    for owner in owners:
        registration=Path(config['proxy_users_dir'])/(owner+'.json')
        if registration.exists():
            info=registration.lstat()
            value=json.loads(registration.read_text())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or value.get('user_id')!=owner:
                raise RuntimeError('Unexpected fixture model proxy registration')
            registration.unlink()
    for _ in range(60):
        if not any((Path(config['proxy_sockets_dir'])/owner/'model.sock').exists() for owner in owners):break
        time.sleep(.2)
    else:raise RuntimeError('Fixture model proxy listener remained active')
    for owner in owners:
        folder=Path(config['proxy_sockets_dir'])/owner
        if folder.exists():folder.rmdir()
    assert manager_action('delete')==b'cleaned'
    # Give the network/device/site brokers one normal reconciliation interval.
    time.sleep(3)
    after={item['Names']:item['ID'] for item in (json.loads(line) for line in run(['docker','ps','--no-trunc','--format','{{json .}}']).stdout.decode().splitlines())}
    if preserved!=after:raise RuntimeError('The preserved production running-container set changed')
    for owner in owners:
        for path in (Path('/var/lib/happynewmah-runtime')/(owner+'.json'),Path('/var/lib/happynewmah-runtime-data')/owner,
                     Path('/opt/HappyNewMah-user-postgresql')/owner,Path('/var/lib/happynewmah-environment')/(owner+'.json')):
            if path.exists():raise RuntimeError('Fixture files remain after cleanup')
    result={'temporaryUsersRemoved':2,'temporaryGroupRemoved':True,'temporaryDevicesAndPairingsRemoved':True,
            'temporarySessionsAndOperationsRemoved':True,'temporaryRuntimeAndDatabaseContainersRemoved':4,
            'temporaryRuntimeAndDatabaseDataPurged':True,'temporaryRegistryAndPolicyCachesRemoved':True,
            'temporaryModelProxyRegistrationsAndSocketsRemoved':True,
            'diagnosticClientStopped':True,'originalContainerIdsAndRunningSetPreserved':True,'errors':[]}
    evidence(cleanup=result)
    PRIVATE.unlink()
    print(json.dumps({'cleanup':result}),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',choices=('prepare','initialize','platform','client','shell','isolation','cleanup'))
    args=parser.parse_args()
    if args.stage=='prepare':prepare();return
    meta=metadata()
    globals()[args.stage](meta)


if __name__=='__main__':main()
