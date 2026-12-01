"""Real React form submissions against isolated deterministic HTTP responses.

Pass HM_TEST_FRONTEND_DIST pointing to a candidate build. No platform database,
host runtime, credentials or production browser are accessed by this test.
"""
import asyncio
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import threading
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


async def test_site_forms_capture_autofill_keyboard_checkboxes_and_native_pattern():
    from playwright.async_api import async_playwright, expect

    candidate = os.environ.get('HM_TEST_FRONTEND_DIST')
    if not candidate:
        pytest.skip('HM_TEST_FRONTEND_DIST must point to the isolated candidate build')
    directory = Path(candidate)
    assert (directory / 'index.html').is_file()

    stop_events = threading.Event()

    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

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

    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = 'http://127.0.0.1:' + str(server.server_address[1])
    owner, project = str(uuid4()), str(uuid4())
    session = {
        'user': {'id': owner, 'username': 'isolated_site_owner', 'displayName': '站点表单验证',
                 'role': 'user', 'status': 'active', 'groupId': str(uuid4())},
        'csrfToken': 'isolated-form-csrf', 'runtimeEnabled': True,
        'policy': {'profileLimit': 0, 'permissions': {key: key == 'startProfile' for key in
                  ('startProfile', 'createProfile', 'editProfile', 'deleteProfile', 'invokeModel', 'bindChannels', 'shareMemory')}},
    }
    sites, submissions, unexpected = {}, [], []
    project_requests = 0

    async def route_api(route):
        nonlocal project_requests
        request = route.request
        path = request.url.split(base, 1)[1].split('?', 1)[0]
        method = request.method
        if path == '/api/events':
            return await route.continue_()
        if path == '/api/session':
            return await route.fulfill(json=session)
        if path == '/api/operations':
            return await route.fulfill(json={'operations': []})
        if path.endswith('/status') and path.startswith('/api/codex/'):
            return await route.fulfill(json={'codex': {'running': True, 'initialized': True,
                'modelOptions': {'available': False, 'choices': [], 'selection': None}}})
        if path == f'/api/codex/{owner}/chat/projects':
            project_requests += 1
            if project_requests >= 3:
                await asyncio.sleep(.2)
            return await route.fulfill(json={'projects': [{'id': project, 'name': '隔离表单项目'}], 'hasMore': False})
        if path == f'/api/codex/{owner}/chat/sessions':
            return await route.fulfill(json={'sessions': [], 'activeRun': None, 'hasMore': False})
        if path == '/api/sites' and method == 'GET':
            return await route.fulfill(json={'sites': list(sites.values())})
        if (path == '/api/sites' and method == 'POST') or (path.startswith('/api/sites/') and method == 'PATCH'):
            assert request.headers['x-csrf-token'] == session['csrfToken']
            body = request.post_data_json
            submissions.append(body)
            identity = body.get('id') or path.rsplit('/', 1)[1]
            previous = sites.get(identity, {})
            if previous:
                assert body['version'] == previous['version']
            site = dict(previous, **{key: value for key, value in body.items() if key not in ('id', 'version')}, id=identity, ownerId=owner,
                version=previous.get('version', 0) + 1,
                hostname=body['slug'] + '.site.hnm.151051.xyz',
                url='https://' + body['slug'] + '.site.hnm.151051.xyz',
                desiredState='enabled' if body['enabled'] else 'disabled',
                status='running' if body['enabled'] else 'disabled',
                reachable=body['enabled'], processState='stopped' if body['command'] else 'unmanaged',
                lastError=None, observedAt=None, createdAt='2026-11-07T00:00:00Z', updatedAt='2026-11-07T00:00:00Z')
            sites[identity] = site
            return await route.fulfill(json={'site': site})
        unexpected.append((method, path))
        return await route.fulfill(status=404, json={'error': {'message': 'Unexpected isolated test request'}})

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
                await page.add_init_script('''window.__siteFormSubmits = [];
                    document.addEventListener('submit', event => {
                        window.__siteFormSubmits.push(Object.fromEntries(new FormData(event.target)));
                    }, true);''')
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append((message.text, message.location)) if message.type == 'error' else None)
                await page.route('**/api/**', route_api)
                await page.route('**/favicon.ico', lambda route: route.fulfill(status=204))
                await page.goto(base)
                await page.get_by_role('button', name='站点发布', exact=True).click()
                await page.get_by_role('button', name='发布站点', exact=True).click()
                dialog = page.get_by_role('dialog')
                await expect(dialog).to_be_visible()
                await dialog.locator('select[name=projectId]').select_option(project)
                slug = dialog.locator('input[name=slug]')
                # Chrome now compiles HTML pattern with the Unicode v flag.
                # Validate the actual DOM attribute, including boundary cases.
                assert await slug.evaluate("el => { new RegExp(el.pattern, 'v'); return true; }")
                for name, valid in [('a', True), ('my-app', True), ('a' * 63, True), ('-bad', False), ('bad-', False), ('bad/name', False)]:
                    await slug.fill(name)
                    assert await slug.evaluate('el => el.checkValidity()') is valid
                await slug.fill('ui-form-probe')
                await dialog.locator('input[name=port]').fill('38081')
                command = 'python -m http.server 38081 --bind 127.0.0.1'
                # Simulate native/browser autofill that updates the DOM before
                # a React onChange event; the submitted command must survive.
                await dialog.locator('textarea[name=command]').evaluate('(el, value) => { el.value = value; }', command)
                await expect(dialog.locator('textarea[name=command]')).to_have_value(command)
                await dialog.get_by_role('button', name='保存并发布', exact=True).click()
                await expect(dialog).not_to_be_visible()
                assert submissions[-1]['command'] == command
                assert submissions[-1]['projectId'] == project
                assert submissions[-1]['port'] == 38081
                assert submissions[-1]['enabled'] is True
                assert submissions[-1]['autostart'] is False

                await page.get_by_role('button', name='编辑', exact=True).click()
                dialog = page.get_by_role('dialog')
                edited_command = 'python -c "print(\'HI\')"'
                await expect(dialog.locator('textarea[name=command]')).to_be_enabled()
                await dialog.locator('textarea[name=command]').evaluate('(el, value) => { el.value = value; }', edited_command)
                await dialog.locator('input[name=autostart]').evaluate('el => { el.checked = true; }')
                await dialog.locator('input[name=enabled]').evaluate('el => { el.checked = false; }')
                await dialog.get_by_role('button', name='保存配置', exact=True).click()
                await expect(dialog).not_to_be_visible()
                assert submissions[-1]['command'] == edited_command, {
                    'requests': submissions,
                    'nativeSubmits': await page.evaluate('window.__siteFormSubmits'),
                }
                assert submissions[-1]['enabled'] is False
                assert submissions[-1]['autostart'] is True

                # Also exercise normal React input events on the mobile form.
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_role('button', name='编辑', exact=True).click()
                dialog = page.get_by_role('dialog')
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await dialog.locator('textarea[name=command]').fill('echo keyboard-input')
                await dialog.locator('input[name=autostart]').uncheck()
                await dialog.locator('input[name=enabled]').check()
                await dialog.get_by_role('button', name='保存配置', exact=True).click()
                await expect(dialog).not_to_be_visible()
                assert submissions[-1]['command'] == 'echo keyboard-input'
                assert submissions[-1]['enabled'] is True
                assert submissions[-1]['autostart'] is False

                await page.get_by_role('button', name='编辑', exact=True).click()
                dialog = page.get_by_role('dialog')
                count = len(submissions)
                await expect(dialog.locator('textarea[name=command]')).to_be_enabled()
                await dialog.locator('textarea[name=command]').evaluate('(el, value) => { el.value = value; }', '中' * 1000)
                await dialog.get_by_role('button', name='保存配置', exact=True).click()
                await expect(dialog.get_by_role('alert')).to_contain_text('超过 2048 字节')
                assert len(submissions) == count
                await expect(dialog.locator('input[name=slug]')).to_be_enabled()
                assert errors == []
                assert unexpected == []
            finally:
                await browser.close()
    finally:
        stop_events.set()
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=3)
