#!/usr/bin/env python3
"""Production protocol smoke test with one disposable owner; no Windows claim.

Run inside the manager with its protected HM_ENV_FILE. Temporary fixtures are
removed in finally. No real tenant, computer, password or model is used.
"""
import asyncio
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from dotenv import load_dotenv
from backend.db import Database
from backend.domain import digest
from backend.security import token

DIRECT='https://c.device.hnm.151051.xyz:23989'
WEB='http://127.0.0.1:4174'
CHUNK=4*1024*1024

def checked(response,label,status=200):
    if response.status_code!=status:raise RuntimeError(label+' HTTP '+str(response.status_code))
    return response.json()

async def main():
    global DIRECT
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--route', choices=['auto','mobile','unicom'], default='auto')
    args=parser.parse_args()
    if args.route == 'unicom': DIRECT='https://u.device.hnm.151051.xyz:23989'
    if os.getenv('HM_ENV_FILE'):load_dotenv(os.environ['HM_ENV_FILE'],override=False)
    db=Database();await db.open()
    owner=str(uuid4());secret,csrf=token(),token();files=[];process=None
    username='device_review_'+uuid4().hex[:12]
    report={'routeMode':args.route,'fileEntry':DIRECT,'windowsVerified':False,'fixturesRemoved':False}
    try:
        async with db.transaction() as c:
            group=await c.one('SELECT id,permissions FROM user_groups WHERE is_default')
            if not group['permissions'].get('startProfile'):raise RuntimeError('Default group lacks device permission')
            await c.query('''INSERT INTO users(id,username,display_name,password_hash,group_id)
                VALUES($1,$2,'电脑协议临时验收','unusable-protocol-fixture',$3)''',[owner,username,group['id']])
            await c.query("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES($1,$2,$3,now()+interval '10 minutes')",[digest(secret),owner,csrf])
        async with httpx.AsyncClient(base_url=WEB,cookies={'hm_session':secret},headers={'Origin':WEB,'X-CSRF-Token':csrf},timeout=30) as web, httpx.AsyncClient(base_url=DIRECT,timeout=30) as native:
            checked(await web.get('/api/session'),'session')
            code=checked(await web.post('/api/devices/pairings',json={}),'pairing')['code']
            binary=Path(__file__).resolve().parents[1]/'clients/windows/dist/protocol-check-linux-amd64'
            process=await asyncio.create_subprocess_exec(str(binary),'-duration','15s','-route',args.route,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
            process.stdin.write((code+'\n').encode());await process.stdin.drain();process.stdin.close()
            for _ in range(100):
                devices=checked(await web.get('/api/devices'),'devices')['devices']
                if devices and devices[0]['online'] and devices[0]['enabled']:break
                if process.returncode is not None:raise RuntimeError('Protocol connector exited before handshake')
                await asyncio.sleep(.1)
            else:raise RuntimeError('Protocol connector did not connect')
            identity=devices[0]['id']
            task=checked(await web.post(f'/api/devices/{identity}/tasks',json={'requestId':str(uuid4()),'action':'system.info','params':{}}),'task')['task']
            for _ in range(100):
                result=checked(await web.get(f'/api/devices/{identity}/tasks/{task["id"]}'),'status')['task']
                if result['state']=='succeeded':break
                await asyncio.sleep(.1)
            else:raise RuntimeError('Protocol task did not finish')
            report['realTlsWssTask']=True
            code=checked(await web.post('/api/devices/pairings',json={}),'file pairing')['code']
            paired=checked(await native.post('/device/pair',json={'code':code,'name':'临时文件协议验证','platform':'windows','clientVersion':'protocol-only'}),'native pair')
            headers={'Authorization':'Bearer '+paired['token']};device=paired['deviceId']
            data=b'x'*CHUNK+b'production-protocol-check'
            metadata={'name':'protocol-check.bin','size':len(data),'sha256':hashlib.sha256(data).hexdigest()}
            row=checked(await native.post('/files',headers=headers,json=metadata),'create file')['transfer'];files.append(row['id'])
            chunk_headers={**headers,'Content-Type':'application/octet-stream'}
            checked(await native.put(f'/files/{row["id"]}/chunks?offset=0',headers=chunk_headers,content=data[:CHUNK]),'first chunk')
            resume=checked(await native.get(f'/files/{row["id"]}',headers=headers),'resume')['transfer']
            if resume['offset']!=CHUNK:raise RuntimeError('Resume offset mismatch')
            checked(await native.put(f'/files/{row["id"]}/chunks?offset=0',headers=chunk_headers,content=data[:CHUNK]),'same chunk replay')
            checked(await native.put(f'/files/{row["id"]}/chunks?offset={CHUNK}',headers=chunk_headers,content=data[CHUNK:]),'tail chunk')
            checked(await native.post(f'/files/{row["id"]}/complete',headers=headers,json={}),'complete')
            ranged=await native.get(f'/files/{row["id"]}/content',headers={**headers,'Range':f'bytes={CHUNK}-'})
            if ranged.status_code!=206 or ranged.content!=data[CHUNK:]:raise RuntimeError('Range content mismatch')
            ticket=checked(await web.post(f'/api/devices/{device}/files/{row["id"]}/ticket',json={'operation':'download'}),'download ticket')
            downloaded=await native.post(f'/files/{row["id"]}/download',headers={'Origin':'null'},data={'ticket':ticket['ticket']})
            if downloaded.status_code!=200 or hashlib.sha256(downloaded.content).hexdigest()!=metadata['sha256']:raise RuntimeError('Form download mismatch')
            report['nativeUploadResumeRangeFormDownload']=True
            row2=checked(await web.post(f'/api/devices/{device}/files',json={**metadata,'name':'to-device-check.bin'}),'web file')['transfer'];files.append(row2['id'])
            ticket=checked(await web.post(f'/api/devices/{device}/files/{row2["id"]}/ticket',json={'operation':'upload'}),'upload ticket')
            auth={'Authorization':'Bearer '+ticket['ticket'],'Origin':'http://10.88.2.8:4174','Content-Type':'application/octet-stream'}
            preflight=await native.options(f'/files/{row2["id"]}/chunks',headers={'Origin':'http://10.88.2.8:4174','Access-Control-Request-Method':'PUT','Access-Control-Request-Headers':'authorization,content-type'})
            if preflight.status_code!=204:raise RuntimeError('CORS preflight failed')
            for offset in range(0,len(data),CHUNK):
                checked(await native.put(f'/files/{row2["id"]}/chunks?offset={offset}',headers=auth,content=data[offset:offset+CHUNK]),'web upload chunk')
            checked(await native.post(f'/files/{row2["id"]}/complete',headers={'Authorization':'Bearer '+ticket['ticket'],'Origin':'http://10.88.2.8:4174'},json={}),'web complete')
            download=await native.get(f'/files/{row2["id"]}/content',headers=headers)
            if download.status_code!=200 or download.content!=data:raise RuntimeError('Device download mismatch')
            report['webTicketUploadNativeDownloadCors']=True
            checked(await native.delete('/device/self',headers=headers),'self revoke')
            if (await native.get(f'/files/{row["id"]}',headers=headers)).status_code!=401:raise RuntimeError('Revoked device credential accepted')
            report['revocation']=True
            await asyncio.wait_for(process.wait(),20)
            if process.returncode:raise RuntimeError('Connector failed to terminate cleanly')
            check=checked(await web.get('/api/devices'),'final list')['devices']
            if not all(item['revokedAt'] for item in check):raise RuntimeError('Connector self-unbind was not persisted')
            manifest=checked(await web.get('/api/device-client/windows/manifest'),'manifest')
            package=await web.get('/api/device-client/windows')
            if package.status_code!=200 or hashlib.sha256(package.content).hexdigest()!=manifest['sha256']:raise RuntimeError('Package digest mismatch')
            report['windowsPackageSha256']=manifest['sha256']
    finally:
        if process is not None and process.returncode is None:
            process.terminate()
            try:await asyncio.wait_for(process.wait(),5)
            except TimeoutError:process.kill();await process.wait()
        async with db.transaction() as c:
            rows=await c.query('SELECT id FROM device_file_transfers WHERE owner_id=$1',[owner])
            for row in rows:
                key=str(row['id']);root=Path(os.getenv('HM_DEVICE_FILES_ROOT','/home/lion/.local/share/happynewmah/device-files'))
                # Match the file service UUID-only layout; no user-provided paths.
                for suffix in ('.data','.lock','.part'):
                    (root/(key+suffix)).unlink(missing_ok=True)
            await c.query('DELETE FROM device_file_transfers WHERE owner_id=$1',[owner])
            await c.query('DELETE FROM device_tasks WHERE owner_id=$1',[owner])
            await c.query('DELETE FROM device_pairings WHERE owner_id=$1',[owner])
            await c.query('DELETE FROM devices WHERE owner_id=$1',[owner])
            await c.query('DELETE FROM sessions WHERE user_id=$1',[owner])
            await c.query('DELETE FROM audit_events WHERE actor_id=$1',[owner])
            await c.query('DELETE FROM login_limits WHERE bucket=$1',[digest('user:'+username)])
            await c.query('DELETE FROM users WHERE id=$1',[owner])
        report['fixturesRemoved']=True
        await db.close()
    print(json.dumps(report))
if __name__=='__main__':asyncio.run(main())
