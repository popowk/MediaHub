"""Queue bounded, account-scoped reads for missing report evidence."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import threading
import time

from . import catalog
from .comment_inbox import PLATFORMS as COMMENT_PLATFORMS, WORK_SQL, _comment_rows, automatic_retry_filter
from .metrics import PLATFORMS, publication_state


COOLDOWN = 900
BUSY_RETRY = 15
_lock = threading.Lock()


def _key(row):
    platform = row.get("platform")
    value = str(row.get("account_id", ""))
    if (platform in PLATFORMS and value.isascii() and value.isdecimal()
            and len(value) <= 19 and value[0] != "0" and int(value) < 2**63):
        return platform, int(value)
    return None


def _plan(report, now):
    start = datetime.fromisoformat(report["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(report["end"].replace("Z", "+00:00"))
    if start.utcoffset() is None or end.utcoffset() is None or start >= end or start.timestamp() > now:
        return {}
    # A current snapshot cannot fill a closed interval or a missing baseline.
    # The UI's moving period ends at the next whole minute.
    current = now <= end.timestamp()
    accounts = {key: row for row in report.get("accounts", [])
                if (key := _key(row)) is not None}
    followers = report.get("followers") or {}
    # Follower rows retain the server's exact selected directory, including
    # accounts with zero observations. An explicitly empty selection stays empty.
    scope = followers.get("accounts", report.get("accounts", []))
    plan = {}
    newest_reads = {}
    if current:
        for work in report.get("works", []):
            key = _key(work)
            if not key or key[0] != "xhs":
                continue
            obs = work.get("metrics", {}).get("reads", {})
            if type(obs.get("end")) is not int:
                continue
            try:
                stamp = datetime.fromisoformat(obs["end_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    newest_reads[key] = max(newest_reads.get(key, 0), stamp.timestamp())
            except (AttributeError, KeyError, ValueError, OverflowError):
                continue
    for selected in scope:
        key = _key(selected)
        if not key:
            continue
        platform, account = key
        if ((report.get("platform") and report["platform"] != platform)
                or (report.get("account") and str(report["account"]) != str(account))):
            continue
        row = accounts.get(key, {})
        count = row.get("work_count", 0)
        metrics = row.get("metrics", {})
        comments = metrics.get("comments", {}).get("end")
        # A KS report can receive new comments on older works even with
        # zero new posts. Inspect local gaps before scheduling any CP read.
        if (bool(row) if platform=="kuaishou" else
                platform in COMMENT_PLATFORMS and (not count or comments is None or comments > 0)):
            plan[("comments", platform, account)] = (start.timestamp(), end.timestamp())
        # Reads and plays have separate meanings on XHS. Lack of an optional
        # play field must not refetch a complete set of native read endpoints.
        traffic = metrics.get("reads" if platform == "xhs" else "plays", {})
        # A baseline without a newer observation can still yield a current
        # delta. Partially observed interaction fields also justify a refresh.
        # Wholly unknown optional fields alone do not establish a source.
        partial = any(0 < metrics.get(name, {}).get("end_covered", 0) < count
                      for name in ("likes", "comments", "shares", "favorites"))
        stale = traffic.get("status_counts", {}).get("no_new_observation", 0) > 0
        if current and key in newest_reads and now-newest_reads[key] >= 7200:
            # All XHS counts can be present even after several failed list matches.
            # Do not request another full read within the same hourly cycle.
            plan[("works", platform, account)] = (end.timestamp(), 3600)
        elif current and (not count or traffic.get("end_covered", 0) < count or partial or stale):
            plan[("works", platform, account)] = end.timestamp()
    return plan


def _direct_hold(db, account, now, window):
    if window <= 0:
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='riskevent'").fetchone():
        return False
    # Match the automatic comment selector's shared direct-exit risk window.
    columns = {c[1] for c in db.execute("PRAGMA table_info(douyinaccount)")}
    events = {c[1] for c in db.execute("PRAGMA table_info(riskevent)")}
    if not {"proxy", "exit_ip"} <= columns or not {"network_key", "outcome", "occurred_at"} <= events:
        return False
    return bool(db.execute("""SELECT 1 FROM douyinaccount a WHERE a.id=?
        AND trim(coalesce(a.proxy,''))='' AND trim(coalesce(a.exit_ip,''))=''
        AND EXISTS (SELECT 1 FROM riskevent WHERE network_key='direct' AND outcome='risk'
                    AND occurred_at>=datetime(?,'unixepoch') AND occurred_at<datetime(?,'unixepoch'))""",
        (account, now-window, now+1)).fetchone())


def _comment_job(wb, platform, account, end, now):
    start,end = end if isinstance(end,tuple) else (0,end)
    inbox = wb.comment_inbox
    window = wb.account_sync.risk_policy()[1] if platform == "douyin" else 0
    with closing(sqlite3.connect(Path(wb.source).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
        if _direct_hold(db, account, now, window):
            return "deferred"
        db.execute("ATTACH DATABASE ? AS mh", (inbox.path.resolve().as_uri()+"?mode=ro",))
        # The creator manager may have put a previously public item on
        # hold while the local upstream library still has its old timestamp.
        holds=set()
        store=getattr(wb,"store",None)
        if platform=="kuaishou" and store is not None:
            with closing(store.connect()) as metrics:
                holds={r[0] for r in metrics.execute("""SELECT item_id FROM work_publication
                    WHERE platform='kuaishou' AND account_id=? AND state IN ('creator_scheduled','creator_cancelled')""",
                    (str(account),))}
        db.create_function("creator_hold",1,lambda item: str(item) in holds)
        fields={r[1] for r in db.execute("PRAGMA table_info(accountwork)")}
        status="w.status" if "status" in fields else "NULL"
        fetched="w.fetched_at" if "fetched_at" in fields else "NULL"
        db.create_function("publication_state",3,lambda stamp,state,at: publication_state(stamp,state,at,now=now))
        # Positive work totals only indicate candidates. Use distinct, owned
        # local comment IDs (including verified notifications), and leave an already completed scan at the same
        # native count alone even if comments were removed on the platform.
        retry_filter,retry_params=automatic_retry_filter(db,now)
        target = db.execute("""SELECT w.work_id FROM (""" + WORK_SQL + """
            AND a.status='active' AND w.account_id=? AND w.comment_count>0
            AND w.create_time>0 AND (w.create_time>=? OR w.platform='kuaishou') AND w.create_time<?
            AND NOT creator_hold(w.item_id)
            AND publication_state(w.create_time,""" + status + "," + fetched + """)='published') w
            LEFT JOIN mh.comment_inbox_scan s ON s.platform=w.platform AND s.account_id=w.account_id
                AND s.item_id=w.item_id
            WHERE coalesce(s.due,0)<=? AND (s.state IS NULL OR s.state<>'collected'
                OR s.seen_count IS NULL OR s.seen_count<>w.comment_count)
            AND NOT EXISTS (SELECT 1 FROM mh.comment_account_pause p
                WHERE p.platform=w.platform AND p.account_id=w.account_id AND p.due>?)
            """ + retry_filter + """
            AND (SELECT count(DISTINCT c.comment_id) FROM (""" + _comment_rows(db,summary=True) + """) c
                WHERE c.platform=w.platform AND c.aweme_id=w.item_id AND (c.owner IS NULL OR c.owner=w.account_id)
                AND c.comment_id<>'' AND c.create_time>0) < w.comment_count
            ORDER BY w.create_time DESC,w.work_id DESC LIMIT 1""",
            (platform, platform, account, start, end, now, now, *retry_params)).fetchone()
    if not target:
        return "no_due_comments"
    # Let the inbox handle new signals during a background sweep pause.
    with closing(inbox.connect()) as db:
        if db.execute("SELECT 1 FROM comment_sweep_pause WHERE platform=? AND account_id=? AND due>?",
                      (platform,account,now)).fetchone():
            return "deferred"
    # Share the same durable per-account pause as the automatic inbox worker.
    due = now + 300
    with closing(inbox.connect()) as db, db:
        admitted = db.execute("""INSERT INTO comment_account_pause VALUES(?,?,?)
            ON CONFLICT(platform,account_id) DO UPDATE SET due=excluded.due
            WHERE comment_account_pause.due<=?""", (platform, account, due, now)).rowcount
    if not admitted:
        return "deferred"
    state = inbox.sync(wb, target[0], origin="report").get("state")
    if state in ("busy", "unavailable"):
        with closing(inbox.connect()) as db, db:
            db.execute("DELETE FROM comment_account_pause WHERE platform=? AND account_id=? AND due=?",
                       (platform, account, due))
    return state if state in ("collected", "partial", "deferred", "busy", "unavailable") else "failed"


def _run_job(wb, task, end):
    kind, platform, account = task
    now = time.time()
    accounts = catalog.rows(wb.source, """SELECT id,platform,status FROM douyinaccount
        WHERE id=? AND platform=? AND status='active'""", (account, platform))
    if len(accounts) != 1 or not wb.upstream_status.status(max_age=2)["ready"]:
        return "unavailable"
    sync = wb.account_sync
    if sync.cooldowns(now).get(account, {}).get("platform") == platform:
        return "deferred"
    if kind == "comments":
        return _comment_job(wb, platform, account, end, now)
    with closing(sync.connect()) as db:
        if db.execute("""SELECT 1 FROM account_sync_run
            WHERE platform=? AND account_id=? AND started>=? AND status<>'skipped' LIMIT 1""",
                      (platform, account, now-(end[1] if isinstance(end, tuple) else COOLDOWN))).fetchone():
            return "already_requested"
    result = sync.submit(wb, account, "report", _accounts=accounts)
    if result.get("accepted") is True:
        return "submitted"
    return "busy" if result.get("status") == "busy" else "deferred"


def _drain(wb, state):
    while True:
        with _lock:
            if wb.stop_event.is_set() or not state["pending"]:
                state["pending"].clear()
                state["active"] = None
                state["running"] = False
                return
            task = next(iter(state["pending"]))
            end = state["pending"].pop(task)
            state["active"] = task
        try:
            deadline = time.monotonic() + COOLDOWN
            while not wb.stop_event.is_set():
                outcome = _run_job(wb, task, end)
                if outcome != "busy" or time.monotonic() >= deadline:
                    break
                wb.stop_event.wait(BUSY_RETRY)
            else:
                outcome = "unavailable"
        except Exception as exc:
            outcome = "failed"
            wb.logger.warning("报告补采失败 %s %s", task[0], type(exc).__name__)
        with _lock:
            state["recent"][task] = (time.monotonic() + COOLDOWN, outcome, end)
            state["active"] = None


def request_missing(wb, report):
    """Return queue admission immediately. Only the background worker touches I/O."""
    if wb.stop_event.is_set():
        return {"state": "unavailable", "queued": 0, "outcomes": {}}
    plan = _plan(report, time.time())
    if not plan:
        return {"state": "not_needed", "queued": 0, "outcomes": {}}
    now = time.monotonic()
    with _lock:
        state = getattr(wb, "_report_collection", None)
        if state is None:
            state = wb._report_collection = {"running": False, "active": None, "pending": {}, "recent": {}}
        recent = state["recent"] = {key: row for key, row in state["recent"].items() if row[0] > now}
        # A completed local lookup for last week says nothing about this
        # week. Preserve account-wide pacing for actual network attempts.
        recent = {key: row for key,row in recent.items()
                  if row[1]!="no_due_comments" or plan.get(key)==row[2]}
        fresh = {key: end for key, end in plan.items()
                 if key not in recent and key not in state["pending"] and key != state["active"]}
        state["pending"].update(fresh)
        outcomes = dict(Counter(recent[key][1] for key in plan if key in recent))
        if fresh and not state["running"]:
            state["running"] = True
            try:
                threading.Thread(target=_drain, args=(wb, state), daemon=True, name="report-collection").start()
            except RuntimeError:
                state["running"] = False
                state["pending"].clear()
                return {"state": "unavailable", "queued": 0, "outcomes": outcomes}
        active = any(key == state["active"] or key in state["pending"] for key in plan)
        status = "queued" if fresh else "in_progress" if active else "cooldown"
        return {"state": status, "queued": len(fresh), "outcomes": outcomes}
