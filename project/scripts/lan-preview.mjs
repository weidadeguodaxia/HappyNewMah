import { createServer, request as upstreamRequest } from 'node:http';
import { isIP } from 'node:net';
import { pathToFileURL } from 'node:url';

// Development LAN entrypoint. The application remains on loopback, and keeps
// its session and CSRF checks. Only an exact accepted public Origin is mapped
// to the application's canonical origin; arbitrary browser origins are denied.
export function createLanPreview({ origin = 'http://10.88.2.8:4174', upstreamOrigin = 'http://127.0.0.1:4174', publicOrigin = 'https://hnm.151051.xyz' } = {}) {
  const publicUrl = new URL(origin), upstream = new URL(upstreamOrigin);
  const external = new URL(publicOrigin);
  const privateAddress = /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/;
  if (publicUrl.protocol !== 'http:' || publicUrl.origin !== origin || isIP(publicUrl.hostname) !== 4 || !privateAddress.test(publicUrl.hostname)) throw new Error('Preview requires an exact private IPv4 HTTP origin');
  if (upstream.protocol !== 'http:' || upstream.hostname !== '127.0.0.1' || upstream.origin !== upstreamOrigin) throw new Error('Preview upstream must be loopback HTTP');
  if (external.protocol !== 'https:' || external.origin !== publicOrigin || external.username || external.password || isIP(external.hostname)) throw new Error('Public entry requires an exact HTTPS hostname origin');
  function headersWithoutHopByHop(headers) {
    const copy = { ...headers };
    const nominated = String(copy.connection || '').toLowerCase().split(',').map(value => value.trim());
    for (const key of [...nominated, 'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade', 'forwarded', 'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto']) delete copy[key];
    return copy;
  }
  const server = createServer((request, response) => {
    const reject = (status, code) => {
      response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'Connection': 'close' });
      response.end(JSON.stringify({ error: { code, message: '预览入口请求未通过校验' } }));
    };
    const isPublic = request.headers.host === external.host;
    if (!isPublic && request.headers.host !== publicUrl.host) return reject(403, 'HOST_INVALID');
    const expectedOrigin = isPublic ? publicOrigin : origin;
    if (!request.url?.startsWith('/') || request.url.startsWith('//')) return reject(400, 'PATH_INVALID');
    if (!['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(request.method)) return reject(405, 'METHOD_NOT_ALLOWED');
    const mutation = !['GET', 'HEAD'].includes(request.method);
    const publicNavigation = isPublic && !mutation && !request.headers.origin && request.headers['sec-fetch-mode'] === 'navigate' && request.headers['sec-fetch-dest'] === 'document';
    if ((request.headers.origin && request.headers.origin !== expectedOrigin) ||
        (mutation && request.headers.origin !== expectedOrigin) || (request.headers['sec-fetch-site'] === 'cross-site' && !publicNavigation)) return reject(403, 'ORIGIN_INVALID');
    if (isPublic && /^\/internal(?:\/|$)/.test(request.url)) return reject(404, 'NOT_FOUND');
    // Do not allow Connection to nominate end-to-end security headers away.
    const headers = headersWithoutHopByHop(request.headers);
    headers.host = upstream.host;
    if (request.headers.origin) headers.origin = upstream.origin;
    for (const name of ['cookie', 'x-csrf-token', 'sec-fetch-site', 'content-type', 'content-length', 'idempotency-key']) {
      if (request.headers[name] !== undefined) headers[name] = request.headers[name];
    }
    if (isPublic) {
      // Public sessions use the browser-enforced __Host prefix. A user site
      // cannot inject a parent-domain session cookie into the control plane.
      const sessions = String(request.headers.cookie || '').split(';').map(value => value.trim()).filter(value => value.startsWith('__Host-hm_session='));
      if (sessions.length > 1) return reject(403, 'COOKIE_INVALID');
      delete headers.cookie;
      if (sessions.length === 1) headers.cookie = sessions[0].replace(/^__Host-hm_session=/, 'hm_session=');
    }
    const outgoing = upstreamRequest({ hostname: upstream.hostname, port: upstream.port || 80,
      method: request.method, path: request.url, headers }, incoming => {
      const responseHeaders = headersWithoutHopByHop(incoming.headers);
      if (isPublic && responseHeaders['set-cookie']) {
        responseHeaders['set-cookie'] = responseHeaders['set-cookie'].map(value => {
          if (!/^hm_session=/.test(value)) return value;
          return value.replace(/^hm_session=/, '__Host-hm_session=').replace(/;\s*(?:Domain|Path)=[^;]*/gi, '').replace(/;\s*Secure(?=;|$)/gi, '') + '; Path=/; Secure';
        });
      }
      response.writeHead(incoming.statusCode, responseHeaders);
      incoming.on('error', () => response.destroy());
      incoming.pipe(response);
    });
    outgoing.setTimeout(20000, () => outgoing.destroy(new Error('Upstream timeout')));
    outgoing.on('error', () => {
      if (!response.headersSent) reject(502, 'UPSTREAM_UNAVAILABLE'); else response.destroy();
    });
    request.on('aborted', () => outgoing.destroy());
    request.on('error', () => outgoing.destroy());
    response.on('close', () => { if (!response.writableFinished) outgoing.destroy(); });
    request.pipe(outgoing);
  });
  server.requestTimeout = 15000;
  server.headersTimeout = 10000;
  return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const origin = 'http://10.88.2.8:4174';
  const server = createLanPreview({ origin });
  server.on('error', () => { console.error('LAN preview could not start'); process.exitCode = 1; });
  server.listen(4174, '10.88.2.8', () => console.log(`LAN preview ready: ${origin}`));
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => {
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(1), 5000).unref();
  });
}
