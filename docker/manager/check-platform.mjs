// Read-only readiness: uses the project's real DB module and immutable migration hashes.
import { readdir, readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createHash } from 'node:crypto';

const timeout = setTimeout(() => {
  console.error('Platform readiness timed out; no migrations were applied.');
  process.exit(1);
}, 20000);
let pool;
let client;
try {
  const project = resolve(process.env.HAPPYNEWMAH_PROJECT || '/workspace/HappyNewMah');
  const { createPool } = await import(pathToFileURL(resolve(project, 'server/db.mjs')).href);
  pool = createPool();
  client = await pool.connect();
  await client.query('BEGIN READ ONLY');
  const names = (await readdir(resolve(project, 'migrations'))).filter(n => /^\d+.*\.sql$/.test(n)).sort();
  if (!names.length) throw new Error('No migrations');
  const { rows } = await client.query('SELECT name, checksum FROM schema_migrations');
  const applied = new Map(rows.map(row => [row.name, row.checksum]));
  if (applied.size !== names.length) throw new Error('Migration set mismatch');
  for (const name of names) {
    const sql = await readFile(resolve(project, 'migrations', name), 'utf8');
    if (applied.get(name) !== createHash('sha256').update(sql).digest('hex')) throw new Error('Migration mismatch');
  }
  for (const table of ['user_groups', 'users', 'sessions', 'login_limits', 'profiles', 'operations', 'audit_events']) {
    await client.query(`SELECT 1 FROM "${table}" LIMIT 0`);
  }
  await client.query('ROLLBACK');
  console.log('Platform readiness OK: dependency import, database tables, and migration checksums verified (read-only).');
} catch {
  console.error('Platform not ready: check project dependencies, database access, tables and migration checksums. No migrations were applied.');
  process.exitCode = 1;
} finally {
  if (client) client.release();
  if (pool) await pool.end();
  clearTimeout(timeout);
}
