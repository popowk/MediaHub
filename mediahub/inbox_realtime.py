"""Optional local subscription to CreatorHub's existing DM event stream.

No platform protocol reimplementation, credentials, or message bodies are
handled here. CreatorHub owns the connection, risk controls and database writes.
"""
from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
import logging
import socket
import sqlite3
import threading
import time

from . import catalog
from .diagnostics import record, task_detail

MAX_STREAMS=3
RENEW_SECONDS=600
MAX_PRIORITY_WAIT_SECONDS=1800
MAX_LINE=65536
LOCAL_REFUSED_RETRY_SECONDS=30


class InboxRealtime:
    def __init__(self,path,*,on_message=None,notification_routes=None):
        self.path=path
        self.on_message=on_message
        self.notification_routes=notification_routes
        self.eligible_ids=()
        self.priority_ids=set()
        self.lock=threading.RLock()
        self.workers={}
        self.closed=False
        self.stream_sockets={}
        self.states={}
        self.next_due={}
        self.wait_since={}
        self.rotating=set()
        with closing(self.connect()) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox_realtime(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO inbox_realtime VALUES(1,0)")
            self.enabled=bool(db.execute("SELECT enabled FROM inbox_realtime WHERE id=1").fetchone()[0])

    def connect(self):
        return sqlite3.connect(self.path,timeout=10)

    def public(self):
        with self.lock:
            accounts={ident:dict(state) for ident,state in self.states.items()}
            allocated=0
            if self.enabled and not self.closed:
                for ident in self.eligible_ids:
                    state=accounts.setdefault(ident,{"account_id":ident,"state":"waiting"})
                    worker=self.workers.get(ident)
                    active=bool(worker and not worker[0].is_set())
                    allocated+=int(active)
                    state.update(allocated=active,notification_priority=ident in self.priority_ids)
            return {"enabled":self.enabled,"limit":MAX_STREAMS,
                    "eligible_count":len(self.eligible_ids) if self.enabled and not self.closed else 0,
                    "allocated_count":allocated,
                    "accounts":list(accounts.values())}

    def configure(self,enabled):
        if type(enabled) is not bool:
            raise ValueError("无效实时接收设置")
        with self.lock:
            if enabled!=self.enabled:
                with closing(self.connect()) as db,db:
                    db.execute("UPDATE inbox_realtime SET enabled=? WHERE id=1",(int(enabled),))
                self.enabled=enabled
            if not enabled:
                for ident,(stop,_) in self.workers.items():
                    self._stop_worker(ident,stop)
        return self.public()

    def shutdown(self):
        """Stop local subscriptions without changing persisted settings."""
        with self.lock:
            self.closed=True
            for ident,(stop,_) in self.workers.items():
                self._stop_worker(ident,stop)

    def _stop_worker(self,ident,stop):
        # Caller holds self.lock. Shutdown wakes the reader without closing a
        # buffered HTTPResponse from a different thread.
        if stop.is_set():
            return
        stop.set()
        # Local cancellation is not an upstream failure. Once the worker
        # exits it may be scheduled again when enabled and ready.
        self.next_due.pop(ident,None)
        current=self.stream_sockets.get(ident)
        if current and current[0] is stop:
            try:
                current[1].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def set_state(self,ident,state,**extra):
        with self.lock:
            self.states[ident]={**self.states.get(ident,{}),"account_id":ident,
                                "state":state,**extra}

    def tick(self,wb):
        with self.lock:
            enabled=self.enabled and not self.closed
        ready=enabled and not wb.stop_event.is_set() and wb.upstream_status.status(max_age=2)["ready"]
        accounts=catalog.accounts(wb.source,"douyin") if ready else []
        ids=[a["id"] for a in accounts if a["status"]=="active" and type(a["id"]) is int and a["id"]>0]
        now=time.monotonic()
        # Read local notification configuration outside the receiver lock.
        # A platform-wide or all-account route matches every relevant account.
        priority=set()
        if ready and self.notification_routes is not None:
            routes=self.notification_routes().values()
            targets={route.get("account","") for route in routes
                     if route.get("platform","") in ("","douyin")}
            priority={ident for ident in ids if "" in targets or str(ident) in targets}
        with self.lock:
            self.eligible_ids=tuple(ids) if ready and self.enabled and not self.closed else ()
            self.priority_ids=priority.intersection(self.eligible_ids)
            for ident,(stop,worker) in list(self.workers.items()):
                if not worker.is_alive():
                    del self.workers[ident]
                    self.rotating.discard(ident)
                elif ident not in ids or not self.enabled:
                    self._stop_worker(ident,stop)
            for ident in list(self.states):
                if ident in ids or ident in self.workers:
                    continue
                # No account inventory is available while upstream is down
                # or receive is disabled. Retain genuine unexpired cooldowns
                # instead of treating every account as removed.
                if not ready and self.next_due.get(ident,0)>now:
                    continue
                self.states.pop(ident,None)
                self.next_due.pop(ident,None)
            if not ready or not self.enabled or self.closed or wb.stop_event.is_set():
                self.wait_since.clear()
                return
            # Only count eligible, due time waiting for a local slot. Never
            # allow age to override the native or local failure cooldown.
            for ident in list(self.wait_since):
                if ident not in ids or ident in self.workers or now<self.next_due.get(ident,0):
                    self.wait_since.pop(ident,None)
            for ident in ids:
                if ident not in self.workers and now>=self.next_due.get(ident,0):
                    self.wait_since.setdefault(ident,now)
            # Prefer webhook-covered accounts, but let any account waiting
            # at least 30 minutes for a free slot age ahead of priority.
            # Never evict a live stream or override a failure cooldown.
            def order(ident):
                since=self.wait_since.get(ident,now)
                aged=now-since>=MAX_PRIORITY_WAIT_SECONDS
                return (0 if aged else 1 if ident in priority else 2,
                        since if aged else self.next_due.get(ident,0))
            due=sorted(ids,key=order)
            for ident in due:
                if len(self.workers)>=MAX_STREAMS:
                    break
                if ident in self.workers or now<self.next_due.get(ident,0):
                    continue
                stop=threading.Event()
                worker=threading.Thread(target=self.run,args=(wb,ident,stop),daemon=True)
                self.workers[ident]=(stop,worker)
                self.wait_since.pop(ident,None)
                try:
                    worker.start()
                except (RuntimeError,OSError):
                    del self.workers[ident]
                    self.next_due[ident]=now+300
                    self.states[ident]={"account_id":ident,"state":"fallback"}

    def rotation_needed(self,ident,started):
        # The upstream SSE supports indefinite heartbeat-driven subscriptions.
        # Keep healthy streams open when no due account needs their slot.
        now=time.monotonic()
        if now-started<RENEW_SECONDS:
            return False
        with self.lock:
            # Reserve only one retiring slot at a time. Two healthy streams
            # must not both disconnect for the same waiting account.
            if self.rotating or len(self.workers)<MAX_STREAMS:
                return False
            waiting=any(other!=ident and other not in self.workers
                        and other in self.eligible_ids
                        and now>=self.next_due.get(other,0)
                        for other in self.wait_since)
            if waiting:
                self.rotating.add(ident)
            return waiting

    def run(self,wb,ident,stop):
        logger=getattr(wb,"logger",None) or logging.getLogger("mediahub.workbench")
        conn=None
        response=None
        delay=300
        self.set_state(ident,"connecting",native_status="unknown",last_heartbeat=None)
        started=time.monotonic()
        diagnostic_started=time.time()
        context={"platform":"douyin","account_id":ident}
        received_events=0
        heartbeats=0
        native_status=None
        diagnostic_state="connecting"
        exit_reason="unknown"
        task_detail(logger,"dm_realtime","dispatch",**context,state="connecting")
        try:
            if stop.is_set() or wb.stop_event.is_set():
                return
            conn=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=40)
            # Only a refused loopback TCP connection proves the native
            # receiver was never reached. Recover that local failure sooner;
            # retain the full cooldown for all ambiguous/native failures.
            try:
                conn.connect()
            except ConnectionRefusedError:
                delay=LOCAL_REFUSED_RETRY_SECONDS
                exit_reason="local_refused"
                diagnostic_state="unavailable"
                task_detail(logger,"dm_realtime","unavailable",**context,state="unavailable",
                            elapsed_ms=round((time.time()-diagnostic_started)*1000))
                return
            # Register the connected socket before submitting the request.
            # Cancellation during TCP connect must not start a subscription;
            # cancellation during the send can now interrupt its transport.
            # Do not hold the receiver lock across network I/O.
            with self.lock:
                if stop.is_set() or self.closed or wb.stop_event.is_set():
                    return
                if conn.sock is not None:
                    self.stream_sockets[ident]=(stop,conn.sock)
            if stop.is_set() or wb.stop_event.is_set():
                return
            conn.request("GET",f"/api/dm/stream?account_id={ident}",
                         headers={"Accept":"text/event-stream","Connection":"close","User-Agent":"MediaHub-Background-DM/1"})
            if stop.is_set() or wb.stop_event.is_set():
                return
            response=conn.getresponse()
            if stop.is_set() or wb.stop_event.is_set():
                return
            if response.status!=200 or not response.getheader("Content-Type","").lower().startswith("text/event-stream"):
                exit_reason="invalid_response"
                diagnostic_state="unavailable"
                task_detail(logger,"dm_realtime","unavailable",**context,state="unavailable",
                            http_status=response.status,elapsed_ms=round((time.time()-diagnostic_started)*1000))
                return
            # A ready event only acknowledges the local SSE subscription. It
            # does not prove that the platform WS is connected.
            self.set_state(ident,"subscribed")
            diagnostic_state="subscribed"
            task_detail(logger,"dm_realtime","finished",**context,state="subscribed",
                        http_status=response.status,elapsed_ms=round((time.time()-diagnostic_started)*1000))
            event=""
            has_data=False
            receiver_status=None
            receiver_stopped=False
            control_frame=False
            superseded=False
            rotated=False
            while not stop.is_set() and not wb.stop_event.is_set():
                if self.rotation_needed(ident,started):
                    rotated=True
                    exit_reason="rotation"
                    break
                line=response.readline(MAX_LINE+1)
                if stop.is_set() or wb.stop_event.is_set():
                    break
                if not line or len(line)>MAX_LINE:
                    exit_reason="eof" if not line else "oversized"
                    break
                line=line.rstrip(b"\r\n")
                if line.startswith(b":"):
                    heartbeats+=1
                    with self.lock:
                        if ident in self.states:
                            self.states[ident]["last_heartbeat"]=int(time.time())
                if line.startswith(b"event:"):
                    event=line[6:].strip().decode("ascii","replace")[:32]
                elif line.startswith(b"data:"):
                    has_data=True
                    # Only inspect the small local lifecycle signal, never
                    # retain message bodies or log transport payloads.
                    payload=line[5:].strip()
                    if len(payload)<=256 and (b"receiver_stopped" in payload or b"receiver_status" in payload):
                        try:
                            control=json.loads(payload)
                            if isinstance(control,dict) and control.get("type") in ("receiver_stopped","receiver_status"):
                                control_frame=True
                                if type(control.get("account_id")) is int and control["account_id"]==ident:
                                    if control["type"]=="receiver_stopped":
                                        receiver_stopped=True
                                    elif control.get("status") in ("connected","reconnecting"):
                                        receiver_status=control["status"]
                        except (ValueError,RecursionError):
                            pass
                elif not line:
                    if receiver_stopped:
                        exit_reason="receiver_stopped"
                        # Keep the existing genuine failure cooldown, including
                        # native guard deferrals; do not immediately reconnect.
                        break
                    if event=="superseded":
                        superseded=True
                        exit_reason="superseded"
                        # Upstream owns its stream cap. Do not reconnect in a
                        # tight loop or evict another native client.
                        break
                    if receiver_status is not None:
                        if receiver_status!=native_status:
                            native_status=receiver_status
                            self.set_state(ident,"subscribed",native_status=native_status)
                            task_detail(logger,"dm_realtime","finished",**context,state="subscribed",
                                        native_status=native_status,heartbeats=heartbeats,events=received_events)
                    elif has_data and not control_frame and event in ("","message"):
                        received_events+=1
                        diagnostic_state="receiving"
                        self.set_state(ident,"receiving",last_event=int(time.time()))
                        # Signal only; notifications still require committed
                        # incoming rows with real IDs in the local database.
                        if self.on_message is not None:
                            self.on_message()
                    event=""
                    has_data=False
                    receiver_status=None
                    receiver_stopped=False
                    control_frame=False
            if rotated and not receiver_stopped and not superseded:
                delay=60
        except Exception as exc:
            if isinstance(exc,http.client.RemoteDisconnected) and (stop.is_set() or self.closed or wb.stop_event.is_set()):
                # Local shutdown interrupts getresponse(). The finally block
                # records cancellation and releases this exact stream.
                return
            exit_reason="exception"
            diagnostic_state="uncertain"
            detail=record(logger,exc,"CreatorHub","抖音实时私信监听",platform="douyin",account=str(ident),stage="SSE")
            task_detail(logger,"dm_realtime","failed",**context,incident=detail.get("incident"),state="uncertain",
                        elapsed_ms=round((time.time()-diagnostic_started)*1000))
        finally:
            with self.lock:
                current=self.stream_sockets.get(ident)
                if current and current[0] is stop:
                    self.stream_sockets.pop(ident,None)
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    if conn is not None:
                        conn.close()
                finally:
                    with self.lock:
                        # Keep the rotation reservation until tick removes the worker.
                        cancelled=stop.is_set() or self.closed or wb.stop_event.is_set()
                        if cancelled:
                            self.next_due.pop(ident,None)
                            self.states.pop(ident,None)
                            diagnostic_state="cancelled"
                            exit_reason="cancelled"
                        else:
                            self.next_due[ident]=time.monotonic()+delay
                            if exit_reason=="rotation":
                                self.set_state(ident,"waiting",native_status="unknown")
                                diagnostic_state="waiting"
                            else:
                                self.set_state(ident,"fallback",native_status="unknown")
                                if diagnostic_state not in ("uncertain","unavailable"):
                                    diagnostic_state="fallback"
            task_detail(logger,"dm_realtime","finished",**context,state=diagnostic_state,
                        events=received_events,heartbeats=heartbeats,native_status=native_status or "unknown",
                        exit_reason=exit_reason,elapsed_ms=round((time.time()-diagnostic_started)*1000),
                        next_due=int(time.time()+delay) if diagnostic_state!="cancelled" else 0)

def _utc_stamp(value):
    # Upstream stores naive UTC timestamps. Return only a bounded numeric
    # value; do not expose raw upstream errors or socket addresses.
    if not isinstance(value,str) or len(value)>64:
        return None
    try:
        dt=datetime.fromisoformat(value.replace("Z","+00:00"))
        if dt.tzinfo is None:
            dt=dt.replace(tzinfo=timezone.utc)
        stamp=int(dt.timestamp())
        return stamp if 0<stamp<=time.time()+300 else None
    except (ValueError,OverflowError,OSError):
        return None


def xhs_realtime_status(wb, account_id=None):
    """Expose only safe state from CreatorHub's native XHS observer."""
    wb.upstream_status.require()
    settings=catalog.call(wb.upstream_port,"/api/settings/engine",method="GET")
    values=settings.get("values",{})
    monitor=values.get("xhs_dm_monitor_enabled")
    realtime=values.get("xhs_dm_realtime_enabled")
    if type(monitor) is not bool or type(realtime) is not bool:
        raise ValueError("原版小红书实时监控配置不可用")
    result={"enabled":monitor and realtime,"monitor_enabled":monitor,
            "realtime_enabled":realtime,"auto_reply_enabled":values.get("xhs_dm_auto_reply_enabled") is True}
    if account_id is not None:
        if type(account_id) is not int or account_id<=0 or not any(
                a["id"]==account_id and a["platform"]=="xhs" for a in catalog.accounts(wb.source,"xhs")):
            raise ValueError("无效小红书账号")
        data=catalog.call(wb.upstream_port,f"/api/accounts/{account_id}/dm/automation/status",method="GET")
        state=data.get("realtime") or {}
        label=state.get("state")
        result["account"]={"account_id":account_id,"connected":state.get("connected") is True,
            "state":label if label in ("waiting","connecting","connected","reconnecting","logged_out","polling","fallback") else "waiting",
            "last_event":_utc_stamp(state.get("last_push_at")),
            "last_push_read":_utc_stamp(data.get("last_push_at")),
            "last_poll":_utc_stamp(data.get("last_poll_at"))}
    return result


def configure_xhs_realtime(wb, enabled):
    if type(enabled) is not bool:
        raise ValueError("无效小红书实时接收设置")
    wb.upstream_status.require()
    # Update only native read-monitor fields, never auto-reply or risk settings.
    result=catalog.call(wb.upstream_port,"/api/settings/engine",
        {"xhs_dm_monitor_enabled":enabled,"xhs_dm_realtime_enabled":enabled},method="PUT")
    values=result.get("values",{})
    if values.get("xhs_dm_monitor_enabled") is not enabled or values.get("xhs_dm_realtime_enabled") is not enabled:
        raise ValueError("小红书实时配置尚未确认")
    return {"enabled":enabled}
