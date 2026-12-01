"""Installed-package test. ONLY in a disposable offline Ubuntu desktop session.
The two device names must resolve only to loopback. The local TLS certificate
is trusted only by this test process. No live account or binding code is used.
"""
import asyncio
import datetime as dt
import hashlib
import os
from pathlib import Path
import runpy
import socket
import ssl
import tkinter as tk
from uuid import uuid4

from aiohttp import web


async def main():
    domains = [f'{line}.device.hnm.151051.xyz' for line in ('c', 'u')]
    for domain in domains:
        assert {r[4][0] for r in socket.getaddrinfo(domain, 23989)} == {'127.0.0.1'}
    assert Path(os.environ['HOME']).resolve().is_relative_to(Path('/tmp'))
    app = web.Application(); device, token = str(uuid4()), uuid4().hex * 2
    calls = []; transfers = {}; socket_queue = asyncio.Queue()

    async def probe(request):
        ws = web.WebSocketResponse(); await ws.prepare(request)
        assert (await ws.receive()).data == 'ping'; await ws.send_json({'type':'pong','scope':'transport-probe'})
        await ws.close(); return ws

    async def pair(request):
        body = await request.json(); assert body['platform'] == 'ubuntu' and body['code'] == 'AABBCCDDEEFF0011'
        calls.append('pair'); return web.json_response({'deviceId':device, 'token':token,'owner':{'displayName':'Ubuntu test'}})

    async def connect(request):
        assert request.headers['Authorization'] == 'Bearer ' + token
        ws = web.WebSocketResponse(); await ws.prepare(request); hello = await ws.receive_json()
        assert hello['type'] == 'hello' and hello['platform'] == 'ubuntu'
        assert not {'network','updater'}.intersection(hello)
        assert hello['control']['protocol']==1 and hello['control']['diskDiagnostics'] is True
        assert hello['control']['permissionsRevision']==0
        await ws.send_json({'type':'welcome','deviceId':device,'unknownTaskIds':[]})
        # First connection exercises explicitly unrestricted, attended operations;
        # a restart exercises the default no-delete boundary.
        revision = len(calls) + 1
        protected = getattr(connect, 'seen', False); connect.seen = True
        await ws.send_json({'type':'permissions','policy':{'noDeleteMove':protected, 'protect':False,
                            'directories':[], 'revision':revision}})
        async with asyncio.timeout(8):
            while True:
                ack = await ws.receive_json()
                if ack.get('type')=='heartbeat' and ack['control']['permissionsRevision']==revision: break
        incoming = asyncio.Queue(); await socket_queue.put((ws, incoming))
        async for message in ws:
            value = message.json(); await incoming.put(value)
            if value['type'] == 'heartbeat': await ws.send_json({'type':'heartbeat_ack'})
            elif value['type'] == 'task': await ws.send_json({'type':'task_ack','taskId':value['taskId'],'state':value['state']})
        return ws

    async def files(request):
        assert request.headers['Authorization'] == 'Bearer ' + token
        if request.path == '/files':
            data = await request.json(); transfers[data['id']] = dict(data, direction='from_device', offset=0, status='uploading'); item = transfers[data['id']]
        else:
            item = transfers[request.match_info['tail'].split('/')[0]]
            if request.path.endswith('/chunks'):
                body = await request.read(); assert hashlib.sha256(body).hexdigest() == item['sha256']; item['offset'] += len(body)
            if request.path.endswith('/complete'): item['status'] = 'complete'
            if request.path.endswith('/content'):
                assert request.headers['Range'] == 'bytes=0-4'; return web.Response(body=b'hello',status=206,headers={'Content-Range':'bytes 0-4/5'})
        return web.json_response({'transfer':item})

    async def revoke(request):
        assert request.headers['Authorization'] == 'Bearer ' + token
        calls.append('revoke'); return web.json_response({'ok':True})

    app.router.add_get('/transport/probe',probe); app.router.add_post('/device/pair',pair)
    app.router.add_get('/device/connect',connect); app.router.add_delete('/device/self',revoke)
    app.router.add_post('/files',files); app.router.add_route('*','/files/{tail:.*}',files)
    runner = web.AppRunner(app); await runner.setup(); tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(os.environ['SSL_CERT_FILE'], os.environ['TEST_KEY']); await web.TCPSite(runner, '127.0.0.1',23989,ssl_context=tls).start()
    Window = runpy.run_path('/usr/bin/happynewmah-device')['Window']
    root = tk.Tk(); window = Window(root)

    async def until(check):
        async with asyncio.timeout(12):
            while not check(): root.update(); await asyncio.sleep(.02)
            root.update()

    async def command(action,params,button=None):
        task = str(uuid4()); now = dt.datetime.now(dt.timezone.utc)
        await ws.send_json(dict(type='command', taskId=task, action=action, params=params, expiresAt=(now+dt.timedelta(minutes=5)).isoformat(), approvalExpiresAt=(now+dt.timedelta(seconds=50)).isoformat()))
        if button:
            await until(lambda: window.dialog is not None)
            choices = window.dialog[1].winfo_children()[-1].winfo_children(); next(b for b in choices if b['text']==button).invoke()
        async with asyncio.timeout(5):
            while True:
                event = await incoming.get()
                if event.get('taskId')==task and event['state'] in ('denied','failed','succeeded'): return event

    try:
        await until(lambda:window.ready); assert not window.bound and window.confirmed==0
        window.code.insert(0,'AABB-CCDD-EEFF-0011'); window.pair.invoke(); await until(lambda:window.bound and not window.busy)
        ws,incoming = await asyncio.wait_for(socket_queue.get(),8)
        assert (await command('system.info',{}))['state']=='denied'
        window.choose(1); await until(lambda: not incoming.empty()); info = await command('system.info',{})
        assert info['result']['os'].startswith('Ubuntu 24.04') and info['result']['architecture']=='amd64'
        assert (await command('disk.diagnose',{},'拒绝'))['state']=='denied'
        report=(await command('disk.diagnose',{},'仅允许本次'))['result']
        assert report['inventoryStatus']=='available' and isinstance(report['devices'],list)
        assert all(set(source) <= {'status','events','truncated'} for source in [report['kernel'],report['udisks2']])
        share=Path(info['result']['sharedDirectory']); file=share/'approved.txt'; params={'path':str(file),'content':'hello'}
        assert (await command('fs.write',params,'拒绝'))['state']=='denied' and not file.exists()
        assert (await command('fs.write',params,'仅允许本次'))['state']=='succeeded' and file.read_text()=='hello'
        assert (await command('fs.read',{'path':'/etc/hostname'}))['state']=='denied'
        assert (await command('desktop.screenshot',{},'仅允许本次'))['state']=='failed'
        assert (await command('fs.read',{'path':str(file)},'仅允许本次'))['result']['content']=='hello'
        uid = str(uuid4()); assert (await command('files.upload',{'path':str(file),'transferId':uid},'仅允许本次'))['state']=='succeeded'
        inbound = str(uuid4()); transfers[inbound]=dict(transfers[uid],id=inbound,direction='to_device'); copy=share/'download.txt'
        assert (await command('files.download',{'path':str(copy),'transferId':inbound},'仅允许本次'))['state']=='succeeded' and copy.read_bytes()==b'hello'
        encrypted=Path.home()/'.config/happynewmah-ubuntu/credentials.bin'; assert token.encode() not in encrypted.read_bytes()
        from tkinter import messagebox
        messagebox.askyesno=lambda *a,**kw:True  # only the test's own local dialogs
        for mode,remember,expected in [(1,False,1),(3,False,2),(3,True,3),(0,False,0)]:
            window.choose(mode); await until(lambda: not window.pending_mode and window.confirmed==mode)
            if remember:
                window.memory.invoke(); await until(lambda: not window.pending_mode and window.remember.get())
            window.close(); root=tk.Tk(); window=Window(root); await until(lambda:window.ready and window.bound and window.confirmed==expected)
            ws,incoming=await asyncio.wait_for(socket_queue.get(),12); assert calls==['pair']
            if expected==3:
                read = await command('fs.read',{'path':str(file)})
                # A disposable overlay/tmpfs home is deliberately not trusted by
                # the ext inode boundary. Only allow that exact fail-closed result.
                if read['state']=='denied': assert '无法核验本机目录或文件权限' in read['error']
                else: assert read['state']=='succeeded' and read['result']['content']=='hello'
                assert (await command('disk.diagnose',{}))['state']=='succeeded'
                assert (await command('desktop.screenshot',{}))['state']=='denied'
                assert (await command('fs.write',params))['state']=='denied' and file.read_text()=='hello'
            if expected==0: assert (await command('system.info',{}))['state']=='denied'
        window.unbind.invoke(); await until(lambda:not window.bound and not window.busy)
        assert calls==['pair','revoke'] and not encrypted.exists()
        print('PASS: installed Ubuntu desktop, local TLS/WSS pairing, restart/keyring, actual approvals, system info, shared file read/write and both transfer directions, unbind')
    finally:
        window.close(); await runner.cleanup()


if __name__=='__main__': asyncio.run(main())
