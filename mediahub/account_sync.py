"""Default-on guarded account-work synchronization via CreatorHub task API."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timezone, timedelta
import math
import sqlite3
import logging
import re
import threading
import time
from pathlib import Path
from . import catalog
from .diagnostics import record, display, task_detail
from .xhs_traffic_status import LIST_STATUS, DETAIL_STATUS

HOURS=(1,3,6,12,24)
DEFAULT_HOURS=1
FOLLOW_SECONDS=90
PROGRESS_SECONDS=4
# Leave a quiet period on both sides of automatic, browser-heavy reads.
VIDEO_COMMENT_GAP=120
NOTICE_GAP=45
# Exact preflight messages from guarded_read_pair, never arbitrary task text.
WORK_PACING={"尚未达到该操作最小间隔":"kind_gap","账号操作节奏等待中":"operation_pacing"}
AUTO_PLATFORMS={"douyin","xhs","kuaishou","shipinhao","tiktok"}
ACTIVE={"queued","running","waiting_user","blocked","waiting","paused"}
TERMINAL={"completed","failed","skipped","canceled"}

def ks_business_code(task):
    error=task.get("error")
    if isinstance(error,str):
        found=re.search(r"ks_(?:rest|graphql)_business:code=(-?[0-9]{1,6})(?=$|[（(\s])",error[:2000])
        if found:
            return int(found[1])
    return None

def failure_reason(task,platform):
    # Return fixed descriptions only; upstream errors may contain URLs or secrets.
    raw=task.get("error")
    error=raw.lower()[:2000] if isinstance(raw,str) else ""
    if platform=="kuaishou":
        from .ks_work_feed import ERRORS
        for code,label in ERRORS.items():
            if code in error:
                return label
    if "missing_uid" in error or "缺自身 uid" in error or "刷新资料" in error:
        if platform=="kuaishou":return "未取得快手创作者账号 ID，请在创作者中心刷新账号资料后重试"
        return "未取得本人主页 ID，请在 CreatorHub 刷新账号资料后重试"
    if "logged_out" in error or "登录态失效" in error or "登录态已失效" in error:
        return ("快手创作者平台登录态失效，请重新登录该账号的创作者平台"
                if platform=="kuaishou" else "平台读取登录态失效，请重新登录对应读取端")
    if "verification_required" in error or "验证码" in error or "验证" in error:
        return "平台要求安全验证，请在 CreatorHub 处理后重试"
    if "empty_feed" in error or "未拦截到作品数据" in error:
        return ("快手创作者平台未返回可识别的作品，请检查作品管理页"
                if platform=="kuaishou" else "作品接口未返回可识别的数据")
    if "rate_limit" in error or "风控" in error or "频率" in error:
        return "平台限流或风控，等待正常同步间隔后重试"
    if "timeout" in error or "超时" in error:
        return "作品读取超时，请检查浏览器、代理与网络"
    if "未抓到作品" in error or error in ("empty","no_data"):
        return ("未抓到快手作品，请检查创作者平台的作品管理页与登录状态"
                if platform=="kuaishou" else "未抓到作品，不能确认是空账号还是读取失败")
    if "代理" in error or "proxy" in error:
        return "账号代理或网络连接异常"
    if "浏览器" in error or "browser" in error:
        return "浏览器读取异常，请检查 CreatorHub 浏览器状态"
    return "上游作品同步失败，具体原因未能安全识别，请查看 CreatorHub 对应任务日志"

def work_failure_code(detail):
    from .ks_work_feed import ERRORS
    for code,label in ERRORS.items():
        if detail==label:return code
    for prefix,code in (
        ("未取得本人主页 ID","missing_identity"),
        ("未取得快手创作者账号 ID","missing_identity"),
        ("快手创作者平台登录态失效","auth_required"),
        ("平台读取登录态失效","auth_required"),
        ("平台要求安全验证","verification_required"),
        ("快手创作者平台未返回","empty_feed"),
        ("作品接口未返回","empty_feed"),
        ("平台限流或风控","rate_limited"),
        ("作品读取超时","timeout"),
        ("未抓到","empty_feed"),
        ("账号代理或网络","network_error"),
        ("浏览器读取异常","browser_error"),
    ):
        if detail.startswith(prefix):
            return code
    return "unknown"

def xhs_traffic_detail(value):
    if not isinstance(value,dict):
        return ""
    reason=value.get("reason")
    counts=[value.get(k) for k in ("notes","reads","impressions")]
    suffix=""
    if all(type(v) is int and 0<=v<=100000 for v in counts):
        suffix=f"；创作者中心 {counts[0]} 条笔记，阅读量 {counts[1]} 条，曝光量 {counts[2]} 条"
    expected,matched=value.get("expected_notes"),value.get("matched_notes")
    if type(expected) is int and type(matched) is int and 0<=matched<expected<=100000:
        if matched==0:
            suffix+=f"；笔记列表匹配 0/{expected}，本轮未核实新流量，历史阅读量不作清零处理"
        else:
            suffix+=f"；笔记列表仅匹配 {matched}/{expected} 条作品，流量为部分作品小计"
    if value.get("list_version")=="v2":
        suffix+="；已收到新版笔记列表响应"
    plays=value.get("plays")
    if type(plays) is int and 0<=plays<=100000:
        suffix+=f"；播放量 {plays} 条笔记"
    saved=value.get("saved_notes")
    if type(saved) is int and 0<=saved<=100000:
        suffix+=f"；流量快照已写入 {saved} 条笔记"
        read_count=value.get("saved_reads")
        read_total=value.get("saved_read_total")
        if (value.get("save_status")=="saved" and type(read_count) is int and 0<read_count<=saved
                and type(read_total) is int and 0<=read_total<10**21):
            suffix+=f"；本轮 {read_count} 篇笔记阅读小计 {read_total:,} 次"
    if value.get("save_status")=="failed":
        suffix+="；流量快照写入失败，作品同步成功不代表统计已保存"
    messages={
        "play_observed":"已取得明确播放量",
        "read_observed":"已取得观看或阅读量，平台未单独返回播放量",
        "exposure_only":"仅有曝光量，未取得阅读量",
        "no_read_fields":"笔记接口未返回可识别的阅读量字段",
        "creator_not_authorized":"未确认创作者中心读取授权",
        "creator_fetch_error":"创作者中心读取失败，请检查对应日志",
        "creator_no_notes":"创作者中心未返回笔记",
        "not_attempted":"未执行创作者中心阅读量读取",
    }
    for key,labels,http in (("list_status",LIST_STATUS,"list_http"),("detail_status",DETAIL_STATUS,"detail_http")):
        status=value.get(key)
        if isinstance(status,str) and status in labels:
            suffix+="；"+labels[status]
            code=value.get(http)
            if type(code) is int and 100<=code<=599:
                suffix+=f" ({code})"
    visible=value.get("visible_ids")
    if value.get("list_status")=="absent" and type(visible) is int and 0<=visible<=100000:
        suffix+=f"；页面匹配本人作品 {visible} 条；未发起额外详情请求"
    if reason=="creator_no_notes" and isinstance(value.get("list_status"),str) and value["list_status"] in LIST_STATUS:
        reason=None
    if not value.get("detail_status") and type(value.get("detail_explicit_counts")) is int and value["detail_explicit_counts"]>0:
        suffix+="；已取得数据中心实际累计指标"
    if not value.get("detail_status") and type(value.get("detail_empty_series")) is int and value["detail_empty_series"]>0:
        suffix+="；数据中心返回空统计数组（非零值）"
    if not value.get("detail_status") and type(value.get("detail_unmapped_series")) is int and value["detail_unmapped_series"]>0:
        suffix+="；数据中心返回未确认口径的统计序列"
    if value.get("source")=="creator_first":
        suffix+="；优先读取创作者后台"
    elif value.get("source")=="matched_live_profile":
        suffix+="；使用已登录浏览器，按本人作品ID匹配"
    return suffix+("；"+messages[reason] if isinstance(reason,str) and reason in messages else "")

def upstream_finish_ms(value):
    """The pinned progress hub reports its terminal timestamp as UTC ISO 8601."""
    if not isinstance(value,str) or not 10<=len(value)<=40:
        return None
    try:
        stamp=datetime.fromisoformat(value.replace("Z","+00:00"))
        return round(stamp.timestamp()*1000) if stamp.tzinfo is not None else None
    except (ValueError,OverflowError,OSError):
        return None

def tasks(port, *, on_snapshot=None, timeout=25):
    response=catalog.call(port,"/api/progress/tasks",method="GET",timeout=timeout)
    if not isinstance(response,dict) or not isinstance(response.get("tasks"),list):
        raise ValueError("invalid upstream progress response")
    if on_snapshot is not None:
        on_snapshot(response["tasks"])
    return {r["task_key"]:r for r in response["tasks"] if isinstance(r,dict)
            and r.get("category")=="works_sync" and isinstance(r.get("task_key"),str)}

class AccountSync:
    def __init__(self,path,*,source=None,port=None):
        self.source=source
        self.port=port
        self._policy_cache=(0,False,900)
        self.path=Path(path)
        self.lock=threading.RLock()
        self.comment_readers=set()
        self.notification_until={}
        self.background_comment=None
        self.progress_wake=threading.Event()
        self._following=None
        self._snapshot_retry=None
        with closing(self.connect()) as db,db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS account_sync_comment_gap(
                id INTEGER PRIMARY KEY CHECK(id=1),until REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS account_sync_plan(
                account_id INTEGER PRIMARY KEY, platform TEXT NOT NULL,
                hours INTEGER NOT NULL, enabled INTEGER NOT NULL, due REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS ks_creator_exclusions(
                account_id INTEGER PRIMARY KEY, pending INTEGER NOT NULL,
                unverified INTEGER NOT NULL, checked REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS account_sync_run(
                id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
                platform TEXT NOT NULL, trigger TEXT NOT NULL, started REAL NOT NULL,
                status TEXT NOT NULL, previous_start TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '', finished REAL, ui_ack_ms INTEGER);
            CREATE INDEX IF NOT EXISTS account_sync_plan_due
                ON account_sync_plan(due,account_id) WHERE enabled=1;
            CREATE INDEX IF NOT EXISTS account_sync_run_pending
                ON account_sync_run(status) WHERE status IN ('submitting','running');
            CREATE INDEX IF NOT EXISTS account_sync_run_uncertain
                ON account_sync_run(account_id,started) WHERE status='uncertain';
            """)
            db.execute("BEGIN IMMEDIATE")
            if "ui_ack_ms" not in {col[1] for col in db.execute("PRAGMA table_info(account_sync_run)")}:
                db.execute("ALTER TABLE account_sync_run ADD COLUMN ui_ack_ms INTEGER")
            db.execute("UPDATE account_sync_run SET status='uncertain',detail='服务重启，之前任务结果未知',finished=? WHERE status IN ('submitting','running')",(time.time(),))

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def risk_policy(self):
        expiry,enabled,window=self._policy_cache
        if self.port and time.monotonic()>=expiry:
            try:
                config=catalog.call(self.port,"/api/risk-control/config",method="GET",timeout=2)
                policy=config.get("risk_control") if isinstance(config,dict) else None
                if isinstance(policy,dict):
                    enabled=policy.get("enabled") is True and policy.get("cooldown_enabled",True) is True
                    seconds=policy.get("network_group_risk_window_seconds",900)
                    window=seconds if type(seconds) is int and seconds>0 else 900
                    if policy.get("enabled") is False or policy.get("network_group_risk_accounts",2) in (0,1):
                        window=0
            except (OSError,ValueError):
                pass
            self._policy_cache=(time.monotonic()+30,enabled,window)
        return enabled,window

    def cooldowns(self,now):
        """Read only current holds. The guarded upstream remains authoritative."""
        if not self.source or not self.port:
            return {}
        try:
            columns={r["name"] for r in catalog.rows(self.source,"PRAGMA table_info(accountriskstate)")}
            level="r.risk_level" if "risk_level" in columns else "0"
            rows=catalog.rows(self.source,f"""SELECT a.id,a.platform,r.cooldown_until,
                r.manual_review_required,{level} AS risk_level,
                r.last_risk_reason LIKE '共享网络出口%已触发出口组熔断' AS shared
                FROM accountriskstate r JOIN douyinaccount a ON a.id=r.account_id
                WHERE a.status='active' AND (r.cooldown_until IS NOT NULL OR r.manual_review_required=1
                    OR {level}>0)""")
            active={}
            for row in rows:
                if row["manual_review_required"]:
                    active[row["id"]]={"platform":row["platform"],"manual":True,"until":None,"shared":False}
                    continue
                # A timestamp in the past is not permission for a heavy read.
                # Only CreatorHub's successful light probes can lower this level.
                if (row["risk_level"] or 0)>0:
                    active[row["id"]]={"platform":row["platform"],"manual":False,"until":None,
                                       "shared":False,"recovering":True}
                raw=row["cooldown_until"]
                if not isinstance(raw,str):
                    continue
                # CreatorHub stores naive UTC, including fractional seconds.
                try:
                    dt=datetime.fromisoformat(raw.replace("Z","+00:00"))
                    if dt.tzinfo is None:
                        dt=dt.replace(tzinfo=timezone.utc)
                    until=math.ceil(dt.timestamp())
                except (ValueError,OverflowError,OSError):
                    continue
                if until>now:
                    active[row["id"]]={"platform":row["platform"],"until":until,
                        "shared":bool(row["shared"]),"manual":bool(row["manual_review_required"])}
            if not active:
                return {}
            return active if self.risk_policy()[0] else {}
        except (sqlite3.Error,OSError,ValueError):
            return {}

    def _work_waits(self,now):
        """Short scheduling hints, separate from user-visible risk holds."""
        if not self.source or not self.port:
            return set()
        try:
            # The last light recovery probe may come from the DM reader.
            # It is invisible to the in-process notification reservation.
            return {(r["id"],r["platform"]) for r in catalog.rows(self.source,"""
                SELECT a.id,a.platform FROM accountriskstate r JOIN douyinaccount a ON a.id=r.account_id
                WHERE a.status='active' AND (
                    julianday(r.operation_not_before)>julianday(?,'unixepoch') OR
                    julianday(r.session_rest_until)>julianday(?,'unixepoch') OR
                    (r.risk_level=0 AND julianday(r.last_recovery_at)>julianday(?,'unixepoch')
                        AND julianday(r.last_recovery_at)<=julianday(?,'unixepoch')))""",
                (now,now,now-NOTICE_GAP,now))}
        except (sqlite3.Error,OSError,ValueError):
            # Older databases may lack pacing fields. Upstream still guards every read.
            return set()

    def public(self):
        holds=self.cooldowns(time.time())
        with closing(self.connect()) as db:
            return {"cooldowns":holds,"plans":[dict(r) for r in db.execute("SELECT * FROM account_sync_plan ORDER BY account_id")],
                    "runs":[dict(r) for r in db.execute("SELECT * FROM account_sync_run ORDER BY id DESC LIMIT 100")]}

    def configure(self,source,account_id,hours,enabled,now=None):
        if type(account_id) is not int or account_id<=0 or type(hours) is not int or hours not in HOURS or type(enabled) is not bool:
            raise ValueError("invalid account sync plan")
        account=next((a for a in catalog.accounts(source) if a["id"]==account_id),None)
        if account is None or (enabled and account["status"]!="active"):
            raise ValueError("account missing or inactive")
        now=time.time() if now is None else now
        with self.lock,closing(self.connect()) as db,db:
            db.execute("""INSERT INTO account_sync_plan VALUES (?,?,?,?,?)
                       ON CONFLICT(account_id) DO UPDATE SET platform=excluded.platform,
                       hours=excluded.hours,enabled=excluded.enabled,due=excluded.due""",
                       (account_id,account["platform"],hours,int(enabled),now+hours*3600))
        return self.public()

    def ensure_defaults(self,accounts,now):
        # A missing plan means automatic by default. An explicit disabled
        # plan or a longer operator-selected interval is never overwritten.
        with self.lock,closing(self.connect()) as db,db:
            self._ensure_defaults(db,accounts,now)

    @staticmethod
    def _ensure_defaults(db,accounts,now):
        eligible=[a for a in accounts if a.get("platform") in AUTO_PLATFORMS
                  and a.get("status")=="active" and type(a.get("id")) is int and a["id"]>0]
        if not eligible:
            return
        # Deleted or disabled accounts may leave many historical plans.
        # Only look up currently eligible account IDs, within SQLite limits.
        existing=set()
        for start in range(0,len(eligible),500):
            ids=[a["id"] for a in eligible[start:start+500]]
            marks=",".join("?" for _ in ids)
            existing.update(r[0] for r in db.execute(
                f"SELECT account_id FROM account_sync_plan WHERE account_id IN ({marks})",ids))
        missing=[(a["id"],a["platform"],DEFAULT_HOURS,1,now) for a in eligible if a["id"] not in existing]
        if missing:
            db.executemany("INSERT OR IGNORE INTO account_sync_plan VALUES (?,?,?,?,?)",missing)

    def creator_exclusions(self):
        with closing(self.connect()) as db:
            return {str(row["account_id"]):dict(row) for row in db.execute("SELECT * FROM ks_creator_exclusions")}

    def finish(self,ident,status,detail,now,*,exclusions=None,paced=None):
        with closing(self.connect()) as db,db:
            db.execute("UPDATE account_sync_run SET status=?,detail=?,finished=? WHERE id=?",
                       (status,detail[:1000],now,ident))
            if paced is not None and paced["trigger"]=="auto":
                # An operation can race the pre-dispatch check. Revisit the
                # local gate once, only if this run still owns the plan.
                db.execute("""UPDATE account_sync_plan SET due=? WHERE account_id=? AND platform=?
                    AND enabled=1 AND due=?+hours*3600 AND due>? AND COALESCE((
                        SELECT status FROM account_sync_run WHERE account_id=? AND id<?
                        ORDER BY id DESC LIMIT 1),'')<>'skipped'""",
                    (now+90,paced["account_id"],paced["platform"],paced["started"],now+90,
                     paced["account_id"],ident))
            if exclusions is not None:
                db.execute("INSERT OR REPLACE INTO ks_creator_exclusions VALUES(?,?,?,?)",(*exclusions,now))
        if self._following and self._following[0]==ident:
            self._following=None

    def _work_write_hint(self):
        # A WAL write is only a hint. Another account or a message can
        # cause it, so only the pinned task's terminal state may finish it.
        if not self.source:
            return None
        try:
            wal=Path(str(self.source)+"-wal")
            stat=wal.stat()
            return stat.st_mtime_ns,stat.st_size
        except (OSError,ValueError):
            return None

    def wait_for_progress(self,wb,interval):
        """Use only the local progress service between regular scheduler ticks.

        The current run ID fences late reads. No extra dispatch, browser work,
        account scan, or background thread. An idle workbench waits as before.
        """
        deadline=time.monotonic()+interval
        advanced=False
        while True:
            self.progress_wake.clear()
            now=time.monotonic()
            remaining=deadline-now
            if remaining<=0 or wb.stop_event.is_set():
                return
            observed=self._following
            retry=self._snapshot_retry
            watching=observed and now+PROGRESS_SECONDS<min(deadline,observed[2])
            retry_ready=retry and now+PROGRESS_SECONDS<deadline
            timeout=PROGRESS_SECONDS if watching or retry_ready else remaining
            # Skip submission-time writes. During longer work reads advance
            # at most one local check per scheduler tick. Idle, busy-snapshot
            # and non-WAL waits use the original cadence.
            if watching and not retry_ready and not advanced and now>=observed[2]-FOLLOW_SECONDS+PROGRESS_SECONDS:
                baseline=self._work_write_hint()
                if baseline is not None:
                    for _ in range(PROGRESS_SECONDS*2-1):
                        if self.progress_wake.wait(.5) or wb.stop_event.is_set():
                            break
                        timeout-=.5
                        hint=self._work_write_hint()
                        if hint is not None and hint!=baseline:
                            # Let the task publish its final result after commit.
                            timeout=.1
                            advanced=True
                            break
                    if wb.stop_event.is_set():
                        return
                    if self.progress_wake.is_set():
                        continue
            if self.progress_wake.wait(timeout):
                # A manual submission can wake an otherwise idle scheduler.
                continue
            if wb.stop_event.is_set() or time.monotonic()>=deadline:
                return
            if retry_ready:
                with self.lock:
                    if self._snapshot_retry is retry and not wb.stop_event.is_set():
                        self._refresh_completed(retry[0],wb.refresh,getattr(wb,"logger",None),retry[1])
            if not watching or self._following!=observed:
                continue
            try:
                progress=tasks(wb.upstream_port,timeout=2)
            except (OSError,ValueError):
                # Leave the persisted run to the normal recovery path.
                with self.lock:
                    if self._following==observed:
                        self._following=None
                continue
            if progress.get(observed[1],{}).get("status") not in TERMINAL:
                continue
            with self.lock:
                if self._following==observed and not wb.stop_event.is_set():
                    self.reconcile(progress,time.time(),getattr(wb,"logger",None),
                                   refresh=getattr(wb,"refresh",None))

    def mark_rendered(self,run_id,logger):
        if type(run_id) is not int or not 0<run_id<=2**53-1:
            raise ValueError("invalid sync run")
        with closing(self.connect()) as db,db:
            stamp=time.time_ns()//1_000_000
            changed=db.execute("""UPDATE account_sync_run SET ui_ack_ms=?
                WHERE id=? AND finished IS NOT NULL AND ui_ack_ms IS NULL""",(stamp,run_id)).rowcount
            if not changed:
                return False
            row=db.execute("SELECT platform,account_id FROM account_sync_run WHERE id=?",(run_id,)).fetchone()
        task_detail(logger,"work_sync","ui_updated",task_id=run_id,platform=row["platform"],
                    account_id=row["account_id"],ui_ack_ms=stamp)
        return True

    def _align_channels_check(self,account,now):
        # Move the next hourly check, never start a second reader. Longer
        # operator-selected intervals, disabled plans and normal guards stand.
        if not self.source:
            return
        try:
            with closing(sqlite3.connect(Path(self.source).resolve().as_uri()+"?mode=ro",
                                         uri=True,timeout=1)) as source:
                stamp=source.execute("""SELECT min(create_time) FROM accountwork
                    WHERE platform='shipinhao' AND account_id=? AND status='scheduled'
                      AND typeof(create_time)='integer' AND create_time>? AND create_time<=?""",
                    (account,now-90,now+3600)).fetchone()[0]
                if not stamp or stamp>now+210:
                    recent=source.execute("""SELECT 1 FROM accountwork WHERE platform='shipinhao'
                        AND account_id=? AND status='scheduled' AND create_time BETWEEN ? AND ? LIMIT 1""",
                        (account,now-300,now-90)).fetchone()
                    if recent:
                        from .channels_publication import overrides
                        pending=set()
                        overrides(source,follow_up=pending)
                        if any(owner==str(account) and now-300<=due<=now-90 for owner,due in pending):
                            stamp=now
            if stamp:
                target=max(stamp+90,now+300)
                with closing(self.connect()) as db,db:
                    db.execute("""UPDATE account_sync_plan SET due=? WHERE account_id=?
                        AND platform='shipinhao' AND enabled=1 AND hours=1 AND due>?""",
                        (target,account,target))
        except (sqlite3.Error,OSError):
            # An unavailable optional hint must not undo a successful sync.
            logging.getLogger("mediahub.account_sync").debug("Channels schedule hint unavailable")

    def reconcile(self,progress,now,logger=None,*,refresh=None):
        completed=[]
        with closing(self.connect()) as db:
            pending=list(db.execute("SELECT * FROM account_sync_run WHERE status IN ('submitting','running')"))
        for row in pending:
            task=progress.get(f"works_sync:{row['account_id']}")
            fresh=(task and task.get("started_at") and task["started_at"]!=row["previous_start"]
                   and task.get("platform",row["platform"])==row["platform"]
                   and task.get("account_id",row["account_id"])==row["account_id"])
            if fresh and task.get("status") in TERMINAL:
                observed_ms=time.time_ns()//1_000_000
                status=task["status"]
                exclusions=None
                detail={"completed":"上游作品同步完成","failed":"上游作品同步失败，请检查账号登录状态及 CreatorHub 日志",
                        "skipped":"平台风控或操作间隔暂缓","canceled":"上游任务已取消"}[status]
                reason=task.get("error")
                pacing=WORK_PACING.get(reason) if status=="skipped" and isinstance(reason,str) else None
                if pacing:
                    detail="账号操作间隔未到，本轮未读取作品"
                if status=="failed":
                    detail=failure_reason(task,row["platform"])
                if status=="completed":
                    extra=task.get("extra")
                    result=extra.get("result") if isinstance(extra,dict) else None
                    if isinstance(result,dict):
                        counts=[result.get(k) for k in ("fetched","added")]
                        if all(type(v) is int and v>=0 for v in counts):
                            detail+=f"：读取 {counts[0]} 条，新增 {counts[1]} 条"
                        omitted=result.get("ks_omitted_rows")
                        if row["platform"]=="kuaishou":
                            values=[result.get("ks_scheduled_rows",0),result.get("ks_omitted_rows",0)]
                            if all(type(v) is int and 0<=v<2**31 for v in counts+values):
                                exclusions=(row["account_id"],*values)
                        if row["platform"]=="kuaishou" and type(omitted) is int and omitted>0:
                            status="partial"
                            detail=detail.replace("上游作品同步完成","已保存核实的作品")
                            missing=result.get("ks_missing_id")
                            if type(missing) is int and 0<missing<=omitted:
                                detail+=f"，{missing} 行暂无作品编号，可能为预约作品，发布后再同步"
                                omitted-=missing
                            if omitted:
                                detail+=f"，另有 {omitted} 行缺少有效编号或作品数据，未写入"
                        scheduled=result.get("ks_scheduled_rows")
                        if row["platform"]=="kuaishou" and type(scheduled) is int and scheduled>0:
                            detail+=f"，预约待发布 {scheduled} 条，发布后自动同步"
                        if row["platform"]=="xhs":
                            detail+=xhs_traffic_detail(result.get("xhs_traffic"))
                    completed.append(row)
                self.finish(row["id"],status,detail,now,exclusions=exclusions,paced=row if pacing else None)
                committed_ms=time.time_ns()//1_000_000
                if row["platform"]=="shipinhao" and status=="completed":
                    self._align_channels_check(row["account_id"],now)
                if logger is not None:
                    extra=task.get("extra")
                    observed=extra.get("result") if isinstance(extra,dict) else None
                    timing=observed if isinstance(observed,dict) else {}
                    result=timing if status in ("completed","partial") else {}
                    traffic=result.get("xhs_traffic") if row["platform"]=="xhs" else None
                    task_detail(logger,"work_sync","finished",platform=row["platform"],account_id=row["account_id"],
                        task_id=row["id"],state=status,elapsed_ms=max(0,round((now-row["started"])*1000)),
                        upstream_finished_ms=upstream_finish_ms(task.get("finished_at")),
                        result_observed_ms=observed_ms,history_committed_ms=committed_ms,
                        first_verified_page_ms=timing.get("first_verified_page_ms") if row["platform"]=="kuaishou" else None,
                        reader_result_ms=timing.get("reader_result_ms"),source_db_committed_ms=timing.get("source_db_committed_ms"),
                        defer_reason=pacing,failure_code=work_failure_code(detail) if status=="failed" else None,
                        business_code=ks_business_code(task) if status=="failed" and row["platform"]=="kuaishou" else None,
                        fetched=result.get("fetched"),added=result.get("added"),
                        **({k:traffic.get(v) for k,v in (
                            ("traffic_pages","pages"),("traffic_expected_notes","expected_notes"),("traffic_page_http","page_http"),
                            ("traffic_notes","notes"),("traffic_reads","reads"),("traffic_plays","plays"),
                            ("traffic_impressions","impressions"),("traffic_saved_notes","saved_notes"),
                            ("traffic_list_status","list_status"),("traffic_list_version","list_version"),("traffic_detail_status","detail_status"),
                            ("traffic_list_http","list_http"),("traffic_detail_http","detail_http"),
                            ("traffic_matched_notes","matched_notes"),("traffic_visible_notes","visible_notes"),("traffic_visible_ids","visible_ids"),
                            ("traffic_save_status","save_status"),("traffic_reason","reason"))}
                            if isinstance(traffic,dict) else {}))
                    if isinstance(traffic,dict):
                        # Reuse existing fixed diagnostic descriptions, never
                        # print raw traffic payloads or claim missing metrics are zero.
                        summary=xhs_traffic_detail(traffic)
                        if summary:
                            logger.info("XHS traffic coverage account=%s%s",row["account_id"],summary)
                if status=="failed":
                    logging.getLogger("mediahub.account_sync").warning("Works sync failed: platform=%s account=%s reason=%s",row["platform"],row["account_id"],detail)
            elif now-row["started"]>3600 and not (fresh and task.get("status") in ACTIVE):
                self.finish(row["id"],"uncertain","未找到对应的上游终态，任务结果未知；不会立即重试",now)
                if logger is not None:
                    task_detail(logger,"work_sync","finished",platform=row["platform"],account_id=row["account_id"],
                        state="uncertain",elapsed_ms=max(0,round((now-row["started"])*1000)))
        if completed and refresh is not None:
            if self._snapshot_retry:
                completed=self._snapshot_retry[0]+completed
            self._refresh_completed(completed,refresh,logger,time.monotonic()+90)
        return bool(completed)

    def _refresh_completed(self,completed,refresh,logger,until):
        # A concurrent manual snapshot may still contain the pre-commit view.
        # Coalesce completed runs and retry only the local snapshot, never the
        # platform request. After the short window, normal refresh takes over.
        self._snapshot_retry=None
        snapshot=refresh()
        if not isinstance(snapshot,dict):
            return
        if snapshot.get("status")=="busy" and time.monotonic()<until:
            self._snapshot_retry=(completed,until)
            self.progress_wake.set()
        elif snapshot.get("status")=="ok" and logger is not None:
            ready_ms=time.time_ns()//1_000_000
            for row in completed:
                task_detail(logger,"work_sync","snapshot_ready",task_id=row["id"],platform=row["platform"],
                            account_id=row["account_id"],snapshot_ready_ms=ready_ms)

    def _video_due(self,db,now,followup=None):
        # A concrete Douyin notification or counter increase needs just one
        # work. Shorten only the gap after that account's successful sync.
        return (db.execute("""SELECT 1 FROM account_sync_run
                    WHERE status IN ('submitting','running') OR
                      (status<>'skipped' AND finished>? AND
                       (account_id IS NOT ? OR platform<>'douyin' OR status<>'completed' OR finished>?))
                    LIMIT 1""",(now-VIDEO_COMMENT_GAP,followup,now-NOTICE_GAP)).fetchone()
                or db.execute("""SELECT 1 FROM account_sync_plan WHERE enabled=1
                    AND due BETWEEN ? AND ? LIMIT 1""",(now-VIDEO_COMMENT_GAP,now+VIDEO_COMMENT_GAP)).fetchone())

    def _comments_busy(self,db,now):
        return self.background_comment is not None or db.execute(
            "SELECT 1 FROM account_sync_comment_gap WHERE until>?",(now,)).fetchone() is not None

    def _notification_busy(self,account_id):
        return self.notification_until.get(account_id,0)>time.monotonic()

    def begin_notification_read(self,account_id):
        # Hold only the admission lock. Other accounts and local delivery
        # remain independent of the duration of a browser read.
        with self.lock,closing(self.connect()) as db:
            if account_id in self.comment_readers or self._notification_busy(account_id):
                return False
            if db.execute("""SELECT 1 FROM account_sync_run WHERE account_id=?
                    AND (status IN ('submitting','running') OR (status<>'skipped' AND finished>?))
                    LIMIT 1""",(account_id,time.time()-NOTICE_GAP)).fetchone():
                return False
            self.notification_until[account_id]=float("inf")
            return True

    def end_notification_read(self,account_id,*,read):
        with self.lock:
            if read:
                self.notification_until[account_id]=time.monotonic()+NOTICE_GAP
            else:
                self.notification_until.pop(account_id,None)

    def begin_comment_read(self,account_id,*,automatic=False,targeted=False):
        # Serialize admission, not the entire HTTP/browser read. A work
        # submission outlives the submit call, so inspect persisted runs.
        with self.lock,closing(self.connect()) as db:
            if account_id in self.comment_readers or db.execute(
                    "SELECT 1 FROM account_sync_run WHERE account_id=? AND status IN ('submitting','running') LIMIT 1",
                    (account_id,)).fetchone():
                return False
            if automatic:
                now=time.time()
                if (self._notification_busy(account_id) or self.background_comment is not None
                        or self._video_due(db,now,account_id if targeted else None)
                        or targeted and (account_id,"douyin") in self._work_waits(now)):
                    return False
                self.background_comment=account_id
            self.comment_readers.add(account_id)
            return True

    def end_comment_read(self,account_id,*,dispatched=False):
        with self.lock:
            self.comment_readers.discard(account_id)
            if self.background_comment==account_id:
                self.background_comment=None
                if dispatched:
                    with closing(self.connect()) as db,db:
                        db.execute("INSERT OR REPLACE INTO account_sync_comment_gap VALUES(1,?)",
                                   (time.time()+VIDEO_COMMENT_GAP,))

    def submit(self,wb,account_id,trigger="manual",now=None,progress=None,*,_accounts=None):
        now=time.time() if now is None else now
        logger=getattr(wb,"logger",None) or logging.getLogger("mediahub.workbench")
        with self.lock:
            if type(account_id) is int and account_id in self.comment_readers:
                return {"accepted":False,"status":"busy","message":"该账号正在读取评论，稍后再同步作品"}
            if trigger in ("auto","report"):
                if type(account_id) is int and self._notification_busy(account_id):
                    return {"accepted":False,"status":"busy","message":"正在接收互动，稍后自动同步作品"}
                with closing(self.connect()) as db:
                    if self._comments_busy(db,now):
                        return {"accepted":False,"status":"busy","message":"评论读取与作品同步错开，稍后自动重试"}
            wb.upstream_status.require()
            accounts=catalog.accounts(wb.source) if _accounts is None else _accounts
            account=next((a for a in accounts if a["id"]==account_id and a["status"]=="active"),None)
            if type(account_id) is not int or account is None:
                raise ValueError("account missing or inactive")
            hold=self.cooldowns(now).get(account_id)
            if hold and hold["platform"]==account["platform"]:
                if hold["manual"]:
                    return {"accepted":False,"status":"skipped","message":"暂缓同步，平台要求人工验证"}
                if hold.get("recovering"):
                    return {"accepted":False,"status":"skipped","message":"账号恢复中，仅允许轻量检查，恢复后再同步作品"}
                reason="共享网络出口冷却" if hold["shared"] else "平台风险冷却"
                return {"accepted":False,"status":"skipped","retry_at":hold["until"],
                        "message":reason+"，预计至 "+datetime.fromtimestamp(hold["until"],timezone.utc).astimezone(
                            timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")+"（北京时间）"}
            if trigger in ("auto","report") and (account_id,account["platform"]) in self._work_waits(now):
                return {"accepted":False,"status":"busy","message":"该账号刚完成读取或正在休息，稍后再同步作品"}
            progress=tasks(wb.upstream_port) if progress is None else progress
            self.reconcile(progress,now,logger,refresh=getattr(wb,"refresh",None))
            # A single active works sync across accounts, including upstream UI.
            if any(t.get("status") not in TERMINAL for t in progress.values()):
                return {"accepted":False,"status":"busy","message":"已有作品同步任务，稍后再试"}
            with closing(self.connect()) as db,db:
                if db.execute("SELECT 1 FROM account_sync_run WHERE status IN ('submitting','running') LIMIT 1").fetchone():
                    return {"accepted":False,"status":"busy","message":"已有作品同步任务，等待上游结果"}
                if db.execute("SELECT 1 FROM account_sync_run WHERE account_id=? AND status='uncertain' AND started>? LIMIT 1",(account_id,now-3600)).fetchone():
                    return {"accepted":False,"status":"busy","message":"上次提交结果未知，暂缓重复采集"}
                if trigger=="auto":
                    plan=db.execute("SELECT * FROM account_sync_plan WHERE account_id=? AND enabled=1 AND due<=?",(account_id,now)).fetchone()
                    if not plan or plan["platform"]!=account["platform"]:
                        return {"accepted":False,"status":"disabled","message":"计划已停用或账号变化"}
                previous=progress.get(f"works_sync:{account_id}",{}).get("started_at") or ""
                ident=db.execute("INSERT INTO account_sync_run(account_id,platform,trigger,started,status,previous_start) VALUES (?,?,?,?,?,?)",
                    (account_id,account["platform"],trigger,now,"submitting",previous)).lastrowid
                db.execute("UPDATE account_sync_plan SET due=?+hours*3600 WHERE account_id=?",(now,account_id))
            sync_started=time.monotonic()
            task_detail(logger,"work_sync","dispatch",platform=account["platform"],account_id=account_id,
                        task_id=ident,dispatched_ms=time.time_ns()//1_000_000)
            try:
                catalog.sync_account(wb.source,wb.upstream_port,account_id)
                task_detail(logger,"work_sync","finished",platform=account["platform"],account_id=account_id,
                            task_id=ident,state="submitted",elapsed_ms=round((time.monotonic()-sync_started)*1000))
                with closing(self.connect()) as db,db:
                    db.execute("UPDATE account_sync_run SET status='running',detail='已提交上游，等待实际完成' WHERE id=?",(ident,))
                # Follow only a successfully submitted run, briefly. Long or
                # blocked jobs fall back to the regular scheduler automatically.
                self._following=(ident,f"works_sync:{account_id}",time.monotonic()+FOLLOW_SECONDS)
                self.progress_wake.set()
                return {"accepted":True,"status":"running","run_id":ident}
            except Exception as exc:
                detail=record(logger,exc,"CreatorHub","提交作品同步",account=str(account_id),platform=account["platform"])
                task_detail(logger,"work_sync","failed",platform=account["platform"],account_id=account_id,
                            task_id=ident,incident=detail.get("incident"),state="uncertain",elapsed_ms=round((time.monotonic()-sync_started)*1000))
                self.finish(ident,"uncertain",display(detail),now)
                raise

    def tick(self,wb,now=None,*,on_snapshot=None):
        now=time.time() if now is None else now
        if wb.stop_event.is_set():
            return
        logger=getattr(wb,"logger",None) or logging.getLogger("mediahub.workbench")
        with self.lock:
            # Background admission shares a short readiness hint with other
            # schedulers. submit() still requires a fresh health check.
            if not wb.upstream_status.status(max_age=2)["ready"]:
                return
            accounts=catalog.accounts(wb.source)
            # The scheduler already holds the same lock as configure/submit.
            # Discover default plans and read pending/due state in one connection.
            with closing(self.connect()) as db,db:
                self._ensure_defaults(db,accounts,now)
                pending=db.execute("SELECT 1 FROM account_sync_run WHERE status IN ('submitting','running') LIMIT 1").fetchone()
                candidates=[plan for plan in db.execute(
                    "SELECT * FROM account_sync_plan WHERE enabled=1 AND due<=? ORDER BY due,account_id",(now,))
                    if plan["account_id"] not in self.comment_readers and not self._notification_busy(plan["account_id"])]
                if candidates and self._comments_busy(db,now):
                    candidates=[]
            # Preserve original due times. A cleared or extended hold takes
            # effect on the next tick without starving unrelated accounts.
            holds=self.cooldowns(now) if candidates else {}
            waits=self._work_waits(now) if candidates else set()
            due=next((plan for plan in candidates if
                      (plan["account_id"],plan["platform"]) not in waits and
                      holds.get(plan["account_id"],{}).get("platform")!=plan["platform"]),None)
            if not pending and not due:
                return
            progress=tasks(wb.upstream_port,on_snapshot=on_snapshot)
            if pending:
                self.reconcile(progress,now,logger,refresh=getattr(wb,"refresh",None))
            if due:
                account=next((a for a in accounts if a["id"]==due["account_id"]),None)
                if not account or account["platform"]!=due["platform"] or account["status"]!="active":
                    with closing(self.connect()) as db,db:
                        # Keep the operator's preference; retry only after a
                        # cooldown and a fresh active login status.
                        db.execute("UPDATE account_sync_plan SET due=? WHERE account_id=?",(now+3600,due["account_id"]))
                        db.execute("INSERT INTO account_sync_run(account_id,platform,trigger,started,status,detail,finished) VALUES (?,?,?,?,?,?,?)",
                            (due["account_id"],due["platform"],"auto",now,"skipped","账号不存在、身份变化或登录失效，暂缓同步",now))
                    return
                self.submit(wb,due["account_id"],"auto",now,progress,_accounts=accounts)
