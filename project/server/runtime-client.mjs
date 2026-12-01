import { createConnection } from 'node:net';

export class RuntimeError extends Error {
  constructor(code = 'CONTROLLER_UNAVAILABLE') {
    super('运行控制器不可用或响应无法核验');
    this.code = code;
  }
}
const operations = new Set(['create_user', 'list_users', 'status_user', 'start_user', 'stop_user']);
const profileOperations = new Set(['list', 'status', 'create', 'start', 'stop', 'delete']);
const idPattern = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/;
// Only this module knows the wire protocol. Callers supply database-derived UUIDs
// and native identities. No shell, subprocess, arbitrary paths, config or commands.
export function createRuntimeClient({ socketPath = '/run/happynewmah-runtime/control.sock', timeoutMs = 180000 } = {}) {
  return {
    async call(payload) {
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new RuntimeError('INVALID_RUNTIME_TARGET');
      const allowed = payload.op === 'profile' ? ['op', 'user_id', 'operation', 'profile'] : payload.op === 'list_users' ? ['op'] : ['op', 'user_id'];
      if (Object.keys(payload).some(key => !allowed.includes(key)) ||
          (!operations.has(payload.op) && payload.op !== 'profile') ||
          (payload.op !== 'list_users' && !idPattern.test(payload.user_id || '')) ||
          (payload.op === 'profile' && (!profileOperations.has(payload.operation) ||
            (payload.operation !== 'list' && !/^(default|p-[a-f0-9]{32})$/.test(payload.profile || ''))))) {
        throw new RuntimeError('INVALID_RUNTIME_TARGET');
      }
      const wire = `${JSON.stringify(payload)}\n`;
      return new Promise((resolve, reject) => {
        const connection = createConnection(socketPath);
        const chunks = [];
        let size = 0, settled = false;
        const finish = (error, value) => {
          if (settled) return;
          settled = true;
          clearTimeout(deadline);
          connection.destroy();
          if (error) reject(error); else resolve(value);
        };
        const deadline = setTimeout(() => finish(new RuntimeError('CONTROLLER_TIMEOUT')), timeoutMs);
        connection.on('connect', () => connection.write(wire));
        connection.on('data', chunk => {
          size += chunk.length;
          if (size > 262144) return finish(new RuntimeError('INVALID_RUNTIME_RESPONSE'));
          chunks.push(chunk);
          if (!chunk.includes(10)) return;
          try {
            const data = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            if (!data || typeof data !== 'object' || typeof data.ok !== 'boolean') throw new Error();
            if (!data.ok) {
              // Never return raw host messages: they can contain paths or secrets.
              const code = typeof data.error?.code === 'string' && /^[a-z_]{1,64}$/.test(data.error.code)
                ? `HOST_${data.error.code.toUpperCase()}` : 'HOST_REJECTED';
              return finish(new RuntimeError(code));
            }
            finish(null, data);
          } catch { finish(new RuntimeError('INVALID_RUNTIME_RESPONSE')); }
        });
        connection.on('error', () => finish(new RuntimeError()));
        connection.on('end', () => finish(new RuntimeError('INVALID_RUNTIME_RESPONSE')));
      });
    },
  };
}

export function capabilitiesView(result) {
  if (result.runtimeIntegrationAllowed !== true || result.network !== 'none') throw new RuntimeError('RUNTIME_CAPABILITY_MISMATCH');
  const limits = {};
  for (const key of ['max_profiles', 'max_named_profiles', 'max_running', 'max_users', 'max_running_users']) {
    if (!Number.isInteger(result.limits?.[key]) || result.limits[key] < 0) throw new RuntimeError('INVALID_RUNTIME_RESPONSE');
    limits[key] = result.limits[key];
  }
  return { network: 'none', limits, diskHardQuotaEnforced: result.diskHardQuotaEnforced === true };
}

// These are different facts in the deployed protocol: profiles is a durable,
// conservative host quota journal; runtime_observations is the native readback.
// Never fill a missing observation from a reservation, including uncertain ones.
export function profileList(result, expectedOwnerId) {
  if (!result || typeof result !== 'object' || result.operation !== 'list' || result.user_id !== expectedOwnerId || !idPattern.test(expectedOwnerId || '') ||
      !Array.isArray(result.profiles) || !Array.isArray(result.runtime_observations)) {
    throw new RuntimeError('INVALID_PROFILE_OBSERVATION');
  }
  const managed = new Set();
  const reservations = result.profiles.map(profile => {
    if (!profile || typeof profile.name !== 'string' || !/^[a-z][a-z0-9_-]{0,47}$/.test(profile.name) || managed.has(profile.name) ||
        ['running', 'enabled', 'uncertain'].some(key => typeof profile[key] !== 'boolean')) throw new RuntimeError('INVALID_PROFILE_OBSERVATION');
    managed.add(profile.name);
    return { name: profile.name, running: profile.running, enabled: profile.enabled, uncertain: profile.uncertain };
  });
  const seen = new Set();
  const observations = result.runtime_observations.map(profile => {
    if (!profile || !managed.has(profile.name) || seen.has(profile.name) ||
        (profile.state !== undefined && !['running', 'stopped', 'failed', 'starting', 'stopping', 'unknown'].includes(profile.state)) ||
        (profile.enabled !== undefined && typeof profile.enabled !== 'boolean')) throw new RuntimeError('INVALID_PROFILE_OBSERVATION');
    seen.add(profile.name);
    return { name: profile.name, state: profile.state ?? 'unknown', enabled: profile.enabled ?? null };
  });
  return { reservations, observations };
}

export function containerStatus(result, expectedOwnerId) {
  if (!result || typeof result !== 'object' || !idPattern.test(expectedOwnerId || '') || result.user_id !== expectedOwnerId ||
      !['creating', 'ready', 'retained', 'purged', 'cleanup_required', 'deleting'].includes(result.state) ||
      ['container_present', 'running', 'volume_present'].some(key => typeof result[key] !== 'boolean') ||
      (result.container_id !== null && (typeof result.container_id !== 'string' || !result.container_id)) ||
      (result.container_present && result.container_id === null) || (!result.container_present && result.running)) {
    throw new RuntimeError('INVALID_CONTAINER_OBSERVATION');
  }
  return { registryState: result.state, containerId: result.container_id, present: result.container_present,
    running: result.running, dataRetained: result.volume_present };
}

export function registryUsers(result) {
  if (!result || !Array.isArray(result.users)) throw new RuntimeError('INVALID_RUNTIME_RESPONSE');
  const seen = new Set();
  return result.users.map(user => {
    if (!user || !idPattern.test(user.user_id || '') || seen.has(user.user_id) ||
        typeof user.state !== 'string' || !user.state ||
        (user.container_id !== null && (typeof user.container_id !== 'string' || !user.container_id))) {
      throw new RuntimeError('INVALID_RUNTIME_RESPONSE');
    }
    seen.add(user.user_id);
    return { user_id: user.user_id, container_id: user.container_id, state: user.state };
  });
}
