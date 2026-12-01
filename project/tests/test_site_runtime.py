"""Ingress privilege boundaries, real tenant-local supervision and revocation."""
import asyncio
import copy
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import pytest
from deployment.sites import contract

ROOT=Path(__file__).resolve().parents[1]/'deployment/sites'
sys.modules.setdefault('sites_contract',contract)


def load(name):
    spec=importlib.util.spec_from_file_location('site_test_'+name,ROOT/(name+'.py'))
    module=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=module
    spec.loader.exec_module(module)
    return module


runtime=load('runtime_sites')
host_module=load('host_sites')
gateway=load('site_gateway')


def site(**values):
    return {'id':str(uuid4()),'projectId':str(uuid4()),'slug':'example-'+uuid4().hex[:8],
        'port':31000,'enabled':True,'command':'','autostart':False,'version':1,**values}


@pytest.mark.parametrize('change',[{'port':True},{'port':18889},{'port':4174},{'port':33251},{'port':37000},
    {'port':1023},{'port':65536},{'slug':'wrong;return 200'},{'slug':'-wrong'},
    {'slug':'UPPER'},{'slug':'auth'},{'enabled':1},{'version':0},{'version':2**53},
    {'command':'你'*700},{'command':'bad\x00command'},{'autostart':'true'},
    {'id':'../outside'},{'projectId':str(uuid4()).upper()},{'ip':'127.0.0.1'}])
def test_contract_rejects_privileged_or_ambiguous_values(change):
    with pytest.raises((ValueError,TypeError)): contract.validate_site(site(**change))


def test_contract_bounds_full_snapshot():
    sites=[site(command='a'*contract.MAX_COMMAND) for _ in range(contract.MAX_SITES)]
    payload={'op':'sites_sync','user_id':str(uuid4()),'policy_version':10,'sites':sites}
    assert contract.validate_request(payload)==payload
    assert len(json.dumps(payload,ensure_ascii=False).encode())<65536
    with pytest.raises(ValueError): contract.validate_sites(sites+[site()])
    with pytest.raises(ValueError): contract.validate_sites([sites[0],sites[0]])
    with pytest.raises(ValueError): contract.validate_request(dict(payload,path='/etc/nginx/nginx.conf'))


def project_fixture(monkeypatch,tmp_path,identity=None):
    identity=identity or str(uuid4())
    work=tmp_path/'workspaces'; folder=work/'projects'/identity
    folder.mkdir(parents=True)
    dbfile=tmp_path/'projects.sqlite3'
    with sqlite3.connect(dbfile) as db:
        db.execute('CREATE TABLE projects(id TEXT,name TEXT,path TEXT,managed INTEGER)')
        db.execute('INSERT INTO projects VALUES(?,?,?,?)',(identity,'Test project','projects/'+identity,1))
    monkeypatch.setattr(runtime,'PROJECT_DB',dbfile)
    monkeypatch.setattr(runtime,'WORKSPACES',work)
    return identity,folder,dbfile


def test_project_lookup_rejects_other_project_and_symlink(monkeypatch,tmp_path):
    identity,folder,_=project_fixture(monkeypatch,tmp_path)
    info,descriptor=runtime.project(identity)
    assert info=={'id':identity,'name':'Test project'}; os.close(descriptor)
    with pytest.raises(runtime.SiteError): runtime.project(str(uuid4()))
    folder.rmdir(); folder.symlink_to(tmp_path,target_is_directory=True)
    with pytest.raises(runtime.SiteError): runtime.project(identity)


def test_project_lookup_rejects_sqlite_path_escape(monkeypatch,tmp_path):
    identity,_,dbfile=project_fixture(monkeypatch,tmp_path)
    with sqlite3.connect(dbfile) as db: db.execute('UPDATE projects SET path=?',('../outside',))
    with pytest.raises(runtime.SiteError): runtime.project(identity)


def test_command_environment_has_user_database_but_no_platform_secrets(monkeypatch):
    monkeypatch.setenv('DATABASE_URL','platform-secret')
    monkeypatch.setenv('OPENAI_API_KEY','model-secret')
    env=runtime.command_env()
    assert env['PGSERVICE']=='workspace'
    assert 'DATABASE_URL' not in env and 'OPENAI_API_KEY' not in env
    assert env['HOME']=='/runtime/home'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); return sock.getsockname()[1]


def wait_for(predicate,timeout=5):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if predicate(): return
        time.sleep(.05)
    raise AssertionError('Timed out waiting for actual process state')


def test_real_process_start_stop_disable_does_not_kill_unmanaged(monkeypatch,tmp_path):
    identity,_,_=project_fixture(monkeypatch,tmp_path)
    supervisor=runtime.Supervisor(tmp_path/'state')
    port=free_port()
    value=site(projectId=identity,port=port,command=f'{sys.executable} -m http.server {port} --bind 127.0.0.1',autostart=True)
    try:
        supervisor.sync([value],1)
        wait_for(lambda:runtime.reachable(port))
        assert supervisor.status()['sites'][0]['process']['state']=='running'
        process=supervisor.processes[value['id']]
        supervisor.stop(value['id']); wait_for(lambda:not runtime.reachable(port))
        supervisor.tick()
        assert process.poll() is not None and value['id'] in supervisor.manual_stop
        supervisor.start(value['id']); wait_for(lambda:runtime.reachable(port))
        disabled=dict(value,enabled=False,version=2)
        supervisor.sync([disabled],2); wait_for(lambda:not runtime.reachable(port))
        assert supervisor.status()['sites'][0]['status']=='disabled'
        manual=socket.socket(); manual.bind(('127.0.0.1',port)); manual.listen()
        try:
            proxy=site(projectId=identity,port=port,command='')
            supervisor.sync([proxy],3); supervisor.stop(proxy['id'])
            assert runtime.reachable(port)
        finally: manual.close()
    finally: supervisor.close()


def test_autostart_restores_and_restarts_are_backed_off(monkeypatch,tmp_path):
    identity,_,_=project_fixture(monkeypatch,tmp_path)
    path=tmp_path/'state'; path.mkdir()
    value=site(projectId=identity,command='exit 1',autostart=True)
    (path/'config.json').write_text(json.dumps({'policy_version':4,'sites':[value]}))
    supervisor=runtime.Supervisor(path)
    try:
        wait_for(lambda:supervisor.processes[value['id']].poll() is not None)
        supervisor.tick()
        assert supervisor.retry_at[value['id']]>time.monotonic()
        first=supervisor.processes[value['id']]
        supervisor.tick(); assert supervisor.processes[value['id']] is first
        supervisor.stop(value['id']); supervisor.tick()
        assert value['id'] not in supervisor.retry_at
    finally: supervisor.close()


def test_supervisor_stale_sync_and_project_rebind_rejected(monkeypatch,tmp_path):
    identity,_,_=project_fixture(monkeypatch,tmp_path)
    supervisor=runtime.Supervisor(tmp_path/'state'); value=site(projectId=identity)
    supervisor.sync([value],4)
    with pytest.raises(runtime.SiteError): supervisor.sync([value],3)
    with pytest.raises(runtime.SiteError): supervisor.sync([dict(value,port=32000)],4)
    with pytest.raises(runtime.SiteError): supervisor.sync([dict(value,projectId=str(uuid4()))],5)
    assert supervisor.sites[value['id']]==value


def test_logs_remain_bounded_for_binary_and_symlink(monkeypatch,tmp_path):
    identity,_,_=project_fixture(monkeypatch,tmp_path)
    supervisor=runtime.Supervisor(tmp_path/'state'); value=site(projectId=identity)
    supervisor.sync([value],1)
    path=supervisor.log_path(value['id']); path.write_bytes(b'\xff'*100000)
    result=supervisor.logs(value['id'])
    assert len(result['logs'].encode())<=65536 and result['truncated']
    path.write_bytes(b'\x00'*100000)
    result=supervisor.logs(value['id'])
    assert len(json.dumps(result).encode())<196608 and result['truncated']
    path.unlink(); path.symlink_to(tmp_path/'outside')
    with pytest.raises(runtime.SiteError): supervisor.logs(value['id'])


def manifest(tmp_path,values=None,owner=None,**changes):
    owner=owner or str(uuid4()); folder=tmp_path/'owners'; folder.mkdir(exist_ok=True,mode=0o700)
    result={'user_id':owner,'policy_version':10,'sites':values or [],'updated':time.time(),
        'container_id':'a'*64,'instance':str(uuid4()),'ready':True,'runtime_running':True,**changes}
    path=folder/(owner+'.json'); path.write_text(json.dumps(result)); path.chmod(0o600)
    return result,path


def test_gateway_fails_closed_on_expired_policy_unsafe_file_and_duplicate_domain(tmp_path):
    a=site(); value,path=manifest(tmp_path,[a])
    assert len(gateway.desired_sites(tmp_path))==1
    assert gateway.desired_sites(tmp_path,now=time.time()+121)==[]
    path.chmod(0o644); assert gateway.desired_sites(tmp_path)==[]
    path.chmod(0o600)
    manifest(tmp_path,[site(slug=a['slug'])])
    assert gateway.desired_sites(tmp_path)==[]


def test_gateway_only_accepts_ready_manifests_and_running_owned_containers(tmp_path):
    value,path=manifest(tmp_path,[site()],ready=False)
    assert gateway.desired_sites(tmp_path)==[]
    value['ready']=True; value['runtime_running']=False; path.write_text(json.dumps(value)); path.chmod(0o600)
    assert gateway.desired_sites(tmp_path)==[]
    value['runtime_running']=True; value['container_id']='../host'; path.write_text(json.dumps(value)); path.chmod(0o600)
    assert gateway.desired_sites(tmp_path)==[]


@pytest.mark.parametrize('wall_jump',[-28800,28800])
def test_gateway_lease_survives_wall_clock_jumps_but_still_expires(monkeypatch,tmp_path,wall_jump):
    boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    value,path=manifest(tmp_path,[site()],boot_id=boot_id,updated_boottime=1000.0)
    monkeypatch.setattr(gateway.time,'clock_gettime',lambda _clock:1010.0)
    assert len(gateway.desired_sites(tmp_path,now=value['updated']+wall_jump))==1
    # NTP cannot extend the lease; elapsed suspend time also counts.
    monkeypatch.setattr(gateway.time,'clock_gettime',lambda _clock:1121.0)
    assert gateway.desired_sites(tmp_path,now=value['updated'])==[]


@pytest.mark.parametrize('metadata',[
    {'boot_id':str(uuid4()),'updated_boottime':1000.0},
    {'updated_boottime':1000.0},
    {'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip()},
    {'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),'updated_boottime':True},
    {'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),'updated_boottime':float('nan')},
])
def test_gateway_rejects_previous_boot_or_partial_lease(monkeypatch,tmp_path,metadata):
    manifest(tmp_path,[site()],**metadata)
    monkeypatch.setattr(gateway.time,'clock_gettime',lambda _clock:1001.0)
    assert gateway.desired_sites(tmp_path)==[]


def test_renderer_rejects_unknown_hosts_protects_main_origin_and_streams():
    value=site()
    rendered=gateway.render_nginx([value])
    assert 'default_server' in rendered and 'return 444' in rendered
    assert 'server_name '+value['slug']+'.site.hnm.151051.xyz;' in rendered
    assert 'proxy_set_header Host hnm.151051.xyz;' in rendered
    assert 'location ^~ /internal/ { return 404; }' in rendered
    main=rendered.split('server_name hnm.151051.xyz;',1)[1].split('server {',1)[0]
    assert 'location = /internal { return 404; }' in main
    api,frontend=main.split(' location / {',1)
    assert 'location ~ ^/(api|device)(/|$)' in api and 'proxy_pass http://10.88.2.8:4174;' in api
    assert 'proxy_pass http://10.88.2.8:5173;' in frontend
    assert 'proxy_set_header Origin' not in rendered
    assert 'proxy_buffering off' in rendered and 'proxy_set_header Upgrade $http_upgrade' in rendered
    with pytest.raises(ValueError): gateway.render_nginx([dict(value,slug='good;return 200')])


def test_renderer_production_switch_preserves_api_tenant_and_internal_routes():
    value=site()
    rendered=gateway.render_nginx([value],mode='production')
    assert '10.88.2.8:5173' not in rendered
    assert rendered.count('proxy_pass http://10.88.2.8:4174;')==2
    assert 'proxy_set_header Origin' not in rendered
    assert 'location = /internal { return 404; }' in rendered
    assert f'{value["slug"]}.site.hnm.151051.xyz' in rendered
    with pytest.raises(ValueError): gateway.render_nginx([],mode='10.0.0.1:9000;')


def test_frontend_mode_requires_private_root_owned_valid_json(tmp_path):
    config=tmp_path/'sites.conf'; mode=tmp_path/'frontend-mode.json'
    assert gateway.frontend_mode(config)=='development'
    mode.write_text('{"mode":"production"}');mode.chmod(0o600)
    assert gateway.frontend_mode(config)=='production'
    mode.chmod(0o644)
    with pytest.raises(ValueError): gateway.frontend_mode(config)
    mode.chmod(0o600);mode.write_text('{"mode":"other"}')
    with pytest.raises(ValueError): gateway.frontend_mode(config)
    mode.unlink();mode.symlink_to(tmp_path/'absent')
    with pytest.raises(OSError): gateway.frontend_mode(config)


class HostError(Exception):
    def __init__(self,code,*_): self.code=code


def host(monkeypatch,tmp_path):
    monkeypatch.setattr(host_module,'ROOT',tmp_path/'registry')
    owner=str(uuid4())
    class Base:
        def __init__(self):
            self.rec={'user_id':owner,'container_id':'a'*64,'instance':str(uuid4())}
            self.running=True; self.calls=[]; self.reject=False
            self.docker=SimpleNamespace(run=self.run)
        def validate_request(self,value): raise HostError('invalid_request')
        def load(self,user_id,optional=False):
            assert user_id==owner; return self.rec
        def owned(self,rec,kind,**kwargs):
            assert rec is self.rec
            return {'State':{'Running':self.running}}
        def run(self,args,data):
            self.calls.append((args,json.loads(data)))
            if self.reject: return 0,b'{"ok":false,"error":"SITE_PROJECT_UNAVAILABLE"}',b''
            request=json.loads(data)['request']
            if request['action']=='sync':
                value={'policy_version':request['policy_version'],'sites':[{'id':s['id'],'version':s['version'],
                    'status':'unreachable','reachable':False,'process':{'state':'unmanaged'},'lastError':None} for s in request['sites']]}
            else: value={}
            return 0,json.dumps({'ok':True,**value}).encode(),b''
    def fail(code,*args): raise HostError(code)
    module=SimpleNamespace(Controller=Base,fail=fail,PYTHON='/usr/local/bin/python',ControlError=HostError)
    host_module.install(module)
    monkeypatch.setattr(host_module,'HELPER_ROOT',ROOT)
    # Production deployment renames the shared contract into sites_contract.py.
    original=Path.read_text
    def read_text(path,*args,**kwargs):
        if path==ROOT/'sites_contract.py': return (ROOT/'contract.py').read_bytes().decode()
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',read_text)
    monkeypatch.setattr(host_module,'await_applied',lambda *_args,**_kwargs:None)
    return module.Controller(),owner


def test_host_sync_never_uses_client_host_paths_and_stale_policy_rejected(monkeypatch,tmp_path):
    controller,owner=host(monkeypatch,tmp_path); value=site()
    request={'op':'sites_sync','user_id':owner,'policy_version':10,'sites':[value]}
    controller.validate_request(request)
    result=controller.dispatch(request)
    assert result['user_id']==owner and result['sites'][0]['id']==value['id']
    args,data=controller.calls[0]
    assert args[:5]==['exec','-i','--user','10000:10000','a'*64]
    assert data['request']['sites']==[value]
    assert host_module.read_manifest(owner)['sites']==[value]
    with pytest.raises(HostError) as exc: controller.dispatch(dict(request,policy_version=9))
    assert exc.value.code=='site_policy_conflict'
    with pytest.raises(HostError): controller.validate_request(dict(request,ip='10.88.2.8'))


def test_host_refreshes_boot_lease_after_wall_clock_rollback(monkeypatch,tmp_path):
    controller,owner=host(monkeypatch,tmp_path)
    value=site(); request={'op':'sites_sync','user_id':owner,'policy_version':2**62,'sites':[value]}
    controller.dispatch(request)
    before=host_module.read_manifest(owner)
    monkeypatch.setattr(host_module.time,'time',lambda:before['updated']-28800)
    controller.dispatch(dict(request,policy_version=2**62+1))
    after=host_module.read_manifest(owner)
    assert after['updated']<before['updated']
    assert after['updated_boottime']>=before['updated_boottime']
    assert len(gateway.desired_sites(host_module.ROOT))==1
    with pytest.raises(HostError) as exc:
        controller.dispatch(request)
    assert exc.value.code=='site_policy_conflict'


def test_host_revocation_persists_despite_missing_or_broken_supervisor(monkeypatch,tmp_path):
    controller,owner=host(monkeypatch,tmp_path); value=site()
    controller.dispatch({'op':'sites_sync','user_id':owner,'policy_version':1,'sites':[value]})
    controller.reject=True
    with pytest.raises(HostError):
        controller.dispatch({'op':'sites_sync','user_id':owner,'policy_version':2,'sites':[]})
    snapshot=host_module.read_manifest(owner)
    assert snapshot['sites']==[] and not snapshot['ready']
    controller.reject=False; controller.running=False
    result=controller.dispatch({'op':'sites_sync','user_id':owner,'policy_version':3,'sites':[]})
    assert result['sites']==[]
    assert host_module.read_manifest(owner)['sites']==[]


def test_exact_gateway_ack_required_before_release(monkeypatch,tmp_path):
    monkeypatch.setattr(host_module,'ROOT',tmp_path)
    value,path=manifest(tmp_path,[site()])
    applied=tmp_path/'applied'; applied.mkdir(mode=0o700)
    ack=applied/(value['user_id']+'.json')
    ack.write_text(json.dumps({'policy_version':value['policy_version'],'manifest_hash':'wrong'}));ack.chmod(0o600)
    with pytest.raises(TimeoutError): host_module.await_applied(value,timeout=.03)
    ack.write_text(json.dumps({'policy_version':value['policy_version'],'manifest_hash':host_module.manifest_hash(value)}));ack.chmod(0o600)
    host_module.await_applied(value,timeout=.03)


def test_failed_nginx_reload_never_acknowledges_and_retries_identical_files(monkeypatch,tmp_path):
    instance=gateway.Gateway(tmp_path,tmp_path/'sockets',tmp_path/'sites.conf',reload=True)
    previous='previous nginx configuration\n'
    instance.config.write_text(previous)
    calls=[]; fail=True
    def run(argv,**kwargs):
        calls.append(argv)
        if argv[0]=='/usr/bin/systemctl' and argv[1]=='reload' and fail:
            raise gateway.subprocess.CalledProcessError(1,argv)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(gateway.subprocess,'run',run)
    with pytest.raises(gateway.subprocess.CalledProcessError): instance.write_nginx()
    assert instance.config.read_text()==previous and instance.applied_content is None
    fail=False;instance.write_nginx()
    expected=gateway.render_nginx([])
    assert instance.config.read_text()==expected and instance.applied_content==expected
    before=len(calls);instance.write_nginx();assert len(calls)==before
    # Process restart must not trust an existing identical file as applied.
    restarted=gateway.Gateway(tmp_path,tmp_path/'sockets',tmp_path/'sites.conf',reload=True)
    fail=True
    with pytest.raises(gateway.subprocess.CalledProcessError): restarted.write_nginx()
    assert restarted.applied_content is None
    fail=False;restarted.write_nginx();assert restarted.applied_content==expected


async def test_withdrawal_closes_live_connections_before_waiting_for_server():
    with TemporaryDirectory(prefix="hmg-") as short_directory:
        tmp_path=Path(short_directory)
        instance=gateway.Gateway(tmp_path,tmp_path/'sockets',tmp_path/'sites.conf')
        value=site();key=value['id']
        route=gateway.Route(value,os.open('/dev/null',os.O_RDONLY))
        async def held_connection(reader,writer):
            task=asyncio.current_task();route.tasks.add(task)
            try:
                writer.write(b'ready\n');await writer.drain()
                await reader.read()
            finally:
                writer.close();await writer.wait_closed();route.tasks.discard(task)
        path=instance.sockets/(key+'.sock')
        route.server=await asyncio.start_unix_server(held_connection,path=str(path))
        instance.routes[key]=route
        reader,writer=await asyncio.open_unix_connection(str(path))
        try:
            assert await reader.readline()==b'ready\n'
            # In Python 3.13 wait_closed waits for this still-live transport. The
            # client deliberately keeps it open until the withdrawal closes it.
            await asyncio.wait_for(instance.remove(key),timeout=1)
            assert await asyncio.wait_for(reader.read(),timeout=1)==b''
            assert key not in instance.routes and not route.tasks and not path.exists()
            with pytest.raises(OSError):os.fstat(route.namespace)
        finally:
            writer.close();await writer.wait_closed()
            tasks=list(route.tasks)
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            route.server.close();await route.server.wait_closed()
