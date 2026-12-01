"""Platform read model: isolated schemas only. No live user/model calls."""

import asyncio
from uuid import uuid4

import pytest

from backend import chat_read_model as model
from backend.chat_history import HistoryUpdates
from backend.chat_read_sync import ChatReadSync


@pytest.fixture(autouse=True)
def candidate_migration(tmp_path, monkeypatch):
    # Test the *normal* migration/readiness/activation path without enrolling
    # a live user's transcript or requiring the production migration to be promoted.
    from backend import db

    migrations = db.ROOT / "migrations"
    pending = migrations / "pending" / "023_platform_chat_history.sql"
    if not pending.is_file():
        return
    folder = tmp_path / "migrations"
    folder.mkdir()
    for sql in [*migrations.glob("*.sql"), pending]:
        (folder / sql.name).symlink_to(sql)
    monkeypatch.setattr(db, "ROOT", tmp_path)


class Source:
    def __init__(self, owner):
        self.owner = owner
        self.sid, self.alias, self.project = (str(uuid4()) for _ in range(3))
        self.queries = []
        self.run = None
        self.block = None
        self.gate = None

    async def call(self, payload):
        q = payload["chat"]
        self.queries.append(q)
        assert payload["op"] == "codex_chat" and payload["user_id"] == self.owner
        if q["action"] == "projects":
            if self.block:
                self.block.set()
                await self.gate.wait()
            result = {
                "projects": [{"id": self.project, "name": "项目", "workspace": "/project", "sessionCount": 1}],
                "hasMore": False,
            }
        elif q["action"] == "list":
            result = {
                "sessions": []
                if q["archived"]
                else [
                    {
                        "id": self.sid,
                        "aliasIds": [self.alias],
                        "title": "已同步测试会话",
                        "messageCount": 15,
                        "lastRun": self.run,
                        "ignoredRaw": "NEVER_PERSIST",
                        "workspace": "/project",
                    }
                ],
                "hasMore": False,
            }
        elif q["action"] == "messages":
            first = str(q["offset"]) == "0"
            ns = range(5, 15) if first else range(5)
            result = {
                "sessionId": self.sid,
                "aliasSessionId": self.alias,
                "lastRun": self.run,
                "hasMore": first,
                "nextOffset": "older" if first else 0,
                "messages": [
                    {"id": str(n), "role": "assistant", "text": f"已确认的测试消息 {n}", "raw": "NEVER_PERSIST"}
                    for n in ns
                ],
            }
        else:
            raise AssertionError("unexpected runtime call")
        return {"user_id": self.owner, "chat": {**result, "ok": True}}


async def seed(app, owner):
    runtime = Source(owner)
    sync = ChatReadSync(app.state.db, runtime, HistoryUpdates())
    assert await sync.collect(owner)
    for _ in range(2):
        s = await app.state.db.one(
            "SELECT * FROM chat_read_sessions WHERE owner_id=$1 AND id=$2", [owner, runtime.sid]
        )
        await sync.page(s)
    return sync, runtime


async def test_offline_pages_isolation_and_audit(app_client):
    app, client, admin, pwd = app_client
    db = app.state.db
    owner = str(admin["id"])
    _, src = await seed(app, owner)

    class Offline:
        async def call(self, *args):
            raise AssertionError("reading a mirrored chat contacted a runtime")

    app.state.worker.runtime = Offline()
    login = await client.post(
        "/api/login",
        headers={"Origin": "http://127.0.0.1:4174"},
        json={"username": admin["username"], "password": pwd},
    )
    assert login.status_code == 200
    root = f"/api/codex/{owner}/chat"
    opts = "store=platform&nativeIds=true"
    assert (await client.get(f"/api/codex/{owner}/status?view=chat")).json()["codex"]["historyStore"] == "platform"
    listing = (await client.get(root + "/sessions?" + opts)).json()
    assert not listing["syncPending"] and listing["sessions"][0]["id"] == src.sid and "ignoredRaw" not in str(listing)
    assert (await client.get(root + "/projects?" + opts)).json()["projects"][0]["name"] == "项目"
    url = root + "/sessions/" + src.alias + "/messages?" + opts
    a = (await client.get(url)).json()
    b = (await client.get(url + "&offset=" + a["nextOffset"])).json()
    assert (
        [m["id"] for m in b["messages"] + a["messages"]] == list(map(str, range(15)))
        and not b["hasMore"]
        and "NEVER_PERSIST" not in str(a)
    )
    other = await db.one(
        "INSERT INTO users(username,display_name,password_hash,group_id) VALUES('other','Other',$1,$2) RETURNING id",
        [admin["password_hash"], admin["group_id"]],
    )
    other = str(other["id"])
    _, foreign = await seed(app, other)
    assert (await client.get(root + "/sessions/" + foreign.sid + "/messages?" + opts)).status_code == 404
    assert (
        await client.get(f"/api/codex/{other}/chat/sessions/{foreign.sid}/messages?" + opts)
    ).status_code == 200
    assert await db.one("SELECT 1 FROM audit_events WHERE action='chat.messages.read' AND target_id=$1", [other])
    await client.post(
        "/api/login", headers={"Origin": "http://127.0.0.1:4174"}, json={"username": "other", "password": pwd}
    )
    assert (await client.get(url)).status_code == 403


async def test_late_catalog_and_inflight_page_cannot_restore_deleted_session(app_client):
    app, _, admin, _ = app_client
    db = app.state.db
    owner = str(admin["id"])
    src = Source(owner)
    sync = ChatReadSync(db, src, HistoryUpdates())
    await sync.collect(owner)
    old = await db.one("SELECT * FROM chat_read_sessions WHERE owner_id=$1", [owner])
    src.block = asyncio.Event()
    src.gate = asyncio.Event()
    task = asyncio.create_task(sync.collect(owner))
    await asyncio.wait_for(src.block.wait(), 2)
    await sync.observe(owner, {"action": "delete"}, {"sessionId": src.sid, "aliasSessionId": src.alias})
    src.gate.set()
    assert not await task
    await sync.page(old)
    await sync.collect(owner)
    async with db.transaction() as c:
        assert not (await model.read(c, owner, {"action": "list", "offset": 0}))["sessions"]
        assert not await c.one("SELECT 1 FROM chat_read_messages WHERE owner_id=$1", [owner])


async def test_failed_backfill_preserves_cursor_and_old_confirmed_history(app_client):
    app, _, admin, _ = app_client
    db = app.state.db
    owner = str(admin["id"])
    sync, src = await seed(app, owner)
    src.run = {"requestId": str(uuid4()), "sessionId": src.sid, "state": "running", "turnId": "turn"}
    await sync.collect(owner)
    async with db.transaction() as c:
        v = await model.read(c, owner, {"action": "messages", "sessionId": src.sid, "offset": 0})
        assert v["messages"] and v["syncPending"] and v["lastRun"]["state"] == "running"
    src.run["state"] = "completed"
    await sync.collect(owner)
    s = await db.one("SELECT * FROM chat_read_sessions WHERE owner_id=$1", [owner])
    old = src.call

    async def fail_page(q):
        raise OSError("test disconnect")

    src.call = fail_page
    with pytest.raises(OSError):
        await sync.page(s)
    assert (await db.one("SELECT resume FROM chat_read_sessions WHERE owner_id=$1", [owner]))["resume"] == "0"
    src.call = old
    await sync.page(s)
    await sync.page(s)  # repeated delivery cannot append twice
    sync = ChatReadSync(db, src, HistoryUpdates())
    s = await db.one("SELECT * FROM chat_read_sessions WHERE owner_id=$1", [owner])
    assert s["resume"] == "older"
    await sync.page(s)
    async with db.transaction() as c:
        await model.scope(c, owner)
        assert (await c.one("SELECT count(*) AS n FROM chat_read_messages WHERE owner_id=$1", [owner]))["n"] == 15


@pytest.mark.browser
async def test_signed_in_browser_refresh_offline(app_client, monkeypatch, tmp_path):
    import os
    import socket
    from pathlib import Path
    import uvicorn
    from playwright.async_api import async_playwright, expect
    import backend.app as app_module
    from backend.db import Database

    original, _, admin, password = app_client
    owner = str(admin["id"])
    await seed(original, owner)
    # Dist is an isolated candidate; never swap the running site's assets.
    if os.getenv("HM_TEST_FRONTEND_DIST"):
        (tmp_path / "frontend").mkdir()
        (tmp_path / "frontend/dist").symlink_to(Path(os.environ["HM_TEST_FRONTEND_DIST"]))
        monkeypatch.setattr(app_module, "ROOT", tmp_path)
    attempts = []

    class Disconnected:
        async def call(self, payload):
            attempts.append(payload["op"])
            raise AssertionError("unexpected container call")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app = app_module.create_app(
        Database(schema=original.state.db.schema),
        origin=base,
        runtime=Disconnected(),
        runtime_enabled=True,
        run_worker=False,
    )
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(300):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.01)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(args=["--no-sandbox"])
            try:
                page = await browser.new_page()
                await page.goto(base)
                await page.get_by_label("用户名", exact=True).fill(admin["username"])
                await page.get_by_label("密码", exact=True).fill(password)
                await page.get_by_role("button", name="进入工作台", exact=True).click()
                body = page.get_by_text("已确认的测试消息 14", exact=True)
                await expect(body).to_be_visible()
                await page.add_init_script("""new MutationObserver((_,ob)=>{const m=document.querySelector('[data-message-id="14"]');
                    if(m && m.getBoundingClientRect().height>0){window.firstHistoryMs=performance.now();ob.disconnect();}})
                    .observe(document,{childList:true,subtree:true})""")
                for size in ({"width": 1440, "height": 900}, {"width": 390, "height": 844}):
                    await page.set_viewport_size(size)
                    await page.reload(wait_until="domcontentloaded")
                    await expect(body).to_be_visible()
                    print(
                        "offline browser first history:",
                        size["width"],
                        round(await page.evaluate("window.firstHistoryMs")),
                        "ms",
                    )
                    assert await page.get_by_label("消息内容", exact=True).is_disabled()
                assert not attempts
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


async def test_rls_transcripts_and_cyclic_source(app_client):
    app, _, admin, _ = app_client
    db = app.state.db
    owner = str(admin["id"])
    sync, src = await seed(app, owner)
    async with db.transaction() as c:
        # Normal application role has neither SUPERUSER nor BYPASSRLS in deployment.
        bypass = await c.one("SELECT rolsuper OR rolbypassrls AS bypass FROM pg_roles WHERE rolname=current_user")
        if not bypass["bypass"]:
            for allowed, n in [(str(uuid4()), 0), (owner, 15)]:
                await model.scope(c, allowed)
                assert (await c.one("SELECT count(*) AS n FROM chat_read_messages"))["n"] == n
    await db.query(
        "UPDATE chat_read_sessions SET version=version+1,consumed=0,resume='0' WHERE owner_id=$1", [owner]
    )
    original = src.call

    async def cycle(req):
        v = await original(req)
        v["chat"].update(messages=[], hasMore=True, nextOffset="a" if req["chat"]["offset"] in (0, "b") else "b")
        return v

    src.call = cycle

    async def page():
        await sync.page(await db.one("SELECT * FROM chat_read_sessions WHERE owner_id=$1", [owner]))

    await page()
    await page()
    with pytest.raises(ValueError, match="cyclic"):
        await page()
    async with db.transaction() as c:
        v = await model.read(c, owner, {"action": "messages", "sessionId": src.sid})
        assert v["syncPending"] and len(v["messages"]) == 10
