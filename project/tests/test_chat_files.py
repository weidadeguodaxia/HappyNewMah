import base64
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from deployment.codex.chat_contract import validate

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def files(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader('chat_files_helper', str(ROOT/'codex/bin/hnm-chat-files'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec); loader.exec_module(module)
    workspace = tmp_path/'workspaces'; workspace.mkdir()
    project = workspace/'project'; project.mkdir()
    temp = tmp_path/'temp'; temp.mkdir()
    monkeypatch.setattr(module, 'ROOTS', (str(workspace), str(temp)))
    monkeypatch.setattr(module, 'WORKSPACES', str(workspace))
    monkeypatch.setattr(module, 'STATE', tmp_path/'state.sqlite')
    monkeypatch.setattr(module, 'JOURNAL', tmp_path/'web-chat.sqlite3')
    sid = str(uuid4())
    with sqlite3.connect(module.STATE) as db:
        db.execute('CREATE TABLE threads(id TEXT, cwd TEXT)')
        db.execute('INSERT INTO threads VALUES(?,?)', (sid, str(project)))
    with sqlite3.connect(module.JOURNAL) as db:
        db.execute('CREATE TABLE sessions(id TEXT, native TEXT, status TEXT, project TEXT, managed INTEGER)')
        db.execute('INSERT INTO sessions VALUES(?,?,?,?,?)', (str(uuid4()), sid, 'active', 'project', 1))
    payload = {'action': 'file', 'sessionId': sid, 'path': '.', 'start': 0, 'length': 0, 'revision': ''}
    return module, project, temp, payload


def test_container_reads_project_and_temp_with_bounded_chunks(files):
    module, project, temp, payload = files
    (project/'音频.wav').write_bytes(b'RIFF' + b'x' * 300000)
    meta = module.handle({**payload, 'path': '音频.wav'})
    assert meta['ok'] and meta['size'] == 300004
    request = {**payload, 'path': '音频.wav', 'start': 4, 'length': 131072, 'revision': meta['revision']}
    validate(request)
    result = module.handle(request)
    assert base64.b64decode(result['data']) == b'x' * 131072
    assert len(json.dumps({'ok': True, 'user_id': str(uuid4()), 'chat': result})) < 262144
    (temp/'output.txt').write_text('hello')
    assert module.handle({**payload, 'path': str(temp/'output.txt')})['ok']
    (project/'音频.wav').write_bytes(b'changed')
    assert module.handle(request)['code'] == 'CHAT_FILE_CHANGED'
    assert module.handle({**payload, 'sessionId': str(uuid4())})['code'] == 'CHAT_NOT_FOUND'
    assert module.handle({**payload, 'path': 'missing'})['code'] == 'CHAT_FILE_NOT_FOUND'


def test_no_traversal_symlinks_special_files_or_credentials(files):
    module, project, temp, payload = files
    (project/'safe.txt').write_text('safe')
    (project/'link').symlink_to(project/'safe.txt')
    (project/'directory-link').symlink_to(temp, target_is_directory=True)
    (project/'.env').write_text('secret')
    os.mkfifo(project/'pipe')
    for path in ['../project/safe.txt', '/etc/passwd', 'link', 'directory-link/file', 'pipe', '.env', '.git/config', '.codex/auth.json']:
        assert module.handle({**payload, 'path': path})['code'] == 'CHAT_FILE_FORBIDDEN', path
    directory = module.handle(payload)
    assert directory['entries'] == [{'name': 'safe.txt', 'directory': False}]
    for field, value in [('start', -1), ('length', 131073), ('length', True), ('sessionId', '../other')]:
        with pytest.raises(ValueError): validate({**payload, field: value})
        assert not module.handle({**payload, field: value})['ok']


def test_directory_listing_is_bounded(files):
    module, project, _, payload = files
    for i in range(501): (project/str(i)).touch()
    assert module.handle(payload)['code'] == 'CHAT_DIRECTORY_TOO_LARGE'


def test_deleted_sessions_and_changed_project_binding_are_rejected(files):
    module, project, _, payload = files
    (project/'a.txt').write_text('content')
    with sqlite3.connect(module.JOURNAL) as db:
        db.execute("UPDATE sessions SET project='other'")
    assert module.handle(payload)['code'] == 'CODEX_THREAD_BINDING_CHANGED'
    with sqlite3.connect(module.JOURNAL) as db:
        db.execute("UPDATE sessions SET project='project',status='deleted'")
    assert module.handle(payload)['code'] == 'CHAT_NOT_FOUND'


async def test_authenticated_file_api_ranges_directories_and_isolation(app_client, files):
    app, client, admin, password = app_client
    module, project, temp, payload = files
    data = b'RIFF' + b'x' * 300000
    (project/'sample.wav').write_bytes(data)
    (project/'index.html').write_text('<script>alert(document.cookie)</script>')
    (project/'<img src=x onerror=alert(1)>').write_text('safe name')
    (temp/'temp.txt').write_text('temporary')
    class Runtime:
        async def call(self, request):
            assert request['user_id'] == str(admin['id'])
            validate(request['chat'])
            return {'ok': True, 'user_id': request['user_id'], 'chat': module.handle(request['chat'])}
    app.state.worker.runtime = Runtime()
    base = f"/api/codex/{admin['id']}/chat/sessions/{payload['sessionId']}/files"
    assert (await client.get(base, params={'path': 'sample.wav'})).status_code == 401
    await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': admin['username'], 'password': password})
    response = await client.get(base, params={'path': 'sample.wav'})
    assert response.status_code == 200 and response.content == data
    assert response.headers['content-type'] == 'audio/wav'
    assert response.headers['cache-control'] == 'no-store'
    for value, start, end in [('bytes=0-3', 0, 3), ('bytes=4-', 4, len(data)-1), ('bytes=-10', len(data)-10, len(data)-1)]:
        response = await client.get(base, params={'path': 'sample.wav'}, headers={'Range': value})
        assert response.status_code == 206 and response.content == data[start:end+1]
        assert response.headers['content-range'] == f'bytes {start}-{end}/{len(data)}'
    for value in ['bytes=900000-', 'bytes=10-2', 'bytes=-0', 'bytes=0-1,5-6', 'invalid']:
        assert (await client.get(base, params={'path': 'sample.wav'}, headers={'Range': value})).status_code == 416
    response = await client.head(base, params={'path': 'sample.wav'})
    assert response.status_code == 200 and response.content == b'' and int(response.headers['content-length']) == len(data)
    response = await client.get(base, params={'path': '.'})
    assert response.status_code == 200 and 'sample.wav' in response.text
    assert '<img src=x' not in response.text and '&lt;img' in response.text
    response = await client.get(base, params={'path': 'index.html'})
    assert response.headers['content-disposition'].startswith('attachment;')
    assert (await client.get(base, params={'path': str(temp/'temp.txt')})).content == b'temporary'
    assert (await client.get(base, params={'path': 'missing.wav'})).status_code == 404
    assert (await client.get(base, params={'path': '/etc/passwd'})).status_code == 403
    # Ordinary account cannot use another owner's container, even with a known thread/path.
    db = app.state.db
    await db.query("INSERT INTO users(username,display_name,password_hash,group_id) SELECT 'file_other','Other',password_hash,group_id FROM users WHERE id=$1", [admin['id']])
    await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'file_other', 'password': password})
    assert (await client.get(base, params={'path': 'sample.wav'})).status_code == 403


@pytest.mark.browser
async def test_browser_old_links_audio_and_directory_desktop_mobile(app_client, files):
    import asyncio
    import socket
    import wave
    import uvicorn
    from playwright.async_api import async_playwright, expect
    from backend.app import create_app
    from backend.db import Database
    original, _, admin, password = app_client
    module, project, temp, payload = files
    directory = project/'public/music-demos'; directory.mkdir(parents=True)
    with wave.open(str(directory/'sample.wav'), 'wb') as audio:
        audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(16000)
        audio.writeframes(b'\0\0' * 16000 * 4)
    (temp/'temporary.txt').write_text('temporary file')
    sid = payload['sessionId']
    message = '[试听](public/music-demos/sample.wav) · [目录](public/music-demos/) · [临时文件](sandbox:' + str(temp/'temporary.txt') + ') · [无效链接](javascript:alert)'
    class Runtime:
        async def call(self, request):
            d = request['chat']
            if d['action'] == 'file': result = module.handle(d)
            elif d['action'] == 'projects': result = {'ok': True, 'projects': [], 'hasMore': False}
            elif d['action'] == 'list':
                result = {'ok': True, 'sessions': [{'id': sid, 'title': '配乐试听', 'messageCount': 1, 'source': 'web',
                          'projectId': None, 'workspace': str(project), 'lastRun': None}], 'hasMore': False, 'activeRun': None}
            else:
                assert d['action'] == 'messages'
                result = {'ok': True, 'sessionId': sid, 'messages': [{'id': 'song', 'role': 'assistant', 'text': message}],
                          'hasMore': False, 'nextOffset': 0, 'lastRun': None}
            return {'ok': True, 'user_id': request['user_id'], 'chat': result}
    listener = socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    app = create_app(Database(schema=original.state.db.schema), origin=base, runtime_enabled=True, runtime=Runtime(), run_worker=False)
    server = uvicorn.Server(uvicorn.Config(app, log_level='critical', access_log=False))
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
                await page.route('**/api/codex/*/status', lambda route: route.fulfill(json={'codex': {
                    'initialized': True, 'running': True, 'modelOptions': {'available': False, 'choices': [], 'selection': None}}}))
                await page.goto(base)
                await page.get_by_label('用户名', exact=True).fill(admin['username'])
                await page.get_by_label('密码', exact=True).fill(password)
                await page.get_by_role('button', name='进入工作台', exact=True).click()
                await page.get_by_role('button', name='Codex 聊天', exact=True).click()
                await page.locator('.chat-demo-session').first.click()
                link = page.get_by_role('link', name='试听', exact=True)
                await expect(link).to_have_attribute('href', f'/api/codex/{admin["id"]}/chat/sessions/{sid}/files?path=public%2Fmusic-demos%2Fsample.wav')
                await expect(page.get_by_role('link', name='无效链接')).to_have_count(0)
                async with page.expect_popup() as popup:
                    await link.click()
                audio_page = await popup.value
                # Chromium's native media document disallows Playwright's eval-based
                # polling under CSP. Inspect with CDP without relaxing that CSP.
                cdp = await page.context.new_cdp_session(audio_page)
                async def inspect(expression, **kwargs):
                    return (await cdp.send('Runtime.evaluate', {'expression': expression, 'returnByValue': True, **kwargs}))['result'].get('value')
                for _ in range(100):
                    if await inspect('document.querySelector("audio,video")?.duration') == 4: break
                    await asyncio.sleep(.1)
                assert await inspect('document.querySelector("audio,video")?.duration') == 4
                await inspect('(async () => { const a = document.querySelector("audio,video"); a.muted = true; await a.play(); a.currentTime = 2; return true; })()', awaitPromise=True, userGesture=True)
                for _ in range(100):
                    if await inspect('document.querySelector("audio,video").currentTime > 2'): break
                    await asyncio.sleep(.1)
                assert await inspect('document.querySelector("audio,video").currentTime > 2')
                assert '/files?' in audio_page.url
                await audio_page.close()
                async with page.expect_popup() as popup:
                    await page.get_by_role('link', name='目录', exact=True).click()
                directory_page = await popup.value
                await expect(directory_page.get_by_role('link', name='sample.wav')).to_be_visible()
                await directory_page.close()
                async with page.expect_popup() as popup:
                    await page.get_by_role('link', name='临时文件', exact=True).click()
                temp_page = await popup.value
                await expect(temp_page.locator('body')).to_contain_text('temporary file')
                await temp_page.close()
                await page.set_viewport_size({'width': 390, 'height': 844})
                await expect(link).to_be_visible()
                assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
