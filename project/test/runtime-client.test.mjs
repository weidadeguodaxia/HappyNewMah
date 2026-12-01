import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { once } from 'node:events';
import { mkdtemp, rm, readFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createRuntimeClient, capabilitiesView, profileList, registryUsers, containerStatus } from '../server/runtime-client.mjs';

const user_id = '00000000-0000-0000-0000-000000000001';
async function socketFixture(t, handler, timeoutMs = 1000) {
  const directory = await mkdtemp(join(tmpdir(), 'hm-socket-'));
  const socketPath = join(directory, 'control.sock');
  const server = createServer(handler);
  server.listen(socketPath);
  await once(server, 'listening');
  t.after(async () => { await new Promise(resolve => server.close(resolve)); await rm(directory, { recursive: true, force: true }); });
  return createRuntimeClient({ socketPath, timeoutMs });
}
test('runtime transport sends one bounded JSON request without a shell', async t => {
  const client = await socketFixture(t, connection => {
    connection.once('data', data => {
      assert.deepEqual(JSON.parse(data), { op: 'profile', user_id, operation: 'start', profile: 'default' });
      connection.write('{"ok":');
      connection.end('true}\n');
    });
  });
  assert.deepEqual(await client.call({ op: 'profile', user_id, operation: 'start', profile: 'default' }), { ok: true });
});
test('runtime transport rejects arbitrary targets, fields and dangerous operations', async () => {
  const client = createRuntimeClient();
  for (const payload of [
    { op: 'delete_user', user_id, purge_data: true },
    { op: 'create_user', user_id, image: 'other' },
    { op: 'profile', user_id, operation: 'create', profile: '../root' },
    { op: 'profile', user_id, operation: 'configure', profile: 'default', env: {} },
    { op: 'stop_user', user_id: 'untrusted-name' },
  ]) await assert.rejects(client.call(payload), { code: 'INVALID_RUNTIME_TARGET' });
});
test('runtime transport redacts host errors and rejects malformed responses', async t => {
  const client = await socketFixture(t, connection => connection.once('data', () => connection.end('{"ok":false,"error":{"code":"profile_limit","message":"SECRET /host/path"}}\n')));
  await assert.rejects(client.call({ op: 'list_users' }), error => error.code === 'HOST_PROFILE_LIMIT' && !error.message.includes('SECRET'));
  const malformed = await socketFixture(t, connection => connection.once('data', () => connection.end('{"ok":"true"}\n')));
  await assert.rejects(malformed.call({ op: 'list_users' }), { code: 'INVALID_RUNTIME_RESPONSE' });
  const huge = await socketFixture(t, connection => connection.once('data', () => connection.end(`${'x'.repeat(262145)}\n`)));
  await assert.rejects(huge.call({ op: 'list_users' }), { code: 'INVALID_RUNTIME_RESPONSE' });
});
test('runtime transport has a wall clock deadline even on a silent socket', async t => {
  const client = await socketFixture(t, connection => connection.resume(), 30);
  await assert.rejects(client.call({ op: 'list_users' }), { code: 'CONTROLLER_TIMEOUT' });
});
test('runtime observations fail closed and retain only public capability fields', () => {
  const data = { runtimeIntegrationAllowed: true, network: 'none', limits: {max_profiles:5,max_named_profiles:4,max_running:2,max_users:16,max_running_users:8}, secret: 'credential' };
  assert.equal(capabilitiesView(data).network, 'none');
  assert.ok(!JSON.stringify(capabilitiesView(data)).includes('credential'));
  assert.throws(() => capabilitiesView({ ...data, network: 'bridge' }), { code: 'RUNTIME_CAPABILITY_MISMATCH' });
  assert.throws(() => profileList({ profiles: [{ name: 'default', running: 'unknown', enabled: false }] }), { code: 'INVALID_PROFILE_OBSERVATION' });
  assert.throws(() => profileList({ profiles: [{ name: 'default', running: false, enabled: false }, { name: 'default', running: false, enabled: false }] }));
});

test('registry observation rejects missing container identity instead of inferring absence', () => {
  assert.deepEqual(registryUsers({ users: [{ user_id, container_id: null, state: 'purged', secret: 'hidden' }] }), [{ user_id, container_id: null, state: 'purged' }]);
  assert.throws(() => registryUsers({ users: [{ user_id, state: 'running' }] }), { code: 'INVALID_RUNTIME_RESPONSE' });
  assert.throws(() => registryUsers({ users: [{ user_id, container_id: 'id', state: 'running' }, { user_id, container_id: null, state: 'purged' }] }));
});

const deployed = JSON.parse(await readFile(new URL('./fixtures/host-runtime-contract.json', import.meta.url), 'utf8'));
test('deployed profile contract keeps conservative reservations separate from stopped processes', () => {
  const result = profileList(deployed.profileList, user_id);
  assert.equal(result.reservations[0].running, true);
  assert.equal(result.reservations[0].uncertain, true);
  assert.deepEqual(result.observations, [{ name: 'default', state: 'stopped', enabled: false }]);
});
test('deployed container contract uses running rather than registry readiness', () => {
  const stopped = containerStatus(deployed.stoppedContainer, user_id);
  assert.equal(stopped.registryState, 'ready');
  assert.equal(stopped.running, false);
  assert.equal(stopped.present, true);
  assert.equal(stopped.dataRetained, true);
});
test('profile observations require explicit shape, target identity and matching managed names', () => {
  const result = deployed.profileList;
  for (const bad of [
    null, {...result, operation:'status'},
    {...result, runtime_observations: undefined},
    {...result, user_id: '00000000-0000-0000-0000-000000000002'},
    {...result, profiles: [{...result.profiles[0],uncertain:'false'}]},
    {...result, runtime_observations: [...result.runtime_observations,...result.runtime_observations]},
    {...result, runtime_observations: [{name:'unmanaged',state:'stopped',enabled:false}]},
    {...result, runtime_observations: [{name:'default',state:'invented',enabled:false}]},
  ]) assert.throws(() => profileList(bad, user_id), {code:'INVALID_PROFILE_OBSERVATION'});
  assert.deepEqual(profileList({...result,runtime_observations:[]},user_id).observations, []);
  assert.deepEqual(profileList({...result,runtime_observations:[{name:'default'}]},user_id).observations,
    [{name:'default',state:'unknown',enabled:null}]);
});
test('container observations reject absent fields, wrong owner and contradictory presence', () => {
  const result = deployed.stoppedContainer;
  for (const bad of [
    null, {...result,running:undefined}, {...result,container_present:undefined},
    {...result,user_id:'00000000-0000-0000-0000-000000000002'},
    {...result,container_present:false,running:true},
    {...result,container_id:null,container_present:true},
  ]) assert.throws(() => containerStatus(bad,user_id),{code:'INVALID_CONTAINER_OBSERVATION'});
});
