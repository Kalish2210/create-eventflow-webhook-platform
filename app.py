"""EventFlow: durable webhook inbox with a local meeting activity feed."""
import asyncio
import hmac
import json
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("uvicorn.error")


@contextmanager
def db():
    url = os.getenv("DATABASE_URL")
    if url:
        import psycopg
        from psycopg.rows import dict_row
        conn = psycopg.connect(url, row_factory=dict_row)
    else:
        conn = sqlite3.connect(os.getenv("DB_FILE", "events.db"), timeout=10)
        conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield lambda sql, args=(): conn.execute(sql.replace("?", "%s") if url else sql, args)
    finally:
        conn.close()


def init():
    with db() as q:
        q("""CREATE TABLE IF NOT EXISTS inbox(
             id TEXT PRIMARY KEY, kind TEXT, room TEXT, mode TEXT,
             state TEXT, attempts INTEGER, due DOUBLE PRECISION, created DOUBLE PRECISION,
             duplicates INTEGER DEFAULT 0, error TEXT DEFAULT '')""")
        q("CREATE TABLE IF NOT EXISTS feed(id TEXT PRIMARY KEY, activity TEXT)")
        q("CREATE INDEX IF NOT EXISTS ready ON inbox(state,due)")


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    kind: Literal["meeting.started", "meeting.ended", "message.created"]
    room: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    mode: Literal["normal", "timeout_once", "outage"] = "normal"


def receive(event):
    now = time.time()
    with db() as q:
        new = q("""INSERT INTO inbox(id,kind,room,mode,state,attempts,due,created)
                   VALUES(?,?,?,?,'queued',0,?,?) ON CONFLICT(id) DO NOTHING""",
                (event.id, event.kind, event.room, event.mode, now, now)).rowcount
        if not new:
            count = q("""UPDATE inbox SET duplicates=duplicates+1
                         WHERE id=? AND kind=? AND room=? AND mode=?""",
                      (event.id, event.kind, event.room, event.mode)).rowcount
            if not count:
                raise HTTPException(409, "ID already assigned to different content")
    return {"id": event.id, "duplicate": not bool(new)}


def step(now=None):
    """Atomically claim a job. An expired lease lets another worker recover it."""
    now = time.time() if now is None else now
    with db() as q:
        job = q("""UPDATE inbox SET state='running', attempts=attempts+1, due=?
                   WHERE id=(SELECT id FROM inbox WHERE state IN ('queued','retry','running')
                   AND due<=? ORDER BY due,id LIMIT 1)
                   AND due<=? AND state IN ('queued','retry','running') RETURNING *""",
                (now+30, now, now)).fetchone()
    if not job:
        return False
    n = job["attempts"]
    failed = job["mode"] == "outage" or (job["mode"] == "timeout_once" and n == 1)
    state = ("dead" if n >= 3 else "retry") if failed else "done"
    error = "simulated_timeout" if failed else ""
    with db() as q:
        # Fence stale workers and commit the local effect with the final state.
        changed = q("""UPDATE inbox SET state=?,error=?,due=?
                    WHERE id=? AND state='running' AND attempts=?""",
                    (state, error, now+2**min(n,3), job["id"], n)).rowcount
        if changed and not failed:
            q("INSERT INTO feed VALUES(?,?) ON CONFLICT(id) DO NOTHING",
              (job["id"], job["room"]+" / "+job["kind"]))
    log.info("event=%s attempt=%s state=%s", job["id"], n, state)
    return True


async def worker():
    while True:
        try:
            if await asyncio.to_thread(step):
                continue
        except Exception:
            log.exception("Worker iteration failed")
        await asyncio.sleep(.4)


@asynccontextmanager
async def lifespan(app):
    init()
    tasks = [asyncio.create_task(worker()) for _ in range(2)]
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def authorize(x_api_key: str = Header(default="")):
    key = os.getenv("EVENTFLOW_KEY")
    if not key or not hmac.compare_digest(key.encode(), x_api_key.encode()):
        raise HTTPException(401, "Check your API key")


app = FastAPI(title="EventFlow", lifespan=lifespan)
protected = [Depends(authorize)]


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.post("/webhooks", dependencies=protected, status_code=202)
def webhook(event: Event):
    return receive(event)


@app.get("/events", dependencies=protected)
def events():
    with db() as q:
        rows = q("""SELECT inbox.*,activity FROM inbox LEFT JOIN feed USING(id)
                    ORDER BY created DESC LIMIT 50""").fetchall()
        totals = q("""SELECT count(*) AS total,coalesce(sum(duplicates),0) AS duplicates,
                   count(CASE WHEN state='done' THEN 1 END) AS done,
                   count(CASE WHEN state='dead' THEN 1 END) AS dead FROM inbox""").fetchone()
    return {"metrics": dict(totals), "events": list(map(dict, rows))}


@app.post("/events/{eid}/diagnose", dependencies=protected)
def diagnose(eid: str):
    with db() as q:
        row = q("SELECT state,error,attempts FROM inbox WHERE id=?", (eid,)).fetchone()
    if not row:
        raise HTTPException(404)
    if row["state"] not in ("retry", "dead"):
        raise HTTPException(409, "Select a failed or retrying event")
    facts = dict(row)
    result = {"evidence": facts, "source": "local rules",
              "advice": "Check the simulated outage. Submit a normal event with a new ID to verify recovery."}
    if os.getenv("LLM_URL") and os.getenv("LLM_MODEL"):
        headers = {}
        if os.getenv("LLM_KEY"):
            headers["Authorization"] = "Bearer " + os.environ["LLM_KEY"]
        try:
            response = httpx.post(os.environ["LLM_URL"], headers=headers, timeout=8,
                json={"model": os.environ["LLM_MODEL"], "messages": [
                    {"role":"system","content":"Explain this simulated webhook failure and one safe manual check. Two sentences. No commands."},
                    {"role":"user","content":json.dumps(facts)}]})
            response.raise_for_status()
            advice = response.json()["choices"][0]["message"]["content"]
            if isinstance(advice, str) and advice.strip():
                result.update(source="model suggestion", advice=advice[:600])
        except (httpx.HTTPError, ImportError, KeyError, ValueError, IndexError, TypeError):
            log.warning("Model unavailable, using local guidance")
    return result
