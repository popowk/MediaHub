"""Local append-only observations; no platform credentials or message content."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Mapping

PLATFORMS = frozenset({"douyin", "shipinhao", "xhs", "kuaishou", "tiktok"})
METRICS = ("plays", "impressions", "reads", "likes", "comments", "shares", "favorites")
DDL = """
-- Keep old observations intact. A reservation may already have rows from
-- earlier versions, but none are eligible until a post-publication sync.
CREATE TABLE IF NOT EXISTS work_publication (
  platform TEXT NOT NULL, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
  state TEXT NOT NULL, published_at TEXT NOT NULL,
  PRIMARY KEY(platform, account_id, item_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS observation (
  platform TEXT NOT NULL,
  account_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  metric TEXT NOT NULL,
  value INTEGER CHECK(value >= 0 OR value IS NULL),
  source TEXT NOT NULL,
  PRIMARY KEY(platform, account_id, item_id, observed_at, metric)
);
CREATE INDEX IF NOT EXISTS observation_metric_boundary ON observation(platform,account_id,item_id,metric,observed_at);
"""


def instant(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def publication_state(created, status="", fetched=None, *, now=None):
    """Classify only explicit platform states and publication timestamps.

    Upstream stores naive UTC fetch dates. Crossing an appointment on the
    wall clock alone cannot turn a previously observed reservation into a post.
    """
    state=str(status or "").strip().lower().replace("-","_").replace(" ","_")
    if state in {"scheduled","pending_publish","scheduled_publish","预约中","已预约","定时发布",
                 "预约发布","预约待发布","已预约发布","待定时发布","已定时","定时待发布","等待定时发布",
                 "预约","定时","待发布","定时中","已定时发布","待预约发布","等待发布","预约发布中","未发布",
                 "pending","unpublished","schedule","reserved","scheduled_for_publish","publish_pending","timed_publish"}:
        return "scheduled"
    if state in {"已取消预约","预约已取消","取消预约","已取消定时发布","schedule_canceled","schedule_cancelled",
                 "已取消定时","定时已取消","取消定时","已取消","cancelled","canceled"}:
        return "cancelled"
    if state=="publication_unknown":
        return "unconfirmed"
    if state in {"unpublished_review","draft","reviewing","under_review","pending_review","rejected","failed","publishing",
                 "草稿","草稿箱","审核中","待审核","审核未通过","发布中","发布失败"}:
        return "unpublished"
    if type(created) is not int or not 0<created<10**10:
        return "undated"
    now=datetime.now(timezone.utc).timestamp() if now is None else now
    if created>now:
        return "scheduled"
    if fetched:
        try:
            stamp=datetime.fromisoformat(str(fetched).replace("Z","+00:00"))
            if not stamp.tzinfo:
                stamp=stamp.replace(tzinfo=timezone.utc)
            if created>stamp.timestamp():
                return "unconfirmed"
        except (ValueError,OverflowError,OSError):
            pass
    return "published"


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(DDL)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def creator_publications(self, account_id, changes):
        """Keep a manager's explicit hold even when an old source row remains."""
        account=str(account_id)
        with closing(self.connect()) as db, db:
            db.executemany("""INSERT OR REPLACE INTO work_publication VALUES('kuaishou',?,?,?,'')""",
                           ((account,item,"creator_"+state) for item,state in changes.items()
                            if state in ("scheduled","cancelled")))
            db.executemany("""DELETE FROM work_publication WHERE platform='kuaishou' AND account_id=?
                            AND item_id=? AND state IN ('creator_scheduled','creator_cancelled')""",
                           ((account,item) for item,state in changes.items() if state=="published"))

    @staticmethod
    def observation_rows(platform: str, account_id: str, item_id: str,
                         when: datetime, values: Mapping[str, int | None], source: str):
        if platform not in PLATFORMS or not all(
            isinstance(s, str) and s.strip() for s in (account_id, item_id, source)
        ):
            raise ValueError("invalid identity or source")
        if set(values) - set(METRICS) or not values:
            raise ValueError("unknown or empty metrics")
        rows = []
        stamp = instant(when)
        for name, value in values.items():
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("metric must be a nonnegative integer or null")
            rows.append((platform, account_id, item_id, stamp, name, value, source))
        return rows

    def observe(self, platform: str, account_id: str, item_id: str,
                when: datetime, values: Mapping[str, int | None], source: str) -> None:
        self.observe_batch([(platform,account_id,item_id,when,values,source)])

    def observe_batch(self, observations):
        # Bounded batches keep write transactions short and validate all
        # identities before acquiring the write lock. Duplicates remain immutable.
        rows=[]
        for args in observations:
            rows.extend(self.observation_rows(*args))
            if len(rows)>7000:
                raise ValueError("observation batch too large")
        if not rows:
            return
        # Group metrics by the existing primary-key prefix. Validate input
        # conflicts before the write lock, then reconcile bounded key batches.
        groups={}
        for row in rows:
            metrics=groups.setdefault(row[:4],{})
            name,value=row[4],row[5:]
            if name in metrics and metrics[name]!=value:
                raise ValueError("conflicting duplicate observation")
            metrics[name]=value
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            new=[]
            keys=list(groups)
            # Four parameters per observation identity, safely below SQLite's
            # traditional 999-variable limit. Drive indexed lookups from the
            # requested keys rather than scanning the historical table.
            for offset in range(0,len(keys),200):
                chunk=keys[offset:offset+200]
                values=",".join("(?,?,?,?)" for _ in chunk)
                existing={}
                for row in db.execute(f"""WITH requested(platform,account_id,item_id,observed_at) AS (VALUES {values})
                    SELECT o.platform,o.account_id,o.item_id,o.observed_at,o.metric,o.value,o.source
                    FROM requested r CROSS JOIN observation o
                    ON o.platform=r.platform AND o.account_id=r.account_id
                    AND o.item_id=r.item_id AND o.observed_at=r.observed_at""",
                    [part for key in chunk for part in key]):
                    existing.setdefault(tuple(row[:4]),{})[row[4]]=tuple(row[5:])
                for key in chunk:
                    known=existing.get(key,{})
                    for name,value in groups[key].items():
                        if name in known:
                            if known[name]!=value:
                                raise ValueError("conflicting duplicate observation")
                        else:
                            new.append((*key,name,*value))
            if new:
                db.executemany("INSERT INTO observation VALUES (?, ?, ?, ?, ?, ?, ?)",new)

    def interval(self, platform: str, account_id: str, item_id: str,
                 start: datetime, end: datetime) -> dict:
        a, b = instant(start), instant(end)
        if a >= b:
            raise ValueError("start must precede end")
        result = {}
        with closing(self.connect()) as db, db:
            # Keep all endpoint reads on a single SQLite snapshot while the
            # background collector may be committing new observations.
            db.execute("BEGIN")
            for metric in METRICS:
                endpoints = []
                for boundary in (a, b):
                    row = db.execute(
                        "SELECT observed_at, value, source FROM observation "
                        "WHERE platform=? AND account_id=? AND item_id=? AND metric=? "
                        "AND observed_at<=? ORDER BY observed_at DESC LIMIT 1",
                        (platform, account_id, item_id, metric, boundary),
                    ).fetchone()
                    endpoints.append(dict(row) if row else None)
                first, last = endpoints
                status, delta = "missing", None
                if first and last and first["value"] is not None and last["value"] is not None:
                    if first["observed_at"] == last["observed_at"]:
                        status = "no_new_observation"
                    elif first["source"] != last["source"]:
                        status = "source_changed"
                    else:
                        delta = last["value"] - first["value"]
                        status = "decreased" if delta < 0 else "observed"
                result[metric] = {"start": first, "end": last, "delta": delta, "status": status}
        return {"platform": platform, "account_id": account_id, "item_id": item_id,
                "requested_start": a, "requested_end": b, "metrics": result,
                "method": "latest observation at or before each boundary"}
