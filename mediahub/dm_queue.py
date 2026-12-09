"""Opt-in, metadata-only DM notices from the local upstream database."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from urllib.error import HTTPError

from .metrics import PLATFORMS
from .notifications import deliver
from .diagnostics import describe, display, service_host


class DMQueue:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dm_delivery (
                    route_id TEXT NOT NULL, event_id TEXT NOT NULL, target TEXT NOT NULL,
                    platform TEXT NOT NULL, account TEXT NOT NULL, event_time INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    due_at INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(route_id,event_id)
                );
                CREATE INDEX IF NOT EXISTS dm_due ON dm_delivery(status,due_at);
                CREATE TABLE IF NOT EXISTS dm_cursor (
                    route_id TEXT PRIMARY KEY, last_id INTEGER NOT NULL
                );
            """)
            # An interrupted send might have reached Feishu: do not repeat blindly.
            db.execute("UPDATE dm_delivery SET status='uncertain', reason='InterruptedSend' WHERE status='sending'")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def list(self, limit=100):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT target,platform,account,event_time,status,attempts,reason FROM dm_delivery "
                "ORDER BY event_time DESC,rowid DESC LIMIT ?", (min(200,max(1,int(limit))),))]

    def scan(self, source: Path, notifications):
        routes = notifications.routes()
        if not routes or not source.is_file():
            return 0
        added = 0
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as src:
            src.row_factory = sqlite3.Row
            if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dmmessage'").fetchone():
                return 0
            with closing(self.connect()) as db, db:
                for name, route in routes.items():
                    route_id = route["route_id"]
                    cursor = db.execute("SELECT last_id FROM dm_cursor WHERE route_id=?", (route_id,)).fetchone()
                    # Start at zero to include messages synced after explicit activation,
                    # but only if their platform timestamp is newer than activation.
                    last_id = cursor["last_id"] if cursor else 0
                    rows = src.execute(
                        "SELECT id,platform,account_id,conv_id,msg_id,create_time,direction FROM dmmessage "
                        "WHERE id>? ORDER BY id LIMIT 2000", (last_id,)).fetchall()
                    for r in rows:
                        last_id = r["id"]
                        if (r["direction"] != "in" or r["platform"] not in PLATFORMS
                            or not r["msg_id"] or not r["conv_id"] or r["account_id"] is None
                            or not isinstance(r["create_time"], int)
                            or not route["enabled_at"] < r["create_time"] <= int(time.time())+300
                            or (route["platform"] and route["platform"] != r["platform"])
                            or (route["account"] and route["account"] != str(r["account_id"]))):
                            continue
                        event_id = hashlib.sha256(json.dumps(
                            [r["platform"],r["account_id"],r["conv_id"],r["msg_id"]],
                            ensure_ascii=False).encode()).hexdigest()
                        added += db.execute(
                            "INSERT OR IGNORE INTO dm_delivery "
                            "(route_id,event_id,target,platform,account,event_time) VALUES (?,?,?,?,?,?)",
                            (route_id,event_id,name,r["platform"],str(r["account_id"]),r["create_time"])
                        ).rowcount
                    db.execute("INSERT INTO dm_cursor VALUES (?,?) ON CONFLICT(route_id) "
                               "DO UPDATE SET last_id=excluded.last_id", (route_id,last_id))
        return added

    def drain(self, notifications, limit=10):
        now = int(time.time())
        routes = notifications.routes()
        ids = [r["route_id"] for r in routes.values()]
        with closing(self.connect()) as db, db:
            if notifications.secure_storage:
                if ids:
                    marks = ",".join("?" for _ in ids)
                    db.execute(f"UPDATE dm_delivery SET status='cancelled',reason='RouteDisabled' "
                               f"WHERE status='pending' AND route_id NOT IN ({marks})", ids)
                else:
                    db.execute("UPDATE dm_delivery SET status='cancelled',reason='RouteDisabled' WHERE status='pending'")
            if not ids:
                return 0
            marks = ",".join("?" for _ in ids)
            rows = db.execute(f"SELECT * FROM dm_delivery WHERE status='pending' AND due_at<=? "
                              f"AND route_id IN ({marks}) ORDER BY event_time LIMIT ?", (now,*ids,limit)).fetchall()
        count = 0
        for r in rows:
            key = (r["route_id"],r["event_id"])
            target = notifications.route_target(r["target"],r["route_id"])
            if target is None:
                # No auto-delivery to a deleted/changed destination.
                # If the native vault is unavailable, preserve queued items until it returns.
                if not notifications.secure_storage:
                    continue
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE dm_delivery SET status='cancelled',reason='RouteDisabled' "
                               "WHERE route_id=? AND event_id=? AND status='pending'",key)
                continue
            with closing(self.connect()) as db, db:
                claimed = db.execute("UPDATE dm_delivery SET status='sending',attempts=attempts+1 "
                                     "WHERE route_id=? AND event_id=? AND status='pending'",key).rowcount
            if not claimed:
                continue
            stamp = datetime.fromtimestamp(r["event_time"],timezone.utc).isoformat(timespec="seconds")
            message = ("MediaHub 新私信提醒\n平台："+r["platform"]+"\n账号 ID："+r["account"]
                       +"\n时间（UTC）："+stamp+"\n请前往账号后台查看。")
            attempts = r["attempts"]+1
            status, reason, due = "sent","",0
            try:
                deliver(target,message)
                count += 1
            except HTTPError as exc:
                reason = display(describe(exc, "飞书", "发送私信提醒", host=service_host(target["url"]), platform=r["platform"], account=r["account"]))
                if exc.code == 429 and attempts < 4:
                    status,due = "pending",int(time.time())+min(3600,60*2**(attempts-1))
                else:
                    status = "uncertain" if exc.code>=500 else "failed"
            except Exception as exc:
                status,reason = "uncertain",display(describe(exc, "飞书", "发送私信提醒", host=service_host(target["url"]), platform=r["platform"], account=r["account"]))
            with closing(self.connect()) as db, db:
                db.execute("UPDATE dm_delivery SET status=?,reason=?,due_at=? WHERE route_id=? AND event_id=?",
                           (status,reason,due,*key))
        return count
