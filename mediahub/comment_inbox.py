"""Own-work comments: distinguish actual collected comments from count changes."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import threading
import time
from urllib.error import HTTPError

from . import catalog
from .diagnostics import task_detail, record

PLATFORMS=("douyin","xhs","shipinhao","kuaishou")
CHANNELS_ENTRIES=frozenset((
    "视频号评论按钮缺少明确作品标识","视频号管理页有作品候选，未确认目标入口",
    "视频号管理页未识别到作品选项或评论按钮","视频号评论管理页滚动后仍未找到可见入口（不等于无评论）",
    "视频号网页未找到可见评论按钮，未能确认评论（不等于无评论）",
))
WORK_RETRY_SECONDS=(3600,7200,14400,21600)
ENTRY_ACCOUNT_RETRY=(300,900,1800,3600)
READ_ACCOUNT_RETRY=ENTRY_ACCOUNT_RETRY[1:]
RETRY_MEMORY=2*86400
SWEEP_GAP=30*60
NOTICE_RECONCILE=15*60
WORK_SQL="""SELECT w.id AS work_id,w.platform,w.account_id,w.item_id,
    w.desc AS title,w.comment_count,w.create_time,
    COALESCE(NULLIF(a.alias,''),NULLIF(a.nickname,''),'未知账号') AS account_name
    FROM accountwork w JOIN douyinaccount a ON a.id=w.account_id AND a.platform=w.platform
    WHERE w.platform IN ('douyin','xhs','shipinhao','kuaishou')
    AND NOT EXISTS (SELECT 1 FROM accountwork other WHERE other.platform=w.platform
        AND other.item_id=w.item_id AND other.id<>w.id)
    AND (?='' OR w.platform=?)"""


def _retry_delays(db,key,reason,now,work_count,*,legacy_partial=False):
    """Called inside the transaction that saves this exact read's result."""
    platform,account,item=key
    periods=ENTRY_ACCOUNT_RETRY if reason=="unverified_entry" else READ_ACCOUNT_RETRY
    waits=[]
    for scope,identity,steps in (("work",item,WORK_RETRY_SECONDS),("account","",periods)):
        lookup=(platform,account,scope,identity)
        old=db.execute("""SELECT reason,level,attempted_at,last_item FROM comment_read_retry
            WHERE platform=? AND account_id=? AND scope=? AND identity=?""",lookup).fetchone()
        level=1
        if old and old[0]==reason and 0<=now-old[2]<=RETRY_MEMORY:
            # One bad work increases its own wait. Rotate across failing works
            # before extending the account pause, except for an explicit account restriction.
            advance=scope=="work" or old[3]!=item or reason in ("auth_required","platform_hold")
            level=min(len(steps),old[1]+int(advance))
        elif old is None and scope=="work" and legacy_partial:
            # Older stores already applied a two-hour wait to another empty reply.
            level=2
        db.execute("""INSERT OR REPLACE INTO comment_read_retry
            (platform,account_id,scope,identity,reason,level,attempted_at,last_item,work_count)
            VALUES(?,?,?,?,?,?,?,?,?)""",(*lookup,reason,level,now,item,work_count))
        waits.append(steps[level-1])
    return waits


def set_comment_handled(db,key,handled,stamp):
    """Share local processing state only for the exact verified comment key."""
    if handled:
        db.execute("INSERT OR REPLACE INTO comment_inbox_handled VALUES(?,?,?,?,?)",(*key,stamp))
    else:
        db.execute("DELETE FROM comment_inbox_handled WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",key)
    columns={r[1] for r in db.execute("PRAGMA table_info(interaction_event)")}
    if {"platform","account_id","note_id","comment_id","category","handled_at"}<=columns:
        db.execute("""UPDATE interaction_event SET handled_at=? WHERE platform=? AND account_id=?
            AND note_id=? AND comment_id=? AND category='mentions'""",
            (int(stamp) if handled else None,*key))


def _has_events(db):
    return bool(db.execute("SELECT 1 FROM mh.sqlite_master WHERE type='table' AND name='interaction_event'").fetchone())


COMMENT_EVENTS="""category='mentions' AND note_id<>'' AND body<>'' AND event_time>0
            AND ((platform='douyin' AND title='评论') OR (platform='xhs' AND comment_id<>''))"""


# Shared by notification delivery and the catch-up queue. An exact notice
# can be shown now, without immediately opening a whole work's comments.
NATIVE_COMMENT="""e.category='mentions' AND trim(e.comment_id) NOT IN ('','0')
    AND trim(e.body)<>'' AND trim(e.note_id)<>''
    AND (e.platform='xhs' OR (e.platform='douyin' AND e.title='评论'
        AND trim(e.actor)<>'' AND e.comment_id NOT GLOB '*[^0-9]*'
        AND trim(e.comment_id,'0')<>'' AND e.note_id NOT GLOB '*[^0-9]*'
        AND trim(e.note_id,'0')<>''))"""


def _comment_rows(db, *, summary=False):
    # Keep read-only platform events out of CreatorHub's reply/notification tables.
    # A persisted comment supersedes a notice with the exact same owned identity.
    fields="" if summary else ",text,user_nickname,reply_to,id"
    # Channels sometimes provides a real owned comment and no usable time.
    # Show it as history only. Never manufacture a timestamp for notifications,
    # weekly reports or the pending badge. Other platforms keep their filters.
    undated="" if summary else """OR (platform='shipinhao' AND coalesce(create_time,0)=0
        AND trim(comment_id)<>'' AND length(trim(coalesce(text,''),char(9,10,13,32,12288)))>0)"""
    sql=f"""SELECT platform,aweme_id,comment_id,create_time,NULL AS owner,
        NULL AS event_id,NULL AS handled_at{fields} FROM commentrecord
        WHERE watch_id=0 AND comment_id<>'' AND (create_time>0 {undated})"""
    if _has_events(db):
        fields="" if summary else ",body,actor,NULL,rowid"
        sql+=f""" UNION ALL SELECT platform,note_id,comment_id,event_time,account_id,
            event_id,handled_at{fields} FROM mh.interaction_event e
            WHERE {COMMENT_EVENTS}
            AND NOT EXISTS (SELECT 1 FROM commentrecord r WHERE r.platform=e.platform
                AND r.aweme_id=e.note_id AND r.comment_id=e.comment_id AND r.watch_id=0
                AND r.comment_id<>'' AND r.create_time>0)"""
    return sql


def automatic_retry_filter(db,now):
    """An old, unchanged empty reply must not keep restarting account recovery.

    Both automatic queues alias the verified work and scan as w and s. A
    rising counter or a new comment notice for the same work releases
    this filter only. Existing work, account and upstream deadlines remain
    in force. A lower total is not evidence of a new reply.
    """
    notice=""
    if _has_events(db):
        notice=""" AND NOT EXISTS (
            SELECT 1 FROM mh.interaction_event e
            WHERE e.platform=w.platform AND e.account_id=w.account_id AND e.note_id=w.item_id
              AND e.category='mentions' AND e.title='评论' AND trim(e.body)<>''
              AND e.event_time>max(blocked.attempted_at,?) AND e.event_time<=?
              AND NOT EXISTS (SELECT 1 FROM mh.comment_deleted z WHERE z.platform=e.platform
                  AND z.account_id=e.account_id AND z.item_id=e.note_id AND z.comment_id=e.comment_id
                  AND z.origin='platform'))"""
    sql=""" AND NOT EXISTS (
        SELECT 1 FROM mh.comment_read_retry blocked
        WHERE w.platform='douyin' AND w.create_time>0 AND w.create_time<?
          AND s.state='partial' AND blocked.platform=w.platform
          AND blocked.account_id=w.account_id AND blocked.scope='work' AND blocked.identity=w.item_id
          AND blocked.reason='empty_reply' AND blocked.level>=1
          AND blocked.work_count>=w.comment_count"""+notice+")"
    return sql,(now-7*86400,now-86400,now) if notice else (now-7*86400,)


def _covered_history(db,now):
    """Exclude only old Douyin works whose local records plus exact notices suffice.

    Keep unsolicited reads away from historical reply threads. A recent
    ambiguous notification or a count the known IDs cannot explain still
    gets the normal, guarded catch-up path.
    """
    if not _has_events(db) or not {"platform","watch_id","aweme_id","comment_id","text","create_time"}<={
            r[1] for r in db.execute("PRAGMA main.table_info(commentrecord)")}:
        return "",()
    sql=""" AND NOT (w.platform='douyin' AND w.create_time>0 AND w.create_time<?
        AND (s.state='collected' OR (s.state='partial' AND coalesce(f.reason,'')='empty_reply'))
        AND coalesce(s.seen_count,0)>0 AND w.comment_count>=s.seen_count
        AND NOT EXISTS (SELECT 1 FROM mh.interaction_event e WHERE e.platform=w.platform
            AND e.account_id=w.account_id AND e.note_id=w.item_id AND e.category='mentions'
            AND e.title='评论' AND e.event_time BETWEEN ? AND ? AND NOT ("""+NATIVE_COMMENT+"""))
        AND EXISTS (SELECT count(DISTINCT e.comment_id) FROM mh.interaction_event e
            WHERE e.platform=w.platform AND e.account_id=w.account_id AND e.note_id=w.item_id
              AND e.event_time BETWEEN ? AND ? AND """+NATIVE_COMMENT+"""
              AND NOT EXISTS (SELECT 1 FROM mh.comment_deleted z WHERE z.platform=e.platform
                  AND z.account_id=e.account_id AND z.item_id=e.note_id AND z.comment_id=e.comment_id)
              AND NOT EXISTS (SELECT 1 FROM main.commentrecord c WHERE c.platform=e.platform
                  AND c.aweme_id=e.note_id AND c.watch_id=0 AND c.comment_id=e.comment_id)
            HAVING count(DISTINCT e.comment_id)>0
               AND count(DISTINCT e.comment_id)+s.seen_count>=w.comment_count)
        AND (SELECT count(DISTINCT c.comment_id) FROM main.commentrecord c
            WHERE c.platform=w.platform AND c.aweme_id=w.item_id AND c.watch_id=0
              AND trim(c.comment_id) NOT IN ('','0') AND trim(c.text)<>'' AND c.create_time>0
              AND NOT EXISTS (SELECT 1 FROM mh.comment_deleted z WHERE z.platform=w.platform
                AND z.account_id=w.account_id AND z.item_id=w.item_id AND z.comment_id=c.comment_id)
            )>=s.seen_count)"""
    return sql,(now-7*86400,now-86400,now,now-30*86400,now)


def _recent_checks(db,columns,now):
    """One recent post or active discussion per account, even with a stale count.

    Require a post-publication observation. A local conversation buys a
    shorter interval, never an exemption from a retry or an account pause.
    """
    empty="SELECT NULL work_id WHERE 0",()
    if not {"status","fetched_at"}<=columns:
        return empty
    fields={r[1] for r in db.execute("PRAGMA main.table_info(commentrecord)")}
    if not {"platform","watch_id","aweme_id","create_time","comment_id"}<=fields:
        return empty
    # A successful scan stores its completion time + 300 s in due. During
    # the first hour or an active thread revisit after 15 min, else 30 min.
    # Stop speculative Douyin zero-count reads after three hours. The
    # Channels web UI may show no scoped control at zero, so require a
    # positive count or a recent native comment before opening that row.
    return """WITH conversation AS (
        SELECT platform,aweme_id,max(create_time) latest FROM commentrecord
        WHERE watch_id=0 AND comment_id NOT IN ('','0') AND create_time BETWEEN ? AND ?
        GROUP BY platform,aweme_id
    ) SELECT work_id FROM (
        SELECT w.id work_id,row_number() OVER (
            PARTITION BY w.platform,w.account_id
            ORDER BY max(w.create_time,coalesce(c.latest,0)) DESC,w.id DESC) position,
            w.create_time,w.comment_count,c.latest,s.state,s.due
        FROM accountwork w LEFT JOIN mh.comment_inbox_scan s
          ON s.platform=w.platform AND s.account_id=w.account_id AND s.item_id=w.item_id
        LEFT JOIN conversation c ON c.platform=w.platform AND c.aweme_id=w.item_id AND c.latest>=w.create_time
        WHERE w.create_time>0 AND w.create_time<=? AND (w.create_time>=? OR c.latest IS NOT NULL)
          AND trim(w.item_id)<>'' AND (s.state IS NULL OR s.state='collected')
          AND (w.platform='douyin' OR (w.platform='shipinhao' AND w.status='published'
              AND (w.comment_count>0 OR c.latest IS NOT NULL)))
          AND w.fetched_at IS NOT NULL AND trim(w.fetched_at)<>''
          AND publication_state(w.create_time,w.status,w.fetched_at)='published'
    ) r WHERE position=1 AND (r.comment_count>0 OR r.create_time>=? OR r.latest IS NOT NULL)
        AND (r.state IS NULL OR r.due<=? - CASE WHEN r.create_time>=? OR r.latest IS NOT NULL
            THEN 600 ELSE 1500 END)""",(now-5400,now,now-180,now-86400,now-3*3600,now,now-3600)


def _arrival_delay(source,work,started,finished):
    """Largest measured publish-to-insert delay in this read, in whole seconds."""
    try:
        rows=catalog.rows(source,"""SELECT max(cast(strftime('%s',created_at) AS INTEGER)-create_time) delay
            FROM commentrecord WHERE platform=? AND aweme_id=? AND watch_id=0 AND create_time>0
              AND cast(strftime('%s',created_at) AS INTEGER) BETWEEN ? AND ?
              AND create_time<=cast(strftime('%s',created_at) AS INTEGER)""",
            (work["platform"],work["item_id"],int(started),int(finished)))
        return rows[0]["delay"] if rows else None
    except sqlite3.Error:
        return None  # Older databases have no insertion timestamp.


class CommentInbox:
    def __init__(self,path):
        self.path=Path(path)
        self.gate=threading.Lock()
        self.worker_lock=threading.Lock()
        self.next_tick=0.0
        self.running=False
        with closing(self.connect()) as db,db:
            db.execute("""CREATE TABLE IF NOT EXISTS comment_deleted(
                platform TEXT,account_id INTEGER,item_id TEXT,comment_id TEXT,origin TEXT,
                PRIMARY KEY(platform,account_id,item_id,comment_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS comment_inbox_scan(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,item_id TEXT NOT NULL,
                due REAL NOT NULL,seen_count INTEGER,state TEXT NOT NULL,
                PRIMARY KEY(platform,account_id,item_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS channel_metadata_review(
                account_id INTEGER NOT NULL,item_id TEXT NOT NULL,PRIMARY KEY(account_id,item_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS channel_count_review(
                account_id INTEGER NOT NULL,item_id TEXT NOT NULL,PRIMARY KEY(account_id,item_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS comment_sweep_pause(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,due REAL NOT NULL,
                PRIMARY KEY(platform,account_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS comment_account_pause(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,due REAL NOT NULL,
                PRIMARY KEY(platform,account_id))""")
            # Keep the legacy scan/pause schemas compatible with existing installations.
            db.execute("""CREATE TABLE IF NOT EXISTS comment_read_retry(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,scope TEXT NOT NULL,identity TEXT NOT NULL,
                reason TEXT NOT NULL,level INTEGER NOT NULL,attempted_at REAL NOT NULL,last_item TEXT NOT NULL,
                work_count INTEGER,PRIMARY KEY(platform,account_id,scope,identity))""")
            db.execute("CREATE TABLE IF NOT EXISTS comment_inbox_config(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO comment_inbox_config VALUES(1,0)")
            db.execute("CREATE TABLE IF NOT EXISTS comment_inbox_baseline(id INTEGER PRIMARY KEY CHECK(id=1),started REAL NOT NULL)")
            db.execute("INSERT OR IGNORE INTO comment_inbox_baseline VALUES(1,?)",(time.time(),))
            db.execute("""CREATE TABLE IF NOT EXISTS comment_inbox_handled(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,item_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,handled_at REAL NOT NULL,
                PRIMARY KEY(platform,account_id,item_id,comment_id))""")

            db.execute("""CREATE TABLE IF NOT EXISTS comment_reply_draft(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,item_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,content TEXT NOT NULL,updated_at REAL NOT NULL,
                PRIMARY KEY(platform,account_id,item_id,comment_id))""")

    def connect(self):
        return sqlite3.connect(self.path,timeout=10)

    def enabled(self):
        with closing(self.connect()) as db:
            return bool(db.execute("SELECT enabled FROM comment_inbox_config WHERE id=1").fetchone()[0])

    def configure(self,enabled):
        if type(enabled) is not bool:
            raise ValueError("无效评论接收设置")
        with closing(self.connect()) as db,db:
            db.execute("UPDATE comment_inbox_config SET enabled=? WHERE id=1",(int(enabled),))
        with self.worker_lock:
            if enabled:
                self.next_tick=0.0
        return {"enabled":enabled}

    def wake(self):
        with self.worker_lock:
            self.next_tick=0  # local queue only, never reset persistent deadlines

    def tick(self,wb):
        with self.worker_lock:
            if self.running or wb.stop_event.is_set() or time.monotonic()<self.next_tick:
                return
            self.next_tick=time.monotonic()+30
            if not self.enabled():
                return
            self.running=True
            try:
                threading.Thread(target=self.run,args=(wb,),daemon=True).start()
            except Exception:
                self.running=False
                raise

    def run(self,wb):
        candidate=None
        started=time.monotonic()
        try:
            if wb.stop_event.is_set() or not self.enabled() or not wb.upstream_status.status(max_age=2)["ready"]:
                return
            now=time.time()
            policy=getattr(getattr(wb,"account_sync",None),"risk_policy",None)
            cooldown_enabled,window=policy() if callable(policy) else (False,900)
            candidate=self.next_work(wb.source,now,rotate=True,risk_window=window,
                                     cooldown_enabled=cooldown_enabled)
            if candidate and not wb.stop_event.is_set() and self.enabled():
                # Persist account admission before dispatch. Separate accounts
                # can progress while this one waits for its five-minute slot.
                with closing(self.connect()) as db,db:
                    admitted=db.execute("INSERT INTO comment_account_pause VALUES(?,?,?) "
                               "ON CONFLICT(platform,account_id) DO UPDATE SET due=excluded.due "
                               "WHERE comment_account_pause.due<=?",
                               (candidate["platform"],candidate["account_id"],now+300,now)).rowcount
                if not admitted:
                    return
                outcome=self.sync(wb,candidate["work_id"],origin=candidate["collection_trigger"])
                if outcome.get("state") in ("busy","unavailable"):
                    # This scheduler did not dispatch. Never remove a newer pause.
                    with closing(self.connect()) as db,db:
                        db.execute("DELETE FROM comment_account_pause WHERE platform=? AND account_id=? AND due=?",
                                   (candidate["platform"],candidate["account_id"],now+300))
        except Exception as exc:
            context={"platform":candidate.get("platform"),"account_id":candidate.get("account_id"),
                     "work_id":candidate.get("work_id")} if isinstance(candidate,dict) else {}
            detail=record(wb.logger,exc,"CreatorHub","作品评论接收",
                   platform=context.get("platform"),account=str(context.get("account_id") or ""),stage="comment_scheduler")
            task_detail(wb.logger,"comment_collect","failed",**context,incident=detail.get("incident"),state="failed",
                        elapsed_ms=round((time.monotonic()-started)*1000))
        finally:
            with self.worker_lock:
                self.running=False

    def next_work(self,source,now,*,rotate=False,risk_window=900,cooldown_enabled=False):
        """Select from the full local catalog, not the 200 rows displayed in UI."""
        source=Path(source).resolve()
        if not source.is_file():
            return None
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
            db.row_factory=sqlite3.Row
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('accountwork','douyinaccount')")}
            if len(tables)!=2:
                return None
            db.execute("ATTACH DATABASE ? AS mh",(self.path.resolve().as_uri()+"?mode=ro",))
            # Prioritize changed counts across all accounts, even on old
            # works outside the visible list. Periodically reconcile recent
            # successful works with unchanged counts (e.g. replaced comments).
            # One scheduled request per turn; preserve the persisted cooldown.
            # An explicit comment notification is a stronger hint than a
            # stale work count. Respect existing account and work cooldowns.
            hints="""SELECT NULL platform,NULL account_id,NULL note_id,NULL latest WHERE 0"""
            hint_args=()
            if _has_events(db):
                # Batch exact notices for a work behind the first notice.
                # A burst cannot keep postponing the first missing comment.
                hint_args=(now-86400,now,now-NOTICE_RECONCILE)
                # A delayed notification may arrive after a scan even if the
                # comment was posted before it. Repeated reads do not move
                # received_at; never use a local timestamp to replay old history.
                latest="event_time"
                if any(c[1]=="received_at" for c in db.execute("PRAGMA mh.table_info(interaction_event)")):
                    latest="""CASE WHEN received_at BETWEEN event_time AND ?
                        AND event_time>=? THEN received_at ELSE event_time END"""
                    hint_args=(now,now-3600,*hint_args)
                missing=""
                if {"platform","aweme_id","watch_id","comment_id","create_time","text"}<={
                        c[1] for c in db.execute("PRAGMA main.table_info(commentrecord)")}:
                    missing=""" AND NOT (("""+NATIVE_COMMENT+""") AND EXISTS (
                        SELECT 1 FROM main.commentrecord c WHERE c.platform=e.platform
                          AND c.aweme_id=e.note_id AND c.comment_id=e.comment_id
                          AND c.watch_id=0 AND c.create_time>0 AND trim(c.text)<>''))"""
                hints="""SELECT platform,account_id,note_id,max("""+latest+""") latest FROM mh.interaction_event e
                    WHERE category='mentions' AND body<>'' AND note_id<>'' AND event_time BETWEEN ? AND ?
                    AND ((platform='douyin' AND title='评论') OR (platform='xhs' AND comment_id<>''))
                    AND (event_time<=? OR NOT ("""+NATIVE_COMMENT+"""))
                    AND NOT EXISTS (SELECT 1 FROM mh.comment_deleted z WHERE z.platform=e.platform
                        AND z.account_id=e.account_id AND z.item_id=e.note_id AND z.comment_id=e.comment_id
                        AND z.origin='platform')"""+missing+"""
                    GROUP BY platform,account_id,note_id"""
            # Skip busy accounts before rotating. Older standalone inboxes
            # may not have an account sync table yet.
            idle=""
            if db.execute("SELECT 1 FROM mh.sqlite_master WHERE type='table' AND name='account_sync_run'").fetchone():
                idle=""" AND NOT EXISTS (SELECT 1 FROM mh.account_sync_run r
                          WHERE r.status IN ('submitting','running') AND r.account_id=w.account_id)"""
            # While CreatorHub only allows light probes, a heavy read
            # cannot run. Leave the work due and preserve the account slot
            # for after recovery instead of adding a new hour of deferral.
            # The network group window and the account policy are independent.
            if cooldown_enabled is True and {"account_id","risk_level"}<={
                    c[1] for c in db.execute("PRAGMA main.table_info(accountriskstate)")}:
                idle+=""" AND NOT (w.platform='douyin' AND EXISTS(
                    SELECT 1 FROM main.accountriskstate recovering
                    WHERE recovering.account_id=w.account_id AND recovering.risk_level>0))"""
            # A second account with a risk event on the same direct exit
            # within the configured window can pause every platform.
            # Defer automatic Douyin comment selection only. No work is
            # marked as read and no network addresses leave SQLite.
            risk_params=()
            if (type(risk_window) is int and risk_window>0 and db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='riskevent'").fetchone()
                    and {"proxy","exit_ip"}<={c[1] for c in db.execute("PRAGMA main.table_info(douyinaccount)")}
                    and {"network_key","outcome","occurred_at"}<={c[1] for c in db.execute("PRAGMA main.table_info(riskevent)")}):
                idle+=""" AND NOT (w.platform='douyin' AND EXISTS(
                    SELECT 1 FROM main.douyinaccount d WHERE d.id=w.account_id
                    AND trim(coalesce(d.proxy,''))='' AND trim(coalesce(d.exit_ip,''))='')
                    AND EXISTS(SELECT 1 FROM main.riskevent e WHERE e.network_key='direct'
                        AND e.outcome='risk' AND e.occurred_at>=datetime(?,'unixepoch')
                        AND e.occurred_at<datetime(?,'unixepoch')))"""
                risk_params=(now-risk_window,now+1)
            from .metrics import publication_state
            columns={r[1] for r in db.execute("PRAGMA main.table_info(accountwork)")}
            status="w.status" if "status" in columns else "NULL"
            fetched="w.fetched_at" if "fetched_at" in columns else "NULL"
            db.create_function("publication_state",3,lambda t,s,f:publication_state(t,s,f,now=now))
            # Revisit legacy rows once through the normal queue. A successful
            # read records the visit even when the platform omitted the time.
            # Preserve work/account deadlines and prioritize new activity.
            review="0"
            if {"watch_id","platform","aweme_id","comment_id","text","user_nickname","create_time"}<={
                    r[1] for r in db.execute("PRAGMA main.table_info(commentrecord)")}:
                review="""(w.platform='shipinhao' AND s.state='collected' AND NOT EXISTS(
                    SELECT 1 FROM mh.channel_metadata_review v WHERE v.account_id=w.account_id AND v.item_id=w.item_id)
                    AND EXISTS(SELECT 1 FROM main.commentrecord c WHERE c.watch_id=0 AND c.platform=w.platform
                        AND c.aweme_id=w.item_id AND c.comment_id<>'' AND trim(c.text)<>''
                        AND (c.create_time=0 OR c.user_nickname='')))"""
                # Old reads could skip all replies to already known roots.
                # Reconcile a short local count once, even on older works.
                # A counter may include unavailable comments, so never loop.
                review+=""" OR (w.platform='shipinhao' AND s.state='collected'
                    AND s.seen_count=w.comment_count AND w.comment_count>0
                    AND NOT EXISTS(SELECT 1 FROM mh.channel_count_review v
                        WHERE v.account_id=w.account_id AND v.item_id=w.item_id)
                    AND w.comment_count>(SELECT COUNT(DISTINCT c.comment_id) FROM main.commentrecord c
                        WHERE c.platform=w.platform AND c.aweme_id=w.item_id AND c.watch_id=0
                        AND trim(c.comment_id)<>'' AND (c.create_time>0 OR
                            (coalesce(c.create_time,0)=0 AND length(trim(coalesce(c.text,''),char(9,10,13,32,12288)))>0))))"""
            # Interleaved historical empty bodies can otherwise put one
            # account back into recovery every hour. Limit only automatic
            # retries after the first empty response on an inactive old
            # work. Recent works retain bounded recovery and rotation.
            recent,recent_params=_recent_checks(db,columns,now)
            retry_filter,retry_params=automatic_retry_filter(db,now)
            covered,coverage_params=_covered_history(db,now)
            row=db.execute("""WITH hints AS ("""+hints+"""), recent AS ("""+recent+"""), stalled AS (
                SELECT account_id FROM mh.comment_read_retry
                WHERE platform='douyin' AND scope='work' AND reason='empty_reply' AND level>=2
                      AND attempted_at BETWEEN ? AND ?
                GROUP BY account_id HAVING count(*)>=3 AND max(attempted_at)>?
                ) SELECT w.*,CASE
                    WHEN n.latest>max(?,coalesce(f.attempted_at,s.due-300,0)) THEN 'notice'
                    WHEN s.state='collected' AND w.comment_count>s.seen_count THEN 'growth'
                    WHEN s.state IN ('interrupted','retry_later') THEN 'resume'
                    WHEN r.work_id IS NOT NULL OR (s.state IS NULL AND w.comment_count>0
                        AND w.create_time BETWEEN ? AND ?) THEN 'recent'
                    ELSE 'sweep' END AS collection_trigger
                FROM ("""+WORK_SQL+""" AND a.status='active'
                AND (w.platform<>'kuaishou' OR publication_state(w.create_time,"""+status+","+fetched+""")
                    IN ('published','undated'))) w
                LEFT JOIN recent r ON r.work_id=w.work_id
                LEFT JOIN hints n ON n.platform=w.platform AND n.account_id=w.account_id AND n.note_id=w.item_id
                LEFT JOIN mh.comment_inbox_scan s ON s.platform=w.platform
                    AND s.account_id=w.account_id AND s.item_id=w.item_id
                LEFT JOIN mh.comment_read_retry f ON f.platform=w.platform AND f.account_id=w.account_id
                    AND f.scope='work' AND f.identity=w.item_id
                WHERE (r.work_id IS NOT NULL OR w.comment_count>0 OR s.seen_count>0 OR s.state IN ('partial','interrupted','retry_later')
                    OR n.latest>max(?,coalesce(f.attempted_at,s.due-300,0)))
                  AND COALESCE(s.due,0)<=? """+idle+retry_filter+covered+"""
                  AND (collection_trigger<>'sweep' OR NOT EXISTS (
                      SELECT 1 FROM mh.comment_sweep_pause sweep WHERE sweep.platform=w.platform
                        AND sweep.account_id=w.account_id AND sweep.due>?))
                  AND NOT EXISTS (SELECT 1 FROM stalled h
                      WHERE w.platform='douyin' AND w.account_id=h.account_id
                        -- Once three other works have repeatedly failed, a
                        -- fourth historical retry must not reset recovery.
                        AND s.state='partial' AND f.reason='empty_reply' AND f.level>=1
                        AND f.work_count=w.comment_count AND coalesce(n.latest,0)<=f.attempted_at)
                  AND NOT EXISTS (SELECT 1 FROM mh.comment_account_pause p
                      WHERE p.platform=w.platform AND p.account_id=w.account_id AND p.due>?)
                  AND (s.state IS NULL OR s.state<>'collected' OR n.latest>max(?,coalesce(f.attempted_at,s.due-300,0))
                       OR s.seen_count<>w.comment_count OR r.work_id IS NOT NULL
                       OR (w.create_time>=? AND s.due<=?) OR """+review+""")
                ORDER BY CASE collection_trigger WHEN 'notice' THEN -2 WHEN 'growth' THEN -1 ELSE 0 END,
                    CASE WHEN ? THEN COALESCE((SELECT p.due FROM mh.comment_account_pause p
                    WHERE p.platform=w.platform AND p.account_id=w.account_id),0) ELSE 0 END, CASE
                    WHEN s.state='interrupted' THEN -1
                    -- Keep the first Channels retry. After a failed historical
                    -- lookup allow a due recent Channels turn, or one CP
                    -- chooser retry. A recent miss hands the turn back to
                    -- history. No extra requests or changes to either deadline.
                    WHEN f.reason='unverified_entry'
                         AND ((w.platform='shipinhao' AND f.level=1) OR (
                            ((w.platform='shipinhao' AND f.level>=2 AND f.attempted_at<=?)
                             OR (w.platform='kuaishou' AND f.level=1))
                            AND EXISTS (
                                SELECT 1 FROM mh.comment_read_retry prev JOIN accountwork old
                                ON old.platform=prev.platform AND old.account_id=prev.account_id
                                   AND old.item_id=prev.last_item
                                WHERE prev.platform=w.platform AND prev.account_id=w.account_id
                                   AND prev.scope='account' AND prev.identity=''
                                   AND prev.reason='unverified_entry' AND prev.attempted_at>f.attempted_at
                                   AND old.create_time>0 AND old.create_time<?)))
                         AND w.create_time BETWEEN ? AND ? AND NOT EXISTS(
                            SELECT 1 FROM accountwork newer WHERE newer.platform=w.platform
                            AND newer.account_id=w.account_id AND newer.create_time>w.create_time
                            LIMIT 1 OFFSET 19) THEN 2
                    WHEN f.level>0 AND f.work_count IS w.comment_count AND f.attempted_at>? THEN 4
                    WHEN s.seen_count IS NOT NULL AND s.seen_count<>w.comment_count THEN 0
                    WHEN r.work_id IS NOT NULL THEN 1
                    WHEN s.state='collected' THEN 2
                    WHEN w.platform='shipinhao' AND s.state='unverified' THEN 3
                    WHEN w.create_time>=? THEN 1
                    ELSE 3 END,
                    CASE WHEN w.platform='shipinhao' AND f.level=1 THEN w.create_time ELSE 0 END DESC,
                    COALESCE(s.due,0),w.create_time DESC,w.work_id DESC LIMIT 1""",
                (*hint_args,*recent_params,now-RETRY_MEMORY,now,now-WORK_RETRY_SECONDS[2],now-86400,now-86400,now,
                 "","",now-86400,now,*risk_params,*retry_params,*coverage_params,now,now,now-86400,now-7*86400,now-6*3600,rotate,
                 now-6*3600,now-7*86400,now-7*86400,now,now-86400,now-7*86400)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def scope(platform):
        if platform not in ("",*PLATFORMS):
            raise ValueError("不支持的评论平台")
        return (platform,platform)

    def list(self,source,platform="",account="",status="",offset=0,search=""):
        if not isinstance(search,str) or len(search)>150:
            raise ValueError("搜索关键词过长")
        search=search.strip()
        scope=self.scope(platform)
        if status not in ("","pending","handled","history","draft","deleted","root","reply") or type(offset) is not int or not 0<=offset<=1000000:
            raise ValueError("无效评论筛选或分页")
        if not isinstance(account,str) or (account and (not account.isascii() or not account.isdigit() or len(account)>18 or int(account)<=0)):
            raise ValueError("无效账号")
        work_sql=WORK_SQL+" AND (?='' OR CAST(w.account_id AS TEXT)=?)"
        params=(*scope,account,account)
        if not Path(source).is_file():
            return {"works":[],"comments":[],"accounts":[],"has_more":False,"available":False,"enabled":self.enabled()}
        tables={row["name"] for row in catalog.rows(source,
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('accountwork','douyinaccount','commentrecord')")}
        if not {"accountwork","douyinaccount"}<=tables:
            return {"works":[],"comments":[],"accounts":[],"has_more":False,"available":False,"enabled":self.enabled()}
        with closing(self.connect()) as db:
            attempts={(p,a,i):(due,count,state) for p,a,i,due,count,state in db.execute(
                "SELECT platform,account_id,item_id,due,seen_count,state FROM comment_inbox_scan")}
        # Positive work totals are only hints, not individual unread comments.
        works=catalog.rows(source,work_sql+" AND a.status='active' AND w.comment_count>0 ORDER BY w.create_time DESC,w.id DESC LIMIT 200",params)
        accounts=catalog.rows(source,"SELECT id,platform,status,COALESCE(NULLIF(alias,''),NULLIF(nickname,''),'未知账号') AS name FROM douyinaccount WHERE platform IN ('douyin','xhs','shipinhao','kuaishou') AND (?='' OR platform=?) ORDER BY platform,id LIMIT 2000",scope)
        comments=[]
        if "commentrecord" in tables:
            with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                db.row_factory=sqlite3.Row
                db.execute("ATTACH DATABASE ? AS mh",(self.path.resolve().as_uri()+"?mode=ro",))
                # Compare the work counter with actual owned records, never
                # with the current page, the pending count or notifications.
                # WORK_SQL already excludes ambiguous work/owner mappings.
                tracked={w["work_id"]:w for w in works if w["platform"] in ("shipinhao","kuaishou")}
                if tracked:
                    marks=",".join("?" for _ in tracked)
                    for wid,count in db.execute(f"""SELECT w.id,COUNT(DISTINCT c.comment_id)
                            FROM accountwork w LEFT JOIN commentrecord c
                            ON c.platform=w.platform AND c.aweme_id=w.item_id AND c.watch_id=0
                            AND trim(c.comment_id)<>'' AND (c.create_time>0 OR
                                (c.platform='shipinhao' AND coalesce(c.create_time,0)=0
                                 AND length(trim(coalesce(c.text,''),char(9,10,13,32,12288)))>0))
                            WHERE w.id IN ({marks}) GROUP BY w.id""",tuple(tracked)):
                        tracked[wid]["local_comment_count"]=count
                # Deduplicate and apply processing state before pagination,
                # so old pending comments are not hidden by recent history.
                comments=[dict(row) for row in db.execute("""WITH ranked AS (
                    SELECT w.*,c.comment_id,c.text,c.user_nickname,c.create_time AS comment_time,c.reply_to,c.id AS source_id,
                    c.event_id,z.origin AS deleted_origin,
                    CASE WHEN h.comment_id IS NOT NULL OR c.handled_at IS NOT NULL THEN 'handled'
                         WHEN z.origin IS NOT NULL THEN 'deleted'
                         WHEN c.create_time>0 AND c.create_time>=(SELECT started FROM mh.comment_inbox_baseline WHERE id=1) THEN 'pending'
                         ELSE 'history' END AS status,
                    CASE WHEN d.comment_id IS NULL THEN 0 ELSE 1 END AS has_draft,
                    ROW_NUMBER() OVER (PARTITION BY w.platform,w.account_id,w.item_id,c.comment_id,
                                       CASE WHEN c.comment_id='' THEN c.event_id END
                                       ORDER BY c.create_time DESC,c.id DESC) AS rn
                    FROM ("""+work_sql+""") w JOIN ("""+_comment_rows(db)+""") c
                        ON c.platform=w.platform AND c.aweme_id=w.item_id AND (c.owner IS NULL OR c.owner=w.account_id)
                    LEFT JOIN mh.comment_deleted z ON z.platform=w.platform AND z.account_id=w.account_id
                        AND z.item_id=w.item_id AND z.comment_id=c.comment_id
                    LEFT JOIN mh.comment_inbox_handled h ON h.platform=w.platform AND h.account_id=w.account_id
                        AND h.item_id=w.item_id AND h.comment_id=c.comment_id
                    LEFT JOIN mh.comment_reply_draft d ON d.platform=w.platform AND d.account_id=w.account_id
                        AND d.item_id=w.item_id AND d.comment_id=c.comment_id
                    )
                    SELECT * FROM ranked WHERE rn=1 AND (?='' OR status=? OR (?='deleted' AND deleted_origin IS NOT NULL)
                        OR (?='root' AND event_id IS NULL AND coalesce(reply_to,'') IN ('','0'))
                        OR (?='reply' AND coalesce(reply_to,'') NOT IN ('','0'))
                        OR (?='draft' AND has_draft=1 AND deleted_origin IS NULL AND status<>'handled'))
                    AND instr(lower(coalesce(text,'')||char(10)||coalesce(user_nickname,'')||char(10)||
                        coalesce(title,'')||char(10)||comment_id),lower(?))>0
                    ORDER BY comment_time DESC,source_id DESC LIMIT 201 OFFSET ?""",(*params,*([status]*6),search,offset))]
        has_more=len(comments)>200
        comments=comments[:200]
        for c in comments:
            c.pop("source_id",None)
            c.pop("rn",None)
            if not c["event_id"]:
                del c["event_id"]
        for w in works:
            due,count,state=attempts.get((w["platform"],w["account_id"],w["item_id"]),(0,None,"waiting"))
            w.update(scan_state=state,next_due=due,count_changed=count is not None and count!=w["comment_count"])
        return {"works":works,"comments":comments,"accounts":accounts,"available":True,"enabled":self.enabled(),"has_more":has_more}

    def summary(self,source):
        source=Path(source).resolve()
        if not source.is_file():
            return {"pending":0,"available":False}
        # Read the two databases without copying comment bodies into the
        # sidebar. Deduplicate by the same ownership key as the list.
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('accountwork','douyinaccount','commentrecord')")}
            if len(tables)!=3:
                return {"pending":0,"available":False}
            db.execute("ATTACH DATABASE ? AS mh",(self.path.resolve().as_uri()+"?mode=ro",))
            row=db.execute("""SELECT COUNT(*) FROM (
                SELECT DISTINCT w.platform,w.account_id,w.item_id,c.comment_id,
                    CASE WHEN c.comment_id='' THEN c.event_id END
                FROM ("""+WORK_SQL+""") w JOIN ("""+_comment_rows(db,summary=True)+""") c
                ON c.platform=w.platform AND c.aweme_id=w.item_id AND (c.owner IS NULL OR c.owner=w.account_id)
                WHERE c.handled_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM mh.comment_deleted z WHERE z.platform=w.platform
                    AND z.account_id=w.account_id AND z.item_id=w.item_id AND z.comment_id=c.comment_id)
                AND c.create_time>=(SELECT started FROM mh.comment_inbox_baseline WHERE id=1)
                AND NOT EXISTS (SELECT 1 FROM mh.comment_inbox_handled h
                    WHERE h.platform=w.platform AND h.account_id=w.account_id
                    AND h.item_id=w.item_id AND h.comment_id=c.comment_id)
                LIMIT 1000)""",("","")).fetchone()
            return {"pending":row[0],"available":True}

    def target(self,source,work_id,comment_id):
        if (type(work_id) is not int or work_id<=0 or not isinstance(comment_id,str)
                or not 1<=len(comment_id)<=256):
            raise ValueError("无效评论参数")
        # Collapse identical observations before limiting the result. The newest
        # two rows alone may hide an older conflicting author, body or parent ID.
        rows=catalog.rows(source,"SELECT DISTINCT w.*,c.comment_id,c.text,c.user_nickname,"
            "c.create_time AS comment_time,c.reply_to FROM ("+
            WORK_SQL+" AND a.status='active') w JOIN commentrecord c ON c.watch_id=0 AND c.platform=w.platform AND c.aweme_id=w.item_id "
            "WHERE w.work_id=? AND c.comment_id=? LIMIT 2",("","",work_id,comment_id))
        if not rows:
            raise ValueError("评论不存在、账号已失效或作品归属不明确")
        if len(rows)>1:
            raise ValueError("同一评论的原始记录不一致，请在平台确认")
        return rows[0]

    @staticmethod
    def key(c):
        return (c["platform"],c["account_id"],c["item_id"],c["comment_id"])

    def draft(self,source,work_id,comment_id,content=None):
        c=self.target(source,work_id,comment_id)
        key=self.key(c)
        with closing(self.connect()) as db,db:
            if content is not None:
                if not isinstance(content,str) or len(content)>2000:
                    raise ValueError("回复草稿最多2000字符")
                if content.strip():
                    db.execute("INSERT OR REPLACE INTO comment_reply_draft VALUES(?,?,?,?,?,?)",
                               (*key,content,time.time()))
                else:
                    db.execute("DELETE FROM comment_reply_draft WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",key)
            row=db.execute("SELECT content FROM comment_reply_draft WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",key).fetchone()
        result={"target":c,"draft":row[0] if row else ""}
        if content is None and c["platform"] in ("douyin","xhs"):
            result["reply_status"]=self.reply_status(source,c)
        return result

    @staticmethod
    def reply_status(source,c):
        """Read the native reservation only. Never create or execute a task."""
        import json
        from datetime import datetime
        from .exact_comment_reply import MARKER,platform_id,reservation_key,digest_value
        platform=c.get("platform","douyin")
        if not platform_id(platform,c["item_id"]) or not platform_id(platform,c["comment_id"]):
            return "unsupported"
        try:
            rows=catalog.rows(source,"SELECT response_json FROM tasksubmission WHERE digest=? AND scope=?",
                (reservation_key(c["item_id"],c["comment_id"],platform),"mediahub-exact-target-v1"))
            if not rows:
                return "none"
            receipt=json.loads(rows[0]["response_json"])
            if not isinstance(receipt,dict) or receipt.get("platform","douyin")!=platform or any(receipt.get(k)!=c[k] for k in
                    ("account_id","work_id","item_id","comment_id")):
                return "uncertain"
            tasks=catalog.rows(source,"SELECT content,created_at,status,result FROM commenttask "
                "WHERE id=? AND platform=? AND content_source=? AND account_id=? "
                "AND aweme_id=? AND target_comment_id=?",
                (receipt["id"],platform,MARKER,c["account_id"],c["item_id"],c["comment_id"]))
            if tasks:
                t=tasks[0]
                if (t["status"]=="done" and platform_id(platform,t["result"])
                        and datetime.fromisoformat(t["created_at"]).isoformat()==receipt["created_at"]
                        and digest_value(t["content"])==receipt["content_hash"]):
                    return "done"
        except (sqlite3.Error,ValueError,TypeError,KeyError,OverflowError):
            pass
        return "uncertain"

    def send_reply(self,wb,work_id,comment_id,content,submission_id):
        """Explicit local request; an ambiguous result never marks a comment handled."""
        import re
        from .exact_comment_reply import ROUTE,platform_id
        if not isinstance(content,str) or not 1<=len(content.strip())<=500:
            raise ValueError("回复内容须为1至500字符")
        if not isinstance(submission_id,str) or not re.fullmatch(r"[a-f0-9]{32}",submission_id):
            raise ValueError("缺少有效的回复提交编号")
        target=self.target(wb.source,work_id,comment_id)
        if not platform_id(target["platform"],target["item_id"]) or not platform_id(target["platform"],comment_id):
            raise ValueError("仅支持已核实评论 ID 的抖音或小红书自有作品")
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM comment_deleted WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",self.key(target)).fetchone():
                raise ValueError("该评论已标记删除")
        if not wb.upstream_status.status().get("ready"):
            raise ValueError("CreatorHub 尚未就绪")
        # The upstream persists a receipt before writing. Repeating the same
        # submission ID can read its result, never repeat the platform write.
        try:
            result=catalog.call(wb.upstream_port,ROUTE,{"work_id":work_id,"comment_id":comment_id,
                "content":content.strip()},timeout=90,idempotency_key=submission_id,reply_token=wb.exact_reply_token)
        except Exception as exc:
            record(wb.logger,exc,"CreatorHub","精确评论回复")
            if isinstance(exc,HTTPError) and exc.code==409 and getattr(exc,"creatorhub_route","")=="POST "+ROUTE:
                reason=getattr(exc,"creatorhub_reason","")
                if reason in catalog.EXACT_REPLY_CONFLICTS.values():
                    return {"status":"uncertain","message":reason+"。勿重复发送。"}
            return {"status":"uncertain","message":"未取得明确发送结果，请在平台核对。勿重复发送。"}
        if (not isinstance(result,dict) or type(result.get("task_id")) is not int
                or result["task_id"]<=0 or result.get("status")!="done"
                or not platform_id(target["platform"],result.get("reply_id"))):
            return {"status":"uncertain","message":"未取得明确发送凭证，请在平台核对。勿重复发送。"}
        with closing(self.connect()) as db,db:
            set_comment_handled(db,self.key(target),True,time.time())
        return {"status":"done","task_id":result["task_id"],"reply_id":result["reply_id"]}

    def review_deleted(self,source,work_id,comment_id,deleted):
        if type(deleted) is not bool:
            raise ValueError("无效核对状态")
        key=self.key(self.target(source,work_id,comment_id))
        with closing(self.connect()) as db,db:
            if deleted:
                db.execute("INSERT OR IGNORE INTO comment_deleted VALUES(?,?,?,?,'manual')",key)
            else:
                db.execute("DELETE FROM comment_deleted WHERE platform=? AND account_id=? AND item_id=? AND comment_id=? AND origin='manual'",key)
        return {"ok":True}

    def handle_page(self,source,items):
        if not isinstance(items,list) or not 1<=len(items)<=200:
            raise ValueError("请选择本页评论")
        keys=set()
        for item in items:
            if not isinstance(item,dict):
                raise ValueError("无效评论")
            key=self.key(self.target(source,item.get("work_id"),item.get("comment_id")))
            if key!=self.key({k:item.get(k) for k in ("platform","account_id","item_id","comment_id")}):
                raise ValueError("评论归属已变化")
            keys.add(key)
        with closing(self.connect()) as db,db:
            stamp=time.time()
            for key in keys:
                set_comment_handled(db,key,True,stamp)
        return {"handled":len(keys)}

    def mark(self,source,work_id,comment_id,handled):
        if type(handled) is not bool:
            raise ValueError("无效评论处理参数")
        key=self.key(self.target(source,work_id,comment_id))
        with closing(self.connect()) as db,db:
            set_comment_handled(db,key,handled,time.time())
        return {"handled":handled}

    def sync(self,wb,work_id,*,origin="manual"):
        if type(work_id) is not int or work_id<=0:
            raise ValueError("无效作品")
        if not self.gate.acquire(blocking=False):
            task_detail(wb.logger,"comment_collect","deferred",work_id=work_id,state="busy")
            return {"state":"busy"}
        sync=getattr(wb,"account_sync",None)
        reserved=None
        dispatched=False
        try:
            rows=catalog.rows(wb.source,WORK_SQL+" AND w.id=? AND a.status='active'",("", "",work_id))
            if len(rows)!=1:
                raise ValueError("作品或登录账号已变化，或作品归属不明确")
            w=rows[0]
            key=(w["platform"],w["account_id"],w["item_id"])
            now=time.time()
            context={"platform":w["platform"],"account_id":w["account_id"],"work_id":work_id,"comment_trigger":origin}
            started=time.monotonic()
            if sync is not None:
                targeted=w["platform"]=="douyin" and origin in ("notice","growth")
                if not sync.begin_comment_read(w["account_id"],automatic=origin!="manual",targeted=targeted):
                    task_detail(wb.logger,"comment_collect","deferred",**context,state="busy")
                    return {"state":"busy"}
                reserved=w["account_id"]
            with closing(self.connect()) as db,db:
                row=db.execute("SELECT due,seen_count,state FROM comment_inbox_scan WHERE platform=? AND account_id=? AND item_id=?",key).fetchone()
                if row and row[0]>now:
                    task_detail(wb.logger,"comment_collect","deferred",**context,next_due=int(row[0]),state="deferred")
                    return {"state":"deferred","next_due":row[0]}
                if not wb.upstream_status.status(max_age=2)["ready"]:
                    task_detail(wb.logger,"comment_collect","unavailable",**context,state="unavailable")
                    return {"state":"unavailable"}
                # Manual and background reads use the same authenticated upstream.
                # Preserve any known platform hold without changing verified scan data.
                cooldowns=getattr(sync,"cooldowns",None)
                if w["platform"] in ("douyin","shipinhao","kuaishou") and callable(cooldowns):
                    hold=cooldowns(now).get(w["account_id"])
                    if isinstance(hold,dict) and hold.get("platform")==w["platform"]:
                        reason=("manual_review_required" if hold.get("manual") else
                                "probe_only" if hold.get("recovering") else "cooldown")
                        until=hold.get("until")
                        task_detail(wb.logger,"comment_collect","deferred",**context,state="deferred",
                                    defer_reason=reason,next_due=until)
                        return {"state":"deferred","reason":reason,"next_due":until}
                # Reports and the inbox spend the same historical-read budget.
                # A local message, rising counter or active thread never needs it.
                if origin in ("sweep","report"):
                    admitted=db.execute("""INSERT INTO comment_sweep_pause VALUES(?,?,?)
                        ON CONFLICT(platform,account_id) DO UPDATE SET due=excluded.due
                        WHERE comment_sweep_pause.due<=?""",(*key[:2],now+SWEEP_GAP,now)).rowcount
                    if not admitted:
                        return {"state":"busy"}
                # Persist admission before dispatch; an interrupted request is
                # uncertain and must not cause immediate duplicate reads.
                db.execute("INSERT OR REPLACE INTO comment_inbox_scan VALUES(?,?,?,?,?,?)",
                           (*key,now+3600,row[1] if row else None,
                            "retry_later" if row and row[2] in ("partial","interrupted","retry_later") else "uncertain"))
                if wb.stop_event.is_set():
                    db.rollback()
                    task_detail(wb.logger,"comment_collect","unavailable",**context,state="cancelled")
                    return {"state":"unavailable"}
            dispatched=True
            task_detail(wb.logger,"comment_collect","dispatch",**context)
            try:
                # Only the creator-only endpoint exists on a compatible KS bridge.
                # Never retry its 404 through the public-site reader.
                route="creator-comments" if w["platform"]=="kuaishou" else "comments"
                result=catalog.call(wb.upstream_port,f"/api/account-works/{work_id}/{route}/sync",timeout=120)
            except HTTPError as exc:
                exc.mediahub_comment_platform=w["platform"]
                if (w["platform"]=="douyin" and exc.code==400
                        and getattr(exc,"creatorhub_route","")==f"POST /api/account-works/{work_id}/comments/sync"
                        and getattr(exc,"creatorhub_reason","")=="读取评论时浏览器页面已关闭"):
                    result={"target_closed":True}
                elif exc.code in (400,403,429,461,471) or (exc.code==401 and w["platform"] in ("shipinhao","douyin","kuaishou")):
                    route=getattr(exc,"creatorhub_route","")==f"POST /api/account-works/{work_id}/{route}/sync"
                    label=getattr(exc,"creatorhub_reason","") if route else ""
                    entry={"shipinhao":CHANNELS_ENTRIES,
                           "kuaishou":{"快手创作者平台未确认作品评论入口","快手创作者平台未确认评论响应",
                                       "快手创作者平台未确认作品归属","快手创作者平台未确认评论正文"},
                           "douyin":{"抖音作品页未收到可核实的评论列表，请检查登录和评论区加载情况"}}
                    reason=None
                    if w["platform"] in entry:
                        if exc.code==400 and label in entry[w["platform"]]:
                            reason="unverified_entry"
                        elif exc.code==401 or label in ("账号登录态已失效","抖音评论接口缺少登录信息"):
                            reason="auth_required"
                        elif exc.code in (403,429,461,471) or label in (
                                "需要安全验证","平台限制或风控暂缓","抖音评论接口需要验证或处于冷却期"):
                            reason="platform_hold"
                    finished=time.time()
                    with closing(self.connect()) as db,db:
                        db.execute("BEGIN IMMEDIATE")
                        pause=900
                        if reason:
                            wait,pause=_retry_delays(db,key,reason,finished,w["comment_count"])
                            db.execute("""UPDATE comment_inbox_scan SET due=max(due,?),
                                state=CASE WHEN ? AND state<>'retry_later' THEN 'unverified' ELSE state END
                                WHERE platform=? AND account_id=? AND item_id=?""",
                                (finished+wait,reason=="unverified_entry",*key))
                        db.execute("INSERT INTO comment_account_pause VALUES(?,?,?) "
                                   "ON CONFLICT(platform,account_id) DO UPDATE SET due=max(due,excluded.due)",
                                   (w["platform"],w["account_id"],finished+pause))
                    raise
                else:
                    raise
            except ValueError as exc:
                raise RuntimeError("CreatorHub returned an invalid comment sync response") from exc
            from .native_gateway import safe_dm_defer_reason
            metrics=result if isinstance(result,dict) else {}
            # Even when the browser is closed, CreatorHub returns HTTP 200
            # if earlier verified comments were committed. Preserve those
            # inserts and keep the last complete count for the same work.
            interrupted=(w["platform"]=="douyin" and (metrics.get("target_closed") is True or
                (metrics.get("source") in ("browser","browser_fallback") and
                 str(metrics.get("error") or "").startswith(("打开作品页失败: TargetClosedError(",
                                                           "打开作品页失败:TargetClosedError(")))))
            if interrupted:
                state="partial" if metrics.get("added") else "deferred"
            elif metrics.get("skipped"):
                state="deferred"
            elif metrics.get("partial") is True:
                state="partial"
            else:
                state="collected" if metrics.get("ok") is True else "failed"
            defer_reason=safe_dm_defer_reason(metrics.get("reason") or metrics.get("skipped")) if state=="deferred" else None
            wait=300 if state=="collected" or defer_reason in ("kind_gap","operation_pacing") else 3600
            retry=metrics.get("retry_after_seconds")
            saved_state=state
            previous=row[2] if row else ""
            pending=previous in ("interrupted","retry_later")
            if interrupted:
                defer_reason="target_closed"
                saved_state="retry_later" if pending else "interrupted"
                wait=3600 if pending else 300
            elif state=="deferred" and previous in ("interrupted","retry_later","partial"):
                saved_state=previous
            added=metrics.get("added")
            finished=time.time()
            with closing(self.connect()) as db,db:
                db.execute("BEGIN IMMEDIATE")
                if origin in ("sweep","report") and metrics.get("skipped"):
                    db.execute("DELETE FROM comment_sweep_pause WHERE platform=? AND account_id=? AND due=?",
                               (*key[:2],now+SWEEP_GAP))
                pause=300 if interrupted and not pending else 900
                cause=""
                signal=str(metrics.get("error") or "")
                if state=="partial" and not interrupted:
                    if w["platform"]=="douyin":
                        if signal in ("douyin_api_comments:http_401","douyin_api_comments:api_missing_cookie",
                                      "douyin_api_comments:logged_out"):
                            cause="auth_required"
                        elif signal=="douyin_api_comments:risk_empty_body":
                            cause="empty_reply"
                        elif signal.startswith(("douyin_api_comments:risk_","douyin_api_comments:verification")):
                            cause="platform_hold"
                        elif signal=="douyin_api_comments:reply_incomplete":
                            cause="reply_incomplete"
                    elif w["platform"]=="kuaishou":
                        cause="creator_partial"
                if cause in ("auth_required","platform_hold") or (cause and not added and cause!="empty_reply"):
                    wait,pause=_retry_delays(db,key,cause,finished,w["comment_count"])
                    defer_reason="cooldown"
                elif (w["platform"]=="douyin" and state=="partial" and not interrupted
                        and type(added) is int and added==0):
                    empty=cause=="empty_reply"
                    if empty or metrics.get("fetched") in (None,0):
                        reason="empty_reply" if empty else "partial_no_progress"
                        wait,pause=_retry_delays(db,key,reason,finished,w["comment_count"],
                                                legacy_partial=empty and previous=="partial")
                        if wait>3600 or empty:
                            defer_reason="cooldown"
                if w["platform"] in ("shipinhao","douyin","kuaishou") and (
                        state=="collected" or state=="partial" and type(added) is int and added>0
                        and cause not in ("auth_required","platform_hold")):
                    db.execute("""DELETE FROM comment_read_retry WHERE platform=? AND account_id=?
                        AND (scope='account' OR (scope='work' AND identity=?))""",key)
                    if state=="partial" and w["platform"]=="douyin":
                        # Distinguish verified progress from a legacy partial with no retry metadata.
                        db.execute("""INSERT INTO comment_read_retry VALUES(?,?,'work',?,'progress',0,?,?,?)""",
                                   (*key,finished,key[2],w["comment_count"]))
                # A native retry deadline can exceed our bounded scheduler delays.
                if type(retry) is int and (state=="deferred" or state=="partial" and w["platform"] in ("douyin","kuaishou")):
                    wait=max(wait,retry)
                    if state=="partial":
                        pause=max(pause,retry)
                due=finished+wait
                if state=="collected" and w["platform"]=="shipinhao" and metrics.get("source") in ("browser","browser_fallback"):
                    db.execute("INSERT OR IGNORE INTO channel_metadata_review VALUES(?,?)",key[1:])
                    db.execute("INSERT OR IGNORE INTO channel_count_review VALUES(?,?)",key[1:])
                db.execute("UPDATE comment_inbox_scan SET due=?,seen_count=?,state=? WHERE platform=? AND account_id=? AND item_id=?",
                           (due,w["comment_count"] if state=="collected" else row[1] if row else None,saved_state,*key))
                if interrupted or state=="partial" and w["platform"] in ("douyin","kuaishou"):
                    db.execute("INSERT INTO comment_account_pause VALUES(?,?,?) "
                               "ON CONFLICT(platform,account_id) DO UPDATE SET due=max(due,excluded.due)",
                               (w["platform"],w["account_id"],finished+pause))
            wake=getattr(wb,"comment_notify_wake",None)
            inserts=type(added) is int and added>0
            if inserts or (type(metrics.get("repaired")) is int and metrics["repaired"]>0):
                wb.creator_report_version=str(time.time_ns())
            if inserts and wake is not None and w["platform"]!="kuaishou":
                wake.set()
            delay=_arrival_delay(wb.source,w,now,finished) if inserts else None
            task_detail(wb.logger,"comment_collect","finished",**context,state=state,delay_seconds=delay,elapsed_ms=round((time.monotonic()-started)*1000),fetched=metrics.get("fetched"),added=metrics.get("added"),source=metrics.get("source"),configured_mode=metrics.get("configured_mode"),partial=state=="partial",defer_reason=defer_reason,next_due=int(due),comment_reason=cause or None)
            return {"state":state,"next_due":due}
        finally:
            try:
                if reserved is not None:
                    sync.end_comment_read(reserved,dispatched=dispatched)
            finally:
                self.gate.release()
