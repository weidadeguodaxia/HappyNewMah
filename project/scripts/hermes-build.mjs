/** Pin/verify an installed Hermes source tree against an explicit official Git commit.
 * No imports from Hermes, installation writes, credentials, venv or dependency reads.
 */
import { constants } from 'node:fs';
import { lstat, readdir, readFile, open, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { resolve, relative, isAbsolute } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPOSITORY = 'https://github.com/NousResearch/hermes-agent';
const API = 'https://api.github.com/repos/NousResearch/hermes-agent';
const EXCLUDED_DIRECTORIES = ['.git', '.venv', 'venv', 'node_modules', '__pycache__',
  '.pytest_cache', '.mypy_cache', '.ruff_cache', 'hermes_agent.egg-info'];
const INSTALL_MARKERS = ['.install_method'];
const DEFAULT_LOCK = fileURLToPath(new URL('../docs/hermes-build-lock.json', import.meta.url));
const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
const gitBlob = bytes => createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');
const sorted = values => values.sort((a, b) => a < b ? -1 : a > b ? 1 : 0);
const canonical = object => JSON.stringify(object);
const fail = message => { throw new Error(message); };

function safePath(path) {
  if (typeof path !== 'string' || !path || path.includes('\\') || path.includes('\0') ||
      isAbsolute(path) || path.split('/').some(part => !part || part === '.' || part === '..')) {
    fail('Invalid relative source path.');
  }
  return path;
}

async function listSource(root) {
  const rootInfo = await lstat(root);
  if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) fail('Source root must be a real directory.');
  const files = [];
  async function walk(directory, prefix = '') {
    for (const name of sorted(await readdir(directory))) {
      const rel = prefix ? `${prefix}/${name}` : name;
      const info = await lstat(resolve(directory, name));
      if (info.isSymbolicLink()) fail(`Symbolic link in source tree: ${rel}`);
      if (info.isDirectory()) {
        if (!EXCLUDED_DIRECTORIES.includes(name)) await walk(resolve(directory, name), rel);
      } else if (info.isFile()) files.push(rel);
      else fail(`Special file in source tree: ${rel}`);
    }
  }
  await walk(root);
  return sorted(files);
}

async function readStable(root, path) {
  const fullPath = resolve(root, safePath(path));
  const descriptor = await open(fullPath, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const before = await descriptor.stat();
    if (!before.isFile()) fail(`Not a regular source file: ${path}`);
    const bytes = await descriptor.readFile();
    const after = await descriptor.stat();
    if (before.ino !== after.ino || before.size !== after.size || before.mtimeMs !== after.mtimeMs) {
      fail(`Source changed during hashing: ${path}`);
    }
    return { bytes, executable: Boolean(after.mode & 0o111) };
  } finally { await descriptor.close(); }
}

async function github(path) {
  const response = await fetch(`${API}/${path}`, {
    headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'HappyNewMah-source-lock' },
    signal: AbortSignal.timeout(30000), redirect: 'error',
  });
  if (!response.ok) fail(`Official GitHub metadata request failed (${response.status}).`);
  const text = await response.text();
  if (text.length > 20_000_000) fail('Official GitHub metadata exceeds size limit.');
  return JSON.parse(text);
}

async function upstream(commit) {
  if (!/^[a-f0-9]{40}$/.test(commit ?? '')) fail('--upstream-commit requires a full lowercase 40-character Git commit.');
  const record = await github(`git/commits/${commit}`);
  if (record.sha !== commit || !/^[a-f0-9]{40}$/.test(record.tree?.sha ?? '')) fail('Invalid upstream commit identity.');
  const tree = await github(`git/trees/${record.tree.sha}?recursive=1`);
  if (tree.truncated !== false || tree.sha !== record.tree.sha || !Array.isArray(tree.tree)) {
    fail('Upstream tree must be complete and match the commit.');
  }
  if (tree.tree.some(entry => !['blob', 'tree'].includes(entry.type))) fail('Git submodules require a separate source lock.');
  const blobs = tree.tree.filter(entry => entry.type === 'blob').map(entry => {
    safePath(entry.path);
    if (!['100644', '100755'].includes(entry.mode) || !/^[a-f0-9]{40}$/.test(entry.sha)) {
      fail('Unsupported upstream blob or symlink.');
    }
    if (entry.path.split('/').some(part => EXCLUDED_DIRECTORIES.includes(part))) {
      fail('Upstream source overlaps excluded dependency/runtime directories.');
    }
    return { path: entry.path, gitBlobSha1: entry.sha, gitMode: entry.mode };
  }).sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
  if (new Set(blobs.map(entry => entry.path)).size !== blobs.length) fail('Duplicate upstream source paths.');
  return {
    repository: REPOSITORY,
    commit,
    tree: record.tree.sha,
    commitUrl: `${REPOSITORY}/commit/${commit}`,
    commitDate: record.committer.date,
    blobs,
  };
}

/** Exposed for verification tests; upstreamDescriptor must come from trusted Git metadata. */
export async function snapshot(root, upstreamDescriptor) {
  const actualPaths = await listSource(root);
  const actualPathSet = new Set(actualPaths);
  const expectedPaths = new Set(upstreamDescriptor.blobs.map(entry => safePath(entry.path)));
  const missing = [...expectedPaths].filter(path => !actualPathSet.has(path));
  const unexpected = actualPaths.filter(path => !expectedPaths.has(path) && !INSTALL_MARKERS.includes(path));
  if (missing.length || unexpected.length) {
    fail(`Source inventory mismatch: ${missing.length} missing, ${unexpected.length} unexpected files. ` +
      `Missing: ${missing.slice(0, 8).join(', ')}; unexpected: ${unexpected.slice(0, 8).join(', ')}`);
  }
  const entries = [];
  const normalized = [];
  for (const blob of upstreamDescriptor.blobs) {
    const { bytes, executable } = await readStable(root, blob.path);
    let normalization = 'none';
    if (gitBlob(bytes) !== blob.gitBlobSha1) {
      // Official .gitattributes explicitly checks PowerShell out with CRLF.
      const lf = Buffer.from(bytes.toString('utf8').replaceAll('\r\n', '\n'), 'utf8');
      if (!blob.path.endsWith('.ps1') || gitBlob(lf) !== blob.gitBlobSha1) fail(`Upstream content mismatch: ${blob.path}`);
      normalization = 'crlf-to-lf';
      normalized.push(blob.path);
    }
    entries.push({ ...blob, bytes: bytes.length, sha256: sha256(bytes), executable, normalization });
  }
  // This list is deliberately fixed. Unclassified files are never read or accepted.
  for (const path of INSTALL_MARKERS.filter(path => actualPaths.includes(path))) {
    const { bytes, executable } = await readStable(root, path);
    if (!/^(docker|source|pip|uv)\n?$/.test(bytes.toString('utf8'))) fail('Unrecognized installation marker.');
    entries.push({ path, bytes: bytes.length, sha256: sha256(bytes), executable, installationGenerated: true });
  }
  entries.sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
  return { entries, normalized };
}

function lockDigest(lock) {
  return sha256(canonical({ schema: lock.schema, scope: lock.scope, upstream: lock.upstream,
    exclusions: lock.exclusions, entries: lock.entries }));
}

export async function verify(root, lock, remote = false) {
  if (lock.schema !== 1 || lock.scope !== 'installed-source-and-dependency-lockfiles' ||
      canonical(lock.exclusions) !== canonical(EXCLUDED_DIRECTORIES) || !Array.isArray(lock.entries) ||
      lock.treeSha256 !== lockDigest(lock)) fail('Invalid or modified source lock.');
  const descriptor = {
    ...lock.upstream,
    blobs: lock.entries.filter(entry => !entry.installationGenerated).map(({ path, gitBlobSha1, gitMode }) =>
      ({ path, gitBlobSha1, gitMode })),
  };
  if (remote) {
    const official = await upstream(lock.upstream.commit);
    if (canonical(official.blobs) !== canonical(descriptor.blobs) || official.tree !== descriptor.tree) {
      fail('Saved source identity does not match the official upstream tree.');
    }
  }
  const current = await snapshot(root, descriptor);
  if (canonical(current.entries) !== canonical(lock.entries)) fail('Installed source bytes, inventory or executable bits changed.');
  return { status: 'verified', commit: lock.upstream.commit, treeSha256: lock.treeSha256,
    sourceFiles: descriptor.blobs.length, installationFiles: current.entries.length - descriptor.blobs.length,
    remoteVerified: remote, dependenciesInstalledVerified: false, imageDigestVerified: false };
}

async function main() {
  const [command, ...args] = process.argv.slice(2);
  if (!['pin', 'verify'].includes(command)) {
    fail('Usage: node scripts/hermes-build.mjs pin --upstream-commit SHA [--source /opt/hermes] [--lock FILE]\n' +
      '       node scripts/hermes-build.mjs verify [--source /opt/hermes] [--lock FILE] [--remote]');
  }
  const options = {};
  for (let i = 0; i < args.length; i++) {
    const name = args[i];
    if (name === '--remote' && command === 'verify' && !options.remote) { options.remote = true; continue; }
    if (!['--source', '--lock', '--upstream-commit'].includes(name) || options[name] || !args[i + 1] || args[i + 1].startsWith('--')) {
      fail('Invalid or repeated command option.');
    }
    options[name] = args[++i];
  }
  if (command === 'verify' && options['--upstream-commit']) fail('Verification uses the commit saved in the lock.');
  const root = resolve(options['--source'] ?? '/opt/hermes');
  const destination = resolve(options['--lock'] ?? DEFAULT_LOCK);
  const insideRoot = relative(root, destination);
  if (!insideRoot.startsWith('..') && !isAbsolute(insideRoot)) fail('The source lock must be outside the Hermes installation.');
  if (command === 'verify') {
    const lock = JSON.parse(await readFile(destination, 'utf8'));
    process.stdout.write(`${JSON.stringify(await verify(root, lock, options.remote), null, 2)}\n`);
    return;
  }
  const descriptor = await upstream(options['--upstream-commit']);
  const current = await snapshot(root, descriptor);
  const versionBytes = (await readStable(root, 'hermes_cli/__init__.py')).bytes;
  const lock = {
    schema: 1,
    scope: 'installed-source-and-dependency-lockfiles',
    createdAt: new Date().toISOString(),
    version: versionBytes.toString('utf8').match(/^__version__\s*=\s*"([\d.]+)"/m)?.[1] ?? null,
    upstream: { repository: descriptor.repository, commit: descriptor.commit, tree: descriptor.tree,
      commitUrl: descriptor.commitUrl, commitDate: descriptor.commitDate,
      evidence: 'Every official tracked blob matches; only recorded PowerShell CRLF checkout normalization is allowed.' },
    exclusions: EXCLUDED_DIRECTORIES,
    limitations: [
      'Source identity does not attest to the original build process or container image digest.',
      'Dependency lockfiles are pinned; installed venv, node_modules, Python/Node binaries and OS packages are not attested.',
      'Source must be quiescent while pinning or verifying. Runtime profiles, credentials and data belong outside the installation.',
      'The trusted lock itself must be code-reviewed; this digest is not a digital signature.',
    ],
    counts: { upstreamFiles: descriptor.blobs.length, exactGitBlobMatches: descriptor.blobs.length - current.normalized.length,
      crlfNormalizedFiles: current.normalized.length, installationGeneratedFiles: current.entries.length - descriptor.blobs.length },
    dependencyLockfiles: current.entries.filter(entry => /(^|\/)(uv\.lock|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|flake\.lock)$/.test(entry.path))
      .map(({ path, sha256 }) => ({ path, sha256 })),
    entries: current.entries,
  };
  lock.treeSha256 = lockDigest(lock);
  // Refuse accidental rebaselining. To make a new baseline, explicitly choose a new --lock path.
  await writeFile(destination, `${JSON.stringify(lock, null, 2)}\n`, { flag: 'wx', mode: 0o644 });
  process.stdout.write(`${JSON.stringify({ status: 'pinned', lock: destination, commit: descriptor.commit,
    counts: lock.counts, treeSha256: lock.treeSha256 }, null, 2)}\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    // No subprocess stdout, environment variables, fetched bodies or file contents in errors.
    process.stderr.write(`Hermes source verification failed: ${error.message}\n`);
    process.exitCode = 1;
  });
}
