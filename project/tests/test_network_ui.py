"""Real React network settings, conflict feedback and narrow-screen forms."""
import os
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


async def test_network_route_policy_forms_and_mobile():
    from playwright.async_api import async_playwright, expect
    candidate = os.environ.get('HM_TEST_FRONTEND_DIST')
    if not candidate:
        pytest.skip('HM_TEST_FRONTEND_DIST required')
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *_): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Quiet, directory=candidate))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:' + str(server.server_address[1])
    owner, group, device = [str(uuid4()) for _ in range(3)]
    user = {'id': owner, 'username': 'network_ui', 'displayName': 'Network UI', 'role': 'admin', 'status': 'active', 'groupId': group}
    permissions = {k: True for k in ('createProfile', 'editProfile', 'startProfile', 'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory')}
    session = {'user': user, 'csrfToken': 'network-ui-csrf', 'runtimeEnabled': True, 'policy': {'profileLimit': 0, 'permissions': permissions}}
    network = {'ownerId': owner, 'installExtensions': True, 'platformNetwork': False, 'route': 'auto', 'deviceId': None,
               'revision': 0, 'effectiveRoute': 'device', 'devices': [{'id': device, 'name': '家里的电脑', 'online': True, 'networkEnabled': True, 'supportsNetwork': True}]}
    group_policy = {'id': group, 'name': '标准组', 'revision': 0, 'installExtensions': True, 'platformNetwork': False}
    user_policy = {'id': owner, 'displayName': user['displayName'], 'groupId': group, 'revision': 0, 'installExtensions': None, 'platformNetwork': None}
    errors, changes = [], []
    conflict = True
    async def respond(route):
        nonlocal conflict
        req = route.request; path = req.url.split(base, 1)[1].split('?')[0]
        if req.method != 'GET':
            assert req.method == 'PATCH', 'Writes must work through the production preview entry'
            assert req.headers['x-csrf-token'] == session['csrfToken']
            changes.append((path, req.post_data_json))
        if path == '/api/session': value = session
        elif path == '/api/admin/users': value = {'users': [user]}
        elif path == '/api/admin/groups': value = {'groups': [{'id': group, 'name': '标准组', 'permissions': permissions, 'policyVersion': 1, 'profileLimit': 0, 'memberCount': 1, 'isDefault': True}]}
        elif path == '/api/operations': value = {'operations': []}
        elif path == '/api/admin/audit': value = {'events': []}
        elif path.endswith('/chat/projects'): value = {'projects': [], 'hasMore': False}
        elif path.endswith('/chat/sessions'): value = {'sessions': [], 'hasMore': False, 'activeRun': None}
        elif path.startswith('/api/codex/') and path.endswith('/status'): value = {'codex': {'running': True, 'initialized': True, 'version': '0.166.0', 'modelOptions': {'available': False, 'choices': [], 'selection': None}}}
        elif path.endswith('/extensions'): value = {'revision': 'a' * 64, 'installed': [], 'provided': [], 'catalog': [], 'canManage': True, 'defaultsInitialized': False, 'discoveryChecked': True, 'uploadChunkBytes': 24576, 'maxUploadBytes': 67108864}
        elif path == f'/api/network/{owner}/status': value = {'network': network}
        elif path == f'/api/network/{owner}/settings':
            network.update({k: req.post_data_json[k] for k in ('route', 'deviceId')}); network['revision'] += 1
            value = {'network': network}
        elif path == '/api/admin/network': value = {'groups': [group_policy], 'users': [user_policy]}
        elif path.startswith('/api/admin/network/'):
            if conflict:
                conflict = False
                return await route.fulfill(status=409, json={'error': {'message': '权限设置已变化，请刷新后重试'}})
            row = group_policy if '/groups/' in path else user_policy
            row.update({k: req.post_data_json[k] for k in ('installExtensions', 'platformNetwork')}); row['revision'] += 1
            value = {'ok': True}
        else:
            return await route.fulfill(status=404, json={'error': {'message': 'Unexpected test route: ' + path}})
        await route.fulfill(json=value)
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 900})
                page.on('pageerror', lambda e: errors.append(str(e)))
                await page.route('**/api/**', respond)
                await page.goto(base)
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                await expect(page.get_by_text('平台公网出口：未开放', exact=True)).to_be_visible()
                await page.get_by_label('网络出口', exact=True).select_option('device')
                await expect(page.get_by_role('button', name='保存网络出口', exact=True)).to_be_disabled()
                await page.get_by_label('代理电脑', exact=True).select_option(device)
                await page.get_by_role('button', name='保存网络出口', exact=True).click()
                await expect(page.get_by_text('网络出口已保存，对后续连接生效。')).to_be_visible()
                assert changes[-1][1] == {'route': 'device', 'deviceId': device, 'expectedRevision': 0}
                await page.get_by_role('button', name='用户组与权限', exact=True).click()
                panel = page.get_by_role('region', name='扩展与网络权限')
                await panel.get_by_label('用户组', exact=True).select_option(group)
                await panel.get_by_label('平台公网出口', exact=True).select_option('true')
                await panel.get_by_role('button', name='保存网络权限', exact=True).click()
                await expect(panel.get_by_role('alert')).to_have_text('权限设置已变化，请刷新后重试')
                await panel.get_by_role('button', name='刷新权限', exact=True).click()
                await panel.get_by_label('平台公网出口', exact=True).select_option('true')
                await panel.get_by_role('button', name='保存网络权限', exact=True).click()
                await expect(panel.get_by_text('策略已保存；撤销权限会终止相关代理连接。')).to_be_visible()
                await panel.get_by_label('策略范围').select_option('users')
                await panel.get_by_label('用户', exact=True).select_option(owner)
                await expect(panel.get_by_label('平台公网出口', exact=True)).to_have_value('inherit')
                await panel.get_by_label('平台公网出口', exact=True).select_option('false')
                await panel.get_by_role('button', name='保存网络权限', exact=True).click()
                await expect(panel.get_by_text('策略已保存；撤销权限会终止相关代理连接。')).to_be_visible()
                assert changes[-1][1]['installExtensions'] is None and changes[-1][1]['platformNetwork'] is False
                await page.set_viewport_size({'width': 390, 'height': 844})
                await expect(panel.get_by_label('平台公网出口', exact=True)).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert not errors, errors
            finally:
                await browser.close()
    finally:
        server.shutdown(); server.server_close()
