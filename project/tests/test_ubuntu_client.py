"""Ubuntu download and pairing contracts, using an isolated test schema."""
import hashlib
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from backend import db
from backend.app import create_app
from test_devices import ORIGIN, login


@pytest.mark.parametrize('arch', ['amd64', 'arm64'])
async def test_package(app_client, arch):
    _, client, _, _ = app_client
    url = '/api/device-client/ubuntu-' + arch
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url + '/manifest')).status_code == 401
    await login(app_client)
    manifest = (await client.get(url + '/manifest')).json()
    package = await client.get(url)
    assert package.status_code == 200 and package.content.startswith(b'!<arch>\n')
    assert package.headers['content-type'] == 'application/vnd.debian.binary-package'
    assert manifest['platform'] == 'ubuntu-' + arch
    assert manifest['size'] == len(package.content)
    assert hashlib.sha256(package.content).hexdigest() == manifest['sha256']
    assert manifest['filename'] in package.headers['content-disposition']


@pytest.mark.parametrize('desktop', [False, True])
async def test_ubuntu_session(app_client, desktop):
    app, client, actor, headers = await login(app_client)
    code = (await client.post('/api/devices/pairings', headers=headers, json={})).json()['code']
    body = dict(code=code, name='Test Ubuntu', platform='ubuntu', clientVersion='0.1.0')
    paired = (await client.post('/device/pair', json=body)).json()
    assert (await client.post('/device/pair', json=body)).status_code == 401
    auth = {'Authorization': 'Bearer ' + paired['token']}
    url = '/api/devices/' + paired['deviceId']
    with TestClient(create_app(db.Database(schema=app.state.db.schema), runtime_enabled=True, run_worker=False), base_url=ORIGIN) as web:
        # Independent app loop and DB pool, same isolated schema and login cookie.
        web.cookies.update(client.cookies)
        with web.websocket_connect('/device/connect', headers=auth) as ws:
            ctrl = {'control': dict(protocol=1, fullControl=False, unattended=False, approvalSeconds=60)} if desktop else {}
            ws.send_json(dict(**ctrl, type='hello', protocol=1, platform='ubuntu', name='Test Ubuntu', clientVersion='0.1.0', enabled=False, running=[]))
            assert ws.receive_json()['type'] == 'welcome'
            task = dict(action='system.info', params={}, requestId=str(uuid4()))
            assert web.post(url+'/tasks', headers=headers, json=task).json()['error']['code'] == 'DEVICE_DISABLED'
            ws.send_json(dict(type='heartbeat', running=[], enabled=True)); assert ws.receive_json()['type'] == 'heartbeat_ack'
            assert web.post(url+'/tasks', headers=headers, json=dict(task, action='shell.exec', params={'command':'pwd'})).json()['error']['code'] == 'DEVICE_ACTION_UNSUPPORTED'
            assert web.post(url+'/tasks', headers=headers, json=dict(task, action='browser.snapshot')).json()['error']['code']=='DEVICE_ACTION_UNSUPPORTED'
            assert web.post(url+'/tasks', headers=headers, json=dict(task, action='disk.diagnose')).json()['error']['code']=='DEVICE_ACTION_UNSUPPORTED'
            if desktop:
                task['action']='desktop.screenshot'
                assert web.post(url+'/tasks', headers=headers, json=task).json()['error']['code']=='DESKTOP_NOT_AUTHORIZED'
                ctrl['control']['desktopAuthorized']=True
                ws.send_json(dict(type='heartbeat', running=[], enabled=True, **ctrl)); assert ws.receive_json()['type']=='heartbeat_ack'
            else: assert web.post(url+'/tasks', headers=headers, json=dict(task, action='desktop.screenshot')).json()['error']['code'] == 'DEVICE_ACTION_UNSUPPORTED'
            assert web.post(url+'/tasks', headers=headers, json=task).status_code == 200
            command = ws.receive_json(); assert command['action'] == task['action']
            ws.send_json(dict(type='task', taskId=command['taskId'], state='succeeded', result={'platform':'ubuntu'}))
            assert ws.receive_json()['type'] == 'task_ack'
            assert web.get(url+'/tasks',headers=headers).json()['tasks'][0]['state'] == 'succeeded'
            assert web.get('/device/releases/'+'0'*64+'.exe', headers=auth).status_code == 404
            assert web.delete('/device/self',headers=auth).status_code == 200
    assert (await client.delete('/device/self',headers=auth)).status_code == 401


async def test_tab_grant_is_independent_and_revocable(app_client):
    app, client, _, headers = await login(app_client)
    code = (await client.post('/api/devices/pairings', headers=headers, json={})).json()['code']
    paired = (await client.post('/device/pair', json=dict(code=code, name='Ubuntu', platform='ubuntu', clientVersion='0.3.0'))).json()
    url = '/api/devices/' + paired['deviceId'] + '/tasks'
    with TestClient(create_app(db.Database(schema=app.state.db.schema), runtime_enabled=True, run_worker=False), base_url=ORIGIN) as web:
        web.cookies.update(client.cookies)
        with web.websocket_connect('/device/connect', headers={'Authorization':'Bearer '+paired['token']}) as ws:
            control = dict(protocol=1, fullControl=False, unattended=False, approvalSeconds=60, desktopAuthorized=False, browserAuthorized=False)
            ws.send_json(dict(type='hello', protocol=1, platform='ubuntu', name='Ubuntu', clientVersion='0.3.0', enabled=True, running=[], control=control))
            assert ws.receive_json()['type'] == 'welcome'
            def task(action):
                return web.post(url, headers=headers, json=dict(requestId=str(uuid4()), action=action, params={}))
            for granted in (False, True, False):
                ws.send_json(dict(type='heartbeat', running=[], enabled=True, control={**control, 'browserAuthorized':granted}))
                assert ws.receive_json()['type'] == 'heartbeat_ack'
                assert task('desktop.screenshot').json()['error']['code'] == 'DESKTOP_NOT_AUTHORIZED'
                response = task('browser.snapshot')
                if not granted:
                    assert response.json()['error']['code'] == 'BROWSER_NOT_AUTHORIZED'
                    continue
                assert response.status_code == 200
                cmd = ws.receive_json(); assert cmd['action'] == 'browser.snapshot'
                ws.send_json(dict(type='task',taskId=cmd['taskId'],state='succeeded',result={'text':'fixture'}))
                assert ws.receive_json()['type'] == 'task_ack'


async def test_disk_diagnostics_capability(app_client):
    app, client, _, headers = await login(app_client)
    code = (await client.post('/api/devices/pairings', headers=headers,json={})).json()['code']
    paired = (await client.post('/device/pair', json=dict(code=code, name='Disk test',platform='ubuntu',clientVersion='0.4.0'))).json()
    url = '/api/devices/' + paired['deviceId'] + '/tasks'
    with TestClient(create_app(db.Database(schema=app.state.db.schema),runtime_enabled=True,run_worker=False),base_url=ORIGIN) as web:
        web.cookies.update(client.cookies)
        with web.websocket_connect('/device/connect',headers={'Authorization':'Bearer '+paired['token']}) as ws:
            ctrl=dict(protocol=1, fullControl=False, unattended=False, approvalSeconds=60, diskDiagnostics=True)
            ws.send_json(dict(type='hello',protocol=1,name='Disk test',platform='ubuntu',clientVersion='0.4.0',enabled=False,running=[],control=ctrl))
            assert ws.receive_json()['type']=='welcome'
            assert web.get('/api/devices').json()['devices'][0]['supportsDiskDiagnostics'] is True
            def submit(params): return web.post(url,headers=headers,json=dict(requestId=str(uuid4()),action='disk.diagnose',params=params))
            assert submit({}).json()['error']['code']=='DEVICE_DISABLED'
            ws.send_json(dict(type='heartbeat',enabled=True,running=[],control=ctrl));assert ws.receive_json()['type']=='heartbeat_ack'
            assert submit({'command':'mount'}).status_code==400
            assert submit({}).status_code==200
            cmd=ws.receive_json();assert cmd['action']=='disk.diagnose' and cmd['params']=={}
            for state in ('awaiting_approval','denied'):
                ws.send_json(dict(type='task',taskId=cmd['taskId'],state=state));assert ws.receive_json()['type']=='task_ack'
            assert web.get(url).json()['tasks'][0]['state']=='denied'
