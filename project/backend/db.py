"""Compatibility with the existing immutable SQL migrations and advisory locks."""
import hashlib
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

ROOT = Path(__file__).resolve().parent.parent


class Connection:
    def __init__(self, connection):
        self.raw = connection

    async def query(self, sql, params=()):
        # Existing SQL uses numbered PostgreSQL parameters. Reorder repeats;
        # values remain driver-bound, never interpolated into the SQL text.
        ordered = []
        def replace(match):
            value = params[int(match[1]) - 1]
            ordered.append(Jsonb(value) if isinstance(value, dict) else value)
            return '%s'
        converted = re.sub(r'\$(\d+)', replace, sql)
        cursor = await self.raw.execute(converted, ordered or None)
        return await cursor.fetchall() if cursor.description else []

    async def one(self, sql, params=()):
        rows = await self.query(sql, params)
        return rows[0] if rows else None


class Database:
    def __init__(self, url=None, schema=None):
        self.schema = schema or os.getenv('DATABASE_SCHEMA', 'happynewmah')
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', self.schema) or self.schema in ('public', 'information_schema') or self.schema.startswith('pg_'):
            raise ValueError('Invalid dedicated database schema')
        self.pool = AsyncConnectionPool(url or os.getenv('DATABASE_URL', ''), open=False, min_size=1, max_size=10,
            kwargs={'autocommit': True, 'row_factory': dict_row,
                    'options': f'-c search_path={self.schema},pg_catalog -c statement_timeout=15000 -c lock_timeout=10000'})

    async def open(self):
        await self.pool.open()
        await self.pool.wait(timeout=15)

    async def close(self):
        await self.pool.close()

    @asynccontextmanager
    async def connection(self):
        async with self.pool.connection() as raw:
            yield Connection(raw)

    @asynccontextmanager
    async def transaction(self, policy=False):
        async with self.pool.connection() as raw:
            async with raw.transaction():
                client = Connection(raw)
                if policy:
                    await client.query("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':platform-policy'))")
                yield client

    async def query(self, sql, params=()):
        async with self.connection() as client:
            return await client.query(sql, params)

    async def one(self, sql, params=()):
        async with self.connection() as client:
            return await client.one(sql, params)

    async def migrate(self):
        async with self.transaction() as c:
            await c.query('SELECT pg_advisory_xact_lock(hashtext($1))', [f'{self.schema}:migrations'])
            await c.query(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            await c.query('CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())')
            for path in sorted((ROOT / 'migrations').glob('*.sql')):
                sql = path.read_text()
                checksum = hashlib.sha256(sql.encode()).hexdigest()
                row = await c.one('SELECT checksum FROM schema_migrations WHERE name=$1', [path.name])
                if row:
                    if row['checksum'] != checksum:
                        raise ValueError('Migration checksum mismatch')
                    continue
                await c.query(sql)
                await c.query('INSERT INTO schema_migrations(name,checksum) VALUES($1,$2)', [path.name, checksum])

    async def readiness(self):
        rows = await self.query('SELECT name,checksum FROM schema_migrations')
        applied = {r['name']: r['checksum'] for r in rows}
        expected = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT / 'migrations').glob('*.sql')}
        if expected != applied:
            raise ValueError('Database migrations missing or modified')
        await self.query('SELECT owner_id FROM user_runtimes LIMIT 0')
