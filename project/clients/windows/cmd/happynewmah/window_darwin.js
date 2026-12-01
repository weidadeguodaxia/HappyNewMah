ObjC.import('Cocoa');

const permissionKeys = ['accessibility', 'mouseControl', 'automation', 'screenRecording'];
function permissionGuideNeeded(permissions) {
    return !!permissions.checked && !permissions.checking && permissionKeys.some(function(key) { return permissions[key] !== 'allowed'; });
}
function permissionLabel(value) {
    return value === 'allowed' ? '已允许' : value === 'missing' ? '待开启' : '无法确认';
}

function run(argv) {
    const app = $.NSApplication.sharedApplication;
    app.setActivationPolicy(0);
    const statePath = argv[0];
    let state = {}, seenApproval = null, previousApp = null, timer;
    let permissionPanel = null, permissionAutoShown = false, permissionRows = {}, permissionButtons = [];
    let permissionCheckButton, permissionMessage;
    const output = $.NSFileHandle.fileHandleWithStandardOutput;
    function send(value) {
        output.writeData($(JSON.stringify(value) + '\n').dataUsingEncoding($.NSUTF8StringEncoding));
    }
    function confirm(title, detail) {
        const alert = $.NSAlert.alloc.init;
        alert.messageText = $(title); alert.informativeText = $(detail);
        alert.addButtonWithTitle('确认'); alert.addButtonWithTitle('取消');
        return Number(alert.runModal) === 1000;
    }
    ObjC.registerSubclass({
        name: 'HNMDeviceController',
        methods: {
            'tick:': {types:['void',['id']], implementation: function() { refresh(); }},
            'bind:': {types:['void',['id']], implementation: function() { send({action:'pair', value:ObjC.unwrap(code.stringValue)}); code.stringValue = $(''); }},
            'enable:': {types:['void',['id']], implementation: function() { send({action:'enabled', enabled:Number(enabled.state) === 1}); }},
            'full:': {types:['void',['id']], implementation: function() {
                const value = Number(full.state) === 1;
                if (value && Number(unattended.state) !== 1 && !confirm('开启完全控制？', '仅在设备权限规则允许时，普通文件和可检查的网页操作才免逐次确认。')) { full.state = 0; return; }
                send({action:'full', enabled:value});
            }},
            'unattended:': {types:['void',['id']], implementation: function() { send({action:'unattended', enabled:Number(unattended.state) === 1}); }},
            'autoUpdate:': {types:['void',['id']], implementation: function() { send({action:'autoUpdate', enabled:Number(autoUpdate.state) === 1}); }},
            'update:': {types:['void',['id']], implementation: function() { send({action:state.update && state.update.available ? 'update' : 'checkUpdate'}); }},
            'unbind:': {types:['void',['id']], implementation: function() {
                if (Number(unattended.state) === 1 || confirm('解除绑定？', '停止电脑操作并撤销设备。若服务端无法连接，请到 Web 的我的电脑中撤销。')) {
                    send({action:'enabled', enabled:false}); send({action:'unbind'});
                }
            }},
            'route:': {types:['void',['id']], implementation: function() { send({action:'route', value:['auto','mobile','unicom'][Number(route.indexOfSelectedItem)]}); }},
            'probe:': {types:['void',['id']], implementation: function() { send({action:'probe'}); }},
            'allow:': {types:['void',['id']], implementation: function() { answer(true); }},
            'deny:': {types:['void',['id']], implementation: function() { answer(false); }},
            'permissions:': {types:['void',['id']], implementation: function() {
                showPermissionGuide();
                if (!(state.permissions || {}).checking) send({action:'permissions.check'});
            }},
            'permissionsCheck:': {types:['void',['id']], implementation: function() { send({action:'permissions.check'}); }},
            'permissionsAccessibility:': {types:['void',['id']], implementation: function() { openPermission('accessibility', 'Privacy_Accessibility'); }},
            'permissionsAutomation:': {types:['void',['id']], implementation: function() { openPermission('automation', 'Privacy_Automation'); }},
            'permissionsScreen:': {types:['void',['id']], implementation: function() { openPermission('screenRecording', 'Privacy_ScreenCapture'); }},
            'permissionsLater:': {types:['void',['id']], implementation: function() { permissionPanel.orderOut(null); }},
            'windowShouldClose:': {types:['bool',['id']], implementation: function() {
                if (permissionPanel) permissionPanel.orderOut(null);
                if (statusItem.isVisible) window.orderOut(null); else window.miniaturize(null);
                return false;
            }},
            'showWindow:': {types:['void',['id']], implementation: function() { showWindow(); }},
            'openConsole:': {types:['void',['id']], implementation: function() {
                if (!$.NSWorkspace.sharedWorkspace.openURL($.NSURL.URLWithString('https://hnm.151051.xyz'))) {
                    const alert = $.NSAlert.alloc.init;
                    alert.messageText = $('无法打开控制台，请检查默认浏览器设置。');
                    app.activateIgnoringOtherApps(true); alert.runModal;
                }
            }},
            'quit:': {types:['void',['id']], implementation: function() { app.terminate(null); }}
        }
    });
    const controller = $.HNMDeviceController.alloc.init;
    // AppKit reports the work area in points, excluding the menu bar and Dock.
    function formWindow(cls, width, height, style) {
        const available = $.NSWindow.contentRectForFrameRectStyleMask($.NSScreen.mainScreen.visibleFrame, style).size;
        // Reserve the actual gutter for users with always-visible scrollbars.
        const gutter = $.NSScroller.scrollerWidthForControlSizeScrollerStyle(0,$.NSScroller.preferredScrollerStyle);
        const maxW = width + (height > available.height ? gutter : 0);
        const maxH = height + (width > available.width ? gutter : 0);
        const frame = $.NSMakeRect(0,0,Math.min(maxW,available.width),Math.min(maxH,available.height));
        const win = cls.alloc.initWithContentRectStyleMaskBackingDefer(frame,style,2,false);
        const viewport = $.NSScrollView.alloc.initWithFrame(frame);
        viewport.hasVerticalScroller = true; viewport.hasHorizontalScroller = true;
        viewport.autohidesScrollers = true; viewport.autoresizingMask = 18; // width and height
        const form = $.NSView.alloc.initWithFrame($.NSMakeRect(0,0,width,height));
        viewport.documentView = form;
        win.contentView.addSubview(viewport);
        form.scrollRectToVisible($.NSMakeRect(0,height-1,1,1));
        win.contentMaxSize = $.NSMakeSize(width+gutter,height+gutter);
        return {win:win, form:form};
    }
    const main = formWindow($.NSWindow, 600, 612, 15);
    const window = main.win;
    window.title = $('HappyNewMah 电脑连接器 · Apple Silicon');
    window.delegate = controller;
    window.releasedWhenClosed = false;
    const view = main.form;
    function label(text,x,y,w,h,size,parent) {
        const item = $.NSTextField.alloc.initWithFrame($.NSMakeRect(x,y,w,h));
        item.stringValue = $(text); item.editable = false; item.selectable = true;
        item.bezeled = false; item.drawsBackground = false;
        item.font = $.NSFont.systemFontOfSize(size || 14);
        (parent || view).addSubview(item); return item;
    }
    function button(text,action,x,y,w,parent) {
        const item = $.NSButton.alloc.initWithFrame($.NSMakeRect(x,y,w,32));
        item.title = $(text); item.bezelStyle = 1; item.target = controller; item.action = action;
        (parent || view).addSubview(item); return item;
    }
    function check(text,action,y) {
        const item = button(text,action,16,y,568); item.setButtonType(3);
        item.font = $.NSFont.systemFontOfSize(15); return item;
    }
    label('连接这台 Mac',16,575,568,28,21);
    label('macOS 13 及以上 · M1 及以上 · '+argv[1],16,553,568,20,13);
    const binding = label('未绑定',16,530,568,22,15);
    const status = label('正在启动…',16,492,568,36,14);
    const code = $.NSTextField.alloc.initWithFrame($.NSMakeRect(16,457,346,28));
    code.placeholderString = $('输入 Web「我的电脑」生成的绑定码'); code.font = $.NSFont.systemFontOfSize(15);
    view.addSubview(code);
    const bind = button('绑定电脑','bind:',368,455,98);
    const unbind = button('解除绑定','unbind:',470,455,114);
    label('连接线路',16,427,80,24);
    const route = $.NSPopUpButton.alloc.initWithFramePullsDown($.NSMakeRect(98,424,240,30), false);
    route.addItemsWithTitles($(['自动优选','固定移动','固定联通'])); route.target = controller; route.action = 'route:';
    view.addSubview(route);
    button('重新检测','probe:',345,423,110);
    const routeStatus = label('',16,390,568,31,13);
    const enabled = check('允许助手操作这台电脑（每次启动默认关闭）','enable:',357);
    const full = check('完全控制（部分普通操作免逐次确认）','full:',327);
    const unattended = check('无人值守（仅限权限边界内）','unattended:',297);
    label('包含删除、凭据和脚本；关闭主开关或重启后复位。',20,277,564,20,13);
    const autoUpdate = check('允许自动更新客户端（Web 下发时）','autoUpdate:',245);
    const release = label('绑定后自动检查更新',16,207,424,34,13);
    const update = button('检查更新','update:',448,208,136);
    label('本次操作授权',16,183,568,22,15);
    const scroll = $.NSScrollView.alloc.initWithFrame($.NSMakeRect(16,81,568,99));
    scroll.hasVerticalScroller = true; scroll.borderType = 1;
    const preview = $.NSTextView.alloc.initWithFrame($.NSMakeRect(0,0,544,99));
    preview.editable = false; preview.font = $.NSFont.systemFontOfSize(14);
    preview.verticallyResizable = true; preview.textContainer.widthTracksTextView = true;
    preview.minSize = $.NSMakeSize(544,99); preview.maxSize = $.NSMakeSize(544,1000000);
    preview.textContainer.containerSize = $.NSMakeSize(544,1000000);
    scroll.documentView = preview; view.addSubview(scroll);
    const allow = button('允许本次操作','allow:',16,45,150);
    const deny = button('拒绝','deny:',170,45,90);
    button('权限检查与设置','permissions:',414,45,170);
    const permissionSummary = label('正在检查系统权限…\n关闭窗口后仍保持连接；从菜单栏图标显示窗口或退出。',16,6,568,37,12);
    function openPermission(key, pane) {
        send({action:'permissions.request', value:key});
        const opened = $.NSWorkspace.sharedWorkspace.openURL($.NSURL.URLWithString('x-apple.systempreferences:com.apple.preference.security?'+pane));
        if (!opened && permissionMessage) permissionMessage.stringValue = $('未能打开设置，请手动进入“系统设置 → 隐私与安全性”。');
    }
    function showPermissionGuide() {
        if (!permissionPanel) {
            const guide = formWindow($.NSPanel,660,480,11);
            permissionPanel = guide.win;
            permissionPanel.title = $('系统权限检查');
            permissionPanel.releasedWhenClosed = false;
            permissionPanel.hidesOnDeactivate = false;
            const content = guide.form;
            label('为这台 Mac 开启系统权限',28,428,604,30,22,content);
            label('桌面键鼠操作需要辅助功能、鼠标控制及自动化权限；截屏需要屏幕录制权限。',28,378,604,42,14,content);
            [
                ['accessibility','辅助功能','permissionsAccessibility:','前往开启'],
                ['mouseControl','鼠标控制','permissionsAccessibility:','前往开启'],
                ['automation','自动化（系统事件）','permissionsAutomation:','请求授权并打开设置'],
                ['screenRecording','屏幕录制','permissionsScreen:','前往开启']
            ].forEach(function(row, index) {
                const y = 332-index*50;
                label(row[1],28,y,210,26,15,content);
                permissionRows[row[0]] = label('检测中…',248,y,160,26,14,content);
                permissionButtons.push(button(row[3],row[2],422,y-3,210,content));
            });
            label('在“系统设置 → 隐私与安全性”中开启对应项目，以系统实际显示的应用名为准（可能是 HappyNewMah 或 osascript）。若列表中没有项目，先点击对应按钮。部分权限开启后需退出并重新打开客户端。',28,100,604,72,12,content);
            permissionMessage = label('',28,55,604,44,12,content);
            permissionCheckButton = button('重新检测','permissionsCheck:',28,16,120,content);
            button('稍后','permissionsLater:',512,16,120,content);
            permissionPanel.center;
        }
        updatePermissionGuide();
        app.activateIgnoringOtherApps(true);
        permissionPanel.makeKeyAndOrderFront(null);
    }
    function updatePermissionGuide() {
        const permissions = state.permissions || {};
        const checking = !!permissions.checking || !permissions.checked;
        const missing = permissionKeys.filter(function(key) { return permissions[key] === 'missing'; }).length;
        const unknown = permissionKeys.filter(function(key) { return permissions[key] !== 'allowed' && permissions[key] !== 'missing'; }).length;
        const summary = checking ? '正在检查系统权限…' : missing || unknown ?
            '系统权限：'+missing+' 项待开启，'+unknown+' 项无法确认（查看“权限检查与设置”）' : '系统权限：4 项已允许';
        permissionSummary.stringValue = $(summary+'\n关闭窗口后仍保持连接；从菜单栏图标显示窗口或退出。');
        if (permissionPanel) {
            permissionKeys.forEach(function(key) { permissionRows[key].stringValue = $(checking ? '检测中…' : permissionLabel(permissions[key])); });
            permissionButtons.forEach(function(item) { item.enabled = !checking; });
            permissionCheckButton.enabled = !checking;
            permissionMessage.stringValue = $(permissions.checking ? '检测或等待系统授权中；请处理系统提示。' : permissions.message || (permissions.automation === 'unknown' ? '自动化无法确认时，请点击“请求授权并打开设置”，再重新检测。系统事件尚未运行也会导致无法确认。' : missing || unknown ? '完成设置后点击“重新检测”。稍后处理不会影响绑定和普通功能。' : '权限检查已通过。远程操作仍需在主窗口开启“允许助手操作这台电脑”。'));
        }
        if (!permissionAutoShown && permissions.checked && !permissions.checking) {
            permissionAutoShown = true;
            if (permissionGuideNeeded(permissions)) showPermissionGuide();
        }
    }
    function showWindow() {
        app.activateIgnoringOtherApps(true);
        if (window.isMiniaturized) window.deminiaturize(null);
        window.makeKeyAndOrderFront(null);
    }
    const statusItem = $.NSStatusBar.systemStatusBar.statusItemWithLength(-1);
    const statusMenu = $.NSMenu.alloc.init;
    function menuAction(menu,title,action) {
        const item = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(title,action,'');
        item.target = controller; menu.addItem(item);
    }
    // The delegate reads statusItem on every close, retaining the item throughout app.run.
    const symbol = $.NSImage.imageWithSystemSymbolNameAccessibilityDescription('display','HappyNewMah 电脑连接器');
    statusItem.button.image = symbol;
    statusItem.button.toolTip = $('HappyNewMah 电脑连接器');
    menuAction(statusMenu,'显示窗口','showWindow:');
    menuAction(statusMenu,'打开控制台','openConsole:');
    menuAction(statusMenu,'退出','quit:');
    statusItem.menu = statusMenu;
    const menu = $.NSMenu.alloc.init;
    const appItem = $.NSMenuItem.alloc.init; menu.addItem(appItem);
    const appMenu = $.NSMenu.alloc.init;
    menuAction(appMenu,'显示窗口','showWindow:');
    const quit = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent('退出 HappyNewMah','quit:','q');
    quit.target = controller; appMenu.addItem(quit); appItem.submenu = appMenu;
    const editItem = $.NSMenuItem.alloc.init; editItem.title = $('编辑'); menu.addItem(editItem);
    const edit = $.NSMenu.alloc.init;
    [['剪切','cut:','x'],['拷贝','copy:','c'],['粘贴','paste:','v'],['全选','selectAll:','a']].forEach(function(v) {
        edit.addItem($.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(v[0],v[1],v[2]));
    });
    editItem.submenu = edit; app.mainMenu = menu;
    function answer(allowed) {
        if (allowed && previousApp) previousApp.activateWithOptions(2);
        send({action:'answer', id:seenApproval, enabled:allowed});
        allow.enabled = false; deny.enabled = false;
    }
    function refresh() {
        try {
            const raw = $.NSString.stringWithContentsOfFileEncodingError(statePath, $.NSUTF8StringEncoding, null);
            state = JSON.parse(ObjC.unwrap(raw));
            if (Date.now()-state.updatedAt > 10000) { app.terminate(null); return; }
            if (state.exitForUpdate) { app.terminate(null); return; }
            status.stringValue = $(state.status || '');
            binding.stringValue = $(state.binding ? '已绑定账户：'+state.binding : '未绑定');
            enabled.enabled = !!state.binding; enabled.state = state.enabled ? 1 : 0;
            full.enabled = !!state.binding && state.enabled; full.state = state.full ? 1 : 0;
            unattended.enabled = !!state.binding && state.enabled; unattended.state = state.unattended ? 1 : 0;
            autoUpdate.enabled = !!state.binding; autoUpdate.state = state.autoUpdate ? 1 : 0;
            const info = state.update || {};
            release.stringValue = $((info.message || '绑定后自动检查更新') + (info.available && info.version ? ' · '+info.version : ''));
            update.title = $(info.available ? '更新客户端' : '检查更新');
            update.enabled = !!state.binding && ['checking','downloading','restarting'].indexOf(info.state) < 0;
            bind.enabled = !state.binding; unbind.enabled = !!state.binding; code.enabled = !state.binding;
            route.selectItemAtIndex(['auto','mobile','unicom'].indexOf(state.route));
            routeStatus.stringValue = $(state.routeMessage || '连接时验证 TLS/WSS 并选择线路');
            updatePermissionGuide();
            if (seenApproval !== state.approvalId) {
                seenApproval = state.approvalId || '';
                preview.string = $(state.approval || '敏感操作将在这里显示完整参数。授权仅对本次操作有效，超时自动拒绝。');
                preview.sizeToFit;
                allow.enabled = !!seenApproval && state.enabled; deny.enabled = !!seenApproval;
                if (seenApproval) {
                    view.scrollRectToVisible($.NSMakeRect(16,45,568,158));
                    previousApp = app.isActive ? null : $.NSWorkspace.sharedWorkspace.frontmostApplication;
                    showWindow();
                }
            }
            if (!state.enabled) allow.enabled = false;
        } catch (error) { enabled.enabled = false; full.enabled = false; unattended.enabled = false; autoUpdate.enabled = false; update.enabled = false; allow.enabled = false; app.terminate(null); }
    }
    refresh();
    timer = $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(0.25,controller,'tick:',null,true);
    window.center; window.makeKeyAndOrderFront(null); app.activateIgnoringOtherApps(true);
    send({action:'ready'});
    app.run;
}
