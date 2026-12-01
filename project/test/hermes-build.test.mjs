import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { chmod, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { beforeEach, test } from 'node:test';
import { snapshot, verify } from '../scripts/hermes-build.mjs';

const sourceText = 'print("fixture")\n';
const hash = (algorithm, bytes) => createHash(algorithm).update(bytes).digest('hex');
const blobHash = text => hash('sha1', Buffer.concat([
  Buffer.from(`blob ${Buffer.byteLength(text)}\0`), Buffer.from(text),
]));
const exclusions = ['.git', '.venv', 'venv', 'node_modules', '__pycache__',
  '.pytest_cache', '.mypy_cache', '.ruff_cache', 'hermes_agent.egg-info'];

// Fail immediately if an offline verification accidentally starts using the network.
beforeEach(t => {
  t.mock.method(globalThis, 'fetch', () => { throw new Error('Network access is forbidden in source-lock tests.'); });
});

function seal(lock) {
  lock.treeSha256 = hash('sha256', JSON.stringify({
    schema: lock.schema, scope: lock.scope, upstream: lock.upstream,
    exclusions: lock.exclusions, entries: lock.entries,
  }));
  return lock;
}

async function fixture(t) {
  const temporary = await mkdtemp('/tmp/happynewmah-source-lock-test-');
  t.after(() => rm(temporary, { recursive: true, force: true }));
  const root = join(temporary, 'source');
  await mkdir(root);
  await writeFile(join(root, 'module.py'), sourceText);
  await chmod(join(root, 'module.py'), 0o644);
  const blob = { path: 'module.py', gitBlobSha1: blobHash(sourceText), gitMode: '100644' };
  const descriptor = { blobs: [blob] };
  // A small independent lock fixture avoids trusting snapshot() to construct its own expected result.
  const lock = seal({
    schema: 1,
    scope: 'installed-source-and-dependency-lockfiles',
    upstream: { repository: 'https://github.com/NousResearch/hermes-agent',
      commit: '1'.repeat(40), tree: '2'.repeat(40) },
    exclusions: [...exclusions],
    entries: [{ ...blob, bytes: Buffer.byteLength(sourceText), sha256: hash('sha256', sourceText),
      executable: false, normalization: 'none' }],
  });
  return { root, temporary, descriptor, lock };
}

test('offline verification accepts exact bytes without claiming dependency or image verification', async t => {
  const { root, descriptor, lock } = await fixture(t);
  assert.deepEqual(await snapshot(root, descriptor), { entries: lock.entries, normalized: [] });
  assert.deepEqual(await verify(root, lock), {
    status: 'verified', commit: '1'.repeat(40), treeSha256: lock.treeSha256,
    sourceFiles: 1, installationFiles: 0, remoteVerified: false,
    dependenciesInstalledVerified: false, imageDigestVerified: false,
  });
});

test('changing source content is rejected even when the file length stays the same', async t => {
  const { root, descriptor, lock } = await fixture(t);
  const changed = sourceText.replace('fixture', 'changed');
  assert.equal(Buffer.byteLength(changed), Buffer.byteLength(sourceText));
  await writeFile(join(root, 'module.py'), changed);
  await assert.rejects(snapshot(root, descriptor), /Upstream content mismatch: module\.py/);
  await assert.rejects(verify(root, lock), /Upstream content mismatch/);
});

test('unexpected private files fail inventory checking without revealing their contents', async t => {
  const { root, descriptor, lock } = await fixture(t);
  const sentinel = 'PRIVATE_TEST_ONLY_DO_NOT_PRINT_934267';
  await writeFile(join(root, '.env'), sentinel);
  const safeInventoryError = error => {
    assert.match(error.message, /1 unexpected files/);
    assert.doesNotMatch(error.message, new RegExp(sentinel));
    return true;
  };
  await assert.rejects(snapshot(root, descriptor), safeInventoryError);
  await assert.rejects(verify(root, lock), safeInventoryError);
  assert.equal(await readFile(join(root, '.env'), 'utf8'), sentinel);
});

test('missing tracked source fails snapshot and verification', async t => {
  const { root, descriptor, lock } = await fixture(t);
  await rm(join(root, 'module.py'));
  await assert.rejects(snapshot(root, descriptor), /1 missing/);
  await assert.rejects(verify(root, lock), /1 missing/);
});

test('file symlinks are rejected even when the target has the expected content', async t => {
  const { root, temporary, descriptor, lock } = await fixture(t);
  const outside = join(temporary, 'outside.py');
  await writeFile(outside, sourceText);
  await rm(join(root, 'module.py'));
  await symlink(outside, join(root, 'module.py'));
  await assert.rejects(snapshot(root, descriptor), /Symbolic link/);
  await assert.rejects(verify(root, lock), /Symbolic link/);
});

test('a symlink root and a symlink disguised as an excluded dependency directory are rejected', async t => {
  const { root, temporary, descriptor } = await fixture(t);
  const alias = join(temporary, 'alias');
  await symlink(root, alias);
  await assert.rejects(snapshot(alias, descriptor), /Source root must be a real directory/);
  await symlink(temporary, join(root, '.venv'));
  await assert.rejects(snapshot(root, descriptor), /Symbolic link/);
});

test('adding executable permission fails verification although source bytes still match upstream', async t => {
  const { root, descriptor, lock } = await fixture(t);
  await chmod(join(root, 'module.py'), 0o755);
  assert.equal((await snapshot(root, descriptor)).entries[0].executable, true);
  await assert.rejects(verify(root, lock), /executable bits changed/);
});

test('lock content, provenance and exclusion edits fail integrity checking', async t => {
  const { root, lock } = await fixture(t);
  for (const mutate of [
    edited => { edited.entries[0].sha256 = '0'.repeat(64); },
    edited => { edited.upstream.commit = '3'.repeat(40); },
    edited => { edited.exclusions.push('other-code'); },
    edited => { edited.entries.pop(); },
    edited => { edited.treeSha256 = '0'.repeat(64); },
  ]) {
    const edited = structuredClone(lock);
    mutate(edited);
    await assert.rejects(verify(root, edited), /Invalid or modified source lock/);
  }
});

test('changing the exclusion policy is rejected even when the lock digest is recomputed', async t => {
  const { root, lock } = await fixture(t);
  lock.exclusions.push('module.py');
  seal(lock);
  await assert.rejects(verify(root, lock), /Invalid or modified source lock/);
});

test('dependency directories and bytecode caches are outside the source lock', async t => {
  const { root, lock } = await fixture(t);
  for (const directory of ['.venv', 'node_modules', '__pycache__']) {
    await mkdir(join(root, directory));
    await writeFile(join(root, directory, 'generated-data'), 'ignored fixture');
  }
  assert.equal((await verify(root, lock)).status, 'verified');
  await writeFile(join(root, '.venv', 'generated-data'), 'changed dependency');
  assert.equal((await verify(root, lock)).dependenciesInstalledVerified, false);
});

test('untrusted relative paths cannot escape the source root', async t => {
  const { root, descriptor } = await fixture(t);
  for (const path of ['../outside.py', '/etc/passwd', 'folder/../../outside.py', 'folder\\outside.py', 'module.py\0']) {
    const invalid = { blobs: [{ ...descriptor.blobs[0], path }] };
    await assert.rejects(snapshot(root, invalid), /Invalid relative source path/);
  }
});

test('PowerShell checkout normalization does not permit changed content or an unrecorded byte representation', async t => {
  const { root, lock } = await fixture(t);
  const lf = 'Write-Output "fixture"\n';
  const crlf = lf.replaceAll('\n', '\r\n');
  const blob = { path: 'setup.ps1', gitBlobSha1: blobHash(lf), gitMode: '100644' };
  await rm(join(root, 'module.py'));
  await writeFile(join(root, 'setup.ps1'), crlf);
  await chmod(join(root, 'setup.ps1'), 0o644);
  const result = await snapshot(root, { blobs: [blob] });
  assert.deepEqual(result.normalized, ['setup.ps1']);
  assert.equal(result.entries[0].sha256, hash('sha256', crlf));
  assert.equal(result.entries[0].bytes, Buffer.byteLength(crlf));
  lock.entries = result.entries;
  seal(lock);
  assert.equal((await verify(root, lock)).status, 'verified');
  await writeFile(join(root, 'setup.ps1'), lf);
  await assert.rejects(verify(root, lock), /Installed source bytes/);
  await writeFile(join(root, 'setup.ps1'), 'Write-Output "changed"\r\n');
  await assert.rejects(snapshot(root, { blobs: [blob] }), /Upstream content mismatch/);
});

test('non-PowerShell line-ending changes are not silently normalized', async t => {
  const { root, descriptor } = await fixture(t);
  await writeFile(join(root, 'module.py'), sourceText.replaceAll('\n', '\r\n'));
  await assert.rejects(snapshot(root, descriptor), /Upstream content mismatch/);
});

test('installation markers are restricted and changes remain part of the locked inventory', async t => {
  const { root, descriptor, lock } = await fixture(t);
  const marker = join(root, '.install_method');
  await writeFile(marker, 'docker\n');
  await chmod(marker, 0o644);
  const result = await snapshot(root, descriptor);
  assert.equal(result.entries.find(entry => entry.path === '.install_method').installationGenerated, true);
  // A recognized but newly added installation marker is still a change to the existing lock.
  await assert.rejects(verify(root, lock), /Installed source bytes, inventory/);
  lock.entries = result.entries;
  seal(lock);
  assert.equal((await verify(root, lock)).installationFiles, 1);
  await rm(marker);
  await assert.rejects(verify(root, lock), /Installed source bytes, inventory/);
  await writeFile(marker, 'unknown private marker value');
  await assert.rejects(snapshot(root, descriptor), error => {
    assert.equal(error.message, 'Unrecognized installation marker.');
    return true;
  });
});
