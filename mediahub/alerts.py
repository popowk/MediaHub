"""Daily opt-in anomaly rules using comparable observed work cohorts."""
from __future__ import annotations
from contextlib import closing
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sqlite3
import uuid

from . import catalog
from .metrics import METRICS,PLATFORMS,instant
from .notifications import beijing_time, account_display, PLATFORM_NAMES
from .report import build_report
from .diagnostics import record,display

LABELS={"plays":"播放","likes":"点赞","comments":"评论","shares":"分享","favorites":"收藏","reads":"阅读","impressions":"曝光"}
DAY=timedelta(days=1)
FRESH=timedelta(hours=6)

def boundary(now,offset):
    local=now.astimezone(timezone(timedelta(minutes=offset)))
    return local.replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)

def evaluate(store,end,plan):
    mid=end-DAY
    start=mid-DAY
    metric=plan["metric"]
    current=build_report(store,mid,end,plan["platform"],str(plan["account_id"]))
    previous=build_report(store,start,mid,plan["platform"],str(plan["account_id"]))
    old={r["item_id"]:r["metrics"][metric] for r in previous["works"]}
    new={r["item_id"]:r["metrics"][metric] for r in current["works"]}
    # Denominator includes works observed recently, even if a value is null.
    cohort={k for k in old.keys()|new.keys() if any(
        m and m["end_at"] and m["end_at"]>instant(start)
        for m in (old.get(k),new.get(k)))}
    pairs=[]
    for k in cohort:
        a,b=old.get(k),new.get(k)
        if not a or not b or a["status"]!="observed" or b["status"]!="observed":
            continue
        if not a["source"] or a["source"]!=b["source"] or a["end_at"]!=b["start_at"]:
            continue
        stamps=(a["start_at"],a["end_at"],b["end_at"])
        if not all(instant(t-FRESH)<=s<=instant(t) for s,t in zip(stamps,(start,mid,end))):
            continue
        pairs.append((a["delta"],b["delta"]))
    before=sum(a for a,b in pairs)
    after=sum(b for a,b in pairs)
    result={"matched":len(pairs),"total":len(cohort),"previous":before if pairs else None,
            "current":after if pairs else None,"percent":None,"status":"insufficient"}
    if not cohort or len(pairs)*5<len(cohort)*4 or before<plan["minimum"]:
        return result
    pct=(after-before)*100/before
    result["percent"]=round(pct,2)
    result["status"]="alert" if abs(pct)>=plan["threshold"] else "normal"
    return result

class Alerts:
    def __init__(self,path):
        self.path=Path(path)
        with closing(self.connect()) as db,db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS anomaly_plan(
                id TEXT PRIMARY KEY,config TEXT NOT NULL,enabled INTEGER NOT NULL,
                active_since TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS anomaly_run(
                plan_id TEXT NOT NULL,period_end TEXT NOT NULL,status TEXT NOT NULL,
                config TEXT NOT NULL,evidence TEXT NOT NULL,detail TEXT NOT NULL,
                PRIMARY KEY(plan_id,period_end));
              UPDATE anomaly_run SET status='uncertain',detail='服务在检测或推送期间停止；不会重复推送'
                WHERE status IN ('running','sending');
            """)

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def plans(self):
        with closing(self.connect()) as db:
            return [{"id":r["id"],"enabled":bool(r["enabled"]),"active_since":r["active_since"],
                     **json.loads(r["config"])} for r in db.execute("SELECT * FROM anomaly_plan ORDER BY active_since DESC")]

    def public(self):
        with closing(self.connect()) as db:
            runs=[{**dict(r),"config":json.loads(r["config"]),"evidence":json.loads(r["evidence"])}
                  for r in db.execute("SELECT * FROM anomaly_run ORDER BY period_end DESC LIMIT 100")]
        return {"plans":[{**p,"targets":list(p["targets"])} for p in self.plans()],"runs":runs}

    def create(self,payload,wb,now=None):
        account=payload.get("account_id")
        metric=payload.get("metric")
        threshold=payload.get("threshold")
        minimum=payload.get("minimum")
        offset=payload.get("offset")
        targets=payload.get("targets",[])
        if (type(account) is not int or account<=0 or metric not in METRICS
                or type(threshold) is not int or not 10<=threshold<=1000
                or type(minimum) is not int or not 1<=minimum<=1000000000
                or type(offset) is not int or not -720<=offset<=840
                or not isinstance(targets,list) or len(targets)>20
                or any(not isinstance(n,str) for n in targets)):
            raise ValueError("invalid anomaly rule")
        found=next((a for a in catalog.accounts(wb.source) if a["id"]==account),None)
        if not found:
            raise ValueError("account missing or inactive")
        config={"account_id":account,"platform":found["platform"],"metric":metric,
                "threshold":threshold,"minimum":minimum,"offset":offset,
                "targets":wb.notifications.bind_report_targets(targets)}
        now=now or datetime.now(timezone.utc)
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM anomaly_plan").fetchone()[0]>=20:
                raise ValueError("too many anomaly rules")
            db.execute("INSERT INTO anomaly_plan VALUES (?,?,1,?)",
                       (uuid.uuid4().hex,json.dumps(config,ensure_ascii=False),instant(now)))
        return self.public()

    def enable(self,ident,enabled,now=None):
        if not isinstance(ident,str) or type(enabled) is not bool:
            raise ValueError("invalid anomaly rule")
        with closing(self.connect()) as db,db:
            if db.execute("UPDATE anomaly_plan SET enabled=?,active_since=? WHERE id=?",
                          (int(enabled),instant(now or datetime.now(timezone.utc)),ident)).rowcount!=1:
                raise ValueError("anomaly rule not found")
        return self.public()

    def delete(self,ident):
        if not isinstance(ident,str):
            raise ValueError("invalid anomaly rule")
        with closing(self.connect()) as db,db:
            db.execute("DELETE FROM anomaly_plan WHERE id=?",(ident,))
        return self.public()

    def finish(self,ident,end,status,evidence,detail):
        with closing(self.connect()) as db,db:
            db.execute("UPDATE anomaly_run SET status=?,evidence=?,detail=? WHERE plan_id=? AND period_end=?",
                       (status,json.dumps(evidence,ensure_ascii=False),detail[:12000],ident,end))

    def tick(self,wb,now=None):
        now=now or datetime.now(timezone.utc)
        if wb.stop_event.is_set():
            return
        # Evaluate at most one due rule per tick, with no historical backfill.
        for p in self.plans():
            if not p["enabled"]:
                continue
            end=boundary(now,p["offset"])
            key=instant(end)
            if key<p["active_since"] or now<end+timedelta(minutes=30):
                continue
            public={k:p[k] for k in ("platform","account_id","metric","threshold","minimum","offset")}
            with closing(self.connect()) as db,db:
                claimed=db.execute("""INSERT OR IGNORE INTO anomaly_run
                    SELECT ?,?,'running',?,'{}','' WHERE EXISTS
                    (SELECT 1 FROM anomaly_plan WHERE id=? AND enabled=1 AND active_since=?)""",
                    (p["id"],key,json.dumps(public),p["id"],p["active_since"])).rowcount
            if not claimed:
                continue
            evidence={}
            try:
                evidence=evaluate(wb.store,end,p)
                state=evidence["status"]
                detail="未达到阈值" if state=="normal" else "基期量不足或近期作品匹配覆盖不足80%，不判断" if state=="insufficient" else "达到变化阈值"
                if state=="alert" and p["targets"]:
                    with closing(self.connect()) as db:
                        active=db.execute("SELECT enabled,active_since FROM anomaly_plan WHERE id=?",(p["id"],)).fetchone()
                    if not active or not active["enabled"] or active["active_since"]!=p["active_since"] or wb.stop_event.is_set():
                        self.finish(p["id"],key,"cancelled",evidence,"规则已停用或服务停止，取消推送")
                        return
                    self.finish(p["id"],key,"sending",evidence,"开始推送")
                    msg=(f"MediaHub 数据变化提醒\n平台：{PLATFORM_NAMES.get(p['platform'],p['platform'])} / 账号：{account_display(wb.source,p['platform'],p['account_id'])}\n"
                         f"指标：{LABELS[p['metric']]}增量\n本期：{evidence['current']} / 基期：{evidence['previous']}\n"
                         f"变化：{evidence['percent']:+.2f}%（阈值 {p['threshold']}%）\n"
                         f"匹配作品：{evidence['matched']}/{evidence['total']}\n"
                         f"本期结束（北京时间）：{beijing_time(key)}\n仅比较同一作品的可比较快照；边界允许6小时偏差，不代表全账号完整流量。")
                    results=wb.notifications.send_bound(p["targets"],msg)
                    state="sent" if results and all(r["status"]=="sent" for r in results) else "partial"
                    detail=json.dumps(results,ensure_ascii=False)
                self.finish(p["id"],key,state,evidence,detail)
            except Exception as exc:
                error=record(wb.logger,exc,"数据异常提醒","比较或推送",account=str(p["account_id"]),platform=p["platform"])
                self.finish(p["id"],key,"failed",evidence,display(error))
            return
