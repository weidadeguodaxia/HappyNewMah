"""Device-agent kernel identity, HMAC transport and bounded listener behavior."""
import asyncio
import base64
import copy
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('device_agent_broker_test',ROOT/'deployment/device_agent/broker.py')
broker=importlib.util.module_from_spec(spec);sys.modules[spec.name]=broker;spec.loader.exec_module(broker)


def identity():
    owner=str(uuid4())
    return broker.Identity(owner,'a'*64,str(uuid4()),'happynewmah-runtime-'+owner)


def write_record(root,value,**changes):
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=root/(value.owner+'.json')
    path.write_text(json.dumps({'user_id':value.owner,'name':value.name,'container_id':value.container_id,
        'instance':value.instance,'state':'ready',**changes}));path.chmod(0o600)
    return path


def key(tmp_path):
    path=tmp_path/'bridge.key';path.write_text('a'*64+'\n');path.chmod(0o600)
    return path


@pytest.mark.parametrize('value',[{}, {'action':'list'},{'action':'list','params':[]},
    {'action':'unknown','params':{}},{'action':{},'params':{}},{'action':'list','params':{},'owner':str(uuid4())},
    {'action':'publish','params':{'ownerId':str(uuid4())}},{'action':'list','params':{'path':'/etc/passwd'}},
    {'action':'list','params':{'url':'https://other.invalid'}},{'action':'list','params':{'instance':str(uuid4())}}])
def test_request_rejects_routing_and_ambiguous_fields(value):
    with pytest.raises(broker.BrokerError) as exc:broker.validate_request(json.dumps(value).encode()+b'\n')
    assert exc.value.status==400


@pytest.mark.parametrize('raw',[b'{"action":"list","action":"publish","params":{}}\n',
    b'{"action":"list","params":{"port":NaN}}\n',b'{"action":"list","params":{}}',
    b'{"action":"list",\n"params":{}}\n',b'\xff\n',b'[]\n',b'x'*16384+b'\n'])
def test_invalid_json_and_framing_rejected(raw):
    with pytest.raises(broker.BrokerError):broker.validate_request(raw)


def test_task_allows_command_without_arbitrary_transport():
    value={'action':'task','params':{'deviceId':str(uuid4()),'requestId':str(uuid4()),
        'action':'shell.exec','params':{'command':'whoami'}}}
    assert broker.validate_request(json.dumps(value).encode()+b'\n')==value
    assert broker.MAX_GLOBAL==32 and broker.MAX_OWNER==4 and broker.MAX_REQUEST==16384
    assert broker.REQUEST_TIMEOUT<=60 and broker.HTTP_TIMEOUT<=60


def test_config_requires_exact_fields_paths_permissions_and_independent_ascii_key(monkeypatch,tmp_path):
    private=key(tmp_path);sock=tmp_path/'platform.sock';config=tmp_path/'config.json'
    monkeypatch.setattr(broker,'BRIDGE_SOCKET',sock);monkeypatch.setattr(broker,'BRIDGE_KEY',private)
    config.write_text(json.dumps({'socket':str(sock),'key_file':str(private)}));config.chmod(0o600)
    value=broker.load_config(config)
    assert value.key()==b'a'*64
    config.write_text(json.dumps({'socket':str(sock),'key_file':str(private),'url':'http://localhost'}))
    with pytest.raises(ValueError):broker.load_config(config)
    config.write_text(json.dumps({'socket':str(sock),'key_file':str(private)}));config.chmod(0o644)
    with pytest.raises(ValueError):broker.load_config(config)
    config.chmod(0o600);private.chmod(0o644)
    with pytest.raises(ValueError):broker.load_config(config)


def test_private_key_rejects_nonhex_short_and_symlink(tmp_path):
    path=key(tmp_path);value=broker.BridgeConfig(tmp_path/'socket',path)
    for text in ('a'*63,'z'*64,'a'*65):
        path.write_text(text)
        with pytest.raises(ValueError):value.key()
    path.unlink();path.symlink_to(tmp_path/'target')
    with pytest.raises(OSError):value.key()


def test_registry_rejects_untrusted_file_owner_state_and_container_id(tmp_path):
    value=identity();path=write_record(tmp_path/'registry',value)
    assert broker.load_identities(path.parent)[value.owner]==value
    path.chmod(0o644);assert broker.load_identities(path.parent)=={}
    write_record(path.parent,value,state='purged');assert broker.load_identities(path.parent)=={}
    write_record(path.parent,value,container_id='../../other');assert broker.load_identities(path.parent)=={}
    write_record(path.parent,value,user_id=str(uuid4()));assert broker.load_identities(path.parent)=={}
    path.parent.chmod(0o755)
    with pytest.raises(ValueError):broker.load_identities(path.parent)


def inspect_result(value,root,**changes):
    item={'id':value.container_id,'running':'true','pid':'123','network':'none','owner':value.owner,
        'instance':value.instance,'app':'happynewmah-runtime','name':'/'+value.name,
        'mounts':[{'Destination':'/run/hm-postgresql/client','Type':'bind',
            'Source':str(root/value.owner/'client'),'RW':False}],**changes}
    order=('id','running','pid','network','owner','instance','app','name')
    data='\n'.join(str(item[k]) for k in order)+'\n'+json.dumps(item['mounts'])+'\n'
    return SimpleNamespace(returncode=0,stdout=data.encode())


@pytest.mark.parametrize('change',[{'network':'host'},{'network':'bridge'},{'owner':str(uuid4())},
    {'instance':str(uuid4())},{'running':'false'},{'id':'b'*64},{'name':'/other'},
    {'mounts':[]},{'mounts':[{'Destination':'/run/hm-postgresql/client','Source':'/other','Type':'bind','RW':False}]}])
def test_docker_identity_and_readonly_client_mount_required(monkeypatch,tmp_path,change):
    value=identity();monkeypatch.setattr(broker,'docker',lambda *_args,**_kwargs:inspect_result(value,tmp_path,**change))
    with pytest.raises(ValueError):broker.inspect_identity(value,tmp_path)


def test_docker_identity_accepts_owned_container_and_rejects_writable_client(monkeypatch,tmp_path):
    value=identity()
    monkeypatch.setattr(broker,'docker',lambda *_args,**_kwargs:inspect_result(value,tmp_path))
    assert broker.inspect_identity(value,tmp_path)==123
    result=inspect_result(value,tmp_path);lines=result.stdout.decode().splitlines();mounts=json.loads(lines[-1]);mounts[0]['RW']=True
    result.stdout=('\n'.join(lines[:-1])+'\n'+json.dumps(mounts)+'\n').encode()
    monkeypatch.setattr(broker,'docker',lambda *_args,**_kwargs:result)
    with pytest.raises(ValueError):broker.inspect_identity(value,tmp_path)


def test_cgroup_requires_complete_container_component():
    value=identity();container=value.container_id
    assert broker.cgroup_matches('0::/system.slice/docker-'+container+'.scope\n',container)
    assert broker.cgroup_matches('10:memory:/docker/'+container+'\n',container)
    assert not broker.cgroup_matches('0::/docker/'+container+'evil\n',container)
    assert not broker.cgroup_matches('0::/docker/'+'b'*64+'\n',container)


def test_kernel_peer_uid_cgroup_and_pid_reuse_checks(monkeypatch,tmp_path):
    value=identity();group='0::/docker/'+value.container_id
    monkeypatch.setattr(broker,'process_marker',lambda _pid:('111',group))
    seen=[];monkeypatch.setattr(broker,'inspect_identity',lambda *args:seen.append(args))
    peer=broker.authenticate_peer(123,10000,value,tmp_path)
    assert peer.start_time=='111' and seen
    with pytest.raises(ValueError):broker.authenticate_peer(123,0,value,tmp_path)
    monkeypatch.setattr(broker,'process_marker',lambda _pid:('111','0::/docker/'+'b'*64))
    with pytest.raises(ValueError):broker.authenticate_peer(123,10000,value,tmp_path)
    markers=iter([('111',group),('222',group)])
    monkeypatch.setattr(broker,'process_marker',lambda _pid:next(markers))
    with pytest.raises(ValueError):broker.authenticate_peer(123,10000,value,tmp_path)


def test_hmac_has_separate_domain_owner_and_raw_body_binding():
    value=identity();stamp='1794000000000000000';raw=b'{"instance":"test"}'
    expected=hmac.new(b'a'*64,('hnm-device-agent-v1\n'+stamp+'\n'+value.owner+'\n'+hashlib.sha256(raw).hexdigest()).encode(),hashlib.sha256).hexdigest()
    assert broker.signature(b'a'*64,stamp,value.owner,raw)==expected
    assert broker.signature(b'a'*64,stamp,str(uuid4()),raw)!=expected
    assert broker.signature(b'a'*64,stamp,value.owner,raw+b' ')!=expected


def test_rate_limit_refills_but_never_exceeds_burst():
    bucket=broker.Bucket(rate=2,burst=2);now=bucket.updated
    assert bucket.take(now) and bucket.take(now) and not bucket.take(now)
    assert bucket.take(now+1) and bucket.take(now+1) and not bucket.take(now+1)


@pytest.mark.parametrize('existing',['file','broken_link','directory'])
def test_alias_install_never_overwrites_existing_user_entry(tmp_path,existing):
    root=tmp_path/'bin';root.mkdir();target=root/'hnm-devices'
    if existing=='file':target.write_text('user-owned')
    elif existing=='broken_link':target.symlink_to('/missing/user-target')
    else:target.mkdir()
    original=target.lstat()
    exec(broker.ALIAS_CODE.replace('/runtime/codex/bin',str(root)),{})
    assert target.lstat().st_ino==original.st_ino
    if existing=='file':assert target.read_text()=='user-owned'
    if existing=='broken_link':assert os.readlink(target)=='/missing/user-target'


def test_missing_alias_created_only_inside_user_docker_exec(monkeypatch,tmp_path):
    root=tmp_path/'bin';exec(broker.ALIAS_CODE.replace('/runtime/codex/bin',str(root)),{})
    assert os.readlink(root/'hnm-devices')=='/etc/codex/bin/hnm-devices'
    calls=[]
    monkeypatch.setattr(broker,'docker',lambda args,**kwargs:(calls.append(args) or SimpleNamespace(returncode=0)))
    value=identity();assert broker.install_alias(value)
    assert calls[0][:4]==['exec','--user','10000:10000',value.container_id]


async def fake_platform(tmp_path,callback):
    path=tmp_path/'platform.sock'
    server=await asyncio.start_unix_server(callback,path=str(path));path.chmod(0o600)
    return server,path


async def test_fixed_unix_http_forward_signs_server_identity_and_preserves_backend_errors(tmp_path):
    value=identity();seen={};private=key(tmp_path)
    async def platform(reader,writer):
        try:
            header=await reader.readuntil(b'\r\n\r\n');lines=header.decode().split('\r\n')
            headers={k.lower():v.strip() for line in lines[1:] if line for k,v in [line.split(':',1)]}
            raw=await reader.readexactly(int(headers['content-length']))
            seen.update(json.loads(raw));seen['path']=lines[0]
            assert headers['x-hm-signature']==broker.signature(b'a'*64,headers['x-hm-timestamp'],value.owner,raw)
            body=b'{"error":{"code":"PERMISSION_DENIED","message":"denied"}}'
            writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body);await writer.drain()
        finally:writer.close();await writer.wait_closed()
    server,path=await fake_platform(tmp_path,platform)
    try:
        result=await broker.forward(broker.BridgeConfig(path,private,os.getuid()),value,{'action':'list','params':{}})
        assert result=={'ok':False,'status':403,'result':{'error':{'code':'PERMISSION_DENIED','message':'denied'}}}
        assert seen['containerId']==value.container_id and seen['instance']==value.instance
        assert seen['path']=='POST /internal/device-agent/'+value.owner+' HTTP/1.1'
    finally:server.close();await server.wait_closed()


@pytest.mark.parametrize('response',[b'HTTP/1.1 200 OK\r\nContent-Length: 999999\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}',
    b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]',
    b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nx',
    b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}'])
async def test_platform_malformed_or_oversized_response_rejected(tmp_path,response):
    async def platform(reader,writer):
        try:
            await reader.readuntil(b'\r\n\r\n');writer.write(response);await writer.drain()
        finally:writer.close();await writer.wait_closed()
    server,path=await fake_platform(tmp_path,platform)
    try:
        with pytest.raises(broker.BrokerError) as exc:
            await broker.forward(broker.BridgeConfig(path,key(tmp_path),os.getuid()),identity(),{'action':'list','params':{}})
        assert exc.value.code=='DEVICE_AGENT_INVALID_RESPONSE'
    finally:server.close();await server.wait_closed()


async def test_chunked_json_is_bounded_and_supported():
    reader=asyncio.StreamReader()
    reader.feed_data(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n7\r\n{"a":1}\r\n0\r\n\r\n');reader.feed_eof()
    assert await broker.http_response(reader)==(200,{'a':1})

async def test_large_file_response_limit_does_not_expand_control_responses(tmp_path):
    content=b'x'*(1024*1024)
    value={'offset':0,'size':len(content),'data':base64.b64encode(content).decode()}
    body=json.dumps(value).encode()
    assert broker.MAX_RESPONSE<len(body)<broker.MAX_FILE_RESPONSE
    async def platform(reader,writer):
        try:
            header=await reader.readuntil(b'\r\n\r\n')
            size=int(next(line.split(b':')[1] for line in header.split(b'\r\n') if line.lower().startswith(b'content-length:')))
            await reader.readexactly(size)
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
            await writer.drain()
        except ConnectionError:pass
        finally:writer.close();await writer.wait_closed()
    server,path=await fake_platform(tmp_path,platform)
    try:
        config=broker.BridgeConfig(path,key(tmp_path),os.getuid())
        request={'action':'file.read','params':{'transferId':str(uuid4()),'offset':0,'length':len(content)}}
        result=await broker.forward(config,identity(),request)
        assert result['ok'] and result['result']==value
        with pytest.raises(broker.BrokerError):
            await broker.forward(config,identity(),{'action':'list','params':{}})
        class Writer:
            def write(self,raw):self.raw=raw
            async def drain(self):pass
        writer=Writer()
        await broker.respond(writer,result,broker.response_limit(request))
        assert json.loads(writer.raw)==result
        await broker.respond(writer,result)
        assert json.loads(writer.raw)['status']==502
    finally:server.close();await server.wait_closed()

@pytest.mark.parametrize('framing',['length','chunked','eof'])
async def test_large_response_all_http_framings_remain_bounded(framing):
    body=json.dumps({'data':'x'*(broker.MAX_RESPONSE+1)}).encode()
    if framing=='length':
        raw=b'Content-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body
    elif framing=='chunked':
        raw=b'Transfer-Encoding: chunked\r\n\r\n'+format(len(body),'x').encode()+b'\r\n'+body+b'\r\n0\r\n\r\n'
    else:raw=b'\r\n'+body
    for limit in (broker.MAX_RESPONSE,broker.MAX_FILE_RESPONSE):
        reader=asyncio.StreamReader();reader.feed_data(b'HTTP/1.1 200 OK\r\n'+raw);reader.feed_eof()
        if limit==broker.MAX_RESPONSE:
            with pytest.raises(broker.BrokerError):await broker.http_response(reader,limit)
        else:assert (await broker.http_response(reader,limit))[1]==json.loads(body)


async def test_platform_wrong_socket_uid_or_permissions_rejected(tmp_path):
    async def platform(reader,writer):writer.close()
    server,path=await fake_platform(tmp_path,platform)
    try:
        with pytest.raises(broker.BrokerError):
            await broker.forward(broker.BridgeConfig(path,key(tmp_path),3122),identity(),{'action':'list','params':{}})
        path.chmod(0o666)
        with pytest.raises(broker.BrokerError):
            await broker.forward(broker.BridgeConfig(path,key(tmp_path),os.getuid()),identity(),{'action':'list','params':{}})
    finally:server.close();await server.wait_closed()


@pytest.fixture
async def listener_setup(monkeypatch,tmp_path):
    value=identity();registry=tmp_path/'registry';write_record(registry,value)
    with tempfile.TemporaryDirectory(prefix='sa-') as directory:
        client_root=Path(directory);(client_root/value.owner/'client').mkdir(parents=True)
        monkeypatch.setattr(broker,'install_alias',lambda *_:True)
        instance=broker.Broker(broker.BridgeConfig(tmp_path/'unused',key(tmp_path)),registry,client_root)
        await instance.add(value)
        route=instance.listeners[value.owner]
        monkeypatch.setattr(broker,'peer_credentials',lambda _: (123,10000))
        monkeypatch.setattr(broker,'authenticate_peer',lambda *_:broker.Peer(123,'111',10000))
        monkeypatch.setattr(broker,'same_peer',lambda *_:True)
        try:yield instance,route
        finally:
            for owner in list(instance.listeners):await instance.remove(owner)


async def test_listener_cancels_inflight_http_on_registry_rebuild(monkeypatch,listener_setup):
    instance,route=listener_setup
    started=asyncio.Event();cancelled=asyncio.Event()
    async def forward(*_):
        started.set()
        try:await asyncio.Event().wait()
        finally:cancelled.set()
    monkeypatch.setattr(broker,'forward',forward)
    reader,writer=await asyncio.open_unix_connection(str(route.path))
    writer.write(b'{"action":"list","params":{}}\n');await writer.drain()
    await asyncio.wait_for(started.wait(),2)
    replacement=broker.Identity(route.identity.owner,'b'*64,str(uuid4()),route.identity.name)
    write_record(instance.registry,replacement)
    assert not instance.current(route)
    await instance.remove(route.identity.owner)
    assert cancelled.is_set() and instance.active==0 and not route.path.exists()
    assert await asyncio.wait_for(reader.read(),2)==b''
    writer.close();await writer.wait_closed()


async def test_slow_clients_count_toward_owner_and_global_limits(monkeypatch,listener_setup):
    instance,route=listener_setup
    monkeypatch.setattr(broker,'MAX_OWNER',1)
    r1,w1=await asyncio.open_unix_connection(str(route.path));await asyncio.sleep(.03)
    r2,w2=await asyncio.open_unix_connection(str(route.path))
    result=json.loads(await asyncio.wait_for(r2.readline(),2));assert result['status']==429
    w2.close();await w2.wait_closed()
    await instance.remove(route.identity.owner)
    assert instance.active==0
    w1.close();await w1.wait_closed()

async def test_large_read_limit_leaves_control_capacity_and_releases_on_cancel(monkeypatch,listener_setup):
    instance,route=listener_setup
    monkeypatch.setattr(broker,'MAX_LARGE_READS',1)
    started=asyncio.Event()
    async def forward(_config,_identity,request):
        if request['action']=='file.read':
            started.set();await asyncio.Event().wait()
        return {'ok':True,'status':200,'result':{}}
    monkeypatch.setattr(broker,'forward',forward)
    request={'action':'file.read','params':{'transferId':str(uuid4()),'offset':0,'length':1024*1024}}
    r1,w1=await asyncio.open_unix_connection(str(route.path))
    w1.write(json.dumps(request).encode()+b'\n');await w1.drain()
    await asyncio.wait_for(started.wait(),2)
    r2,w2=await asyncio.open_unix_connection(str(route.path))
    w2.write(json.dumps(request).encode()+b'\n');await w2.drain()
    assert json.loads(await asyncio.wait_for(r2.readline(),2))['status']==429
    w2.close();await w2.wait_closed()
    r3,w3=await asyncio.open_unix_connection(str(route.path))
    w3.write(b'{"action":"list","params":{}}\n');await w3.drain()
    assert json.loads(await asyncio.wait_for(r3.readline(),2))['ok']
    w3.close();await w3.wait_closed()
    await instance.remove(route.identity.owner)
    assert instance.large_reads==0 and instance.active==0
    w1.close();await w1.wait_closed()


async def test_listener_refuses_existing_regular_file(monkeypatch,tmp_path):
    value=identity();root=tmp_path/'clients';folder=root/value.owner/'client';folder.mkdir(parents=True)
    (folder/'device-agent.sock').write_text('do not overwrite')
    instance=broker.Broker(broker.BridgeConfig(tmp_path/'unused',key(tmp_path)),tmp_path/'registry',root)
    with pytest.raises(ValueError):await instance.add(value)
    assert (folder/'device-agent.sock').read_text()=='do not overwrite'
