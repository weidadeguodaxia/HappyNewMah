import { transaction, lockPlatform } from './db.mjs';
import { digest } from './security.mjs';
import { fail, uuid, onlyFields, ownedProfile, profileView, operationView, audit } from './domain.mjs';
import { RuntimeError, capabilitiesView, profileList, registryUsers, containerStatus } from './runtime-client.mjs';

const pending = ['queued', 'running', 'retry'];
const runtimeKinds = ['init_runtime', 'create_profile', 'start_profile', 'stop_profile', 'delete_profile', 'reconcile_runtime', 'stop_runtime'];
export const runtimeView = r => ({ ownerId: r.owner_id, state: r.state, dataRetained: r.data_retained,
  capabilities: r.capabilities, observedAt: r.observed_at, lastError: r.last_error,
  stale: !r.observed_at || Date.now() - new Date(r.observed_at).getTime() > 60000 });

async function ownerPolicy(client, id) {
  const { rows } = await client.query('SELECT u.*,g.permissions,g.profile_limit FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [id]);
  if (!rows.length) fail(404, 'NOT_FOUND', '用户不存在');
  return rows[0];
}
function permitted(actor, owner, kind) {
  if (actor.status !== 'active' || (actor.id !== owner.id && actor.role !== 'admin')) fail(403, 'PERMISSION_DENIED', '操作授权已撤销');
  if (owner.status !== 'active') fail(403, 'ACCOUNT_DISABLED', '所属账户已停用');
  const permission = { init_runtime: 'createProfile', create_profile: 'createProfile', start_profile: 'startProfile', delete_profile: 'deleteProfile' }[kind];
  if (permission && (!owner.permissions[permission] && (actor.role !== 'admin' || ['init_runtime', 'create_profile', 'start_profile'].includes(kind)))) fail(403, 'PERMISSION_DENIED', '所属用户组不允许此操作');
}

async function insertOperation(client, actorId, ownerId, profileId, key, hash, kind) {
  const { rows } = await client.query(`INSERT INTO operations(actor_id,owner_id,profile_id,idempotency_key,request_hash,kind,status,actor_auth_version,owner_auth_version)
    SELECT $1,$2,$3,$4,$5,$6,'queued',a.authorization_version,o.authorization_version FROM users a,users o WHERE a.id=$1 AND o.id=$2 RETURNING *`, [actorId, ownerId, profileId, key, hash, kind]);
  await audit(client, actorId, `runtime.${kind}.queued`, profileId || ownerId, { ownerId, operationId: rows[0].id });
  return rows[0];
}

export async function runtimeRead(client, actor, path) {
  if (path === '/api/runtimes') {
    const { rows } = await client.query('SELECT * FROM user_runtimes WHERE ($1::boolean OR owner_id=$2) ORDER BY created_at,owner_id', [actor.role === 'admin', actor.id]);
    return { runtimes: rows.map(runtimeView) };
  }
  if (path === '/api/operations') {
    const { rows } = await client.query(`SELECT * FROM operations WHERE kind=ANY($1::text[]) AND ($2::boolean OR owner_id=$3) ORDER BY (status IN ('queued','running','retry')) DESC,created_at DESC,id DESC LIMIT 100`, [runtimeKinds, actor.role === 'admin', actor.id]);
    return { operations: rows.map(operationView) };
  }
}

export async function enqueueRuntime(client, actor, request, path, body) {
  const runtimeMatch = path.match(/^\/api\/runtime\/(initialize|reconcile)$/);
  const profileMatch = path.match(/^\/api\/profiles\/([^/]+)\/(create|start|stop|delete)$/);
  if ((!runtimeMatch && !profileMatch) || request.method !== 'POST') return;
  onlyFields(body, runtimeMatch ? ['ownerId'] : []);
  let profile, ownerId;
  const kind = runtimeMatch ? (runtimeMatch[1] === 'initialize' ? 'init_runtime' : 'reconcile_runtime') : `${profileMatch[2]}_profile`;
  if (profileMatch) { profile = await ownedProfile(client, actor, profileMatch[1]); ownerId = profile.owner_id; }
  else ownerId = body.ownerId === undefined ? actor.id : uuid(body.ownerId);
  const owner = await ownerPolicy(client, ownerId);
  permitted(actor, owner, kind);
  const key = uuid(request.headers['idempotency-key']);
  const hash = digest(JSON.stringify({ kind, ownerId, profileId: profile?.id || null }));
  const { rows: previous } = await client.query('SELECT * FROM operations WHERE actor_id=$1 AND idempotency_key=$2', [actor.id, key]);
  if (previous.length) {
    if (previous[0].request_hash !== hash || previous[0].kind !== kind) fail(409, 'IDEMPOTENCY_CONFLICT', '同一幂等标识不能用于不同请求');
    return { operation: operationView(previous[0]), replayed: true };
  }
  // One outstanding operation per user prevents conflicting intent; the durable
  // worker additionally uses a session advisory lock across host side effects.
  const { rows: busy } = await client.query('SELECT id FROM operations WHERE owner_id=$1 AND status=ANY($2::text[]) LIMIT 1', [ownerId, pending]);
  if (busy.length) fail(409, 'RUNTIME_BUSY', '该用户已有运行任务，请等待完成或状态核对');
  if (kind === 'init_runtime') {
    await client.query('INSERT INTO user_runtimes(owner_id) VALUES($1) ON CONFLICT(owner_id) DO NOTHING', [ownerId]);
    const { rows } = await client.query(`INSERT INTO profiles(owner_id,display_name,status,memory_mode,memory_version,kind,runtime_owner_id,native_name,workspace)
      VALUES($1,'默认助手','creating',$2,$3,'default',$1,'default','/runtime/workspaces/default')
      ON CONFLICT(owner_id) WHERE kind='default' DO UPDATE SET display_name=profiles.display_name RETURNING *`, [ownerId, owner.memory_mode, owner.memory_version]);
    profile = rows[0];
  } else {
    const { rows } = await client.query('SELECT * FROM user_runtimes WHERE owner_id=$1', [ownerId]);
    if (!rows.length) fail(409, 'RUNTIME_NOT_INITIALIZED', '请先初始化用户运行环境');
    if (kind === 'create_profile') {
      if (profile.kind !== 'child' || !['reserved', 'creating'].includes(profile.status)) fail(409, 'INVALID_STATE', '只有预留的子 Profile 可以正式创建');
      const { rows: counts } = await client.query("SELECT count(*)::integer AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [ownerId]);
      if (counts[0].count > owner.profile_limit || owner.profile_limit === 0) fail(409, 'PROFILE_LIMIT', '已超过所属组的子 Profile 上限');
      const nativeName = `p-${profile.id.replaceAll('-', '')}`;
      const { rows: updated } = await client.query(`UPDATE profiles SET status='creating',runtime_owner_id=owner_id,native_name=$2,workspace=$3,last_error=NULL WHERE id=$1 RETURNING *`, [profile.id, nativeName, `/runtime/workspaces/${nativeName}`]);
      profile = updated[0];
    } else if (profileMatch) {
      if (!profile.native_name || ['reserved', 'deleted', 'failed_cleaned'].includes(profile.status)) fail(409, 'INVALID_STATE', '此记录没有可操作的原生 Profile');
      if (kind === 'delete_profile' && profile.kind === 'default') fail(409, 'DEFAULT_PROTECTED', '默认助手随用户运行环境保留，不能单独删除');
      if (kind === 'delete_profile') await client.query("UPDATE profiles SET status='deleting' WHERE id=$1", [profile.id]);
    }
  }
  const operation = await insertOperation(client, actor.id, ownerId, profile?.id || null, key, hash, kind);
  return { operation: operationView(operation), ...(profile ? { profile: profileView(profile) } : {}), replayed: false };
}

// Must be called in the same short transaction that disables the account.
export async function enqueueAccountStop(client, actorId, ownerId) {
  const { rows } = await client.query('SELECT owner_id FROM user_runtimes WHERE owner_id=$1', [ownerId]);
  if (!rows.length) return null;
  const { rows: existing } = await client.query("SELECT * FROM operations WHERE owner_id=$1 AND kind='stop_runtime' AND status=ANY($2::text[])", [ownerId, pending]);
  if (existing.length) return operationView(existing[0]);
  const { rows: keys } = await client.query('SELECT gen_random_uuid() AS key');
  return operationView(await insertOperation(client, actorId, ownerId, null, keys[0].key, digest(`stop:${keys[0].key}`), 'stop_runtime'));
}

export function createRuntimeWorker({ pool, runtime, intervalMs = 1000 }) {
  let closed = false, active = null, timer;
  async function stage(job, phase) {
    await pool.query('UPDATE operations SET phase=$2,updated_at=now() WHERE id=$1', [job.id, phase]);
  }
  async function authorize(job) {
    return transaction(pool, async client => {
      await lockPlatform(client);
      const owner = await ownerPolicy(client, job.owner_id);
      // Account stops are a durable safety obligation even if the administrator
      // logs out, changes role, or the account is re-enabled before execution.
      if (job.kind !== 'stop_runtime') {
        const actor = await ownerPolicy(client, job.actor_id);
        if (job.actor_auth_version !== actor.authorization_version || job.owner_auth_version !== owner.authorization_version) fail(403, 'AUTHORIZATION_REVOKED', '任务提交后的账户授权已变更，请重新提交');
        permitted(actor, owner, job.kind);
        if (job.kind === 'create_profile') {
          const { rows: [counts] } = await client.query("SELECT count(*)::integer AS count FROM profiles WHERE owner_id=$1 AND kind='child' AND status NOT IN ('deleted','failed_cleaned')", [owner.id]);
          if (owner.profile_limit === 0 || counts.count > owner.profile_limit) fail(409, 'PROFILE_LIMIT', '当前子 Profile 上限不允许创建');
        }
      }
      return owner;
    });
  }
  async function host(job, payload, restoresProfiles = false) {
    const owner = await authorize(job);
    // Restarting a container or restoring retained storage may autostart saved
    // Gateways. Creation permission alone must not bypass launch revocation.
    if ((payload.op === 'start_user' || restoresProfiles) && !owner.permissions.startProfile) {
      fail(403, 'PERMISSION_DENIED', '所属用户组不允许恢复启动 Profile');
    }
    if (['create_user', 'start_user', 'stop_user'].includes(payload.op)) job.containerVerified = false;
    return runtime.call(payload);
  }
  async function readContainer(job) {
    const status = containerStatus(await host(job, { op: 'status_user', user_id: job.owner_id }), job.owner_id);
    await saveContainer(job, status);
    return status;
  }
  async function saveContainer(job, status) {
    await pool.query(`UPDATE user_runtimes SET state=$2,data_retained=$3,observed_at=now(),last_error=NULL,updated_at=now() WHERE owner_id=$1`,
      [job.owner_id, status?.present && status.running ? 'ready' : 'stopped', status?.dataRetained ?? false]);
    job.containerVerified = true;
  }
  async function stoppedProfiles(job) {
    // A stopped container proves no Gateway is running, not that a pending
    // native creation/deletion finished. Preserve those lifecycle states/errors.
    await pool.query(`UPDATE profiles SET status='stopped',observed_at=now()
      WHERE owner_id=$1 AND native_name IS NOT NULL AND status IN ('stopped','running')`, [job.owner_id]);
  }
  async function observe(job) {
    let snapshot;
    try {
      snapshot = profileList(await host(job, { op: 'profile', user_id: job.owner_id, operation: 'list' }), job.owner_id);
    } catch (error) {
      // A rejected/invalid whole snapshot must also invalidate cached cards
      // during a user-wide reconcile, which has no single profile_id.
      const code = error instanceof RuntimeError ? error.code : 'PROFILE_OBSERVATION_UNAVAILABLE';
      await pool.query(`UPDATE profiles SET last_error=$2 WHERE owner_id=$1 AND native_name IS NOT NULL
        AND status NOT IN ('deleted','failed_cleaned')`, [job.owner_id, code]);
      throw error;
    }
    await transaction(pool, async client => {
      const { rows } = await client.query(`SELECT id,native_name FROM profiles WHERE owner_id=$1 AND native_name IS NOT NULL AND status NOT IN ('deleted','failed_cleaned')`, [job.owner_id]);
      for (const profile of rows) {
        const actual = snapshot.observations.find(p => p.name === profile.native_name);
        if (actual && ['running', 'stopped'].includes(actual.state)) {
          await client.query(`UPDATE profiles SET status=CASE WHEN status='deleting' THEN status ELSE $2 END,
            observed_at=now(),last_error=NULL WHERE id=$1`, [profile.id, actual.state]);
        } else {
          const code = !actual ? 'PROFILE_NOT_OBSERVED' : actual.state === 'failed' ? 'PROFILE_PROCESS_FAILED' : 'PROFILE_STATE_NOT_CONFIRMED';
          // Keep the last confirmed lifecycle state and time; the error makes
          // its uncertainty visible in HTTP and UI. Never guess stopped.
          await client.query('UPDATE profiles SET last_error=$2 WHERE id=$1', [profile.id, code]);
        }
      }
    });
    return snapshot;
  }
  function requireObserved(snapshot, name) {
    const actual = snapshot.observations.find(p => p.name === name);
    if (!actual) {
      if (snapshot.reservations.some(p => p.name === name)) throw new RuntimeError('PROFILE_RECONCILIATION_REQUIRED');
      throw new RuntimeError('PROFILE_NOT_OBSERVED');
    }
    return actual;
  }
  function requireStable(actual) {
    if (actual.state === 'failed') throw new RuntimeError('PROFILE_PROCESS_FAILED');
    if (!['running', 'stopped'].includes(actual.state)) throw new RuntimeError('PROFILE_STATE_NOT_CONFIRMED');
  }
  async function execute(job) {
    await authorize(job);
    await stage(job, 'capabilities');
    const registry = await runtime.call({ op: 'list_users' });
    const registered = registryUsers(registry).find(user => user.user_id === job.owner_id);
    let container = registered ? await readContainer(job) : null;
    if (job.kind === 'stop_runtime') {
      await stage(job, 'stopping_container');
      if (container?.running) await host(job, { op: 'stop_user', user_id: job.owner_id });
      // Registry state remains ready after stop_user. Verify actual Docker
      // readback, including after a timeout that may already have stopped it.
      if (registered) container = await readContainer(job);
      if (container?.running) throw new RuntimeError('STOP_NOT_CONFIRMED');
      await saveContainer(job, container);
      await stoppedProfiles(job);
      return;
    }
    const capabilities = capabilitiesView(registry);
    await pool.query('UPDATE user_runtimes SET capabilities=$2,updated_at=now() WHERE owner_id=$1', [job.owner_id, capabilities]);
    if (job.kind === 'init_runtime') {
      await stage(job, 'ensuring_container');
      if (!container?.present) {
        if (registered && container.registryState !== 'retained') throw new RuntimeError('RUNTIME_RECOVERY_REQUIRED');
        await host(job, { op: 'create_user', user_id: job.owner_id }, Boolean(registered));
        container = await readContainer(job);
      }
      if (!container.present || container.registryState !== 'ready' || !container.dataRetained) throw new RuntimeError('RUNTIME_RECOVERY_REQUIRED');
      if (!container.running) {
        await host(job, { op: 'start_user', user_id: job.owner_id });
        container = await readContainer(job);
      }
      if (!container.present || !container.running) throw new RuntimeError('CONTAINER_START_NOT_CONFIRMED');
      await saveContainer(job, container);
      requireStable(requireObserved(await observe(job), 'default'));
      return;
    }
    await saveContainer(job, container);
    if (!container?.present || !container.running) {
      await stoppedProfiles(job);
      if (job.kind === 'reconcile_runtime' && container?.present) return;
      throw new RuntimeError('RUNTIME_STOPPED');
    }
    if (container.registryState !== 'ready' || !container.dataRetained) throw new RuntimeError('RUNTIME_RECOVERY_REQUIRED');
    await stage(job, 'reconciling');
    let snapshot = await observe(job);
    if (job.kind === 'reconcile_runtime') {
      const { rows: mapped } = await pool.query("SELECT native_name FROM profiles WHERE owner_id=$1 AND native_name IS NOT NULL AND status NOT IN ('deleted','failed_cleaned')", [job.owner_id]);
      for (const p of mapped) requireStable(requireObserved(snapshot, p.native_name));
      return;
    }
    const { rows: [profile] } = await pool.query('SELECT * FROM profiles WHERE id=$1 AND owner_id=$2', [job.profile_id, job.owner_id]);
    if (!profile?.native_name) throw new RuntimeError('INVALID_RUNTIME_TARGET');
    const native = snapshot.observations.find(p => p.name === profile.native_name);
    const reservation = snapshot.reservations.find(p => p.name === profile.native_name);
    const payload = { op: 'profile', user_id: job.owner_id, profile: profile.native_name };
    if (job.kind === 'create_profile') {
      // Presence must come from native readback. An interrupted host journal
      // entry without a native profile needs explicit recovery, not recreation.
      if (!native) {
        if (reservation) throw new RuntimeError('PROFILE_RECONCILIATION_REQUIRED');
        if (snapshot.reservations.length >= capabilities.limits.max_profiles) throw new RuntimeError('HOST_PROFILE_LIMIT');
        if (snapshot.reservations.filter(p => p.name !== 'default').length >= capabilities.limits.max_named_profiles) throw new RuntimeError('HOST_NAMED_PROFILE_LIMIT');
        await stage(job, 'creating_profile');
        await host(job, { ...payload, operation: 'create' });
      }
    } else if (job.kind === 'start_profile') {
      const actual = requireObserved(snapshot, profile.native_name);
      if (actual.state !== 'running') {
        if (!['stopped', 'failed'].includes(actual.state)) throw new RuntimeError('PROFILE_STATE_NOT_CONFIRMED');
        // Host reservations remain occupied even after a failed/unknown start;
        // exclude this target, whose own reservation is not another process.
        const occupied = snapshot.reservations.filter(p => p.name !== profile.native_name &&
          (p.running || p.enabled || snapshot.observations.some(o => o.name === p.name && (o.state === 'running' || o.enabled === true)))).length;
        if (occupied >= capabilities.limits.max_running) throw new RuntimeError('HOST_RUNNING_PROFILE_LIMIT');
        await stage(job, 'starting_profile');
        await host(job, { ...payload, operation: 'start' });
      }
    } else if (job.kind === 'stop_profile') {
      const actual = requireObserved(snapshot, profile.native_name);
      if (actual.state !== 'stopped' || reservation?.running || reservation?.uncertain) { await stage(job, 'stopping_profile'); await host(job, { ...payload, operation: 'stop' }); }
    } else if (job.kind === 'delete_profile') {
      if (profile.kind !== 'child') throw new RuntimeError('DEFAULT_PROTECTED');
      if (!native && reservation) throw new RuntimeError('PROFILE_RECONCILIATION_REQUIRED');
      if (native) {
        if (native.state !== 'stopped') await host(job, { ...payload, operation: 'stop' });
        await stage(job, 'deleting_profile');
        await host(job, { ...payload, operation: 'delete' });
      }
    }
    await stage(job, 'verifying');
    snapshot = await observe(job);
    if (job.kind === 'delete_profile') {
      if (snapshot.reservations.some(p => p.name === profile.native_name) || snapshot.observations.some(p => p.name === profile.native_name)) throw new RuntimeError('DELETE_NOT_CONFIRMED');
      await pool.query("UPDATE profiles SET status='deleted',workspace_retained=true,observed_at=now(),last_error=NULL WHERE id=$1", [profile.id]);
    } else {
      const actual = requireObserved(snapshot, profile.native_name);
      requireStable(actual);
      if ((job.kind === 'start_profile' && actual.state !== 'running') || (job.kind === 'stop_profile' && actual.state !== 'stopped')) throw new RuntimeError('PROFILE_STATE_NOT_CONFIRMED');
    }
  }

  async function runOwner(ownerId) {
    const guard = await pool.connect();
    const lock = `${pool.schema}:runtime:${ownerId}`;
    let locked = false;
    try {
      const { rows: [row] } = await guard.query('SELECT pg_try_advisory_lock(hashtextextended($1,0)) AS locked', [lock]);
      locked = row.locked;
      if (!locked) return;
      const { rows: [job] } = await guard.query(`SELECT * FROM operations WHERE owner_id=$1 AND status=ANY($2::text[])
        AND next_attempt_at<=now() ORDER BY (kind='stop_runtime') DESC,created_at,id LIMIT 1`, [ownerId, pending]);
      if (!job) return;
      await guard.query("UPDATE operations SET status='running',attempts=attempts+1,updated_at=now() WHERE id=$1", [job.id]);
      try {
        await execute(job);
        await transaction(pool, async client => {
          await client.query("UPDATE operations SET status='succeeded',phase='completed',last_error=NULL,updated_at=now() WHERE id=$1", [job.id]);
          await audit(client, job.actor_id, `runtime.${job.kind}.succeeded`, job.profile_id || job.owner_id, { operationId: job.id });
        });
      } catch (error) {
        const code = error instanceof RuntimeError || error.status ? error.code : 'RUNTIME_INTERNAL_ERROR';
        // Unknown outcomes retain the slot and retry observation first. Policy
        // denial and known admission failures are terminal, with explicit retry.
        const terminal = job.kind !== 'stop_runtime' && (Boolean(error.status) || /^(HOST_.*(?:LIMIT|QUOTA|CAPACITY).*|HOST_RUNTIME_REJECTED|HOST_ALREADY_REGISTERED|RUNTIME_STOPPED|RUNTIME_RECOVERY_REQUIRED|PROFILE_RECONCILIATION_REQUIRED|PROFILE_PROCESS_FAILED|DEFAULT_PROTECTED)$/.test(code));
        await transaction(pool, async client => {
          await client.query(`UPDATE operations SET status=$2,last_error=$3,updated_at=now(),next_attempt_at=now()+($4*interval '1 second') WHERE id=$1`, [job.id, terminal ? 'failed' : 'retry', code, Math.min(60, 2 ** Math.min(job.attempts + 1, 6))]);
          const keepContainerState = Boolean(error.status) || (job.containerVerified &&
            !/^(CONTROLLER_|INVALID_CONTAINER_OBSERVATION|HOST_(NOT_RUNNING|NOT_READY|NOT_FOUND|INTERNAL_ERROR))/.test(code));
          await client.query("UPDATE user_runtimes SET state=CASE WHEN $2='RUNTIME_STOPPED' THEN 'stopped' WHEN $3::boolean THEN state ELSE 'unknown' END,last_error=$2,updated_at=now() WHERE owner_id=$1", [job.owner_id, code, keepContainerState]);
          if (job.profile_id) await client.query("UPDATE profiles SET last_error=CASE WHEN last_error IN ('PROFILE_NOT_OBSERVED','PROFILE_PROCESS_FAILED','PROFILE_STATE_NOT_CONFIRMED') THEN last_error ELSE $2 END WHERE id=$1", [job.profile_id, code]);
          await audit(client, job.actor_id, `runtime.${job.kind}.${terminal ? 'failed' : 'retry'}`, job.profile_id || job.owner_id, { operationId: job.id, code });
        });
      }
    } finally {
      if (locked) await guard.query('SELECT pg_advisory_unlock(hashtextextended($1,0))', [lock]).catch(() => {});
      guard.release();
    }
  }
  async function drain() {
    if (active) return active;
    active = (async () => {
      const { rows } = await pool.query("SELECT owner_id,bool_or(kind='stop_runtime') AS stopping FROM operations WHERE kind=ANY($1::text[]) AND status=ANY($2::text[]) AND next_attempt_at<=now() GROUP BY owner_id ORDER BY stopping DESC,owner_id", [runtimeKinds, pending]);
      const owners = [...rows];
      // Bounded concurrency leaves database connections for HTTP and policy
      // transactions; a slow user's controller call cannot block every account.
      await Promise.all(Array.from({ length: Math.min(3, owners.length) }, async () => {
        while (!closed && owners.length) { const row = owners.shift(); await runOwner(row.owner_id); }
      }));
    })();
    try { await active; } finally { active = null; }
  }
  function start() {
    const tick = () => {
      if (closed) return;
      drain().catch(() => console.error('Runtime worker unavailable')).finally(() => {
        if (!closed) { timer = setTimeout(tick, intervalMs); timer.unref(); }
      });
    };
    tick();
  }
  return { start, drain, async close() { closed = true; clearTimeout(timer); if (active) await active; } };
}
