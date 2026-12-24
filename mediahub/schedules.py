"""Local opt-in scheduled reports, with durable at-most-once attempts."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from .metrics import PLATFORMS
from .report import build_comparison, build_report, compare_reports
from .local_report import generate, MODEL
from . import catalog
from .followers import follower_report
from .notifications import report_summary
from .diagnostics import record as log_error, display

FREQUENCIES = ("daily","weekly","monthly")

def period(now, frequency, offset, minute):
    """Latest fully closed calendar period eligible at its configured local time."""
    tz=timezone(timedelta(minutes=offset))
    local=now.astimezone(tz)
    midnight=local.replace(hour=0,minute=0,second=0,microsecond=0)
    if frequency=="daily":
        end=midnight
        if local<end+timedelta(minutes=minute):
            end-=timedelta(days=1)
        start=end-timedelta(days=1)
    elif frequency=="weekly":
        end=midnight-timedelta(days=midnight.weekday())
        if local<end+timedelta(minutes=minute):
            end-=timedelta(days=7)
        start=end-timedelta(days=7)
    elif frequency=="monthly":
        end=midnight.replace(day=1)
        if local<end+timedelta(minutes=minute):
            end=(end-timedelta(days=1)).replace(day=1)
        start=(end-timedelta(days=1)).replace(day=1)
    else:
        raise ValueError("invalid report schedule")
    return start,end

class Schedules:
    def __init__(self,path):
        self.path=Path(path)
        with closing(self.connect()) as db,db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS report_plan (
                id TEXT PRIMARY KEY, config TEXT NOT NULL, enabled INTEGER NOT NULL,
                created_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS report_run (
                plan_id TEXT NOT NULL, period_end TEXT NOT NULL, status TEXT NOT NULL,
                report_id TEXT, detail TEXT, created_at TEXT NOT NULL,
                PRIMARY KEY(plan_id,period_end));
              UPDATE report_run SET status='uncertain', detail='服务在执行期间停止；不会自动重试'
                WHERE status='running';
            """)

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def list(self):
        with closing(self.connect()) as db:
            return [{"id":r["id"],"enabled":bool(r["enabled"]),"created_at":r["created_at"],
                     **json.loads(r["config"])} for r in db.execute("SELECT * FROM report_plan ORDER BY created_at DESC")]

    def create(self,payload,notifications):
        freq=payload.get("frequency")
        offset=payload.get("offset")
        minute=payload.get("minute")
        platform=payload.get("platform","")
        account=payload.get("account","")
        compare=payload.get("compare","previous")
        names=payload.get("targets",[])
        if (freq not in FREQUENCIES or type(offset) is not int or not -720<=offset<=840
            or type(minute) is not int or not 0<=minute<1440
            or (platform and platform not in PLATFORMS)
            or not isinstance(account,str) or len(account)>100
            or compare not in ("","previous","year")
            or not isinstance(names,list) or len(names)>20 or any(not isinstance(x,str) for x in names)):
            raise ValueError("invalid report schedule")
        targets=notifications.bind_report_targets(names)
        config={"frequency":freq,"offset":offset,"minute":minute,"platform":platform,
                "account":account.strip(),"compare":compare,"targets":targets}
        ident=uuid.uuid4().hex
        now=datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as db,db:
            if db.execute("SELECT COUNT(*) FROM report_plan").fetchone()[0]>=20:
                raise ValueError("too many report schedules")
            db.execute("INSERT INTO report_plan VALUES (?,?,0,?)",(ident,json.dumps(config,ensure_ascii=False),now))
        return self.public()

    def public(self):
        return [{**p,"targets":list(p["targets"])} for p in self.list()]

    def enable(self,ident,enabled):
        if type(enabled) is not bool or not isinstance(ident,str):
            raise ValueError("invalid report schedule")
        with closing(self.connect()) as db,db:
            if db.execute("UPDATE report_plan SET enabled=? WHERE id=?",(int(enabled),ident)).rowcount!=1:
                raise ValueError("report schedule not found")
        return self.public()

    def delete(self,ident):
        with closing(self.connect()) as db,db:
            db.execute("DELETE FROM report_plan WHERE id=?",(ident,))
        return self.public()

    def runs(self):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM report_run ORDER BY created_at DESC LIMIT 100")]

    def tick(self,workbench,now=None):
        now=now or datetime.now(timezone.utc)
        for plan in self.list():
            if not plan["enabled"] or workbench.stop_event.is_set():
                continue
            start,end=period(now,plan["frequency"],plan["offset"],plan["minute"])
            key=end.astimezone(timezone.utc).isoformat()
            # Do not backfill periods whose scheduled cutoff predates plan creation.
            due=end+timedelta(minutes=plan["minute"])
            if due.astimezone(timezone.utc)<datetime.fromisoformat(plan["created_at"]):
                continue
            if not workbench.ai_lock.acquire(blocking=False):
                return
            try:
                with closing(self.connect()) as db,db:
                    claimed=db.execute("INSERT OR IGNORE INTO report_run VALUES (?,?, 'running',NULL,NULL,?)",
                                       (plan["id"],key,now.isoformat())).rowcount
                if not claimed:
                    continue
                report_id=None
                state="failed"
                detail=""
                try:
                    if plan["frequency"]=="monthly" and plan["compare"]=="previous":
                        report=build_report(workbench.store,start,end,plan["platform"],plan["account"])
                        previous_start=(start-timedelta(days=1)).replace(day=1)
                        previous=build_report(workbench.store,previous_start,start,plan["platform"],plan["account"])
                        report["comparison"]=compare_reports(report,previous,"previous")
                    else:
                        report=build_comparison(workbench.store,start,end,plan["platform"],plan["account"],plan["compare"],
                                                weekly_now=now if plan["frequency"]=="weekly" else None)
                    # Only Beijing-aligned periods have matching daily follower
                    # boundaries. Other schedule time zones retain work metrics.
                    if plan["offset"]==480 and workbench.source.is_file():
                        try:
                            directory={(a["platform"],str(a["id"])):a for a in catalog.accounts(workbench.source)}
                        except sqlite3.OperationalError as exc:
                            if "no such table" not in str(exc):
                                raise
                            directory={}
                        report["followers"]=follower_report(workbench.source,start,end,directory,
                                                            plan["platform"],plan["account"],now=now)
                    if hasattr(workbench,"account_sync"):
                        from .report_collection import request_missing
                        from .report_insights import request_insights
                        request_missing(workbench,report)
                        worker=request_insights(workbench,report)
                        # Only the scheduler waits. The workbench remains responsive.
                        for _ in range(75):
                            if not ((worker and worker.is_alive()) or getattr(workbench,"_report_collection",{}).get("running")):
                                break
                            if workbench.stop_event.wait(1):
                                raise RuntimeError("report collection stopped")
                        # generate() reads the refreshed publication rows, responses
                        # and matched creator overview after the bounded wait.
                    markdown=generate(report,workbench)
                    saved=workbench.history.save(report,MODEL,markdown)
                    report_id=saved["id"]
                    state="completed"
                    detail="报告已保存"
                    if plan["targets"]:
                        with closing(self.connect()) as db:
                            active=db.execute("SELECT enabled FROM report_plan WHERE id=?",(plan["id"],)).fetchone()
                        if not active or not active["enabled"] or workbench.stop_event.is_set():
                            raise RuntimeError("report delivery cancelled")
                        with workbench.notify_lock:
                            results=workbench.notifications.send_bound(plan["targets"],report_summary(saved))
                        state="completed" if all(r["status"]=="sent" for r in results) else "partial"
                        detail=json.dumps(results,ensure_ascii=False)
                except Exception as exc:
                    error=log_error(workbench.logger,exc,"自动运营报告","定时生成或推送")
                    detail=display(error)
                    state="partial" if report_id else "failed"
                with closing(self.connect()) as db,db:
                    db.execute("UPDATE report_run SET status=?,report_id=?,detail=? WHERE plan_id=? AND period_end=?",
                               (state,report_id,detail[:12000],plan["id"],key))
            finally:
                workbench.ai_lock.release()
