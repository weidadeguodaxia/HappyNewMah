import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';

// Minimal render harness for capability negotiation. This is not a browser or
// a substitute for layout / interactive end-to-end acceptance.
async function renderFixture(runtimeEnabled, profiles) {
  const source = await readFile(new URL('../web/app.js', import.meta.url), 'utf8');
  const node = () => ({ innerHTML: '', open: false, querySelector: () => node(), querySelectorAll: () => [], addEventListener() {} });
  const app = node(), dialog = node(), notice = node();
  const requests = [];
  const user = { id: 'user-1', displayName: 'Test account', role: 'user', status: 'active' };
  const legacy = { id: 'profile-1', ownerId: user.id, displayName: 'Legacy reservation', status: 'reserved' };
  const data = {
    '/api/session': { user, csrfToken: 'test-csrf', policy: {profileLimit:3,permissions:{createProfile:true,deleteProfile:true}}, ...(runtimeEnabled ? {runtimeEnabled:true} : {}) },
    '/api/profiles': { profiles: profiles || [legacy], runtimeEnabled },
    '/api/runtimes': { runtimes: [] },
    '/api/operations': { operations: [] },
  };
  await vm.runInNewContext(source, {
    document: { querySelector: selector => ({'#app':app,'#dialog':dialog,'#notice':notice})[selector] },
    fetch: async path => {
      requests.push(path);
      if (!runtimeEnabled && ['/api/runtimes','/api/operations'].includes(path)) throw new Error('Unsupported by deployed P1 server');
      return { ok:true, json:async () => data[path] };
    },
    setTimeout, clearTimeout, console,
  });
  return { requests, html: app.innerHTML };
}
test('updated static workbench remains usable with a running P1 server', async () => {
  const result = await renderFixture(false);
  assert.deepEqual(result.requests, ['/api/session','/api/session','/api/profiles']);
  assert.match(result.html, /Legacy reservation/);
  assert.match(result.html, /<strong>0 \/ 1<\/strong>/);
  assert.ok(!result.html.includes('data-environment='));
});
test('workbench negotiates runtime APIs only after authenticated capability advertisement', async () => {
  const result = await renderFixture(true);
  assert.ok(result.requests.includes('/api/runtimes'));
  assert.ok(result.requests.includes('/api/operations'));
  assert.match(result.html, /data-environment="initialize"/);
  assert.match(result.html, /确认正式创建/);
});

test('workbench shows unverified process state instead of a running badge', async () => {
  const result = await renderFixture(true,[{id:'test',ownerId:'user-1',kind:'child',nativeName:'p-test',displayName:'Uncertain process',status:'running',stateVerified:false,lastError:'PROFILE_STATE_NOT_CONFIRMED'}]);
  assert.match(result.html, /状态待核对/);
  assert.doesNotMatch(result.html, /<span class="badge warning">运行中<\/span>/);
});
test('workbench distinguishes process failure from the last known lifecycle state', async () => {
  const result = await renderFixture(true,[{id:'test',ownerId:'user-1',kind:'default',nativeName:'default',displayName:'Failed process',status:'running',stateVerified:false,lastError:'PROFILE_PROCESS_FAILED'}]);
  assert.match(result.html, /进程异常/);
  assert.doesNotMatch(result.html, /<span class="badge warning">运行中<\/span>/);
});
