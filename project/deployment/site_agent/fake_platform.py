#!/usr/bin/env python3
"""Isolated test-only Unix HTTP peer. Never used by the production broker."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys
import time


async def serve(path,key):
    seen={}
    async def handle(reader,writer):
        status=200
        try:
            lines=(await reader.readuntil(b'\r\n\r\n')).decode().split('\r\n')
            method,target,version=lines[0].split(' ')
            headers={k.lower():v.strip() for line in lines[1:] if line for k,v in [line.split(':',1)]}
            size=int(headers['content-length'])
            if size>32768:raise ValueError()
            raw=await reader.readexactly(size)
            owner=target.removeprefix('/internal/site-agent/')
            if method!='POST' or not re.fullmatch(r'[a-f0-9-]{36}',owner):raise ValueError()
            stamp=headers['x-hm-timestamp'];signature=headers['x-hm-signature']
            expected=hmac.new(key,'\n'.join(('hnm-site-agent-v1',stamp,owner,hashlib.sha256(raw).hexdigest())).encode(),hashlib.sha256).hexdigest()
            if len(stamp)!=19 or not stamp.isdigit() or abs(time.time_ns()-int(stamp))>30_000_000_000 or not hmac.compare_digest(signature,expected) or signature in seen:
                raise ValueError()
            seen[signature]=time.monotonic()
            if len(seen)>1000:seen.clear()
            value=json.loads(raw);request=value['request']
            await asyncio.sleep(min(10,max(0,request['params'].get('waitSeconds',0))))
            result={'owner':owner,'instance':value['instance'],'containerId':value['containerId'],
                'action':request['action'],'params':request['params'],'signatureVerified':True,'platformUid':os.getuid()}
            if request['action']=='delete':
                status=403;result={'error':{'code':'PERMISSION_DENIED','message':'Isolated policy denied'}}
        except Exception:
            status=403;result={'error':{'code':'TEST_BRIDGE_AUTH_FAILED','message':'Rejected'}}
        try:
            raw=json.dumps(result,separators=(',',':')).encode()
            writer.write(f'HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n'.encode()+raw)
            await writer.drain()
        except OSError:pass
        finally:
            writer.close()
            try:await writer.wait_closed()
            except OSError:pass
    server=await asyncio.start_unix_server(handle,path=str(path),limit=32769)
    os.chmod(path,0o600)
    async with server:await server.serve_forever()


if __name__=='__main__':
    config=json.loads(sys.stdin.buffer.read(4096))
    asyncio.run(serve(Path(config['socket']),config['key'].encode()))
