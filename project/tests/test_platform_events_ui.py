"""Real React + SSE + isolated PostgreSQL, with no user runtime side effects."""
import asyncio
import os
import shutil
import socket

import pytest

pytestmark = pytest.mark.browser


async def test_shared_stream_idle_recovery_mobile_logout_and_expiry(app_client, monkeypatch, tmp_path):
    import uvicorn
    from playwright.async_api import async_playwright, expect
    import backend.app as app_module
    import backend.events as events
    from backend.app import create_app
    from backend.db import Database

    candidate = os.getenv('HM_TEST_FRONTEND_DIST')
    if not candidate:
        pytest.skip('HM_TEST_FRONTEND_DIST required')
    shutil.copytree(candidate, tmp_path / 'frontend/dist')
    monkeypatch.setattr(app_module, 'ROOT', tmp_path)
    original, _, actor, password = app_client
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    app = create_app(Database(schema=original.state.db.schema), origin=base, runtime_enabled=False, run_worker=False)
    # Short heartbeat only in the isolated server; frontend liveness timeout is real.
    monkeypatch.setattr(events, 'HEARTBEAT_SECONDS', 1)
    server = uvicorn.Server(uvicorn.Config(app, log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    requests = []
    errors = []
    snapshots = []
    original_snapshot = app.state.devices.authorization_waits
    async def snapshot(actor):
        snapshots.append(actor['id'])
        return await original_snapshot(actor)
    monkeypatch.setattr(app.state.devices, 'authorization_waits', snapshot)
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
                context = await browser.new_context(viewport={'width': 1440, 'height': 900})
                page = await context.new_page()
                page.on('request', lambda req: requests.append(req.url.removeprefix(base)))
                page.on('pageerror', lambda error: errors.append(str(error)))
                await page.route('**/api/codex/*/status', lambda route: route.fulfill(json={
                    'codex': {'running': False, 'initialized': True, 'modelOptions': {'choices': []}}}))
                await page.goto(base)
                await expect(page.get_by_label('用户名', exact=True)).to_be_visible()
                await page.wait_for_timeout(1500)
                assert '/api/events' not in requests  # no background probes at login
                async def sign_in():
                    await page.get_by_label('用户名', exact=True).fill(actor['username'])
                    await page.get_by_label('密码', exact=True).fill(password)
                    await page.get_by_role('button', name='进入工作台', exact=True).click()
                    await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible()
                await sign_in()
                await page.get_by_role('button', name='设置', exact=True).click()
                await page.wait_for_timeout(10500)
                assert requests.count('/api/events') == 1
                assert len(snapshots) == 1  # heartbeat authenticates but never polls waits
                assert '/api/health' not in requests
                assert '/api/devices/authorization-waits' not in requests
                # A failed unrelated API can flag the status; the next valid
                # heartbeat restores it without creating a second stream.
                await page.evaluate("window.dispatchEvent(new Event('platform-connection-lost'))")
                await expect(page.get_by_text('平台已断开', exact=True)).to_be_visible()
                await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible()
                assert requests.count('/api/events') == 1
                await page.set_viewport_size({'width': 390, 'height': 844})
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await context.set_offline(True)
                await expect(page.get_by_text('平台已断开', exact=True)).to_be_visible()
                await context.set_offline(False)
                await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible(timeout=10000)
                assert requests.count('/api/events') == 2
                await page.reload()
                await expect(page.get_by_text('平台已连接', exact=True)).to_be_visible()
                assert requests.count('/api/events') == 3
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.get_by_role('button', name='退出登录', exact=True).click()
                await expect(page.get_by_label('用户名', exact=True)).to_be_visible()
                before = requests.count('/api/events')
                await page.wait_for_timeout(1600)
                assert requests.count('/api/events') == before
                assert app.state.devices.authorization_watchers == {}
                await sign_in()
                # Server-side expiry must clear the page even without a new API call.
                await app.state.db.query("UPDATE sessions SET expires_at=now()-interval '1 second' WHERE user_id=$1", [actor['id']])
                await expect(page.get_by_label('用户名', exact=True)).to_be_visible()
                assert app.state.devices.authorization_watchers == {}
                # A stale cookie receives HTTP 401 before any event body.
                await page.reload()
                await expect(page.get_by_label('用户名', exact=True)).to_be_visible()
                assert errors == []
                assert not any(p in requests for p in ['/api/health', '/api/devices/authorization-waits'])
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await task
