import pg from 'pg';
import { readFile, readdir } from 'node:fs/promises';
import { createHash } from 'node:crypto';

export function createPool({ connectionString = process.env.DATABASE_URL, schema = process.env.DATABASE_SCHEMA || 'happynewmah' } = {}) {
  if (!/^[a-z][a-z0-9_]{0,62}$/.test(schema) || ['public', 'information_schema'].includes(schema) || schema.startsWith('pg_')) throw new Error('Invalid dedicated database schema');
  const pool = new pg.Pool({ connectionString, options: `-c search_path=${schema},pg_catalog -c statement_timeout=15000 -c lock_timeout=10000`, max: 10 });
  pool.schema = schema;
  // Connection errors must never include credentials or raw SQL in logs.
  pool.on('error', () => console.error('Database connection unavailable'));
  return pool;
}

export async function transaction(pool, fn) {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const result = await fn(client);
    await client.query('COMMIT');
    return result;
  } catch (error) {
    await client.query('ROLLBACK').catch(() => {});
    throw error;
  } finally { client.release(); }
}

export async function migrate(pool) {
  const directory = new URL('../migrations/', import.meta.url);
  await transaction(pool, async client => {
    await client.query("SELECT pg_advisory_xact_lock(hashtext($1))", [`${pool.schema}:migrations`]);
    await client.query(`CREATE SCHEMA IF NOT EXISTS "${pool.schema}"`);
    await client.query('CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())');
    for (const name of (await readdir(directory)).filter(n => /^\d+.*\.sql$/.test(n)).sort()) {
      const sql = await readFile(new URL(name, directory), 'utf8');
      const checksum = createHash('sha256').update(sql).digest('hex');
      const { rows } = await client.query('SELECT checksum FROM schema_migrations WHERE name=$1', [name]);
      if (rows.length) {
        if (rows[0].checksum !== checksum) throw new Error(`Migration checksum mismatch: ${name}`);
        continue;
      }
      await client.query(sql);
      await client.query('INSERT INTO schema_migrations(name,checksum) VALUES($1,$2)', [name, checksum]);
    }
  });
}

// Policy changes and reservation creation share this lock. P1 favors a simple,
// verifiable ordering; P2 may narrow it after equivalent concurrency tests exist.
export async function lockPlatform(client) {
  await client.query("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':platform-policy'))");
}
