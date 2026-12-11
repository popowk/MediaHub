"""Daily follower snapshots are account-level, never work-level counters."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3

BEIJING = timezone(timedelta(hours=8))

def follower_report(source, start, end, directory, platform="", account="", keys=None, *, now=None):
    # A daily row is mutable during its Beijing calendar day. We cannot
    # reconstruct an intraday value from its creation time.
    first = start.astimezone(BEIJING).date() - timedelta(days=1)
    today = (now or datetime.now(timezone.utc)).astimezone(BEIJING).date()
    last = min(end.astimezone(BEIJING).date(), today) - timedelta(days=1)
    trend_start = max(first, last-timedelta(days=29))
    allowed = {k:v for k,v in directory.items() if
               (not platform or k[0]==platform) and (not account or k[1]==account)
               and (keys is None or k in keys)}
    snapshots = {}
    source = Path(source).resolve()
    if allowed and source.is_file():
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=10)) as db:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accountstatsnapshot'").fetchone()
            if exists:
                # No cookies, raw JSON, or profile credentials enter the report.
                rows=db.execute("""
                    WITH latest AS (
                        SELECT platform,account_id,MAX(date) AS date FROM (
                            SELECT platform,account_id,date
                            FROM accountstatsnapshot
                            WHERE date<=? AND length(date)=10 AND date(date,'+0 days')=date
                            GROUP BY platform,account_id,date
                            HAVING SUM(CASE WHEN typeof(follower_count)='integer' AND follower_count>0
                                            THEN 0 ELSE 1 END)=0
                               AND MIN(follower_count)=MAX(follower_count)
                        ) GROUP BY platform,account_id
                    )
                    SELECT s.platform,s.account_id,s.date,s.follower_count
                    FROM accountstatsnapshot s
                    LEFT JOIN latest l ON l.platform=s.platform AND l.account_id=s.account_id AND l.date=s.date
                    WHERE s.date<=? AND (s.date>=? OR s.date=? OR l.date IS NOT NULL)
                """,(last.isoformat(),last.isoformat(),trend_start.isoformat(),first.isoformat()))
                for p,a,d,v in rows:
                    k=(p,str(a))
                    if k not in allowed or not isinstance(d,str) or len(d)!=10:
                        continue
                    try:
                        if date.fromisoformat(d).isoformat()!=d:
                            continue
                    except ValueError:
                        continue
                    snapshots.setdefault(k,{}).setdefault(d,set()).add(v if type(v) is int and v>0 else None)
    def count(values):
        # Old snapshots default to zero; conflicting duplicate rows or zeros
        # cannot prove an actual zero-follower account.
        return next(iter(values)) if len(values)==1 and None not in values else None
    accounts=[]
    dates={}
    for (p,a),meta in sorted(allowed.items()):
        by_day=snapshots.get((p,a),{})
        known={d:count(v) for d,v in by_day.items()}
        recent=max((d for d,v in known.items() if v is not None),default=None)
        left=known.get(first.isoformat())
        right=known.get(last.isoformat()) if first<=last else None
        delta=right-left if first<last and left is not None and right is not None else None
        current=meta.get("follower_count")
        current=current if type(current) is int and current>0 else None
        accounts.append({"current_account_count":current,"platform":p,"account_id":a,"account_name":meta.get("alias") or meta.get("nickname") or a,
                         "latest":known.get(recent),"latest_date":recent,"start":left,"end":right,"delta":delta})
        for day,v in known.items():
            if trend_start.isoformat()<=day<=last.isoformat() and v is not None:
                dates.setdefault(day,[]).append(v)
    changes=[a["delta"] for a in accounts if a["delta"] is not None]
    # For a cross-account total, use only the same end date. Never sum
    # observations from different days and call that a period endpoint.
    endpoints=[a["end"] for a in accounts if a["end"] is not None]
    return {"start_date":first.isoformat(),"end_date":last.isoformat(),
            "total_accounts":len(accounts),"end":sum(endpoints) if endpoints else None,
            "end_covered":len(endpoints),"delta":sum(changes) if changes else None,
            "covered":len(changes),"accounts":accounts,
            "trend":[{"date":d,"value":sum(v),"covered":len(v)} for d,v in sorted(dates.items())],
            "method":"北京时间已结束自然日的账号快照；期初和期末必须有对应日期的有效记录才计算净增粉，允许负值；缺失、默认零和冲突数据不推算。"}
