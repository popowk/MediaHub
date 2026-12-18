"""Read-only, opt-in local snapshots of Douyin's visible interaction panel.

These labels need not contain a platform ID or precise timestamp. Never turn
them into pending events, synthesize dates, send Webhooks or mark anything read.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

SCRIPT = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
STATES = {"rows", "empty", "unverified", "closed", "unavailable", "incomplete"}
ACTIONS = {"赞了你的作品": "likes", "关注了你": "connections", "在发布作品时提到了你": "mentions"}
MAX_AGE = 86400


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS interaction_douyin_panel(
        account_id INTEGER PRIMARY KEY, state TEXT NOT NULL, observed INTEGER NOT NULL,
        snapshot_at INTEGER NOT NULL DEFAULT 0, items TEXT NOT NULL DEFAULT '[]')""")


def page_ok(url):
    try:
        u = urlsplit(url)
        return u.scheme == "https" and u.netloc == "www.douyin.com"
    except (TypeError, ValueError):
        return False


def sanitize(rows):
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:30]:
        if not isinstance(row, dict):
            continue
        a = row.get("action")
        if not isinstance(a, str) or a not in ACTIONS or row.get("category") != ACTIONS[a]:
            continue
        item = {"action": a, "category": ACTIONS[a]}
        for name, limit in (("actor", 80), ("body", 360), ("time_label", 32)):
            s = row.get(name)
            if not isinstance(s, str) or len(s)>limit or any(ord(c)<32 for c in s):
                break
            item[name] = s.strip()
        else:
            if item["actor"] and item["time_label"]:
                out.append(item)
    return out


def store(path, account, state, rows):
    if type(account) is not int or account<=0 or state not in STATES:
        return
    rows = sanitize(rows) if state == "rows" else []
    if state == "rows" and not rows:
        state = "unverified"
    now = int(time.time())
    confirmed = state in ("rows", "empty")
    content = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.4)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()!=(1,):
            return
        old=db.execute("SELECT state,observed,items FROM interaction_douyin_panel WHERE account_id=?",(account,)).fetchone()
        if old and old[0]==state and now-old[1]<70 and (not confirmed or old[2]==content):
            return
        db.execute("""INSERT INTO interaction_douyin_panel VALUES(?,?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET state=excluded.state,observed=excluded.observed,
              snapshot_at=CASE WHEN ?>0 THEN excluded.snapshot_at ELSE snapshot_at END,
              items=CASE WHEN ?>0 THEN excluded.items ELSE items END""",
            (account,state,now,now if confirmed else 0,content,confirmed,confirmed))


def previews(db, accounts, category, enabled):
    if not enabled:
        return []
    # Only current, active and explicitly selected accounts supplied by caller.
    out=[]
    now=int(time.time())
    for account,name in accounts.items():
        rec=db.execute("SELECT state,observed,snapshot_at,items FROM interaction_douyin_panel WHERE account_id=? AND observed>=?",
                       (account,now-MAX_AGE)).fetchone()
        if not rec:
            continue
        state,observed,stamp,content=rec
        try:
            rows=sanitize(json.loads(content)) if now-MAX_AGE<=stamp<=now+5 and len(content)<=100000 else []
        except (TypeError,ValueError,RecursionError):
            rows=[]
        out.append({"account_id":account,"account_name":name,"state":state if state in STATES else "unverified",
                    "observed":observed,"snapshot_at":stamp if now-MAX_AGE<=stamp<=now+5 else 0,
                    "rows":[row for row in rows if not category or row["category"]==category]})
    return out


async def observe(context,path,account,active,wake):
    from .interaction_probe import capture_enabled
    cursor=0
    while active():
        wake.clear()
        try:
            if capture_enabled(path):
                pages=[p for p in reversed(list(context.pages)) if not p.is_closed() and page_ok(p.url)]
                if pages:
                    # Bounded across busy accounts without starving later tabs.
                    batch=[pages[(cursor+i)%len(pages)] for i in range(min(4,len(pages)))]
                    cursor=(cursor+len(batch))%len(pages)
                    best=("closed",[])
                    rank={"closed":0,"unavailable":1,"incomplete":2,"unverified":3,"empty":4,"rows":5}
                    for page in batch:
                        start=page.url
                        try:
                            seen=await asyncio.wait_for(page.evaluate(SCRIPT),2)
                        except Exception:
                            seen={"state":"unavailable"}
                        if not active():return
                        if page.is_closed() or page.url!=start or not page_ok(page.url) or not isinstance(seen,dict):
                            continue
                        state=seen.get("state")
                        if isinstance(state,str) and state in rank and rank[state]>rank[best[0]]:
                            best=(state,seen.get("rows",[]))
                    if active() and (best[0]!="closed" or len(batch)==len(pages)):
                        store(path,account,*best)
        except (OSError,ValueError,RuntimeError,sqlite3.Error,AttributeError):
            pass
        try:
            await asyncio.wait_for(wake.wait(),timeout=12)
            # Debounce a burst while letting the native UI paint received rows.
            await asyncio.sleep(.6)
        except asyncio.TimeoutError:
            pass
