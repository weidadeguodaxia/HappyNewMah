#!/usr/bin/env python3
"""Disposable real-container verification; never touches registered users.

Run as host root. Creates two network=none containers with the current immutable
user image, a temporary registry, gateway sockets and project fixtures. Always
removes the temporary containers and files. Can also run with systemd-run's
PrivateTmp/ProtectSystem/ProtectHome/NoNewPrivileges settings.
"""
import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
if not (HERE/'sites_contract.py').exists():
    spec=importlib.util.spec_from_file_location('sites_contract',HERE/'contract.py')
    contract=importlib.util.module_from_spec(spec);sys.modules['sites_contract']=contract;spec.loader.exec_module(contract)
import host_sites
import site_gateway

APP='''import base64,hashlib,http.server,json,os,time
class Handler(http.server.BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*_): pass
 def do_POST(self):
  data=self.rfile.read(int(self.headers['Content-Length']))
  self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
 def do_GET(self):
  if self.path=='/ws':
   key=base64.b64encode(hashlib.sha1((self.headers['Sec-WebSocket-Key']+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',key);self.end_headers();self.wfile.flush()
   frame=self.rfile.read(2);mask=self.rfile.read(4);data=self.rfile.read(frame[1]&127)
   text=bytes(v^mask[i%4] for i,v in enumerate(data))
   self.wfile.write(bytes([129,len(text)])+text);self.wfile.flush();self.close_connection=True;return
  if self.path=='/sse':
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Connection','close');self.end_headers()
   self.wfile.write(b'data: first\\n\\n');self.wfile.flush();time.sleep(.4);self.wfile.write(b'data: second\\n\\n');self.wfile.flush();self.close_connection=True;return
  data=json.dumps({'owner':OWNER,'uid':os.getuid(),'database':os.getenv('PGSERVICE'),'secrets':any(os.getenv(k) for k in ('DATABASE_URL','OPENAI_API_KEY'))}).encode()
  self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
http.server.ThreadingHTTPServer(('127.0.0.1',3000),Handler).serve_forever()
'''


def docker(args,data=None):
    result=subprocess.run(['/usr/bin/docker','--host','unix:///var/run/docker.sock',*args],
        input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=35)
    if result.returncode: raise RuntimeError('Disposable Docker verification command failed')
    return result.stdout


def helper(container,request):
    payload={'runtime_sites.py':(HERE/'runtime_sites.py').read_text(),
        'sites_contract.py':(HERE/('sites_contract.py' if (HERE/'sites_contract.py').exists() else 'contract.py')).read_text(),
        'request':request}
    raw=docker(['exec','-i','--user','10000:10000',container,'/usr/local/bin/python','-I','-B','-c',host_sites.BOOTSTRAP],json.dumps(payload).encode())
    value=json.loads(raw)
    if value.get('ok') is not True: raise RuntimeError('Tenant helper verification rejected: '+str(value.get('error')))
    return value


def write_manifest(root,owner,site,container,instance,version,enabled=True):
    value={'user_id':owner,'policy_version':version,'sites':[dict(site,enabled=enabled,version=version)],
        'updated':time.time(),'container_id':container,'instance':instance,'ready':True,'runtime_running':True}
    path=root/'owners'/(owner+'.json');path.write_text(json.dumps(value));path.chmod(0o600)
    return value


async def request(path,route='/',body=None):
    reader,writer=await asyncio.open_unix_connection(str(path))
    try:
        verb='POST' if body is not None else 'GET'
        headers=f'{verb} {route} HTTP/1.1\r\nHost: verification.invalid\r\nConnection: close\r\n'
        if body is not None: headers+=f'Content-Length: {len(body)}\r\n'
        writer.write(headers.encode()+b'\r\n'+(body or b''));await writer.drain()
        response=await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),5)
        if b'200 OK' not in response: raise AssertionError('Unexpected application response')
        data=await asyncio.wait_for(reader.read(),5)
        return data
    finally:
        writer.close();await writer.wait_closed()


async def verify(root,containers):
    (root/'owners').mkdir(mode=0o700)
    rows=[]
    image=json.loads(Path('/etc/happynewmah-runtime/config.json').read_text())['image']
    for index in range(2):
        owner,project_id,instance=str(uuid4()),str(uuid4()),str(uuid4())
        runtime=root/('tenant-'+str(index));project=runtime/'workspaces/projects'/project_id
        project.mkdir(parents=True)
        (project/'app.py').write_text('OWNER='+repr(owner)+'\n'+APP)
        (runtime/'codex').mkdir()
        with sqlite3.connect(runtime/'codex/web-chat.sqlite3') as db:
            db.execute('CREATE TABLE projects(id TEXT,name TEXT,path TEXT,managed INTEGER)')
            db.execute('INSERT INTO projects VALUES(?,?,?,?)',(project_id,'Verification project','projects/'+project_id,1))
        for folder,dirs,files in os.walk(runtime):
            os.chown(folder,10000,10000)
            for filename in files: os.chown(Path(folder)/filename,10000,10000)
        container=docker(['run','-d','--name','hnm-sites-verify-'+owner,'--network','none','--read-only',
            '--cap-drop','ALL','--security-opt','no-new-privileges','--pids-limit','64','--memory','128m','--cpus','.5',
            '--user','10000:10000','--label','app=happynewmah-runtime','--label','owner='+owner,'--label','instance='+instance,
            '--mount','type=bind,src='+str(runtime)+',dst=/runtime','--tmpfs','/tmp:rw,nosuid,nodev,size=8m,uid=10000,gid=10000',
            '--entrypoint','/usr/local/bin/python',image,'-c','import time;time.sleep(900)']).decode().strip()
        containers.append(container)
        site={'id':str(uuid4()),'projectId':project_id,'slug':'verify-'+owner[:8],'port':3000,'enabled':True,
            'command':'python -u app.py','autostart':True,'version':1}
        answer=await asyncio.to_thread(helper,container,{'action':'sync','sites':[site],'policy_version':1})
        if len(answer['sites'])!=1: raise AssertionError('Missing actual site')
        write_manifest(root,owner,site,container,instance,1)
        rows.append((owner,project_id,instance,container,site))
    gateway=site_gateway.Gateway(root,root/'sockets',root/'nginx-include.conf',reload=False)
    try:
        await gateway.reconcile()
        for owner,_,_,container,site in rows:
            path=root/'sockets'/(site['id']+'.sock')
            for retry in range(30):
                try: response=json.loads(await request(path));break
                except (OSError,ValueError,asyncio.IncompleteReadError): await asyncio.sleep(.1)
            assert response['owner']==owner and response['uid']==10000
            assert response['database']=='workspace' and not response['secrets']
            content=os.urandom(262144)
            assert await request(path,'/echo',content)==content
        owner,project_id,instance,container,site=rows[0]
        path=root/'sockets'/(site['id']+'.sock')
        # Observe the first SSE event before the delayed second event.
        reader,writer=await asyncio.open_unix_connection(str(path))
        writer.write(b'GET /sse HTTP/1.1\r\nHost: verification.invalid\r\n\r\n');await writer.drain()
        await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),5)
        before=time.monotonic(); first=await asyncio.wait_for(reader.readuntil(b'first'),5)
        second=await asyncio.wait_for(reader.readuntil(b'second'),5)
        assert time.monotonic()-before>=.25 and b'first' in first and b'second' in second
        writer.close();await writer.wait_closed()
        # RFC 6455 handshake and a masked frame survive the binary bridge.
        reader,writer=await asyncio.open_unix_connection(str(path))
        writer.write(b'GET /ws HTTP/1.1\r\nHost: verification.invalid\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n');await writer.drain()
        assert b'101 Switching Protocols' in await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),5)
        mask=b'1234';message=b'ping'
        writer.write(b'\x81\x84'+mask+bytes(c^mask[i%4] for i,c in enumerate(message)));await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(6),5)==b'\x81\x04ping'
        writer.close();await writer.wait_closed()
        # Revoke while an actual streaming client remains connected.
        reader,writer=await asyncio.open_unix_connection(str(path))
        writer.write(b'GET /sse HTTP/1.1\r\nHost: verification.invalid\r\n\r\n');await writer.drain()
        await asyncio.wait_for(reader.readuntil(b'first'),5)
        write_manifest(root,owner,site,container,instance,2,enabled=False)
        await gateway.reconcile()
        assert not path.exists()
        await asyncio.wait_for(reader.read(),5)
        writer.close();await writer.wait_closed()
        ack=json.loads((root/'applied'/(owner+'.json')).read_text())
        assert ack['policy_version']==2
        other=rows[1]
        assert json.loads(await request(root/'sockets'/(other[4]['id']+'.sock')))['owner']==other[0]
        # Disable supervisor process; a regular sync does not resurrect it.
        await asyncio.to_thread(helper,container,{'action':'sync','sites':[dict(site,enabled=False,version=2)],'policy_version':2})
        answer=await asyncio.to_thread(helper,container,{'action':'status'})
        assert answer['sites'][0]['status']=='disabled' and answer['sites'][0]['process']['state']=='stopped'
        # Container restart loses tmp/control but keeps persistent autostart spec.
        await asyncio.to_thread(helper,container,{'action':'sync','sites':[dict(site,version=3)],'policy_version':3})
        await asyncio.to_thread(docker,['restart',container])
        answer=await asyncio.to_thread(helper,container,{'action':'status'})
        assert answer['sites'][0]['process']['state']=='running'
        # The pinned namespace changes; reconciliation never reuses the other
        # user's namespace or routes solely by an application port number.
        write_manifest(root,owner,site,container,instance,3)
        await gateway.reconcile()
        for _ in range(30):
            try:
                if json.loads(await request(path))['owner']==owner:break
            except (OSError,ValueError,asyncio.IncompleteReadError):pass
            await asyncio.sleep(.1)
        else: raise AssertionError('Rebuilt namespace did not recover')
        # Forced policy expiry must revoke ingress even if the backend is down.
        config=root/'owners'/(owner+'.json');value=json.loads(config.read_text());value['updated']=time.time()-121
        config.write_text(json.dumps(value));config.chmod(0o600)
        await gateway.reconcile();assert not path.exists()
        print(json.dumps({'ok':True,'checks':['two-network-none-users','same-port-isolation','UID10000','sanitized-environment',
            'binary-upload','SSE-unbuffered','WebSocket','live-revocation','ack-before-release','other-user-preserved',
            'process-disable','autostart-after-container-restart','namespace-recovery','policy-expiry']}))
    finally:
        for key in list(gateway.routes): await gateway.remove(key)


def main():
    if os.geteuid()!=0: raise SystemExit('Host root is required for disposable namespace verification')
    containers=[]
    try:
        with tempfile.TemporaryDirectory(prefix='hnm-sites-verify-',dir='/opt') as folder:
            try: asyncio.run(verify(Path(folder),containers))
            finally:
                for container in containers:
                    with contextlib.suppress(Exception): docker(['rm','-f',container])
    finally:
        for container in containers:
            with contextlib.suppress(Exception): docker(['rm','-f',container])


if __name__=='__main__':main()
