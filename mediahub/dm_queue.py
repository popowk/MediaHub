"""Opt-in DM notices; only source references, never message text, persist in the queue."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from urllib.error import HTTPError

from .message_display import display_message
from .contact_details import clean_nickname, nickname_sql, phone_details
from .metrics import PLATFORMS
from .notifications import deliver, beijing_time, account_display, PLATFORM_NAMES, provider_name
from .diagnostics import describe, display, service_host
from .interaction_probe import InteractionProbe
from . import webhook_gate


MERGE_SECONDS=10
MAX_MERGED_MESSAGES=20
# Historical sync is not a real-time notification. Allow ordinary guarded
# five-minute polling and transient reconnects without replaying old chats.
MAX_NOTICE_AGE=15*60
# Exact standalone forms of the observed Douyin Blue V service prompt.
# Never use a substring match: customer feedback can quote the template.
DOUYIN_RATING_NOTICES=("诚邀您评价本次服务（匿名）","诚邀您评价本次服务(匿名)")
NOTICE_EDGE_WHITESPACE=" \t\r\n\u3000"


def conversation_identity(row):
    return hashlib.sha256(json.dumps([row["platform"],row["account_id"],row["conv_id"]],
                                    ensure_ascii=False).encode()).hexdigest()


def message_identity(row):
    return hashlib.sha256(json.dumps(
        [row["platform"],row["account_id"],row["conv_id"],row["msg_id"]],
        ensure_ascii=False).encode()).hexdigest()


def source_candidates(db, queued):
    """Try the original primary key first; stream scoped fallback on rewrites."""
    columns="platform,account_id,conv_id,msg_id,create_time,direction,text"
    source_id=queued["source_id"]
    if source_id is not None:
        item=db.execute(f"SELECT {columns} FROM dmmessage WHERE id=?",
                        (source_id,)).fetchone()
        if item is not None:
            yield item
    # The caller verifies the full stable identity before using any content.
    # No arbitrary 200-row cutoff: a burst of same-second messages must not
    # hide the correct rewritten row. Stream rather than materialize results.
    yield from db.execute(f"""SELECT {columns} FROM dmmessage
        WHERE platform=? AND CAST(account_id AS TEXT)=? AND create_time=?
        AND direction='in' AND (? IS NULL OR id<>?) ORDER BY id""",
        (queued["platform"],queued["account"],queued["event_time"],source_id,source_id))


def _pending_customer(peer):
    return "抖音用户（尾号 "+peer[-4:]+"，昵称待同步）" if len(peer)>4 else "未知客户"


def _direct_customer(db,item):
    """Use the signed-in participant and a consistent, account-owned peer."""
    from .douyin_realtime_patch import direct_peer,douyin_profile_name
    account,conv=item["account_id"],item["conv_id"]
    own=db.execute("SELECT uid FROM douyinaccount WHERE id=? AND platform='douyin' AND status='active'",
                   (account,)).fetchone()
    peer=direct_peer(conv,own[0]) if own else ""
    if not peer:
        return "未知客户","unverified","",""
    pending=_pending_customer(peer)
    sec=""
    try:
        rows=db.execute("""SELECT peer_uid,peer_sec_uid,peer_nickname FROM dmconversation
            WHERE platform='douyin' AND account_id=? AND conv_id=? LIMIT 2""",(account,conv)).fetchall()
        if len(rows)>1 or (rows and rows[0][0] and str(rows[0][0])!=peer):
            return pending,"conflict",peer,sec
        # A partially populated current row still constrains any borrowed name.
        # Its own label needs a confirmed numeric UID. A nonempty secure ID alone
        # cannot establish which of the two conversation participants it names.
        sec=(rows[0][1] or "") if rows else ""
        direct=douyin_profile_name(rows[0][2]) if rows and str(rows[0][0] or "")==peer else ""
        names=set()
        secure_bound=False
        for table,field,uid,secure in (("dmconversation","peer_nickname","peer_uid","peer_sec_uid"),
                                       ("followedge","nickname","uid","sec_uid")):
            if table=="followedge" and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followedge'").fetchone():
                continue
            for label,observed_sec in db.execute(f"""SELECT DISTINCT {field},{secure} FROM {table}
                    WHERE platform='douyin' AND account_id=? AND {uid}=?""",(account,peer)):
                if observed_sec:
                    if sec and observed_sec!=sec:
                        return pending,"conflict",peer,sec
                    sec=observed_sec
                    secure_bound=True
                if name:=douyin_profile_name(label):
                    names.add(name)
        if direct:
            return direct,"conversation",peer,sec
        if len(names)>1:
            return pending,"conflict",peer,sec
        if names:
            return names.pop(),"linked",peer,sec
        if sec and secure_bound:
            names={douyin_profile_name(r[0]) for r in db.execute("""SELECT c.user_nickname FROM commentrecord c
                JOIN accountwork w ON w.platform=c.platform AND w.item_id=c.aweme_id
                WHERE c.platform='douyin' AND c.watch_id=0 AND w.account_id=? AND c.user_sec_uid=?
                AND NOT EXISTS (SELECT 1 FROM accountwork a WHERE a.platform=w.platform AND a.item_id=w.item_id
                                AND a.account_id<>w.account_id)""",(account,sec))}-{""}
            if len(names)>1:
                return pending,"conflict",peer,sec
            if names:
                return names.pop(),"linked",peer,sec
    except sqlite3.Error:
        pass
    return pending,"pending",peer,sec


def douyin_customer(db,item):
    customer,_,peer,_=_direct_customer(db,item)
    return customer if peer and customer!="未知客户" else ""


def _conversation_customer(db,item):
    platform,account,conv=item["platform"],item["account_id"],item["conv_id"]
    if platform=="douyin":
        if isinstance(conv,str) and conv.startswith("0:"):
            return _direct_customer(db,item)
        # Old opaque threads may already contain a name on their exact local row.
        # Without a participant pair, do not infer a name from other rows.
        matches=db.execute("""SELECT peer_nickname FROM dmconversation WHERE platform=?
            AND account_id=? AND conv_id=? LIMIT 2""",(platform,account,conv)).fetchall()
        from .douyin_realtime_patch import douyin_profile_name
        name=douyin_profile_name(matches[0][0]) if len(matches)==1 else ""
        return (name,"conversation","","") if name else ("未知客户","missing","","")

    row=db.execute("""SELECT peer_nickname FROM dmconversation WHERE platform=?
        AND account_id=? AND conv_id=? ORDER BY id DESC LIMIT 1""",(platform,account,conv)).fetchone()
    name=clean_nickname(row[0]) if row else ""
    if name:
        return name,"conversation","",""
    has_follow=bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followedge'").fetchone())
    row=db.execute(f"""SELECT {nickname_sql(follow=has_follow)} FROM dmconversation c
        WHERE c.platform=? AND c.account_id=? AND c.conv_id=? ORDER BY c.id DESC LIMIT 1""",
        (platform,account,conv)).fetchone()
    name=clean_nickname(row[0]) if row else ""
    return (name,"linked","","") if name else ("未知客户","missing","","")


@dataclass(frozen=True)
class _NoticeMember:
    body: str
    customer: str
    lookup: str
    conversation_key: str
    peer: str
    secure_peer: str


def _notice_member(source, queued):
    platform,account=queued["platform"],queued["account"]
    customer,lookup,peer,secure="未知客户","unverified","",""
    key=""
    body="正文暂不可用，请前往账号后台查看"
    phones=[]
    if source:
        try:
            with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
                db.row_factory=sqlite3.Row
                selected=None
                text=None
                with closing(source_candidates(db,queued)) as candidates:
                    for item in candidates:
                        if (item["direction"]=="in" and item["platform"]==platform
                                and str(item["account_id"])==account and item["create_time"]==queued["event_time"]
                                and message_identity(item)==queued["event_id"]):
                            candidate=display_message(platform,item["text"])
                            if selected is None:
                                selected=item
                            if isinstance(candidate,str) and candidate.strip():
                                selected=item
                                text=candidate
                                break
                if selected is not None:
                    key=conversation_identity(selected)
                    lookup="missing"
                    if text is not None:
                        phones=phone_details(text)
                        body=text[:3000]+("\n[内容过长，剩余内容请在平台查看]" if len(text)>3000 else "")
                    else:
                        body="非文本消息或平台未返回正文，请前往账号后台查看"
                    try:
                        customer,lookup,peer,secure=_conversation_customer(db,selected)
                    except sqlite3.Error:
                        # Old or incomplete schemas can still deliver verified message text.
                        pass
        except (OSError,sqlite3.OperationalError):
            raise
        except (sqlite3.Error,ValueError,TypeError):
            pass
    if phones:
        body+="\n手机号归属地（号段）："+"；".join(p["number"]+" · "+(p["region"] or "未知") for p in phones)
    return _NoticeMember(body,customer,lookup,key,peer,secure)


def _notice_heading(source,row,customer):
    platform,account=row["platform"],row["account"]
    name=account_display(source,platform,account) if source else "未知账号"
    return ("MediaHub 新私信提醒\n平台："+PLATFORM_NAMES.get(platform,platform)
            +"\n账号："+name+"\n客户："+customer+"\n时间（北京时间）："+beijing_time(row["event_time"]))


def _nickname_log(account,members,**fields):
    try:
        import logging
        from .diagnostics import task_detail
        task_detail(logging.getLogger("mediahub.workbench"),"dm_delivery","dispatch",
                    platform="douyin",account_id=int(account),nickname_members=members,**fields)
    except Exception:
        pass  # Optional local diagnostics must never interrupt delivery.


def _event_timing(event,queued_at):
    if (isinstance(event,str) and len(event)==64 and all(c in "0123456789abcdef" for c in event)
            and type(queued_at) is int and 0<queued_at<=10**12):
        return {"trace":event[:16],"queued_at":queued_at}


def _report_render(rows,status):
    if rows[0]["platform"]!="douyin":
        return
    account=rows[0]["account"]
    members=[]
    if len(rows)<=MAX_MERGED_MESSAGES and all(row["platform"]=="douyin" and row["account"]==account
            and "queued_at" in row.keys() for row in rows):
        timings=[_event_timing(row["event_id"],row["queued_at"]) for row in rows]
        if all(timings):
            members=timings
    _nickname_log(account,members,nickname_status=status,nickname_rendered_ms=time.time_ns()//1_000_000)


def dm_message(source, queued, *, report=True):
    member=_notice_member(source,queued)
    message=_notice_heading(source,queued,member.customer)+"\n私信内容：\n"+member.body
    if report:
        _report_render([queued],member.lookup)
    return message


def _merged_customer(rows,members):
    first=members[0]
    if rows[0]["platform"]!="douyin" or (first.conversation_key and not first.peer):
        return first.customer,first.lookup
    key=rows[0]["conversation_key"]
    account=rows[0]["account"]
    if not key or any((row["platform"],row["account"],row["conversation_key"])!=("douyin",account,key)
                      for row in rows):
        return _pending_customer(first.peer),"conflict"
    peers={member.peer for member in members if member.peer}
    if len(peers)!=1 or any(member.conversation_key and
            (member.conversation_key!=key or not member.peer) for member in members):
        return (_pending_customer(first.peer),"conflict") if peers else (first.customer,first.lookup)
    pending=_pending_customer(peers.pop())
    secure_peers={member.secure_peer for member in members if member.secure_peer}
    names={member.customer:member.lookup for member in members if member.lookup in ("conversation","linked")}
    if len(names)>1 or len(secure_peers)>1 or any(member.lookup=="conflict" for member in members):
        return pending,"conflict"
    return next(iter(names.items())) if names else (pending,"pending")


def merged_message(source, rows):
    if len(rows)==1:
        return dm_message(source,rows[0])
    members=[_notice_member(source,row) for row in rows]
    customer,status=_merged_customer(rows,members)
    heading=_notice_heading(source,rows[0],customer)
    bodies=[]
    allowance=min(3000,3000//len(rows))
    for row,member in zip(rows,members):
        body=member.body
        if len(body)>allowance:
            body=body[:allowance]+"…[剩余内容请在平台查看]"
        bodies.append(beijing_time(row["event_time"])[11:]+"  "+body)
    message=heading+"\n合并消息："+str(len(rows))+" 条\n私信内容：\n"+"\n".join(bodies)
    _report_render(rows,status)
    return message


def scan_signature(source, routes):
    """Cheap local change hint, not a replacement for bounded reconciliation."""
    try:
        path=source.resolve()
        files=[]
        for candidate in (path,Path(str(path)+"-wal"),Path(str(path)+"-journal")):
            try:
                stat=candidate.stat()
                files.append((stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns))
            except FileNotFoundError:
                if candidate==path:
                    return None
                files.append(None)
        scope=tuple(sorted((name,r["route_id"],r["enabled_at"],r["platform"],r["account"]) for name,r in routes.items()))
        return (str(path),tuple(files),scope)
    except (OSError,ValueError,TypeError):
        return None


class DMQueue:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._last_scan_signature=None
        self._last_scan_at=0.0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            webhook_gate.initialize(db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dm_delivery (
                    route_id TEXT NOT NULL, event_id TEXT NOT NULL, target TEXT NOT NULL,
                    platform TEXT NOT NULL, account TEXT NOT NULL, event_time INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    due_at INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(route_id,event_id)
                );
                CREATE INDEX IF NOT EXISTS dm_due ON dm_delivery(status,due_at);
                CREATE INDEX IF NOT EXISTS dm_event_fifo ON dm_delivery(event_time);
                DROP INDEX IF EXISTS dm_event_time;
                CREATE INDEX IF NOT EXISTS dm_pending_route_order ON dm_delivery(route_id,event_time) WHERE status='pending';
                CREATE TABLE IF NOT EXISTS dm_route_pause (route_id TEXT PRIMARY KEY,due INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS dm_inbox_seen (
                    event_id TEXT PRIMARY KEY, event_time INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dm_cursor (
                    route_id TEXT PRIMARY KEY, last_id INTEGER NOT NULL
                );
            """)
            # Do not turn past deliveries into new unread alerts on upgrade.
            db.execute("INSERT OR IGNORE INTO dm_inbox_seen VALUES('baseline',?)",(int(time.time()),))
            columns={r[1] for r in db.execute("PRAGMA table_info(dm_delivery)")}
            for column in ("source_id","queued_at","sent_at","send_started_at","send_elapsed_ms"):
                if column not in columns:
                    db.execute(f"ALTER TABLE dm_delivery ADD COLUMN {column} INTEGER")
            for column in ("conversation_key","batch_id"):
                if column not in columns:
                    db.execute(f"ALTER TABLE dm_delivery ADD COLUMN {column} TEXT")
            db.execute("""CREATE INDEX IF NOT EXISTS dm_merge_open
                ON dm_delivery(route_id,conversation_key,due_at)
                WHERE status='pending' AND attempts=0 AND batch_id IS NOT NULL""")
            db.execute("""CREATE INDEX IF NOT EXISTS dm_merge_members
                ON dm_delivery(route_id,batch_id) WHERE batch_id IS NOT NULL""")
            # An interrupted send might have reached the robot: do not repeat blindly.
            db.execute("UPDATE dm_delivery SET status='uncertain', reason='InterruptedSend' WHERE status='sending'")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def list(self, limit=100):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT target,platform,account,event_time,status,attempts,reason,queued_at,sent_at,send_started_at,send_elapsed_ms FROM dm_delivery "
                "ORDER BY event_time DESC,rowid DESC LIMIT ?", (min(200,max(1,int(limit))),))]

    def next_delivery_wait(self, maximum=5.0):
        """Wake at a future merge/retry deadline, without spinning on ready rows."""
        now=time.time()
        with closing(self.connect()) as db:
            row=db.execute("""SELECT MIN(due_at) FROM dm_delivery
                WHERE status='pending' AND due_at>?""",(now,)).fetchone()
        due=row[0]
        return maximum if due is None else max(0.25,min(maximum,due-time.time()))

    def health(self):
        """Aggregate every outstanding delivery, not only recent log rows."""
        now=int(time.time())
        with closing(self.connect()) as db:
            row=db.execute("""SELECT
                COUNT(CASE WHEN status='pending' THEN 1 END) AS pending,
                COUNT(CASE WHEN status='sending' THEN 1 END) AS sending,
                COUNT(CASE WHEN status='pending' AND due_at<=? THEN 1 END) AS ready,
                MIN(CASE WHEN status='pending' AND due_at<=? THEN queued_at END) AS oldest_ready,
                MIN(CASE WHEN status='pending' AND due_at>? THEN due_at END) AS next_retry
                FROM dm_delivery WHERE status IN ('pending','sending')""",
                (now,now,now)).fetchone()
        oldest=row["oldest_ready"]
        return {"pending":row["pending"],"sending":row["sending"],"ready":row["ready"],
                "retry_waiting":row["pending"]-row["ready"],
                "oldest_ready_seconds":max(0,now-oldest) if oldest is not None else None,
                "next_retry":row["next_retry"]}

    def scan(self, source: Path, notifications, *, skip_unchanged=False, merge_window=0):
        routes = notifications.routes()
        if not routes or not source.is_file():
            self._last_scan_signature=None
            return 0
        signature=scan_signature(source,routes) if skip_unchanged else None
        scan_at=time.monotonic()
        if signature is not None and signature==self._last_scan_signature and scan_at-self._last_scan_at<30:
            return 0
        # Record the signature only after a complete scan; changes during a
        # scan are detected on the next pass, and a full cursor batch must drain.
        self._last_scan_signature=None
        complete=True
        added = 0
        queued_contacts={}
        now=int(time.time())
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True,timeout=15)) as src:
            src.row_factory = sqlite3.Row
            if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dmmessage'").fetchone():
                return 0
            # The newest 2000 rows for the earliest active cutoff contain
            # every later cutoff's newest 2000 rows as a prefix/subset.
            # Share that read, and ordinary cursor reads for equal cursors,
            # without sharing per-route activation or delivery identities.
            columns="id,platform,account_id,conv_id,msg_id,create_time,direction"
            notice_args=()
            if any(c[1]=="text" for c in src.execute("PRAGMA table_info(dmmessage)")):
                columns+=",CASE WHEN platform='douyin' AND direction='in' THEN trim(text, ?) IN (?,?) ELSE 0 END AS rating_notice"
                notice_args=(NOTICE_EDGE_WHITESPACE,*DOUYIN_RATING_NOTICES)
            else:
                columns+=",0 AS rating_notice"
            cutoff=max(min(r["enabled_at"] for r in routes.values()),now-MAX_NOTICE_AGE)
            recent=src.execute(f"""SELECT {columns} FROM dmmessage
                WHERE create_time>? AND direction='in' ORDER BY create_time DESC,id DESC LIMIT 2000""",
                (*notice_args,cutoff)).fetchall()
            cursor_rows={}
            identities={}
            with closing(self.connect()) as db, db:
                # At most twenty configured destinations. Read their cursor
                # identities together instead of issuing one query per route.
                route_ids=list(dict.fromkeys(r["route_id"] for r in routes.values()))
                marks=",".join("?" for _ in route_ids)
                cursors=dict(db.execute(f"SELECT route_id,last_id FROM dm_cursor WHERE route_id IN ({marks})",route_ids))
                for name, route in routes.items():
                    route_id = route["route_id"]
                    cursor = cursors.get(route_id)
                    # Start at zero to include messages synced after explicit activation,
                    # but only if their platform timestamp is newer than activation.
                    last_id = cursor if cursor is not None else 0
                    if last_id not in cursor_rows:
                        cursor_rows[last_id]=src.execute(
                            f"SELECT {columns} FROM dmmessage WHERE id>? ORDER BY id LIMIT 2000",(*notice_args,last_id)).fetchall()
                    previous_id=last_id
                    rows=cursor_rows[last_id]
                    if len(rows)>=2000:
                        complete=False
                    if rows:
                        last_id=rows[-1]["id"]
                    candidates={r["id"]:r for r in rows}
                    route_cutoff=max(route["enabled_at"],now-MAX_NOTICE_AGE)
                    candidates.update({r["id"]:r for r in recent
                                       if isinstance(r["create_time"],int) and r["create_time"]>route_cutoff})
                    pending={}
                    for r in sorted(candidates.values(),key=lambda r:r["id"]):
                        if (r["direction"] != "in" or r["platform"] not in PLATFORMS or r["rating_notice"]
                            or not r["msg_id"] or not r["conv_id"] or r["account_id"] is None
                            or not isinstance(r["create_time"], int)
                            or not route["enabled_at"] < r["create_time"] <= now+300
                            or r["create_time"] <= now-MAX_NOTICE_AGE
                            or (route["platform"] and route["platform"] != r["platform"])
                            or (route["account"] and route["account"] != str(r["account_id"]))):
                            continue
                        # Douyin's last:<conversation> row is a mutable
                        # summary, not a unique message. Wait for a real message
                        # ID to avoid notifying twice or losing subsequent DMs.
                        if not str(r["msg_id"]).strip() or str(r["msg_id"]).startswith("last:"):
                            continue
                        identity=(r["platform"],r["account_id"],r["conv_id"],r["msg_id"])
                        if identity not in identities:
                            identities[identity]=message_identity(r)
                        event_id=identities[identity]
                        # Preserve the first source reference for each stable ID.
                        pending.setdefault(event_id,(route_id,event_id,name,r["platform"],
                                                      str(r["account_id"]),r["create_time"],r["id"],now,conversation_identity(r)))
                    # Reconciliation often sees the same recent messages. Read
                    # existing IDs in bounded batches before attempting writes.
                    # Keep INSERT OR IGNORE for concurrent scans.
                    events=list(pending)
                    for start in range(0,len(events),500):
                        batch=events[start:start+500]
                        marks=",".join("?" for _ in batch)
                        existing={r[0] for r in db.execute(
                            f"SELECT event_id FROM dm_delivery WHERE route_id=? AND event_id IN ({marks})",
                            (route_id,*batch))}
                        new=[pending[event_id] for event_id in batch if event_id not in existing]
                        if new:
                            if merge_window:
                                # Hold a write transaction across group selection
                                # and insertion; the sender cannot claim a group
                                # while a newly discovered member is joining it.
                                if not db.in_transaction:
                                    db.execute("BEGIN IMMEDIATE")
                                for item in new:
                                    inserted=self._insert_merged(db,item,min(MERGE_SECONDS,max(1,int(merge_window))))
                                    added+=inserted
                                    if inserted and item[3]=="douyin":
                                        queued_contacts.setdefault(item[4],{})[item[1]]=item[7]
                            else:
                                inserted=db.executemany(
                                    "INSERT OR IGNORE INTO dm_delivery "
                                    "(route_id,event_id,target,platform,account,event_time,source_id,queued_at,conversation_key) VALUES (?,?,?,?,?,?,?,?,?)",
                                    new).rowcount
                                added+=inserted
                                # A concurrent insert can make ownership of this batch ambiguous.
                                if inserted==len(new):
                                    for item in new:
                                        if item[3]=="douyin":
                                            queued_contacts.setdefault(item[4],{})[item[1]]=item[7]
                    if new_pause:=db.execute("SELECT due FROM dm_route_pause WHERE route_id=? AND due>?",(route_id,now)).fetchone():
                        if db.execute("SELECT 1 FROM dm_delivery WHERE route_id=? AND status='pending' AND due_at<? LIMIT 1",(route_id,new_pause[0])).fetchone():
                            db.execute("UPDATE dm_delivery SET due_at=? WHERE route_id=? AND status='pending' AND due_at<?",(new_pause[0],route_id,new_pause[0]))
                    if cursor is None or last_id!=previous_id:
                        db.execute("INSERT INTO dm_cursor VALUES (?,?) ON CONFLICT(route_id) "
                                   "DO UPDATE SET last_id=max(last_id,excluded.last_id)", (route_id,last_id))
        if queued_contacts:
            committed_ms=time.time_ns()//1_000_000
            for account,events in queued_contacts.items():
                timings=[_event_timing(event,stamp) for event,stamp in events.items()]
                for start in range(0,len(timings),MAX_MERGED_MESSAGES):
                    _nickname_log(account,timings[start:start+MAX_MERGED_MESSAGES],nickname_enqueued_ms=committed_ms)
        if complete and signature is not None:
            self._last_scan_signature=signature
            self._last_scan_at=scan_at
        return added

    @staticmethod
    def _insert_merged(db,item,window):
        route,event,_,platform,account,stamp,_,queued,conv=item
        # Merge by local arrival, not platform send timestamps. A guarded
        # backfill may discover several recent messages together. Each still
        # has its original event time and independently enforced freshness.
        now=int(time.time())
        group=db.execute("""SELECT batch_id,MIN(due_at) AS due
            FROM dm_delivery
            WHERE route_id=? AND conversation_key=? AND platform=? AND account=?
            AND status='pending' AND attempts=0 AND batch_id IS NOT NULL AND due_at>?
            GROUP BY batch_id
            HAVING COUNT(*)<? AND MIN(queued_at)>?
            ORDER BY due,batch_id LIMIT 1""",
            (route,conv,platform,account,now,MAX_MERGED_MESSAGES,now-window)).fetchone()
        batch,due=(group["batch_id"],group["due"]) if group else (event,now+window)
        return db.execute("""INSERT OR IGNORE INTO dm_delivery
            (route_id,event_id,target,platform,account,event_time,source_id,queued_at,conversation_key,batch_id,due_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(*item,batch,due)).rowcount

    def _ready_batches(self, notifications, limit, excluded=()):
        now = int(time.time())
        routes = notifications.routes()
        ids = [r["route_id"] for r in routes.values()]
        eligible = [r["route_id"] for r in routes.values() if r["url"] not in excluded]
        # Without a credential vault we cannot distinguish temporarily
        # unavailable routes from deleted routes. With no eligible routes,
        # there is no database work to do in this case.
        secure=notifications.secure_storage
        if not eligible and not secure:
            return {}
        with closing(self.connect()) as db, db:
            if secure:
                # Avoid entering a SQLite write transaction on every idle
                # delivery tick when no pending route needs cancellation.
                where="status='pending'"
                if ids:
                    where+=" AND route_id NOT IN ("+",".join("?" for _ in ids)+")"
                if db.execute(f"SELECT 1 FROM dm_delivery WHERE {where} LIMIT 1",ids).fetchone():
                    db.execute(f"UPDATE dm_delivery SET status='cancelled',reason='RouteDisabled' WHERE {where}",ids)
            if not eligible:
                return {}
            if limit<=0:
                return {}
            paused={r[0] for r in db.execute("SELECT route_id FROM dm_route_pause WHERE due>?",(now,))}
            candidates=[r for r in routes.values() if r["route_id"] in eligible and r["route_id"] not in paused]
            available=webhook_gate.available_routes(db,self.path,candidates,now)
            eligible=[route for route in eligible if route in available]
            if not eligible:
                return {}
            # Each route contributes at most limit rows. A compound SELECT
            # shares one read snapshot without an explicit idle transaction.
            # Pin the partial FIFO index: without statistics SQLite may choose
            # the due-date index and sort the entire eligible backlog.
            prefix="""SELECT rowid AS delivery_rowid, * FROM dm_delivery
                INDEXED BY dm_pending_route_order
                WHERE status='pending' AND route_id=? AND due_at<=?
                AND (batch_id IS NULL OR batch_id=event_id)
                ORDER BY event_time,rowid LIMIT ?"""
            parts=["SELECT * FROM ("+prefix+")" for _ in eligible]
            rows=db.execute(f"""WITH candidates AS ({" UNION ALL ".join(parts)}),
                ranked AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY route_id
                        ORDER BY event_time,delivery_rowid) AS route_rank FROM candidates)
                SELECT * FROM ranked ORDER BY route_rank,event_time,route_id LIMIT ?""",
                (*[value for route_id in eligible for value in (route_id,now,limit)],limit)).fetchall()
        if not rows:
            return {}
        # Group by the actual validated endpoint, not a user-visible alias.
        # Multiple rules targeting the same robot must stay serial. Never
        # persist or log the endpoint key; configuration is rechecked per send.
        endpoints={r["route_id"]:r["url"] for r in routes.values()}
        batches={}
        for row in rows:
            batches.setdefault(endpoints[row["route_id"]],[]).append(row)
        for batch in batches.values():
            batch.sort(key=lambda row:row["event_time"])
        return batches

    def drain(self, notifications, limit=10, source=None):
        batches=self._ready_batches(notifications,limit)
        if not batches:
            return 0
        if len(batches)==1:
            return self._drain_endpoint(notifications,next(iter(batches.values())),source)
        with ThreadPoolExecutor(max_workers=min(4,len(batches)),thread_name_prefix="dm-webhook") as pool:
            tasks=[pool.submit(self._drain_endpoint,notifications,batch,source)
                   for batch in batches.values()]
            return sum(task.result() for task in tasks)

    def drain_live(self, notifications, limit=10, source=None, stop_event=None):
        """Refill free endpoints while another is slow, within a bounded batch.

        The workbench still owns the global notification lock for the whole
        call. At most four endpoint workers and one message per endpoint are
        in flight. No new work is admitted after shutdown or the batch budget.
        """
        if limit<=0 or (stop_event is not None and stop_event.is_set()):
            return 0
        batches=self._ready_batches(notifications,limit)
        if not batches:
            return 0
        active={}
        blocked=set()
        admitted=0
        sent=0
        with ThreadPoolExecutor(max_workers=4,thread_name_prefix="dm-webhook") as pool:
            while True:
                if (admitted<limit and len(active)<4
                        and not (stop_event is not None and stop_event.is_set())):
                    for endpoint,rows in batches.items():
                        if admitted>=limit or len(active)>=4:
                            break
                        if endpoint in active or endpoint in blocked:
                            continue
                        active[endpoint]=pool.submit(self._drain_endpoint,notifications,rows[:1],source)
                        admitted+=1
                if not active:
                    break
                completed,_=wait(tuple(active.values()),timeout=1,return_when=FIRST_COMPLETED)
                for endpoint,future in list(active.items()):
                    if future in completed:
                        del active[endpoint]
                        count=future.result()
                        sent+=count
                        # Don't repeatedly admit an unavailable or failed
                        # endpoint in this batch; leave its normal retry policy.
                        if not count:
                            blocked.add(endpoint)
                if (admitted<limit and len(active)<4
                        and not (stop_event is not None and stop_event.is_set())):
                    batches=self._ready_batches(notifications,limit-admitted,set(active)|blocked)
                    if not active and not batches:
                        break
                else:
                    batches={}
        return sent

    def _drain_endpoint(self, notifications, rows, source):
        count = 0
        for r in rows:
            batch=r["batch_id"]
            key = (r["route_id"],batch or r["event_id"])
            predicate="route_id=? AND "+("batch_id=?" if batch else "event_id=?")
            target = notifications.route_target(r["target"],r["route_id"])
            if target is None:
                # No auto-delivery to a deleted/changed destination.
                # If the native vault is unavailable, preserve queued items until it returns.
                if not notifications.secure_storage:
                    continue
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE dm_delivery SET status='cancelled',reason='RouteDisabled' "
                               "WHERE "+predicate+" AND status='pending'",key)
                continue
            with webhook_gate.reserve(self.path,target) as allowed:
                if not allowed:
                    continue
                with closing(self.connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    members=db.execute("SELECT * FROM dm_delivery WHERE "+predicate+
                                       " AND status='pending' ORDER BY event_time,rowid",key).fetchall()
                    # Never send a partially ready group or a stale worker claim.
                    now=int(time.time())
                    if db.execute("SELECT 1 FROM dm_route_pause WHERE route_id=? AND due>?",(r["route_id"],now)).fetchone():
                        continue
                    if not members or any(m["due_at"]>now for m in members):
                        continue
                    cutoff=now-MAX_NOTICE_AGE
                    # Retain delivery identities as terminal records; do not
                    # delete them or re-notify them after a history rewrite.
                    expired=[m for m in members if m["event_time"]<=cutoff]
                    if expired:
                        db.execute("UPDATE dm_delivery SET status='expired',reason='历史消息超过15分钟，不再推送',due_at=0 "
                                   "WHERE "+predicate+" AND status='pending' AND event_time<=?",(*key,cutoff))
                        members=[m for m in members if m["event_time"]>cutoff]
                        if not members:
                            continue
                        # If the old representative expired, promote a surviving
                        # member so retry selection cannot lose the remaining group.
                        if batch and not any(m["event_id"]==batch for m in members):
                            batch=members[0]["event_id"]
                            db.execute("UPDATE dm_delivery SET batch_id=? WHERE "+predicate+" AND status='pending'",(batch,*key))
                            key=(r["route_id"],batch)
                    claimed = db.execute("UPDATE dm_delivery SET status='sending',attempts=attempts+1,send_started_at=NULL,send_elapsed_ms=NULL "
                                         "WHERE "+predicate+" AND status='pending'",key).rowcount
                if not claimed:
                    continue
                attempts = max(m["attempts"] for m in members)+1
                # Preparing a local message cannot have reached the remote robot.
                # Retry bounded local failures separately from ambiguous sends.
                try:
                    message = merged_message(source,members)
                except Exception as exc:
                    reason = display(describe(exc, "MediaHub", "准备私信提醒", platform=r["platform"], account=r["account"]))
                    status = "pending" if attempts < 4 else "failed"
                    due = int(time.time())+min(3600,60*2**(attempts-1)) if status=="pending" else 0
                    with closing(self.connect()) as db, db:
                        db.execute("UPDATE dm_delivery SET status=?,reason=?,due_at=? WHERE "+predicate+" AND status='sending'",
                                   (status,reason,due,*key))
                    continue
                status, reason, due = "sent","",0
                pause_until=None
                sent_at=None
                send_started_at=None
                send_elapsed_ms=None
                try:
                    send_started_at=int(time.time())
                    started=time.monotonic()
                    try:
                        deliver(target,message)
                    finally:
                        send_elapsed_ms=max(0,round((time.monotonic()-started)*1000))
                    sent_at=int(time.time())
                    count += len(members)
                except HTTPError as exc:
                    reason = display(describe(exc, provider_name(target), "发送私信提醒", host=service_host(target["url"]), platform=r["platform"], account=r["account"]))
                    if exc.code == 429:
                        pause_until=InteractionProbe.retry_due(exc,attempts,int(time.time()))
                        status,due=("pending",pause_until) if attempts<4 else ("failed",0)
                    else:
                        status = "uncertain" if exc.code>=500 else "failed"
                except Exception as exc:
                    status,reason = "uncertain",display(describe(exc, provider_name(target), "发送私信提醒", host=service_host(target["url"]), platform=r["platform"], account=r["account"]))
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE dm_delivery SET status=?,reason=?,due_at=?,sent_at=?,send_started_at=?,send_elapsed_ms=? WHERE "+predicate+" AND status='sending'",
                               (status,reason,due,sent_at,send_started_at,send_elapsed_ms,*key))
                    if pause_until is not None:
                        webhook_gate.defer(db,target,pause_until)
                        aliases={route["route_id"] for route in notifications.routes().values() if route["url"]==target["url"]}
                        aliases.add(r["route_id"])
                        db.execute("DELETE FROM dm_route_pause WHERE due<=?",(int(time.time()),))
                        db.executemany("INSERT INTO dm_route_pause VALUES(?,?) ON CONFLICT(route_id) DO UPDATE SET due=MAX(due,excluded.due)",[(route,pause_until) for route in aliases])
                        db.executemany("UPDATE dm_delivery SET due_at=MAX(due_at,?) WHERE route_id=? AND status='pending'",[(pause_until,route) for route in aliases])
                if pause_until is not None:
                    break
        return count
