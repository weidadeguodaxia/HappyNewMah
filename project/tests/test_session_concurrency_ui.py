"""Real React/auth/API; local runtime holds multiple turns without vendor calls."""
import asyncio
import os
import shutil
import socket

import pytest

pytestmark = pytest.mark.browser


async def test_parallel_chat_switch_refresh_limit_and_release(app_client, monkeypatch, tmp_path):
    import uvicorn
    from playwright.async_api import async_playwright, expect
    from backend.app import create_app
    from backend.db import Database
    from test_codex_chat import configured_codex_model
    if os.getenv('HM_TEST_FRONTEND_DIST'):
        import backend.app as app_module
        shutil.copytree(os.environ['HM_TEST_FRONTEND_DIST'], tmp_path/'frontend/dist')
        monkeypatch.setattr(app_module, 'ROOT', tmp_path)
    original, _, actor, password = app_client
    owner = str(actor['id'])
    provider, alias = await configured_codex_model(original.state.db, owner)
    await original.state.db.query("UPDATE users SET role='user' WHERE id=$1", [owner])
    sessions, runs = {}, {}
    def latest(sid):
        return next((r for r in reversed(list(runs.values())) if r['sessionId'] == sid), None)
    def view(sid, value):
        return dict(id=sid, title=value['title'], messageCount=len(value['messages']),
                    source='native', projectId=None, lastRun=latest(sid))
    class Runtime:
        async def call(self, payload):
            if payload['op'] == 'codex':
                return {'user_id': owner, 'codex': {'running': True, 'version': '0.166.0',
                    'modelConfigured': True, 'modelAlias': alias, 'modelId': 'ui-only'}}
            data = payload['chat']; action = data['action']; result = {'ok': True}
            active = [r for r in runs.values() if r['state'] in ('running', 'reconciliation_required')]
            if action == 'projects': result.update(projects=[], hasMore=False)
            elif action == 'list':
                result.update(sessions=[view(sid, v) for sid, v in sessions.items()],
                              activeRuns=active, activeRun=active[-1] if active else None, hasMore=False)
            elif action == 'create':
                sid = data['sessionId']; value = sessions.setdefault(sid, {'title': '新会话', 'messages': []})
                result.update(view(sid, value))
            elif action == 'send':
                if len(active) >= data['maxConcurrentSessions']:
                    result = {'ok': False, 'code': 'CHAT_CONCURRENCY_LIMIT'}
                else:
                    sid = data['sessionId']; key = data['requestId']
                    sessions[sid]['title'] = data['message']
                    sessions[sid]['messages'].append(dict(id=key+'-u', role='user', text=data['message']))
                    runs[key] = dict(requestId=key, sessionId=sid, state='running')
                    result.update(runs[key])
            elif action == 'messages':
                sid = data['sessionId']
                result.update(sessionId=sid, messages=sessions[sid]['messages'], lastRun=latest(sid), hasMore=False, nextOffset=0)
            elif action == 'poll':
                result.update(runs[data['requestId']], events=[], cursor=0, hasMore=False)
            elif action == 'stop':
                runs[data['requestId']]['state'] = 'interrupted'; result.update(runs[data['requestId']])
            else: raise AssertionError(action)
            return {'user_id': owner, 'chat': result}
    listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    app = create_app(Database(schema=original.state.db.schema), origin=base,
                     runtime_enabled=True, runtime=Runtime(), run_worker=False)
    server = uvicorn.Server(uvicorn.Config(app, log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started: break
            if task.done(): await task
            await asyncio.sleep(.01)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
                errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
                status = {'initialized': True, 'running': True, 'modelOptions': {'available': True,
                    'choices': [{'providerId': provider, 'model': 'ui-only'}],
                    'selection': {'providerId': provider, 'model': 'ui-only'}}}
                await page.route('**/api/codex/*/status', lambda route: route.fulfill(json={'codex': status}))
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(actor['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                composer = page.get_by_role('textbox', name='消息内容')
                first_response = asyncio.Event()
                release_response = asyncio.Event()
                response_delivered = asyncio.Event()
                async def delay_first_send(route):
                    if route.request.method == 'POST' and not first_response.is_set():
                        response = await route.fetch()
                        first_response.set()
                        await release_response.wait()
                        await route.fulfill(response=response)
                        response_delivered.set()
                    else:
                        await route.continue_()
                await page.route('**/chat/sessions/*/runs?*', delay_first_send)
                for index in range(3):
                    if index: await page.get_by_role('button', name='新建会话', exact=True).click()
                    await expect(composer).to_be_enabled()
                    await composer.fill(f'WORK {index}')
                    await page.get_by_role('button', name='发送', exact=True).click()
                    await expect(page.get_by_role('button', name='停止生成', exact=True)).to_be_visible()
                    if index == 0:
                        await asyncio.wait_for(first_response.wait(), 5)
                        await page.get_by_role('button', name='新建会话', exact=True).click()
                        await expect(composer).to_be_enabled()
                        await composer.fill('保留另一个会话的草稿')
                        release_response.set()
                        await asyncio.wait_for(response_delivered.wait(), 5)
                        await expect(page.locator('.chat-demo-session').filter(has_text='WORK 0')).to_be_visible()
                        await expect(composer).to_have_value('保留另一个会话的草稿')
                for _ in range(100):
                    if len([r for r in runs.values() if r['state'] == 'running']) == 3: break
                    await asyncio.sleep(.02)
                assert len([r for r in runs.values() if r['state'] == 'running']) == 3
                await page.get_by_role('button', name='新建会话', exact=True).click()
                await expect(composer).to_be_enabled()
                await composer.fill('WORK 3')
                async with page.expect_response(lambda response: response.url.split('?')[0].endswith('/runs') and response.request.method == 'POST') as pending:
                    await page.get_by_role('button', name='发送', exact=True).click()
                assert (await pending.value).status == 409
                assert len(sessions) == 4  # Opening history is unrestricted.
                next(iter(runs.values()))['state'] = 'completed'
                async with page.expect_response(lambda response: response.url.split('?')[0].endswith('/runs') and response.request.method == 'POST') as pending:
                    await page.get_by_role('button', name='发送', exact=True).click()
                assert (await pending.value).status == 200
                assert len([r for r in runs.values() if r['state'] == 'running']) == 3
                await page.reload()
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await expect(page.get_by_role('button', name='停止生成', exact=True)).to_be_visible()
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.locator('.chat-demo-session').filter(has_text='WORK 1').click()
                await expect(page.get_by_role('button', name='停止生成', exact=True)).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button', name='停止生成', exact=True).click()
                await expect(composer).to_be_enabled()
                # An open Web page must clear the stale warning on the exact
                # request's next history snapshot, without another user send.
                await composer.fill('RECOVERY')
                async with page.expect_response(lambda r: r.url.split('?')[0].endswith('/runs') and r.request.method == 'POST') as sent:
                    await page.get_by_role('button', name='发送', exact=True).click()
                assert (await sent.value).status == 200
                recovery = next(reversed(runs.values()))
                assert sessions[recovery['sessionId']]['title'] == 'RECOVERY'
                recovery['state'] = 'reconciliation_required'
                detail = page.locator('#codex-status-detail')
                await expect(detail).to_contain_text('正在核对这次任务')
                before = len(runs)
                recovery['state'] = 'completed'
                app.state.history_updates.notify(owner)
                await expect(detail).not_to_contain_text('正在核对这次任务')
                await expect(composer).to_be_enabled()
                assert len(runs) == before
                assert not errors
            finally: await browser.close()
    finally:
        for run in runs.values(): run['state'] = 'completed'
        server.should_exit = True
        await asyncio.wait_for(task, 10)
