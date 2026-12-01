"""Real React release picker and confirmation with an isolated API, no runtime writes."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


async def test_published_release_picker_mobile_confirmation_and_current_version():
    from playwright.async_api import async_playwright, expect
    candidate = os.environ.get('HM_TEST_FRONTEND_DIST')
    if not candidate:
        pytest.skip('HM_TEST_FRONTEND_DIST required')
    shots = os.environ.get('HM_TEST_SCREENSHOT_DIR')
    if shots:
        os.makedirs(shots, exist_ok=True)
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Quiet, directory=candidate))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:' + str(server.server_address[1])
    owner = str(uuid4())
    session = {'user': {'id': owner, 'username': 'version_test', 'displayName': 'Version Test', 'role': 'user',
                        'status': 'active', 'groupId': str(uuid4())}, 'csrfToken': 'isolated-version-csrf', 'runtimeEnabled': True,
               'policy': {'profileLimit': 0, 'permissions': {k: True for k in ('startProfile', 'createProfile', 'editProfile',
                         'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory')}}}
    provider_id = str(uuid4())
    other_provider_id = str(uuid4())
    default_model = None
    current = '0.164.0'
    submitted, unexpected, errors = [], [], []
    async def route_api(route):
        nonlocal current, default_model
        request = route.request
        path = request.url.split(base, 1)[1].split('?', 1)[0]
        if path == '/api/health':
            return await route.fulfill(json={'ok': True})
        if path == '/api/events':
            return await route.fulfill(content_type='text/event-stream', body='retry: 60000\n\n')
        if path == '/api/session':
            return await route.fulfill(json=session)
        if path == '/api/operations':
            return await route.fulfill(json={'operations': []})
        if path == f'/api/codex/{owner}/status':
            return await route.fulfill(json={'codex': {'initialized': True, 'running': True, 'version': current,
                'lastError': None, 'releases': {'releaseId': 'ui-tested-release', 'recommendedVersion': '0.166.0',
                    'versions': ['0.166.0', '0.164.0'], 'currentSupported': True, 'upgradeAvailable': current == '0.164.0'},
                'modelRevision': 'a'*64, 'modelOptions': {'available': default_model is not None,
                    'choices': [{'providerId': provider_id, 'providerName': '测试厂商', 'model': m} for m in ('model-one', 'model-two')]
                        + [{'providerId': other_provider_id, 'providerName': '另一厂商', 'model': 'other-model'}],
                    'selection': {'providerId': provider_id, 'providerName': '测试厂商', 'model': default_model} if default_model else None}}})
        if path.endswith('/chat/projects'):
            return await route.fulfill(json={'projects': [], 'hasMore': False})
        if path.endswith('/chat/sessions'):
            return await route.fulfill(json={'sessions': [], 'activeRun': None, 'hasMore': False})
        if path == '/api/devices/authorization-waits':
            return await route.fulfill(json={'waits': []})
        if path == f'/api/network/{owner}/status':
            return await route.fulfill(json={'network': {'ownerId': owner, 'active': True, 'platformNetwork': False,
                'installExtensions': False, 'route': 'auto', 'deviceId': None, 'effectiveRoute': None, 'devices': [],
                'revision': 0, 'proxyUrl': 'http://127.0.0.1:18890', 'protocols': ['http', 'https'], 'ports': [80, 443]}})
        if path == f'/api/codex/{owner}/extensions':
            return await route.fulfill(json={'revision': 'a'*64, 'installed': [], 'provided': [], 'catalog': [],
                'discoveryChecked': True, 'defaultsInitialized': True, 'canManage': False,
                'maxUploadBytes': 67108864, 'uploadChunkBytes': 24576})
        if path == f'/api/codex/{owner}/upgrade' and request.method == 'POST':
            assert request.headers.get('x-csrf-token') == session['csrfToken']
            assert request.headers.get('idempotency-key')
            submitted.append(request.post_data_json)
            assert request.post_data_json == {'version': '0.166.0'}
            current = '0.166.0'
            return await route.fulfill(json={'operation': {'id': str(uuid4()), 'status': 'queued'}})
        if path == f'/api/codex/{owner}/configure' and request.method == 'POST':
            submitted.append(request.post_data_json)
            assert request.post_data_json == {'providerId': provider_id, 'expectedRevision': 'a'*64, 'model': 'model-two'}
            default_model = request.post_data_json['model']
            return await route.fulfill(json={'operation': {'id': str(uuid4()), 'status': 'queued'}})
        unexpected.append((request.method, path))
        return await route.fulfill(status=404, json={'error': {'message': 'Unexpected isolated request'}})
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 900})
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.route('**/api/**', route_api)
                await page.goto(base)
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                picker = page.get_by_label('Codex 目标版本', exact=True)
                await expect(picker).to_have_value('0.166.0')
                assert await picker.evaluate('el => el.tagName') == 'SELECT'
                assert await picker.locator('option').evaluate_all('els => els.map(el => el.value)') == ['0.166.0', '0.164.0']
                await expect(page.get_by_text('平台已发布经过验证的 v0.166.0，可选择升级。', exact=True)).to_be_visible()
                apply = page.get_by_role('button', name='应用所选版本', exact=True)
                await apply.click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                await page.get_by_role('dialog').get_by_role('button', name='取消', exact=True).click()
                assert not submitted
                await picker.select_option('0.164.0')
                await expect(apply).to_be_disabled()
                await picker.select_option('0.166.0')
                await page.set_viewport_size({'width': 390, 'height': 844})
                await apply.click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('dialog').get_by_role('button', name='确认执行', exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                assert submitted == [{'version': '0.166.0'}]
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.reload()
                await page.get_by_role('button', name='Codex 运行环境', exact=True).click()
                await expect(page.get_by_label('Codex 目标版本', exact=True)).to_have_value('0.166.0')
                await expect(page.get_by_role('button', name='应用所选版本', exact=True)).to_be_disabled()
                await expect(page.get_by_text('平台已发布经过验证的 v0.166.0，可选择升级。', exact=True)).to_have_count(0)
                providers = page.get_by_label('Codex API 厂商', exact=True)
                assert await providers.locator('option').count() == 3
                default_picker = page.get_by_label('Codex 默认大模型', exact=True)
                await expect(default_picker).to_have_count(0)
                await providers.select_option(provider_id)
                await expect(default_picker).to_have_value('model-one')
                assert await default_picker.locator('option').evaluate_all('els => els.map(el => el.value)') == ['model-one', 'model-two']
                await default_picker.select_option('model-two')
                await providers.select_option(other_provider_id)
                await expect(default_picker).to_have_value('other-model')
                await providers.select_option(provider_id)
                await default_picker.select_option('model-two')
                if shots:
                    await page.screenshot(path=f'{shots}/default-model-desktop.png', full_page=True)
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_role('button', name='保存厂商与默认模型', exact=True).click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                await page.get_by_role('dialog').get_by_role('button', name='取消', exact=True).click()
                assert default_model is None
                await expect(default_picker).to_have_value('model-two')
                await page.get_by_role('button', name='保存厂商与默认模型', exact=True).click()
                await page.get_by_role('dialog').get_by_role('button', name='确认执行', exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                assert submitted[-1] == {'providerId': provider_id, 'expectedRevision': 'a'*64, 'model': 'model-two'}
                await page.reload()
                await expect(page.get_by_label('聊天大模型', exact=True)).to_have_value('model-two')
                await page.get_by_role('button', name='管理运行环境', exact=True).click()
                await expect(default_picker).to_have_value('model-two')
                await expect(page.get_by_text('当前默认大模型：model-two', exact=True)).to_be_visible()
                if shots:
                    await page.screenshot(path=f'{shots}/default-model-mobile.png', full_page=True)
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                chat_picker = page.get_by_label('聊天大模型', exact=True)
                await expect(chat_picker).to_have_value('model-two')
                await chat_picker.select_option('model-one')
                await page.reload()
                await expect(chat_picker).to_have_value('model-two')
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert not errors and not unexpected, (errors, unexpected)
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()
