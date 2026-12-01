"""Actual React/SSE/SQL: idle requests, concurrent changes and cross-tab refresh."""
import asyncio
from collections import Counter
import os
import re
import shutil
import socket
from uuid import uuid4

import pytest

pytestmark = pytest.mark.browser


async def test_resource_pages_idle_push_recovery_and_serial_reads(app_client, monkeypatch, tmp_path):
    import uvicorn
    from playwright.async_api import async_playwright, expect
    import backend.app as app_module
    from backend.app import create_app
    from backend.db import Database
    candidate = os.getenv('HM_TEST_FRONTEND_DIST')
    if not candidate:
        pytest.skip('HM_TEST_FRONTEND_DIST required')
    shutil.copytree(candidate, tmp_path / 'frontend/dist')
    monkeypatch.setattr(app_module, 'ROOT', tmp_path)
    original, _, actor, password = app_client
    owner = str(actor['id'])
    projects = []

    class Runtime:
        async def call(self, payload):
            assert payload['user_id'] == owner
            assert payload['op'] == 'codex_chat'
            data = payload['chat']
            if data['action'] == 'list':
                result = {'sessions': [], 'activeRun': None, 'hasMore': False}
            elif data['action'] == 'projects':
                result = {'projects': projects, 'hasMore': False}
            elif data['action'] == 'create_project':
                project = {'id': data['projectId'], 'name': data['name'],
                           'workspace': '/runtime/workspaces/projects/' + data['projectId'], 'sessionCount': 0}
                projects.append(project)
                result = {'project': project}
            else:
                raise AssertionError(data)
            return {'user_id': owner, 'chat': {'ok': True, **result}}

    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    app = create_app(Database(schema=original.state.db.schema), origin=base,
                     runtime_enabled=True, runtime=Runtime(), run_worker=False)
    server = uvicorn.Server(uvicorn.Config(app, log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    errors, requests = [], []
    hold, entered = asyncio.Event(), asyncio.Event()
    blocked = False
    active, maximum = 0, 0

    async def status(route):
        nonlocal blocked, active, maximum
        active += 1
        maximum = max(maximum, active)
        try:
            if blocked:
                blocked = False
                entered.set()
                await hold.wait()
            await route.fulfill(json={'codex': {'running': True, 'initialized': True,
                'version': '0.166.0', 'modelOptions': {'available': False, 'choices': [], 'selection': None}}})
        finally:
            active -= 1

    def counts():
        return Counter(path.split('?')[0] for path in requests)

    async def count_is(path, total):
        for _ in range(300):
            if counts()[path] == total:
                return
            await asyncio.sleep(.02)
        assert counts()[path] == total, (path, counts())

    try:
        for _ in range(200):
            if server.started: break
            if task.done(): await task
            await asyncio.sleep(.01)
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--no-sandbox'])
            try:
                context = await browser.new_context(viewport={'width': 1440, 'height': 900})
                await context.route('**/api/codex/*/status', status)
                page = await context.new_page()
                page.on('request', lambda req: requests.append(req.url.removeprefix(base)))
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(actor['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible()
                await expect(page.get_by_role('heading', name='今天，想一起完成什么？')).to_be_visible()
                status_path = f'/api/codex/{owner}/status'
                list_path = f'/api/codex/{owner}/chat/sessions'
                projects_path = f'/api/codex/{owner}/chat/projects'
                summary_path = '/api/admin/codex-protocol/summary'
                await page.wait_for_timeout(32000)
                assert {path: counts()[path] for path in (status_path, list_path, projects_path, summary_path)} == {
                    status_path: 1, list_path: 1, projects_path: 1, summary_path: 1}
                assert counts()['/api/session'] == 1 and counts()['/api/events'] == 1
                # Admin receives other-owner notices; the selected owner's page
                # must still ignore them. Multiple topics merge into one read.
                app.state.changes.publish({'runtime', 'chat'}, str(uuid4()))
                await page.wait_for_timeout(300)
                assert counts()[status_path] == 1 and counts()[list_path] == 1
                blocked = True
                app.state.changes.publish({'runtime'}, owner)
                await asyncio.wait_for(entered.wait(), 3)
                for _ in range(5): app.state.changes.publish({'runtime'}, owner)
                await page.wait_for_timeout(250)
                assert counts()[status_path] == 2 and maximum == 1
                hold.set()
                await count_is(status_path, 3)  # exactly one read of the later state
                assert maximum == 1
                # A real mutation refreshes both tabs via the shared server bus.
                second = await context.new_page()
                second.on('pageerror', lambda error: errors.append(str(error)))
                second_requests = []
                second.on('request', lambda req: second_requests.append(req.url.removeprefix(base).split('?')[0]))
                await second.goto(base)
                await expect(second.get_by_role('heading', name='今天，想一起完成什么？')).to_be_visible()
                fresh = await (await context.request.get(base + '/api/session')).json()
                response = await context.request.post(base + projects_path, headers={
                    'Origin': base, 'X-CSRF-Token': fresh['csrfToken']}, data={'projectId': str(uuid4()), 'name': '事件更新项目'})
                assert response.status == 200, await response.text()
                await expect(page.get_by_role('button', name=re.compile('^事件更新项目'))).to_be_visible()
                await expect(second.get_by_role('button', name=re.compile('^事件更新项目'))).to_be_visible()
                await count_is(list_path, 2)
                assert second_requests.count(list_path) == 2
                await second.close()
                # Reconnect reloads snapshots once, without waiting for a poll.
                before = counts()[list_path]
                await context.set_offline(True)
                await expect(page.get_by_text('平台已断开', exact=True)).to_be_visible()
                await context.set_offline(False)
                await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible(timeout=10000)
                await count_is(list_path, before + 1)
                # The other affected pages remain idle beyond their old timers.
                for name, watched, topic in (
                    ('Codex 运行环境', status_path, 'runtime'),
                    ('我的电脑', '/api/devices', 'devices'),
                    ('站点发布', '/api/sites', 'sites'),
                    ('Codex 兼容性', summary_path, 'protocol'),
                ):
                    await page.get_by_role('button', name=name, exact=True).click()
                    await page.wait_for_timeout(700)
                    before = counts()[watched]
                    assert before > 0
                    await page.wait_for_timeout(16000)
                    assert counts()[watched] == before, (name, counts())
                    app.state.changes.publish({topic}, owner if topic != 'protocol' else None)
                    for _ in range(200):
                        if counts()[watched] > before: break
                        await asyncio.sleep(.02)
                    assert counts()[watched] > before, name
                await page.set_viewport_size({'width': 390, 'height': 844})
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert errors == []
                assert counts()['/api/events'] == 2
            finally:
                await browser.close()
    finally:
        hold.set()
        server.should_exit = True
        await task
