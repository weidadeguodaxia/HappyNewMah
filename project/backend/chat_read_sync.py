"""Single-manager background reader. Only the three read-only tenant RPCs are used."""

import asyncio
import hashlib
from contextlib import suppress
import logging
import time

from . import chat_read_model as model


class ChatReadSync:
    def __init__(self, db, runtime, updates):
        self.db, self.runtime, self.updates = db, runtime, updates
        self.tasks = []
        self.due = {}
        self.wake = asyncio.Event()

    def start(self):
        self.tasks = [asyncio.create_task(self.catalog_loop()), asyncio.create_task(self.history_loop())]

    async def close(self):
        for t in self.tasks:
            t.cancel()
        for t in self.tasks:
            with suppress(asyncio.CancelledError):
                await t

    async def source(self, owner, q):
        assert q["action"] in ("list", "projects", "messages")
        v = await self.runtime.call(dict(op="codex_chat", user_id=str(owner), chat=q))
        if v.get("user_id") != str(owner) or v.get("chat", {}).get("ok") is not True:
            raise ValueError("source unavailable")
        return v["chat"]

    async def collect(self, owner):
        async with self.db.transaction() as c:
            epoch = (await model.lock(c, owner))["epoch"]
        sessions = {}
        projects = {}
        for action, archived, target in [
            ("list", False, sessions),
            ("list", True, sessions),
            ("projects", False, projects),
        ]:
            offset = 0
            while True:
                q = dict(action=action, offset=offset)
                if action == "list":
                    q["archived"] = archived
                value = await self.source(owner, q)
                page = value["sessions" if action == "list" else "projects"]
                if len(page) > 30 or (value["hasMore"] and not page) or offset > 1000000:
                    raise ValueError("invalid catalog page")
                for item in page:
                    v = model.session_view(item) if action == "list" else model.project_view(item)
                    if v["id"] in target or (action == "list" and v["archived"] != archived):
                        raise ValueError("unstable catalog")
                    target[v["id"]] = v
                if not value["hasMore"]:
                    break
                offset += len(page)
        async with self.db.transaction() as c:
            if (await model.lock(c, owner))["epoch"] != epoch:
                return False
            old = await c.query(
                "SELECT id,data FROM chat_read_projects WHERE owner_id=$1 ORDER BY list_order,id", [owner]
            )
            changed = [r["data"] for r in old] != list(projects.values())
            if changed:
                await c.query("DELETE FROM chat_read_projects WHERE owner_id=$1", [owner])
                for i, v in enumerate(projects.values()):
                    await c.query("INSERT INTO chat_read_projects VALUES($1,$2,$3,$4)", [owner, v["id"], v, i])
            for v in sessions.values():
                changed = await model.put(c, owner, v) or changed
            removed = await c.query(
                "DELETE FROM chat_read_sessions WHERE owner_id=$1 AND NOT deleted AND NOT(id=ANY($2::uuid[])) RETURNING id",
                [owner, list(sessions)],
            )
            first = await c.one(
                "SELECT catalog_at IS NULL AS first FROM chat_read_owners WHERE owner_id=$1", [owner]
            )
            await c.query("UPDATE chat_read_owners SET catalog_at=now() WHERE owner_id=$1", [owner])
        if changed or removed or first["first"]:
            self.updates.notify(owner)
        return True

    async def catalog_loop(self):
        while True:
            try:
                self.wake.clear()
                owners = await self.db.query(
                    "SELECT r.owner_id FROM user_runtimes r JOIN users u ON u.id=r.owner_id WHERE u.status='active' AND r.state='ready' ORDER BY r.owner_id"
                )
                for r in owners:
                    owner = str(r["owner_id"])
                    if self.due.get(owner, 0) > time.monotonic():
                        continue
                    self.due[owner] = time.monotonic() + 60
                    try:
                        if not await self.collect(owner):
                            self.due[owner] = 0
                    except Exception:
                        logging.getLogger(__name__).warning("Chat catalog sync deferred for %s", owner)
            except Exception:
                logging.getLogger(__name__).warning("Chat catalog sync deferred")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 5)

    async def page(self, s):
        owner, sid, version = s["owner_id"], str(s["id"]), s["version"]
        resume = s["resume"]
        q = dict(action="messages", sessionId=sid, offset=0 if resume == "0" else resume)
        v = await self.source(owner, q)
        if v["sessionId"] != sid or (s["alias"] and v.get("aliasSessionId") != str(s["alias"])):
            raise ValueError("history binding")
        last = model.run_view(v.get("lastRun"), sid, str(s["alias"]) if s["alias"] else None)
        if last != s["data"].get("lastRun") or (last and last["state"] not in model.FINAL):
            raise ValueError("run changed")
        rows = []
        for m in reversed(v["messages"]):
            if m["role"] not in ("user", "assistant"):
                raise ValueError("non-display item")
            rows.append(
                (
                    model.text(m["id"], 256),
                    m["role"],
                    model.text(m["text"], 1024 * 1024),
                    model.text(m["turnId"], 256) if m.get("turnId") else None,
                )
            )
        cursor = str(v["nextOffset"]) if v["hasMore"] else None
        if cursor is not None and (cursor in ("0", "", resume) or len(cursor) > 4096):
            raise ValueError("invalid cursor")
        async with self.db.transaction() as c:
            await model.scope(c, owner)
            current = await c.one(
                "SELECT version,resume,deleted FROM chat_read_sessions WHERE owner_id=$1 AND id=$2 FOR UPDATE",
                [owner, sid],
            )
            if not current or current["deleted"] or (current["version"], current["resume"]) != (version, resume):
                return
            if cursor is not None:
                fresh = await c.one(
                    """INSERT INTO chat_read_cursors VALUES($1,$2,$3,$4)
                      ON CONFLICT DO NOTHING RETURNING 1 AS inserted""",
                    [owner, sid, version, hashlib.sha256(cursor.encode()).digest()],
                )
                if not fresh:
                    raise ValueError("cyclic history cursor")
            if resume == "0" or cursor is None:
                await c.query(
                    "DELETE FROM chat_read_cursors WHERE owner_id=$1 AND session_id=$2 AND (version!=$3 OR $4)",
                    [owner, sid, version, cursor is None],
                )
            for i, (key, role, body, turn) in enumerate(rows):
                await c.query(
                    """INSERT INTO chat_read_messages(owner_id,session_id,version,item_id,position,role,body,turn_id)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(owner_id,session_id,version,item_id) DO NOTHING""",
                    [owner, sid, version, key, s["consumed"] + i, role, body, turn],
                )
            consumed = s["consumed"] + len(rows)
            publish = consumed >= 10 or cursor is None or not s["serving"] and bool(rows)
            await c.query(
                """UPDATE chat_read_sessions SET consumed=$3,resume=$4,next_try=now(),serving=CASE WHEN $5 THEN version ELSE serving END
                   WHERE owner_id=$1 AND id=$2""",
                [owner, sid, consumed, cursor, publish],
            )
            await c.query(
                "DELETE FROM chat_read_messages WHERE owner_id=$1 AND session_id=$2 AND version NOT IN ($3,$4)",
                [owner, sid, version, version if publish else s["serving"]],
            )
        if publish:
            self.updates.history_only(owner)

    async def history_loop(self):
        while True:
            try:
                s = await self.db.one("""SELECT s.* FROM chat_read_sessions s JOIN users u ON u.id=s.owner_id JOIN user_runtimes r ON r.owner_id=s.owner_id
                  WHERE u.status='active' AND r.state='ready' AND s.resume IS NOT NULL AND NOT s.deleted AND s.next_try<=now()
                  AND COALESCE(s.data->'lastRun'->>'state','completed') IN ('completed','failed','interrupted')
                  ORDER BY (s.serving!=s.version) DESC,s.next_try,(s.data->>'updatedAt')::double precision DESC LIMIT 1""")
                if not s:
                    await asyncio.sleep(1)
                    continue
                try:
                    await self.page(s)
                except Exception:
                    await self.db.query(
                        "UPDATE chat_read_sessions SET next_try=now()+interval '1 minute' WHERE owner_id=$1 AND id=$2 AND version=$3",
                        [s["owner_id"], s["id"], s["version"]],
                    )
                    logging.getLogger(__name__).warning("Chat history page deferred for %s", s["owner_id"])
                await asyncio.sleep(0.03)
            except Exception:
                logging.getLogger(__name__).warning("Chat history sync deferred")
                await asyncio.sleep(3)

    async def observe(self, owner, q, result):
        """Persist confirmed local changes before returning success; fence older catalog reads."""
        action = q["action"]
        relevant = action in (
            "create_project",
            "create",
            "delete",
            "archive",
            "restore",
            "rename",
            "pin",
            "send",
            "poll",
            "stop",
            "approve",
        )
        if not relevant:
            return
        async with self.db.transaction() as c:
            await model.lock(c, owner)
            if action == "create_project":
                v = model.project_view(result["project"])
                await c.query(
                    "INSERT INTO chat_read_projects VALUES($1,$2,$3,-1) ON CONFLICT(owner_id,id) DO UPDATE SET data=excluded.data",
                    [owner, v["id"], v],
                )
            elif action in ("create", "rename", "pin"):
                await model.put(c, owner, model.session_view(result))
            elif action == "delete":
                await model.remove(c, owner, model.identity(result["sessionId"]), result.get("aliasSessionId"))
            else:
                sid = model.identity(result["sessionId"])
                s = await c.one(
                    "SELECT data FROM chat_read_sessions WHERE owner_id=$1 AND id=$2 AND NOT deleted", [owner, sid]
                )
                if s:
                    v = s["data"]
                    if action in ("archive", "restore"):
                        v = {**v, "archived": action == "archive"}
                    else:
                        run = model.run_view(result, sid, result.get("aliasSessionId"))
                        old = v.get("lastRun")
                        if run == old or old and action == "poll" and old["requestId"] != run["requestId"]:
                            return
                        v = {**v, "lastRun": run}
                    await model.put(c, owner, v)
            await c.query("UPDATE chat_read_owners SET epoch=epoch+1 WHERE owner_id=$1", [owner])
        self.due[str(owner)] = 0
        self.wake.set()
