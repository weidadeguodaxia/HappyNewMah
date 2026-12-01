"""Real React form submissions against isolated deterministic HTTP responses.

Pass HM_TEST_FRONTEND_DIST pointing to a candidate build, or HM_TEST_FRONTEND_URL
pointing to the site. No platform database,
host runtime, credentials or production browser are accessed by this test.
"""
import asyncio
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import re
from pathlib import Path
import threading
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('scenario', ['connection', 'ubuntu', 'windows', 'macos'])
async def test_device_bind_download_switches_files_and_mobile_forms(scenario):
    from playwright.async_api import async_playwright, expect
    candidate = os.environ.get('HM_TEST_FRONTEND_DIST')
    dev_url = os.environ.get('HM_TEST_FRONTEND_URL')
    if not candidate and not dev_url: pytest.skip('HM_TEST_FRONTEND_DIST or HM_TEST_FRONTEND_URL required')
    stop_events = threading.Event()
    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            if self.path != '/api/events':
                return super().do_GET()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            try:
                while not stop_events.is_set():
                    self.wfile.write(b'event: platform\ndata: {"ok":true}\n\n')
                    self.wfile.flush()
                    stop_events.wait(1)
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=candidate))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = dev_url.rstrip('/') if dev_url else 'http://127.0.0.1:' + str(server.server_address[1])
    owner, device, transfer = str(uuid4()), str(uuid4()), str(uuid4())
    session = {'user': {'id':owner,'username':'device_test','displayName':'Device Test','role':'user','status':'active','groupId':str(uuid4())},
        'csrfToken':'isolated-device-csrf','runtimeEnabled':True,
        'policy': {'profileLimit':0,'permissions':{key:key=='startProfile' for key in ('startProfile','createProfile','editProfile','deleteProfile','invokeModel','bindChannels','shareMemory')}}}
    paired = scenario != 'connection'; submissions=[]; unexpected=[]; errors=[]
    device_name="Test Windows"; device_platform="windows"; auto_update=False; rename_attempts=0; unattended=False; mac_updater=False
    async def route_api(route):
        nonlocal paired, device_name, auto_update, rename_attempts
        request=route.request;path=request.url.split(base,1)[1].split('?',1)[0];method=request.method
        if path=='/api/events':
            if dev_url: return await route.fulfill(content_type='text/event-stream', body='event: platform\ndata: {"ok":true}\n\n')
            return await route.continue_()
        if path=='/api/session': return await route.fulfill(json=session)
        if path=='/api/operations': return await route.fulfill(json={'operations':[]})
        if path.endswith('/status') and path.startswith('/api/codex/'):
            return await route.fulfill(json={'codex':{'running':True,'initialized':True,'modelOptions':{'available':False,'choices':[],'selection':None}}})
        if path.endswith('/chat/projects'):return await route.fulfill(json={'projects':[],'hasMore':False})
        if path.endswith('/chat/sessions'):return await route.fulfill(json={'sessions':[],'activeRun':None,'hasMore':False})
        if re.fullmatch(r'/api/device-client/ubuntu-(amd64|arm64)/manifest',path): return await route.fulfill(json={'filename':'ubuntu.deb','version':'0.1.0'})
        if path=='/api/device-client/windows/manifest': return await route.fulfill(json={'filename':'HappyNewMah-Windows-amd64.exe','size':8000000,'sha256':'a'*64,'signed':False,'version':'0.2.1'})
        if path=='/api/device-client/macos/manifest': return await route.fulfill(json={'filename':'HappyNewMah-macOS-arm64.zip','size':3000000,'sha256':'b'*64,'signed':False,'notarized':False,'version':'0.5.0','minimumMacOS':'13.0'})
        if path=='/api/devices' and method=='GET': return await route.fulfill(json={'devices':[{'id':device,'name':device_name,'platform':device_platform,'clientVersion':'0.1.0','online':True,'enabled':True,'unattended':unattended,'supportsDiskDiagnostics':device_platform=='ubuntu','lastSeenAt':'2026-11-07T08:00:00Z','revokedAt':None,'supportsUpdate':device_platform=='windows' or mac_updater,'autoUpdate':auto_update}] if paired else [],'latestClientVersion':'0.2.1'})
        if path==f'/api/devices/{device}/tasks' and method=='GET':return await route.fulfill(json={'tasks':[]})
        if path==f'/api/devices/{device}/files' and method=='GET':return await route.fulfill(json={'transfers':[]})
        if method in ('POST','DELETE','PATCH'):
            assert request.headers.get('x-csrf-token')==session['csrfToken'];submissions.append((method,path,request.post_data_json if method in ('POST','PATCH') else None))
            if path==f'/api/devices/{device}' and method=='PATCH':
                rename_attempts+=1
                if rename_attempts==1:return await route.fulfill(status=400,json={'error':{'message':'名称暂时无法保存'}})
                device_name=request.post_data_json['name'];return await route.fulfill(json={'device':{'id':device,'name':device_name}})
            if path==f'/api/devices/{device}/update':return await route.fulfill(json={'sent':True,'version':'0.2.1','requestId':str(uuid4())})
            if path=='/api/devices/pairings':return await route.fulfill(json={'code':'AABBCCDDEEFF0011','expiresAt':'2026-11-07T08:10:00Z','endpoint':'https://c.device.hnm.151051.xyz:23989'})
            if path==f'/api/devices/{device}/tasks':return await route.fulfill(status=409,json={'error':{'message':'电脑允许操作开关已关闭'}})
            if path==f'/api/devices/{device}' and method=='DELETE':paired=False;return await route.fulfill(json={'device':{'id':device}})
        unexpected.append((method,path));return await route.fulfill(status=404,json={'error':{'message':'Unexpected test request'}})
    try:
        async with async_playwright() as playwright:
            browser=await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page=await browser.new_page(viewport={'width':1440,'height':900})
                page.on('pageerror',lambda error:errors.append(str(error)))
                await page.route('**/api/**',route_api)
                if dev_url and dev_url.startswith('http:'):
                    # Isolate Vite HMR on direct HTTP tests; its configured public WSS
                    # endpoint is unrelated to the form/API behavior under test.
                    await page.route_web_socket('**/__vite_hmr*', lambda socket: socket.send('{"type":"connected"}'))
                await page.goto(base)
                await page.get_by_role('button',name='我的电脑',exact=True).click()
                if scenario != 'connection':
                    await check_permission_tabs(page, session, device, scenario)
                    assert not errors and not unexpected, (errors, unexpected)
                    return
                await expect(page.get_by_role('link',name='下载 Windows 客户端')).to_be_visible()
                mac_download = page.get_by_role('link',name='下载 macOS 客户端（M1 及以上）',exact=True)
                await expect(mac_download).to_be_visible()
                await expect(mac_download).to_have_attribute('href','/api/device-client/macos')
                for arch in ('amd64','arm64'):
                    await expect(page.get_by_role('link',name=f'下载 Ubuntu 24.04（{arch}）')).to_have_attribute('href',f'/api/device-client/ubuntu-{arch}')
                diagnostic = page.get_by_role('link',name='macOS 0.8.9 局域网诊断版')
                await expect(diagnostic).to_have_count(0)
                await page.get_by_role('button',name='绑定电脑',exact=True).first.click()
                await expect(page.get_by_label('一次性绑定码')).to_have_value('AABBCCDDEEFF0011')
                await page.get_by_role('button',name='完成',exact=True).click()
                paired=True
                await page.get_by_role("button",name="刷新数据",exact=True).click()
                await expect(page.get_by_role('button',name='Test Windows windows · 0.1.0',exact=True)).to_be_visible()
                unattended=True
                await page.get_by_role('button',name='刷新数据',exact=True).click()
                await expect(page.get_by_role('cell',name=re.compile('^无人值守'))).to_be_visible()
                await page.set_viewport_size({'width':390,'height':844})
                await expect(page.get_by_role('cell',name=re.compile('^无人值守'))).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                await page.set_viewport_size({'width':1440,'height':900})
                unattended=False
                await page.get_by_role('button',name='刷新数据',exact=True).click()
                await expect(page.get_by_role('cell',name=re.compile('^标准控制'))).to_be_visible()
                await page.get_by_role('button',name='检查连接',exact=True).click()
                await expect(page.get_by_text('电脑允许操作开关已关闭')).to_be_visible()
                assert submissions[-1][2]['action']=='system.info'
                await expect(page.get_by_role('button',name='更新客户端',exact=True)).to_be_disabled()
                await page.get_by_role('button',name='修改电脑名称 Test Windows',exact=True).click()
                await page.get_by_label('电脑名称',exact=True).fill(' ')
                await expect(page.get_by_role('button',name='保存名称',exact=True)).to_be_disabled()
                await page.get_by_label('电脑名称',exact=True).fill('我的办公电脑')
                await page.get_by_role('button',name='保存名称',exact=True).click()
                await expect(page.get_by_role('dialog').get_by_role('alert')).to_have_text('名称暂时无法保存')
                await page.get_by_role('button',name='保存名称',exact=True).click()
                await expect(page.get_by_role('button',name='我的办公电脑 windows · 0.1.0',exact=True)).to_be_visible()
                auto_update=True
                await page.get_by_role('button',name='刷新数据',exact=True).click()
                await expect(page.get_by_role('button',name='更新客户端',exact=True)).to_be_enabled()
                await page.get_by_role('button',name='更新客户端',exact=True).click()
                await expect(page.get_by_text('已下发更新至 0.2.1 的指令。客户端会短暂重启，请以重新连接后的版本号确认完成。')).to_be_visible()
                assert submissions[-1][1].endswith('/update') and submissions[-1][2]=={}
                await page.set_viewport_size({'width':390,'height':844})
                await expect(mac_download).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                await page.get_by_role('button',name='解除绑定 我的办公电脑',exact=True).click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                await page.get_by_role('dialog').get_by_role('button',name='取消',exact=True).click()
                assert not any(method=='DELETE' for method,_,_ in submissions)
                await page.get_by_role('button',name='解除绑定 我的办公电脑',exact=True).click()
                await page.get_by_role('dialog').get_by_role('button',name='解除绑定',exact=True).click()
                await expect(page.get_by_role('button',name='我的办公电脑 windows · 0.1.0',exact=True)).not_to_be_visible()
                paired=True; device_name='M1 Mac'; device_platform='macos'; auto_update=False
                await page.set_viewport_size({'width':1440,'height':900})
                await page.reload()
                await page.get_by_role('button',name='我的电脑',exact=True).click()
                await expect(page.get_by_role('button',name='M1 Mac macos · 0.1.0',exact=True)).to_be_visible()
                await expect(page.get_by_text('旧版请先下载新版并运行一次，之后即可在线更新。')).to_be_visible()
                await expect(page.get_by_role('link',name='下载 macOS 客户端',exact=True)).to_have_attribute('href','/api/device-client/macos')
                assert await page.get_by_role('button',name='更新客户端',exact=True).count()==0
                mac_updater=True; auto_update=True
                await page.get_by_role('button',name='刷新数据',exact=True).click()
                await expect(page.get_by_role('button',name='更新客户端',exact=True)).to_be_enabled()
                await page.get_by_role('button',name='更新客户端',exact=True).click()
                await expect(page.get_by_text('已下发更新至 0.2.1 的指令。客户端会短暂重启，请以重新连接后的版本号确认完成。')).to_be_visible()
                assert submissions[-1][1].endswith('/update')

                await page.set_viewport_size({'width':390,'height':844})
                assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                await page.set_viewport_size({'width':1440,'height':900})
                device_name = 'Ubuntu PC'; device_platform = 'ubuntu'; mac_updater = False; auto_update = False
                await page.get_by_role('button',name='刷新数据',exact=True).click()
                await expect(page.get_by_text('网络代理：不支持')).to_be_visible()
                await expect(page.get_by_text('请从上方下载对应架构的 .deb 手动更新。', exact=False)).to_be_visible()
                await page.set_viewport_size({'width':390,'height':844})
                await expect(page.get_by_role('link',name='下载 Ubuntu 24.04（arm64）')).to_be_visible()
                await page.get_by_role('button',name='只读磁盘诊断').click()
                assert submissions[-1][2]['action']=='disk.diagnose' and submissions[-1][2]['params']=={}
                assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                assert not errors and not unexpected, (errors,unexpected)
            finally:await browser.close()
    finally:
        stop_events.set()
        await asyncio.to_thread(server.shutdown)
        server.server_close()


async def check_permission_tabs(page, session, device, scenario):
    from playwright.async_api import expect

    name, version, root, folder_path = {
        'windows': ('测试 Windows', '0.10.0', 'D:\\', r'D:\测试档案'),
        'macos': ('测试 Mac', '0.8.12', '/Volumes/Data', '/Volumes/Data/测试档案'),
        'ubuntu': ('测试 Ubuntu', '0.5.0', '/mnt', '/mnt/测试档案'),
    }[scenario]
    old = str(uuid4())
    policies = {key: dict(noDeleteMove=True, protect=False, directories=[], revision=1) for key in (device, old)}
    applied = True
    old_online = True
    pending_error = None
    paths, writes, polls = [], [], {}

    async def mock(route):
        nonlocal applied, pending_error
        req = route.request
        path = req.url.split('/api/devices', 1)[1]
        if not path:
            def item(identity):
                supported = identity == device
                return dict(id=identity, name=name if supported else '旧 Windows',
                            platform=scenario if supported else 'windows', clientVersion=version if supported else '0.9.5',
                            online=supported or old_online, enabled=True, revokedAt=None, lastSeenAt=None,
                            supportsPermissions=supported, permissionsApplied=supported and applied,
                            permissionsRevision=policies[identity]['revision'] if supported and applied else 0)
            return await route.fulfill(json={'devices': [item(device), item(old)]})
        if path in (f'/{old}/tasks', f'/{old}/files'):
            return await route.fulfill(json={'tasks': [], 'transfers': []})
        if path.endswith('/permissions'):
            identity = path.split('/')[1]
            if req.method == 'PUT':
                payload = req.post_data_json
                writes.append((identity, payload))
                assert req.headers.get('x-csrf-token') == session['csrfToken']
                if pending_error:
                    code, pending_error = pending_error, None
                    if code == 'DEVICE_PERMISSION_CONFLICT':
                        policies[identity]['revision'] += 1
                    return await route.fulfill(status=409, json={'error': {'code': code, 'message': '测试冲突'}})
                assert payload['revision'] == policies[identity]['revision']
                policies[identity] = {**payload, 'revision': payload['revision'] + 1}
                if identity == device:
                    applied = False
            return await route.fulfill(json={'policy': policies[identity], 'supported': identity == device,
                                             'applied': identity == device and applied})
        if path == f'/{device}/permission-directories':
            assert req.method == 'POST' and req.headers['x-csrf-token'] == session['csrfToken']
            assert set(req.post_data_json) == {'path'}
            paths.append(req.post_data_json['path'])
            task = str(uuid4())
            polls[task] = [paths[-1], 0]
            return await route.fulfill(json={'task': {'id': task}})
        if path.startswith(f'/{device}/tasks/'):
            directory, count = polls[path.split('/')[-1]]
            polls[path.split('/')[-1]][1] += 1
            if not count and not directory:
                return await route.fulfill(json={'task': {'state': 'running'}})
            if directory == folder_path:
                return await route.fulfill(json={'task': {'state': 'denied', 'error': '设备拒绝列出子目录'}})
            entries = {'': [('数据盘', root)], root: [('测试档案', folder_path)]}
            return await route.fulfill(json={'task': {'state': 'succeeded', 'result': {
                'directories': [dict(name=n, path=p) for n, p in entries[directory]], 'truncated': directory == root}}})
        return await route.fallback()

    await page.route('**/api/devices**', mock)
    await page.set_viewport_size({'width': 1440, 'height': 900})
    await page.get_by_role('button', name='刷新数据', exact=True).click()
    await expect(page.get_by_role('button', name=f'{name} {scenario} · {version}')).to_be_visible()
    connect, permissions, history = [page.get_by_role('tab', name=name) for name in ('连接电脑', '权限控制', '操作记录')]
    await expect(page.get_by_role('tablist', name='我的电脑').get_by_role('tab')).to_have_count(3)
    await expect(page.get_by_text('下载版本：amd64 0.1.0、arm64 0.1.0', exact=False)).to_be_visible()
    await connect.focus()
    await connect.press('ArrowLeft')
    await expect(history).to_be_focused()
    await expect(page.get_by_role('tabpanel', name='操作记录')).to_be_visible()
    await history.press('ArrowRight')
    await expect(connect).to_be_focused()
    await connect.press('ArrowRight')
    await expect(permissions).to_be_focused()
    await expect(permissions).to_have_attribute('aria-selected', 'true')
    assert await permissions.evaluate("""el => {
        const tab = getComputedStyle(el), probe = document.createElement('span');
        probe.style.color = 'var(--primary)'; probe.style.backgroundColor = 'var(--primary-soft)';
        el.append(probe);
        const matches = tab.color === getComputedStyle(probe).color && tab.backgroundColor === getComputedStyle(probe).backgroundColor;
        probe.remove(); return matches;
    }""")
    await expect(page.get_by_role('tabpanel', name='权限控制')).to_be_visible()
    await expect(page.get_by_text('当前规则：客户端已生效')).to_be_visible()
    await expect(page.get_by_role('checkbox', name='禁止删除或移动非临时文件', exact=False)).to_be_checked()
    protect = page.get_by_role('checkbox', name='保护重点目录')
    save = page.get_by_role('button', name='保存规则')
    browse = page.get_by_role('button', name='浏览设备目录')
    await protect.check()
    await browse.click()
    await page.get_by_role('button', name=f'打开 {root}', exact=True).click()
    folder = page.get_by_role('button', name=f'打开 {folder_path}', exact=True)
    await expect(folder).to_be_visible()
    await expect(page.get_by_text('目录较多，仅显示设备返回的部分结果。')).to_be_visible()
    await page.set_viewport_size({'width': 390, 'height': 844})
    await page.get_by_role('button', name='添加此目录').click()
    rule = page.get_by_role('combobox', name=f'{folder_path} 的访问权限')
    await expect(rule).to_have_value('readonly')
    await rule.select_option('none')
    await folder.click()
    await expect(page.get_by_text('无法浏览目录：设备拒绝列出子目录')).to_be_visible()
    await page.get_by_role('button', name='返回上一级').click()
    await expect(folder).to_be_visible()
    assert paths == ['', root, folder_path, root]
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    pending_error = 'DEVICE_BUSY'
    await save.click()
    await expect(page.get_by_text('电脑还有在途操作。', exact=False)).to_be_visible()
    await expect(save).to_be_enabled()
    await permissions.press('End')
    await expect(history).to_be_focused()
    await expect(page.get_by_role('heading', name=f'{name} · 操作记录')).to_be_visible()
    await expect(page.get_by_role('heading', name='文件', exact=True)).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    await history.press('ArrowLeft')
    await expect(rule).to_have_value('none')
    await save.click()
    await expect(page.get_by_text('当前规则：等待客户端同步')).to_be_visible()
    await expect(browse).to_be_disabled()
    assert writes[-1] == (device, {'noDeleteMove': True, 'protect': True, 'directories': [
        {'path': folder_path, 'access': 'none'}], 'revision': 1})
    applied = True
    await page.evaluate("window.dispatchEvent(new CustomEvent('hm-resource-change', {detail:[{topic:'devices', owner:null}]}))")
    await expect(browse).to_be_enabled()
    pending_error = 'DEVICE_PERMISSION_CONFLICT'
    await rule.select_option('readonly')
    await save.click()
    await expect(page.get_by_text('规则已在其他位置变更', exact=False)).to_be_visible()
    await expect(save).to_be_disabled()
    await page.get_by_role('button', name='放弃更改并重新读取').click()
    await expect(rule).to_have_value('none')
    selector = page.get_by_role('combobox', name='当前电脑')
    await selector.select_option(old)
    await expect(page.get_by_text('当前规则：客户端不支持')).to_be_visible()
    await expect(protect).not_to_be_checked()
    await protect.check()
    await expect(browse).to_be_disabled()
    await page.get_by_text('手动输入绝对路径').click()
    await page.get_by_role('textbox', name='设备绝对路径').fill(r'D:\重要资料')
    await page.get_by_role('button', name='添加路径').click()
    await save.click()
    await expect(page.get_by_text('规则已保存。', exact=True)).to_be_visible()
    await expect(page.get_by_text('当前规则：客户端不支持')).to_be_visible()
    assert writes[-1] == (old, dict(noDeleteMove=True, protect=True, directories=[dict(path=r'D:\重要资料', access='readonly')], revision=1))
    old_online = False
    await page.evaluate("window.dispatchEvent(new CustomEvent('hm-resource-change', {detail:[{topic:'devices', owner:null}]}))")
    await expect(page.get_by_text('电脑离线，无法浏览实际目录。')).to_be_visible()
    await permissions.press('Home')
    await expect(connect).to_be_focused()
    await expect(page.get_by_role('link', name='下载 Ubuntu 24.04（amd64）')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
