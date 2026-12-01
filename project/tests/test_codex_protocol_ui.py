"""Real React/FastAPI/PG protocol management; synthetic events, no vendor calls."""
import asyncio
import os
import re
import shutil
import socket

import pytest

pytestmark = pytest.mark.browser


async def test_protocol_admin_alert_lifecycle_catalog_mobile_and_user_boundary(app_client, monkeypatch, tmp_path):
    import uvicorn
    from playwright.async_api import async_playwright, expect
    import backend.app as app_module
    from backend.db import Database
    from backend.codex_protocol import ingest, sync_catalog
    from deployment.codex.runtime_protocol import Observer

    if os.getenv('HM_TEST_FRONTEND_DIST'):
        shutil.copytree(os.environ['HM_TEST_FRONTEND_DIST'], tmp_path/'frontend/dist')
        monkeypatch.setattr(app_module, 'ROOT', tmp_path)
    original, _, admin, password = app_client
    db = original.state.db
    await sync_catalog(db)
    await db.query("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'protocol_member','普通成员',password_hash,group_id FROM users WHERE id=$1", [admin['id']])
    observer = Observer(tmp_path/'diagnostics', version='0.166.0')
    private = 'private-conversation-and-api-key-never-retained'
    event = {'method': 'future/' + private, 'params': {'text': private}}
    for _ in range(2):
        observer.notification(event)
    await ingest(db, str(admin['id']), observer.export())

    class Runtime:
        async def call(self, payload):
            assert payload['op'] == 'list_users'
            return {'ok': True, 'users': []}

    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(app_module.create_app(Database(schema=db.schema), origin=base,
        runtime_enabled=True, runtime=Runtime(), run_worker=False), log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(.01)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 900})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(admin['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await expect(page.get_by_role('button', name='1 项 Codex 兼容问题待处理', exact=True)).to_be_visible()
                await page.get_by_role('button', name='1 项 Codex 兼容问题待处理', exact=True).click()
                await expect(page.get_by_role('heading', name='Codex 协议兼容性', exact=True)).to_be_visible()
                await expect(page.locator('.protocol-alert')).to_have_count(1)
                assert private not in await page.locator('main').inner_text()
                await expect(page.locator('.protocol-alert dd').filter(has_text=re.compile('^2$'))).to_be_visible()
                await page.get_by_role('button', name='标记已读', exact=True).click()
                await expect(page.get_by_text('当前没有待处理告警', exact=True)).to_be_visible()
                await expect(page.get_by_role('button', name='1 项 Codex 兼容问题待处理', exact=True)).to_have_count(0)
                await page.get_by_label('告警处理状态', exact=True).select_option('acknowledged')
                await expect(page.locator('.protocol-alert')).to_have_count(1)
                await page.get_by_role('button', name='标记解决', exact=True).click()
                await expect(page.locator('.protocol-alert')).to_have_count(0)
                observer.notification(event)
                await ingest(db, str(admin['id']), observer.export())
                await page.get_by_label('告警处理状态', exact=True).select_option('open')
                await expect(page.locator('.protocol-alert')).to_have_count(1)
                # A delayed page cannot resolve events that arrived after it loaded.
                observer.notification(event)
                await ingest(db, str(admin['id']), observer.export())
                await page.get_by_role('button', name='标记解决', exact=True).click()
                await expect(page.get_by_role('alert').filter(has_text='告警已有新事件')).to_be_visible()
                assert (await db.one("SELECT status FROM codex_protocol_alerts"))['status'] == 'open'
                await page.get_by_role('button', name='刷新记录', exact=True).click()
                await expect(page.locator('.protocol-alert dd').filter(has_text=re.compile('^4$'))).to_be_visible()
                await page.get_by_role('button', name='标记解决', exact=True).click()
                await expect(page.locator('.protocol-alert')).to_have_count(0)
                await page.get_by_role('tab', name='已知事件目录', exact=True).click()
                await expect(page.locator('.protocol-catalog tbody tr')).not_to_have_count(0)
                await page.get_by_label('事件目录版本', exact=True).select_option('0.164.0')
                await page.get_by_label('事件适配状态', exact=True).select_option('ignored')
                await expect(page.locator('.protocol-catalog tbody tr').first.locator('td').first).to_have_text('0.164.0')
                await page.get_by_role('button', name='下一页', exact=True).click()
                await expect(page.get_by_text('第 2 页', exact=True)).to_be_visible()
                await page.screenshot(path=str(tmp_path/'protocol-desktop.png'), full_page=True)
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_label('事件适配状态', exact=True).select_option('supported')
                await expect(page.get_by_text('第 1 页', exact=True)).to_be_visible()
                await page.get_by_label('事件目录版本', exact=True).focus()
                style = await page.get_by_label('事件目录版本', exact=True).evaluate("el => ({outline:getComputedStyle(el).outlineColor, expected:getComputedStyle(document.documentElement).getPropertyValue('--focus-border').trim(), width:document.documentElement.scrollWidth, viewport:innerWidth})")
                assert style['width'] <= style['viewport']
                assert style['outline'] not in ('rgba(0, 0, 0, 0)', 'transparent')
                await page.screenshot(path=str(tmp_path/'protocol-mobile.png'), full_page=True)
                await page.get_by_role('button', name='打开导航', exact=True).click()
                await page.get_by_role('button', name='退出登录', exact=True).click()
                await page.get_by_label('用户名', exact=True).fill('protocol_member')
                await page.get_by_label('密码', exact=True).fill(password)
                requests = []
                page.on('request', lambda request: requests.append(request.url))
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await expect(page.get_by_role('button', name='打开导航', exact=True)).to_be_visible()
                await page.get_by_role('button', name='打开导航', exact=True).click()
                await expect(page.get_by_role('button', name=re.compile('^Codex 兼容性'))).to_have_count(0)
                assert not any('/api/admin/codex-protocol' in url for url in requests)
                status = await page.evaluate("async () => (await fetch('/api/admin/codex-protocol/summary')).status")
                assert status == 403
                assert not errors, errors
            finally:
                await browser.close()
    finally:
        observer.close()
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        listener.close()
