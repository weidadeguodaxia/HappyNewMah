"""Browser acceptance in a temporary schema, with a stubbed vendor and real app APIs."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
import httpx
from playwright.async_api import async_playwright,expect
import uvicorn
from backend.app import create_app
from backend.db import Database
from backend.security import hash_password
import backend.models as models
import backend.app as app_module

async def verify_provider_theme(page):
    colors=await page.locator('.provider-form').evaluate("""element => {
        const root=getComputedStyle(document.documentElement);
        const probe=document.createElement('span');document.body.append(probe);
        const resolve=token=>{probe.style.color=root.getPropertyValue(token);return getComputedStyle(probe).color;};
        const expected={canvas:resolve('--canvas'),line:resolve('--line'),ink:resolve('--ink'),muted:resolve('--muted'),paper:resolve('--paper'),field:resolve('--field-border'),focus:resolve('--focus-border'),ring:resolve('--focus-ring'),primary:resolve('--primary')};
        probe.remove();
        const form=getComputedStyle(element),input=getComputedStyle(element.querySelector('input')),help=getComputedStyle(element.querySelector('small'));
        const button=getComputedStyle(element.querySelector('button[type="submit"]'));
        return {expected,actual:{background:form.backgroundColor,border:form.borderTopColor,text:input.color,inputBackground:input.backgroundColor,inputBorder:input.borderTopColor,help:help.color,submitBackground:button.backgroundColor}};
    }""")
    theme=colors['expected']
    assert colors['actual']=={'background':theme['canvas'],'border':theme['line'],'text':theme['ink'],'inputBackground':theme['paper'],'inputBorder':theme['field'],'help':theme['muted'],'submitBackground':theme['primary']},colors
    for selector in ('input[type="url"]','select','textarea'):
        field=page.locator('.provider-form '+selector)
        await field.focus()
        focused=await field.evaluate('element => ({border:getComputedStyle(element).borderTopColor,shadow:getComputedStyle(element).boxShadow})')
        assert focused['border']==theme['focus'] and theme['ring'] in focused['shadow'],focused
    return colors

async def main():
    load_dotenv('/home/lion/.config/happynewmah/postgresql.env',override=False)
    db=Database(schema='hm_model_ui_'+uuid4().hex);await db.open();await db.migrate()
    server=task=None
    staged_root = None
    original_root = app_module.ROOT
    if os.getenv('HM_UI_DIST'):
        staged_root = tempfile.TemporaryDirectory(prefix='hm-settings-ui-')
        root = Path(staged_root.name)
        (root/'frontend').mkdir()
        (root/'frontend/dist').symlink_to(Path(os.environ['HM_UI_DIST']).resolve(),target_is_directory=True)
        app_module.ROOT=root
    original=models.request_json
    calls=[]
    def vendor(url,key,method,suffix,body=None):
        calls.append({'method':method,'suffix':suffix})
        assert key=='Ui_Only_Model_Key_1234'
        return 200,{'data':[{'id':'chat-alpha'},{'id':'chat-beta'}]}
    models.request_json=vendor
    try:
        group=await db.one('SELECT id FROM user_groups WHERE is_default')
        password=secrets.token_urlsafe(22);new_password=secrets.token_urlsafe(22)
        await db.query("INSERT INTO users(username,display_name,password_hash,group_id) VALUES('model_ui','模型验收用户',$1,$2)",[await hash_password(password),group['id']])
        with socket.socket() as reserve:reserve.bind(('127.0.0.1',0));port=reserve.getsockname()[1]
        base=f'http://127.0.0.1:{port}'
        server=uvicorn.Server(uvicorn.Config(create_app(Database(schema=db.schema),origin=base,runtime_enabled=False,run_worker=False),host='127.0.0.1',port=port,log_level='critical',access_log=False))
        task=asyncio.create_task(server.serve())
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                try:
                    if (await client.get(base+'/api/health')).status_code==200:break
                except httpx.HTTPError:pass
                await asyncio.sleep(.1)
            else:raise RuntimeError('UI server not ready')
        artifacts=ROOT/'docs/ui-user-models';artifacts.mkdir(exist_ok=True)
        async with async_playwright() as p:
            browser=await p.chromium.launch(args=['--no-sandbox'])
            page=await browser.new_page(viewport={'width':1440,'height':1100})
            errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            await page.goto(base)
            await page.get_by_label('用户名',exact=True).fill('model_ui');await page.get_by_label('密码',exact=True).fill(password)
            await page.get_by_role('button',name='进入工作台').click()
            await page.get_by_role('button',name='设置',exact=True).click()
            await expect(page.get_by_role('heading',name='修改密码',exact=True)).to_be_visible()
            assert await page.get_by_text('我的功能权限',exact=True).count()==0
            await expect(page.get_by_role('heading',name='设置',exact=True)).to_be_visible()
            await expect(page.get_by_role('tab',name='账户管理',exact=True)).to_have_attribute('aria-selected','true')
            assert await page.get_by_role('button',name='大模型管理',exact=True).count()==0
            await page.screenshot(path=str(artifacts/'account-desktop.png'),full_page=True)
            await page.get_by_role('tab',name='大模型管理',exact=True).click()
            await expect(page.get_by_role('heading',name='还没有模型厂商')).to_be_visible()
            await page.get_by_role('button',name='添加厂商',exact=True).click()
            await expect(page.get_by_role('combobox',name='厂商类型',exact=True)).to_be_visible()
            types=await page.get_by_role('combobox',name='厂商类型',exact=True).locator('option').all_text_contents()
            assert types==['阿里千问','DeepSeek','月之暗面 Kimi','智谱 GLM','自定义大模型'],types
            provider_colors=await verify_provider_theme(page)
            await page.screenshot(path=str(artifacts/'provider-form-desktop.png'),full_page=True)
            await page.set_viewport_size({'width':390,'height':844})
            await page.screenshot(path=str(artifacts/'provider-form-mobile.png'),full_page=True)
            assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            await page.set_viewport_size({'width':1440,'height':1100})
            await page.get_by_role('combobox',name='厂商类型',exact=True).select_option('deepseek')
            await page.get_by_label('配置名称',exact=True).fill('我的 DeepSeek')
            await page.get_by_label('API Key',exact=False).fill('Ui_Only_Model_Key_1234')
            await page.get_by_role('button',name='校验并保存厂商',exact=True).click()
            await expect(page.get_by_label('chat-alpha',exact=True)).to_be_visible()
            assert 'Ui_Only_Model_Key_1234' not in await page.content()
            await page.get_by_label('chat-alpha',exact=True).check()
            await page.get_by_role('tab',name='账户管理',exact=True).click()
            await expect(page.get_by_role('heading',name='修改密码',exact=True)).to_be_visible()
            await page.get_by_role('tab',name='大模型管理',exact=True).click()
            await expect(page.get_by_label('chat-alpha',exact=True)).to_be_checked()
            await page.get_by_label('chat-beta',exact=True).check()
            await page.get_by_label('启用个人模型队列',exact=True).check()
            await page.get_by_role('button',name='上移 chat-beta',exact=True).click()
            await page.get_by_label('启用模型 chat-alpha',exact=True).uncheck()
            await page.get_by_role('button',name='保存调用配置',exact=True).click()
            await expect(page.get_by_text('调用顺序已保存',exact=True)).to_be_visible()
            rows=await db.query('SELECT model,enabled FROM model_routes ORDER BY priority')
            assert rows==[{'model':'chat-beta','enabled':True},{'model':'chat-alpha','enabled':False}]
            await page.screenshot(path=str(artifacts/'models-desktop.png'),full_page=True)
            await page.get_by_role('button',name='编辑 / 重新校验',exact=True).click()
            await expect(page.get_by_label('API Key',exact=False)).to_have_value('')
            await page.get_by_role('button',name='取消编辑厂商',exact=True).click()
            await page.get_by_label('启用厂商 我的 DeepSeek',exact=True).uncheck()
            await page.get_by_role('button',name='保存调用配置',exact=True).click()
            await expect(page.get_by_text('厂商禁用',exact=True)).to_be_visible()
            await page.get_by_role('button',name='刷新',exact=True).click()
            await expect(page.get_by_label('启用厂商 我的 DeepSeek',exact=True)).not_to_be_checked()
            await page.set_viewport_size({'width':390,'height':844})
            await page.screenshot(path=str(artifacts/'models-mobile.png'),full_page=True)
            assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            await page.get_by_role('button',name='删除厂商 我的 DeepSeek',exact=True).click()
            await page.get_by_role('button',name='确认删除厂商',exact=True).click()
            await expect(page.get_by_role('heading',name='还没有模型厂商')).to_be_visible()
            await page.set_viewport_size({'width':1440,'height':1100})
            await page.get_by_role('button',name='Profile 工作台',exact=True).click()
            await page.get_by_role('button',name='设置',exact=True).click()
            await expect(page.get_by_role('tab',name='账户管理',exact=True)).to_have_attribute('aria-selected','true')
            await page.get_by_role('tab',name='账户管理',exact=True).focus()
            await page.keyboard.press('End')
            await expect(page.get_by_role('tab',name='大模型管理',exact=True)).to_have_attribute('aria-selected','true')
            await page.keyboard.press('Home')
            await expect(page.get_by_role('tab',name='账户管理',exact=True)).to_have_attribute('aria-selected','true')
            await page.get_by_label('当前密码',exact=True).fill(password)
            await page.get_by_label('新密码',exact=False).first.fill(new_password)
            await page.get_by_label('确认新密码',exact=True).fill(new_password+'x')
            await page.get_by_role('button',name='确认修改密码',exact=True).click()
            await expect(page.get_by_text('两次输入的新密码不一致',exact=True)).to_be_visible()
            await page.get_by_label('确认新密码',exact=True).fill(new_password)
            await page.get_by_role('button',name='确认修改密码',exact=True).click()
            await expect(page.get_by_role('heading',name='欢迎回到工作空间')).to_be_visible()
            await page.get_by_label('用户名',exact=True).fill('model_ui');await page.get_by_label('密码',exact=True).fill(new_password)
            await page.get_by_role('button',name='进入工作台').click()
            await expect(page.get_by_role('heading',name='Profile 工作台',exact=False)).to_be_visible()
            assert not errors,errors
            assert await page.evaluate('localStorage.length+sessionStorage.length')==0
            await browser.close()
        report={'date':'2026-11-01','isolatedSchema':True,'realVendorContacted':False,'vendorAdapterStubbed':True,
                'browserErrors':errors,'vendorListRequests':len(calls),'passwordChangedAndRelogin':True,'permissionPanelRemoved':True,
                'catalogSelectionPriorityDisablePersisted':True,'providerDisablePersisted':True,'providerDeleteVerified':True,
                'keyNotReturnedOrStoredInBrowser':True,'mobileNoOverflow':True,'providerThemeAndFocusVerified':True,'providerComputedColors':provider_colors,'settingsTabsDefaultAccountAndKeyboardVerified':True,'modelDraftPreservedAcrossTabs':True,'screenshots':[str(p.relative_to(ROOT)) for p in artifacts.glob('*.png')]}
        (ROOT/'docs/user-models-ui-verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False))
    finally:
        models.request_json=original
        app_module.ROOT=original_root
        if staged_root:staged_root.cleanup()
        if server:server.should_exit=True
        if task:await task
        await db.query(f'DROP SCHEMA "{db.schema}" CASCADE');await db.close()

if __name__=='__main__':asyncio.run(main())
