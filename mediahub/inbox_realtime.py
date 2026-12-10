"""Optional local subscription to CreatorHub's existing DM event stream.

No platform protocol reimplementation, credentials, or message bodies are
handled here. CreatorHub owns the connection, risk controls and database writes.
"""
from contextlib import closing
import http.client
import sqlite3
import threading
import time

from . import catalog

MAX_STREAMS=4
RENEW_SECONDS=600
MAX_LINE=65536


class InboxRealtime:
    def __init__(self,path):
        self.path=path
        self.lock=threading.Lock()
        self.workers={}
        self.states={}
        self.next_due={}
        with closing(self.connect()) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_realtime(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO inbox_realtime VALUES(1,0)")
            self.enabled=bool(db.execute("SELECT enabled FROM inbox_realtime WHERE id=1").fetchone()[0])

    def connect(self):
        return sqlite3.connect(self.path,timeout=10)

    def public(self):
        with self.lock:
            return {"enabled":self.enabled,"limit":MAX_STREAMS,
                    "accounts":list(self.states.values())}

    def configure(self,enabled):
        if type(enabled) is not bool:
            raise ValueError("无效实时接收设置")
        with self.lock:
            with closing(self.connect()) as db,db:
                db.execute("UPDATE inbox_realtime SET enabled=? WHERE id=1",(int(enabled),))
            self.enabled=enabled
            if not enabled:
                for stop,_ in self.workers.values():
                    stop.set()
        return self.public()

    def set_state(self,ident,state,**extra):
        with self.lock:
            self.states[ident]={**self.states.get(ident,{}),"account_id":ident,
                                "state":state,**extra}

    def tick(self,wb):
        with self.lock:
            enabled=self.enabled
        ready=enabled and not wb.stop_event.is_set() and wb.upstream_status.status(max_age=2)["ready"]
        accounts=catalog.accounts(wb.source,"douyin") if ready else []
        ids=[a["id"] for a in accounts if a["status"]=="active" and type(a["id"]) is int and a["id"]>0]
        now=time.monotonic()
        with self.lock:
            for ident,(stop,worker) in list(self.workers.items()):
                if not worker.is_alive():
                    del self.workers[ident]
                elif ident not in ids or not self.enabled:
                    stop.set()
            for ident in list(self.states):
                if ident not in ids and ident not in self.workers:
                    self.states.pop(ident,None)
                    self.next_due.pop(ident,None)
            if not ready or not self.enabled:
                return
            # Prefer accounts that have not recently occupied a slot.
            due=sorted(ids,key=lambda ident:self.next_due.get(ident,0))
            for ident in due:
                if len(self.workers)>=MAX_STREAMS:
                    break
                if ident in self.workers or now<self.next_due.get(ident,0):
                    continue
                stop=threading.Event()
                worker=threading.Thread(target=self.run,args=(wb,ident,stop),daemon=True)
                self.workers[ident]=(stop,worker)
                try:
                    worker.start()
                except (RuntimeError,OSError):
                    del self.workers[ident]
                    self.next_due[ident]=now+300
                    self.states[ident]={"account_id":ident,"state":"fallback"}

    def run(self,wb,ident,stop):
        conn=None
        delay=300
        self.set_state(ident,"connecting")
        started=time.monotonic()
        try:
            conn=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=40)
            conn.request("GET",f"/api/dm/stream?account_id={ident}",
                         headers={"Accept":"text/event-stream","Connection":"close"})
            response=conn.getresponse()
            if response.status!=200 or not response.getheader("Content-Type","").lower().startswith("text/event-stream"):
                return
            # A ready event only acknowledges the local SSE subscription. It
            # does not prove that the platform WS is connected.
            self.set_state(ident,"subscribed")
            event=""
            has_data=False
            while not stop.is_set() and not wb.stop_event.is_set() and time.monotonic()-started<RENEW_SECONDS:
                line=response.readline(MAX_LINE+1)
                if not line or len(line)>MAX_LINE:
                    break
                line=line.rstrip(b"\r\n")
                if line.startswith(b"event:"):
                    event=line[6:].strip().decode("ascii","replace")[:32]
                elif line.startswith(b"data:"):
                    has_data=True
                elif not line:
                    if has_data and event in ("","message"):
                        self.set_state(ident,"receiving",last_event=int(time.time()))
                    event=""
                    has_data=False
            if time.monotonic()-started>=RENEW_SECONDS:
                delay=60
        except (OSError,http.client.HTTPException,ValueError):
            pass
        finally:
            if conn is not None:
                conn.close()
            self.set_state(ident,"fallback")
            with self.lock:
                self.next_due[ident]=time.monotonic()+delay
