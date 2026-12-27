"""Persistent, bounded private inbox polling through CreatorHub's existing read guard."""
from __future__ import annotations

from contextlib import closing
import http.client
import hashlib
from urllib.parse import quote
import json
import sqlite3
import threading
import time

from . import catalog
from .native_gateway import dm_sync_result
from .diagnostics import record, task_detail

SUPPORTED=("douyin","xhs")
INTERVALS=(5,10,15,30,60)
CHANNELS_MANUAL_INTERVAL=300
CHANNELS_AUTO_INTERVAL=300
LOCAL_RECONNECT_SECONDS=60


def _channels_local_gap(raw):
    """Only the exact no-read receipt from the local Channels scheduler."""
    try:
        entries=json.loads(raw,object_pairs_hook=list)
        if not isinstance(entries,list) or len(entries)!=4:
            return False
        receipt=dict(entries)
    except (TypeError,ValueError,UnicodeError):
        return False
    return (receipt.get("ok") is True and receipt.get("skipped") is True
            and type(receipt.get("fetched")) is int and receipt["fetched"]==0
            and receipt.get("reason") in ("kind_gap","operation_pacing",
                                         "尚未达到该操作最小间隔","账号操作节奏等待中"))


class InboxSync:
    def __init__(self,path=None):
        self.lock=threading.Lock()
        self.gate=threading.Lock()
        self.running=False
        self.results={}
        self.next_due={}
        self.history_due={}
        self.history_prune_at=0
        self.state="idle"
        self.path=path
        self.enabled=True
        self.channels_enabled=False
        self.minutes=15
        self.next_tick=0.0
        self._last_channels_health=None
        if path is not None:
            with closing(self.connect()) as db,db:
                db.execute("CREATE TABLE IF NOT EXISTS inbox_poll_config(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL,minutes INTEGER NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS inbox_poll_account(account_id INTEGER PRIMARY KEY,platform TEXT NOT NULL,due REAL NOT NULL,result TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS inbox_history_due(key TEXT PRIMARY KEY,due REAL NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS inbox_history_expiry ON inbox_history_due(due)")
                db.execute("DELETE FROM inbox_history_due WHERE due<=?",(time.time(),))
                self.history_due=dict(db.execute("SELECT key,due FROM inbox_history_due"))
                db.execute("CREATE TABLE IF NOT EXISTS inbox_channels_config(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL)")
                db.execute("INSERT OR IGNORE INTO inbox_channels_config VALUES(1,0)")
                self.channels_enabled=bool(db.execute("SELECT enabled FROM inbox_channels_config WHERE id=1").fetchone()[0])
                db.execute("INSERT OR IGNORE INTO inbox_poll_config VALUES(1,1,15)")
                self.enabled,self.minutes=db.execute("SELECT enabled,minutes FROM inbox_poll_config WHERE id=1").fetchone()
                for ident,platform,due,raw in db.execute("SELECT account_id,platform,due,result FROM inbox_poll_account"):
                    if platform=="kuaishou":
                        continue
                    result=json.loads(raw)
                    if result.get("state")=="syncing":
                        result["state"]="uncertain"
                    # Migrate only completed successful reads from the old hourly policy.
                    # Never shorten explicit risk deferrals or failed/interrupted reads.
                    if platform=="shipinhao" and result.get("platform")==platform and result.get("state") in ("collected","empty"):
                        finished=result.get("finished")
                        if type(finished) in (int,float) and finished>0:
                            due=min(due,finished+CHANNELS_AUTO_INTERVAL)
                            result["next_due"]=due
                    self.results[ident]=result
                    self.next_due[ident]=due

    def connect(self):
        return sqlite3.connect(self.path,timeout=15)

    @staticmethod
    def manual_due(platform,previous,due):
        # Manual retry policy is independent of the background failure cooldown.
        # Keep the full cooldown for explicit platform
        # deferrals, auth/verification, rate limits and uncertain outcomes.
        if platform!="shipinhao" or previous.get("platform")!=platform:
            return due
        state=previous.get("state")
        retryable=(state in ("collected","empty") or
                   (state=="upstream_error" and previous.get("http_status")==400
                    and (previous.get("remote_http") in (None,400)
                         # Legacy adapters rejected successful HTTP 201 before parsing.
                         or (previous.get("remote_http")==201 and previous.get("stage") in
                             ("get-finder-username","get-history-msg","get-new-msg","get-session-info")))
                    and previous.get("business_code") is None))
        finished=previous.get("finished")
        if retryable and type(finished) in (int,float) and finished>0:
            return min(due,finished+CHANNELS_MANUAL_INTERVAL)
        return due

    @staticmethod
    def failure_retry_at(previous):
        # Only ordinary completed read failures are eligible. Never override
        # upstream deferrals, authentication, verification, rate limits or
        # ambiguous/interrupted operations.
        if previous.get("state") not in ("upstream_error","invalid_response","not_captured","error"):
            return None
        if previous.get("business_code") is not None:
            return None
        for key in ("http_status","remote_http"):
            status=previous.get(key)
            if status is not None and status not in (200,201,400,500,502,504):
                return None
        finished=previous.get("finished")
        return finished if type(finished) in (int,float) and finished>0 else None

    def public(self):
        from .shipinhao_live import public_status
        with self.lock:
            return {"channels_live":public_status(self.path,bool(self.enabled and self.channels_enabled)),
                    "state":self.state,"running":self.running,"enabled":bool(self.enabled),
                    "minutes":self.minutes,"channels_enabled":self.channels_enabled,"channels_minimum_minutes":CHANNELS_AUTO_INTERVAL//60,
                    "channels_manual_minimum_minutes":CHANNELS_MANUAL_INTERVAL//60,
                    "accounts":[{**r,"manual_next_due":self.manual_due(r["platform"],r,self.next_due.get(ident,0))} for ident,r in self.results.items()],
                    "supported":list(SUPPORTED)}

    def configure(self,enabled,minutes,channels_enabled=None):
        if type(enabled) is not bool or type(minutes) is not int or minutes not in INTERVALS:
            raise ValueError("私信同步周期必须为5、10、15、30或60分钟")
        if channels_enabled is not None and type(channels_enabled) is not bool:
            raise ValueError("无效视频号自动收取设置")
        with self.lock:
            # Apply a shorter user-selected interval to completed successful
            # reads immediately, including the persisted per-account schedule.
            # Never shorten upstream deferrals, failure or history cooldowns.
            revised={}
            if minutes<self.minutes:
                for ident,entry in self.results.items():
                    finished=entry.get("finished")
                    if (entry.get("platform") in SUPPORTED
                            and entry.get("state") in ("collected","empty")
                            and not entry.get("history_deferred") and not entry.get("history_failed")
                            and type(finished) in (int,float) and finished>0):
                        due=min(self.next_due.get(ident,0),finished+minutes*60)
                        if due<self.next_due.get(ident,0):
                            revised[ident]=(due,{**entry,"next_due":due})
            if self.path is not None:
                with closing(self.connect()) as db,db:
                    db.execute("UPDATE inbox_poll_config SET enabled=?,minutes=? WHERE id=1",(int(enabled),minutes))
                    if channels_enabled is not None:
                        db.execute("UPDATE inbox_channels_config SET enabled=? WHERE id=1",(int(channels_enabled),))
                    for ident,(due,entry) in revised.items():
                        db.execute("UPDATE inbox_poll_account SET due=?,result=? WHERE account_id=? AND platform=?",
                                   (due,json.dumps(entry,ensure_ascii=False),ident,entry["platform"]))
            for ident,(due,entry) in revised.items():
                self.next_due[ident]=due
                self.results[ident]=entry
            if channels_enabled is not None:
                self.channels_enabled=channels_enabled
            self.enabled,self.minutes=enabled,minutes
            self.next_tick=0.0
        return self.public()

    def save(self,ident,platform,result,due):
        with self.lock:
            entry={"account_id":ident,"platform":platform,**result}
            if self.path is not None:
                with closing(self.connect()) as db,db:
                    db.execute("INSERT OR REPLACE INTO inbox_poll_account VALUES(?,?,?,?)",
                               (ident,platform,due,json.dumps(entry,ensure_ascii=False)))
            self.results[ident]=entry
            self.next_due[ident]=due

    def log_channels_health(self,wb):
        # The observer lives in the CreatorHub process. Its atomic status
        # file is already allowlisted; log transitions, not every heartbeat.
        if self.path is None:
            return
        from .shipinhao_live import public_status
        with self.lock:
            active=bool(self.enabled and self.channels_enabled)
        if not active and self._last_channels_health is None:
            return
        health=public_status(self.path,active)
        signature=tuple(health.get(k) for k in ("state","account_id","reason","last_message",
                    "native_schema","last_native_row_count","last_native_verified_count","last_identity_pending","network_failures"))
        if signature==self._last_channels_health:
            return
        self._last_channels_health=signature
        task_detail(wb.logger,"dm_realtime","finished",platform="shipinhao",
            account_id=health.get("account_id"),state=health.get("state"),
            exit_reason=health.get("reason"),source="browser",
            heartbeat=health.get("heartbeat"),last_response=health.get("last_response"),
            last_message=health.get("last_message"),native_schema=health.get("native_schema"),
            native_rows=health.get("last_native_row_count"),verified_rows=health.get("last_native_verified_count"),
            identity_pending=health.get("last_identity_pending"),network_failures=health.get("network_failures"))

    def tick(self,wb):
        self.log_channels_health(wb)
        # One scheduler worker, independent of page visibility.
        with self.lock:
            if not self.enabled or self.running or time.monotonic()<self.next_tick:
                return
            self.next_tick=time.monotonic()+30
        self.start(wb,automatic=True)

    def start(self,wb,automatic=False):
        with self.lock:
            if self.running or wb.stop_event.is_set() or (automatic and not self.enabled):
                return False
            self.running=True
            self.state="checking"
        try:
            threading.Thread(target=self.run,args=(wb,),kwargs={"automatic":automatic},daemon=True).start()
        except (OSError,RuntimeError):
            with self.lock:
                self.running=False
                self.state="worker_error"
            raise
        return True

    def history_key(self,account,conv):
        return hashlib.sha256(json.dumps([account["platform"],account["id"],conv],ensure_ascii=False).encode()).hexdigest()

    def reserve_history(self,account,conv,now,interval=900):
        key=self.history_key(account,conv)
        with self.lock:
            if self.history_due.get(key,0)>now:
                return False
            # Expiry is checked per key above regardless of when pruning runs.
            # Batch garbage collection rather than rebuilding the dictionary
            # and issuing a DELETE on every successful history reservation.
            prune=now>=self.history_prune_at
            due=now+interval
            if self.path is not None:
                with closing(self.connect()) as db,db:
                    if prune:
                        db.execute("DELETE FROM inbox_history_due WHERE due<=?",(now,))
                    db.execute("INSERT OR REPLACE INTO inbox_history_due VALUES(?,?)",(key,due))
            if prune:
                self.history_due={k:v for k,v in self.history_due.items() if v>now}
                self.history_prune_at=now+60
            self.history_due[key]=due
            return True

    def history_candidates(self,wb,account):
        # Compare the latest known real message with the conversation summary.
        # A placeholder is not a history record. Prefer changed conversations,
        # then recent threads whose history has never been filled.
        # The caller only distinguishes fewer than ten from at least ten.
        # Stop counting at ten; keep the exact latest timestamp separately.
        return catalog.rows(wb.source,"""SELECT c.conv_id,c.last_time,
            (SELECT COUNT(*) FROM (SELECT 1 FROM dmmessage m WHERE m.account_id=c.account_id
             AND m.platform=c.platform AND m.conv_id=c.conv_id AND m.msg_id NOT LIKE 'last:%'
             LIMIT 10)) AS known,
            (SELECT MAX(m.create_time) FROM dmmessage m WHERE m.account_id=c.account_id
             AND m.platform=c.platform AND m.conv_id=c.conv_id AND m.msg_id NOT LIKE 'last:%') AS newest
            FROM dmconversation c WHERE c.account_id=? AND c.platform=?
            AND c.last_time>=? AND c.conv_id!=''
            ORDER BY c.last_time DESC,c.id DESC LIMIT 100""",
            (account["id"],account["platform"],int(time.time())-7*86400))

    def fill_history(self,wb,account,automatic):
        result={"history_checked":0,"history_fetched":0,"history_deferred":0,"history_failed":0}
        try:
            rows=self.history_candidates(wb,account)
        except (sqlite3.Error,OSError,ValueError) as exc:
            record(wb.logger,exc,"CreatorHub","检查待补拉私信",platform=account["platform"])
            result["history_failed"]=1
            return result
        candidates=[r for r in rows if r["known"]<10 or (r["newest"] or 0)<r["last_time"]]
        candidates.sort(key=lambda r:((r["newest"] or 0)>=r["last_time"],self.history_due.get(self.history_key(account,r["conv_id"]),0),-r["last_time"]))
        for row in candidates:
            if result["history_checked"]>=3 or wb.stop_event.is_set():
                break
            with self.lock:
                if automatic and not self.enabled:
                    break
            conv=row["conv_id"]
            if not isinstance(conv,str) or not conv or len(conv)>1024 or any(ord(c)<32 for c in conv):
                continue
            changed=(row["newest"] or 0)<row["last_time"]
            if not self.reserve_history(account,conv,time.time(),interval=900 if changed else 3600):
                continue
            result["history_checked"]+=1
            try:
                response=catalog.call(wb.upstream_port,
                    f"/api/accounts/{account['id']}/dm/conversations/{quote(conv,safe='')}/fetch-history",timeout=120)
                if not isinstance(response,dict) or response.get("ok") is not True:
                    result["history_failed"]+=1
                    break
                if response.get("skipped") is True:
                    result["history_deferred"]+=1
                    break
                fetched=response.get("fetched",0)
                if type(fetched) is int and 0<=fetched<=10000:
                    result["history_fetched"]+=fetched
            except Exception as exc:
                result["history_failed"]+=1
                record(wb.logger,exc,"CreatorHub","补拉私信历史",platform=account["platform"])
                break
        return result

    def manual_history(self,wb,ident,conv):
        from . import inbox
        if not self.gate.acquire(blocking=False):
            return {"skipped":True,"fetched":0,"busy":True}
        try:
            return inbox.history(wb,ident,conv)
        finally:
            self.gate.release()

    def sync_one(self,wb,account,automatic=False,*,experimental=False,history_only=False,force_retry_at=None):
        if force_retry_at is not None and (automatic or type(force_retry_at) not in (int,float)):
            raise ValueError("无效手动重试确认")
        ident,platform=account["id"],account["platform"]
        with self.lock:
            channels_auto=platform=="shipinhao" and automatic and self.channels_enabled
        preview=(platform=="shipinhao" and experimental and not automatic) or channels_auto
        if (platform not in SUPPORTED and not preview) or account["status"]!="active":
            raise ValueError("账号未登录或平台暂不支持私信")
        # Manual, aggregate and scheduled reads share the same admission gate.
        if not self.gate.acquire(blocking=False):
            task_detail(wb.logger,"dm_collect","deferred",platform=platform,account_id=ident,state="busy")
            return {"state":"busy"}
        started_mono=time.monotonic()
        context={"platform":platform,"account_id":ident}
        try:
            now=time.time()
            with self.lock:
                previous=self.results.get(ident,{})
                if automatic and (not self.enabled or (platform=="shipinhao" and not self.channels_enabled)):
                    task_detail(wb.logger,"dm_collect","deferred",**context,state="disabled")
                    return {"state":"disabled"}
                if previous.get("platform")==platform:
                    due=self.next_due.get(ident,0)
                    if not automatic:
                        due=self.manual_due(platform,previous,due)
                    retry_at=None if automatic else self.failure_retry_at(previous)
                    confirmed=retry_at is not None and force_retry_at==retry_at
                    if force_retry_at is not None and not confirmed:
                        raise ValueError("上次采集状态已变化，请重新同步")
                    if due>now and not confirmed:
                        task_detail(wb.logger,"dm_collect","deferred",**context,state="deferred",next_due=int(due))
                        return {"state":"deferred","cooldown_scope":"local","next_due":due,
                                "previous_state":previous.get("state","unknown"),
                                **({"force_retry_at":retry_at} if retry_at is not None else {}),
                                **{k:previous[k] for k in ("stage","remote_http","business_code","defer_reason","http_status") if k in previous}}
                elif force_retry_at is not None:
                    raise ValueError("上次采集状态已变化，请重新同步")
                delay=self.minutes*60
            if not wb.upstream_status.status(max_age=2)["ready"]:
                task_detail(wb.logger,"dm_collect","unavailable",**context,state="unavailable")
                return {"state":"unavailable"}
            if history_only and platform in SUPPORTED and automatic:
                # Run a deferred history pass on its own scheduler turn,
                # rather than consuming the summary read allowance first.
                self.save(ident,platform,{"state":"syncing","started":now,"phase":"history"},now+max(900,delay))
                task_detail(wb.logger,"dm_collect","dispatch",**context,state="history_only")
                result={"state":"history_only",**self.fill_history(wb,account,True)}
                # If every candidate is already covered or still cooling down,
                # this pass performed no remote request. Do not sacrifice the
                # normal summary poll to a no-op history turn.
                attempted=bool(result["history_checked"] or result["history_failed"] or result["history_deferred"])
                if attempted or wb.stop_event.is_set():
                    finished=time.time()
                    self.save(ident,platform,{**result,"started":now,"finished":finished,"next_due":finished+delay},finished+delay)
                    task_detail(wb.logger,"dm_collect","finished",**context,state="history_only",
                        elapsed_ms=round((time.monotonic()-started_mono)*1000),
                        history_checked=result.get("history_checked"),history_fetched=result.get("history_fetched"),
                        history_deferred=result.get("history_deferred"),history_failed=result.get("history_failed"),
                        next_due=int(finished+delay))
                    return result
                task_detail(wb.logger,"dm_collect","finished",**context,state="skipped",
                            history_checked=0,history_fetched=0,history_deferred=0,history_failed=0)
                with self.lock:
                    if not self.enabled:
                        return {"state":"disabled"}
            # Persist before dispatch so an interrupted request is not replayed.
            self.save(ident,platform,{"state":"syncing","started":now},now+max(3600 if preview else 900,delay))
            result={"state":"uncertain"}
            local_gap=False
            conn=None
            local_refused=False
            try:
                conn=http.client.HTTPConnection("127.0.0.1",wb.upstream_port,timeout=120)
                try:
                    conn.connect()
                except ConnectionRefusedError:
                    # TCP connection to the local service failed before any
                    # HTTP operation was submitted. This is not a platform
                    # failure or an ambiguous dispatch.
                    local_refused=True
                    result={"state":"unavailable","error":"ConnectionRefusedError"}
                    task_detail(wb.logger,"dm_collect","unavailable",**context,state="unavailable",
                                elapsed_ms=round((time.monotonic()-started_mono)*1000))
                else:
                    if wb.stop_event.is_set():
                        result={"state":"unavailable","error":"ShutdownBeforeDispatch"}
                        task_detail(wb.logger,"dm_collect","unavailable",**context,state="cancelled")
                    else:
                        task_detail(wb.logger,"dm_collect","dispatch",**context)
                        route=f"/api/accounts/{ident}/dm/sync"
                        if preview:
                            route+="?mediahub_channels=true"
                        conn.request("POST",route,
                                     headers={"Accept":"application/json","Connection":"close",
                                              "Origin":f"http://127.0.0.1:{wb.upstream_port}"})
                        response=conn.getresponse()
                        try:
                            raw=response.read(16385)
                            result=dm_sync_result(response.status,raw) if len(raw)<=16384 else {"state":"invalid_response","http_status":response.status}
                            if channels_auto and response.status==200 and result["state"]=="deferred":
                                local_gap=_channels_local_gap(raw)
                            # HTTP rate limits are authoritative even for non-JSON or oversized bodies.
                            # Video-channel adapters may expose the original status in remote_http.
                            if response.status==429 or result.get("remote_http")==429:
                                result["state"]="rate_limited"
                        finally:
                            response.close()
            except (OSError,http.client.HTTPException,ValueError) as exc:
                result={"state":"uncertain","error":type(exc).__name__}
                detail=record(wb.logger,exc,"CreatorHub","定时私信同步",platform=platform,account=str(ident))
                task_detail(wb.logger,"dm_collect","failed",**context,incident=detail.get("incident"),state="uncertain",
                            elapsed_ms=round((time.monotonic()-started_mono)*1000))
            finally:
                if conn is not None:
                    conn.close()
            if preview:
                result["experimental"]=True
            if result["state"]=="collected" and platform in SUPPORTED:
                result.update(self.fill_history(wb,account,automatic))
            # Honor upstream deferral and avoid tight loops on login or verification failures.
            finished=time.time()
            with self.lock:
                delay=self.minutes*60
            if local_refused:
                # The next scheduler turn still checks upstream readiness,
                # account status, the admission gate and CreatorHub risk policy.
                delay=LOCAL_RECONNECT_SECONDS
            elif platform=="shipinhao" and (result["state"] in ("collected","empty")
                    or (local_gap and result["state"]=="deferred")):
                # No platform read occurred for a local spacing decision.
                # Recheck on the ordinary Channels turn with all guards intact.
                delay=CHANNELS_AUTO_INTERVAL
            elif preview or result["state"] in ("login_required","verification_required","rate_limited","unsupported","upstream_error","uncertain","submitted"):
                delay=max(delay,3600)
            elif result["state"]=="unavailable" and result.get("http_status")==409:
                # Account-specific native transport restriction is not a local
                # outage. Preserve a bounded cooldown and process other accounts.
                delay=max(delay,900)
            elif result["state"]=="deferred":
                delay=max(delay,900)
            self.save(ident,platform,{**result,"started":now,"finished":finished,"next_due":finished+delay},finished+delay)
            task_detail(wb.logger,"dm_collect","finished",**context,state=result.get("state","unknown"),
                elapsed_ms=round((time.monotonic()-started_mono)*1000),
                fetched=result.get("fetched"),added=result.get("added"),messages=result.get("messages"),
                under_ten=result.get("under_ten"),http_status=result.get("http_status"),
                remote_http=result.get("remote_http"),business_code=result.get("business_code"),
                remote_stage=result.get("stage"),source=result.get("source"),
                defer_reason=result.get("defer_reason"),
                configured_mode=result.get("configured_mode"),partial=result.get("partial"),
                history_checked=result.get("history_checked"),history_fetched=result.get("history_fetched"),
                history_deferred=result.get("history_deferred"),history_failed=result.get("history_failed"),
                next_due=int(finished+delay))
            return {**result,"next_due":self.manual_due(platform,{**result,"platform":platform,"finished":finished},finished+delay) if not automatic else finished+delay}
        finally:
            self.gate.release()

    def run(self,wb,automatic=False):
        state="finished"
        try:
            if not wb.upstream_status.status(max_age=2)["ready"]:
                state="unavailable"
                return
            with self.lock:
                platforms=SUPPORTED+("shipinhao",) if automatic and self.channels_enabled else SUPPORTED
            accounts=[a for a in catalog.accounts(wb.source) if a["platform"] in platforms
                      and a["status"]=="active" and type(a["id"]) is int and a["id"]>0]
            if not accounts:
                state="no_active_accounts"
                return
            with self.lock:
                due=[a for a in accounts if self.results.get(a["id"],{}).get("platform")!=a["platform"]
                     or self.next_due.get(a["id"],0)<=time.time()]
                due.sort(key=lambda a:self.next_due.get(a["id"],0))
            for a in due[:15]:
                if wb.stop_event.is_set():
                    state="stopped"
                    break
                with self.lock:
                    if automatic and not self.enabled:
                        state="stopped"
                        break
                    if a["platform"]=="shipinhao" and not self.channels_enabled:
                        continue
                with self.lock:
                    last=self.results.get(a["id"],{})
                    history_only=(automatic and a["platform"] in SUPPORTED and last.get("platform")==a["platform"] and last.get("state")=="collected" and bool(last.get("history_deferred")))
                try:
                    if history_only:
                        result=self.sync_one(wb,a,automatic=True,history_only=True)
                    else:
                        result=self.sync_one(wb,a,automatic=automatic)
                except Exception as exc:
                    # One malformed account or failed history read must not
                    # starve every later account. Preserve any existing
                    # cooldown and conservatively treat dispatch as uncertain.
                    # A persistence failure remains a scheduler-wide error.
                    state="error"
                    ident,platform=a["id"],a["platform"]
                    finished=time.time()
                    with self.lock:
                        previous=self.results.get(ident,{})
                        due=max(self.next_due.get(ident,0) if previous.get("platform")==platform else 0,
                                finished+max(3600 if platform=="shipinhao" else 900,self.minutes*60))
                        started=previous.get("started",finished) if previous.get("platform")==platform else finished
                    self.save(ident,platform,{"state":"uncertain","started":started,
                        "finished":finished,"next_due":due,"error":type(exc).__name__},due)
                    detail=record(wb.logger,exc,"CreatorHub","单账号私信同步",platform=platform,account=str(ident))
                    task_detail(wb.logger,"dm_collect","failed",platform=platform,account_id=ident,
                                incident=detail.get("incident"),state="uncertain",next_due=int(due))
                    continue
                if result.get("state")=="unavailable":
                    if result.get("http_status")==409:
                        # The API explicitly rejected this account's current
                        # transport. Do not starve independent accounts.
                        continue
                    # Backend disappeared during the account sweep. Leave
                    # unprocessed accounts due, and recheck local readiness
                    # before dispatching another read.
                    state="unavailable"
                    break
        except Exception as exc:
            state="error"
            record(wb.logger,exc,"CreatorHub","定时私信检查")
        finally:
            with self.lock:
                self.state=state
                self.running=False
                if automatic and state=="unavailable":
                    # Only shorten the scheduler's local health check. Per-
                    # account persisted due times and native guards are unchanged.
                    self.next_tick=min(self.next_tick,time.monotonic()+5)
