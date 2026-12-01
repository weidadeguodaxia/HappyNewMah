// Tests permission state handling and consent boundaries, not macOS TCC itself.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname+'/permissions_darwin.js', 'utf8');

function check(options = {}, request = '') {
    const actions = [], preflight = [];
    const $ = Object.assign(value => value, {
        AXIsProcessTrusted: () => options.ax !== false,
        CGPreflightPostEventAccess: () => options.mouse !== false,
        CGPreflightScreenCaptureAccess: () => options.screen !== false,
        AXIsProcessTrustedWithOptions: () => actions.push('accessibility'),
        CGRequestPostEventAccess: () => actions.push('mouse'),
        CGRequestScreenCaptureAccess: () => actions.push('screen'),
        NSAppleEventDescriptor: {descriptorWithBundleIdentifier: id => ({aeDesc: {id}})},
        AEDeterminePermissionToAutomateTarget: (target, eventClass, eventID, ask) => {
            preflight.push({target, eventClass, eventID, ask});
            if (options.apiError) throw Error('unavailable C bridge');
            return options.automation || 0;
        }
    });
    if (options.unavailableScreen) delete $.CGPreflightScreenCaptureAccess;
    if (options.badMouseResult) $.CGPreflightPostEventAccess = () => undefined;
    const context = vm.createContext({$, ObjC: {import() {}, bindFunction() {}}, Application: () => ({
        launch: () => actions.push('launch'),
        UIElementsEnabled: () => { actions.push('automation-read'); if (options.denied) throw {errorNumber: -1743}; return true; }
    })});
    vm.runInContext(source, context);
    return {states: JSON.parse(context.run([request])), actions, preflight};
}

test('startup queries every permission without launching apps or requesting consent', () => {
    const result = check();
    assert.deepEqual(Object.values(result.states), ['allowed','allowed','allowed','allowed']);
    assert.deepEqual(result.actions, []);
    assert.equal(result.preflight[0].ask, false);
    assert.equal(result.preflight[0].eventClass, 0x2a2a2a2a);
    assert.equal(result.preflight[0].eventID, 0x2a2a2a2a);
});

test('missing and uncheckable permissions stay distinct and independent', () => {
    for (const code of [-1743, -1744]) {
        const result = check({ax:false, mouse:true, automation:code, screen:false});
        assert.deepEqual(result.states, {accessibility:'missing', mouseControl:'allowed', automation:'missing', screenRecording:'missing'});
        assert.deepEqual(result.actions, []);
    }
    for (const options of [{automation:-600}, {automation:-50}, {apiError:true}]) {
        const result = check({...options, unavailableScreen:true, badMouseResult:true});
        assert.equal(result.states.accessibility, 'allowed');
        assert.equal(result.states.automation, 'unknown');
        assert.equal(result.states.screenRecording, 'unknown');
        assert.equal(result.states.mouseControl, 'unknown');
        assert.deepEqual(result.actions, []);
    }
});

test('only the explicitly selected permission can request authorization', () => {
    assert.deepEqual(check({}, 'accessibility').actions, ['accessibility','mouse']);
    assert.deepEqual(check({}, 'screenRecording').actions, ['screen']);
    const result = check({}, 'automation');
    assert.deepEqual(result.actions, ['launch']);
    assert.equal(result.preflight[0].ask, true);
    assert.deepEqual(check({}, 'unexpected').actions, []);
});

test('safe Automation fallback never equates an exempt read with full authorization', () => {
    const success = check({apiError:true}, 'automation');
    assert.deepEqual(success.actions, ['launch','automation-read']);
    assert.equal(success.states.automation, 'unknown');
    assert.equal(check({apiError:true, denied:true}, 'automation').states.automation, 'missing');
});
