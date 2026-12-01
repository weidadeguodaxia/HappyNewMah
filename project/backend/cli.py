"""python -m backend.cli migrate|check|admin (password on stdin only)."""
import asyncio
import os
import sys
from dotenv import load_dotenv
from .db import Database, ROOT
from .domain import username, name, password, audit
from .security import hash_password

async def main():
    if os.getenv('HM_ENV_FILE'):
        load_dotenv(os.environ['HM_ENV_FILE'], override=False)
    if len(sys.argv)>1 and sys.argv[1]=='channel-key':
        from .credentials import initialize_key
        initialize_key()
        print('Private channel credential key initialized; existing keys are never overwritten.')
        return
    db = Database()
    await db.open()
    try:
        command = sys.argv[1] if len(sys.argv) > 1 else 'check'
        if command == 'migrate':
            await db.migrate()
            print('Database migrations applied.')
        elif command == 'check':
            await db.readiness()
            if not (ROOT / 'frontend/dist/index.html').is_file():
                raise ValueError('Frontend build missing')
            print('Platform readiness OK: Python dependencies, database migrations and React build verified.')
        elif command == 'admin':
            value = sys.stdin.buffer.read(257)
            secret = password(value.decode())
            encoded = await hash_password(secret)
            login_name = username(os.getenv('ADMIN_USERNAME', 'admin'))
            display = name(os.getenv('ADMIN_DISPLAY_NAME', '管理员'))
            async with db.transaction(policy=True) as c:
                if await c.one("SELECT id FROM users WHERE role='admin' LIMIT 1"):
                    raise ValueError('Administrator already exists')
                group = await c.one('SELECT id FROM user_groups WHERE is_default')
                user = await c.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES($1,$2,$3,'admin',$4) RETURNING id", [login_name, display, encoded, group['id']])
                from .autollm_provision import register
                await register(c, user['id'])
                await audit(c, user['id'], 'user.bootstrap_admin', user['id'])
            print('Administrator created.')
        else:
            raise ValueError('Unknown command')
    finally:
        await db.close()

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print('Operation failed: check configuration, migrations and command prerequisites.', file=sys.stderr)
        sys.exit(1)
