import asyncio
import io
import json
import time
from uuid import uuid4
from pathlib import Path
from types import SimpleNamespace

import pytest
from backend.credentials import initialize_key
from backend.domain import DomainError
from backend.models import ModelCredentials, base_url, bridge_signature, fallback_status

ORIGIN='http://127.0.0.1:4174'

@pytest.fixture
def credential_key(tmp_path,monkeypatch):
    path=tmp_path/'models.key';monkeypatch.setenv('HM_CHANNEL_KEY_FILE',str(path));initialize_key();return path

@pytest.fixture
def bridge(tmp_path,monkeypatch):
    path=tmp_path/'bridge.key';path.write_text('a'*64);path.chmod(0o600)
    monkeypatch.setenv('HM_MODEL_BRIDGE_KEY_FILE',str(path));return path.read_bytes()

async def login(app_client):
    app,client,user,password=app_client
    result=await client.post('/api/login',headers={'Origin':ORIGIN},json={'username':user['username'],'password':password})
    assert result.status_code==200
    return app.state.db,client,{'Origin':ORIGIN,'X-CSRF-Token':result.json()['csrfToken']},user


def catalog(url,key,method,suffix,body=None):
    assert key=='Test_Model_Key'
    return 200,{'data':[{'id':'model-a'},{'id':'model-b'}]}

async def provider(client,headers,revision=0,**extra):
    return await client.post('/api/models/providers',headers=headers,json={'expectedRevision':revision,'kind':'deepseek','name':'Primary',
        'baseUrl':'https://api.example.com/v1','apiKey':'Test_Model_Key',**extra})

async def routing(client,headers,state,routes,**extra):
    return await client.post('/api/models/routing',headers=headers,json={'expectedRevision':state['revision'],'active':True,
        'providers':[{'id':p['id'],'enabled':p['enabled']} for p in state['providers']], 'routes':routes,**extra})

async def invoke(client,owner,key,suffix='/chat/completions',body=None,stamp=None,method='POST'):
    raw=json.dumps(body or {'model':'hermes-llm','messages':[{'role':'user','content':'Hi'}]}).encode() if method=='POST' else b''
    stamp=stamp or str(time.time_ns())
    headers={'X-HM-Timestamp':stamp,'X-HM-Method':method,'X-HM-Signature':bridge_signature(key,stamp,str(owner),method,suffix,raw)}
    return await client.post('/internal/model-route/'+str(owner)+suffix,headers=headers,content=raw)

async def test_password_change_revokes_all_sessions_and_rejects_old_password(app_client):
    db,client,headers,user=await login(app_client)
    old=app_client[3];new='New_Secure_Password_9876'
    await client.post('/api/login',headers={'Origin':ORIGIN},json={'username':user['username'],'password':old})
    current=(await client.get('/api/session')).json();headers['X-CSRF-Token']=current['csrfToken']
    assert (await client.post('/api/account/password',headers={'Origin':ORIGIN},json={'currentPassword':old,'newPassword':new})).status_code==403
    wrong=await client.post('/api/account/password',headers=headers,json={'currentPassword':'wrong','newPassword':new})
    assert wrong.status_code==400
    assert (await db.one('SELECT attempts FROM login_limits WHERE bucket=$1',[__import__('backend.domain',fromlist=['digest']).digest('password-change:'+str(user['id']))]))['attempts']==1
    changed=await client.post('/api/account/password',headers=headers,json={'currentPassword':old,'newPassword':new})
    assert changed.status_code==200 and changed.json()['reauthenticate']
    assert (await db.one('SELECT count(*) AS n FROM sessions'))['n']==0
    assert (await client.get('/api/session')).status_code==401
    assert (await client.post('/api/login',headers={'Origin':ORIGIN},json={'username':user['username'],'password':old})).status_code==401
    assert (await client.post('/api/login',headers={'Origin':ORIGIN},json={'username':user['username'],'password':new})).status_code==200
    audits=await db.query("SELECT * FROM audit_events WHERE action='account.password.changed'")
    assert len(audits)==1 and new not in json.dumps(audits,default=str)

async def test_password_rate_limit_persists_failed_attempts(app_client):
    _,client,headers,_=await login(app_client)
    for _ in range(8):
        assert (await client.post('/api/account/password',headers=headers,json={'currentPassword':'bad','newPassword':'Long_New_Password_42'})).status_code==400
    assert (await client.post('/api/account/password',headers=headers,json={'currentPassword':app_client[3],'newPassword':'Long_New_Password_42'})).status_code==429

async def test_catalog_encryption_selection_order_disable_and_conflict(app_client,credential_key,monkeypatch):
    monkeypatch.setattr('backend.models.request_json',catalog)
    db,client,headers,user=await login(app_client)
    result=await provider(client,headers);assert result.status_code==200,result.text
    state=result.json();p=state['providers'][0]
    assert p['models']==['model-a','model-b'] and not state['routingActive']
    assert 'Test_Model_Key' not in result.text
    row=await db.one('SELECT * FROM model_providers')
    assert 'Test_Model_Key' not in row['secret_ciphertext']
    assert ModelCredentials().decrypt(row['secret_ciphertext'],user['id'],row['id'])=='Test_Model_Key'
    with pytest.raises(DomainError):ModelCredentials().decrypt(row['secret_ciphertext'],str(uuid4()),row['id'])
    choice=[{'providerId':p['id'],'model':'model-b','enabled':False},{'providerId':p['id'],'model':'model-a','enabled':True}]
    saved=await routing(client,headers,state,choice);assert saved.status_code==200,saved.text
    assert [r['model'] for r in saved.json()['routes']]==['model-b','model-a']
    assert saved.json()['routes'][0]['enabled'] is False
    assert (await routing(client,headers,state,choice)).status_code==409
    assert (await routing(client,headers,saved.json(),[{'providerId':p['id'],'model':'unverified','enabled':True}])).status_code==400
    audits=await db.query('SELECT * FROM audit_events')
    assert 'Test_Model_Key' not in json.dumps(audits,default=str)
    updated=await client.patch('/api/models/providers/'+p['id'],headers=headers,json={'expectedRevision':saved.json()['revision'],'kind':'deepseek','name':'Updated','baseUrl':p['baseUrl'],'apiKey':''})
    assert updated.status_code==200,updated.text
    assert len(updated.json()['routes'])==2
    removed=await client.request('DELETE','/api/models/providers/'+p['id'],headers=headers,json={'expectedRevision':updated.json()['revision']})
    assert removed.status_code==200 and not removed.json()['routes']
    assert removed.json()['routingActive'] # Never silently restore the legacy upstream after deleting the last provider.

async def test_manual_models_perform_real_validation_and_failed_validation_never_persists(app_client,credential_key,monkeypatch):
    db,client,headers,_=await login(app_client)
    calls=[]
    def manual(url,key,method,suffix,body=None):
        calls.append((method,suffix,json.loads(body)))
        return 200,{'choices':[{'message':{'content':'ok'}}]}
    monkeypatch.setattr('backend.models.request_json',manual)
    result=await provider(client,headers,modelIds=['manual-one','manual-two'])
    assert result.status_code==200,result.text
    assert len(calls)==2 and all(x[0:2]==('POST','/chat/completions') and x[2]['max_tokens']==1 for x in calls)
    assert result.json()['providers'][0]['models']==['manual-one','manual-two']
    monkeypatch.setattr('backend.models.request_json',lambda *args:(401,{'error':{'message':'Sensitive upstream key'}}))
    result=await provider(client,headers,revision=1)
    assert result.status_code==400 and 'Sensitive' not in result.text
    assert (await db.one('SELECT count(*) AS n FROM model_providers'))['n']==1

async def test_models_ownership_csrf_authorization_and_revalidation_race(app_client,credential_key,monkeypatch):
    monkeypatch.setattr('backend.models.request_json',catalog)
    db,client,headers,user=await login(app_client)
    assert (await provider(client,{'Origin':ORIGIN})).status_code==403
    state=(await provider(client,headers)).json()
    other=await db.one("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'other','Other',password_hash,group_id FROM users WHERE id=$1 RETURNING id",[user['id']])
    row=await db.one('SELECT * FROM model_providers')
    await db.query('UPDATE model_providers SET owner_id=$1 WHERE id=$2',[other['id'],row['id']])
    assert not (await client.get('/api/models')).json()['providers']
    assert (await client.patch('/api/models/providers/'+str(row['id']),headers=headers,json={})).status_code==404
    await db.query("UPDATE users SET role='user' WHERE id=$1",[user['id']])
    await db.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{invokeModel}','false')")
    assert (await client.get('/api/models')).status_code==403

class Response:
    def __init__(self,status,data=b'',ctype='application/json'):
        self.status=status;self.data=io.BytesIO(data);self.ctype=ctype;self.closed=False
    def read(self,n):return self.data.read(n)
    def read1(self,n):return self.data.read(n)
    def getheader(self,name,default=None):return self.ctype if name=='Content-Type' else default
    def close(self):self.closed=True

class Connection:
    def __init__(self,response=None):self.response=response;self.closed=False;self.deadline=SimpleNamespace(remaining=lambda:10,close=lambda:None)
    def read(self,n):return self.response.read(n)
    def read1(self,n):return self.response.read1(n)
    def close(self):
        self.closed=True
        if self.response:self.response.close()

def respond(status,data):
    response=Response(status,data)
    return Connection(response),response

async def configured(app_client,monkeypatch):
    monkeypatch.setattr('backend.models.request_json',catalog)
    db,client,headers,user=await login(app_client)
    state=(await provider(client,headers)).json();pid=state['providers'][0]['id']
    choice=[{'providerId':pid,'model':'model-a','enabled':True},{'providerId':pid,'model':'model-b','enabled':True}]
    saved=await routing(client,headers,state,choice)
    assert saved.status_code==200,saved.text
    return db,client,headers,user,saved.json()

@pytest.mark.parametrize('failure',[402,429,500,'timeout',400,401])
async def test_live_routing_fails_over_before_output_and_cools_down(app_client,credential_key,bridge,monkeypatch,failure):
    db,client,headers,user,state=await configured(app_client,monkeypatch)
    attempts=[];connections=[];responses=[]
    def upstream(url,key,method,suffix,body,timeout):
        payload=json.loads(body);attempts.append(payload['model']);assert key=='Test_Model_Key'
        assert payload['max_tokens']==8 and 'max_completion_tokens' not in payload
        if len(attempts)==1 and failure=='timeout':raise TimeoutError()
        status=failure if len(attempts)==1 else 200
        data=json.dumps({'error':{'code':'insufficient_quota'}}).encode() if status!=200 else b'data: {"choices":[]}\n\ndata: [DONE]\n\n'
        conn=Connection();response=Response(status,data,'application/json' if status!=200 else 'text/event-stream');conn.response=response;connections.append(conn);responses.append(response)
        return conn,response
    monkeypatch.setattr('backend.models.open_upstream',upstream)
    result=await invoke(client,user['id'],bridge,body={'model':'hermes-llm','max_completion_tokens':8,'stream':True})
    assert result.status_code==200,result.text
    assert attempts==['model-a','model-b'] and '[DONE]' in result.text
    assert all(c.closed for c in connections) and all(r.closed for r in responses)
    assert (await db.one("SELECT last_error,cooldown_until FROM model_routes WHERE model='model-a'"))['cooldown_until'] is not None
    attempts.clear()
    # Cooldown skips first route; make successful provider return 200 directly.
    monkeypatch.setattr('backend.models.open_upstream',lambda *args:respond(200,b'{"choices":[]}'))
    assert (await invoke(client,user['id'],bridge)).status_code==200

async def test_no_fallback_after_invalid_prompt_and_disabled_models_are_skipped(app_client,credential_key,bridge,monkeypatch):
    db,client,headers,user,state=await configured(app_client,monkeypatch)
    attempts=[]
    def reject(*args):
        attempts.append(json.loads(args[4])['model']);return respond(400,b'{"error":{"code":"invalid_request"}}')
    monkeypatch.setattr('backend.models.open_upstream',reject)
    assert (await invoke(client,user['id'],bridge)).status_code==400
    assert attempts==['model-a']
    choice=[{'providerId':state['providers'][0]['id'],'model':'model-a','enabled':False},{'providerId':state['providers'][0]['id'],'model':'model-b','enabled':False}]
    state=(await routing(client,headers,state,choice)).json()
    assert (await invoke(client,user['id'],bridge)).status_code==503
    assert attempts==['model-a']
    # Disabled user rejects even signed host requests.
    await db.query("UPDATE users SET status='disabled' WHERE id=$1",[user['id']])
    assert (await invoke(client,user['id'],bridge)).status_code==403

async def test_internal_signature_replay_and_expiry_and_legacy(app_client,bridge):
    db,client,headers,user=await login(app_client)
    assert (await client.post('/internal/model-route/'+str(user['id'])+'/models')).status_code==404
    assert (await invoke(client,user['id'],b'b'*64)).status_code==401
    assert (await invoke(client,user['id'],bridge,stamp=str(time.time_ns()-60_000_000_000))).status_code==401
    stamp=str(time.time_ns())
    response=await invoke(client,user['id'],bridge,stamp=stamp)
    assert response.status_code==409 and response.headers['X-HM-Model-Route']=='legacy'
    assert (await invoke(client,user['id'],bridge,stamp=stamp)).status_code==401

@pytest.mark.parametrize('url',['http://example.com/v1','https://user:key@example.com/v1','https://example.com:8443/v1','https://example.com/v1?secret=x','https://example.com/../v1','https://example.com/\\bad'])
def test_provider_urls_reject_unsafe_targets(url):
    with pytest.raises(DomainError):base_url(url)

@pytest.mark.parametrize('address,family', [
    ('10.188.1.11', 2), ('172.16.2.3', 2), ('192.168.1.20', 2),
    ('127.0.0.1', 2), ('169.254.1.2', 2), ('8.8.8.8', 2),
    ('fd00::1', 10), ('::1', 10), ('2606:4700:4700::1111', 10),
])
def test_pinned_dns_accepts_all_network_scopes_without_authorization(monkeypatch, tmp_path, address, family):
    from backend.model_transport import resolve_upstream
    path = tmp_path/'obsolete-allowlist.json'
    path.write_text('invalid obsolete configuration')
    monkeypatch.setenv('HM_MODEL_PRIVATE_ALLOWLIST', str(path))
    answers = [[family, 1, 6, '', [address, 443]]]
    monkeypatch.setattr('backend.model_transport.subprocess.run', lambda *a, **k: SimpleNamespace(stdout=json.dumps(answers)))
    assert resolve_upstream('model.example', 443)[0][4] == (address, 443)


def test_pinned_dns_accepts_mixed_answers_and_dns_changes(monkeypatch):
    from backend.model_transport import resolve_upstream
    addresses = ['10.188.1.11', '8.8.8.8']
    monkeypatch.setattr('backend.model_transport.subprocess.run', lambda *a, **k: SimpleNamespace(
        stdout=json.dumps([[2, 1, 6, '', [ip, 443]] for ip in addresses])))
    assert len(resolve_upstream('model.example', 443)) == 2
    addresses[:] = ['10.188.1.12']
    assert resolve_upstream('model.example', 443)[0][4][0] == '10.188.1.12'


async def test_provider_disable_cross_provider_failover_and_empty_catalog(app_client,credential_key,bridge,monkeypatch):
    monkeypatch.setattr('backend.models.request_json',catalog)
    db,client,headers,user=await login(app_client)
    first=(await provider(client,headers)).json()['providers'][0]
    state=(await provider(client,headers,revision=1,name='Backup',baseUrl='https://backup.example.com/v1')).json()
    second=state['providers'][1]
    choices=[{'providerId':first['id'],'model':'model-a','enabled':True},{'providerId':second['id'],'model':'model-b','enabled':True}]
    state=(await routing(client,headers,state,choices)).json()
    attempts=[]
    def upstream(url,*args):
        attempts.append(url)
        return respond(402,b'{"error":{}}') if 'backup' not in url else respond(200,b'{"choices":[]}')
    monkeypatch.setattr('backend.models.open_upstream',upstream)
    assert (await invoke(client,user['id'],bridge)).status_code==200
    assert attempts==[first['baseUrl'],second['baseUrl']]
    changed=await routing(client,headers,state,choices,providers=[{'id':first['id'],'enabled':False},{'id':second['id'],'enabled':True}])
    assert changed.status_code==200
    attempts.clear()
    assert (await invoke(client,user['id'],bridge)).status_code==200 and attempts==[second['baseUrl']]
    listed=await invoke(client,user['id'],bridge,suffix='/models',method='GET')
    assert listed.status_code==200 and listed.json()['data'][0]['id']=='hermes-llm'

async def test_validation_authorization_change_during_network_io_rolls_back(app_client,credential_key,monkeypatch):
    db,client,headers,user=await login(app_client)
    started=asyncio.Event();release=asyncio.Event()
    async def delayed(*args):
        started.set();await release.wait();return catalog(*args)
    original=asyncio.to_thread
    async def controlled(func,*args,**kwargs):
        if func==catalog:return await delayed(*args)
        return await original(func,*args,**kwargs)
    monkeypatch.setattr('backend.models.request_json',catalog)
    monkeypatch.setattr('backend.models.asyncio.to_thread',controlled)
    task=asyncio.create_task(provider(client,headers))
    await started.wait()
    await db.query("UPDATE users SET status='disabled',authorization_version=authorization_version+1 WHERE id=$1",[user['id']])
    release.set()
    result=await task
    assert result.status_code==403 and (await db.one('SELECT count(*) AS n FROM model_providers'))['n']==0

def test_private_listener_metadata_and_duplicate_process_safety(monkeypatch,tmp_path):
    import socket
    import backend.listeners as listeners
    monkeypatch.setattr('backend.models.bridge_key',lambda:b'a'*64)
    real_path=listeners.Path
    monkeypatch.setattr(listeners,'Path',lambda path:tmp_path if path=='/home/lion/.config/happynewmah' else real_path(path))
    with socket.socket() as reserve:reserve.bind(('127.0.0.1',0));port=reserve.getsockname()[1]
    sockets=listeners.routing_sockets('127.0.0.1',port)
    try:
        p=tmp_path/'model-routing.sock'
        assert p.stat().st_mode & 0o777==0o600
        inode=p.stat().st_ino
        with pytest.raises(OSError):listeners.routing_sockets('127.0.0.1',port)
        assert p.stat().st_ino==inode
    finally:
        for sock in sockets:sock.close()

def test_upstream_headers_use_request_budget(monkeypatch):
    from backend import model_transport
    timeouts = []
    class Socket:
        def settimeout(self, value): timeouts.append(value)
        def shutdown(self, how): pass
        def close(self): pass
    class Response:
        status = 200
        def getheader(self, key, default=None): return default
        def close(self): pass
    class Connection:
        def __init__(self, *args, **kwargs): self.sock = Socket()
        def request(self, *args, **kwargs): pass
        def getresponse(self): return Response()
        def close(self): pass
    monkeypatch.setattr(model_transport, 'resolve_upstream', lambda *args: [('family', None, None, None, ('127.0.0.1', 443))])
    monkeypatch.setattr(model_transport, 'PinnedHTTPS', Connection)
    connection, _ = model_transport.open_upstream('https://example.com/v1', 'fixture', 'POST', '/responses', timeout=900)
    try:
        assert timeouts and all(value > 899 for value in timeouts)
    finally:
        connection.close()


def test_upstream_close_interrupts_blocked_response_reader():
    import socket
    import threading
    import http.client
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    from backend.model_transport import UpstreamDeadline,UpstreamConnection
    release=threading.Event();headers=threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            self.send_response(200);self.send_header('Content-Length','100');self.end_headers();headers.set();release.wait(3)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
    runner=threading.Thread(target=server.serve_forever,daemon=True);runner.start()
    deadline=UpstreamDeadline(5);conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=5)
    conn.connect();deadline.track(conn.sock);conn.request('GET','/');response=conn.getresponse()
    wrapper=UpstreamConnection(conn,response,deadline);done=threading.Event()
    def reader():
        try:wrapper.read1(100)
        except OSError:pass
        finally:done.set()
    thread=threading.Thread(target=reader,daemon=True);thread.start()
    try:
        wrapper.close()
        assert done.wait(1),'Cancelling a stream must interrupt its blocking socket read'
    finally:
        release.set();server.shutdown();server.server_close();runner.join(2);thread.join(2)


async def test_profile_fixed_routing_ignores_queue_and_never_fails_over(app_client,credential_key,bridge,monkeypatch):
    from backend.models import candidates
    monkeypatch.setattr('backend.models.request_json',catalog)
    db,client,headers,user=await login(app_client)
    state=(await provider(client,headers)).json();p=state['providers'][0]
    profile=await db.one("INSERT INTO profiles(owner_id,display_name,status,memory_mode,memory_version) VALUES($1,'Model test','stopped','independent',1) RETURNING id",[user['id']])
    async def binding(mode, model=None):
        from backend.runtime import insert_operation
        async with db.transaction() as c:
            op=await insert_operation(c,user['id'],user['id'],profile['id'],str(uuid4()),'test','configure_profile')
            await c.query('INSERT INTO profile_model_bindings(id,owner_id,profile_id,mode,provider_id,model) VALUES($1,$2,$3,$4,$5,$6)',[op['id'],user['id'],profile['id'],mode,p['id'] if model else None,model])
        return 'hm-model-'+str(op['id']).replace('-','')
    fixed=await binding('fixed','model-b');auto=await binding('auto')
    assert [r['model'] for r in await candidates(db,user['id'],fixed)] == ['model-b']
    assert await candidates(db,user['id'],auto) == []
    forwarded=[]
    def success(url,key,method,suffix,body,timeout):
        forwarded.append(json.loads(body)['model'])
        assert key=='Test_Model_Key'
        return respond(200,b'{"choices":[{"message":{"content":"ok"}}]}')
    monkeypatch.setattr('backend.models.open_upstream',success)
    result=await invoke(client,user['id'],bridge,body={'model':fixed,'messages':[{'role':'user','content':'Hi'}]})
    assert result.status_code==200 and forwarded==['model-b']
    calls=[]
    def unavailable(url,key,method,suffix,body,timeout):
        calls.append(json.loads(body)['model']);raise OSError('unavailable')
    monkeypatch.setattr('backend.models.open_upstream',unavailable)
    result=await invoke(client,user['id'],bridge,body={'model':fixed,'messages':[{'role':'user','content':'Hi'}]})
    assert result.status_code==503 and calls==['model-b']
    # Enabling the queue does not override the fixed choice.
    saved=await routing(client,headers,state,[{'providerId':p['id'],'model':'model-a','enabled':True}])
    assert saved.status_code==200
    assert [r['model'] for r in await candidates(db,user['id'],fixed)] == ['model-b']
    assert [r['model'] for r in await candidates(db,user['id'],auto)] == ['model-a']
    unknown=await invoke(client,user['id'],bridge,body={'model':'hm-model-'+uuid4().hex})
    assert unknown.status_code==403 and 'legacy' not in unknown.text
    await db.query('UPDATE model_providers SET enabled=false WHERE id=$1',[p['id']])
    assert await candidates(db,user['id'],fixed)==[]
    await db.query('DELETE FROM model_providers WHERE id=$1',[p['id']])
    assert await candidates(db,user['id'],fixed)==[]
