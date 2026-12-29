"""Deterministic period reports based on locally collected observations."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
import calendar
import io
import heapq
from .metrics import METRICS, PLATFORMS, Store, instant


def build_report(store: Store, start: datetime, end: datetime,
                 platform: str = "", account: str = "", account_keys=None, directory=None, *, _db=None, _rank=True) -> dict:
    if _db is None:
        with closing(store.connect()) as db:
            return build_report(store,start,end,platform,account,account_keys,directory,_db=db,_rank=_rank)
    a, b = instant(start), instant(end)
    if a >= b:
        raise ValueError("start must precede end")
    if platform and platform not in PLATFORMS:
        raise ValueError("unknown platform")
    # Use equality predicates for selected scopes, instead of OR-with-empty
    # parameters which inhibit index use. A temporary key table also avoids
    # SQLite variable limits for large account groups.
    # Keep legacy rows inspectable in history, but exclude ambiguous XHS traffic
    # from all report totals, comparisons and rankings.
    filters=["1=1"]
    args=[a,b]
    if platform:
        filters.append("k.platform = ?")
        args.append(platform)
    if account:
        filters.append("k.account_id = ?")
        args.append(account)
    if account_keys is not None:
        _db.execute("CREATE TEMP TABLE IF NOT EXISTS report_scope(platform TEXT, account_id TEXT, PRIMARY KEY(platform,account_id)) WITHOUT ROWID")
        _db.execute("DELETE FROM report_scope")
        _db.executemany("INSERT OR IGNORE INTO report_scope VALUES (?,?)",account_keys)
        filters.append("(k.platform,k.account_id) IN (SELECT platform,account_id FROM report_scope)")
    # With a publication catalogue, enumerate verified posts and the fixed
    # metric set. A scan of all historical observations is unnecessary and
    # orphaned snapshots must not introduce works into a publication window.
    if _db.execute("SELECT 1 FROM work_publication LIMIT 1").fetchone():
        metrics=",".join("(?)" for _ in METRICS)
        _db.execute("""CREATE TEMP TABLE IF NOT EXISTS report_keys AS
            WITH fields(metric) AS (VALUES """+metrics+""")
            SELECT p.platform,p.account_id,p.item_id,f.metric,p.published_at AS valid_from
            FROM work_publication p CROSS JOIN fields f
            WHERE p.state='published' AND p.published_at<>''""",METRICS)
    else:
        # Standalone legacy snapshot stores have no publication metadata.
        _db.execute("""CREATE TEMP TABLE IF NOT EXISTS report_keys AS
            SELECT DISTINCT platform,account_id,item_id,metric,'' AS valid_from
            FROM observation INDEXED BY observation_metric_boundary""")
    # Use the same group, account and platform boundary for the separate
    # current reservation count as for the observation totals.
    pending=dict(_db.execute("SELECT state,count(*) FROM work_publication k WHERE k.state IN ('scheduled','unconfirmed') AND "+
                            " AND ".join(filters)+" GROUP BY state",args[2:]))
    endpoint="""SELECT o.rowid FROM observation o INDEXED BY observation_metric_boundary
        WHERE o.platform=k.platform AND o.account_id=k.account_id AND o.item_id=k.item_id
          AND o.metric=k.metric AND o.observed_at>=k.valid_from AND o.observed_at<=?
          AND NOT (o.platform='xhs' AND o.metric='plays' AND o.source='creatorhub_accountwork')
        ORDER BY o.observed_at DESC LIMIT 1"""
    raw = _db.execute("""
        SELECT k.*, f.observed_at AS first_at, l.observed_at AS last_at,
            f.value AS first_value, f.source AS first_source,
            l.value AS last_value, l.source AS last_source
        FROM report_keys k
        LEFT JOIN observation f ON f.rowid=("""+endpoint+""")
        LEFT JOIN observation l ON l.rowid=("""+endpoint+""")
        WHERE """+" AND ".join(filters)+"""
          AND ((k.valid_from>=? AND k.valid_from<?) OR (k.valid_from='' AND l.rowid IS NOT NULL))
        ORDER BY k.valid_from DESC,k.platform,k.account_id,k.item_id,k.metric
    """, (*args,a,b))
    items = {}
    for r in raw:
        key = (r["platform"], r["account_id"], r["item_id"])
        item = items.setdefault(key, {"platform": key[0], "account_id": key[1],
                                       "item_id": key[2], "published_at":r["valid_from"] or None, "metrics": {}})
        # Count a confirmed release even when its first observation is later
        # than the report. A future snapshot cannot supply a historical total.
        if r["last_at"] is None:
            continue
        delta, status = None, "missing"
        if r["first_value"] is not None and r["last_value"] is not None:
            if r["first_at"] == r["last_at"]:
                status = "no_new_observation"
            elif r["first_source"] != r["last_source"]:
                status = "source_changed"
            else:
                delta = r["last_value"] - r["first_value"]
                status = "decreased" if delta < 0 else "observed"
        item["metrics"][r["metric"]] = {
            "start": r["first_value"], "end": r["last_value"], "delta": delta,
            "start_at": r["first_at"], "end_at": r["last_at"], "status": status,
            "source": r["last_source"] if r["first_source"] == r["last_source"] else None,
        }
    missing = {"start": None, "end": None, "delta": None,
               "start_at": None, "end_at": None, "status": "missing", "source": None}
    for item in items.values():
        for metric in METRICS:
            item["metrics"].setdefault(metric, missing.copy())

    def summarize(rows):
        result = {}
        for metric in METRICS:
            entries = [row["metrics"][metric] for row in rows]
            values = [x["delta"] for x in entries if x["delta"] is not None]
            # Cumulative endpoint observations are not period growth. Keep
            # separate coverage and never convert an unknown metric to zero.
            endpoints = [x["end"] for x in entries if x["end"] is not None]
            result[metric] = {
                "end": sum(endpoints) if endpoints else None,
                "end_covered": len(endpoints),
                "delta": sum(values) if values else None,
                "covered": len(values), "total": len(entries),
                "status_counts": dict(Counter(x["status"] for x in entries)),
            }
        return result

    works = list(items.values())
    groups = {}
    platforms = {}
    for row in works:
        groups.setdefault((row["platform"], row["account_id"]), []).append(row)
        platforms.setdefault(row["platform"], []).append(row)
    group_rows = {}
    if directory is not None:
        for row in works:
            key=(row["platform"],row["account_id"])
            meta=directory.get(key)
            group=(meta.get("group_name") or "") if meta else None
            group_rows.setdefault(group,[]).append(row)
    return {
        "start": a, "end": b, "platform": platform, "account": account,
        "work_count": len(works), "account_count": len(groups), "scheduled_count": pending.get("scheduled",0),
        "unconfirmed_count":pending.get("unconfirmed",0),
        "method": "按实际发布时间纳入作品，含开始、不含结束。预约和时间待核实的作品不计入。"
                  "增量仅统计期初、期末可比快照。"+("未提供发布信息的旧快照库仍按观测统计。" if any(not w["published_at"] for w in works) else ""),
        "totals": summarize(works),
        "accounts": [{"platform": p, "account_id": acc, **account_info(directory,p,acc), "work_count": len(rows),
                      "metrics": summarize(rows)} for (p, acc), rows in groups.items()],
        "platforms": [{"platform": p, "work_count": len(rows), "metrics": summarize(rows)}
                      for p, rows in platforms.items()],
        "account_groups": [{"group":g,"account_count":len({(w["platform"],w["account_id"]) for w in rows}),
                            "work_count":len(rows),"metrics":summarize(rows)}
                           for g,rows in sorted(group_rows.items(),key=lambda pair:(pair[0] is None,pair[0] or ""))],
        "rankings": rankings(works) if _rank else {},
        "works": works,
    }


def account_info(directory,platform,account):
    if directory is None:
        return {}
    meta=directory.get((platform,account))
    if not meta:
        return {"account_name":"","group":None}
    return {"account_name":str(meta.get("alias") or meta.get("nickname") or ""),
            "group":str(meta.get("group_name") or "")}


def comparison_scopes(comp):
    yield "全范围",comp["totals"]
    for p in comp["platforms"]:
        yield p["platform"],p["metrics"]
    for a in comp.get("accounts",[]):
        yield a["platform"]+" / "+a["account_id"],a["metrics"]
    for g in comp.get("account_groups",[]):
        yield "分组 / "+("未知分组" if g["group"] is None else g["group"] or "未分组"),g["metrics"]


def safe_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(report: dict) -> bytes:
    out = io.StringIO(newline="")
    w = csv.writer(out)
    w.writerow(["平台", "账号ID", "作品ID", "指标", "期初", "期末", "变化",
                "状态", "实际期初观测UTC", "实际期末观测UTC",
                "请求开始UTC", "请求结束UTC", "发布时间UTC"])
    for row in report["works"]:
        for metric, entry in row["metrics"].items():
            w.writerow([safe_cell(x) for x in (
                row["platform"], row["account_id"], row["item_id"], metric,
                entry["start"], entry["end"], entry["delta"], entry["status"],
                entry["start_at"], entry["end_at"], report["start"], report["end"], row.get("published_at"),
            )])
    if report.get("comparison"):
        comp=report["comparison"]
        w.writerow([])
        w.writerow(["周期比较", comp["mode"], comp["start"], comp["end"], comp["method"]])
        w.writerow(["范围","指标","本期","基期","差额","增长率(%)","匹配作品","共同作品"])
        for label,metrics in comparison_scopes(comp):
            for metric,m in metrics.items():
                w.writerow([safe_cell(label),metric,m["current"],m["previous"],m["difference"],m["percent"],m["matched"],m["common_works"]])
    if report.get("account_groups"):
        w.writerow([])
        w.writerow(["当前账号分组","账号数","作品数","指标","变化","有效作品","总作品"])
        for g in report["account_groups"]:
            for metric,m in g["metrics"].items():
                w.writerow([safe_cell("未知分组" if g["group"] is None else g["group"] or "未分组"),g["account_count"],g["work_count"],metric,m["delta"],m["covered"],m["total"]])
    if report.get("followers"):
        f=report["followers"]
        w.writerow([])
        w.writerow(["粉丝统计",f["start_date"],f["end_date"],f["method"]])
        w.writerow(["平台","账号ID","账号","最新快照日期","最新粉丝","期初粉丝","期末粉丝","净增粉"])
        for row in f["accounts"]:
            w.writerow([safe_cell(row[k]) for k in ("platform","account_id","account_name","latest_date","latest","start","end","delta")])
        w.writerow(["合计","","","","","",f["end"],f["delta"]])
        w.writerow(["覆盖账号","","","","","",f["end_covered"],f["covered"]])
    return out.getvalue().encode("utf-8-sig")

def previous_year(value):
    year=value.year-1
    return value.replace(year=year,day=min(value.day,calendar.monthrange(year,value.month)[1]))


def comparison_window(start,end,mode):
    if mode=="previous":
        return start-(end-start),start
    if mode=="year":
        return previous_year(start),previous_year(end)
    raise ValueError("invalid comparison mode")


def compare_reports(current,previous,mode):
    """Compare only matched works with comparable observations in both periods."""
    def keyed(report):
        return {(r["platform"],r["account_id"],r["item_id"]):r for r in report["works"]}
    a,b=keyed(current),keyed(previous)
    common=set(a)&set(b)
    def summarize(keys):
        result={}
        for metric in METRICS:
            pairs=[]
            for k in keys:
                x,y=a[k]["metrics"][metric],b[k]["metrics"][metric]
                if (x["status"]=="observed" and y["status"]=="observed"
                        and x.get("source") and x["source"]==y.get("source")):
                    pairs.append((x["delta"],y["delta"]))
            now=sum(x for x,y in pairs) if pairs else None
            before=sum(y for x,y in pairs) if pairs else None
            result[metric]={"current":now,"previous":before,
                            "difference":now-before if pairs else None,
                            "percent":round((now-before)/before*100,2) if pairs and before>0 else None,
                            "matched":len(pairs),"common_works":len(keys)}
        return result
    account_groups={}
    account_scopes={}
    platform_scopes={}
    account_meta={(row["platform"],row["account_id"]):row for row in current["accounts"]}
    for k in common:
        account_scopes.setdefault(k[:2],set()).add(k)
        platform_scopes.setdefault(k[0],set()).add(k)
        meta=account_meta.get(k[:2],{})
        if "group" in meta:
            account_groups.setdefault(meta["group"],set()).add(k)
    return {"mode":mode,"start":previous["start"],"end":previous["end"],
            "current_work_count":len(a),"previous_work_count":len(b),"common_works":len(common),
            "method":"仅比较两个期间均有有效且非负累计变化的同一作品；排除缺失、回落、来源变化及无新观测，基期为0时不计算增长率。",
            "totals":summarize(common),
            "accounts":[{"platform":p,"account_id":acc,"metrics":summarize(keys)}
                        for (p,acc),keys in sorted(account_scopes.items())],
            "account_groups":[{"group":g,"metrics":summarize(keys)} for g,keys in sorted(account_groups.items(),key=lambda pair:(pair[0] is None,pair[0] or ""))],
            "platforms":[{"platform":p,"metrics":summarize(keys)}
                         for p,keys in sorted(platform_scopes.items())]}


def weekly_windows(now):
    local=now.astimezone(timezone(timedelta(hours=8)))
    monday=local.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=local.weekday())
    return monday-timedelta(days=7),monday,local

def weekly_summary(store,now,platform,account,account_keys,directory,db):
    previous_start,monday,local=weekly_windows(now)
    previous=build_report(store,previous_start,monday,platform,account,account_keys,directory,_db=db,_rank=False)
    # At the exact boundary there is not yet a current-week interval.
    current=build_report(store,monday,local,platform,account,account_keys,directory,_db=db,_rank=False) if local>monday else None
    def summary(report,start,end):
        return {"start":instant(start),"end":instant(end),
                "work_count":report["work_count"] if report else 0,
                "totals":report["totals"] if report else {m:{"end":None,"delta":None,"end_covered":0,"covered":0,"total":0,"status_counts":{}} for m in METRICS},
                "platforms":report["platforms"] if report else []}
    return {"timezone":"Asia/Shanghai","previous":summary(previous,previous_start,monday),
            "current":summary(current,monday,local),"current_partial":True,
            "method":"北京时间自然周；上周完整、本周截至统计时刻。期末累计不是周新增；无可比较快照时增量未知，不计算整周与未结束周的增长率。"}

def calendar_summary(store,now,platform,account,account_keys,directory,db,weekly):
    """Natural Beijing weeks/months and cumulative endpoints in one read snapshot."""
    local=now.astimezone(timezone(timedelta(hours=8)))
    month=local.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    previous_month=(month-timedelta(days=1)).replace(day=1)
    def summary(start,end):
        if start==end:
            return {"start":instant(start),"end":instant(end),"totals":{
                m:{"delta":None,"covered":0,"total":0} for m in METRICS}}
        r=build_report(store,start,end,platform,account,account_keys,directory,_db=db,_rank=False)
        return {"start":r["start"],"end":r["end"],"totals":r["totals"]}
    current_week=weekly["current"]
    previous_week=weekly["previous"]
    # The all-time card spans every publication, including prior periods.
    latest=summary(datetime(1970,1,1,tzinfo=timezone.utc),local)
    return {"timezone":"Asia/Shanghai",
            "total":{"end":latest["end"],"totals":latest["totals"]},
            "this-week":current_week,"last-week":previous_week,
            "this-month":summary(month,local),
            "last-month":summary(previous_month,month)}


def build_comparison(store,start,end,platform="",account="",mode="",account_keys=None,directory=None,*,weekly_now=None,include_calendar=False):
    # Pin current and prior periods to the same read transaction under WAL.
    with closing(store.connect()) as db:
        db.execute("BEGIN")
        report=build_report(store,start,end,platform,account,account_keys,directory,_db=db)
        if mode:
            a,b=comparison_window(start,end,mode)
            previous=build_report(store,a,b,platform,account,account_keys,directory,_db=db,_rank=False)
            report["comparison"]=compare_reports(report,previous,mode)
        if weekly_now is not None:
            report["weekly"]=weekly_summary(store,weekly_now,platform,account,account_keys,directory,db)
            if include_calendar:
                report["calendar"]=calendar_summary(store,weekly_now,platform,account,account_keys,directory,db,report["weekly"])
        return report

def interaction_rate(row):
    """Interaction events per incremental play, only with aligned observations."""
    metrics=row["metrics"]
    entries=[metrics[k] for k in ("plays","likes","comments","shares","favorites")]
    if any(m["status"]!="observed" or not m.get("source") for m in entries):
        return None
    if len({(m["source"],m["start_at"],m["end_at"]) for m in entries})!=1:
        return None
    plays=entries[0]["delta"]
    if plays<=0:
        return None
    return round(sum(m["delta"] for m in entries[1:])/plays*100,4)


def rankings(works,limit=20):
    result={}
    for metric in (*METRICS,"interaction_rate"):
        eligible=0
        def candidates():
            nonlocal eligible
            for row in works:
                value=interaction_rate(row) if metric=="interaction_rate" else (
                    row["metrics"][metric]["delta"] if row["metrics"][metric]["status"]=="observed" else None)
                if value is not None:
                    eligible+=1
                    yield {"platform":row["platform"],"account_id":row["account_id"],
                           "item_id":row["item_id"],"value":value,
                           "plays":row["metrics"]["plays"]["delta"] if row["metrics"]["plays"]["status"]=="observed" else None}
        # Retain only the best K rows, with the same deterministic tie breaker.
        top=heapq.nsmallest(max(1,limit),candidates(),
                           key=lambda r:(-r["value"],r["platform"],r["account_id"],r["item_id"]))
        result[metric]={"eligible":eligible,"total":len(works),"rows":top if limit>0 else []}
    return result
