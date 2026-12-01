import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer, request as httpRequest } from 'node:http';
import { once } from 'node:events';
import { createLanPreview } from '../scripts/lan-preview.mjs';

test('LAN preview validates public host/origin and preserves application authorization', async t => {
  const calls = [];
  const upstream = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    calls.push({ headers: request.headers, body });
    response.writeHead(200, { 'Content-Type': 'application/json', 'Set-Cookie': 'hm_session=test; HttpOnly; SameSite=Strict; Path=/' });
    response.end(JSON.stringify({ ok: true }));
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const upstreamOrigin = `http://127.0.0.1:${upstream.address().port}`;
  const origin = 'http://10.88.2.8:4174';
  const preview = createLanPreview({ origin, upstreamOrigin });
  preview.listen(0, '127.0.0.1'); await once(preview, 'listening');
  t.after(async () => {
    await new Promise(resolve => preview.close(resolve));
    await new Promise(resolve => upstream.close(resolve));
  });
  const base = `http://127.0.0.1:${preview.address().port}`;
  const headers = { Host: '10.88.2.8:4174' };
  // Node fetch restricts overriding Host; use the HTTP client to exercise the
  // proxy's exact public-host validation through a local ephemeral test port.
  const send = (url, options = {}) => new Promise((resolve, reject) => {
    const request = httpRequest(url, { method: options.method || 'GET', headers: options.headers }, response => {
      response.resume();
      response.on('end', () => resolve({ status: response.statusCode, headers: { get: key => response.headers[key] } }));
    });
    request.on('error', reject);
    request.end(options.body);
  });
  const result = await send(`${base}/api/login`, { method: 'POST', headers: { ...headers, Origin: origin, Cookie: 'hm_session=original', 'X-CSRF-Token': 'csrf', 'Content-Type': 'application/json', 'X-Forwarded-Host': 'evil.example' }, body: '{"example":true}' });
  assert.equal(result.status, 200);
  assert.match(result.headers.get('set-cookie')[0], /HttpOnly/);
  assert.equal(calls[0].headers.origin, upstreamOrigin);
  assert.equal(calls[0].headers.cookie, 'hm_session=original');
  assert.equal(calls[0].headers['x-csrf-token'], 'csrf');
  assert.equal(calls[0].headers['x-forwarded-host'], undefined);
  assert.equal(calls[0].body, '{"example":true}');
  for (const options of [
    { method: 'POST', headers: { ...headers, Origin: 'http://evil.example' } },
    { method: 'POST', headers },
    { headers: { Host: 'evil.example' } },
    { headers: { ...headers, 'Sec-Fetch-Site': 'cross-site' } },
    { method: 'POST', headers: { ...headers, Origin: origin, 'Sec-Fetch-Site': 'cross-site' } },
  ]) assert.equal((await send(`${base}/api/login`, options)).status, 403);
  assert.equal(calls.length, 1, 'rejected requests must never reach the authenticated application');
  assert.equal((await send(`${base}/api/health`, { headers })).status, 200);
  assert.equal(calls[1].headers.origin, undefined);
});
test('preview cannot be configured as an arbitrary upstream or public bind proxy', () => {
  assert.throws(() => createLanPreview({ origin: 'http://0.0.0.0:4174' }));
  assert.throws(() => createLanPreview({ upstreamOrigin: 'http://example.com' }));
  assert.throws(() => createLanPreview({ origin: 'http://10.88.2.8:4174/path' }));
});

test('guidance PUT passes through private and public entries with origin and application CSRF checks', async t => {
  const calls = [];
  const upstream = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    calls.push({ method: request.method, path: request.url, headers: request.headers, body });
    // Model the application's authorization boundary; the entry must keep
    // both the session and CSRF header intact rather than bypassing them.
    const authorized = request.headers.cookie === 'hm_session=session' && request.headers['x-csrf-token'] === 'csrf';
    response.writeHead(authorized ? 200 : 403, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify({ ok: authorized }));
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const upstreamOrigin = `http://127.0.0.1:${upstream.address().port}`;
  const preview = createLanPreview({ upstreamOrigin });
  preview.listen(0, '127.0.0.1'); await once(preview, 'listening');
  t.after(async () => {
    await new Promise(resolve => preview.close(resolve));
    await new Promise(resolve => upstream.close(resolve));
  });
  const send = (path, headers, body, method = 'PUT') => new Promise((resolve, reject) => {
    const request = httpRequest({ hostname: '127.0.0.1', port: preview.address().port, path, method, headers }, response => {
      response.resume(); response.on('end', () => resolve(response.statusCode));
    });
    request.on('error', reject); request.end(body);
  });
  const body = JSON.stringify({ content: '个人中文偏好', expectedRevision: 'a'.repeat(64) });
  for (const entry of [
    { host: '10.88.2.8:4174', origin: 'http://10.88.2.8:4174', cookie: 'hm_session=session' },
    { host: 'hnm.151051.xyz', origin: 'https://hnm.151051.xyz', cookie: '__Host-hm_session=session' },
  ]) {
    const headers = { Host: entry.host, Origin: entry.origin, Cookie: entry.cookie, 'X-CSRF-Token': 'csrf', 'Content-Type': 'application/json' };
    for (const path of ['/api/codex/00000000-0000-4000-8000-000000000000/personalization', '/api/admin/global-agents']) {
      assert.equal(await send(path, headers, body), 200);
      const forwarded = calls.at(-1);
      assert.equal(forwarded.method, 'PUT');
      assert.equal(forwarded.path, path);
      assert.equal(forwarded.body, body);
      assert.equal(forwarded.headers.origin, upstreamOrigin);
      assert.equal(forwarded.headers.cookie, 'hm_session=session');
      assert.equal(forwarded.headers['x-csrf-token'], 'csrf');
      const count = calls.length;
      for (const invalid of [
        { ...headers, Origin: 'https://untrusted.example' },
        { ...headers, Origin: '' },
        { ...headers, 'Sec-Fetch-Site': 'cross-site' },
      ]) assert.equal(await send(path, invalid, body), 403);
      assert.equal(await send(path, headers, body, 'TRACE'), 405);
      assert.equal(calls.length, count, 'invalid entry requests must not reach the application');
      const noCsrf = { ...headers }; delete noCsrf['X-CSRF-Token'];
      assert.equal(await send(path, noCsrf, body), 403, 'application CSRF rejection must survive the proxy');
      assert.equal(calls.length, count + 1);
    }
  }
});
