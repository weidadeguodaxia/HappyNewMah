// Native-window flow mocks; this does not validate AppKit rendering or real TCC.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname+'/window_darwin.js','utf8');

function windowDriver(permissions, work = {width:1440,height:900}) {
    const frames = [], reveals = [];
    const messages = [], panels = [], buttons = [], urls = [];
    let state = {updatedAt:Date.now(), route:'auto', permissions}, methods;
    const control = () => ({setButtonType() {}, addSubview() {}, addItemsWithTitles() {}, selectItemAtIndex() {}, textContainer:{}});
    const factory = () => ({alloc:{initWithFrame:control}});
    const statusItem = {button:{}, isVisible:true};
    const main = {contentView:control(),shown:0,hidden:0,makeKeyAndOrderFront() {this.shown++},orderOut() {this.hidden++},miniaturize() {this.isMiniaturized=true},deminiaturize() {this.isMiniaturized=false}};
    const app = {setActivationPolicy() {}, activateIgnoringOtherApps() {}, isActive:true, terminate() { this.exited=true; }};
    const $ = Object.assign(value => typeof value === 'string' ? Object.assign(new String(value), {dataUsingEncoding: () => value}) : value, {
        NSImage:{imageWithSystemSymbolNameAccessibilityDescription:()=>({})},
        NSStatusBar:{systemStatusBar:{statusItemWithLength:()=>statusItem}},
        NSApplication:{sharedApplication:app},
        NSFileHandle:{fileHandleWithStandardOutput:{writeData:raw => messages.push(JSON.parse(raw))}},
        NSString:{stringWithContentsOfFileEncodingError: () => JSON.stringify(state)},
        NSScroller:{scrollerWidthForControlSizeScrollerStyle:() => 15},
        NSScreen:{mainScreen:{visibleFrame:{size:work}}},
        NSWindow:{contentRectForFrameRectStyleMask:rect => ({size:{width:rect.size.width,height:rect.size.height-28}}),
            alloc:{initWithContentRectStyleMaskBackingDefer:frame => { frames.push(frame); return main; }}},
        NSView:{alloc:{initWithFrame:() => ({...control(),scrollRectToVisible:r => reveals.push(r)})}},
        NSPanel:{alloc:{initWithContentRectStyleMaskBackingDefer: () => {
            const panel = {contentView:control(), shown:0, hidden:0, makeKeyAndOrderFront() { this.shown++; }, orderOut() {this.hidden++;}};
            panels.push(panel); return panel;
        }}},
        NSTextField:factory(), NSScrollView:factory(), NSTextView:factory(),
        NSButton:{alloc:{initWithFrame:() => {const button=control(); buttons.push(button); return button;}}},
        NSPopUpButton:{alloc:{initWithFramePullsDown:control}},
        NSFont:{systemFontOfSize: n => n},
        NSMenu:{alloc:{get init() {return {items:[], addItem(item) { this.items.push(item); }};}}},
        NSMenuItem:{alloc:{init:{}, initWithTitleActionKeyEquivalent:(title, action)=>({title,action})}},
        NSTimer:{scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats: () => ({})},
        NSWorkspace:{sharedWorkspace:{openURL:url => {urls.push(url);return true;}}},
        NSURL:{URLWithString:s => s},
        NSMakeRect:(x,y,width,height) => ({x,y,width,height}), NSMakeSize:() => ({})
    });
    const context = vm.createContext({$, ObjC:{import() {}, unwrap: v => v,
        registerSubclass: definition => {methods=definition.methods; $.HNMDeviceController={alloc:{init:{}}};}}});
    vm.runInContext(source,context);
    context.run(['/state','0.8.6']);
    assert.ok(!app.exited);
    return {messages, panels, urls, frames, reveals, main, statusItem, app,
        approval: () => {state={...state, enabled:true,approvalId:"test",approval:"test"};methods["tick:"].implementation();},
        tick: value => {state={...state, permissions:value || state.permissions, updatedAt:Date.now()}; methods['tick:'].implementation();},
        invoke: action => methods[action].implementation(),
        button: action => buttons.find(item => item.action === action)};
}
const allowed = {checked:true, accessibility:'allowed', mouseControl:'allowed', automation:'allowed', screenRecording:'allowed'};

test('fully authorized startup stays quiet and emits no consent request', () => {
    const d=windowDriver(allowed);
    assert.equal(d.panels.length,0);
    assert.deepEqual(d.messages,[{action:'ready'}]);
});

test('missing or unknown state opens one nonmodal guide, dismissing does not repeat it', () => {
    for (const state of ['missing','unknown']) {
        const d=windowDriver({...allowed, automation:state});
        assert.equal(d.panels.length,1);
        assert.equal(d.panels[0].shown,1);
        d.invoke('permissionsLater:'); d.tick(); d.tick();
        assert.equal(d.panels[0].hidden,1);
        assert.equal(d.panels[0].shown,1);
        d.invoke('permissions:');
        assert.equal(d.panels[0].shown,2);
        assert.deepEqual(d.messages.at(-1),{action:'permissions.check'});
    }
});

test('startup waits for the asynchronous check and manual checks disable duplicate actions', () => {
    const d=windowDriver({checking:true, checked:false});
    assert.equal(d.panels.length,0);
    d.tick({...allowed, mouseControl:'missing'});
    assert.equal(d.panels.length,1);
    d.tick({...allowed, checking:true});
    assert.equal(d.button('permissionsCheck:').enabled,false);
    assert.equal(d.button('permissionsAutomation:').enabled,false);
    d.tick(allowed);
    assert.equal(d.button('permissionsCheck:').enabled,true);
    assert.equal(d.panels[0].shown,1);
});

test('settings actions target the matching system pane and request only that permission', () => {
    const d=windowDriver({...allowed, automation:'unknown'});
    for (const [action,key,pane] of [
        ['permissionsAccessibility:','accessibility','Privacy_Accessibility'],
        ['permissionsAutomation:','automation','Privacy_Automation'],
        ['permissionsScreen:','screenRecording','Privacy_ScreenCapture']
    ]) {
        d.invoke(action);
        assert.deepEqual(d.messages.at(-1),{action:'permissions.request', value:key});
        assert.ok(d.urls.at(-1).endsWith('?'+pane));
    }
});

test('main window fits the work area, starts at the top and reveals a new approval', () => {
    for (const work of [{width:1024,height:560},{width:500,height:350},{width:1440,height:900}]) {
        const d=windowDriver(allowed,work);
        assert.equal(d.frames[0].width,Math.min(work.height-28 < 612 ? 615 : 600,work.width));
        assert.equal(d.frames[0].height,Math.min(612,work.height-28));
        assert.equal(d.reveals[0].y,611);
        d.approval();
        assert.equal(d.reveals.at(-1).y,45);
        assert.equal(d.button('allow:').enabled,true);
    }
});


test('closing hides without disconnecting; menu can restore or quit, even after minimizing', () => {
    const d=windowDriver(allowed), menu=d.statusItem.menu.items;
    assert.deepEqual(menu.map(i=>i.title), ['显示窗口','打开控制台','退出']);
    assert.equal(d.invoke('windowShouldClose:'), false);
    assert.equal(d.main.hidden,1); assert.ok(!d.app.exited);
    d.invoke(menu[1].action); assert.deepEqual(d.urls,['https://hnm.151051.xyz']);
    assert.equal(d.main.shown,1); assert.ok(!d.app.exited);
    d.statusItem.isVisible=false; d.invoke('windowShouldClose:'); assert.ok(d.main.isMiniaturized);
    d.invoke(menu[0].action); assert.equal(d.main.shown,2); assert.ok(!d.main.isMiniaturized);
    assert.deepEqual(d.messages,[{action:'ready'}]); d.invoke(menu[2].action); assert.ok(d.app.exited);
});
