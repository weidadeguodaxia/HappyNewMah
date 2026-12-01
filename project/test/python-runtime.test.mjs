// Cross-language regression: same external contract as the previous implementation.
import test from 'node:test';
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { createPool, migrate } from '../server/db.mjs';
import { createApp } from './helpers/python.mjs';
import { hashPassword } from '../server/security.mjs';
import { createRuntimeWorker } from './helpers/python.mjs';
import { RuntimeError } from '../server/runtime-client.mjs';

// Contract fixture only; these tests never call the installed host controller.
// A deployment contract/live-runtime acceptance is a separate, required check.
class RuntimeFixture {
  users = new Map();
  calls = [];
  limits = { max_profiles: 5, max_named_profiles: 4, max_running: 2, max_users: 16, max_running_users: 8 };
  afterCreateTimeout = false;
  reservationOnlyTimeout = false;
  afterStopTimeout = false;
  ignoreStop = false;
  rejectStart = false;
  rejectDockerStart = false;
  startBeforeDockerError = false;
  failDelete = false;
  afterDeleteTimeout = false;
  onCall = null;
  network = 'none';
  native(name) { return {name,running:false,enabled:false,reservedRunning:false,reservedEnabled:false,uncertain:false}; }
  async call(payload) {
    this.calls.push(payload);
    await this.onCall?.(payload);
    if (payload.op === 'list_users') return { ok: true, runtimeIntegrationAllowed: true, network: this.network, limits: this.limits,
      users: [...this.users].map(([user_id, u]) => ({ user_id, container_id: u.state === 'retained' ? null : `fixture-${user_id}`, state: u.state })) };
    let user = this.users.get(payload.user_id);
    if (payload.op === 'create_user') {
      if (!user) { user = {state:'ready',running:true,present:true,profiles:[this.native('default')]}; this.users.set(payload.user_id,user); }
      else if (user.state === 'retained') { user.state='ready';user.present=true;user.running=true; }
      return { ok: true };
    }
    if (!user) throw new RuntimeError('HOST_NOT_FOUND');
    if (payload.op === 'status_user') return {ok:true,user_id:payload.user_id,state:user.state,
      container_id:user.state === 'retained' ? null : `fixture-${payload.user_id}`,container_present:user.present,running:user.running,volume_present:true};
    if (payload.op === 'stop_user') {
      if (!this.ignoreStop) {user.running=false;for (const p of user.profiles) p.running=false;}
      if (this.afterStopTimeout) {this.afterStopTimeout=false;throw new RuntimeError('CONTROLLER_TIMEOUT');}
      return {ok:true};
    }
    if (payload.op === 'start_user') { user.running=true;return {ok:true}; }
    assert.equal(payload.op, 'profile');
    if (!user.running) throw new RuntimeError('HOST_NOT_RUNNING');
    if (payload.operation === 'list') return {ok:true,user_id:payload.user_id,operation:'list',
      profiles:user.profiles.map(p=>({name:p.name,running:p.reservedRunning,enabled:p.reservedEnabled,uncertain:p.uncertain,config:{secret:'MUST_NOT_LEAK'}})),
      runtime_observations:user.profiles.filter(p=>p.nativePresent!==false).map(p=>({name:p.name,state:p.observedState??(p.running?'running':'stopped'),enabled:p.enabled}))};
    const profile = user.profiles.find(p => p.name === payload.profile);
    if (payload.operation === 'create') {
      assert.ok(!profile, 'host must not be asked to recreate a managed journal entry');
      const p=this.native(payload.profile);user.profiles.push(p);
      if (this.reservationOnlyTimeout) {this.reservationOnlyTimeout=false;p.nativePresent=false;p.uncertain=true;throw new RuntimeError('CONTROLLER_TIMEOUT');}
      if (this.afterCreateTimeout) {this.afterCreateTimeout=false;p.uncertain=true;throw new RuntimeError('CONTROLLER_TIMEOUT');}
    } else if (payload.operation === 'delete') {
      if (this.failDelete) throw new RuntimeError('CONTROLLER_TIMEOUT');
      if (this.afterDeleteTimeout) {this.afterDeleteTimeout=false;profile.nativePresent=false;profile.uncertain=true;throw new RuntimeError('CONTROLLER_TIMEOUT');}
      user.profiles = user.profiles.filter(p => p.name !== payload.profile);
    } else if (payload.operation === 'start') {
      profile.reservedRunning=true;profile.uncertain=true;
      if (this.rejectDockerStart) {if(this.startBeforeDockerError)profile.running=true;throw new RuntimeError('HOST_DOCKER_FAILED');}
      if (this.rejectStart) throw new RuntimeError('HOST_RUNTIME_REJECTED');
      profile.running=true;profile.uncertain=false;delete profile.observedState;
    } else if (payload.operation === 'stop') {
      profile.running=false;profile.reservedRunning=false;profile.uncertain=false;delete profile.observedState;
    } else assert.fail(`Unexpected operation ${payload.operation}`);
    return { ok: true };
  }
}

test('FastAPI: durable runtime compatibility with real PostgreSQL and Unix socket fixture', {
  skip: !process.env.DATABASE_URL && 'Set DATABASE_URL to run PostgreSQL integration tests',
}, async t => {
  const schema = `hm_runtime_${randomUUID().replaceAll('-', '')}`, pool = createPool({ schema });
  const runtime = new RuntimeFixture();
  const worker = createRuntimeWorker({ pool, runtime });
  let server;
  t.after(async () => {
    await worker.close();
    if (server?.listening) await new Promise(resolve => server.close(resolve));
    await pool.query(`DROP SCHEMA IF EXISTS "${schema}" CASCADE`);
    await pool.end();
  });
  await migrate(pool);
  await migrate(pool); // Checksums and new indexes remain idempotent.
  const { rows: [group] } = await pool.query('SELECT * FROM user_groups WHERE is_default');
  const password = 'Runtime-fixture-password-73!';
  const passwordHash = await hashPassword(password);
  const createUser = async (username, role = 'user') => (await pool.query('INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$1,$2,$3,$4) RETURNING *', [username, passwordHash, role, group.id])).rows[0];
  const adminUser = await createUser('runtime_admin', 'admin'), alice = await createUser('runtime_alice'), bob = await createUser('runtime_bob');
  const origin = 'http://127.0.0.1:4174';
  server = createApp({ pool, origin, runtimeEnabled: true });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const base = `http://127.0.0.1:${server.address().port}`;
  async function request(path, session, body, key = randomUUID(), method = body === undefined ? 'GET' : 'POST') {
    const response = await fetch(base + path, { method, headers: { Origin: origin, ...(session ? { Cookie: session.cookie, 'X-CSRF-Token': session.csrfToken } : {}),
      ...(body === undefined ? {} : { 'Content-Type': 'application/json', 'Idempotency-Key': key }) }, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    return { status: response.status, body: await response.json(), cookie: response.headers.get('set-cookie')?.split(';')[0] };
  }
  function ok(result) { assert.equal(result.status, 200, JSON.stringify(result.body)); return result.body; }
  async function login(username) { const r = await request('/api/login', null, { username, password }); return { ...ok(r), cookie: r.cookie }; }
  const admin = await login(adminUser.username), a = await login(alice.username), b = await login(bob.username);
  const reserve = async (session, title, ownerId) => ok(await request('/api/profiles', session, { displayName: title, ...(ownerId ? { ownerId } : {}) })).profile;
  const action = (session, p, kind, key) => request(`/api/profiles/${p.id}/${kind}`, session, {}, key);
  const initialize = (session, ownerId, key) => request('/api/runtime/initialize', session, ownerId ? { ownerId } : {}, key);
  const operations = async session => ok(await request('/api/operations', session)).operations;
  const profile = async (session, id) => ok(await request(`/api/profiles/${id}`, session)).profile;
  const run = async () => { await pool.query("UPDATE operations SET next_attempt_at=now() WHERE status='retry'"); await worker.drain(); };
  let defaultProfile, children;

  await t.test('initialization is explicit, idempotent, scoped and creates exactly one uncounted default', async () => {
    const reserved = await reserve(a, 'Legacy reservation');
    assert.equal(runtime.calls.length, 0);
    assert.equal((await action(a, reserved, 'create')).body.error.code, 'RUNTIME_NOT_INITIALIZED');
    const key = randomUUID();
    const responses = await Promise.all(Array.from({ length: 6 }, () => initialize(a, null, key)));
    assert.equal(new Set(responses.map(r => ok(r).operation.id)).size, 1);
    assert.ok(responses.some(r => r.body.replayed));
    assert.equal(runtime.calls.length, 0, 'HTTP transaction must not call the host');
    assert.equal((await initialize(b, alice.id)).status, 403);
    assert.equal((await request('/api/runtime/initialize', a, { kind: 'default' })).status, 400);
    await run();
    let list = ok(await request('/api/profiles', a)).profiles;
    assert.equal(list.filter(p => p.kind === 'default').length, 1);
    defaultProfile = list.find(p => p.kind === 'default');
    assert.equal(defaultProfile.status, 'stopped');
    assert.equal((await profile(a, reserved.id)).status, 'reserved', 'old reservations are not automatically materialized');
    ok(await initialize(a)); await run();
    list = ok(await request('/api/profiles', a)).profiles;
    assert.equal(list.filter(p => p.kind === 'default').length, 1);
    assert.equal(runtime.calls.filter(p => p.op === 'create_user').length, 1);
    assert.equal((await action(a, defaultProfile, 'delete')).body.error.code, 'DEFAULT_PROTECTED');
    const attempts = await Promise.all(Array.from({ length: 7 }, (_, i) => request('/api/profiles', a, { displayName: `Child ${i}` })));
    assert.equal(attempts.filter(r => r.status === 200).length, 2, 'default must not consume the third child slot');
    children = ok(await request('/api/profiles', a)).profiles.filter(p => p.kind === 'child');
    assert.equal(children.length, 3);
    assert.equal((await request('/api/profiles', admin, {displayName:'Admin over quota',ownerId:alice.id})).body.error.code, 'PROFILE_LIMIT');
    assert.equal(ok(await request('/api/profiles', a)).profiles.length, 4);
  });
  await t.test('cross-user paths, operations and runtime records enforce ownership', async () => {
    for (const kind of ['create','start','stop','delete']) assert.equal((await action(b, children[0], kind)).status, 404);
    assert.equal((await request('/api/runtime/reconcile', b, {ownerId:alice.id})).status, 403);
    assert.deepEqual(ok(await request('/api/runtimes', b)).runtimes, []);
    assert.deepEqual(await operations(b), []);
    assert.ok((await operations(admin)).length);
    assert.equal((await request('/api/profiles', a, { displayName:'Forged default',kind:'default' })).status, 400);
    assert.equal((await request(`/api/profiles/${children[0].id}/create`, a, {nativeName:'default'})).status, 400);
  });
  await t.test('same-user operations serialize and timeout recovery observes effects before retry', async () => {
    const key = randomUUID();
    ok(await action(a, children[0], 'create', key));
    assert.equal((await action(a, children[1], 'create')).body.error.code, 'RUNTIME_BUSY');
    runtime.afterCreateTimeout = true;
    await run();
    assert.equal((await profile(a, children[0].id)).status, 'creating');
    assert.equal((await operations(a))[0].status, 'retry');
    const restarted = createRuntimeWorker({ pool, runtime });
    await pool.query("UPDATE operations SET next_attempt_at=now() WHERE status='retry'");
    await Promise.all([worker.drain(), restarted.drain()]);
    await restarted.close();
    assert.equal((await profile(a, children[0].id)).status, 'stopped');
    const nativeName = (await profile(a, children[0].id)).nativeName;
    assert.equal(runtime.calls.filter(p => p.operation === 'create' && p.profile === nativeName).length, 1);
    assert.equal(ok(await action(a, children[0], 'create', key)).replayed, true);
    assert.equal((await action(a, children[0], 'stop', key)).body.error.code, 'IDEMPOTENCY_CONFLICT');
    for (const child of children.slice(1)) { ok(await action(a, child, 'create')); await run(); }
  });
  await t.test('default participates in host running protection; stop retains child quota', async () => {
    ok(await action(a, defaultProfile, 'start')); await run();
    ok(await action(a, children[0], 'start')); await run();
    ok(await action(a, children[1], 'start')); await run();
    assert.equal((await profile(a, children[1].id)).status, 'stopped');
    assert.equal((await operations(a))[0].lastError, 'HOST_RUNNING_PROFILE_LIMIT');
    ok(await action(a, children[0], 'stop')); await run();
    assert.equal((await profile(a, defaultProfile.id)).status, 'running', 'stopping a child must not stop default');
    assert.equal((await request('/api/profiles', a, {displayName:'Stopped still counts'})).body.error.code, 'PROFILE_LIMIT');
  });
  await t.test('native deletion must be confirmed before quota is released and retained names are never reused', async () => {
    runtime.failDelete = true;
    ok(await action(a, children[0], 'delete')); await run();
    assert.equal((await profile(a, children[0].id)).status, 'deleting');
    assert.equal((await request('/api/profiles', a, {displayName:'Still full'})).status, 409);
    runtime.failDelete = false;
    await run();
    const deleted = await profile(a, children[0].id);
    assert.equal(deleted.status, 'deleted'); assert.equal(deleted.workspaceRetained, true);
    const replacement = await reserve(a, children[0].displayName);
    ok(await action(a, replacement, 'create')); await run();
    assert.notEqual((await profile(a, replacement.id)).nativeName, deleted.nativeName);
    assert.ok(!JSON.stringify(await operations(a)).includes('MUST_NOT_LEAK'));
  });
  await t.test('worker rechecks current owner and actor permissions after enqueue', async () => {
    ok(await initialize(b)); await run();
    const p = await reserve(b, 'Revocable');
    ok(await action(admin, p, 'create'));
    await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{createProfile}','false') WHERE id=$1", [group.id]);
    const calls = runtime.calls.length;
    await run();
    assert.equal(runtime.calls.length, calls, 'no host calls after permission revocation');
    assert.equal((await operations(b))[0].lastError, 'PERMISSION_DENIED');
    await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{createProfile}','true') WHERE id=$1", [group.id]);
    ok(await action(b, p, 'create')); await run();
    assert.equal((await profile(b, p.id)).status, 'stopped');
    // Administrator loses authority over another owner before execution.
    const otherAdmin = await createUser('temporary_admin', 'admin');
    const otherSession = await login(otherAdmin.username);
    ok(await action(otherSession, p, 'start'));
    await pool.query("UPDATE users SET role='user' WHERE id=$1", [otherAdmin.id]);
    await run();
    assert.equal((await profile(b, p.id)).status, 'stopped');
    assert.equal((await operations(b))[0].lastError, 'PERMISSION_DENIED');
  });
  await t.test('zero child limit permits default, but host named capacity cannot be bypassed by a higher group limit', async () => {
    const u = await createUser('zero_limit'); const session = await login(u.username);
    await pool.query('UPDATE user_groups SET profile_limit=0 WHERE id=$1', [group.id]);
    ok(await initialize(session)); await run();
    assert.equal(ok(await request('/api/profiles', session)).profiles.length, 1);
    assert.equal((await request('/api/profiles', session, {displayName:'No child'})).body.error.code, 'PROFILE_LIMIT');
    await pool.query('UPDATE user_groups SET profile_limit=8 WHERE id=$1', [group.id]);
    runtime.limits.max_named_profiles = 1;
    const first = await reserve(session, 'Allowed'); ok(await action(session, first, 'create')); await run();
    const second = await reserve(session, 'Host refuses'); ok(await action(admin, second, 'create')); await run();
    assert.equal((await operations(session))[0].lastError, 'HOST_NAMED_PROFILE_LIMIT');
    // Only confirmed cleanup can release a failed formal creation's slot.
    ok(await action(session, second, 'delete')); await run();
    assert.equal((await profile(session, second.id)).status, 'deleted');
    runtime.limits.max_named_profiles = 4;
    await pool.query('UPDATE user_groups SET profile_limit=3 WHERE id=$1', [group.id]);
  });
  await t.test('account disable revokes sessions, stops the container, and persists stop failure for recovery', async () => {
    const failStop = async payload => { if (payload.op === 'stop_user') throw new RuntimeError('CONTROLLER_TIMEOUT'); };
    runtime.onCall = failStop;
    const updated = ok(await request(`/api/admin/users/${bob.id}`, admin, {status:'disabled'}, randomUUID(), 'PATCH'));
    assert.equal(updated.stopOperation.status, 'queued');
    assert.equal((await request('/api/session', b)).status, 401);
    await run();
    assert.equal((await operations(admin)).find(o => o.id === updated.stopOperation.id).status, 'retry');
    assert.equal(runtime.users.get(bob.id).running, true);
    runtime.onCall = null;
    runtime.network = 'bridge'; // safety stops must work even if capabilities drift
    await run();
    runtime.network = 'none';
    assert.equal(runtime.users.get(bob.id).running, false);
    assert.equal(runtime.users.get(bob.id).state, 'ready', 'registry readiness does not change on stop');
    assert.equal((await operations(admin)).find(o => o.id === updated.stopOperation.id).status, 'succeeded');
    assert.equal(ok(await request('/api/runtimes', admin)).runtimes.find(r => r.ownerId === bob.id).state, 'stopped');
    ok(await request(`/api/admin/users/${bob.id}`, admin, {status:'active'}, randomUUID(), 'PATCH'));
    assert.equal(runtime.users.get(bob.id).running, false, 'enabling the account does not implicitly start runtime');
    const renewed = await login(bob.username); ok(await initialize(renewed)); await run();
    assert.equal(runtime.users.get(bob.id).running, true);
    assert.equal(ok(await request('/api/profiles', renewed)).profiles.filter(p => p.kind === 'default').length, 1);
  });
  await t.test('queued formal creation checks the latest group limit before any host call', async () => {
    const user = await createUser('queued_downgrade'), session = await login(user.username);
    ok(await initialize(session)); await run();
    const p = await reserve(session, 'Queued before downgrade');
    ok(await action(session, p, 'create'));
    await pool.query('UPDATE user_groups SET profile_limit=0 WHERE id=$1', [group.id]);
    const before = runtime.calls.length;
    await run();
    assert.equal(runtime.calls.length, before);
    assert.equal((await operations(session))[0].lastError, 'PROFILE_LIMIT');
    await pool.query('UPDATE user_groups SET profile_limit=3 WHERE id=$1', [group.id]);
    ok(await action(session, p, 'create')); await run();
    assert.equal((await profile(session, p.id)).status, 'stopped');
  });
  await t.test('disable then re-enable cannot revive older queued tasks', async () => {
    const user = await createUser('reenable_pending'), session = await login(user.username);
    ok(await initialize(session)); await run();
    const p = await reserve(session, 'Queued before disable');
    const job = ok(await action(admin, p, 'create')).operation;
    ok(await request(`/api/admin/users/${user.id}`, admin, {status:'disabled'}, randomUUID(), 'PATCH'));
    ok(await request(`/api/admin/users/${user.id}`, admin, {status:'active'}, randomUUID(), 'PATCH'));
    await run(); // safety stop takes priority over the old creation
    assert.equal(runtime.users.get(user.id).running, false);
    await run();
    assert.equal((await operations(admin)).find(o => o.id === job.id).lastError, 'AUTHORIZATION_REVOKED');
    assert.equal(runtime.users.get(user.id).profiles.length, 1);
  });
  await t.test('slow host calls do not hold the platform policy lock', async () => {
    let release, entered, otherEntered;
    const gate = new Promise(resolve => { release = resolve; });
    const ready = new Promise(resolve => { entered = resolve; });
    const otherReady = new Promise(resolve => { otherEntered = resolve; });
    runtime.onCall = async p => { if (p.op === 'profile' && p.operation === 'list') {
      if (p.user_id === alice.id) { entered(); await gate; }
      else if (p.user_id === bob.id) otherEntered();
    } };
    ok(await request('/api/runtime/reconcile', a, {}));
    ok(await request('/api/runtime/reconcile', admin, {ownerId:bob.id}));
    const running = worker.drain();
    await ready;
    let deadline;
    try {
      await Promise.race([otherReady, new Promise((_, reject) => { deadline = setTimeout(() => reject(new Error('A slow user blocked another user')), 2000); })]);
      // This write takes lockPlatform and must complete while the host is paused.
      const result = await request(`/api/admin/users/${alice.id}`, admin, {displayName:'Alice while host waits'}, randomUUID(), 'PATCH');
      assert.equal(result.status, 200);
    } finally { clearTimeout(deadline); release(); runtime.onCall = null; await running; }
  });
  async function contractUser(name) {
    const user = await createUser(name), session = await login(name);
    ok(await initialize(session)); await run();
    return {user,session,host:runtime.users.get(user.id),default:ok(await request('/api/profiles',session)).profiles.find(p=>p.kind==='default')};
  }
  await t.test('stopped native readback overrides a running journal and permits retrying the target reservation', async () => {
    const u=await contractUser('contract_start');
    const p=await reserve(u.session,'Native start');ok(await action(u.session,p,'create'));await run();
    const native=u.host.profiles.find(n=>n.name===(runtime.calls.findLast(c=>c.operation==='create')).profile);
    native.reservedRunning=true;native.uncertain=true;
    runtime.rejectStart=true;
    const job=ok(await action(u.session,p,'start')).operation;await run();
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'failed');
    assert.equal((await profile(u.session,p.id)).status,'stopped');
    assert.equal((await profile(u.session,p.id)).stateVerified,false);
    const before=runtime.calls.filter(c=>c.operation==='start').length;
    await run();assert.equal(runtime.calls.filter(c=>c.operation==='start').length,before,'known host rejection is not retried forever');
    runtime.rejectStart=false;
    const oldLimit=runtime.limits.max_running;runtime.limits.max_running=1;
    try {ok(await action(u.session,p,'start'));await run();} finally {runtime.limits.max_running=oldLimit;}
    assert.equal((await profile(u.session,p.id)).status,'running');
    assert.equal((await profile(u.session,p.id)).stateVerified,true);
    // Real process state also wins when the journal has not recorded a start.
    native.reservedRunning=false;ok(await action(u.session,p,'stop'));await run();
    assert.equal(native.running,false);
    assert.equal((await profile(u.session,p.id)).status,'stopped');
  });
  await t.test('reservation without a native profile cannot complete create or release quota', async () => {
    const u=await contractUser('contract_missing');
    const p=await reserve(u.session,'Interrupted creation');
    runtime.reservationOnlyTimeout=true;
    const job=ok(await action(u.session,p,'create')).operation;await run();
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'retry');
    await run();
    const failed=(await operations(u.session)).find(o=>o.id===job.id);
    assert.equal(failed.status,'failed');assert.equal(failed.lastError,'PROFILE_RECONCILIATION_REQUIRED');
    assert.equal((await profile(u.session,p.id)).status,'creating');
    assert.equal((await profile(u.session,p.id)).stateVerified,false);
    const name=(await profile(u.session,p.id)).nativeName;
    assert.equal(runtime.calls.filter(c=>c.operation==='create'&&c.profile===name).length,1);
    await reserve(u.session,'Second slot');await reserve(u.session,'Third slot');
    assert.equal((await request('/api/profiles',u.session,{displayName:'Still full'})).body.error.code,'PROFILE_LIMIT');
    ok(await action(u.session,p,'delete'));await run();
    assert.equal((await profile(u.session,p.id)).status,'deleting');
    assert.equal((await operations(u.session))[0].lastError,'PROFILE_RECONCILIATION_REQUIRED');
    assert.equal((await request('/api/profiles',u.session,{displayName:'Deletion unconfirmed'})).status,409);
  });
  await t.test('conservative reservations keep host capacity occupied until an explicit stop clears them', async () => {
    const u=await contractUser('contract_capacity');
    const a=await reserve(u.session,'Reserved running'),b=await reserve(u.session,'Wants to start');
    for(const p of [a,b]) {ok(await action(u.session,p,'create'));await run();}
    const nativeName=(await profile(u.session,a.id)).nativeName;
    const native=u.host.profiles.find(n=>n.name===nativeName);
    native.reservedRunning=true;native.uncertain=true;
    const old=runtime.limits.max_running;runtime.limits.max_running=1;
    try {
      ok(await action(u.session,b,'start'));await run();
      assert.equal((await operations(u.session))[0].lastError,'HOST_RUNNING_PROFILE_LIMIT');
      assert.equal((await profile(u.session,a.id)).status,'stopped','capacity reservation does not imply running process');
      ok(await action(u.session,a,'stop'));await run();assert.equal(native.reservedRunning,false);
      ok(await action(u.session,b,'start'));await run();assert.equal((await profile(u.session,b.id)).status,'running');
    } finally {runtime.limits.max_running=old;}
  });
  await t.test('unknown and failed observations invalidate the last running state until verified again', async () => {
    const u=await contractUser('contract_unknown');
    ok(await action(u.session,u.default,'start'));await run();
    const known=await profile(u.session,u.default.id),native=u.host.profiles[0];
    native.observedState='unknown';
    const job=ok(await request('/api/runtime/reconcile',u.session,{})).operation;await run();
    let current=await profile(u.session,u.default.id);
    assert.equal(current.stateVerified,false);assert.equal(current.lastError,'PROFILE_STATE_NOT_CONFIRMED');
    assert.equal(current.observedAt,known.observedAt,'an unknown state must not refresh the last confirmed timestamp');
    assert.equal(ok(await request('/api/runtimes',u.session)).runtimes[0].state,'ready','profile uncertainty must not erase a confirmed running container');
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'retry');
    native.observedState='failed';await run();
    current=await profile(u.session,u.default.id);
    assert.equal(current.stateVerified,false);assert.equal(current.lastError,'PROFILE_PROCESS_FAILED');
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'failed');
    ok(await action(u.session,u.default,'stop'));await run();
    assert.equal((await profile(u.session,u.default.id)).stateVerified,true);
    assert.equal((await profile(u.session,u.default.id)).status,'stopped');
  });
  await t.test('a lost stop response is recovered from live status without issuing another stop', async () => {
    const u=await contractUser('contract_stop_timeout');
    runtime.afterStopTimeout=true;
    const updated=ok(await request(`/api/admin/users/${u.user.id}`,admin,{status:'disabled'},randomUUID(),'PATCH'));
    await run();assert.equal(u.host.running,false);assert.equal(u.host.state,'ready');
    assert.equal((await operations(admin)).find(o=>o.id===updated.stopOperation.id).status,'retry');
    const count=runtime.calls.filter(c=>c.op==='stop_user'&&c.user_id===u.user.id).length;
    await run();assert.equal((await operations(admin)).find(o=>o.id===updated.stopOperation.id).status,'succeeded');
    assert.equal(runtime.calls.filter(c=>c.op==='stop_user'&&c.user_id===u.user.id).length,count);
    ok(await request(`/api/admin/users/${u.user.id}`,admin,{status:'active'},randomUUID(),'PATCH'));
    const renewed=await login(u.user.username);ok(await initialize(renewed));await run();
    assert.equal(u.host.running,true);assert.equal(u.host.state,'ready');
    assert.equal(runtime.calls.filter(c=>c.op==='start_user'&&c.user_id===u.user.id).length,1);
    assert.equal(ok(await request('/api/profiles',renewed)).profiles.filter(p=>p.kind==='default').length,1);
  });
  await t.test('stop acknowledgement without a stopped container cannot complete account deactivation', async () => {
    const u=await contractUser('contract_stop_ack');runtime.ignoreStop=true;
    const updated=ok(await request(`/api/admin/users/${u.user.id}`,admin,{status:'disabled'},randomUUID(),'PATCH'));
    try {await run();} finally {runtime.ignoreStop=false;}
    let job=(await operations(admin)).find(o=>o.id===updated.stopOperation.id);
    assert.equal(job.status,'retry');assert.equal(job.lastError,'STOP_NOT_CONFIRMED');assert.equal(u.host.running,true);
    await run();job=(await operations(admin)).find(o=>o.id===updated.stopOperation.id);
    assert.equal(job.status,'succeeded');assert.equal(u.host.running,false);
  });
  await t.test('reconcile reports a stopped ready container without starting it, and initialize explicitly restores it', async () => {
    const u=await contractUser('contract_reconcile_stop');u.host.running=false;
    const before=runtime.calls.length;
    const job=ok(await request('/api/runtime/reconcile',u.session,{})).operation;await run();
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'succeeded');
    assert.equal(ok(await request('/api/runtimes',u.session)).runtimes[0].state,'stopped');
    assert.ok(!runtime.calls.slice(before).some(c=>c.op==='start_user'||c.op==='profile'));
    ok(await action(u.session,u.default,'start'));await run();
    assert.equal((await operations(u.session))[0].lastError,'RUNTIME_STOPPED');
    assert.equal(ok(await request('/api/runtimes',u.session)).runtimes[0].state,'stopped');
    await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false') WHERE id=$1",[group.id]);
    const denied=ok(await initialize(u.session)).operation;
    try {await run();} finally {await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','true') WHERE id=$1",[group.id]);}
    assert.equal((await operations(u.session)).find(o=>o.id===denied.id).lastError,'PERMISSION_DENIED');assert.equal(u.host.running,false);
    assert.equal(ok(await request('/api/runtimes',u.session)).runtimes[0].state,'stopped');
    ok(await initialize(u.session));await run();assert.equal(u.host.running,true);
  });
  await t.test('malformed or wrong-owner container readback cannot authorize a host side effect', async () => {
    const u=await contractUser('contract_bad_status');
    const original=runtime.call.bind(runtime),before=runtime.calls.length;
    runtime.call=async payload=>payload.op==='status_user'?{ok:true,user_id:alice.id,state:'ready',container_id:'wrong',container_present:true,running:true,volume_present:true}:original(payload);
    const job=ok(await action(u.session,u.default,'start')).operation;
    try {await run();} finally {runtime.call=original;}
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'retry');
    assert.ok(!runtime.calls.slice(before).some(c=>['start','stop','create','delete'].includes(c.operation)));
    await run();assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'succeeded');
  });
  await t.test('native disappearance during interrupted deletion retains quota until the host journal is also clear', async () => {
    const u=await contractUser('contract_delete_timeout');
    const p=await reserve(u.session,'Interrupted deletion');ok(await action(u.session,p,'create'));await run();
    await reserve(u.session,'Retained second');await reserve(u.session,'Retained third');
    runtime.afterDeleteTimeout=true;const job=ok(await action(u.session,p,'delete')).operation;await run();await run();
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).lastError,'PROFILE_RECONCILIATION_REQUIRED');
    assert.equal((await profile(u.session,p.id)).status,'deleting');
    assert.equal((await request('/api/profiles',u.session,{displayName:'No premature release'})).status,409);
    const name=(await profile(u.session,p.id)).nativeName;
    u.host.profiles=u.host.profiles.filter(n=>n.name!==name); // simulate explicit host recovery
    ok(await action(u.session,p,'delete'));await run();
    assert.equal((await profile(u.session,p.id)).status,'deleted');await reserve(u.session,'Slot now available');
  });
  await t.test('retained storage rebuild preserves default identity and child ownership', async () => {
    const u=await contractUser('contract_retained');
    const child=await reserve(u.session,'Preserved child');ok(await action(u.session,child,'create'));await run();
    const childName=(await profile(u.session,child.id)).nativeName;
    u.host.state='retained';u.host.present=false;u.host.running=false;
    await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','false') WHERE id=$1",[group.id]);
    const deniedBefore=runtime.calls.length,denied=ok(await initialize(u.session)).operation;
    try {await run();} finally {await pool.query("UPDATE user_groups SET permissions=jsonb_set(permissions,'{startProfile}','true') WHERE id=$1",[group.id]);}
    assert.equal((await operations(u.session)).find(o=>o.id===denied.id).lastError,'PERMISSION_DENIED');
    assert.equal(ok(await request('/api/runtimes',u.session)).runtimes[0].state,'stopped');
    assert.ok(!runtime.calls.slice(deniedBefore).some(c=>c.op==='create_user'||c.op==='start_user'),'restoring autostart-capable storage requires current launch permission');
    const before=runtime.calls.length;ok(await initialize(u.session));await run();
    assert.equal(u.host.state,'ready');assert.equal(u.host.running,true);
    assert.equal(runtime.calls.slice(before).filter(c=>c.op==='create_user').length,1);
    assert.equal(runtime.calls.slice(before).filter(c=>c.operation==='create').length,0);
    const list=ok(await request('/api/profiles',u.session)).profiles;
    assert.equal(list.filter(p=>p.kind==='default').length,1);assert.equal(list.find(p=>p.kind==='default').id,u.default.id);
    assert.equal(list.find(p=>p.id===child.id).nativeName,childName);
  });
  await t.test('a missing container with ready metadata requires explicit recovery rather than blind recreation', async () => {
    const u=await contractUser('contract_missing_container');u.host.present=false;u.host.running=false;
    const before=runtime.calls.length,job=ok(await initialize(u.session)).operation;await run();
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).lastError,'RUNTIME_RECOVERY_REQUIRED');
    assert.ok(!runtime.calls.slice(before).some(c=>['create_user','start_user'].includes(c.op)));
  });
  await t.test('invalid whole-profile snapshot invalidates cached cards even for a user-wide reconcile', async () => {
    const p=await profile(a,defaultProfile.id);
    assert.equal(p.stateVerified,true);
    const original=runtime.call.bind(runtime);
    runtime.call=async payload=>payload.op==='profile'&&payload.operation==='list'&&payload.user_id===alice.id
      ?{ok:true,user_id:alice.id,operation:'list',profiles:[],runtime_observations:[{name:'default',state:'running',enabled:false}]}
      :original(payload);
    const job=ok(await request('/api/runtime/reconcile',a,{})).operation;
    try {await run();} finally {runtime.call=original;}
    assert.equal((await operations(a)).find(o=>o.id===job.id).status,'retry');
    assert.equal((await profile(a,defaultProfile.id)).stateVerified,false);
    assert.equal((await profile(a,defaultProfile.id)).lastError,'INVALID_PROFILE_OBSERVATION');
    assert.equal((await profile(a,defaultProfile.id)).observedAt,p.observedAt);
    assert.equal(ok(await request('/api/runtimes',a)).runtimes[0].state,'ready');
    await run();assert.equal((await profile(a,defaultProfile.id)).stateVerified,true);
  });
  await t.test('docker_failed with confirmed stopped native state ends the start task without infinite retries', async () => {
    const u=await contractUser('contract_docker_start');
    runtime.rejectDockerStart=true;
    const job=ok(await action(u.session,u.default,'start')).operation;
    try {await run();} finally {runtime.rejectDockerStart=false;}
    const failed=(await operations(u.session)).find(o=>o.id===job.id);
    assert.equal(failed.status,'failed');assert.equal(failed.lastError,'GATEWAY_START_FAILED');
    assert.equal(u.host.profiles[0].running,false);
    const count=runtime.calls.filter(c=>c.user_id===u.user.id&&c.operation==='start').length;
    await run();assert.equal(runtime.calls.filter(c=>c.user_id===u.user.id&&c.operation==='start').length,count);
    ok(await action(u.session,u.default,'start'));await run();
    assert.equal((await profile(u.session,u.default.id)).status,'running');
  });
  await t.test('docker_failed acknowledgement after successful startup is verified without starting twice', async () => {
    const u=await contractUser('contract_docker_ack');
    runtime.rejectDockerStart=true;runtime.startBeforeDockerError=true;
    const job=ok(await action(u.session,u.default,'start')).operation;
    try {await run();} finally {runtime.rejectDockerStart=false;runtime.startBeforeDockerError=false;}
    assert.equal((await operations(u.session)).find(o=>o.id===job.id).status,'succeeded');
    assert.equal((await profile(u.session,u.default.id)).status,'running');
    assert.equal(runtime.calls.filter(c=>c.user_id===u.user.id&&c.operation==='start').length,1);
  });
  await t.test('unknown observations cannot fabricate success or leak credentials', async () => {
    const original = runtime.call.bind(runtime);
    runtime.call = async payload => payload.op === 'profile' && payload.operation === 'list' ? { ok:true,user_id:payload.user_id,operation:'list',profiles:[{name:'default',running:true,enabled:false,uncertain:true}],runtime_observations:[{name:'default',state:'unknown',enabled:false,env:{token:'MUST_NOT_LEAK'}}] } : original(payload);
    const job = ok(await request('/api/runtime/reconcile', a, {})).operation;
    await run();
    assert.equal((await operations(a)).find(o => o.id === job.id).status, 'retry');
    const text = JSON.stringify([await operations(a), ok(await request('/api/profiles', a)), ok(await request('/api/runtimes', a)), ok(await request('/api/admin/audit', admin))]);
    assert.ok(!text.includes('MUST_NOT_LEAK'));
    runtime.call = original;
    await run();
  });
});
