"""Default-on guarded account-work synchronization via CreatorHub task API."""
from __future__ import annotations
from contextlib import closing
import sqlite3
import threading
import time
from pathlib import Path
from . import catalog
from .diagnostics import record, display

HOURS=(1,3,6,12,24)
DEFAULT_HOURS=1
AUTO_PLATFORMS={"douyin","xhs","kuaishou","shipinhao","tiktok"}
ACTIVE={"queued","running","waiting_user","blocked","waiting","paused"}
TERMINAL={"completed","failed","skipped","canceled"}

def tasks(port):
    response=catalog.call(port,"/api/progress/tasks",method="GET")
    if not isinstance(response,dict) or not isinstance(response.get("tasks"),list):
        raise ValueError("invalid upstream progress response")
    return {r["task_key"]:r for r in response["tasks"] if isinstance(r,dict)
            and r.get("category")=="works_sync" and isinstance(r.get("task_key"),str)}

class AccountSync:
    def __init__(self,path):
        self.path=Path(path)
        self.lock=threading.RLock()
        with closing(self.connect()) as db,db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS account_sync_plan(
                account_id INTEGER PRIMARY KEY, platform TEXT NOT NULL,
                hours INTEGER NOT NULL, enabled INTEGER NOT NULL, due REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS account_sync_run(
                id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
                platform TEXT NOT NULL, trigger TEXT NOT NULL, started REAL NOT NULL,
                status TEXT NOT NULL, previous_start TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '', finished REAL);
            """)
            db.execute("UPDATE account_sync_run SET status='uncertain',detail='服务重启，之前任务结果未知',finished=? WHERE status IN ('submitting','running')",(time.time(),))

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def public(self):
        with closing(self.connect()) as db:
            return {"plans":[dict(r) for r in db.execute("SELECT * FROM account_sync_plan ORDER BY account_id")],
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
            existing={r[0] for r in db.execute("SELECT account_id FROM account_sync_plan")}
            missing=[(a["id"],a["platform"],DEFAULT_HOURS,1,now) for a in accounts
                     if a.get("platform") in AUTO_PLATFORMS and a.get("status")=="active"
                     and type(a.get("id")) is int and a["id"]>0 and a["id"] not in existing]
            if missing:
                db.executemany("INSERT OR IGNORE INTO account_sync_plan VALUES (?,?,?,?,?)",missing)

    def finish(self,ident,status,detail,now):
        with closing(self.connect()) as db,db:
            db.execute("UPDATE account_sync_run SET status=?,detail=?,finished=? WHERE id=?",
                       (status,detail[:1000],now,ident))

    def reconcile(self,progress,now):
        completed=False
        with closing(self.connect()) as db:
            pending=list(db.execute("SELECT * FROM account_sync_run WHERE status IN ('submitting','running')"))
        for row in pending:
            task=progress.get(f"works_sync:{row['account_id']}")
            fresh=task and task.get("started_at") and task["started_at"]!=row["previous_start"]
            if fresh and task.get("status") in TERMINAL:
                status=task["status"]
                detail={"completed":"上游作品同步完成","failed":"上游作品同步失败，请检查账号登录状态及 CreatorHub 日志",
                        "skipped":"平台风控或操作间隔暂缓","canceled":"上游任务已取消"}[status]
                if status=="completed":
                    extra=task.get("extra")
                    result=extra.get("result") if isinstance(extra,dict) else None
                    if isinstance(result,dict):
                        counts=[result.get(k) for k in ("fetched","added")]
                        if all(type(v) is int and v>=0 for v in counts):
                            detail+=f"：读取 {counts[0]} 条，新增 {counts[1]} 条"
                    completed=True
                self.finish(row["id"],status,detail,now)
            elif now-row["started"]>3600 and not (fresh and task.get("status") in ACTIVE):
                self.finish(row["id"],"uncertain","未找到对应的上游终态，任务结果未知；不会立即重试",now)
        return completed

    def submit(self,wb,account_id,trigger="manual",now=None,progress=None,*,_accounts=None):
        now=time.time() if now is None else now
        with self.lock:
            wb.upstream_status.require()
            accounts=catalog.accounts(wb.source) if _accounts is None else _accounts
            account=next((a for a in accounts if a["id"]==account_id and a["status"]=="active"),None)
            if type(account_id) is not int or account is None:
                raise ValueError("account missing or inactive")
            progress=tasks(wb.upstream_port) if progress is None else progress
            if self.reconcile(progress,now):
                wb.refresh()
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
            try:
                catalog.sync_account(wb.source,wb.upstream_port,account_id)
                with closing(self.connect()) as db,db:
                    db.execute("UPDATE account_sync_run SET status='running',detail='已提交上游，等待实际完成' WHERE id=?",(ident,))
                return {"accepted":True,"status":"running","run_id":ident}
            except Exception as exc:
                detail=record(wb.logger,exc,"CreatorHub","提交作品同步",account=str(account_id),platform=account["platform"])
                self.finish(ident,"uncertain",display(detail),now)
                raise

    def tick(self,wb,now=None):
        now=time.time() if now is None else now
        if wb.stop_event.is_set():
            return
        with self.lock:
            if not wb.upstream_status.status()["ready"]:
                return
            accounts=catalog.accounts(wb.source)
            self.ensure_defaults(accounts,now)
            with closing(self.connect()) as db:
                pending=db.execute("SELECT 1 FROM account_sync_run WHERE status IN ('submitting','running') LIMIT 1").fetchone()
                due=db.execute("SELECT * FROM account_sync_plan WHERE enabled=1 AND due<=? ORDER BY due,account_id LIMIT 1",(now,)).fetchone()
            if not pending and not due:
                return
            progress=tasks(wb.upstream_port)
            if self.reconcile(progress,now):
                wb.refresh()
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
