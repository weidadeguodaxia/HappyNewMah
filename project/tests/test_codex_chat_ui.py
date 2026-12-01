"""Real React/auth/API in an isolated schema; deterministic runtime, no vendor calls."""
import asyncio
import json
import socket
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.browser


async def test_codex_ui_stream_refresh_approval_stop_and_mobile(app_client, monkeypatch, tmp_path):
    import os
    import shutil
    import uvicorn
    from playwright.async_api import async_playwright, expect
    from backend.app import create_app
    from backend.db import Database
    from test_codex_chat import configured_codex_model
    if os.getenv('HM_TEST_FRONTEND_DIST'):
        import backend.app as app_module
        shutil.copytree(os.environ['HM_TEST_FRONTEND_DIST'], tmp_path/'frontend/dist')
        monkeypatch.setattr(app_module, 'ROOT', tmp_path)
    original, _, admin, password = app_client
    provider_id, alias = await configured_codex_model(original.state.db, str(admin['id']))
    await original.state.db.query("UPDATE model_providers SET models='[\"ui-only\",\"ui-second\"]'::jsonb WHERE id=$1", [provider_id])
    sessions, runs, projects = {}, {}, {}
    history_requests = []
    fail_history_once = set()
    create_requests, send_requests = [], []
    fail_send_once = set()
    fail_archive_once = set()

    class Runtime:
        async def call(self, payload):
            if payload['op'] == 'codex':
                return {'user_id': str(admin['id']), 'codex': {'running': True, 'version': '0.166.0', 'modelConfigured': True, 'modelAlias': alias, 'modelId': 'ui-only'}}
            assert payload['op'] == 'codex_chat'
            d = payload['chat']; action = d['action']
            result = {'ok': True}
            def session_view(sid, value):
                return {'id': sid, 'title': value['title'], 'messageCount': len(value['messages']), 'source': 'web',
                        'lastRun': next((r for r in reversed(list(runs.values())) if r['sessionId'] == sid), None),
                        'projectId': value['projectId'], 'archived': value.get('status') == 'archived', 'pinned': value.get('pinned', False), 'titleCustom': value.get('titleCustom', False),
                        'workspace': projects[value['projectId']]['workspace'] if value['projectId'] else '/runtime/workspaces/default'}
            if action == 'create_project':
                project = projects.setdefault(d['projectId'], {'id': d['projectId'], 'name': d['name'], 'workspace': '/runtime/workspaces/projects/'+d['projectId'], 'sessionCount': 0})
                result.update(project=project)
            elif action == 'projects':
                result.update(projects=[dict(p,sessionCount=sum(s['projectId'] == p['id'] and s.get('status', 'active') == 'active' for s in sessions.values())) for p in projects.values()], hasMore=False)
            elif action == 'create':
                create_requests.append(d['sessionId'])
                value = sessions.setdefault(d['sessionId'], {'title': '新会话', 'messages': [], 'projectId': d.get('projectId')})
                result.update(sessionId=d['sessionId'], **session_view(d['sessionId'], value))
            elif action == 'list':
                active = next((r for r in runs.values() if r['state'] not in ('completed', 'failed', 'interrupted')), None)
                wanted = 'archived' if d.get('archived') else 'active'
                result.update(sessions=[session_view(s,v) for s,v in reversed(list(sessions.items())) if v.get('status', 'active') == wanted], activeRun=active, hasMore=False)
            elif action in ('pin', 'rename'):
                sid = d['sessionId']
                if action == 'pin': sessions[sid]['pinned'] = d['pinned']
                else: sessions[sid].update(title=d['title'], titleCustom=True)
                result.update(session_view(sid, sessions[sid]))
            elif action in ('archive', 'restore', 'delete'):
                sid = d['sessionId']
                if action == 'archive' and sid in fail_archive_once:
                    fail_archive_once.remove(sid)
                    return {'ok': True, 'user_id': payload['user_id'], 'chat': {'ok': False, 'code': 'CHAT_SESSION_BUSY'}}
                sessions[sid]['status'] = {'archive': 'archived', 'restore': 'active', 'delete': 'deleted'}[action]
                result.update(sessionId=sid, status=sessions[sid]['status'])
            elif action == 'messages':
                sid = d['sessionId']; offset = int(str(d['offset']).replace('older-', ''))
                history_requests.append((sid, offset))
                if sid in fail_history_once and offset:
                    fail_history_once.remove(sid)
                    return {'ok': True, 'user_id': payload['user_id'], 'chat': {'ok': False, 'code': 'CODEX_CHAT_UNAVAILABLE'}}
                await asyncio.sleep(.12)
                value = sessions[sid]
                if 'pages' in value:
                    pages = value['pages']; messages = pages[offset]; next_offset = offset + 1
                    more = next_offset < len(pages)
                else:
                    end = len(value['messages']) - offset
                    messages = value['messages'][max(0, end - 10):end]
                    next_offset = offset + 10; more = end > 10
                result.update(sessionId=sid, messages=messages, hasMore=more, nextOffset=f'older-{next_offset}' if more else 0,
                              lastRun=next((r for r in reversed(list(runs.values())) if r['sessionId'] == sid), None))
            elif action == 'send':
                sid = d['sessionId']; key = d['requestId']
                send_requests.append((sid, key, d['message']))
                if d['message'] == 'STREAM': assert d['model'] == 'ui-second'
                if d['message'] in fail_send_once:
                    fail_send_once.remove(d['message'])
                    return {'ok': True, 'user_id': payload['user_id'], 'chat': {'ok': False, 'code': 'CODEX_CHAT_UNAVAILABLE'}}
                sessions[sid]['title'] = d['message']
                sessions[sid]['messages'].append({'id': key+'-u', 'role': 'user', 'text': d['message']})
                runs[key] = {'requestId': key, 'sessionId': sid, 'turnId': key, 'state': 'running', 'mode': d['message'], 'approval': str(uuid4())}
                if d['message'] == 'INSTANT':
                    runs[key].update(state='completed', reply='即时' * 150)
                    sessions[sid]['messages'].append({'id': key+'-a', 'role': 'assistant', 'text': runs[key]['reply'], 'turnId': key})
                ui_app.state.devices.authorization_changed(admin['id'])
                result.update(runs[key])
            else:
                r = runs[d['requestId']]; result.update(r)
                if action == 'stop':
                    r['state'] = 'interrupted'
                    ui_app.state.devices.authorization_changed(admin['id'])
                if action == 'approve':
                    r['state'] = 'completed'; r['reply'] = 'UI_APPROVAL_' + d['decision'].upper()
                    sessions[r['sessionId']]['messages'].append({'id': d['requestId']+'-a', 'role': 'assistant', 'text': r['reply'], 'turnId': d['requestId']})
                if action == 'poll':
                    await asyncio.sleep(.05)
                    if r['mode'] == 'APPROVE' and r['state'] == 'running':
                        result.update(state='awaiting_approval', approvals=[{'id': r['approval'], 'kind': 'command', 'description': 'echo isolated-ui-only'}], events=[], cursor=d['cursor'], hasMore=False)
                    elif r['mode'] == 'SLOW' and r['state'] == 'running':
                        result.update(events=[], cursor=d['cursor'], hasMore=False)
                    else:
                        if r['state'] == 'running':
                            r['state'] = 'completed'; r['reply'] = ('字😀' * 500 + '结束') if r['mode'] == 'BURST' else 'UI_STREAM_OK'
                            sessions[r['sessionId']]['messages'].append({'id': d['requestId']+'-a', 'role': 'assistant', 'text': r['reply'], 'turnId': d['requestId']})
                        result.update(state=r['state'], events=[{'seq': 1, 'type': 'final', 'text': r.get('reply', ''), 'start': True}] if d['cursor'] == 0 else [], cursor=1, hasMore=False)
            return {'ok': True, 'user_id': payload['user_id'], 'chat': result}

    listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    ui_app = create_app(Database(schema=original.state.db.schema), origin=base,
                        runtime_enabled=True, runtime=Runtime(), run_worker=False)
    server = uvicorn.Server(uvicorn.Config(ui_app, log_level='critical', access_log=False))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        for _ in range(200):
            if server.started: break
            if task.done(): await task
            await asyncio.sleep(.01)
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--no-sandbox'])
            try:
                page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
                errors = []; page.on('pageerror', lambda e: errors.append(str(e)))
                message_http = []
                page.on('request', lambda req: message_http.append((req.url, req.headers.get('accept'))) if '/messages?' in req.url else None)
                status = {'initialized': True, 'running': True, 'modelOptions': {'available': False, 'choices': [], 'selection': None}}
                await page.route('**/api/codex/*/status?view=chat', lambda route: route.fulfill(json={'codex': status}))
                device_deadline = datetime.now(timezone.utc) + timedelta(seconds=45)
                device_cancelled = False
                device_poll_fail = False
                async def authorization_waits(actor):
                    if device_poll_fail:
                        raise RuntimeError('isolated event stream failure')
                    waiting = any(r['mode'] == 'SLOW' and r['state'] == 'running' for r in runs.values())
                    return {'waits': [{'taskId': 'isolated-wait', 'deviceId': 'isolated-device', 'deviceName': '授权测试电脑', 'deadline': device_deadline.isoformat(), 'cancelRequested': device_cancelled}] if waiting else [], 'serverTime': datetime.now(timezone.utc).isoformat()}
                monkeypatch.setattr(ui_app.state.devices, 'authorization_waits', authorization_waits)
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(admin['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await expect(page.get_by_role('alert').filter(has_text='还没有可用的大模型')).to_be_visible()
                await expect(page.get_by_role('button', name='新建会话', exact=True)).to_be_disabled()
                await page.get_by_role('button', name='前往大模型管理', exact=True).click()
                await expect(page.get_by_role('tab', name='大模型管理')).to_have_attribute('aria-selected', 'true')
                status['modelOptions'] = {'available': False, 'choices': [{'model': 'ui-only'}], 'selection': None}
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await expect(page.get_by_role('alert').filter(has_text='尚未为 Codex 应用可用厂商')).to_be_visible()
                await expect(page.get_by_role('button', name='新建会话', exact=True)).to_be_disabled()
                await page.get_by_role('button', name='前往选择 Codex 厂商', exact=True).click()
                await expect(page.get_by_role('heading', name='Codex 运行环境', exact=True)).to_be_visible()
                status['modelOptions'] = {'available': True, 'choices': [{'providerId': provider_id, 'providerName': 'test', 'model': m} for m in ('ui-only', 'ui-second')], 'selection': {'providerId': provider_id, 'model': 'ui-only'}}
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                assert 'default' not in await page.locator('main').inner_text()
                input = page.get_by_label('消息内容', exact=True)
                await expect(input).to_be_enabled()
                await page.get_by_role('button', name='读懂一个项目', exact=False).click()
                await expect(input).to_have_value('帮我梳理这个项目的代码结构和主要页面。')
                assert len(sessions) == 0
                # Opening a blank conversation is local, even on rapid clicks,
                # and leaves both the draft and server-side history intact.
                await page.get_by_role('button', name='新建会话', exact=True).evaluate('(el) => { for (let i=0; i<6; i++) el.click(); }')
                await expect(input).to_have_value('帮我梳理这个项目的代码结构和主要页面。')
                await expect(page.locator('.chat-demo-session')).to_have_count(0)
                assert create_requests == []
                await page.reload()
                await expect(input).to_be_enabled()
                assert len(sessions) == 0
                await page.get_by_label('聊天大模型', exact=True).select_option('ui-second')
                await input.fill('STREAM')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_STREAM_OK')).to_be_visible()
                await page.reload()
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_STREAM_OK')).to_be_visible()
                await page.get_by_label('搜索会话', exact=True).fill('DOES_NOT_EXIST')
                await expect(page.locator('.chat-demo-session')).to_have_count(0)
                await page.get_by_label('搜索会话', exact=True).fill('STREAM')
                await expect(page.locator('.chat-demo-session')).to_have_count(1)
                await page.get_by_label('搜索会话', exact=True).fill('')
                # A completed backend burst is buffered and displayed over
                # frames; a concurrent history notification must not jump to
                # the saved full reply before playback is finished.
                await input.fill('BURST')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.get_by_text('正在显示回复…').first).to_be_visible()
                assert await input.is_disabled()
                await asyncio.sleep(.2)
                burst = page.locator('.chat-demo-message.assistant .chat-demo-bubble').last
                partial = await burst.inner_text()
                assert '字' in partial and len(partial) < 1002 and '\ufffd' not in partial
                ui_app.state.history_updates.notify(str(admin['id']))
                await asyncio.sleep(.2)
                partial = await burst.inner_text()
                assert '字' in partial and len(partial) < 1002 and '\ufffd' not in partial
                await expect(burst).to_have_text('字😀' * 500 + '结束', timeout=10000)
                await expect(input).to_be_enabled()
                # A task can already be completed in the send response.
                await input.fill('INSTANT')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.get_by_text('正在显示回复…').first).to_be_visible()
                await asyncio.sleep(.15)
                instant = page.locator('.chat-demo-message.assistant .chat-demo-bubble').last
                assert len(await instant.inner_text()) < 300
                await expect(instant).to_have_text('即时' * 150, timeout=10000)
                await expect(input).to_be_enabled()
                await input.fill('APPROVE')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.get_by_role('region', name='Codex 操作审批')).to_be_visible()
                await page.set_viewport_size({'width': 390, 'height': 844})
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await expect(page.get_by_role('button', name='允许本次操作', exact=True)).to_be_enabled()
                await page.get_by_role('button', name='拒绝操作', exact=True).click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_APPROVAL_DECLINE')).to_be_visible()
                await input.fill('SLOW')
                await page.get_by_role('button', name='发送', exact=True).click()
                waiting = page.get_by_role('region', name='电脑端授权等待')
                await expect(waiting).to_be_visible()
                await expect(waiting).to_contain_text('授权测试电脑')
                await expect(waiting).to_contain_text('从请求发起起最多等待 1 分钟')
                assert await waiting.get_by_role('button').count() == 0
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.set_viewport_size({'width': 1440, 'height': 1000})
                await expect(waiting).to_be_visible()
                device_poll_fail = True
                ui_app.state.devices.authorization_changed(admin['id'])
                await expect(waiting).to_contain_text('暂时无法读取授权状态')
                device_poll_fail = False
                device_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
                ui_app.state.devices.authorization_changed(admin['id'])
                await expect(waiting).to_contain_text("授权期限已到，正在核对电脑端结果")
                await expect(waiting).not_to_contain_text("已请求取消")
                device_cancelled = True
                ui_app.state.devices.authorization_changed(admin['id'])
                await expect(waiting).to_contain_text('已请求取消，正在核对电脑端结果')
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_role('button', name='停止生成', exact=True).click()
                await expect(waiting).not_to_be_visible()
                await page.get_by_role('button', name='查看工作空间状态，点击刷新').focus()
                await expect(page.get_by_role('tooltip').filter(has_text='回复已停止')).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert len(sessions) == 1 and next(iter(sessions.values()))['projectId'] is None
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.keyboard.press('Escape')
                await expect(page.get_by_role('button', name='打开会话列表', exact=True)).to_be_focused()
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.get_by_role('button', name='新建项目', exact=True).click()
                await expect(page.get_by_role('dialog')).to_be_visible()
                await expect(page.get_by_role('button', name='创建项目', exact=True)).to_be_disabled()
                await page.get_by_label('项目名称', exact=True).fill('UI 项目')
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button', name='创建项目', exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                await expect(page.locator('.chat-demo-main header strong')).to_have_text('UI 项目')
                await page.reload()
                await expect(page.locator('.chat-demo-main header strong')).to_have_text('UI 项目')
                await expect(page.get_by_role('heading', name='开始UI 项目的对话', exact=True)).to_be_visible()
                await expect(page.locator('.chat-demo-bubble')).to_have_count(0)
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.get_by_role('button', name='在UI 项目中新建会话', exact=True).evaluate('(el) => { for (let i=0; i<6; i++) el.click(); }')
                await expect(page.locator('.chat-demo-list[aria-label="UI 项目的会话历史"] .chat-demo-session')).to_have_count(0)
                assert len(sessions) == 1 and len(create_requests) == 1
                await input.fill('PROJECT_ONE')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_STREAM_OK')).to_be_visible()
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.get_by_role('button', name='在UI 项目中新建会话', exact=True).click()
                await expect(input).to_be_enabled()
                assert len(sessions) == 2 and len(create_requests) == 2
                await input.fill('PROJECT_TWO')
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.locator('.chat-demo-session').filter(has_text='PROJECT_TWO')).to_have_count(1)
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_STREAM_OK')).to_be_visible()
                await page.reload()
                await expect(page.locator('.chat-demo-main header strong')).to_have_text('UI 项目')
                await expect(page.locator('.chat-demo-bubble').filter(has_text='PROJECT_TWO')).to_be_visible()
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.get_by_label('聊天历史列表').locator('.chat-demo-session').first.click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_APPROVAL_DECLINE')).to_be_visible()
                assert 'default' not in await page.locator('main').inner_text()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert errors == []
                assert len(sessions) == 3 and len(runs) == 7 and len(projects) == 1
                assert sum(s['projectId'] == next(iter(projects)) for s in sessions.values()) == 2

                # Legacy empty records remain visible. A rejected first send can
                # reuse its session and request after clicking New again.
                empty_sid = str(uuid4())
                sessions[empty_sid] = {'title': '新会话', 'messages': [], 'projectId': None}
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.reload()
                await expect(input).to_be_enabled()
                await expect(page.locator('.chat-demo-session').filter(has_text='新会话')).to_have_count(1)
                await page.get_by_role('button', name='新建会话', exact=True).click()
                await input.fill('RETRY_FIRST_MESSAGE')
                fail_send_once.add('RETRY_FIRST_MESSAGE')
                await page.get_by_role('button', name='发送', exact=True).click()
                await page.get_by_role('button', name='查看工作空间状态，点击刷新').focus()
                await expect(page.get_by_role('tooltip').filter(has_text='暂时无法连接')).to_be_visible()
                await expect(input).to_be_enabled()
                before = len(create_requests)
                await page.get_by_role('button', name='新建会话', exact=True).evaluate('(el) => { for (let i=0; i<6; i++) el.click(); }')
                await expect(input).to_have_value('RETRY_FIRST_MESSAGE')
                await expect(page.locator('.chat-demo-session').filter(has_text='新会话')).to_have_count(1)
                await page.get_by_role('button', name='发送', exact=True).click()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='UI_STREAM_OK')).to_be_visible()
                await expect(page.locator('.chat-demo-session').filter(has_text='RETRY_FIRST_MESSAGE')).to_have_count(1)
                attempts = [r for r in send_requests if r[2] == 'RETRY_FIRST_MESSAGE']
                assert len(attempts) == 2 and attempts[0] == attempts[1]
                assert attempts[0][0] == empty_sid and len(create_requests) == before
                assert errors == []

                # Pin, rename, archive, restore and delete through the new controls.
                project_two = next(sid for sid, value in sessions.items() if value['title'] == 'PROJECT_TWO')
                assert await page.evaluate('''() => {
                    const sidebar = document.querySelector('.chat-demo-sidebar');
                    const list = sidebar.querySelector('.chat-demo-assistants');
                    const button = sidebar.querySelector('.workspace-archive-toggle');
                    const before = button.getBoundingClientRect();
                    list.scrollTop = list.scrollHeight;
                    const after = button.getBoundingClientRect();
                    return list.nextElementSibling === button && before.y === after.y && sidebar.getBoundingClientRect().bottom - after.bottom < 45;
                }''')
                await page.locator('.codex-project-toggle').filter(has_text='UI 项目').click()
                await page.get_by_role('button', name='置顶：PROJECT_TWO', exact=True).click()
                await expect(page.get_by_role('button', name='取消置顶：PROJECT_TWO', exact=True)).to_be_visible()
                await page.locator('.chat-demo-session').filter(has_text='PROJECT_TWO').click(button='right')
                await page.get_by_role('menuitem', name='重命名').click()
                await page.get_by_label('会话名称').fill('PROJECT_RENAMED')
                await page.get_by_role('button', name='保存', exact=True).click()
                await expect(page.get_by_role('button', name='取消置顶：PROJECT_RENAMED', exact=True)).to_be_visible()
                await page.reload()
                await expect(page.get_by_role('button', name='取消置顶：PROJECT_RENAMED', exact=True)).to_be_visible()
                fail_archive_once.add(project_two)
                await page.get_by_role('button', name='归档：PROJECT_RENAMED', exact=True).click()
                await page.get_by_role('button', name='查看工作空间状态，点击刷新').focus()
                await expect(page.get_by_role('tooltip').filter(has_text='运行中或待核对')).to_be_visible()
                assert sessions[project_two].get('status', 'active') == 'active'
                await page.get_by_role('button', name='归档：PROJECT_RENAMED', exact=True).click()
                await expect(page.get_by_role('button', name='归档：PROJECT_RENAMED', exact=True)).to_have_count(0)
                await page.get_by_role('button', name='已归档会话', exact=True).click()
                await page.locator('.chat-demo-session').filter(has_text='PROJECT_RENAMED').click()
                await expect(input).to_be_disabled()
                await expect(page.locator('.chat-demo-bubble').filter(has_text='PROJECT_TWO')).to_be_visible()
                await page.reload()
                await page.get_by_role('button', name='已归档会话', exact=True).click()
                await page.get_by_role('button', name='恢复：PROJECT_RENAMED', exact=True).click()
                await page.get_by_role('button', name='返回当前会话', exact=True).click()
                await expect(page.get_by_role('button', name='取消置顶：PROJECT_RENAMED', exact=True)).to_be_visible()

                # Mobile actions close the history sheet. Deletion requires a
                # second click; cancel preserves messages, confirmed deletion
                # survives refresh and leaves sibling project sessions intact.
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                assert await page.evaluate('''() => {
                    const sidebar = document.querySelector('.chat-demo-sidebar');
                    const list = sidebar.querySelector('.chat-demo-assistants');
                    const button = sidebar.querySelector('.workspace-archive-toggle');
                    const before = button.getBoundingClientRect();
                    list.scrollTop = list.scrollHeight;
                    const after = button.getBoundingClientRect();
                    return list.nextElementSibling === button && before.y === after.y && sidebar.getBoundingClientRect().bottom - after.bottom < 45;
                }''')
                await page.locator('.chat-demo-session').filter(has_text='PROJECT_RENAMED').evaluate('''el => {
                    const r = el.getBoundingClientRect();
                    const touch = new Touch({identifier: 1, target: el, clientX: r.left + 15, clientY: r.top + 15});
                    el.dispatchEvent(new TouchEvent('touchstart', {bubbles: true, touches: [touch], targetTouches: [touch], changedTouches: [touch]}));
                }''')
                await expect(page.get_by_role('menuitem', name='永久删除')).to_be_visible()
                await page.get_by_role('menuitem', name='永久删除').click()
                await expect(page.get_by_role('dialog', name='永久删除会话？')).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                await page.get_by_role('button', name='取消', exact=True).click()
                assert sessions[project_two]['status'] == 'active'
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await page.locator('.chat-demo-session').filter(has_text='PROJECT_RENAMED').click(button='right')
                await page.get_by_role('menuitem', name='永久删除').click()
                await page.get_by_role('button', name='确认删除', exact=True).click()
                await expect(page.get_by_role('dialog')).not_to_be_visible()
                assert sessions[project_two]['status'] == 'deleted'
                await page.reload()
                await page.get_by_role('button', name='打开会话列表', exact=True).click()
                await expect(page.get_by_role('button', name='归档：PROJECT_RENAMED', exact=True)).to_have_count(0)
                await expect(page.get_by_role('button', name='归档：PROJECT_ONE', exact=True)).to_be_visible()
                await page.keyboard.press('Escape')
                assert errors == []

                # Start at the newest ten; scroll prepends without moving the
                # visible message, and a tail refresh keeps all earlier pages.
                sid = str(uuid4())
                sessions[sid] = {'title': 'PAGED_HISTORY', 'projectId': None, 'messages': [
                    {'id': f'history-{i}', 'role': 'user' if i % 2 == 0 else 'assistant',
                     'text': f'HISTORY_{i}\n' + '\n'.join(['History body'] * 5)} for i in range(60)]}
                await page.set_viewport_size({'width': 1440, 'height': 900})
                await page.evaluate('(value) => sessionStorage.setItem(value.key, JSON.stringify(value.context))',
                                    {'key': f'codex-chat:{admin["id"]}', 'context': {'sessionId': sid, 'projectId': None}})
                await page.reload()
                bubbles = page.locator('.chat-demo-message')
                pane = page.locator('.chat-demo-messages')
                await expect(bubbles).to_have_count(10)
                await expect(page.get_by_role('button', name='更早的消息', exact=True)).to_have_count(0)
                assert await pane.evaluate('(el) => el.scrollTop > 160')
                await pane.evaluate('(el) => { el.scrollTop = 0; }')
                anchor_top = await page.locator('[data-message-id="history-50"]').evaluate('(el) => el.getBoundingClientRect().top')
                await expect(bubbles).to_have_count(20)
                assert abs(await page.locator('[data-message-id="history-50"]').evaluate('(el) => el.getBoundingClientRect().top') - anchor_top) < 2
                saved_top = await pane.evaluate('(el) => el.scrollTop')
                await page.wait_for_timeout(10500)
                await expect(bubbles).to_have_count(20)
                assert abs(await pane.evaluate('(el) => el.scrollTop') - saved_top) < 2
                assert [offset for identity, offset in history_requests if identity == sid and offset] == [10]
                assert [offset for identity, offset in history_requests if identity == sid and not offset] == [0]
                tail_requests = [(url, accept) for url, accept in message_http if f'/{sid}/messages?' in url and 'follow=true' in url]
                assert len(tail_requests) == 1 and tail_requests[0][1] == 'text/event-stream'
                # Committed task/history changes update the same stream and
                # retain both older pages and the reader's position.
                sessions[sid]['messages'][-1]['text'] = 'HISTORY_PUSH_SSE'
                ui_app.state.history_updates.notify(admin['id'])
                await expect(page.get_by_text('HISTORY_PUSH_SSE', exact=True)).to_be_attached()
                await expect(bubbles).to_have_count(20)
                assert abs(await pane.evaluate('(el) => el.scrollTop') - saved_top) < 2
                assert len([url for url, _ in message_http if f'/{sid}/messages?' in url and 'follow=true' in url]) == 1
                # Reconnect only reads history; it cannot resend user work.
                sends_before = len(send_requests)
                await page.context.set_offline(True)
                await page.wait_for_timeout(200)
                sessions[sid]['messages'][-1]['text'] = 'HISTORY_RECONNECTED_SSE'
                ui_app.state.history_updates.notify(admin['id'])
                await page.context.set_offline(False)
                await expect(page.get_by_text('HISTORY_RECONNECTED_SSE', exact=True)).to_be_attached(timeout=45000)
                await expect(bubbles).to_have_count(20)
                assert len(send_requests) == sends_before

                # Tool-heavy native history: stream across hidden pages on
                # one connection, even while viewport observers are firing.
                tools_sid = str(uuid4())
                tool_new = [{'id': 'tool-newest', 'role': 'assistant', 'text': 'TOOL_HISTORY_NEWEST'}]
                tool_old = [{'id': f'tool-old-{i}', 'role': 'user', 'text': f'TOOL_OLDER_{i}\n' + '\n'.join(['Body'] * 5)} for i in range(10)]
                sessions[tools_sid] = {'title': 'TOOL_HISTORY', 'projectId': None,
                    'messages': tool_old + tool_new, 'pages': [tool_new] + [[] for _ in range(12)] + [tool_old]}
                await page.evaluate('(value) => sessionStorage.setItem(value.key, JSON.stringify(value.context))',
                    {'key': f'codex-chat:{admin["id"]}', 'context': {'sessionId': tools_sid, 'projectId': None}})
                await page.reload()
                await expect(page.get_by_text('TOOL_HISTORY_NEWEST', exact=True)).to_be_attached()
                for width in [390, 414, 390]:
                    await page.set_viewport_size({'width': width, 'height': 844})
                    await pane.evaluate('(el) => { el.scrollTop = 0; }')
                await expect(bubbles).to_have_count(11, timeout=10000)
                await page.wait_for_timeout(300)
                tool_http = [(url, accept) for url, accept in message_http if f'/{tools_sid}/messages?' in url]
                assert len(tool_http) == 1 and 'follow=true' in tool_http[0][0] and 'batch=true' in tool_http[0][0]
                assert [offset for identity, offset in history_requests if identity == tools_sid] == list(range(14))
                assert len(set(await bubbles.evaluate_all('(els) => els.map(el => el.dataset.messageId)'))) == 11

                # A short page followed by an empty native page must continue
                # loading automatically, including after a temporary failure.
                short_sid = str(uuid4())
                short = [{'id': 'short-newest', 'role': 'assistant', 'text': 'NEWEST'}]
                older = [{'id': f'short-{i}', 'role': 'user', 'text': f'OLDER_{i}\n' + '\n'.join(['Older body'] * 5)} for i in range(10)]
                sessions[short_sid] = {'title': 'SHORT_HISTORY', 'projectId': None,
                                       'messages': older + short, 'pages': [short, [], older]}
                fail_history_once.add(short_sid)
                await page.set_viewport_size({'width': 390, 'height': 844})
                await page.evaluate('(value) => sessionStorage.setItem(value.key, JSON.stringify(value.context))',
                                    {'key': f'codex-chat:{admin["id"]}', 'context': {'sessionId': short_sid, 'projectId': None}})
                await page.reload()
                await expect(bubbles).to_have_count(11, timeout=10000)
                assert [offset for identity, offset in history_requests if identity == short_sid and offset] == [1, 1, 2]
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert errors == []

                # A failed turn remains visible after refresh on desktop and mobile.
                failure_sid, failure_run = str(uuid4()), str(uuid4())
                sessions[failure_sid] = {'title': 'FAILED_TURN', 'projectId': None,
                    'messages': [{'id': 'failed-user', 'role': 'user', 'text': '生成配图'}]}
                runs[failure_run] = {'requestId': failure_run, 'sessionId': failure_sid, 'turnId': failure_run,
                    'state': 'failed', 'error': {'code': 'CODEX_IMAGE_COMPLEXITY_UNSUPPORTED', 'message': '生图模型不支持本次思考等级。'}}
                for size in [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}]:
                    await page.set_viewport_size(size)
                    await page.evaluate('(value) => sessionStorage.setItem(value.key, JSON.stringify(value.context))',
                                        {'key': f'codex-chat:{admin["id"]}', 'context': {'sessionId': failure_sid, 'projectId': None}})
                    await page.reload()
                    await expect(page.get_by_role('alert').filter(has_text='生图模型不支持本次思考等级。')).to_be_visible()
                    info = page.get_by_role('button', name='查看错误明细', exact=True)
                    await info.click()
                    details = page.get_by_role('dialog', name='错误明细', exact=True)
                    await expect(details).to_be_visible()
                    for value in ['生图模型不支持本次思考等级。', 'CODEX_IMAGE_COMPLEXITY_UNSUPPORTED', failure_run, failure_sid, '未保存底层服务的原始响应']:
                        await expect(details).to_contain_text(value)
                    assert await details.evaluate('(el) => el.scrollWidth <= el.clientWidth')
                    assert await details.evaluate('(el) => { const r = el.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight; }')
                    await page.screenshot(path=str(tmp_path/f'chat-error-details-{size["width"]}.png'))
                    await page.keyboard.press('Escape')
                    await expect(details).not_to_be_visible()
                    await expect(info).to_be_focused()
                    await info.click()
                    await details.get_by_role('button', name='关闭', exact=True).click()
                    await expect(details).not_to_be_visible()
                    await expect(info).to_be_focused()
                    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        listener.close()
