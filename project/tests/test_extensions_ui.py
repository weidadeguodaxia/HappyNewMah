"""Real React extension management at desktop and phone widths, isolated API."""
from functools import partial
import asyncio
import base64
import io
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


async def test_extensions_preview_failures_toggle_and_mobile_forms(tmp_path):
    from playwright.async_api import async_playwright, expect
    candidate = os.environ.get('HM_TEST_FRONTEND_DIST')
    frontend_url = os.environ.get('HM_TEST_FRONTEND_URL')
    if not candidate and not frontend_url: pytest.skip('HM_TEST_FRONTEND_DIST or HM_TEST_FRONTEND_URL required')
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *args): pass
    server = None
    if not frontend_url:
        server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Quiet, directory=candidate))
        threading.Thread(target=server.serve_forever, daemon=True).start()
    base = frontend_url or 'http://127.0.0.1:' + str(server.server_address[1])
    owner, group = str(uuid4()), str(uuid4())
    session = {'user': {'id': owner, 'username': 'extension_test', 'displayName': 'Extension Test', 'role': 'user', 'status': 'active', 'groupId': group},
        'csrfToken': 'isolated-extension-csrf', 'runtimeEnabled': True,
        'policy': {'profileLimit': 0, 'permissions': {k: k in ('startProfile', 'invokeModel', 'editProfile') for k in ('startProfile', 'createProfile', 'editProfile', 'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory')}}}
    item = {'id': 'a' * 20, 'name': 'example-skill', 'description': 'A reusable frontend workflow.', 'repository': 'test/repo',
            'sourcePath': 'skills/example', 'commit': 'a' * 40, 'enabled': True, 'recognized': True, 'state': 'ready', 'dependencies': []}
    installed = []; version = 0; fail_toggle = True; requests = []; unexpected = []; errors = []
    personal_content = ''; personal_version = 0; personal_conflict = True; personal_editable = True
    global_content = 'GLOBAL_TEST_ONLY 管理员规则'; global_version = 0; global_conflict = True; global_requests = []
    prefix = f'/api/codex/{owner}/extensions'
    dependency_repair = None; repair_post_error = False; repair_get_error = False; repair_omit = False
    repair_get_count = 0; repair_can_manage = True; repair_reply_state = 'queued'; repair_invalid = False
    repair_gate = asyncio.Event(); repair_gate.set()
    def state():
        return {'revision': str(version) * 64, 'installed': installed, 'provided': [{'name': 'site-publishing', 'description': 'Platform provided workflow'}],
            'discoveryChecked': True, 'defaultsInitialized': False, 'canManage': repair_can_manage,
            'catalog': [{'repository': 'test/repo', 'title': 'Test kit', 'skills': ['example-skill'], 'description': 'Default test kit'}],
            'maxUploadBytes': 67108864, 'uploadChunkBytes': 24576,
            **({'dependencyRepair': dependency_repair} if not repair_omit and dependency_repair is not None else {})}
    async def route_api(route):
        nonlocal installed, version, fail_toggle
        nonlocal personal_content, personal_version, personal_conflict
        nonlocal global_content, global_version, global_conflict
        nonlocal dependency_repair, repair_get_count
        request = route.request; path = request.url.split(base, 1)[1].split('?', 1)[0]; method = request.method
        if path == '/api/health': return await route.fulfill(json={'ok': True})
        if path == '/api/events': return await route.fulfill(status=200, content_type='text/event-stream', body=': connected\n\n')
        if path == '/api/session': return await route.fulfill(json=session)
        if path == '/api/admin/users': return await route.fulfill(json={'users': [session['user']]})
        if path == '/api/admin/groups': return await route.fulfill(json={'groups': [{'id': group, 'name': 'Test group', 'permissions': session['policy']['permissions']}]})
        if path == '/api/admin/codex-protocol/summary': return await route.fulfill(json={'pendingCount': 0, 'collectionDegradedCount': 0})
        if path == '/api/admin/global-agents':
            global_requests.append(method)
            assert session['user']['role'] == 'admin'
            if method == 'PUT':
                assert request.headers.get('x-csrf-token') == session['csrfToken']
                if global_conflict:
                    global_conflict = False
                    return await route.fulfill(status=409, json={'error': {'code': 'GLOBAL_GUIDANCE_CONFLICT', 'message': '全局指引已被修改；当前草稿仍保留'}})
                body = request.post_data_json
                assert body['expectedRevision'] == str(global_version) * 64
                global_content = body['content']; global_version += 1
            return await route.fulfill(json={'guidance': {'content': global_content, 'revision': str(global_version) * 64}, 'maxBytes': 32768})
        if path == '/api/operations': return await route.fulfill(json={'operations': []})
        if path == f'/api/codex/{owner}/status': return await route.fulfill(json={'codex': {'initialized': True, 'running': True, 'version': '0.166.0', 'modelOptions': {'available': False, 'choices': [], 'selection': None}}})
        if path == f'/api/codex/{owner}/personalization':
            if method == 'PUT':
                assert request.headers.get('x-csrf-token') == session['csrfToken']
                if personal_conflict:
                    personal_conflict = False
                    return await route.fulfill(status=409, json={'error': {'code': 'PERSONALIZATION_CONFLICT', 'message': '个性化设置已被修改，请重新读取后再保存；当前草稿仍保留'}})
                body = request.post_data_json
                assert body['expectedRevision'] == str(personal_version) * 64
                personal_content = body['content']; personal_version += 1
            return await route.fulfill(json={'personalization': {'content': personal_content, 'revision': str(personal_version) * 64,
                'source': 'personal' if personal_version else 'missing', 'overridePresent': not personal_editable}, 'canEdit': personal_editable, 'maxBytes': 8192})
        if path.endswith('/chat/projects'): return await route.fulfill(json={'projects': [], 'hasMore': False})
        if path.endswith('/chat/sessions'): return await route.fulfill(json={'sessions': [], 'activeRun': None, 'hasMore': False})
        if path == f'/api/network/{owner}/status': return await route.fulfill(json={'network': {'ownerId': owner, 'active': True, 'platformNetwork': False, 'installExtensions': True, 'route': 'auto', 'deviceId': None, 'effectiveRoute': None, 'devices': [], 'revision': 0, 'proxyUrl': 'http://127.0.0.1:18890', 'protocols': ['http', 'https'], 'ports': [80, 443]}})
        if path == prefix and method == 'GET':
            repair_get_count += 1
            if repair_get_error:
                return await route.fulfill(status=503, json={'error': {'message': '修复进度读取失败，请重试'}})
            return await route.fulfill(json=state())
        if path == prefix + '/' + item['id'] + '/readme': return await route.fulfill(json={'name': item['name'], 'content': '---\nname: example-skill\n---\n<script>malicious()</script>'})
        if path.startswith(prefix) and method in ('POST', 'PATCH', 'DELETE'):
            assert request.headers.get('x-csrf-token') == session['csrfToken']
            body = request.post_data_json; requests.append((method, path, body))
            if path.endswith('/resolve-dependencies'):
                assert method == 'POST' and body == {}
                await repair_gate.wait()
                if repair_post_error:
                    return await route.fulfill(status=503, json={'error': {'message': '修复任务启动失败'}})
                if repair_invalid: return await route.fulfill(json={})
                dependency_repair = {'state': repair_reply_state, 'message': '修复任务已提交' if repair_reply_state == 'queued' else '修复执行已结束',
                    'steps': [{'name': '检查依赖', 'state': repair_reply_state, 'message': '等待处理' if repair_reply_state == 'queued' else '请核对检查结果'}]}
                return await route.fulfill(json={'dependencyRepair': dependency_repair})
            if path.endswith('/preview'): return await route.fulfill(json={'repository': 'test/repo', 'commit': 'a' * 40, 'archiveSha256': 'f' * 64, 'pluginBundle': True, 'skills': [{'name': item['name'], 'description': item['description'], 'path': item['sourcePath']}]})
            if path.endswith('/upload'):
                return await route.fulfill(json={'uploadId':body['uploadId'],'offset':body['offset']+len(base64.b64decode(body['data']))})
            if path.endswith('/upload-preview'):
                return await route.fulfill(json={'repository':'upload/'+body['uploadId'],'commit':'a'*40,'archiveSha256':'f'*64,'uploadId':body['uploadId'],'pluginBundle':False,'skills':[{'name':item['name'],'description':item['description'],'path':item['sourcePath']}]})
            if path.endswith(('/install','/upload-install')):
                installed = [dict(item)]; version += 1
                return await route.fulfill(json=state())
            if method == 'PATCH':
                if fail_toggle:
                    fail_toggle = False
                    return await route.fulfill(status=409, json={'error': {'code': 'EXTENSIONS_CONFLICT', 'message': '扩展列表已变化，请刷新后重试'}})
                installed[0]['enabled'] = body['enabled']; installed[0]['state'] = 'disabled' if not body['enabled'] else 'ready'; version += 1
                return await route.fulfill(json=state())
            if method == 'DELETE': installed = []; version += 1; return await route.fulfill(json=state())
        unexpected.append((method, path)); return await route.fulfill(status=404, json={'error': {'message': 'Unexpected test request'}})
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 900})
                await page.add_init_script("Object.defineProperty(crypto, 'randomUUID', {value: undefined});")
                page.on('pageerror', lambda error: errors.append(str(error)))
                if frontend_url:
                    await page.route_web_socket('**/__vite_hmr*', lambda socket: socket.send('{"type":"connected"}'))
                await page.route('**/api/**', route_api)
                await page.goto(base)
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                panels = page.locator('.codex-environment-sections > .panel')
                await expect(panels).to_have_count(4)
                assert await panels.evaluate_all("els => els.every(e => getComputedStyle(e).paddingLeft === '28px' && getComputedStyle(e).paddingRight === '28px')")
                personal = page.get_by_role('region', name='个性化设置', exact=True)
                editor = personal.get_by_role('textbox', name='个人补充指引（AGENTS.md）', exact=True)
                await expect(editor).to_have_value('')
                await expect(personal.get_by_role('button', name='保存个性化设置')).to_be_disabled()
                await editor.fill('请用中文回答。')
                await personal.get_by_role('button', name='保存个性化设置').click()
                await expect(personal.get_by_role('alert')).to_contain_text('当前草稿仍保留')
                await expect(editor).to_have_value('请用中文回答。')
                await personal.get_by_role('button', name='重新读取', exact=True).click()
                await personal.get_by_role('button', name='保留草稿').click()
                await expect(editor).to_have_value('请用中文回答。')
                await personal.get_by_role('button', name='保存个性化设置').click()
                await expect(personal.get_by_role('status')).to_contain_text('个性化设置已保存')
                await personal.get_by_role('button', name='重新读取', exact=True).click()
                await expect(editor).to_have_value('请用中文回答。')
                await editor.focus()
                assert await editor.evaluate("e => getComputedStyle(e).borderColor === getComputedStyle(document.documentElement).getPropertyValue('--focus-border').trim() || getComputedStyle(e).outlineWidth === '3px'")
                await personal.screenshot(path=str(tmp_path / 'personalization-desktop.png'))
                await page.set_viewport_size({'width': 390, 'height': 844})
                await personal.screenshot(path=str(tmp_path / 'personalization-phone.png'))
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await editor.fill('x' * 8192)
                await expect(personal.get_by_role('button', name='保存个性化设置')).to_be_enabled()
                await editor.fill('中' * 2731)
                await expect(personal.get_by_role('button', name='保存个性化设置')).to_be_disabled()
                await expect(personal.get_by_role('alert')).to_contain_text('已超出限制')
                await personal.get_by_role('button', name='重新读取', exact=True).click()
                await personal.get_by_role('button', name='丢弃草稿并重新读取').click()
                await expect(editor).to_have_value('请用中文回答。')
                personal_editable = False
                await personal.get_by_role('button', name='重新读取', exact=True).click()
                await expect(editor).to_have_attribute('readonly', '')
                await expect(personal.get_by_role('alert')).to_contain_text('AGENTS.override.md')
                await expect(personal.get_by_role('button', name='保存个性化设置')).to_have_count(0)
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.get_by_text('运行目录与配置说明', exact=True).click()
                await expect(page.get_by_text('/runtime/workspaces', exact=True)).to_be_visible()
                await page.get_by_text('运行目录与配置说明', exact=True).click()
                panel = page.get_by_role('region', name='插件与 Skills', exact=True)
                await expect(panel.get_by_text('还没有个人安装的 Skill')).to_be_visible()
                await panel.get_by_role('tab', name='添加能力', exact=True).click()
                await panel.get_by_label('仓库地址', exact=True).fill('https://github.com/test/repo')
                await panel.get_by_role('button', name='预览仓库', exact=True).click()
                await expect(panel.get_by_text('检测到插件包。本次仅安装所选 Skills，插件 Hooks 与 MCP 尚未启用。')).to_be_visible()
                await panel.get_by_role('button', name='安装所选 (1)', exact=True).click()
                await expect(panel.get_by_text('所选 Skills 已安装，请查看识别与依赖状态。', exact=True)).to_be_visible()
                await panel.get_by_role('tab', name='已安装 (1)', exact=True).click()
                await panel.get_by_role('button', name='停用', exact=True).click()
                await expect(panel.get_by_role('alert')).to_have_text('扩展列表已变化，请刷新后重试')
                await expect(panel.get_by_role('button', name='停用', exact=True)).to_be_enabled()
                await panel.get_by_role('button', name='停用', exact=True).click()
                await expect(panel.get_by_text('已停用', exact=True)).to_be_visible()
                await panel.get_by_role('button', name='查看说明', exact=True).click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                assert '<script>malicious()</script>' in await page.get_by_role('dialog').inner_text()
                await page.get_by_role('dialog').get_by_role('button', name='关闭', exact=True).click()
                assert await panel.locator('.extension-list').evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length === 2")
                await page.set_viewport_size({'width': 390, 'height': 844})
                assert await panels.evaluate_all("els => els.every(e => getComputedStyle(e).paddingLeft === '20px' && getComputedStyle(e).paddingRight === '20px')")
                assert await panel.locator('.extension-list').evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length === 1")
                await panel.get_by_role('button', name='卸载', exact=True).click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('dialog').get_by_role('button', name='取消', exact=True).click()
                assert not any(method == 'DELETE' for method, _, _ in requests)
                await panel.get_by_role('button', name='卸载', exact=True).click()
                await page.get_by_role('dialog').get_by_role('button', name='确认卸载', exact=True).click()
                await expect(panel.get_by_text('还没有个人安装的 Skill')).to_be_visible()
                await panel.get_by_role('tab', name='添加能力', exact=True).click()
                await expect(panel.get_by_label('分支 / 提交（选填）')).to_be_visible()
                zipped=io.BytesIO()
                with zipfile.ZipFile(zipped,'w') as package: package.writestr('skills/example/SKILL.md','---\nname: example-skill\ndescription: test\n---\n')
                await panel.locator('input[type=file]').set_input_files({'name':'skills.zip','mimeType':'application/zip','buffer':zipped.getvalue()})
                await expect(panel.get_by_text('ZIP 安装包',exact=True)).to_be_visible()
                await panel.get_by_role('button',name='安装所选 (1)',exact=True).click()
                await expect(panel.get_by_role('tab',name='已安装 (1)',exact=True)).to_be_visible()
                assert any(path.endswith('/upload') for _,path,_ in requests)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await panel.get_by_role('tab', name='已安装 (1)', exact=True).click()
                resolve = panel.get_by_role('button', name='一键解决', exact=True)
                repair_panel = panel.locator('.extension-repair')
                cost_notice = panel.locator('.extension-repair-cost')
                async def refresh_extensions():
                    installed[0]['description'] = f'Repair check {repair_get_count}'
                    await panel.get_by_role('button', name='刷新列表', exact=True).click()
                    await expect(panel.locator('.extension-description').first).to_have_text(installed[0]['description'])
                def repair_posts():
                    return sum(path.endswith('/resolve-dependencies') for _, path, _ in requests)
                await expect(resolve).to_have_count(0)
                for enabled, present in ((False, True), (True, False)):
                    installed[0].update(state='needs_dependency', enabled=enabled, present=present, dependencies=['需要 Node.js'])
                    await refresh_extensions()
                    await expect(resolve).to_have_count(0)
                installed[0].update(enabled=True, present=True)
                repair_can_manage = False
                await refresh_extensions()
                await expect(resolve).to_be_disabled()
                repair_can_manage = True
                del installed[0]['present']
                await refresh_extensions()
                await expect(resolve).to_be_enabled()
                await expect(cost_notice).to_have_count(0)
                imagegen_item = dict(installed[0], id='b' * 20, name='imagegen-frontend-web', enabled=False, present=False, state='missing', dependencies=[])
                installed.append(imagegen_item)
                await refresh_extensions()
                await expect(cost_notice).to_have_count(0)
                imagegen_item['enabled'] = True
                await refresh_extensions()
                await expect(cost_notice).to_contain_text('将使用已配置上游验证生图能力，可能产生少量模型费用')
                await expect(cost_notice).to_contain_text('修复检查会真实生成 1 次最小图，不存项目')
                assert await cost_notice.evaluate("el => el.closest('.extension-tabs-row').querySelector('button.primary') !== null")
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await panel.screenshot(path=str(tmp_path / 'extension-imagegen-cost-phone.png'))
                imagegen_item.update(present=True, state='needs_dependency', dependencies=['图像生成尚未验证'])
                await refresh_extensions()
                await expect(cost_notice).to_be_visible()
                await page.set_viewport_size({'width': 1440, 'height': 900})
                assert await cost_notice.evaluate("el => getComputedStyle(el).textAlign === 'right' && Math.abs(el.getBoundingClientRect().right - el.parentElement.querySelector('button.primary').getBoundingClientRect().right) < 2")
                await panel.screenshot(path=str(tmp_path / 'extension-imagegen-cost-desktop.png'))
                installed.pop()
                await refresh_extensions()
                await expect(cost_notice).to_have_count(0)
                await page.set_viewport_size({'width': 390, 'height': 844})
                await resolve.focus()
                assert await resolve.evaluate("el => getComputedStyle(el).backgroundColor === 'rgb(37, 99, 235)'")
                await panel.screenshot(path=str(tmp_path / 'extension-repair-phone.png'))
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.set_viewport_size({'width': 1440, 'height': 900})
                assert await resolve.evaluate("el => el.getBoundingClientRect().left >= el.parentElement.querySelector('[role=tablist]').getBoundingClientRect().right")
                repair_post_error = True
                await resolve.click()
                await expect(panel.get_by_role('alert')).to_have_text('修复任务启动失败')
                await expect(resolve).to_be_enabled()
                repair_post_error = False; repair_invalid = True
                await resolve.click()
                await expect(panel.get_by_role('alert')).to_contain_text('缺少有效任务状态')
                await expect(resolve).to_be_enabled()
                repair_invalid = False; repair_gate.clear()
                posts_before = repair_posts()
                await resolve.click()
                await expect(resolve).to_be_disabled()
                await resolve.evaluate('el => { el.click(); el.click(); }')
                await expect(panel.get_by_role('button', name='停用', exact=True)).to_be_disabled()
                repair_gate.set()
                await expect(repair_panel).to_contain_text('修复任务已提交')
                assert repair_posts() == posts_before + 1
                await expect(panel.get_by_role('button', name='卸载', exact=True)).to_be_disabled()
                await expect(panel.get_by_role('button', name='更新至最新', exact=True)).to_be_disabled()
                await expect(panel.get_by_role('button', name='补齐默认套件', exact=True)).to_be_disabled()
                await panel.get_by_role('tab', name='添加能力', exact=True).click()
                await expect(resolve).to_have_count(0)
                await expect(panel.get_by_label('仓库地址', exact=True)).to_be_disabled()
                await expect(panel.get_by_role('button', name='上传 ZIP', exact=True)).to_be_disabled()
                await expect(panel.get_by_role('button', name='安装所选 (1)', exact=True)).to_be_disabled()
                await expect(panel.get_by_role('button', name='一键安装套件', exact=True)).to_be_disabled()
                await panel.get_by_role('tab', name='已安装 (1)', exact=True).click()
                dependency_repair = {'state': 'running', 'message': '正在安装运行依赖',
                    'steps': [{'name': '安装 Node.js', 'state': 'running', 'message': '正在下载运行时'}]}
                await expect(repair_panel).to_contain_text('正在下载运行时', timeout=7000)
                installed[0]['state'] = 'ready'
                await page.reload()
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                await expect(repair_panel).to_contain_text('正在安装运行依赖')
                await expect(resolve).to_be_disabled()
                assert repair_posts() == posts_before + 1
                repair_omit = True
                await refresh_extensions()
                await expect(panel.get_by_role('alert')).to_contain_text('缺少依赖修复状态')
                await expect(resolve).to_be_disabled()
                repair_omit = False; repair_get_error = True
                await panel.get_by_role('button', name='刷新列表', exact=True).click()
                await expect(panel.get_by_role('alert')).to_have_text('修复进度读取失败，请重试')
                await expect(resolve).to_be_disabled()
                repair_get_error = False
                dependency_repair['message'] = '连接恢复，继续安装依赖'
                await expect(repair_panel).to_contain_text('连接恢复，继续安装依赖', timeout=7000)
                await expect(panel.get_by_role('alert')).to_have_count(0)
                await page.get_by_role('button', name='设置', exact=True).click()
                await expect(panel).to_have_count(0)
                reads_after_unmount = repair_get_count
                await page.wait_for_timeout(3300)
                assert repair_get_count == reads_after_unmount
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                await expect(repair_panel).to_contain_text('连接恢复，继续安装依赖')
                await panel.screenshot(path=str(tmp_path / 'extension-repair-running-desktop.png'))
                installed[0]['state'] = 'needs_dependency'
                dependency_repair = {'state': 'failed', 'message': '仍有依赖无法安装',
                    'steps': [{'name': '安装 Node.js', 'state': 'failed', 'message': '下载失败，请检查网络'}]}
                await expect(repair_panel).to_contain_text('下载失败，请检查网络', timeout=7000)
                await expect(repair_panel).to_contain_text('仍有未解决的 Skills：example-skill')
                await expect(resolve).to_be_enabled()
                await expect(panel.get_by_role('button', name='停用', exact=True)).to_be_enabled()
                reads_after_failure = repair_get_count
                await page.wait_for_timeout(3300)
                assert repair_get_count == reads_after_failure
                repair_reply_state = 'completed'
                await resolve.click()
                await expect(repair_panel).to_contain_text('任务结束不代表所有依赖均已可用')
                await expect(repair_panel).to_contain_text('仍有未解决的 Skills：example-skill')
                await expect(resolve).to_be_enabled()
                repair_reply_state = 'queued'
                await resolve.click()
                await expect(repair_panel).to_contain_text('修复任务已提交')
                installed[0].update(state='ready', dependencies=[])
                dependency_repair = {'state': 'completed', 'message': '依赖检查已结束',
                    'steps': [{'name': '安装 Node.js', 'state': 'completed', 'message': '运行时已就绪'}]}
                await expect(resolve).to_have_count(0, timeout=7000)
                await expect(repair_panel).to_contain_text('运行时已就绪')
                await expect(panel.get_by_text('已识别', exact=True)).to_be_visible()
                await expect(panel.get_by_text('操作完成，请核对最新状态。', exact=True)).to_have_count(0)
                reads_after_completion = repair_get_count
                await page.wait_for_timeout(3300)
                assert repair_get_count == reads_after_completion
                # Ordinary users never request or render administrator content.
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.get_by_role('button', name='设置', exact=True).click()
                await expect(page.get_by_role('tab', name='全局 AGENTS.md')).to_have_count(0)
                assert not global_requests and 'GLOBAL_TEST_ONLY' not in await page.locator('body').inner_text()
                session['user']['role'] = 'admin'
                await page.reload()
                await page.get_by_role('button', name='设置', exact=True).click()
                tab = page.get_by_role('tab', name='全局 AGENTS.md', exact=True)
                await tab.click()
                global_panel = page.get_by_role('region', name='全局 AGENTS.md', exact=True)
                global_editor = global_panel.get_by_role('textbox', name='管理员全局指引（AGENTS.md）', exact=True)
                await expect(global_editor).to_have_value('GLOBAL_TEST_ONLY 管理员规则')
                await global_editor.fill('GLOBAL_UPDATED 管理员规则')
                await global_panel.get_by_role('button', name='保存全局指引').click()
                await expect(global_panel.get_by_role('alert')).to_contain_text('当前草稿仍保留')
                await expect(global_editor).to_have_value('GLOBAL_UPDATED 管理员规则')
                await global_panel.get_by_role('button', name='保存全局指引').click()
                await expect(global_panel.get_by_role('status')).to_contain_text('全局指引已保存')
                await global_panel.get_by_role('button', name='重新读取', exact=True).click()
                await expect(global_editor).to_have_value('GLOBAL_UPDATED 管理员规则')
                await global_panel.screenshot(path=str(tmp_path / 'global-guidance-desktop.png'))
                await tab.focus(); await tab.press('Home')
                await expect(page.get_by_role('tab', name='账户管理')).to_have_attribute('aria-selected', 'true')
                await page.get_by_role('tab', name='账户管理').press('End')
                await expect(tab).to_have_attribute('aria-selected', 'true')
                await page.set_viewport_size({'width': 390, 'height': 844})
                await global_panel.screenshot(path=str(tmp_path / 'global-guidance-phone.png'))
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert not unexpected and not errors, (unexpected, errors)
            finally: await browser.close()
    finally:
        if server:
            server.shutdown(); server.server_close()
