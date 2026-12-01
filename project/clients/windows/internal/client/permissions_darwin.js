ObjC.import('Foundation');

function bindPermissionFunction(name, signature) {
    // Bind recent C APIs explicitly: system JXA metadata can lag behind the SDK.
    try { ObjC.bindFunction(name, signature); } catch (_) {}
}

function permissionState(check) {
    try {
        const value = check();
        if (value === true || value === 1) return 'allowed';
        if (value === false || value === 0) return 'missing';
        return 'unknown';
    }
    catch (_) { return 'unknown'; }
}

function automationState(request) {
    try {
        ObjC.import('AppKit');
        ObjC.import('CoreServices');
        bindPermissionFunction('AEDeterminePermissionToAutomateTarget', ['int', ['void *', 'unsigned int', 'unsigned int', 'bool']]);
        const target = $.NSAppleEventDescriptor.descriptorWithBundleIdentifier('com.apple.systemevents');
        // Apple requires a running target. Launch only after an explicit user
        // request; preflight may otherwise return procNotFound (unknown).
        if (request) Application('System Events').launch();
        // Wildcards query all events: some individual events are exempt from TCC.
        const status = Number($.AEDeterminePermissionToAutomateTarget(target.aeDesc, 0x2a2a2a2a, 0x2a2a2a2a, !!request));
        if (status === 0) return 'allowed';
        if (status === -1743 || status === -1744) return 'missing';
        return 'unknown';
    } catch (_) {
        // Some JXA bridges cannot expose this C API. A user-triggered read can
        // request Automation safely, but cannot prove that all events are allowed.
        if (request) {
            try { Application('System Events').UIElementsEnabled(); }
            catch (error) { if (Number(error.errorNumber) === -1743) return 'missing'; }
        }
        return 'unknown';
    }
}

function run(argv) {
    const request = argv[0] || '';
    try { ObjC.import('ApplicationServices'); } catch (_) {}
    try { ObjC.import('CoreGraphics'); } catch (_) {}
    ['AXIsProcessTrusted', 'CGPreflightPostEventAccess', 'CGPreflightScreenCaptureAccess',
        'CGRequestPostEventAccess', 'CGRequestScreenCaptureAccess'].forEach(function(name) { bindPermissionFunction(name, ['bool', []]); });
    bindPermissionFunction('AXIsProcessTrustedWithOptions', ['bool', ['id']]);
    if (request === 'accessibility') {
        try { $.AXIsProcessTrustedWithOptions($({AXTrustedCheckOptionPrompt: true})); } catch (_) {}
        try { $.CGRequestPostEventAccess(); } catch (_) {}
    }
    if (request === 'screenRecording') {
        try { $.CGRequestScreenCaptureAccess(); } catch (_) {}
    }
    return JSON.stringify({
        accessibility: permissionState(function() { return $.AXIsProcessTrusted(); }),
        mouseControl: permissionState(function() { return $.CGPreflightPostEventAccess(); }),
        automation: automationState(request === 'automation'),
        screenRecording: permissionState(function() { return $.CGPreflightScreenCaptureAccess(); })
    });
}
