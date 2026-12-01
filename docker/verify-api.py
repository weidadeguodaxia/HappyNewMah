import json,pathlib,subprocess,urllib.request,urllib.error,time,sys
ROOT=pathlib.Path('/data/HappyNewMah')
key=next(line.split('=',1)[1].strip() for line in (ROOT/'.hermes/.env').read_text().splitlines() if line.startswith('API_SERVER_KEY='))
# Run the authenticated client inside an existing LAN peer, not the target.
# Its token is supplied through stdin, never as a process command argument.
client='''import json,urllib.request,urllib.error,time
base="http://10.88.2.8:8642"
key=KEY_VALUE
out={}
def req(path,body=None,auth=True):
    data=json.dumps(body).encode() if body is not None else None
    h={"Content-Type":"application/json"}
    if auth:h["Authorization"]="Bearer "+key
    r=urllib.request.urlopen(urllib.request.Request(base+path,data=data,headers=h),timeout=480)
    return r.status,json.loads(r.read())
out["health"]=req("/health",auth=False)
try: req("/v1/models",auth=False);out["unauthenticated_rejected"]=False
except urllib.error.HTTPError as e:out["unauthenticated_status"]=e.code;out["unauthenticated_rejected"]=e.code==401
out["models"]=req("/v1/models")
out["detailed_health"]=req("/health/detailed")
started=time.monotonic()
body={"model":"hermes-agent","messages":[{"role":"user","content":"部署验收：请使用 terminal 工具执行 id -u，然后将固定文本 HAPPYNEWMAH_PERSISTENCE_OK 写入 /home/hermes/.hermes/deployment-persistence-check.txt。完成后用一句中文报告实际 UID 和写入结果，不要读取任何密钥或配置文件。"}],"stream":False}
out["chat"]=req("/v1/chat/completions",body)
out["chat_elapsed_seconds"]=round(time.monotonic()-started,2)
print(json.dumps(out,ensure_ascii=False))
'''
client=client.replace('KEY_VALUE',repr(key))
p=subprocess.run(['docker','exec','-i','nginx_server','python3','-'],input=client,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=540)
print(p.stdout)
(ROOT/'deployment-logs/api-verification.json').write_text(p.stdout)
if p.returncode: sys.exit(p.returncode)
result=json.loads(p.stdout)
assert result['unauthenticated_rejected']
assert result['chat'][0]==200
print('LAN_PEER_E2E_PASSED')
