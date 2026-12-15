"""Periodic local diagnostics for investigating long-running stability."""
import json
from pathlib import Path
import sqlite3
import threading
import time

WORKERS=("worker","inbox_worker","report_worker","notify_scan_worker",
         "notify_worker","comment_notify_worker","interaction_notify_worker")
INTERVAL=600


def sample(wb, started):
    result={"uptime_seconds":max(0,int(time.monotonic()-started)),
            "thread_count":threading.active_count(),
            "workers":{name:bool(getattr(wb,name).is_alive()) for name in WORKERS}}
    files={"metrics":Path(wb.destination),"notifications":Path(wb.dm_queue.path)}
    sizes={}
    for name,path in files.items():
        for suffix,label in (("","db"),("-wal","wal")):
            try:
                sizes[name+"_"+label]=Path(str(path)+suffix).stat().st_size
            except FileNotFoundError:
                sizes[name+"_"+label]=0
            except OSError:
                sizes[name+"_"+label]=None
    result["database_bytes"]=sizes
    try:
        # Short timeout: diagnostics must never contend for a busy writer.
        from contextlib import closing
        with closing(sqlite3.connect(files["notifications"].resolve().as_uri()+"?mode=ro",
                                     uri=True,timeout=0.1)) as db:
            now=int(time.time())
            pending,sending,ready,oldest=db.execute("""SELECT
                COUNT(CASE WHEN status='pending' THEN 1 END),
                COUNT(CASE WHEN status='sending' THEN 1 END),
                COUNT(CASE WHEN status='pending' AND due_at<=? THEN 1 END),
                MIN(CASE WHEN status='pending' AND due_at<=? THEN queued_at END)
                FROM dm_delivery WHERE status IN ('pending','sending')""",(now,now)).fetchone()
        result["dm_queue"]={"pending":pending,"sending":sending,"ready":ready,
                            "retry_waiting":pending-ready,
                            "oldest_ready_seconds":max(0,now-int(oldest)) if oldest is not None else None}
    except (OSError,sqlite3.Error,ValueError,TypeError):
        result["dm_queue"]={"state":"unavailable"}
    return result


def log_sample(wb,started):
    wb.logger.info("runtime detail %s",json.dumps({"health":sample(wb,started)},separators=(",",":")))
