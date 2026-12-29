"""Bounded comment notification worker, independent of private message delivery."""
from contextlib import closing
import sqlite3
import time

from .comment_inbox import NATIVE_COMMENT,WORK_SQL
from .notifications import deliver,beijing_time,PLATFORM_NAMES
from .diagnostics import record, task_detail
from .interaction_probe import InteractionProbe,comment_removed
from . import webhook_gate


class CommentNotifications:
    def __init__(self,path):
        self.path=path
        with closing(self.connect()) as db,db:
            webhook_gate.initialize(db)
            db.execute("""CREATE TABLE IF NOT EXISTS comment_notice_delivery(
                route_id TEXT NOT NULL,platform TEXT NOT NULL,account_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,comment_id TEXT NOT NULL,stamp REAL NOT NULL,state TEXT NOT NULL,
                PRIMARY KEY(route_id,platform,account_id,item_id,comment_id))""")

            columns={r[1] for r in db.execute("PRAGMA table_info(comment_notice_delivery)")}
            for name,kind in (("target","TEXT"),("event_time","REAL"),("finished_at","REAL"),("elapsed_ms","INTEGER"),("attempts","INTEGER NOT NULL DEFAULT 1"),("next_attempt","INTEGER")):
                if name not in columns:
                    db.execute("ALTER TABLE comment_notice_delivery ADD COLUMN "+name+" "+kind)
            db.execute("CREATE INDEX IF NOT EXISTS comment_notice_stamp ON comment_notice_delivery(stamp DESC)")
            db.execute("CREATE TABLE IF NOT EXISTS comment_notice_route_pause(route_id TEXT PRIMARY KEY,due INTEGER NOT NULL)")
        self.route_offset=0

    def history(self):
        with closing(self.connect()) as db:
            db.row_factory=sqlite3.Row
            rows=[dict(r) for r in db.execute("""SELECT target,platform,account_id,event_time,stamp,finished_at,elapsed_ms,state,attempts,next_attempt
                FROM comment_notice_delivery ORDER BY stamp DESC,rowid DESC LIMIT 100""")]
            totals=dict(db.execute("SELECT state,COUNT(*) FROM comment_notice_delivery GROUP BY state").fetchall())
        for row in rows:
            event=row["event_time"]
            row["delay_seconds"]=max(0,round((row["finished_at"] or row["stamp"])-event)) if event is not None else None
        return {"rows":rows,"sent":totals.get("sent",0),"uncertain":totals.get("uncertain",0),"retry":totals.get("retry",0),"failed":totals.get("failed",0)}

    def connect(self):
        return sqlite3.connect(self.path,timeout=5)

    def tick(self,wb):
        """Return whether the bounded batch budget was exhausted."""
        if wb.stop_event.is_set() or not wb.source.is_file():
            return
        routes=wb.notifications.comment_routes()
        if not routes:
            return
        now=time.time()
        budget=5
        with closing(self.connect()) as db,db:
            # Only comments newer than the last hour are eligible; retain
            # claims longer than that horizon to prevent replay.
            db.execute("DELETE FROM comment_notice_delivery WHERE stamp<?",(now-7*86400,))
            db.execute("DELETE FROM comment_notice_route_pause WHERE due<=?",(now,))
            db.execute("UPDATE comment_notice_delivery SET state='failed',next_attempt=NULL WHERE state='retry' AND event_time<=?",(now-3600,))
        ordered=list(routes.items())
        start=self.route_offset%len(ordered)
        self.route_offset=(start+1)%len(ordered)
        for name,route in ordered[start:]+ordered[:start]:
            if not budget or wb.stop_event.is_set():
                return not budget
            route_id=route.get("comment_route_id")
            enabled_at=route.get("comment_enabled_at")
            if not route_id or type(enabled_at) not in (int,float):
                continue
            platform=route.get("platform","")
            account=route.get("account","")
            if platform not in ("","douyin","xhs","shipinhao"):
                continue
            with closing(sqlite3.connect(wb.source.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                db.row_factory=sqlite3.Row
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('accountwork','douyinaccount','commentrecord')")}
                if len(tables)!=3:
                    return
                db.execute("ATTACH DATABASE ? AS mh",(self.path.resolve().as_uri()+"?mode=ro",))
                if db.execute("SELECT 1 FROM mh.comment_notice_route_pause WHERE route_id=? AND due>?",(route_id,now)).fetchone():
                    continue
                # Exact message-centre comments are deliverable before a work
                # scan. Shares, mentions, counts and ambiguous owners never
                # create claims. Both paths claim the same owned comment.
                native=[]
                columns={r[1] for r in db.execute("PRAGMA mh.table_info(interaction_event)")}
                if {"comment_id","handled_at"}<=columns:
                    enabled=db.execute("SELECT enabled FROM mh.interaction_config WHERE id=1").fetchone()
                    if enabled and enabled[0]:
                        native=[dict(r) for r in db.execute("""SELECT w.platform,w.account_id,w.item_id,w.account_name,w.title,
                            e.comment_id,e.body AS text,e.actor AS user_nickname,e.event_time AS create_time,e.rowid AS source_id,'native' AS origin
                            FROM ("""+WORK_SQL+""" AND a.status='active') w JOIN mh.interaction_event e
                            ON e.platform=w.platform AND e.account_id=w.account_id AND e.note_id=w.item_id
                            WHERE """ + NATIVE_COMMENT + """
                            AND e.handled_at IS NULL AND e.event_time>=? AND e.event_time<=?
                            AND (?='' OR CAST(w.account_id AS TEXT)=?)
                            AND NOT EXISTS (SELECT 1 FROM mh.comment_notice_delivery d
                                WHERE d.route_id=? AND d.platform=w.platform AND d.account_id=w.account_id
                                AND d.item_id=w.item_id AND d.comment_id=e.comment_id
                                AND NOT (d.state='retry' AND d.attempts<3 AND d.next_attempt<=?))
                            AND NOT EXISTS (SELECT 1 FROM mh.comment_inbox_handled h
                                WHERE h.platform=w.platform AND h.account_id=w.account_id
                                AND h.item_id=w.item_id AND h.comment_id=e.comment_id)
                            ORDER BY e.event_time,e.rowid LIMIT 20""",
                            (platform,platform,max(now-3600,enabled_at),now,account,account,route_id,now))]
                rows=[dict(r) for r in db.execute("""WITH eligible AS (
                    SELECT w.platform,w.account_id,w.item_id,w.account_name,w.title,
                    c.comment_id,c.text,c.user_nickname,c.create_time,c.id AS source_id,
                    ROW_NUMBER() OVER (PARTITION BY w.platform,w.account_id,w.item_id,c.comment_id
                                       ORDER BY c.create_time DESC,c.id DESC) AS rn
                    FROM ("""+WORK_SQL+""" AND a.status='active'
                        AND w.platform IN ('douyin','xhs','shipinhao')) w JOIN commentrecord c
                    ON c.watch_id=0 AND c.platform=w.platform AND c.aweme_id=w.item_id
                    WHERE c.comment_id<>'' AND c.create_time>=? AND c.create_time<=?
                    AND (?='' OR CAST(w.account_id AS TEXT)=?)
                    AND NOT EXISTS (SELECT 1 FROM mh.comment_notice_delivery d
                        WHERE d.route_id=? AND d.platform=w.platform AND d.account_id=w.account_id
                        AND d.item_id=w.item_id AND d.comment_id=c.comment_id
                        AND NOT (d.state='retry' AND d.attempts<3 AND d.next_attempt<=?))
                    AND NOT EXISTS (SELECT 1 FROM mh.comment_inbox_handled h
                        WHERE h.platform=w.platform AND h.account_id=w.account_id
                        AND h.item_id=w.item_id AND h.comment_id=c.comment_id)
                    ) SELECT * FROM eligible WHERE rn=1
                    ORDER BY create_time,source_id LIMIT 20""",
                    (platform,platform,max(now-3600,enabled_at),now,account,account,route_id,now))]
            # Native rows take priority; claim keys are identical, including
            # when the same comment has already been fetched historically.
            for c in native+rows:
                if not budget or wb.stop_event.is_set():
                    return not budget
                target=wb.notifications.comment_target(name,route_id)
                if target is None:
                    break
                with webhook_gate.reserve(self.path,target) as allowed:
                    if not allowed:
                        break
                    key=(route_id,c["platform"],c["account_id"],c["item_id"],c["comment_id"])
                    with closing(self.connect()) as db,db:
                        db.execute("BEGIN IMMEDIATE")
                        if c.get("origin")=="native" and not db.execute("""SELECT 1 FROM interaction_config cfg
                                JOIN interaction_event e ON e.rowid=? WHERE cfg.id=1 AND cfg.enabled=1
                                AND e.platform=? AND e.account_id=? AND e.note_id=? AND e.comment_id=?
                                AND e.category='mentions' AND e.handled_at IS NULL AND e.event_time=?
                                AND e.body=? AND e.actor=? AND (e.platform='xhs' OR e.title='评论')""",
                                (c["source_id"],*key[1:],c["create_time"],c["text"],c["user_nickname"])).fetchone():
                            continue
                        if {"comment_id","handled_at"}<=columns and db.execute("""SELECT 1 FROM interaction_event
                            WHERE platform=? AND account_id=? AND note_id=? AND comment_id=? AND handled_at IS NOT NULL LIMIT 1""",key[1:]).fetchone():
                            continue
                        if comment_removed(db,key[1:]):
                            continue
                        claimed=db.execute("""INSERT INTO comment_notice_delivery
                            (route_id,platform,account_id,item_id,comment_id,stamp,state,target,event_time,attempts)
                            SELECT ?,?,?,?,?,?,?,?,?,1 WHERE NOT EXISTS
                            (SELECT 1 FROM comment_inbox_handled WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?)
                            ON CONFLICT(route_id,platform,account_id,item_id,comment_id) DO UPDATE SET
                            state='uncertain',attempts=comment_notice_delivery.attempts+1,next_attempt=NULL
                            WHERE comment_notice_delivery.state='retry' AND comment_notice_delivery.attempts<3
                            AND comment_notice_delivery.next_attempt<=?""",
                            (*key,time.time(),"uncertain",name,c["create_time"],*key[1:],now)).rowcount
                        attempt=db.execute("SELECT attempts FROM comment_notice_delivery WHERE route_id=? AND platform=? AND account_id=? AND item_id=? AND comment_id=?",key).fetchone()[0] if claimed else 0
                    if not claimed:
                        continue
                    budget-=1
                    message=("MediaHub 新评论提醒\n平台："+PLATFORM_NAMES[c["platform"]]+
                             "\n账号："+str(c["account_name"])[:100]+
                             "\n作品："+str(c["title"] or c["item_id"])[:160]+
                             "\n评论人："+str(c["user_nickname"] or "未知评论人")[:100]+
                             "\n时间（北京时间）："+beijing_time(c["create_time"])+
                             "\n评论内容：\n"+str(c["text"] or "非文本评论")[:1000])
                    started=time.monotonic()
                    state="uncertain"
                    incident=None
                    retry_due=None
                    try:
                        deliver(target,message)
                        state="sent"
                    except Exception as exc:
                        retry_due=InteractionProbe.retry_due(exc,attempt,int(time.time()))
                        if retry_due is not None:
                            state="retry" if attempt<3 and retry_due<c["create_time"]+3600 else "failed"
                        detail=record(wb.logger,exc,"作品评论","平台限流" if retry_due is not None else "通知发送结果未确认",
                                      platform=c["platform"],account=str(c["account_id"]),stage="comment_delivery")
                        incident=detail.get("incident")
                    finally:
                        elapsed=round((time.monotonic()-started)*1000)
                        event_time=c.get("create_time")
                        delay=max(0,round(time.time()-event_time)) if type(event_time) in (int,float) else None
                        task_detail(wb.logger,"comment_delivery","finished",platform=c["platform"],account_id=c["account_id"],source=c.get("origin","collection"),incident=incident,state="deferred" if state=="retry" else state,elapsed_ms=elapsed,delay_seconds=delay,next_due=retry_due)
                        with closing(self.connect()) as db,db:
                            db.execute("""UPDATE comment_notice_delivery SET state=?,finished_at=?,elapsed_ms=?,next_attempt=?
                                WHERE route_id=? AND platform=? AND account_id=? AND item_id=? AND comment_id=?""",
                                (state,time.time(),elapsed,retry_due if state=="retry" else None,*key))
                            if retry_due is not None:
                                webhook_gate.defer(db,target,retry_due)
                                db.execute("INSERT INTO comment_notice_route_pause VALUES(?,?) ON CONFLICT(route_id) DO UPDATE SET due=MAX(due,excluded.due)",(route_id,retry_due))
                    if retry_due is not None:
                        break
        return not budget
