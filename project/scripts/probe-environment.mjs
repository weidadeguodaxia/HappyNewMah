/** Read-only P0 probe. Never loads .env files, credentials, conversations or memory. */
import { access, readFile, stat } from 'node:fs/promises';
import { constants } from 'node:fs';
import { createHash } from 'node:crypto';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { verify as verifySource } from './hermes-build.mjs';

const exec = promisify(execFile);
const flags = new Set(process.argv.slice(2));
const allowed = new Set(['--runtime-identity', '--identity-only', '--strict']);
if ([...flags].some(flag => !allowed.has(flag))) {
  process.stderr.write('Usage: node scripts/probe-environment.mjs [--runtime-identity] [--strict]\n');
  process.exit(1);
}
const exists = async path => { try { await stat(path); return true; } catch { return false; } };
const permitted = async (path, mode) => { try { await access(path, mode); return true; } catch { return false; } };
const paths = [
  '/home/lion',
  '/home/lion/.config/happynewmah/postgresql.env',
  '/workspace/HappyNewMah/demo/app.js',
  '/workspace/HappyNewMah/docs',
  '/home/hermes/.hermes',
  '/run/happynewmah-supervisor.sock',
];
async function identity() {
  return {
    uid: process.getuid?.() ?? null,
    gid: process.getgid?.() ?? null,
    groups: process.getgroups?.() ?? [],
    checks: await Promise.all(paths.map(async path => ({
      path,
      // These booleans are permission checks, not reads or writes of file contents.
      readable: await permitted(path, constants.R_OK),
      writable: await permitted(path, constants.W_OK),
    }))),
  };
}
if (flags.has('--identity-only')) {
  process.stdout.write(`${JSON.stringify(await identity(), null, 2)}\n`);
  process.exit(0);
}
const sourceFiles = [
  'pyproject.toml', 'hermes_cli/__init__.py', 'hermes_cli/profiles.py',
  'gateway/platforms/api_server.py', 'agent/memory_manager.py',
  'tools/memory_tool_store.py', 'agent/turn_usage.py',
  'agent/usage_pricing.py', 'hermes_state_usage.py',
];
const manifest = [];
for (const file of sourceFiles) {
  try {
    const bytes = await readFile(`/opt/hermes/${file}`);
    manifest.push({ file, sha256: createHash('sha256').update(bytes).digest('hex') });
  } catch { manifest.push({ file, sha256: null }); }
}
let version = null;
let buildSha = null;
try {
  const init = await readFile('/opt/hermes/hermes_cli/__init__.py', 'utf8');
  version = init.match(/^__version__\s*=\s*"([\d.]+)"/m)?.[1] ?? null;
} catch { /* Report unavailable, without printing exception paths or file content. */ }
try {
  const value = (await readFile('/opt/hermes/.hermes_build_sha', 'utf8')).trim();
  buildSha = /^[a-f0-9]{40}$/i.test(value) ? value : null;
} catch { /* Missing build identity is a release gate. */ }
async function commandAvailable(name) {
  // Fixed names only; no shell interpolation or external commands are executed here.
  return (await Promise.all((process.env.PATH ?? '').split(':').filter(Boolean)
    .map(directory => permitted(`${directory}/${name}`, constants.X_OK)))).some(Boolean);
}
async function bubblewrap() {
  if (!(await exists('/usr/bin/bwrap'))) return 'unavailable';
  try {
    await exec('/usr/bin/bwrap', ['--ro-bind', '/', '/', '--proc', '/proc', '--dev', '/dev', '--unshare-all', '/usr/bin/true'], { timeout: 5000 });
    return 'started';
  } catch { return 'cannot-start'; }
}
let runtime = { status: 'not-requested' };
if (flags.has('--runtime-identity')) {
  try {
    const { stdout } = await exec('/usr/bin/sudo', ['-n', '-u', 'hermes', '--', process.execPath,
      fileURLToPath(import.meta.url), '--identity-only'], { timeout: 5000, maxBuffer: 32768 });
    runtime = { status: 'checked', ...JSON.parse(stdout) };
  } catch { runtime = { status: 'unavailable' }; }
}
let sourceLock = { status: 'unverified' };
try {
  const lock = JSON.parse(await readFile(new URL('../docs/hermes-build-lock.json', import.meta.url), 'utf8'));
  sourceLock = await verifySource('/opt/hermes', lock);
} catch { sourceLock = { status: 'failed' }; }
const blockers = [];
if (sourceLock.status !== 'verified') blockers.push('Installed Hermes source does not match the pinned upstream source lock.');
blockers.push('Container image digest and installed dependencies still need host-side attestation.');
if (runtime.status !== 'checked' || runtime.uid !== 10000) {
  blockers.push('Expected runtime identity has not been verified.');
} else if (runtime.checks.some(check =>
  ((check.path === '/home/lion' || check.path.includes('postgresql.env')) && check.readable) ||
  (check.path.startsWith('/workspace/') && check.writable) ||
  (check.path.endsWith('supervisor.sock') && check.writable))) {
  blockers.push('Existing runtime identity can access protected paths; supplementary GID 1000 is implicated. Run scripts/verify-runtime-identity.py for the controlled comparison.');
}
blockers.push('Cross-user agent-tool isolation, memory migration and external-channel delivery still require dedicated acceptance tests.');
const result = {
  checkedAt: new Date().toISOString(),
  scope: 'read-only environment/source probe; not a P0 acceptance test',
  node: process.version,
  developmentIdentity: await identity(),
  runtimeIdentity: runtime,
  hermes: {
    root: '/opt/hermes', version, buildSha, sourceLock,
    sourceFingerprint: createHash('sha256').update(JSON.stringify(manifest)).digest('hex'), manifest,
  },
  sandbox: {
    bubblewrap: await bubblewrap(),
    dockerClient: await commandAvailable('docker'),
    podmanClient: await commandAvailable('podman'),
    dockerSocket: await exists('/var/run/docker.sock'),
    podmanSocket: await exists('/run/podman/podman.sock'),
  },
  runtimeIntegrationAllowed: false,
  blockers,
};
process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
if (flags.has('--strict') && blockers.length) process.exitCode = 2;
