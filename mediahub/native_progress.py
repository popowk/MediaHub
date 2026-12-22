"""Observe native asynchronous task state without submitting platform requests."""
from collections import OrderedDict
from datetime import datetime
import re
import time
from . import catalog
from .diagnostics import record, task_detail

KEY=re.compile(r"(dm_sync|work_comments_sync):([1-9][0-9]{0,11})")
STATES={"queued":"submitted","running":"running","waiting_user":"deferred",
        "blocked":"deferred","completed":"completed","failed":"failed",
        "skipped":"skipped","canceled":"canceled"}
TERMINAL={"completed","failed","skipped","canceled"}
PLATFORMS={"douyin","xhs","shipinhao","kuaishou","tiktok","bilibili",
           "instagram","twitter","facebook","youtube","rednote"}

def identity(row):
    if not isinstance(row,dict):
        return None
    key=row.get("task_key")
    match=KEY.fullmatch(key) if isinstance(key,str) else None
    started=row.get("started_at")
    if not match or not isinstance(started,str) or not 10<=len(started)<=40:
        return None
    try:
        datetime.fromisoformat(started.replace("Z","+00:00"))
    except ValueError:
        return None
    platform=row.get("platform")
    account=row.get("account_id")
    if not isinstance(platform,str) or platform not in PLATFORMS or type(account) is not int or not 0<account<=10**12:
        return None
    kind,ident=match.group(1),int(match.group(2))
    context={"platform":platform,"account_id":account}
    if kind=="dm_sync":
        if row.get("category")!="dm_sync" or account!=ident:
            return None
        task="dm_collect"
    else:
        extra=row.get("extra")
        if (row.get("category")!="works_sync" or not isinstance(extra,dict)
                or extra.get("kind")!="work_comments" or type(extra.get("work_id")) is not int
                or extra["work_id"]!=ident):
            return None
        task="comment_collect"
        context["work_id"]=ident
    status=row.get("status")
    if not isinstance(status,str) or status not in STATES:
        return None
    return (key,started),task,context,status

class NativeProgress:
    def __init__(self):
        self.next_tick=0.0
        self.seen=OrderedDict()
        self.primed=False
        self.unavailable=False

    def observe(self,logger,rows):
        if not isinstance(rows,list):
            raise ValueError("invalid native progress response")
        for row in rows[:500]:
            item=identity(row)
            if item is None:
                continue
            key,task,context,status=item
            if self.seen.get(key)==status:
                continue
            self.seen[key]=status
            self.seen.move_to_end(key)
            if not self.primed and status in TERMINAL:
                continue
            extra=row.get("extra")
            result=extra.get("result") if isinstance(extra,dict) else None
            if not isinstance(result,dict):
                result={}
            elapsed=row.get("elapsed_seconds")
            task_detail(logger,task,
                "finished" if status in TERMINAL else "deferred" if status in ("blocked","waiting_user") else "dispatch",
                **context,state=STATES[status],
                elapsed_ms=elapsed*1000 if type(elapsed) is int and 0<=elapsed<=10**9 else None,
                fetched=result.get("fetched"),added=result.get("added"),messages=result.get("messages"),
                source=result.get("source"),configured_mode=result.get("configured_mode"),
                partial=result.get("partial"))
        self.primed=True
        while len(self.seen)>2048:
            self.seen.popitem(last=False)

    def tick(self,wb,now=None,*,rows=None):
        now=time.monotonic() if now is None else now
        if wb.stop_event.is_set() or now<self.next_tick:
            return
        self.next_tick=now+30
        if rows is None and not wb.upstream_status.status(max_age=2)["ready"]:
            return
        try:
            if rows is None:
                data=catalog.call(wb.upstream_port,"/api/progress/tasks",method="GET",timeout=3)
                rows=data.get("tasks") if isinstance(data,dict) else None
            self.observe(wb.logger,rows)
        except (OSError,ValueError,TypeError) as exc:
            if not self.unavailable:
                record(wb.logger,exc,"CreatorHub","后台活动任务日志")
            self.unavailable=True
            return
        self.unavailable=False
