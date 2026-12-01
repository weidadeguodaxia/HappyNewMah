import { createPool, migrate } from '../server/db.mjs';
const pool = createPool();
try { await migrate(pool); console.log('Database migrations applied.'); }
catch { console.error('Database migration failed; check connectivity, schema permissions and migration checksums.'); process.exitCode = 1; }
finally { await pool.end(); }
