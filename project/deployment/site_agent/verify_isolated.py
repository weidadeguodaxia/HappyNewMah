#!/usr/bin/env python3
"""Two disposable network=none containers exercise the real kernel boundary.

No registered production users, credentials or running services are modified.
A separate UID3122 test HTTP peer validates an ephemeral independent HMAC key.
All temporary containers, processes and files are removed in finally blocks.
"""
import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import broker

CLIENT="""import json,socket,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(20)
try:
 s.connect(sys.argv[1]);s.sendall(sys.stdin.buffer.read(32768))
 data=bytearray()
 while len(data)<262144:
  part=s.recv(65536)
  if not part:break
  data.extend(part)
  if b'\\n' in part:break
 print(data.decode().strip() or json.dumps({'transportError':'EOF'}))
except OSError as e:print(json.dumps({'transportError':type(e).__name__}))
finally:s.close()
"""


def docker(args,data=None,timeout=30):
    value=subprocess.run(['/usr/bin/docker','--host','unix:///var/run/docker.sock',*args],input=data,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if value.returncode:raise RuntimeError('Disposable site-agent Docker verification failed')
    return value.stdout


def record(registry,identity,state='ready'):
    path=registry/(identity.owner+'.json')
    temp=path.with_suffix('.pending')
    temp.write_text(json.dumps({'user_id':identity.owner,'name':identity.name,'container_id':identity.container_id,
        'instance':identity.instance,'state':state}));temp.chmod(0o600);temp.replace(path)


def raw_call(container,path,value=None,raw=None,user='10000:10000'):
    raw=json.dumps(value,separators=(',',':')).encode()+b'\n' if raw is None else raw
    out=docker(['exec','-i','--user',user,container,'/usr/local/bin/python','-I','-B','-c',CLIENT,path],raw)
    return json.loads(out)


async def call(container,path='/run/hm-postgresql/client/site-agent.sock',value=None,**kwargs):
    return await asyncio.to_thread(raw_call,container,path,value or {'action':'whoami','params':{}},**kwargs)


def launch(image,owner,instance,runtime,client,cross=None):
    args=['run','-d','--name','happynewmah-runtime-'+owner,'--network','none','--read-only','--cap-drop','ALL',
        '--security-opt','no-new-privileges','--pids-limit','64','--memory','128m','--cpus','.5','--user','10000:10000',
        '--label','app=happynewmah-runtime','--label','owner='+owner,'--label','instance='+instance,
        '--mount','type=bind,src='+str(runtime)+',dst=/runtime',
        '--mount','type=bind,src='+str(client)+',dst=/run/hm-postgresql/client,readonly',
        '--tmpfs','/tmp:rw,nosuid,nodev,size=8m,uid=10000,gid=10000']
    if cross:args+=['--mount','type=bind,src='+str(cross)+',dst=/other-client,readonly']
    args+=['--entrypoint','/usr/local/bin/python',image,'-c','import time;time.sleep(900)']
    return docker(args).decode().strip()


async def verify(root,containers,background):
    root.chmod(0o755)
    registry=root/'registry';registry.mkdir(mode=0o700)
    clients=root/'clients';clients.mkdir(mode=0o755)
    platform=root/'platform';platform.mkdir(mode=0o700);os.chown(platform,3122,3122)
    private=root/'bridge.key';testkey=secrets.token_hex(32);private.write_text(testkey);private.chmod(0o600)
    platform_unit='hnm-site-agent-test-platform-'+uuid4().hex[:10]
    peer=subprocess.Popen(['systemd-run','--quiet','--collect','--pipe','--unit='+platform_unit,
        '--property=NoNewPrivileges=yes',
        '--property=ProtectSystem=strict','--property=ReadWritePaths='+str(platform),
        '/usr/bin/setpriv','--reuid=3122','--regid=3122','--clear-groups',
        '/usr/bin/python3','-I','-B',str(HERE/'fake_platform.py')],stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    peer.unit=platform_unit
    background.append(peer)
    peer.stdin.write(json.dumps({'socket':str(platform/'bridge.sock'),'key':testkey}).encode());peer.stdin.close()
    for _ in range(60):
        if (platform/'bridge.sock').exists():break
        if peer.poll() is not None:raise RuntimeError('Isolated platform peer failed')
        await asyncio.sleep(.05)
    else:raise RuntimeError('Isolated platform peer did not start')
    image=json.loads(Path('/etc/happynewmah-runtime/config.json').read_text())['image']
    owners=[str(uuid4()),str(uuid4())];rows=[]
    for index,owner in enumerate(owners):
        client=clients/owner/'client';client.mkdir(parents=True,mode=0o755);os.chown(client,0,10000)
        runtime=root/('runtime-'+str(index));(runtime/'codex/bin').mkdir(parents=True)
        if index==1:(runtime/'codex/bin/hnm-sites').write_text('USER_ALIAS_MUST_SURVIVE')
        for folder,dirs,files in os.walk(runtime):
            os.chown(folder,10000,10000)
            for file in files:os.chown(Path(folder)/file,10000,10000)
        instance=str(uuid4())
        container=await asyncio.to_thread(launch,image,owner,instance,runtime,client,clients/owners[0]/'client' if index else None)
        containers.append(container)
        identity=broker.Identity(owner,container,instance,'happynewmah-runtime-'+owner)
        record(registry,identity);rows.append((identity,runtime,client))
    instance=broker.Broker(broker.BridgeConfig(platform/'bridge.sock',private),registry,clients)
    try:
        await instance.reconcile()
        assert len(instance.listeners)==2
        for identity,runtime,client in rows:
            result=await call(identity.container_id)
            assert result['ok'] and result['status']==200 and result['result']['owner']==identity.owner
            assert result['result']['containerId']==identity.container_id and result['result']['instance']==identity.instance
            assert result['result']['signatureVerified'] and result['result']['platformUid']==3122
            info=(client/'site-agent.sock').stat()
            assert info.st_uid==0 and info.st_gid==10000 and stat.S_IMODE(info.st_mode)==0o660
        a,aruntime,aclient=rows[0];b,bruntime,bclient=rows[1]
        assert os.readlink(aruntime/'codex/bin/hnm-sites')=='/etc/codex/bin/hnm-sites'
        assert (bruntime/'codex/bin/hnm-sites').read_text()=='USER_ALIAS_MUST_SURVIVE'
        # A read-only bind mount permits socket connect but denies modification.
        output=await asyncio.to_thread(docker,['exec','--user','10000:10000',a.container_id,'/usr/local/bin/python','-c',
            "from pathlib import Path\ntry: Path('/run/hm-postgresql/client/not-allowed').write_text('x'); print('WRITABLE')\nexcept OSError: print('READ_ONLY')"])
        assert output.strip()==b'READ_ONLY'
        result=await call(a.container_id,user='0:0');assert result['status']==403
        result=await call(b.container_id,path='/other-client/site-agent.sock');assert result['status']==403
        assert result['result']['error']['code']=='SITE_AGENT_PEER_REJECTED'
        result=await call(a.container_id,value={'action':'whoami','params':{'ownerId':b.owner}});assert result['status']==400
        result=await call(a.container_id,raw=b'{"action":"list","params":{"data":"'+b'x'*17000+b'"}}\n');assert result['status'] in (400,413)
        result=await call(a.container_id,value={'action':'delete','params':{}})
        assert result=={'ok':False,'status':403,'result':{'error':{'code':'PERMISSION_DENIED','message':'Isolated policy denied'}}}
        # A host process with matching UID is still outside the tenant cgroup.
        response=await asyncio.to_thread(subprocess.run,['systemd-run','--quiet','--wait','--collect','--pipe',
            '--unit=hnm-site-agent-test-host-'+uuid4().hex[:10],
            '--property=NoNewPrivileges=yes','--property=ProtectSystem=strict',
            '/usr/bin/setpriv','--reuid=10000','--regid=10000','--clear-groups',
            '/usr/bin/python3','-I','-B','-c',CLIENT,str(aclient/'site-agent.sock')],
            input=b'{"action":"whoami","params":{}}\n',stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=10)
        assert response.returncode==0 and json.loads(response.stdout)['status']==403
        # An identity change immediately cancels an actual in-flight bridge.
        pending=asyncio.create_task(call(a.container_id,value={'action':'probe','params':{'waitSeconds':10}}))
        for _ in range(50):
            if instance.listeners[a.owner].tasks:break
            await asyncio.sleep(.02)
        await asyncio.sleep(.15)
        replacement=broker.Identity(a.owner,'b'*64,str(uuid4()),a.name)
        record(registry,replacement)
        await instance.reconcile()
        assert a.owner not in instance.listeners
        cancelled=await asyncio.wait_for(pending,3)
        assert cancelled.get('transportError')=='EOF',repr(cancelled)
        assert aclient.joinpath('site-agent.sock').exists() is False
        assert (await call(b.container_id))['ok']
        # A real replacement container gets a fresh listener and cannot inherit
        # the old instance's authenticated in-flight connection or registry ID.
        await asyncio.to_thread(docker,['rm','-f',a.container_id])
        new_id=await asyncio.to_thread(launch,image,a.owner,replacement.instance,aruntime,aclient)
        containers.append(new_id)
        replacement=broker.Identity(a.owner,new_id,replacement.instance,a.name)
        record(registry,replacement);await instance.reconcile()
        result=await call(new_id)
        assert result['ok'] and result['result']['containerId']==new_id and result['result']['instance']==replacement.instance
        # A stopped actual Docker state revokes its listener even while its
        # registry still says ready. The other user's listener remains usable.
        await asyncio.to_thread(docker,['stop','-t','1',new_id]);await instance.reconcile()
        assert a.owner not in instance.listeners and not (aclient/'site-agent.sock').exists()
        assert (await call(b.container_id))['ok']
        return {'ok':True,'checks':['two-network-none-containers','UID10000-kernel-peer','readonly-client-mount',
            'UID3122-platform-peer','independent-HMAC-envelope','container-root-rejected','cross-user-cgroup-rejected',
            'host-same-UID-rejected','caller-owner-spoof-rejected','request-size-bound','backend-policy-preserved',
            'alias-created-as-user','existing-user-alias-preserved','inflight-rebuild-cancelled','other-user-preserved',
            'real-container-replacement','stopped-container-listener-revoked']}
    finally:
        for owner in list(instance.listeners):await instance.remove(owner)


def execute(root):
    containers=[];background=[];cleanup_errors=[];result=None;failure=None
    try:
        result=asyncio.run(verify(root,containers,background))
    except Exception as error:
        failure=error
    finally:
        for container in containers:
            with contextlib.suppress(Exception):docker(['rm','-f',container])
        for process in background:
            if getattr(process,'unit',None):
                with contextlib.suppress(Exception):
                    subprocess.run(['systemctl','stop',process.unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if process.poll() is None:process.terminate()
            with contextlib.suppress(Exception):process.wait(timeout=3)
            if process.poll() is None:process.kill();process.wait()
        for container in containers:
            check=subprocess.run(['/usr/bin/docker','--host','unix:///var/run/docker.sock','inspect','--format','{{.Id}}',container],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if check.returncode==0:cleanup_errors.append('Temporary container still exists: '+container)
        for process in background:
            check=subprocess.run(['systemctl','is-active','--quiet',process.unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if check.returncode==0:cleanup_errors.append('Temporary platform unit still active')
    report={**(result or {}),'passed':failure is None and not cleanup_errors,'cleanupErrors':cleanup_errors}
    print(json.dumps(report),flush=True)
    if failure is not None:raise failure
    if cleanup_errors:raise RuntimeError('Disposable verification cleanup failed')


def main():
    if os.geteuid()!=0:raise SystemExit('Host root is required for isolated kernel verification')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path)
    args=parser.parse_args()
    if args.root is not None:
        broker.safe_directory(args.root)
        if any(args.root.iterdir()):raise SystemExit('Verification root must be empty')
        execute(args.root)
    else:
        with tempfile.TemporaryDirectory(prefix='sa-',dir='/opt') as folder:execute(Path(folder))


if __name__=='__main__':main()
