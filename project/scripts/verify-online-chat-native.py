"""Run only in an isolated candidate container: native Hermes with a local test provider.

No external network, production profiles, channel credentials or model keys are used.
"""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
from uuid import uuid4

sys.path.insert(0, '/usr/local/lib/happynewmah')
import runtime_profiles as rp

calls = []
class Vendor(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
        self.wfile.write(json.dumps({'data': [{'id':'smoke-model'}]}).encode())
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if 'messages' not in body:
            self.send_response(400); self.end_headers(); self.wfile.write(b'{}'); return
        latest = next((m['content'] for m in reversed(body['messages']) if m['role'] == 'user'), '')
        if body.get('max_tokens') == 128: calls.append(body)
        if 'slow-smoke' in str(latest): time.sleep(4)
        value = ('Hermes native smoke reply ' + str(len([m for m in body['messages'] if m['role'] == 'user']))) if body.get('max_tokens') == 128 else '{"title":"Native smoke conversation"}'
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream' if body.get('stream') else 'application/json'); self.end_headers()
        if body.get('stream'):
            self.wfile.write(('data: '+json.dumps({'id':'smoke','object':'chat.completion.chunk','model':'smoke-model','choices':[{'index':0,'delta':{'role':'assistant','content':value},'finish_reason':None}]})+'\n\n').encode()); self.wfile.flush()
            self.wfile.write(('data: '+json.dumps({'id':'smoke','object':'chat.completion.chunk','model':'smoke-model','choices':[{'index':0,'delta':{},'finish_reason':'stop'}],'usage':{'prompt_tokens':10,'completion_tokens':5,'total_tokens':15}})+'\n\ndata: [DONE]\n\n').encode())
        else:
            self.wfile.write(json.dumps({'id':'smoke','object':'chat.completion','model':'smoke-model','choices':[{'index':0,'message':{'role':'assistant','content':value},'finish_reason':'stop'}],'usage':{'prompt_tokens':10,'completion_tokens':5,'total_tokens':15}}).encode())

server = ThreadingHTTPServer(('127.0.0.1',18888),Vendor)
threading.Thread(target=server.serve_forever,daemon=True).start()
manager = rp.Supervisor(startup_seconds=1)
manager._configure('default', {'model': {'default':'smoke-model','provider':'custom','base_url':'http://127.0.0.1:18888/v1','api_key':'isolated-test-only','api_mode':'chat_completions','max_tokens':128}, 'agent': {'max_turns':3}},
    {'API_SERVER_ENABLED':'true','API_SERVER_HOST':'127.0.0.1','API_SERVER_PORT':'19000','API_SERVER_KEY':'isolated-api-test-key'})
result = manager.handle({'action':'start','profile':'default'})
assert result['ok'], result

def bridge(value):
    connection = http.client.HTTPConnection('127.0.0.1',19000,timeout=20)
    try:
        connection.request('POST','/api/hm-chat',json.dumps(value),{'Authorization':'Bearer isolated-api-test-key','Content-Type':'application/json'})
        response = connection.getresponse()
        return json.loads(response.read())
    finally: connection.close()

def wait(key):
    events=[];cursor=0
    for _ in range(300):
        value=bridge({'action':'poll','requestId':key,'cursor':cursor});assert value['ok'],value
        events.extend(value['events']);cursor=value['cursor']
        if value['state'] in ('failed','completed','interrupted') and not value['hasMore']:
            return value,events
        time.sleep(.1)
    raise AssertionError('native run timeout')

try:
    for _ in range(150):
        try:
            result = bridge({'action':'list','offset':0})
            if result.get('ok'): break
        except (OSError,ValueError): pass
        time.sleep(.1)
    else:
        raise AssertionError('bridge not ready')
    sid,key=str(uuid4()),str(uuid4())
    assert bridge({'action':'create','sessionId':sid})['ok']
    payload={'action':'send','sessionId':sid,'requestId':key,'message':'hello-smoke'}
    assert bridge(payload)['ok']
    assert bridge(payload)['ok']
    result,events=wait(key)
    assert result['state']=='completed',(result,events)
    assert any(e.get('text','').startswith('Hermes native smoke reply') for e in events),events
    assert len(calls)==1,[(b.get('max_tokens'),[(m['role'],str(m.get('content',''))[-220:]) for m in b['messages'][-2:]]) for b in calls]
    messages=bridge({'action':'messages','sessionId':sid,'offset':0})
    assert [m['role'] for m in messages['messages']]==['user','assistant'],messages
    key2=str(uuid4());assert bridge({'action':'send','sessionId':sid,'requestId':key2,'message':'second-smoke'})['ok']
    result,events=wait(key2);assert result['state']=='completed',result
    assert any('reply 2' in e.get('text','') for e in events),events
    unicode_sid,unicode_key=str(uuid4()),str(uuid4())
    assert bridge({'action':'create','sessionId':unicode_sid})['ok']
    assert bridge({'action':'send','sessionId':unicode_sid,'requestId':unicode_key,'message':'😀'*8000})['ok']
    unicode_result,_=wait(unicode_key);assert unicode_result['state']=='completed',unicode_result
    unicode_history=bridge({'action':'messages','sessionId':unicode_sid,'offset':0})
    assert unicode_history['ok'] and len(unicode_history['messages'][0]['text'])==8000
    slow=str(uuid4());assert bridge({'action':'send','sessionId':sid,'requestId':slow,'message':'slow-smoke'})['ok']
    other=bridge({'action':'send','sessionId':sid,'requestId':str(uuid4()),'message':'duplicate-turn'})
    assert other=={'ok':False,'code':'CHAT_BUSY'},other
    time.sleep(.5)
    stopped=bridge({'action':'stop','requestId':slow});assert stopped['ok'],stopped
    result,events=wait(slow);assert result['state']=='interrupted',result
    print(json.dumps({'nativeHermes':True,'streamedReply':True,'historyPersisted':True,'contextContinued':True,
                      'idempotentSend':True,'concurrentWebRejected':True,'stopDrained':True,'largeUnicodeHistory':True,'externalNetworkUsed':False}))
finally:
    manager.shutdown();server.shutdown()
