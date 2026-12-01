import os
from uuid import uuid4
import httpx
import pytest
from dotenv import load_dotenv
from backend.app import create_app
from backend.db import Database
from backend.security import hash_password

if os.getenv('HM_ENV_FILE'):
    load_dotenv(os.environ['HM_ENV_FILE'], override=False)


@pytest.fixture(autouse=True)
def isolated_global_guidance(tmp_path, monkeypatch):
    # Never read or overwrite a live administrator's private settings in tests.
    monkeypatch.setenv('HM_GLOBAL_AGENTS_FILE', str(tmp_path / 'platform/global-agents.md'))


@pytest.fixture
async def app_client():
    if not os.getenv('DATABASE_URL'):
        pytest.skip('DATABASE_URL required for isolated PostgreSQL tests')
    db = Database(schema='hm_py_' + uuid4().hex)
    await db.open()
    await db.migrate()
    group = await db.one('SELECT id FROM user_groups WHERE is_default')
    password = 'Python-test-only-password-87!'
    encoded = await hash_password(password)
    admin = await db.one("INSERT INTO users(username,display_name,password_hash,role,group_id) VALUES('test_admin','Test admin',$1,'admin',$2) RETURNING *", [encoded, group['id']])
    try:
        app = create_app(Database(schema=db.schema), runtime_enabled=True, run_worker=False)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:4174') as client:
                yield app, client, admin, password
    finally:
        await db.query(f'DROP SCHEMA "{db.schema}" CASCADE')
        await db.close()

