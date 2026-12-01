// Exercises JXA event sequencing only; this does not validate AppKit or TCC.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/desktop_darwin.js', 'utf8');

function driver(action, params, options = {}) {
    let position = {x: 0, y: 0}, now = 0, closed = false, marked = false;
    const posted = [], overlays = [];
    const request = {action, params, pointer: {
        approach: [{x: 10, y: 20, ms: 16}],
        drag: [{x: 30, y: 40, ms: 16}, {x: 50, y: 60, ms: 32}]
    }};
    const $ = Object.assign(value => ({dataUsingEncoding: () => value}), {
        NSFileHandle: {fileHandleWithStandardInput: {readDataToEndOfFile: ''}},
        NSString: {alloc: {initWithDataEncoding: () => JSON.stringify(request)}},
        NSFileManager: {defaultManager: {
            createFileAtPathContentsAttributes: (path, data, attributes) => {
                // macOS treats a JXA null object as NSNull, not a nil dictionary.
                assert.notEqual(attributes, null);
                marked = !options.markerError; return marked;
            },
            removeItemAtPathError: () => { marked = false; return true; }
        }},
        NSScreen: {screens: {objectAtIndex: () => ({frame: {size: {width: 800, height: 600}}})}},
        CGEventCreate: () => ({}), CGEventGetLocation: () => position,
        CGPointMake: (x, y) => ({x, y}), CGPreflightPostEventAccess: () => !options.denied,
        CGEventCreateMouseEvent: (_, type, point) => ({type, ...point}),
        CGEventPost: (_, event) => {
            if (event.type === 5 && options.moveError) throw Error('injected movement failure');
            if (event.type === 6 && options.dragError) throw Error('injected drag failure');
            if (event.type === 2 && options.releaseError) throw Error('injected release failure');
            position = {x: event.x, y: event.y};
            posted.push(event);
        }
    });
    const context = vm.createContext({$, ObjC: {import() {}, unwrap: x => x},
        Application: () => ({UIElementsEnabled: () => { if (options.noAccessibility) throw Error('unsupported System Events property'); return true; }}),
        Date: {now: () => now}, delay: seconds => { now += seconds * 1000; }});
    vm.runInContext(source, context);
    context.pointerOverlay = () => ({show: (x, y, down) => overlays.push({x, y, down}), close: () => { closed = true; }});
    return {run: () => context.run(), posted, overlays, closed: () => closed, marked: () => marked};
}

test('move emits movement without any button events', () => {
    const d = driver('desktop.move', {x: 10, y: 20});
    d.run();
    assert.deepEqual(d.posted.map(e => e.type), [5]);
    assert.ok(d.closed());
});

test('click approaches visibly before pressing and releasing at the same point', () => {
    const d = driver('desktop.click', {x: 10, y: 20});
    d.run();
    assert.deepEqual(d.posted.map(e => e.type), [5, 1, 2]);
    assert.ok(d.overlays.some(e => e.down));
    assert.ok(d.closed());
});

test('drag approaches, presses, uses dragged events, then releases at the destination', () => {
    const d = driver('desktop.drag', {x: 10, y: 20, toX: 50, toY: 60});
    d.run();
    assert.deepEqual(d.posted.map(e => e.type), [5, 1, 6, 6, 2]);
    assert.deepEqual(d.posted.at(-1), {type: 2, x: 50, y: 60});
    assert.ok(d.closed());
});

test('drag failure releases where movement stopped and removes the overlay', () => {
    const d = driver('desktop.drag', {x: 10, y: 20, toX: 50, toY: 60}, {dragError: true});
    assert.throws(d.run, /injected drag failure/);
    assert.deepEqual(d.posted.at(-1), {type: 2, x: 10, y: 20});
    assert.ok(d.closed());
});

test('invalid destination or event permission failure never presses a button', () => {
    for (const [params, options] of [[{x: 10, y: 20, toX: 900, toY: 60}, {}],
        [{x: 10, y: 20, toX: 50, toY: 60}, {denied: true}]]) {
        const d = driver('desktop.drag', params, options);
        assert.throws(d.run);
        assert.equal(d.posted.length, 0);
    }
});

test('cancellation fallback releases at the current position without System Events', () => {
    const d = driver('_pointer.release', {}, {noAccessibility: true});
    d.run();
    assert.deepEqual(d.posted, [{type: 2, x: 0, y: 0}]);
});

test('pointer position is read without querying an unsupported System Events property', () => {
    const d = driver('_pointer.state', {}, {noAccessibility: true});
    assert.deepEqual(JSON.parse(d.run()), {x: 0, y: 0, width: 800, height: 600});
    assert.equal(d.posted.length, 0);
});

test('approach and journaling failures never emit a stray button release', () => {
    for (const option of ['moveError', 'markerError']) {
        const d = driver('desktop.drag', {x: 10, y: 20, toX: 50, toY: 60}, {[option]: true});
        assert.throws(d.run);
        assert.ok(!d.posted.some(e => e.type === 1 || e.type === 2));
        assert.ok(!d.marked());
        assert.ok(d.closed());
    }
});

test('a failed release keeps the press journal for parent recovery', () => {
    const d = driver('desktop.click', {x: 10, y: 20}, {releaseError: true});
    assert.throws(d.run, /injected release failure/);
    assert.ok(d.marked());
    assert.ok(d.closed());
});

test('original AI overlay has an aligned tip and never takes focus or clicks', () => {
    const views = [], origins = [], paths = [], policy = [];
    let closed = false;
    const panel = {contentView: {addSubview: view => views.push(view)},
        setFrameOrigin: point => origins.push(point), orderOut: () => { closed = true; }};
    const path = {moveToPoint: point => paths.push(point), lineToPoint: point => paths.push(point)};
    const $ = Object.assign(value => value, {
        NSApplication: {sharedApplication: {setActivationPolicy: value => policy.push(value)}},
        NSPanel: {alloc: {initWithContentRectStyleMaskBackingDefer: (frame, style) => {
            panel.initialFrame = frame; panel.style = style; return panel;
        }}},
        NSBox: {alloc: {initWithFrame: frame => ({frame})}},
        NSImage: {alloc: {initWithSize: size => ({size})}},
        NSImageView: {alloc: {initWithFrame: frame => ({frame})}},
        NSBezierPath: {bezierPath: path},
        NSColor: {clearColor: {}, whiteColor: {}, colorWithSRGBRedGreenBlueAlpha: (...args) => ({args})},
        NSTextField: {labelWithString: text => ({text})},
        NSFont: {boldSystemFontOfSize: size => ({size})},
        NSMakeRect: (x,y,width,height) => ({x,y,width,height}),
        NSMakeSize: (width,height) => ({width,height}),
        NSMakePoint: (x,y) => ({x,y})
    });
    const context = vm.createContext({$, ObjC: {import() {}}});
    vm.runInContext(source, context);
    const overlay = context.pointerOverlay(1080);
    overlay.show(100, 200, false);
    assert.equal(panel.ignoresMouseEvents, true);
    assert.equal(panel.hidesOnDeactivate, false);
    assert.equal(panel.style, 128);
    assert.deepEqual(policy, [2]);
    assert.deepEqual(origins[0], {x: 88, y: 844});
    assert.deepEqual(paths[0], {x: 1, y: 33});
    assert.deepEqual(views[1].frame, {x: 11, y: 3, width: 34, height: 34});
    assert.equal(views[3].text, 'AI');
    const normal = views[2].fillColor;
    overlay.show(100, 200, true);
    assert.notDeepEqual(views[2].fillColor, normal);
    overlay.close();
    assert.ok(closed);
});

test('managed-session overlay stays visible, follows the cursor, and signals readiness', () => {
    const views = [], origins = [], paths = [], markers = [];
    const stopped = new Error('test stop after first frame');
    const panel = {contentView: {addSubview: view => views.push(view)}, setFrameOrigin: point => origins.push(point),
        orderFrontRegardless() {}, displayIfNeeded() {}};
    const path = {moveToPoint: point => paths.push(point), lineToPoint: point => paths.push(point)};
    const request = {action: '_pointer.session', readyPath: '/private/session/ready'};
    const $ = Object.assign(value => Object.assign(new String(value), {dataUsingEncoding: () => value}), {
        NSFileHandle: {fileHandleWithStandardInput: {readDataToEndOfFile: ''}},
        NSString: {alloc: {initWithDataEncoding: () => JSON.stringify(request)}},
        NSFileManager: {defaultManager: {createFileAtPathContentsAttributes: (...args) => {
            assert.notEqual(args[2], null);
            markers.push(args[0]); return true;
        }}},
        NSApplication: {sharedApplication: {setActivationPolicy() {}}},
        NSPanel: {alloc: {initWithContentRectStyleMaskBackingDefer: () => panel}},
        NSBox: {alloc: {initWithFrame: frame => ({frame})}},
        NSImage: {alloc: {initWithSize: size => ({size})}},
        NSImageView: {alloc: {initWithFrame: frame => ({frame})}},
        NSBezierPath: {bezierPath: path},
        NSColor: {clearColor: {}, whiteColor: {}, colorWithSRGBRedGreenBlueAlpha: (...args) => ({args})},
        NSTextField: {labelWithString: text => ({text: String(text)})},
        NSFont: {boldSystemFontOfSize: size => ({size})},
        NSScreen: {screens: {objectAtIndex: () => ({frame: {size: {height: 600}}})}},
        CGEventCreate: () => ({}), CGEventGetLocation: () => ({x: 70, y: 90}),
        CGEventSourceButtonState: () => false, CGPreflightPostEventAccess: () => true,
        CGPointMake: (x, y) => ({x, y}), NSMakeRect: (x,y,width,height) => ({x,y,width,height}),
        NSMakeSize: (width,height) => ({width,height}), NSMakePoint: (x,y) => ({x,y})
    });
    const context = vm.createContext({$, ObjC: {import() {}, unwrap: x => x}, Application: () => ({UIElementsEnabled: () => true}),
        delay: () => { throw stopped; }});
    vm.runInContext(source, context);
    assert.throws(context.run, error => error === stopped);
    assert.deepEqual(origins[0], {x: 58, y: 474});
    assert.deepEqual(markers, ['/private/session/ready']);
    assert.equal(views[3].text, 'AI');
});
