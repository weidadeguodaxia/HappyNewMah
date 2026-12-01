import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer, request } from 'node:http';
import { once } from 'node:events';
import { createLanPreview } from '../scripts/lan-preview.mjs';

test('public ingress isolates HTTPS sessions from tenant cookies and preserves strict origin checks', async t => {
  const calls = [];
  const upstream = createServer((req, res) => {
    calls.push(req.headers);
    req.resume();
    res.writeHead(200, { 'Set-Cookie': 'hm_session=token; HttpOnly; SameSite=Strict; Path=/' });
    res.end('ok');
  });
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening');
  const upstreamOrigin = `http://127.0.0.1:${upstream.address().port}`;
  const ingress = createLanPreview({ upstreamOrigin });
  ingress.listen(0, '127.0.0.1'); await once(ingress, 'listening');
  t.after(async () => {
    await new Promise(resolve => ingress.close(resolve));
    await new Promise(resolve => upstream.close(resolve));
  });
  const send = (headers = {}, path = '/api/session', method = 'GET') => new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port: ingress.address().port, path, method,
      headers: { Host: 'hnm.151051.xyz', ...headers } }, res => {
      res.resume(); res.on('end', () => resolve({ status: res.statusCode, cookies: res.headers['set-cookie'] }));
    });
    req.on('error', reject); req.end();
  });
  const response = await send({ Cookie: 'hm_session=tenant-injected; __Host-hm_session=legitimate', Origin: 'https://hnm.151051.xyz' });
  assert.equal(response.status, 200);
  assert.equal(calls[0].cookie, 'hm_session=legitimate');
  assert.equal(calls[0].origin, upstreamOrigin);
  assert.match(response.cookies[0], /^__Host-hm_session=token;/);
  assert.match(response.cookies[0], /; Secure$/);
  assert.match(response.cookies[0], /; Path=\//);
  assert.doesNotMatch(response.cookies[0], /Domain=/i);
  await send({ Cookie: 'hm_session=tenant-injected' });
  assert.equal(calls[1].cookie, undefined);
  for (const headers of [
    { Origin: 'https://evil.site.hnm.151051.xyz', 'Sec-Fetch-Site': 'same-site' },
    { Origin: 'http://10.88.2.8:4174' },
    { Cookie: '__Host-hm_session=one; __Host-hm_session=two' },
    {},
  ]) assert.equal((await send(headers, '/api/login', 'POST')).status, 403);
  assert.equal((await send({}, '/internal/model-route/test')).status, 404);
  assert.equal(calls.length, 2, 'untrusted requests never reach the application');
  assert.equal((await send({ 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document' }, '/')).status, 200);
  assert.equal((await send({ 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'cors', 'Sec-Fetch-Dest': 'empty' })).status, 403);
  assert.equal(calls.length, 3, 'external links may open the site, but cross-site API fetches remain denied');
});
