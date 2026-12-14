"""Video-channel login alerts from explicit local auth evidence only.

No extra platform requests. One attempt per matching webhook per outage;
persist claims before delivery to avoid duplicate uncertain HTTP sends.
"""
from contextlib import closing
import json
import sqlite3
import time
from . import catalog
from .notifications import beijing_time, deliver
from .diagnostics import record


def record_logout(path,account):
    if not path or type(account) is not int or account<=0:
        return
    try:
        with closing(sqlite3.connect(path,timeout=2)) as db,db:
            db.execute("""INSERT INTO channels_login_signal(account_id,stamp) VALUES(?,?)
                ON CONFLICT(account_id) DO UPDATE SET stamp=MAX(stamp,excluded.stamp)""",(account,time.time()))
    except sqlite3.Error:
        # The ordinary local account state and guarded poll remain available.
        return


class ChannelLoginAlerts:
    def __init__(self,path):
        self.path=path
        with closing(self.connect()) as db,db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS channels_login_signal(account_id INTEGER PRIMARY KEY,stamp REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS channels_login_outage(account_id INTEGER PRIMARY KEY,started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS channels_login_delivery(account_id INTEGER NOT NULL,route_id TEXT NOT NULL,
                    PRIMARY KEY(account_id,route_id));
            """)

    def connect(self):
        return sqlite3.connect(self.path,timeout=5)

    def tick(self,wb):
        if wb.stop_event.is_set() or not wb.source.is_file():
            return
        routes=wb.notifications.routes()
        accounts=catalog.accounts(wb.source,"shipinhao")
        now=time.time()
        with closing(self.connect()) as db,db:
            signals=dict(db.execute("SELECT account_id,stamp FROM channels_login_signal"))
            polls={}
            for ident,raw in db.execute("SELECT account_id,result FROM inbox_poll_account WHERE platform='shipinhao'"):
                try:
                    data=json.loads(raw)
                    if isinstance(data,dict):
                        polls[ident]=data
                except (TypeError,ValueError):
                    continue
            for account in accounts:
                ident=account["id"]
                status=account["status"]
                if status not in ("active","invalid"):
                    continue
                poll=polls.get(ident,{})
                stamp=poll.get("finished")
                stamp=stamp if type(stamp) in (int,float) and stamp<=now+5 else 0
                native=signals.get(ident,0)
                # Persist explicit poll evidence too: a later network error
                # must not erase an unresolved logout or cause another alert.
                if poll.get("state")=="login_required" and stamp>native:
                    native=stamp
                    db.execute("""INSERT INTO channels_login_signal VALUES(?,?)
                        ON CONFLICT(account_id) DO UPDATE SET stamp=MAX(stamp,excluded.stamp)""",(ident,stamp))
                # A later successful guarded collection establishes recovery.
                bad=status=="invalid" or (native>0 and not (
                    poll.get("state") in ("collected","empty") and stamp>native))
                if bad:
                    db.execute("INSERT OR IGNORE INTO channels_login_outage VALUES(?,?)",(ident,now))
                elif status=="active":
                    db.execute("DELETE FROM channels_login_outage WHERE account_id=?",(ident,))
                    db.execute("DELETE FROM channels_login_delivery WHERE account_id=?",(ident,))
                    if native and stamp>native and poll.get("state") in ("collected","empty"):
                        db.execute("DELETE FROM channels_login_signal WHERE account_id=? AND stamp<=?",(ident,stamp))
            outages=dict(db.execute("SELECT account_id,started FROM channels_login_outage"))
            delivered=set(db.execute("SELECT account_id,route_id FROM channels_login_delivery"))
        # Only two sends per tick so a large destination list cannot monopolize
        # the regular notification worker. Never replay uncertain attempts.
        budget=2
        for account in accounts:
            ident=account["id"]
            if ident not in outages:
                continue
            for name,route in routes.items():
                route_id=route.get("route_id")
                if (not route_id or (ident,route_id) in delivered
                        or route.get("platform") not in ("","shipinhao")
                        or (route.get("account") and route["account"]!=str(ident))):
                    continue
                if budget<=0 or wb.stop_event.is_set():
                    return
                target=wb.notifications.route_target(name,route_id)
                if target is None:
                    continue
                with closing(self.connect()) as db,db:
                    claimed=db.execute("INSERT OR IGNORE INTO channels_login_delivery VALUES(?,?)",(ident,route_id)).rowcount
                if not claimed:
                    continue
                budget-=1
                label=str(account.get("alias") or account.get("nickname") or "未命名账号")[:100]
                message=("MediaHub 视频号掉线提醒\n账号："+label+"\n时间（北京时间）："+
                         beijing_time(outages[ident])+"\n登录状态已失效，请重新登录视频号。登录恢复后将继续按原采集规则收取。")
                try:
                    deliver(target,message)
                    wb.logger.info("video-channel login alert delivered account=%s",ident)
                except Exception as exc:
                    record(wb.logger,exc,"视频号掉线提醒","通知发送结果未确认",account=str(ident))
