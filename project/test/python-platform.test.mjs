// Cross-language regression: same external contract as the previous implementation.
import test from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { createPool, migrate } from '../server/db.mjs';
import { hashPassword } from '../server/security.mjs';
import { createApp } from './helpers/python.mjs';

const origin = 'http://127.0.0.1:4174';
const permissions = Object.fromEntries([
  'createProfile', 'editProfile', 'startProfile', 'deleteProfile',
  'invokeModel', 'bindChannels', 'shareMemory',
].map((name) => [name, true]));
const password = 'Test-only-password-87!';

// Integration tests always use an isolated, randomly named schema. They never
// truncate or migrate the configured application schema.
test('FastAPI: legacy platform authorization contract', {
  skip: !process.env.DATABASE_URL && 'Set DATABASE_URL to run PostgreSQL integration tests',
}, async (t) => {
  const schema = `hm_test_${randomUUID().replaceAll('-', '')}`;
  const pool = createPool({ schema });
  let server;
  t.after(async () => {
    if (server?.listening) {
      await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
    }
    try {
      await pool.query(`DROP SCHEMA IF EXISTS "${schema}" CASCADE`);
    } finally {
      await pool.end();
    }
  });
  await migrate(pool);
  const { rows: [standard] } = await pool.query('SELECT id FROM user_groups WHERE is_default = true');
  assert.ok(standard, 'migration seeds the default group');
  const adminId = randomUUID();
  await pool.query(
    'INSERT INTO users (id, username, display_name, password_hash, role, status, group_id) VALUES ($1, $2, $3, $4, $5, $6, $7)',
    [adminId, 'test_admin', 'Test administrator', await hashPassword(password), 'admin', 'active', standard.id],
  );
  server = createApp({ pool, origin, secureCookies: false });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const base = `http://127.0.0.1:${server.address().port}`;

  async function request(path, { method = 'GET', body, session, csrf = true, headers = {} } = {}) {
    const response = await fetch(`${base}${path}`, {
      method,
      headers: {
        Origin: origin,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(session?.cookie ? { Cookie: session.cookie } : {}),
        ...(session?.csrfToken && csrf ? { 'X-CSRF-Token': session.csrfToken } : {}),
        ...headers,
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const text = await response.text();
    let data;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    return { status: response.status, data, headers: response.headers, text };
  }
  function success(result) {
    assert.ok(result.status >= 200 && result.status < 300, `Unexpected response ${result.status}: ${JSON.stringify(result.data)}`);
    return result.data;
  }
  async function login(username) {
    const result = await request('/api/login', { method: 'POST', body: { username, password } });
    const data = success(result);
    const cookie = result.headers.get('set-cookie')?.split(';')[0];
    assert.ok(cookie, 'login sets a session cookie');
    assert.ok(data.csrfToken, 'login returns CSRF token');
    assert.match(result.headers.get('set-cookie'), /HttpOnly/i);
    assert.match(result.headers.get('set-cookie'), /SameSite=(Strict|Lax)/i);
    return { cookie, csrfToken: data.csrfToken, user: data.user };
  }
  const admin = await login('test_admin');
  async function createUser(username, groupId = standard.id) {
    return success(await request('/api/admin/users', {
      method: 'POST', session: admin,
      body: { username, displayName: username, password, role: 'user', groupId },
    })).user;
  }
  async function createGroup(name, limit = 3, policy = permissions) {
    return success(await request('/api/admin/groups', {
      method: 'POST', session: admin, body: { name, profileLimit: limit, permissions: policy },
    })).group;
  }
  async function reserve(session, displayName, options = {}) {
    return request('/api/profiles', {
      method: 'POST', session,
      body: { displayName, ...(options.ownerId ? { ownerId: options.ownerId } : {}) },
      headers: { 'Idempotency-Key': options.key || randomUUID() },
    });
  }
  const alice = await createUser('alice');
  const bob = await createUser('bob');
  const aliceSession = await login('alice');
  const bobSession = await login('bob');
  let aliceProfile;

  await t.test('unauthenticated requests and CSRF attempts are rejected', async () => {
    assert.equal((await request('/api/profiles')).status, 401);
    assert.equal((await request('/api/session')).status, 401);
    assert.equal((await request('/api/profiles', {
      method: 'POST', session: aliceSession, csrf: false,
      headers: { 'Idempotency-Key': randomUUID() }, body: { displayName: 'No token' },
    })).status, 403);
    assert.equal((await request('/api/profiles', {
      method: 'POST', session: aliceSession,
      headers: { Origin: 'https://untrusted.example', 'Idempotency-Key': randomUUID() },
      body: { displayName: 'Wrong origin' },
    })).status, 403);
    assert.equal((await request('/api/login', {
      method: 'POST', headers: { Origin: 'https://untrusted.example' },
      body: { username: 'alice', password },
    })).status, 403);
    assert.equal((await request('/api/login', {
      method: 'POST', body: { username: 'alice', password: 'incorrect-password' },
    })).status, 401);
    assert.equal(success(await request('/api/profiles', { session: aliceSession })).profiles.length, 0);
  });

  await t.test('concurrent reservations cannot exceed the default limit of three', async () => {
    const results = await Promise.all(Array.from({ length: 8 }, (_, index) => reserve(aliceSession, `Alice ${index}`)));
    const accepted = results.filter((result) => result.status === 201 || result.status === 200);
    assert.equal(accepted.length, 3);
    assert.ok(results.filter((result) => result.status !== 201 && result.status !== 200).every((result) => result.status === 409));
    const list = success(await request('/api/profiles', { session: aliceSession }));
    assert.equal(list.profiles.length, 3);
    assert.equal(list.runtimeEnabled, false);
    assert.ok(list.profiles.every((profile) => profile.ownerId === alice.id && profile.status === 'reserved'));
    aliceProfile = list.profiles[0];
    assert.equal((await reserve(admin, 'Admin must respect owner quota', { ownerId: alice.id })).status, 409);
  });

  await t.test('ordinary users cannot access administrators or other users resources', async () => {
    for (const path of ['/api/admin/users', '/api/admin/groups', '/api/admin/audit']) {
      assert.equal((await request(path, { session: aliceSession })).status, 403);
    }
    assert.ok([403, 404].includes((await request(`/api/profiles/${aliceProfile.id}`, { session: bobSession })).status));
    assert.equal(success(await request('/api/profiles', { session: bobSession })).profiles.length, 0);
    assert.ok([403, 404].includes((await reserve(bobSession, 'Forged ownership', { ownerId: alice.id })).status));
    assert.equal(success(await request(`/api/profiles/${aliceProfile.id}`, { session: admin })).profile.id, aliceProfile.id);
  });

  await t.test('idempotency handles retries and rejects changed payloads', async () => {
    const key = randomUUID();
    const results = await Promise.all(Array.from({ length: 4 }, () => reserve(bobSession, 'Same request', { key })));
    const profiles = results.map((result) => success(result).profile);
    assert.equal(new Set(profiles.map((profile) => profile.id)).size, 1);
    assert.equal(success(await request('/api/profiles', { session: bobSession })).profiles.length, 1);
    assert.equal((await reserve(bobSession, 'Different request', { key })).status, 409);
    assert.equal(success(await reserve(bobSession, 'Same request', { key })).replayed, true);
    // A globally reused key must never replay another caller's reservation.
    const otherCaller = await reserve(aliceSession, 'Same request', { key });
    assert.equal(otherCaller.status, 409);
    assert.ok(!otherCaller.text.includes(profiles[0].id));
  });

  await t.test('group downgrade preserves reservations and immediately blocks new ones', async () => {
    const small = await createGroup('Small test group', 1);
    success(await request(`/api/admin/users/${alice.id}`, {
      method: 'PATCH', session: admin, body: { groupId: small.id },
    }));
    const list = success(await request('/api/profiles', { session: aliceSession }));
    assert.equal(list.profiles.length, 3);
    assert.equal((await reserve(aliceSession, 'After downgrade')).status, 409);
    assert.equal((await reserve(admin, 'Admin after downgrade', { ownerId: alice.id })).status, 409);
    assert.equal(success(await request('/api/session', { session: aliceSession })).policy.profileLimit, 1);
    assert.equal((await request(`/api/admin/groups/${small.id}`, { method: 'DELETE', session: admin })).status, 409);
  });

  await t.test('permission revocation takes effect for existing sessions', async () => {
    const restricted = await createGroup('Revoked creation group', 10);
    success(await request(`/api/admin/users/${bob.id}`, {
      method: 'PATCH', session: admin, body: { groupId: restricted.id },
    }));
    success(await request(`/api/admin/groups/${restricted.id}`, {
      method: 'PATCH', session: admin, body: { permissions: { ...permissions, createProfile: false } },
    }));
    assert.equal((await reserve(bobSession, 'Permission revoked')).status, 403);
    assert.equal((await reserve(admin, 'Admin cannot bypass owner policy', { ownerId: bob.id })).status, 403);
    assert.equal(success(await request('/api/session', { session: bobSession })).policy.permissions.createProfile, false);
    assert.equal(success(await request('/api/profiles', { session: bobSession })).profiles.length, 1);
  });

  await t.test('default groups and member groups are protected; empty groups can be deleted', async () => {
    assert.equal((await request(`/api/admin/groups/${standard.id}`, { method: 'DELETE', session: admin })).status, 409);
    const empty = await createGroup('Empty removable group');
    success(await request(`/api/admin/groups/${empty.id}`, { method: 'DELETE', session: admin }));
    const groups = success(await request('/api/admin/groups', { session: admin })).groups;
    assert.ok(!groups.some((group) => group.id === empty.id));
  });

  await t.test('deactivation revokes sessions and reactivation does not revive old credentials', async () => {
    success(await request(`/api/admin/users/${bob.id}`, {
      method: 'PATCH', session: admin, body: { status: 'disabled' },
    }));
    assert.equal((await request('/api/session', { session: bobSession })).status, 401);
    assert.equal((await request('/api/login', { method: 'POST', body: { username: 'bob', password } })).status, 401);
    success(await request(`/api/admin/users/${bob.id}`, {
      method: 'PATCH', session: admin, body: { status: 'active' },
    }));
    assert.equal((await request('/api/session', { session: bobSession })).status, 401);
    const renewed = await login('bob');
    assert.equal(success(await request('/api/profiles', { session: renewed })).profiles.length, 1);
    success(await request('/api/logout', { method: 'POST', session: renewed, body: {} }));
    assert.equal((await request('/api/session', { session: renewed })).status, 401);
  });

  await t.test('the final active administrator cannot be disabled or demoted', async () => {
    assert.equal((await request(`/api/admin/users/${adminId}`, {
      method: 'PATCH', session: admin, body: { status: 'disabled' },
    })).status, 409);
    assert.equal((await request(`/api/admin/users/${adminId}`, {
      method: 'PATCH', session: admin, body: { role: 'user' },
    })).status, 409);
    assert.equal(success(await request('/api/session', { session: admin })).user.role, 'admin');
  });

  await t.test('cancelling a reservation releases capacity exactly once and cannot recreate it on replay', async () => {
    const group = await createGroup('Reservation lifecycle group', 1);
    const user = await createUser('lifecycle_user', group.id);
    const session = await login(user.username);
    const key = randomUUID();
    const initial = success(await reserve(admin, 'Cancelable reservation', { key, ownerId: user.id }));
    assert.ok([403, 404].includes((await request(`/api/profiles/${initial.profile.id}/reservation`, {
      method: 'DELETE', session: aliceSession,
    })).status));
    assert.equal((await reserve(session, 'No capacity yet')).status, 409);
    const cancel = () => request(`/api/profiles/${initial.profile.id}/reservation`, { method: 'DELETE', session });
    for (const result of await Promise.all([cancel(), cancel(), cancel()])) {
      assert.equal(success(result).profile.status, 'failed_cleaned');
    }
    assert.equal(success(await request('/api/profiles', { session })).profiles.length, 0);
    const replay = success(await reserve(admin, 'Cancelable reservation', { key, ownerId: user.id }));
    assert.equal(replay.replayed, true);
    assert.equal(replay.profile.id, initial.profile.id);
    assert.equal(replay.profile.status, 'failed_cleaned');
    assert.equal(replay.operation.status, 'cancelled');
    let current = success(await reserve(session, 'Replacement reservation')).profile;
    assert.notEqual(current.id, initial.profile.id);
    // These SQL transitions model future runtime states only. This verifies
    // quota semantics, and is not evidence that Hermes lifecycle operations run.
    for (const state of ['creating', 'stopped', 'running', 'deleting', 'cleanup_failed']) {
      await pool.query('UPDATE profiles SET status=$1 WHERE id=$2', [state, current.id]);
      assert.equal((await reserve(session, `Must retain slot in ${state}`)).status, 409);
      assert.equal((await request(`/api/profiles/${current.id}/reservation`, {
        method: 'DELETE', session,
      })).status, 409);
      await pool.query("UPDATE profiles SET status='deleted' WHERE id=$1", [current.id]);
      current = success(await reserve(session, `After verified cleanup of ${state}`)).profile;
    }
  });

  await t.test('responses and audit records omit password material', async () => {
    const records = await Promise.all([
      request('/api/admin/users', { session: admin }),
      request('/api/admin/audit', { session: admin }),
      request('/api/session', { session: aliceSession }),
    ]);
    for (const record of records) {
      success(record);
      assert.ok(!record.text.includes(password));
      assert.doesNotMatch(record.text, /password_hash|passwordHash|scrypt\$/);
    }
    const audit = records[1].data.events;
    assert.ok(audit.length > 0, 'state changes produce audit events');
    assert.ok(audit.some((event) => event.actorId === adminId));
  });
});
