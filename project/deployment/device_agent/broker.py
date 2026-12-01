#!/usr/bin/env python3
"""Per-container device operation bridge, with kernel-authenticated identity.

No tenant receives a platform credential. Root maps a private, read-only mounted
Unix socket to a registered Docker identity, validates the caller's host PID and
cgroup, and signs one fixed internal HTTP request. This process never evaluates
tenant code or arbitrary host paths, URLs, Docker arguments or HTTP headers.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from uuid import UUID

CONFIG=Path('/etc/happynewmah-devices/agent.json')
REGISTRY=Path('/var/lib/happynewmah-runtime')
CLIENT_ROOT=Path('/opt/HappyNewMah-user-postgresql')
BRIDGE_SOCKET=Path('/opt/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock')
BRIDGE_KEY=Path('/etc/happynewmah-devices/agent-bridge.key')
LOCK=Path('/run/happynewmah-device-agent/broker.lock')
PLATFORM_UID=3122
TENANT_UID=10000
MAX_REQUEST=16*1024
MAX_RESPONSE=192*1024
MAX_FILE_RESPONSE=1536*1024
MAX_HEADER=16*1024
MAX_GLOBAL=32
MAX_OWNER=4
MAX_LARGE_READS=8
READ_TIMEOUT=5
HTTP_TIMEOUT=55
REQUEST_TIMEOUT=60
POLL_INTERVAL=2
ACTIONS=frozenset(('whoami','list','task','tasks','status','cancel','file.meta','file.read'))
FORBIDDEN=frozenset(('owner','ownerId','user_id','containerId','instance','path','url','socket'))
CONTAINER=re.compile(r'[a-f0-9]{64}\Z')

ALIAS_CODE="""import os,pathlib
try:
 p=pathlib.Path('/runtime/codex/bin')
 if not p.is_symlink():
  p.mkdir(parents=True,exist_ok=True)
  target=p/'hnm-devices'
  if not os.path.lexists(target):
   try: target.symlink_to('/etc/codex/bin/hnm-devices')
   except FileExistsError: pass
except OSError: pass
"""


class BrokerError(Exception):
    def __init__(self,status,code,message):
        self.status,self.code,self.message=status,code,message
        super().__init__(code)


def reject(status,code,message):
    raise BrokerError(status,code,message)


def canonical_uuid(value):
    if not isinstance(value,str) or str(UUID(value))!=value:
        raise ValueError('Non-canonical UUID')
    return value


def json_object(raw):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result: raise ValueError('Duplicate JSON field')
            result[key]=value
        return result
    value=json.loads(raw,object_pairs_hook=unique,
        parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Non-finite JSON number')))
    if not isinstance(value,dict): raise ValueError('JSON object required')
    return value


def validate_request(raw):
    if not isinstance(raw,bytes) or len(raw)>MAX_REQUEST or not raw.endswith(b'\n') or b'\n' in raw[:-1]:
        reject(400,'DEVICE_AGENT_INVALID_REQUEST','请求须为不超过16 KiB的单行JSON')
    try:
        value=json_object(raw)
        if set(value)!={'action','params'} or value['action'] not in ACTIONS or not isinstance(value['params'],dict):
            raise ValueError()
        if set(value['params'])&FORBIDDEN: raise ValueError()
        # Ensure strings contain valid UTF-8 before they enter a signed envelope.
        json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf-8')
        return value
    except (ValueError,TypeError,UnicodeError,RecursionError):
        reject(400,'DEVICE_AGENT_INVALID_REQUEST','不支持的操作或请求字段')


def secure_read(path,limit=65536,uid=0,mode=0o600):
    descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(descriptor,'rb') as handle:
        info=os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or stat.S_IMODE(info.st_mode)!=mode:
            raise ValueError('Unsafe private file')
        data=handle.read(limit+1)
    if len(data)>limit: raise ValueError('Private file too large')
    return data


def safe_directory(path,owner=0,private=False):
    info=path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner or info.st_mode&(0o077 if private else 0o022):
        raise ValueError('Unsafe directory')


@dataclass(frozen=True)
class BridgeConfig:
    socket:Path
    key_file:Path
    platform_uid:int=PLATFORM_UID

    def key(self):
        data=secure_read(self.key_file,128).strip()
        if not re.fullmatch(b'[a-f0-9]{64}',data): raise ValueError('Invalid bridge key')
        return data


def load_config(path=CONFIG):
    value=json_object(secure_read(Path(path),4096))
    if value!={'socket':str(BRIDGE_SOCKET),'key_file':str(BRIDGE_KEY)}:
        raise ValueError('Unsupported bridge configuration')
    result=BridgeConfig(BRIDGE_SOCKET,BRIDGE_KEY)
    result.key()
    return result


@dataclass(frozen=True)
class Identity:
    owner:str
    container_id:str
    instance:str
    name:str

    @property
    def key(self): return self.owner,self.container_id,self.instance


@dataclass
class Listener:
    identity:Identity
    path:Path
    server:object=None
    tasks:set=field(default_factory=set)
    inode:int|None=None
    revoked:bool=False


@dataclass(frozen=True)
class Peer:
    pid:int
    start_time:str
    uid:int


class Bucket:
    def __init__(self,rate=2,burst=20):
        self.rate,self.burst,self.tokens=rate,burst,float(burst)
        self.updated=time.monotonic()

    def take(self,now=None):
        now=time.monotonic() if now is None else now
        self.tokens=min(self.burst,self.tokens+max(0,now-self.updated)*self.rate)
        self.updated=now
        if self.tokens<1:return False
        self.tokens-=1
        return True


def read_identity(path):
    owner=canonical_uuid(path.stem)
    value=json_object(secure_read(path))
    if value.get('user_id')!=owner or value.get('name')!='happynewmah-runtime-'+owner:
        raise ValueError('Registry owner mismatch')
    if value.get('state')!='ready' or not isinstance(value.get('container_id'),str) or not CONTAINER.fullmatch(value['container_id']):
        return None
    canonical_uuid(value.get('instance'))
    return Identity(owner,value['container_id'],value['instance'],value['name'])


def load_identities(registry=REGISTRY):
    safe_directory(registry,private=True)
    result={}
    for path in sorted(registry.glob('*.json')):
        try:
            value=read_identity(path)
            if value:result[value.owner]=value
        except (OSError,ValueError,TypeError,KeyError,RecursionError):
            # Corrupt or unregistered entries never create a listener.
            continue
    return result


def docker(args,timeout=5):
    return subprocess.run(['/usr/bin/docker','--host','unix:///var/run/docker.sock',*args],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
        timeout=timeout,env={'PATH':'/usr/bin:/bin','HOME':'/root','LANG':'C.UTF-8'})


def inspect_identity(identity,client_root=CLIENT_ROOT):
    if not CONTAINER.fullmatch(identity.container_id):raise ValueError('Invalid container ID')
    template='{{.Id}}\n{{.State.Running}}\n{{.State.Pid}}\n{{.HostConfig.NetworkMode}}\n{{index .Config.Labels "owner"}}\n{{index .Config.Labels "instance"}}\n{{index .Config.Labels "app"}}\n{{.Name}}\n{{json .Mounts}}'
    result=docker(['inspect','--format',template,identity.container_id])
    if result.returncode or len(result.stdout)>65536:raise ValueError('Docker identity unavailable')
    parts=result.stdout.decode().strip().splitlines()
    if (len(parts)!=9 or parts[0]!=identity.container_id or parts[1]!='true' or not parts[2].isdigit()
        or int(parts[2])<=1 or parts[3]!='none' or parts[4]!=identity.owner or parts[5]!=identity.instance
        or parts[6]!='happynewmah-runtime' or parts[7]!='/'+identity.name):
        raise ValueError('Docker identity mismatch')
    mounts=json.loads(parts[8])
    client=str(Path(client_root)/identity.owner/'client')
    selected=[v for v in mounts if v.get('Destination')=='/run/hm-postgresql/client']
    if len(selected)!=1 or selected[0].get('Type')!='bind' or selected[0].get('Source')!=client or selected[0].get('RW') is not False:
        raise ValueError('Tenant client mount mismatch')
    return int(parts[2])


def process_marker(pid):
    if type(pid) is not int or pid<=1:raise ValueError('Invalid peer PID')
    folder=Path('/proc')/str(pid)
    # Kernel proc files, bounded and selected by the kernel-authenticated PID.
    with (folder/'stat').open('rb') as handle:raw=handle.read(8193)
    with (folder/'cgroup').open('r') as handle:groups=handle.read(16385)
    if len(raw)>8192 or len(groups)>16384:raise ValueError('Invalid proc identity')
    tail=raw[raw.rfind(b')')+2:].split()
    if len(tail)<20 or not tail[19].isdigit():raise ValueError('Invalid proc start time')
    return tail[19].decode(),groups


def cgroup_matches(groups,container):
    return any(piece in (container,'docker-'+container+'.scope') for line in groups.splitlines() for piece in line.split('/'))


def peer_credentials(writer):
    raw=writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i'))
    pid,uid,_=struct.unpack('3i',raw)
    return pid,uid


def authenticate_peer(pid,uid,identity,client_root=CLIENT_ROOT):
    if uid!=TENANT_UID:raise ValueError('Wrong peer UID')
    before,groups=process_marker(pid)
    if not cgroup_matches(groups,identity.container_id):raise ValueError('Peer outside registered cgroup')
    inspect_identity(identity,client_root)
    after,groups=process_marker(pid)
    if before!=after or not cgroup_matches(groups,identity.container_id):raise ValueError('Peer identity changed')
    return Peer(pid,before,uid)


def same_peer(peer,identity):
    current,groups=process_marker(peer.pid)
    return current==peer.start_time and cgroup_matches(groups,identity.container_id)


def install_alias(identity):
    # Never root-write a tenant file, never overwrite even a broken symlink.
    try:
        return docker(['exec','--user','10000:10000',identity.container_id,
            '/usr/local/bin/python','-I','-B','-c',ALIAS_CODE],timeout=5).returncode==0
    except (OSError,subprocess.SubprocessError):return False


def signature(key,stamp,owner,raw):
    message='\n'.join(('hnm-device-agent-v1',stamp,owner,hashlib.sha256(raw).hexdigest())).encode()
    return hmac.new(key,message,hashlib.sha256).hexdigest()


def platform_socket(path,uid):
    info=path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=uid or stat.S_IMODE(info.st_mode)!=0o600:
        raise ValueError('Unsafe platform bridge socket')
    return info.st_dev,info.st_ino


def response_limit(request):
    # Only owner-checked file reads may carry the larger base64 response.
    return MAX_FILE_RESPONSE if request.get('action')=='file.read' else MAX_RESPONSE


async def http_response(reader,max_response=MAX_RESPONSE):
    try:
        header=await reader.readuntil(b'\r\n\r\n')
        if len(header)>MAX_HEADER:raise ValueError()
        lines=header.decode('ascii').split('\r\n')
        version,status,*_=lines[0].split(' ')
        if version not in ('HTTP/1.0','HTTP/1.1') or not status.isdigit() or not 200<=int(status)<=599:
            raise ValueError()
        headers={}
        for line in lines[1:]:
            if not line:continue
            key,value=line.split(':',1);key=key.strip().lower()
            if key in headers:raise ValueError()
            headers[key]=value.strip()
        if 'transfer-encoding' in headers:
            if 'content-length' in headers or headers['transfer-encoding'].lower()!='chunked':raise ValueError()
            data=bytearray()
            while True:
                line=await reader.readuntil(b'\r\n')
                if len(line)>128:raise ValueError()
                size=int(line[:-2].split(b';',1)[0],16)
                if not 0<=size<=max_response-len(data):raise ValueError()
                if not size:
                    # No backend trailers are used for this JSON protocol.
                    if await reader.readexactly(2)!=b'\r\n':raise ValueError()
                    break
                data.extend(await reader.readexactly(size))
                if await reader.readexactly(2)!=b'\r\n':raise ValueError()
            raw=bytes(data)
        elif 'content-length' in headers:
            size=int(headers['content-length'])
            if not 0<=size<=max_response:raise ValueError()
            raw=await reader.readexactly(size)
        else:
            chunks=bytearray()
            while len(chunks)<=max_response:
                part=await reader.read(min(65536,max_response+1-len(chunks)))
                if not part:break
                chunks.extend(part)
            if len(chunks)>max_response:raise ValueError()
            raw=bytes(chunks)
        return int(status),json_object(raw)
    except (ValueError,TypeError,UnicodeError,RecursionError,asyncio.IncompleteReadError,asyncio.LimitOverrunError):
        reject(502,'DEVICE_AGENT_INVALID_RESPONSE','平台响应无法核验')


async def forward(config,identity,request):
    writer=None
    try:
        async with asyncio.timeout(HTTP_TIMEOUT):
            initial=platform_socket(config.socket,config.platform_uid)
            reader,writer=await asyncio.open_unix_connection(str(config.socket),limit=MAX_HEADER+1)
            _,uid=peer_credentials(writer)
            if uid!=config.platform_uid or platform_socket(config.socket,config.platform_uid)!=initial:
                raise ValueError('Platform identity changed')
            envelope={'instance':identity.instance,'containerId':identity.container_id,'request':request}
            raw=json.dumps(envelope,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8')
            stamp=str(time.time_ns())
            if len(stamp)!=19:raise ValueError('Invalid timestamp')
            digest=signature(config.key(),stamp,identity.owner,raw)
            header=(f'POST /internal/device-agent/{identity.owner} HTTP/1.1\r\nHost: localhost\r\n'
                'Content-Type: application/json\r\nConnection: close\r\n'
                f'Content-Length: {len(raw)}\r\nX-HM-Timestamp: {stamp}\r\nX-HM-Signature: {digest}\r\n\r\n')
            writer.write(header.encode('ascii')+raw);await writer.drain()
            status,value=await http_response(reader,response_limit(request))
            return {'ok':200<=status<300,'status':status,'result':value}
    except BrokerError:raise
    except (TimeoutError,OSError,ValueError,UnicodeError):
        reject(503,'DEVICE_AGENT_BRIDGE_UNAVAILABLE','平台电脑服务暂时不可用，请稍后核对状态')
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):await writer.wait_closed()


async def respond(writer,value,max_response=MAX_RESPONSE):
    try:
        raw=json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8')+b'\n'
        if len(raw)>max_response+1024:
            raw=b'{"ok":false,"status":502,"result":{"error":{"code":"DEVICE_AGENT_INVALID_RESPONSE","message":"Platform response exceeded the bridge limit"}}}\n'
        writer.write(raw)
        await asyncio.wait_for(writer.drain(),timeout=1)
    except (OSError,ValueError,UnicodeError,TimeoutError):pass


def error_value(error):
    return {'ok':False,'status':error.status,'result':{'error':{'code':error.code,'message':error.message}}}


class Broker:
    def __init__(self,config,registry=REGISTRY,client_root=CLIENT_ROOT):
        self.config,self.registry,self.client_root=config,Path(registry),Path(client_root)
        self.listeners={};self.active=0;self.large_reads=0;self.buckets={};self.aliases={}

    def current(self,listener):
        if listener.revoked or self.listeners.get(listener.identity.owner) is not listener:return False
        try:
            value=read_identity(self.registry/(listener.identity.owner+'.json'))
            return value is not None and value.key==listener.identity.key
        except (OSError,ValueError,TypeError):return False

    async def handle(self,listener,reader,writer):
        task=asyncio.current_task();tracked=False;large_read=False
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                if not self.current(listener):reject(403,'DEVICE_AGENT_IDENTITY_REVOKED','运行环境身份已失效')
                owner=listener.identity.owner
                if self.active>=MAX_GLOBAL or len(listener.tasks)>=MAX_OWNER:
                    reject(429,'DEVICE_AGENT_BUSY','电脑服务请求较多，请稍后重试')
                bucket=self.buckets.setdefault(owner,Bucket())
                if not bucket.take():reject(429,'DEVICE_AGENT_RATE_LIMITED','请求过于频繁，请稍后重试')
                listener.tasks.add(task);self.active+=1;tracked=True
                pid,uid=peer_credentials(writer)
                if uid!=TENANT_UID:reject(403,'DEVICE_AGENT_PEER_REJECTED','仅允许所属用户容器访问')
                try:
                    raw=await asyncio.wait_for(reader.readline(),timeout=READ_TIMEOUT)
                except (ValueError,asyncio.LimitOverrunError):
                    reject(413,'DEVICE_AGENT_REQUEST_TOO_LARGE','请求超过16 KiB限制')
                request=validate_request(raw)
                length=request['params'].get('length')
                if request['action']=='file.read' and type(length) is int and length>65536:
                    if self.large_reads>=MAX_LARGE_READS:
                        reject(429,'DEVICE_AGENT_BUSY','文件读取较多，请稍后重试')
                    self.large_reads+=1;large_read=True
                try:
                    peer=await asyncio.to_thread(authenticate_peer,pid,uid,listener.identity,self.client_root)
                    if not self.current(listener) or not same_peer(peer,listener.identity):raise ValueError()
                except (OSError,ValueError,subprocess.SubprocessError):
                    reject(403,'DEVICE_AGENT_PEER_REJECTED','运行环境身份无法核验')
                result=await forward(self.config,listener.identity,request)
                if not self.current(listener) or not same_peer(peer,listener.identity):
                    reject(403,'DEVICE_AGENT_IDENTITY_REVOKED','运行环境身份已失效')
                await respond(writer,result,response_limit(request))
        except BrokerError as error:await respond(writer,error_value(error))
        except TimeoutError:
            await respond(writer,error_value(BrokerError(504,'DEVICE_AGENT_TIMEOUT','请求超时，请先核对操作结果再重试')))
        except (OSError,ValueError,TypeError,RecursionError):
            await respond(writer,error_value(BrokerError(503,'DEVICE_AGENT_UNAVAILABLE','电脑服务暂时不可用')))
        except asyncio.CancelledError:
            # Revocation cancels and closes the HTTP bridge as well as the
            # tenant connection. No result from a new identity is delivered.
            pass
        finally:
            if large_read:self.large_reads-=1
            if tracked:listener.tasks.discard(task);self.active-=1
            writer.close()
            with contextlib.suppress(Exception):await writer.wait_closed()

    async def remove(self,owner):
        listener=self.listeners.pop(owner)
        listener.revoked=True;listener.server.close()
        tasks=list(listener.tasks)
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await listener.server.wait_closed()
        try:
            info=listener.path.lstat()
            if stat.S_ISSOCK(info.st_mode) and info.st_uid==0 and info.st_ino==listener.inode:listener.path.unlink()
        except FileNotFoundError:pass

    async def add(self,identity):
        safe_directory(self.client_root)
        folder=self.client_root/identity.owner
        safe_directory(folder);safe_directory(folder/'client')
        path=folder/'client/device-agent.sock'
        try:
            old=path.lstat()
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid!=0:raise ValueError('Unsafe existing site-agent socket')
            path.unlink()
        except FileNotFoundError:pass
        listener=Listener(identity,path)
        listener.server=await asyncio.start_unix_server(lambda r,w,route=listener:self.handle(route,r,w),
            path=str(path),limit=MAX_REQUEST+1,backlog=8)
        os.chown(path,0,TENANT_UID);os.chmod(path,0o660)
        listener.inode=path.lstat().st_ino
        self.listeners[identity.owner]=listener
        if self.aliases.get(identity.owner)!=identity.container_id:
            self.aliases[identity.owner]=identity.container_id
            await asyncio.to_thread(install_alias,identity)

    async def reconcile(self):
        desired=load_identities(self.registry)
        for owner in list(self.listeners):
            value=desired.get(owner)
            if value is None or self.listeners[owner].identity.key!=value.key:await self.remove(owner)
        for owner,identity in desired.items():
            try:await asyncio.to_thread(inspect_identity,identity,self.client_root)
            except (OSError,ValueError,TypeError,subprocess.SubprocessError):
                if owner in self.listeners:await self.remove(owner)
                continue
            if owner not in self.listeners:
                try:await self.add(identity)
                except (OSError,ValueError):
                    # No tenant path, supplied command, request body or secret is
                    # included in diagnostic messages.
                    print('Device agent listener unavailable',file=sys.stderr,flush=True)
        for owner in set(self.buckets)-set(desired):self.buckets.pop(owner,None)
        for owner in set(self.aliases)-set(desired):self.aliases.pop(owner,None)

    async def run(self):
        stop=asyncio.Event();loop=asyncio.get_running_loop()
        for signum in (signal.SIGTERM,signal.SIGINT):loop.add_signal_handler(signum,stop.set)
        try:
            while not stop.is_set():
                try:await self.reconcile()
                except Exception:
                    # Registry or Docker failure revokes all current listeners.
                    for owner in list(self.listeners):await self.remove(owner)
                    print('Device agent reconciliation unavailable',file=sys.stderr,flush=True)
                try:await asyncio.wait_for(stop.wait(),timeout=POLL_INTERVAL)
                except TimeoutError:pass
        finally:
            for owner in list(self.listeners):await self.remove(owner)


def acquire_lock(path=LOCK):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    safe_directory(path.parent,private=True)
    descriptor=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    value=os.fstat(descriptor)
    if value.st_uid!=0 or stat.S_IMODE(value.st_mode)!=0o600 or not stat.S_ISREG(value.st_mode):
        os.close(descriptor);raise ValueError('Unsafe broker lock')
    try:fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except Exception:os.close(descriptor);raise
    return descriptor


def main():
    if os.geteuid()!=0:raise SystemExit('Device agent broker requires host root')
    descriptor=None
    try:
        descriptor=acquire_lock()
        config=load_config()
        asyncio.run(Broker(config).run())
    except Exception:
        # Avoid traceback interpolation of secret-bearing bridge errors.
        raise SystemExit('Device agent broker configuration or service unavailable') from None
    finally:
        if descriptor is not None:os.close(descriptor)


if __name__=='__main__':main()
