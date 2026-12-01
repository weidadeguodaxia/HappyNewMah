ObjC.import('Foundation');
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
try { ObjC.bindFunction('CGPreflightPostEventAccess', ['bool', []]); } catch (_) {}

function pointerPosition() {
    return $.CGEventGetLocation($.CGEventCreate(null));
}

function postMouse(type, x, y) {
    const event = $.CGEventCreateMouseEvent(null, type, $.CGPointMake(x, y), 0);
    if (!event) throw Error('Cannot create mouse event');
    $.CGEventPost(0, event);
}

function pointerOverlay(height) {
    const app = $.NSApplication.sharedApplication;
    app.setActivationPolicy(2); // background helper must never activate the app
    const panel = $.NSPanel.alloc.initWithContentRectStyleMaskBackingDefer($.NSMakeRect(0, 0, 72, 50), 128, 2, false);
    panel.opaque = false;
    panel.backgroundColor = $.NSColor.clearColor;
    panel.hasShadow = false;
    panel.ignoresMouseEvents = true;
    panel.hidesOnDeactivate = false;
    panel.level = 25;
    panel.collectionBehavior = 257; // all Spaces, including full-screen apps
    const halo = $.NSBox.alloc.initWithFrame($.NSMakeRect(0, 24, 24, 24));
    halo.boxType = 4;
    halo.titlePosition = 0;
    halo.borderType = 0;
    halo.cornerRadius = 12;
    panel.contentView.addSubview(halo);
    // Draw an original arrow rather than reusing the system cursor. The tip
    // is at (12,36) in panel coordinates, exactly at the real mouse position.
    const arrowImage = $.NSImage.alloc.initWithSize($.NSMakeSize(34, 34));
    arrowImage.lockFocus;
    const path = $.NSBezierPath.bezierPath;
    path.moveToPoint($.NSMakePoint(1, 33));
    [[1,8],[7,14],[13,2],[18,4],[12,16],[23,16]].forEach(function(p) { path.lineToPoint($.NSMakePoint(p[0], p[1])); });
    path.closePath;
    $.NSColor.colorWithSRGBRedGreenBlueAlpha(37/255, 99/255, 235/255, 1).set;
    path.fill;
    $.NSColor.whiteColor.set;
    path.lineWidth = 2;
    path.stroke;
    arrowImage.unlockFocus;
    const arrow = $.NSImageView.alloc.initWithFrame($.NSMakeRect(11, 3, 34, 34));
    arrow.image = arrowImage;
    panel.contentView.addSubview(arrow);
    const badge = $.NSBox.alloc.initWithFrame($.NSMakeRect(36, 23, 32, 22));
    badge.boxType = 4; badge.titlePosition = 0; badge.borderType = 0; badge.cornerRadius = 5;
    panel.contentView.addSubview(badge);
    const label = $.NSTextField.labelWithString($('AI'));
    label.frame = $.NSMakeRect(36, 26, 32, 16);
    label.alignment = 1;
    label.textColor = $.NSColor.whiteColor;
    label.font = $.NSFont.boldSystemFontOfSize(11);
    panel.contentView.addSubview(label);
    return {
        show: function(x, y, down) {
            halo.fillColor = down ? $.NSColor.colorWithSRGBRedGreenBlueAlpha(37/255, 99/255, 235/255, 1) : $.NSColor.colorWithSRGBRedGreenBlueAlpha(237/255, 244/255, 1, 1);
            badge.fillColor = down ? $.NSColor.colorWithSRGBRedGreenBlueAlpha(37/255, 99/255, 235/255, 1) : $.NSColor.colorWithSRGBRedGreenBlueAlpha(27/255, 37/255, 53/255, 1);
            panel.setFrameOrigin($.NSMakePoint(x-12, height-y-36));
            panel.orderFrontRegardless;
            panel.displayIfNeeded;
        },
        close: function() { panel.orderOut(null); }
    };
}

function followPointer(steps, dragging, overlay) {
    const started = Date.now();
    steps.forEach(function(step) {
        const remaining = step.ms - (Date.now() - started);
        if (remaining > 0) delay(remaining / 1000);
        postMouse(dragging ? 6 : 5, step.x, step.y); // left-dragged / moved
        overlay.show(step.x, step.y, dragging);
    });
}

function run() {
    const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const request = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding)));
    const p = request.params, events = Application('System Events');
    // This internal cleanup remains available after cancellation, independent
    // of System Events. These action names are never in the remote allowlist.
    if (request.action === '_pointer.release') {
        const pos = pointerPosition();
        postMouse(2, pos.x, pos.y);
        return;
    }
    if (request.action === '_pointer.session') {
        let stage = 'input-check';
        try {
            if (!$.CGPreflightPostEventAccess()) {
                stage = 'mouse-permission';
                throw Error('Mouse event permission required');
            }
            stage = 'display';
            const frame = $.NSScreen.screens.objectAtIndex(0).frame;
            stage = 'overlay-create';
            const overlay = pointerOverlay(frame.size.height);
            stage = 'overlay-show';
            const initial = pointerPosition();
            overlay.show(Math.round(initial.x), Math.round(initial.y), $.CGEventSourceButtonState(0, 0));
            stage = 'ready-write';
            const marker = $('ready').dataUsingEncoding($.NSUTF8StringEncoding);
            if (!$.NSFileManager.defaultManager.createFileAtPathContentsAttributes(request.readyPath, marker, $({}))) throw Error('Cannot mark pointer overlay ready');
            stage = 'follow';
            while (true) {
                const pos = pointerPosition();
                overlay.show(Math.round(pos.x), Math.round(pos.y), $.CGEventSourceButtonState(0, 0));
                delay(0.04);
            }
        } catch (error) {
            try { $.NSFileHandle.fileHandleWithStandardError.writeData($('HNM_POINTER_FAILURE:'+stage+'\n').dataUsingEncoding($.NSUTF8StringEncoding)); } catch (_) {}
            throw error;
        }
    }
    if (request.action === '_pointer.state') {
        const pos = pointerPosition(), frame = $.NSScreen.screens.objectAtIndex(0).frame;
        return JSON.stringify({x: Math.round(pos.x), y: Math.round(pos.y), width: Math.round(frame.size.width), height: Math.round(frame.size.height)});
    } else if (request.action === 'desktop.type') {
        if (typeof p.text !== 'string' || p.text.length > 8192) throw Error('Invalid text');
        events.keystroke(p.text);
    } else if (['desktop.move', 'desktop.click', 'desktop.drag'].indexOf(request.action) !== -1) {
        // The screenshot is the main display; divide Retina pixels by its scale.
        const frame = $.NSScreen.screens.objectAtIndex(0).frame;
        if (!Number.isInteger(p.x) || !Number.isInteger(p.y) || p.x < 0 || p.y < 0 || p.x >= frame.size.width || p.y >= frame.size.height) throw Error('Invalid main-display coordinates');
        if (request.action === 'desktop.drag' && (!Number.isInteger(p.toX) || !Number.isInteger(p.toY) || p.toX < 0 || p.toY < 0 || p.toX >= frame.size.width || p.toY >= frame.size.height)) throw Error('Invalid drag destination');
        if (!request.pointer || !Array.isArray(request.pointer.approach)) throw Error('Missing pointer path');
        if (!$.CGPreflightPostEventAccess()) throw Error('Mouse event permission required');
        const overlay = request.sessionOverlay ? {show: function() {}, close: function() {}} : pointerOverlay(frame.size.height);
        try {
            const initial = pointerPosition();
            overlay.show(initial.x, initial.y, false);
            followPointer(request.pointer.approach, false, overlay);
            if (request.action !== 'desktop.move') {
                let pressed = false;
                try {
                    // Persist before pressing so the parent can release after
                    // osascript is killed; cancelling the approach sends no up.
                    const marker = $('pressed').dataUsingEncoding($.NSUTF8StringEncoding);
                    if (!$.NSFileManager.defaultManager.createFileAtPathContentsAttributes(request.pressStatePath, marker, $({}))) throw Error('Cannot journal mouse press');
                    pressed = true;
                    postMouse(1, p.x, p.y); // left down
                    overlay.show(p.x, p.y, true);
                    delay(0.07);
                    if (request.action === 'desktop.drag') followPointer(request.pointer.drag, true, overlay);
                } finally {
                    if (pressed) {
                        const pos = pointerPosition();
                        postMouse(2, pos.x, pos.y); // release at actual position, also on errors
                        $.NSFileManager.defaultManager.removeItemAtPathError(request.pressStatePath, null);
                    }
                }
            }
        } finally { overlay.close(); }
    } else if (request.action === 'desktop.key') {
        if (!Array.isArray(p.keys) || p.keys.length < 1 || p.keys.length > 4) throw Error('Invalid keys');
        const modifiers = {CMD: 'command down', COMMAND: 'command down', CTRL: 'control down', ALT: 'option down', OPTION: 'option down', SHIFT: 'shift down'};
        const codes = {ENTER:36, TAB:48, SPACE:49, BACKSPACE:51, ESC:53, ESCAPE:53, DELETE:117, HOME:115, END:119, PAGEUP:116, PAGEDOWN:121, LEFT:123, RIGHT:124, DOWN:125, UP:126};
        const using = [], keys = [];
        p.keys.forEach(function(value) { const key = value.toUpperCase(); if (modifiers[key]) using.push(modifiers[key]); else keys.push(key); });
        if (keys.length !== 1) throw Error('One non-modifier key required');
        const key = keys[0];
        if (codes[key] !== undefined) events.keyCode(codes[key], {using: using});
        else if (/^[A-Z0-9]$/.test(key)) events.keystroke(key.toLowerCase(), {using: using});
        else throw Error('Unsupported key');
    } else throw Error('Unsupported action');
}
