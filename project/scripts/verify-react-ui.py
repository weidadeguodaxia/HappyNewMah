"""Real browser + FastAPI acceptance in an isolated PostgreSQL schema.

Never connects to the host runtime: no runtime lifecycle buttons are submitted.
Screenshots deliberately use the test schema, not the production account.
"""
import asyncio
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
from playwright.async_api import async_playwright, expect
from backend.db import Database
from backend.security import hash_password

async def main():
    if os.getenv('HM_ENV_FILE'):
        load_dotenv(os.environ['HM_ENV_FILE'], override=False)
    db = Database(schema='hm_ui_' + uuid4().hex)
    await db.open()
    process = None
    artifacts = ROOT / 'docs' / 'ui-refactor'
    artifacts.mkdir(exist_ok=True)
    try:
        await db.migrate()
        group = await db.one('SELECT id FROM user_groups WHERE is_default')
        secret = secrets.token_urlsafe(24)
        admin = await db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('ui_admin','工作空间管理员',$1,'admin',$2) RETURNING id", [await hash_password(secret), group['id']])
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        log = tempfile.TemporaryFile()
        process = subprocess.Popen([str(ROOT / '.venv/bin/python'), '-m', 'backend'], cwd=ROOT,
            env={**os.environ, 'DATABASE_SCHEMA': db.schema, 'PORT': str(port), 'APP_ORIGIN': base,
                 'HOST': '127.0.0.1', 'RUNTIME_ENABLED': 'true', 'HM_TEST_NO_WORKER': 'true'}, stdout=log, stderr=log)
        import httpx
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError('Isolated UI backend exited')
                try:
                    if (await client.get(base + '/api/health')).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.1)
            else:
                raise RuntimeError('Isolated UI backend readiness timeout')
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=['--no-sandbox'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 1050}, device_scale_factor=1)
            # Force the insecure-LAN HTTP UUID fallback even on localhost.
            await page.add_init_script("Object.defineProperty(window.crypto, 'randomUUID', {value: undefined, configurable: true})")
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(base)
            await expect(page.get_by_role('heading', name='欢迎回到工作空间')).to_be_visible()
            await page.screenshot(path=str(artifacts / 'login-desktop.png'), full_page=True)
            await page.get_by_label('用户名', exact=True).fill('ui_admin')
            await page.get_by_label('密码', exact=True).fill(secret)
            await page.get_by_role('button', name='进入工作台').click()
            await expect(page.get_by_role('heading', name='Profile 工作台')).to_be_visible()
            await expect(page.get_by_role('heading', name='为你的第一位助手，准备一个空间')).to_be_visible()
            await page.screenshot(path=str(artifacts / 'workspace-empty.png'), full_page=True)

            # Exercise real React forms against FastAPI, with no host side effects.
            await page.get_by_role('button', name='新建子 Profile').click()
            await page.get_by_label('显示名称', exact=True).fill('研究助手')
            await page.get_by_role('button', name='预留名额', exact=True).click()
            await expect(page.get_by_role('button', name='研究助手', exact=True)).to_be_visible()
            await page.get_by_role('button', name='研究助手', exact=True).click()
            await expect(page.get_by_role('heading', name='Profile 详情')).to_be_visible()
            await page.get_by_role('button', name='关闭对话框', exact=True).click()
            await page.get_by_role('button', name='新建子 Profile').click()
            await page.get_by_label('显示名称', exact=True).fill('代码搭档')
            await page.get_by_role('button', name='预留名额', exact=True).click()
            await expect(page.get_by_role('button', name='代码搭档', exact=True)).to_be_visible()
            await page.screenshot(path=str(artifacts / 'workspace-desktop.png'), full_page=True)
            await page.get_by_label('搜索 Profile').fill('研究')
            await expect(page.get_by_role('button', name='代码搭档', exact=True)).not_to_be_visible()
            await page.get_by_label('搜索 Profile').fill('')
            await page.get_by_role('button', name='列表视图').click()
            await expect(page.get_by_role('columnheader', name='最近核对')).to_be_visible()
            await page.get_by_role('button', name='卡片视图').click()
            await page.get_by_role('button', name='取消研究助手的预留').click()
            await page.get_by_role('button', name='确认提交', exact=True).click()
            await expect(page.get_by_role('button', name='研究助手', exact=True)).not_to_be_visible()

            await page.get_by_role('button', name='用户组与权限', exact=True).click()
            await page.get_by_role('button', name='创建用户组', exact=True).click()
            await page.get_by_label('组名称').fill('协作组')
            await page.get_by_label('每人子 Profile 上限').fill('5')
            await page.get_by_role('button', name='保存', exact=True).click()
            await expect(page.get_by_role('heading', name='协作组', exact=True)).to_be_visible()
            await page.screenshot(path=str(artifacts / 'groups-desktop.png'), full_page=True)

            await page.get_by_role('button', name='用户管理', exact=True).click()
            await page.get_by_role('button', name='添加用户', exact=True).click()
            await page.get_by_label('用户名', exact=True).fill('browser_member')
            await page.get_by_label('显示名称', exact=True).fill('协作成员')
            await page.get_by_label('初始密码', exact=True).fill(secrets.token_urlsafe(24))
            await page.locator('dialog select[name=groupId]').select_option(label='协作组')
            await page.get_by_role('button', name='保存', exact=True).click()
            await expect(page.get_by_text('协作成员', exact=True)).to_be_visible()
            await page.screenshot(path=str(artifacts / 'users-desktop.png'), full_page=True)
            row = page.get_by_role('row').filter(has_text='browser_member')
            await row.get_by_role('button', name='编辑', exact=True).click()
            await page.get_by_label('账户状态').select_option('disabled')
            await page.get_by_role('button', name='保存', exact=True).click()
            await expect(row.get_by_text('已停用', exact=True)).to_be_visible()
            await page.get_by_role('button', name='操作审计', exact=True).click()
            await expect(page.get_by_text('user.create', exact=True)).to_be_visible()
            await page.get_by_role('button', name='运行任务', exact=True).click()
            await expect(page.get_by_role('heading', name='一切井然有序')).to_be_visible()

            await page.set_viewport_size({'width': 390, 'height': 844})
            await page.get_by_role('button', name='打开导航').click()
            await page.get_by_role('button', name='Profile 工作台', exact=True).click()
            await expect(page.get_by_role('heading', name='Profile 工作台')).to_be_visible()
            await page.screenshot(path=str(artifacts / 'workspace-mobile.png'), full_page=True)
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile workspace overflow'
            await page.get_by_role('button', name='打开导航').click()
            await page.get_by_role('button', name='退出登录', exact=True).click()
            await expect(page.get_by_role('heading', name='欢迎回到工作空间')).to_be_visible()
            await page.screenshot(path=str(artifacts / 'login-mobile.png'), full_page=True)
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile login overflow'
            assert not errors, f'Browser exceptions: {errors}'
            await browser.close()
        print('React + FastAPI browser acceptance passed: login/logout, reservation/cancel, search/views, groups, users/disable, audit, tasks, mobile navigation and no overflow.')
        print('Screenshots: docs/ui-refactor/ (isolated test schema only)')
    finally:
        if process:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
        await db.query(f'DROP SCHEMA "{db.schema}" CASCADE')
        await db.close()

asyncio.run(main())
