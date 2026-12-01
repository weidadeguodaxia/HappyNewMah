#!/usr/bin/env python3
"""Root-owned, fail-closed ingress to registered tenant loopback services."""
import argparse
import asyncio
import contextlib
from dataclasses import dataclass, field
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parent))
from sites_contract import canonical_uuid, validate_sites

ROOT=Path('/var/lib/happynewmah-sites')
SOCKETS=Path('/run/happynewmah-sites')
CONFIG=Path('/etc/happynewmah-sites/conf.d/sites.conf')
FRONTEND_MODES=('development','production')
BRIDGE=Path(__file__).resolve().parent/'site_bridge.py'
TTL=120
MAX_CONNECTIONS=256
MAX_SITE_CONNECTIONS=32
CONTAINER_ID=re.compile(r'[a-f0-9]{64}\Z')


def safe_read(path,limit=196608):
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(descriptor,'rb') as handle:
        value=os.fstat(handle.fileno())
        if value.st_uid!=0 or value.st_mode&0o077 or not stat.S_ISREG(value.st_mode): raise ValueError('Unsafe manifest')
        data=handle.read(limit+1)
    if len(data)>limit: raise ValueError('Manifest too large')
    return json.loads(data)


def load_manifests(root=ROOT,now=None):
    now=time.time() if now is None else now
    boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    boottime=time.clock_gettime(time.CLOCK_BOOTTIME)
    result={}
    for path in sorted((root/'owners').glob('*.json')):
        try:
            owner=canonical_uuid(path.stem); value=safe_read(path)
            if (value.get('user_id')!=owner or not value.get('ready',False)
                    or type(value.get('updated')) not in (int,float)
                    or type(value.get('policy_version')) is not int): continue
            if 'boot_id' in value or 'updated_boottime' in value:
                # BOOTTIME includes suspend, ignores NTP, and is valid only
                # within the recorded boot. Never reopen a pre-reboot lease.
                if (value.get('boot_id')!=boot_id
                        or type(value.get('updated_boottime')) not in (int,float)
                        or not -5<=boottime-value['updated_boottime']<=TTL): continue
            elif not -5<=now-value['updated']<=TTL:
                # Rolling-upgrade compatibility; the next sync adds boot data.
                continue
            if value.get('container_id') is not None:
                if not isinstance(value['container_id'],str) or not CONTAINER_ID.fullmatch(value['container_id']): continue
                canonical_uuid(value['instance'])
            validate_sites(value['sites'])
            result[owner]=value
        except (OSError,ValueError,KeyError,TypeError,AttributeError): continue
    return result


def desired_sites(root=ROOT,now=None,manifests=None):
    manifests=load_manifests(root,now) if manifests is None else manifests
    result=[]
    for owner,value in manifests.items():
        if not value.get('container_id') or not value.get('runtime_running',False): continue
        for site in value['sites']:
            if site['enabled']:
                result.append({**site,'owner':owner,'container_id':value['container_id'],'instance':value['instance']})
    # No first-writer wins on corrupted or racing duplicate global names. Fail
    # closed for every claimant until the control plane has reconciled it.
    counts={}
    for value in result: counts[value['slug']]=counts.get(value['slug'],0)+1
    return [v for v in result if counts[v['slug']]==1]


def open_namespace(value):
    identity=value['container_id']
    if not CONTAINER_ID.fullmatch(identity): raise ValueError('Invalid container')
    template='{{.Id}}\n{{.State.Pid}}\n{{.State.Running}}\n{{index .Config.Labels "owner"}}\n{{index .Config.Labels "instance"}}\n{{index .Config.Labels "app"}}'
    result=subprocess.run(['/usr/bin/docker','--host','unix:///var/run/docker.sock','inspect','--format',template,identity],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5,
        env={'PATH':'/usr/bin:/bin','HOME':'/root','LANG':'C.UTF-8'})
    parts=result.stdout.decode().strip().splitlines()
    if result.returncode or len(parts)!=6 or parts[0]!=identity or parts[2]!='true' or parts[3]!=value['owner'] or parts[4]!=value['instance'] or parts[5]!='happynewmah-runtime':
        raise ValueError('Container identity mismatch')
    pid=int(parts[1])
    if pid<=1: raise ValueError('Invalid namespace PID')
    folder=Path('/proc')/str(pid)
    # The cgroup check binds the proc PID to the immutable Docker ID before and
    # after opening its namespace FD, guarding process-ID reuse.
    if identity not in (folder/'cgroup').read_text(): raise ValueError('Container cgroup mismatch')
    descriptor=os.open(folder/'ns/net',os.O_RDONLY)
    try:
        if identity not in (folder/'cgroup').read_text(): raise ValueError('Container cgroup changed')
        if os.fstat(descriptor).st_ino==os.stat('/proc/self/ns/net').st_ino:
            raise ValueError('Host network is forbidden')
        return descriptor
    except Exception:
        os.close(descriptor); raise


def frontend_mode(config=CONFIG):
    path=Path(config).with_name('frontend-mode.json')
    try: value=safe_read(path,128)
    except FileNotFoundError: return 'development'
    if not isinstance(value,dict) or set(value)!={'mode'} or value['mode'] not in FRONTEND_MODES:
        raise ValueError('Invalid frontend mode')
    return value['mode']


def render_nginx(sites,socket_dir=SOCKETS,mode='development'):
    """An http-context include for the dedicated local nginx instance."""
    if mode not in FRONTEND_MODES: raise ValueError('Invalid frontend mode')
    frontend_port=5173 if mode=='development' else 4174
    lines=['server { listen 8443 ssl default_server; server_name _; return 444; }',
        'server {', ' listen 8443 ssl;', ' server_name hnm.151051.xyz;',
        ' location ^~ /internal/ { return 404; }',
        ' location = /internal { return 404; }',
        ' location ~ ^/(api|device)(/|$) {', '  proxy_pass http://10.88.2.8:4174;',
        '  proxy_http_version 1.1;', '  proxy_set_header Host hnm.151051.xyz;',
        '  proxy_set_header X-Forwarded-Proto https;',
        '  proxy_set_header Upgrade $http_upgrade;', '  proxy_set_header Connection $hnm_connection_upgrade;',
        '  proxy_buffering off;', '  proxy_read_timeout 600s;', ' }',
        ' location / {', f'  proxy_pass http://10.88.2.8:{frontend_port};',
        '  proxy_http_version 1.1;', '  proxy_set_header Host hnm.151051.xyz;',
        '  proxy_set_header X-Forwarded-Proto https;',
        '  proxy_set_header Upgrade $http_upgrade;', '  proxy_set_header Connection $hnm_connection_upgrade;',
        '  proxy_buffering off;', '  proxy_read_timeout 600s;', ' }', '}']
    for site in sorted(sites,key=lambda s:s['slug']):
        # Both values have already crossed the strict contract; defend the
        # renderer independently so it cannot become nginx text interpolation.
        canonical_uuid(site['id'])
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',site['slug']): raise ValueError('Invalid hostname')
        path=Path(socket_dir)/(site['id']+'.sock')
        if any(c in str(path) for c in ' \n\r;{}'): raise ValueError('Invalid socket directory')
        lines += ['server {', ' listen 8443 ssl;', f' server_name {site["slug"]}.site.hnm.151051.xyz;',
            ' client_max_body_size 32m;', ' location / {',
            f'  proxy_pass http://unix:{path}:;', '  proxy_http_version 1.1;',
            '  proxy_set_header Host $host;', '  proxy_set_header X-Forwarded-Proto https;',
            '  proxy_set_header Upgrade $http_upgrade;', '  proxy_set_header Connection $hnm_connection_upgrade;',
            '  proxy_connect_timeout 5s;', '  proxy_read_timeout 600s;',
            '  proxy_send_timeout 600s;', '  proxy_buffering off;', '  proxy_request_buffering off;',
            '  proxy_hide_header X-Powered-By;', ' }', '}']
    return '\n'.join(lines)+'\n'


@dataclass
class Route:
    value:dict
    namespace:int
    server:object=None
    tasks:set=field(default_factory=set)

    @property
    def key(self):
        value=self.value
        return tuple(value[k] for k in ('owner','id','version','slug','port','container_id','instance'))


class Gateway:
    def __init__(self,root=ROOT,sockets=SOCKETS,config=CONFIG,reload=False):
        self.root,self.sockets,self.config=Path(root),Path(sockets),Path(config)
        self.reload=reload; self.routes={}; self.active=0; self.applied_content=None
        self.gid=grp.getgrnam('www-data').gr_gid
        self.sockets.mkdir(parents=True,exist_ok=True,mode=0o750)
        info=self.sockets.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:
            raise ValueError('Invalid socket directory')
        os.chown(self.sockets,0,self.gid); os.chmod(self.sockets,0o750)

    async def connect(self,route,reader,writer):
        task=asyncio.current_task()
        if self.active>=MAX_CONNECTIONS or len(route.tasks)>=MAX_SITE_CONNECTIONS or self.routes.get(route.value['id']) is not route:
            writer.close(); await writer.wait_closed(); return
        route.tasks.add(task); self.active+=1
        process=None
        async def incoming():
            while True:
                chunk=await asyncio.wait_for(reader.read(65536),timeout=600)
                if not chunk:
                    process.stdin.close(); break
                process.stdin.write(chunk); await process.stdin.drain()
        async def outgoing():
            while True:
                chunk=await asyncio.wait_for(process.stdout.read(65536),timeout=600)
                if not chunk: break
                writer.write(chunk); await writer.drain()
        try:
            process=await asyncio.create_subprocess_exec('/usr/bin/nsenter',f'--net=/proc/self/fd/{route.namespace}',
                '--','/usr/bin/python3','-I','-B',str(BRIDGE),str(route.value['port']),
                pass_fds=(route.namespace,),stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,
                env={'PATH':'/usr/bin:/bin','HOME':'/nonexistent','LANG':'C.UTF-8'})
            upload=asyncio.create_task(incoming()); download=asyncio.create_task(outgoing())
            try:
                # Download ending closes a response; upload EOF still allows the
                # peer to finish a half-closed request or a long stream.
                done,_=await asyncio.wait((upload,download),return_when=asyncio.FIRST_COMPLETED)
                if download not in done:
                    await download
            finally:
                upload.cancel(); download.cancel()
                await asyncio.gather(upload,download,return_exceptions=True)
        except (OSError,asyncio.TimeoutError,ConnectionError,asyncio.CancelledError): pass
        finally:
            if process is not None:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError): process.kill()
                with contextlib.suppress(Exception): await process.wait()
            writer.close()
            with contextlib.suppress(Exception): await writer.wait_closed()
            route.tasks.discard(task); self.active-=1

    async def remove(self,key):
        route=self.routes.pop(key)
        route.server.close()
        # Python 3.13 waits for accepted connections in Server.wait_closed().
        # Revoke those connections first, including long-lived WebSockets/SSE.
        tasks=list(route.tasks)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await route.server.wait_closed()
        os.close(route.namespace)
        with contextlib.suppress(FileNotFoundError): (self.sockets/(key+'.sock')).unlink()

    def write_nginx(self):
        content=render_nginx([r.value for r in self.routes.values()],self.sockets,frontend_mode(self.config))
        old=self.config.read_bytes() if self.config.exists() else None
        identical=old is not None and old.decode()==content
        if identical and (not self.reload or self.applied_content==content): return
        self.config.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
        path=self.config.with_suffix('.pending')
        if not identical:
            # The directory is root-owned; never open a tenant-provided path.
            descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o644)
            with os.fdopen(descriptor,'w') as handle:
                handle.write(content); handle.flush(); os.fsync(handle.fileno())
            os.replace(path,self.config)
        if self.reload:
            try:
                subprocess.run(['/usr/sbin/nginx','-t','-c','/etc/happynewmah-sites/nginx.conf'],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5,check=True)
                subprocess.run(['/usr/bin/systemctl','reload','happynewmah-sites-nginx.service'],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5,check=True)
                self.applied_content=content
            except (OSError,subprocess.SubprocessError):
                # A failed reload must never be mistaken for an applied file on
                # the next pass. Even identical files need one successful reload
                # after a gateway restart before acknowledgements are emitted.
                self.applied_content=None
                if old is not None:
                    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o644)
                    with os.fdopen(descriptor,'wb') as handle:
                        handle.write(old); handle.flush(); os.fsync(handle.fileno())
                    os.replace(path,self.config)
                else: self.config.unlink(missing_ok=True)
                raise

    def acknowledge(self,manifests):
        if self.reload:
            status=subprocess.run(['/usr/bin/systemctl','is-active','--quiet','happynewmah-sites-nginx.service'],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5)
            if status.returncode: return
        folder=self.root/'applied'
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        info=folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o077:
            raise ValueError('Unsafe acknowledgement directory')
        for owner,manifest in manifests.items():
            if manifest.get('runtime_running'):
                expected={s['id'] for s in manifest['sites'] if s['enabled']}
                actual={key for key,route in self.routes.items() if route.value['owner']==owner}
                if expected!=actual: continue
            digest=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            value={'user_id':owner,'policy_version':manifest['policy_version'],'manifest_hash':digest,'applied':time.time()}
            descriptor,name=tempfile.mkstemp(prefix='.applied-',dir=folder)
            try:
                with os.fdopen(descriptor,'w') as handle:
                    json.dump(value,handle); handle.flush(); os.fsync(handle.fileno())
                os.replace(name,folder/(owner+'.json'))
            finally:
                with contextlib.suppress(FileNotFoundError): os.unlink(name)

    async def reconcile(self):
        manifests=load_manifests(self.root)
        desired={v['id']:v for v in desired_sites(self.root,manifests=manifests)}
        for key in list(self.routes):
            value=desired.get(key)
            candidate=tuple(value[k] for k in ('owner','id','version','slug','port','container_id','instance')) if value else None
            if self.routes[key].key!=candidate: await self.remove(key)
        # Revalidate Docker namespace identity every pass even if a manifest is
        # unchanged. Held FDs never silently retarget a rebuilt container.
        namespaces={}
        for key,value in desired.items():
            owner=value['owner']
            if owner not in namespaces:
                try: namespaces[owner]=await asyncio.to_thread(open_namespace,value)
                except (OSError,ValueError,subprocess.SubprocessError): namespaces[owner]=None
            descriptor=namespaces[owner]
            if descriptor is None:
                if key in self.routes: await self.remove(key)
                continue
            if key in self.routes:
                if os.fstat(self.routes[key].namespace).st_ino==os.fstat(descriptor).st_ino: continue
                await self.remove(key)
            route=Route(value,os.dup(descriptor))
            path=self.sockets/(key+'.sock')
            with contextlib.suppress(FileNotFoundError): path.unlink()
            route.server=await asyncio.start_unix_server(lambda r,w,rt=route:self.connect(rt,r,w),path=str(path),backlog=32)
            os.chown(path,0,self.gid); os.chmod(path,0o660)
            self.routes[key]=route
        for descriptor in namespaces.values():
            if descriptor is not None: os.close(descriptor)
        self.write_nginx()
        self.acknowledge(manifests)

    async def run(self):
        stop=asyncio.Event(); loop=asyncio.get_running_loop()
        for sig in (signal.SIGTERM,signal.SIGINT): loop.add_signal_handler(sig,stop.set)
        try:
            while not stop.is_set():
                try: await self.reconcile()
                except Exception:
                    # No user commands, request contents, tokens or application
                    # logs are ever included in gateway diagnostics.
                    print('Site gateway reconciliation unavailable',file=sys.stderr,flush=True)
                try: await asyncio.wait_for(stop.wait(),timeout=2)
                except asyncio.TimeoutError: pass
        finally:
            for key in list(self.routes): await self.remove(key)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--reload-nginx',action='store_true')
    parser.add_argument('--render',action='store_true')
    args=parser.parse_args()
    if args.render:
        print(render_nginx(desired_sites(),mode=frontend_mode()),end=''); return
    asyncio.run(Gateway(reload=args.reload_nginx).run())


if __name__=='__main__': main()
