import { createPool, transaction, lockPlatform } from '../server/db.mjs';
import { hashPassword } from '../server/security.mjs';
import { username, password, name, audit } from '../server/domain.mjs';

// Password comes from stdin (not command arguments or a committed env file).
let input = '';
for await (const chunk of process.stdin) {
  input += chunk;
  if (Buffer.byteLength(input) > 1024) throw new Error('Input too large');
}
const pool = createPool();
try {
  const loginName = username(process.env.ADMIN_USERNAME || 'admin');
  const displayName = name(process.env.ADMIN_DISPLAY_NAME || '平台管理员');
  const passwordHash = await hashPassword(password(input.replace(/\r?\n$/, '')));
  await transaction(pool, async client => {
    await lockPlatform(client);
    const { rows } = await client.query("SELECT count(*)::integer AS count FROM users WHERE role='admin'");
    if (rows[0].count) throw new Error('Admin already exists; use authenticated user management');
    const { rows: groups } = await client.query('SELECT id FROM user_groups WHERE is_default');
    const { rows: users } = await client.query("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$2,$3,'admin',$4) RETURNING id", [loginName, displayName, passwordHash, groups[0].id]);
    await audit(client, users[0].id, 'admin.bootstrap', users[0].id);
  });
  console.log('Initial administrator created.');
} catch { console.error('Administrator creation failed. Check password length (12+), username, migrations, and whether an administrator already exists.'); process.exitCode = 1; }
finally { input = ''; await pool.end(); }
