"""Tenant-scoped PostgreSQL projection. No read path calls a user container."""

import base64
import math
from uuid import UUID

from deployment.codex.model_errors import SAFE_ERRORS
from .domain import fail

FINAL = {"completed", "failed", "interrupted"}
BUSY = {"queued", "running", "reconciliation_required", "awaiting_approval", "stopping"}

FAILURES = {
    "CODEX_UPSTREAM_RETRIES_EXHAUSTED": "模型上游请求失败，已间隔 5 秒重试 5 次，请稍后继续。",
    "CODEX_IMAGE_COMPLEXITY_UNSUPPORTED": "生图模型不支持本次思考等级，请核对上游生图配置后继续。",
    "CODEX_CONTEXT_LIMIT": "会话超过模型上下文限制，请新建会话并补充必要信息。",
    "CODEX_USAGE_LIMIT": "模型额度或调用频率受限，请核对厂商额度或稍后继续。",
    "CODEX_UPSTREAM_UNAVAILABLE": "模型连接中断或暂不可用，请核对历史和已执行操作后继续。",
    "CODEX_MODEL_REQUIRED": "尚未应用可用模型，请到 Codex 运行环境检查模型配置。",
    "CODEX_INFERENCE_FAILED": "助手执行失败，请核对模型配置、历史和已执行操作后继续。",
    **SAFE_ERRORS,
}


def identity(value):
    return str(UUID(value))


def text(value, limit):
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise ValueError("invalid display field")
    return value


def run_view(value, sid, alias):
    if value is None:
        return None
    if identity(value["sessionId"]) not in (sid, alias):
        raise ValueError("invalid run binding")
    result = {
        "sessionId": sid,
        "requestId": identity(value["requestId"]),
        "state": text(value["state"], 64),
        "turnId": text(value["turnId"], 256) if value.get("turnId") else None,
    }
    if result["state"] not in FINAL | BUSY:
        raise ValueError("unknown run state")
    if alias:
        result["aliasSessionId"] = alias
    # Never store raw vendor errors; only the platform's classified public copy.
    if result["state"] == "failed":
        code = (value.get("error") or {}).get("code")
        if code not in FAILURES:
            code = "CODEX_INFERENCE_FAILED"
        result["error"] = {"code": code, "message": FAILURES[code]}
    return result


def session_view(v):
    sid = identity(v["id"])
    aliases = [identity(a) for a in v.get("aliasIds", [])]
    alias = aliases[0] if aliases else None
    if len(aliases) > 1:
        raise ValueError("invalid aliases")
    updated = float(v.get("updatedAt", 0))
    count = int(v.get("messageCount", 0))
    if not math.isfinite(updated) or count < 0:
        raise ValueError("invalid metadata")
    return dict(
        id=sid,
        aliasIds=aliases,
        title=text(v["title"], 256),
        source=text(v.get("source", "native"), 32),
        projectId=identity(v["projectId"]) if v.get("projectId") else None,
        projectPath=text(v.get("projectPath", ""), 256),
        workspace=text(v.get("workspace", ""), 512),
        updatedAt=updated,
        messageCount=count,
        pinned=bool(v.get("pinned")),
        archived=bool(v.get("archived")),
        titleCustom=bool(v.get("titleCustom")),
        nativeStatus=None,
        lastRun=run_view(v.get("lastRun"), sid, alias),
    )


def project_view(v):
    return dict(
        id=identity(v["id"]),
        name=text(v["name"], 256),
        workspace=text(v["workspace"], 512),
        sessionCount=int(v["sessionCount"]),
    )


async def scope(c, owner):
    await c.query("SELECT set_config('happynewmah.chat_owner',$1,true)", [str(owner)])


async def lock(c, owner):
    await scope(c, owner)
    await c.query("INSERT INTO chat_read_owners(owner_id) VALUES($1) ON CONFLICT DO NOTHING", [owner])
    return await c.one("SELECT epoch FROM chat_read_owners WHERE owner_id=$1 FOR UPDATE", [owner])


async def put(c, owner, v):
    sid = v["id"]
    alias = next(iter(v["aliasIds"]), None)
    old = await c.one("SELECT data,deleted FROM chat_read_sessions WHERE owner_id=$1 AND id=$2", [owner, sid])
    if old and (old["deleted"] or old["data"] == v):
        return False
    if not old:
        await c.query(
            "INSERT INTO chat_read_sessions(owner_id,id,alias,data,resume) VALUES($1,$2,$3,$4,'0')",
            [owner, sid, alias, v],
        )
        return True
    previous = old["data"]
    changed = any(previous.get(k) != v.get(k) for k in ("lastRun", "messageCount", "updatedAt", "workspace"))
    if previous.get("workspace") != v.get("workspace"):
        raise ValueError("session rebound")
    await c.query(
        """UPDATE chat_read_sessions SET data=$3,version=version+CASE WHEN $4 THEN 1 ELSE 0 END,
        consumed=CASE WHEN $4 THEN 0 ELSE consumed END,resume=CASE WHEN $4 THEN '0' ELSE resume END,
        next_try=CASE WHEN $4 THEN now() ELSE next_try END WHERE owner_id=$1 AND id=$2""",
        [owner, sid, v, changed],
    )
    return True


async def remove(c, owner, sid, alias):
    await c.query(
        """INSERT INTO chat_read_sessions(owner_id,id,alias,data,deleted) VALUES($1,$2,$3,'{}',true)
        ON CONFLICT(owner_id,id) DO UPDATE SET data='{}',deleted=true,resume=NULL,version=chat_read_sessions.version+1""",
        [owner, sid, alias],
    )
    await c.query("DELETE FROM chat_read_messages WHERE owner_id=$1 AND session_id=$2", [owner, sid])
    await c.query("DELETE FROM chat_read_cursors WHERE owner_id=$1 AND session_id=$2", [owner, sid])


async def read(c, owner, q):
    await scope(c, owner)
    a = q["action"]
    offset = q.get("offset", 0)
    owner_state = await c.one("SELECT catalog_at FROM chat_read_owners WHERE owner_id=$1", [owner])
    pending = not owner_state or not owner_state["catalog_at"]
    if a == "projects":
        rows = await c.query(
            """SELECT p.data || jsonb_build_object('sessionCount', (SELECT count(*) FROM chat_read_sessions s
                WHERE s.owner_id=p.owner_id AND NOT s.deleted AND s.data->>'archived'='false'
                AND s.data->>'projectId'=p.id::text)) AS data FROM chat_read_projects p
                WHERE p.owner_id=$1 ORDER BY list_order,id LIMIT 31 OFFSET $2""",
            [owner, offset],
        )
        return dict(ok=True, projects=[r["data"] for r in rows[:30]], hasMore=len(rows) > 30, syncPending=pending)
    if a == "list":
        rows = await c.query(
            """SELECT data FROM chat_read_sessions WHERE owner_id=$1 AND NOT deleted AND (data->>'archived')::boolean=$2
          ORDER BY (data->>'pinned')::boolean DESC,(data->>'updatedAt')::double precision DESC,id LIMIT 31 OFFSET $3""",
            [owner, q.get("archived", False), offset],
        )
        active = await c.query(
            """SELECT data->'lastRun' AS run FROM chat_read_sessions WHERE owner_id=$1 AND NOT deleted
          AND data->'lastRun'->>'state' NOT IN ('completed','failed','interrupted') ORDER BY id""",
            [owner],
        )
        runs = [r["run"] for r in active]
        return dict(
            ok=True,
            sessions=[r["data"] for r in rows[:30]],
            hasMore=len(rows) > 30,
            activeRuns=runs,
            activeRun=next(iter(runs), None),
            syncPending=pending,
        )
    try:
        sid = identity(q["sessionId"])
    except ValueError:
        fail(404, "CHAT_NOT_FOUND", "会话不存在")
    # Lock across metadata and page lookup so delete/generation changes cannot split the snapshot.
    s = await c.one(
        "SELECT * FROM chat_read_sessions WHERE owner_id=$1 AND (id=$2 OR alias=$2) AND NOT deleted FOR SHARE",
        [owner, sid],
    )
    if not s:
        fail(404, "CHAT_NOT_FOUND", "会话不存在")
    pos = -1
    if str(offset) != "0":
        try:
            if not str(offset).startswith("pg_"):
                raise ValueError()
            anchor = text(base64.b64decode(offset[3:], altchars=b"-_", validate=True).decode(), 256)
        except (ValueError, UnicodeError):
            fail(400, "INVALID_PAGINATION", "历史分页位置无效")
        mark = await c.one(
            "SELECT position FROM chat_read_messages WHERE owner_id=$1 AND session_id=$2 AND version=$3 AND item_id=$4",
            [owner, s["id"], s["serving"], anchor],
        )
        if not mark:
            fail(409, "CHAT_HISTORY_CHANGED", "历史记录已更新，请刷新后继续")
        pos = mark["position"]
    rows = await c.query(
        "SELECT item_id,role,body,turn_id FROM chat_read_messages WHERE owner_id=$1 AND session_id=$2 AND version=$3 AND position>$4 ORDER BY position LIMIT 11",
        [owner, s["id"], s["serving"], pos],
    )
    more = len(rows) > 10
    items = rows[:10]
    return dict(
        ok=True,
        sessionId=str(s["id"]),
        aliasSessionId=str(s["alias"] or s["id"]),
        lastRun=s["data"].get("lastRun"),
        messages=[
            dict(id=m["item_id"], text=m["body"], role=m["role"], turnId=m["turn_id"]) for m in reversed(items)
        ],
        hasMore=more,
        nextOffset="pg_" + base64.urlsafe_b64encode(items[-1]["item_id"].encode()).decode() if more else 0,
        syncPending=s["resume"] is not None,
    )
