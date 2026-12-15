"""Experimental passive video-channel DM observer in the managed browser.

One retained account-owned page, only after a successful guarded collection.
No injected timers, refreshes, new platform endpoints or credentials.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from collections import deque
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit

from . import shipinhao_dm as dm

LOG=logging.getLogger("mediahub.channels.live")
_live=None
ENDPOINTS={"get-new-msg","get-history-msg","get-session-info","get-finder-username"}
MAX_PENDING_RESPONSES=16
MAX_PENDING_IDENTITY_ROWS=100
PENDING_IDENTITY_SECONDS=90
IDLE_RESPONSE_SECONDS=600
MIN_ROTATION_SECONDS=900
NETWORK_FAILURE_LIMIT=2
NETWORK_MARKERS=("ERR_INTERNET_DISCONNECTED","ERR_NETWORK_CHANGED","ERR_CONNECTION_RESET",
                 "ERR_CONNECTION_CLOSED","ERR_CONNECTION_TIMED_OUT","ERR_TIMED_OUT",
                 "ERR_NAME_NOT_RESOLVED","ERR_CONNECTION_REFUSED")


def enabled():
    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    if not path:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=0.5)) as db:
            row=db.execute("""SELECT p.enabled,c.enabled FROM inbox_poll_config p
                JOIN inbox_channels_config c ON p.id=c.id WHERE p.id=1""").fetchone()
            return row==(1,1)
    except (OSError,ValueError,sqlite3.Error):
        return False


def status_path(database):
    return Path(database).with_name("channels-live-status.json")


def write_status(database, snapshot):
    if not database:
        return
    target=status_path(database)
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=target.parent,
                prefix=".channels-live-",delete=False) as out:
            temp=Path(out.name)
            json.dump(snapshot,out,ensure_ascii=False)
        os.replace(temp,target)
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def public_status(database, active, *, now=None):
    """Only local health metadata; never expose identities from platform payloads."""
    result={"state":"disabled" if not active else "waiting","limit":1}
    if not active or database is None:
        return result
    now=int(time.time()) if now is None else now
    try:
        with status_path(database).open("rb") as f:
            raw=f.read(4097)
        if len(raw)>4096:
            return result
        data=json.loads(raw)
        if not isinstance(data,dict):
            return result
        stamp=data.get("heartbeat")
        ident=data.get("account_id")
        if type(stamp) is not int or type(ident) is not int or ident<=0 or stamp>now+5:
            return result
        state=data.get("state")
        if state not in ("observing","stopped"):
            return result
        # Stale is not online; retain only the same allowlisted last-known
        # diagnostic evidence so the user can identify the affected account.
        result.update(state="stale" if now-stamp>45 else state,account_id=ident,heartbeat=stamp)
        for key in ("last_response","last_message","last_session_response","last_message_types_at","last_history_response"):
            value=data.get(key)
            if type(value) is int and 0<value<=now+5:
                result[key]=value
        for key in ("last_native_row_count","last_native_verified_count"):
            count=data.get(key)
            if type(count) is int and 0<=count<=dm.MAX_ROWS:
                result[key]=count
        pending=data.get("last_identity_pending")
        if type(pending) is int and 0<=pending<=MAX_PENDING_IDENTITY_ROWS:
            result["last_identity_pending"]=pending
        failures=data.get("network_failures")
        if type(failures) is int and 0<=failures<=NETWORK_FAILURE_LIMIT:
            result["network_failures"]=failures
        for key in ("last_identity_resolved","last_identity_expired","last_identity_rejected"):
            count=data.get(key)
            if type(count) is int and 0<=count<=1000000:
                result[key]=count
        if data.get("native_schema") in ("missing_msg_list","valid_msg_list"):
            result["native_schema"]=data["native_schema"]
        nontext=data.get("last_nontext_count")
        if type(nontext) is int and 0<=nontext<=dm.MAX_ROWS:
            result["last_nontext_count"]=nontext
        types=data.get("last_message_types")
        if isinstance(types,list):
            result["last_message_types"]=[t for t in types[:8] if valid_message_type(t)]
        reason=data.get("reason")
        if reason in ("disabled","guard","closed","navigation","platform_error","identity_changed","shutdown","response_overflow","response_idle","rotation","network_error","page_crashed","local_read_error","native_http_error","native_oversized"):
            result["reason"]=reason
        return result
    except (OSError,ValueError,TypeError,RecursionError):
        return result


def endpoint(url):
    try:
        p=urlsplit(url)
    except ValueError:
        return None
    if p.scheme!="https" or p.netloc!="channels.weixin.qq.com" or not p.path.startswith(dm.PREFIX):
        return None
    name=p.path[len(dm.PREFIX):]
    return name if name in ENDPOINTS else None


def valid_message_type(value):
    if not isinstance(value,str):
        return False
    if value in ("text","greeting","nontext"):
        return True
    return (value.startswith("nontext/type:") and
            value[13:].isascii() and value[13:].isdigit() and
            1<=len(value[13:])<=5 and int(value[13:])<=65535)


def message_type(row):
    _,kind=dm.message_content(row)
    if kind!="nontext":
        return kind
    for key in ("msgType","messageType","type"):
        code=row.get(key)
        if type(code) is int and 0<=code<=65535:
            return "nontext/type:"+str(code)
        if isinstance(code,str) and code.isascii() and code.isdigit() and 1<=len(code)<=5 and int(code)<=65535:
            return "nontext/type:"+str(int(code))
    return "nontext"


def verified_rows(data,self_uid,profiles):
    # Only native new-message rows scoped to the verified self UID and a real
    # server message ID. Do not infer a sender from a nickname or unread count.
    rows=data.get("msg")
    if not isinstance(rows,list) or not self_uid:
        return []
    accepted=[]
    for row in rows[:dm.MAX_ROWS]:
        if not isinstance(row,dict):
            continue
        sender=dm.identifier(row.get("fromUsername") or row.get("fromUserName"))
        receiver=dm.identifier(row.get("toUsername") or row.get("toUserName"))
        conv=dm.identifier(row.get("sessionId"))
        peer=dm.identifier(profiles.get(conv,{}).get("username"))
        # Some incoming envelopes omit recipient metadata. Accept only a
        # verified existing session peer in that case; an explicit mismatched
        # recipient or conflicting peer is never accepted.
        receiver_confirmed=receiver==self_uid or (not receiver and peer and peer==sender)
        if (sender and sender!=self_uid and receiver_confirmed
                and (not peer or peer==sender)
                and conv and dm.timestamp(row.get("ts"))
                and dm.identifier(row.get("svrMsgId") or row.get("msgId"))):
            accepted.append(row)
    return accepted


def verified_threads(data,self_uid,profiles):
    return dm.normalize(verified_rows(data,self_uid,profiles),profiles,self_uid)


def passive_decision(risk, account_id, kind):
    """Distinguish the cadence for starting a read from receiving native events.

    The observer only consumes replies the already-open first-party page
    receives. It never uses this decision to issue a request, navigate or
    admit a scheduled collection. Check the ordinary guard first, including
    quiet hours, then use the upstream adjacent-read check ONLY for the two
    local cadence signals; this also exposes a session rest hidden behind
    an earlier kind_gap. Use the same UTC instant for both checks.
    """
    now=datetime.now(timezone.utc).replace(tzinfo=None)
    decision=risk.preflight(account_id,kind,now=now)
    if decision.allowed or decision.signal not in ("kind_gap","operation_pacing"):
        return decision
    return risk.preflight(account_id,kind,now=now,interactive_read=True)


def account_allowed(identity):
    # All platform admission remains in CreatorHub; do not hold a resident
    # page across a hard risk denial or an invalid/deleted account.
    try:
        from app.db import get_session
        from app.models import DouyinAccount
        from app import runtime
        from app.risk import OperationKind
        with get_session() as db:
            account=db.get(DouyinAccount,identity.account_id)
            if account is None or account.platform!="shipinhao" or account.status!="active":
                return False
        if runtime.engine is None:
            return False
        decision=passive_decision(runtime.engine.risk,identity.account_id,OperationKind.READ_LIGHT)
        if not decision.allowed:
            # Fixed classifications only; no private platform response or reason.
            signal=decision.signal
            if signal not in ("account_missing","auth_required","proxy_unavailable",
                              "manual_review_required","network_backoff","cooldown",
                              "probe_gap","probe_only","quiet_hours","session_rest",
                              "kind_gap","operation_pacing"):
                signal="other"
            LOG.info("video-channel passive receive paused: account=%s guard=%s",identity.account_id,signal)
        return decision.allowed
    except Exception:
        return False


def record_platform_failure(identity, *, status=None, error=None):
    """Report confirmed native auth/risk failures via the existing controller."""
    if error and error.split(":",1)[0]=="logged_out":
        from .channels_login_alerts import record_logout
        record_logout(os.environ.get("MEDIAHUB_NOTIFICATION_DB"),identity.account_id)
    try:
        from app import runtime
        from app.risk import OperationKind
        if runtime.engine is not None:
            runtime.engine.risk.record_failure(identity.account_id, OperationKind.READ_LIGHT,
                error or "视频号原生私信响应异常", status_code=status)
    except Exception:
        LOG.warning("video-channel native risk reporting failed")


class Observer:
    def __init__(self,mgr,identity,page,self_uid,profiles):
        self.mgr=mgr
        self.identity=identity
        self.page=page
        self.self_uid=self_uid
        self.profiles=dict(profiles)
        self.stop=asyncio.Event()
        self.pending=None
        self.responses=deque()
        self.task=None
        self.started_at=time.monotonic()
        self.last_native_activity=self.started_at
        self.last_response=None
        self.last_message=None
        self.last_nontext_count=0
        self.last_native_row_count=None
        self.last_native_verified_count=None
        self.native_schema=None
        self.pending_identity_rows=deque()
        self.last_identity_pending=0
        self.last_identity_resolved=0
        self.last_identity_expired=0
        self.last_identity_rejected=0
        self.last_session_response=None
        self.last_history_response=None
        self.last_message_types_at=None
        self.last_message_types=[]
        self.network_failures=0
        self.reason=None
        self.listeners=[]
        self.last_status_write=0.0
        self.collecting=False
        self.cursor=None
        self.last_full_at=None

    def publish_status(self,state,*,force=False):
        now=time.monotonic()
        if not force and now-self.last_status_write<15:
            return
        self.last_status_write=now
        write_status(os.environ.get("MEDIAHUB_NOTIFICATION_DB"),{
            "state":state,"account_id":self.identity.account_id,
            "heartbeat":int(time.time()),"last_response":self.last_response,
            "last_message":self.last_message,"last_nontext_count":self.last_nontext_count,
            "last_session_response":self.last_session_response,
            "last_history_response":self.last_history_response,
            "last_native_row_count":self.last_native_row_count,
            "last_native_verified_count":self.last_native_verified_count,
            "native_schema":self.native_schema,
            "last_identity_pending":self.last_identity_pending,
            "last_identity_resolved":self.last_identity_resolved,
            "last_identity_expired":self.last_identity_expired,
            "last_identity_rejected":self.last_identity_rejected,
            "last_message_types_at":self.last_message_types_at,
            "last_message_types":self.last_message_types,"reason":self.reason,
            "network_failures":self.network_failures})

    def queue_pending_identity(self, rows):
        """Hold only minimal, unverified inbound rows until their session peer arrives.

        Some native responses precede get-session-info. Do not discard those
        rows, but never persist or notify until the first-party session profile
        proves that the sender is the peer for this conversation.
        """
        now=time.monotonic()
        self.prune_pending_identity(now)
        known={(row["sessionId"],row["svrMsgId"]):row for _,row in self.pending_identity_rows}
        for row in rows[:dm.MAX_ROWS]:
            if not isinstance(row,dict):
                continue
            sender=dm.identifier(row.get("fromUsername") or row.get("fromUserName"))
            receiver=dm.identifier(row.get("toUsername") or row.get("toUserName"))
            conv=dm.identifier(row.get("sessionId"))
            # A sequence number alone is not a verified native message ID.
            mid=dm.identifier(row.get("svrMsgId") or row.get("msgId"))
            stamp=dm.timestamp(row.get("ts"))
            if not sender or sender==self.self_uid or receiver or not conv or not mid or not stamp:
                continue
            profile=self.profiles.get(conv,{})
            peer=dm.identifier(profile.get("username"))
            if peer:
                if peer!=sender:
                    self.last_identity_rejected=min(1000000,self.last_identity_rejected+1)
                # Matching peer rows were already accepted by verified_rows.
                continue
            key=(conv,mid)
            safe={"sessionId":conv,"svrMsgId":mid,"ts":stamp,"fromUsername":sender}
            text_msg=row.get("textMsg")
            if isinstance(text_msg,dict) and isinstance(text_msg.get("content"),str):
                safe["textMsg"]={"content":text_msg["content"][:16000]}
            greeting=row.get("greetingMsg")
            if isinstance(greeting,dict):
                safe["greetingMsg"]={"content":greeting.get("content","")[:16000]
                    if isinstance(greeting.get("content",""),str) else ""}
            # Preserve explicit greeting labels even when another alias carries
            # a numeric message type. Never retain arbitrary type strings.
            for field in ("msgType","messageType","type"):
                value=row.get(field)
                if isinstance(value,str) and value.strip().lower() in ("greeting","打招呼"):
                    safe[field]=value.strip().lower()
                elif type(value) is int and 0<=value<=65535:
                    safe[field]=value
                elif isinstance(value,str) and value.isascii() and value.isdigit() and 1<=len(value)<=5 and int(value)<=65535:
                    safe[field]=value
            prior=known.get(key)
            if prior is not None:
                # A richer repeat of the same native row may supply its body
                # before the peer is known. Do not extend its original TTL.
                if prior["fromUsername"]==sender and prior["ts"]==stamp:
                    before,_=dm.message_content(prior)
                    after,_=dm.message_content(safe)
                    if after.strip() and (not before.strip() or
                            (before==dm.GREETING_MARKER and after!=before)):
                        prior.clear()
                        prior.update(safe)
                continue
            self.pending_identity_rows.append((now+PENDING_IDENTITY_SECONDS,safe))
            known[key]=safe
            if len(self.pending_identity_rows)>MAX_PENDING_IDENTITY_ROWS:
                _,removed=self.pending_identity_rows.popleft()
                known.pop((removed["sessionId"],removed["svrMsgId"]),None)
                self.last_identity_rejected=min(1000000,self.last_identity_rejected+1)
                self.cursor=None
                self.last_full_at=None
        self.last_identity_pending=len(self.pending_identity_rows)

    def prune_pending_identity(self, now=None):
        now=time.monotonic() if now is None else now
        keep=deque()
        for expires,row in self.pending_identity_rows:
            if expires<=now:
                self.last_identity_expired=min(1000000,self.last_identity_expired+1)
                self.cursor=None
                self.last_full_at=None
            else:
                keep.append((expires,row))
        self.pending_identity_rows=keep
        self.last_identity_pending=len(keep)

    def flush_pending_identity(self):
        """Persist rows only after session-info proves the sender/peer match."""
        now=time.monotonic()
        ready=[]
        keep=deque()
        for expires,row in self.pending_identity_rows:
            if expires<=now:
                self.last_identity_expired=min(1000000,self.last_identity_expired+1)
                self.cursor=None
                self.last_full_at=None
                continue
            peer=dm.identifier(self.profiles.get(row["sessionId"],{}).get("username"))
            if not peer:
                keep.append((expires,row))
            elif peer==row["fromUsername"]:
                ready.append(row)
            else:
                self.last_identity_rejected=min(1000000,self.last_identity_rejected+1)
        self.pending_identity_rows=keep
        self.last_identity_pending=len(keep)
        if not ready:
            return 0
        accepted=verified_rows({"msg":ready},self.self_uid,self.profiles)
        threads=dm.normalize(accepted,self.profiles,self.self_uid)
        if not threads:
            return 0
        result=dm.persist(self.identity.account_id,threads)
        count=sum(len(thread["messages"]) for thread in threads)
        self.last_identity_resolved=min(1000000,self.last_identity_resolved+count)
        accepted_ids={(thread["conv_id"],message["msg_id"])
                      for thread in threads for message in thread["messages"]}
        types=sorted({message_type(row) for row in accepted
                      if (dm.identifier(row.get("sessionId")),
                          dm.identifier(row.get("svrMsgId") or row.get("msgId"))) in accepted_ids})[:8]
        if types:
            self.last_message_types=types
            self.last_message_types_at=int(time.time())
        if isinstance(result,dict) and type(result.get("added")) is int and result["added"]>0:
            self.last_message=int(time.time())
        self.publish_status("observing",force=True)
        return count

    def attach(self):
        for event,callback in (("response",self.on_response),
                               ("requestfailed",self.on_request_failed),
                               ("crash",self.on_crash),
                               ("close",self.on_close)):
            self.page.on(event,callback)
            self.listeners.append((event,callback))

    def detach(self):
        for event,callback in self.listeners:
            try:
                self.page.remove_listener(event,callback)
            except Exception:
                pass
        self.listeners.clear()

    def require_reconciliation(self,reason):
        """A missed native response invalidates any incremental checkpoint."""
        self.cursor=None
        self.last_full_at=None
        self.reason=reason
        self.stop.set()
        self.publish_status("stopped",force=True)

    def on_crash(self,*_):
        if not self.stop.is_set():
            self.require_reconciliation("page_crashed")

    def on_close(self,*_):
        if not self.stop.is_set():
            self.cursor=None
            self.last_full_at=None
            self.reason="closed"
            self.stop.set()
            self.publish_status("stopped",force=True)

    def on_request_failed(self,request):
        if self.stop.is_set() or self.collecting:
            return
        try:
            if (endpoint(request.url)!="get-new-msg" or request.method!="POST"
                    or request.frame!=self.page.main_frame):
                return
            failure=request.failure
            if not isinstance(failure,str) or not any(marker in failure for marker in NETWORK_MARKERS):
                return
        except Exception:
            return
        # Ignore cancelled navigations and unrelated resources. Two confirmed
        # failures without a valid native response trigger the original guard.
        self.network_failures+=1
        # Even one interrupted incremental poll may have lost a batch.
        # Keep the native page alive on the first failure, but require the
        # next guarded reconciliation to establish a fresh history cursor.
        self.cursor=None
        self.last_full_at=None
        if self.network_failures>=NETWORK_FAILURE_LIMIT:
            self.reason="network_error"
            self.stop.set()
            record_platform_failure(self.identity,error="network_error:视频号原生私信网络异常")
            self.publish_status("stopped",force=True)
        else:
            self.publish_status("observing",force=True)

    def on_response(self,response):
        if self.stop.is_set() or self.page.is_closed() or self.collecting:
            return
        name=endpoint(response.url)
        if name is None:
            return
        try:
            if response.request.method!="POST" or response.request.frame!=self.page.main_frame:
                return
        except Exception:
            return
        # A native auth/rate-limit failure closes the resident page, leaving
        # the existing guarded scheduled fallback to decide when to retry.
        if response.status not in (200,201):
            if response.status in (401,403,429,461,471):
                self.require_reconciliation("platform_error")
                record_platform_failure(self.identity,status=response.status)
            elif name in ("get-new-msg","get-history-msg","get-finder-username","get-session-info"):
                # A failed response may have contained the next cursor or identity.
                # Reconcile via the existing guarded scheduler, without treating
                # ordinary server errors as authentication or risk-control evidence.
                self.require_reconciliation("native_http_error")
            return
        # Native identity, profile and message responses can overlap while a
        # response body is still arriving. Consume in order instead of losing
        # every response that happens to arrive during the previous read.
        if len(self.responses)>=MAX_PENDING_RESPONSES:
            # Fail closed rather than silently dropping an identity change or
            # claiming complete realtime coverage. Scheduled guarded reads
            # remain responsible for recovering the missed messages.
            self.require_reconciliation("response_overflow")
            return
        self.responses.append((name,response))
        if self.pending is None or self.pending.done():
            self.pending=asyncio.create_task(self.consume_pending())

    async def consume_pending(self):
        while self.responses and not self.stop.is_set():
            name,response=self.responses.popleft()
            await self.consume(name,response)

    async def consume(self,name,response):
        try:
            if self.stop.is_set():
                return
            if not enabled() or not account_allowed(self.identity):
                self.reason="disabled" if not enabled() else "guard"
                self.stop.set()
                return
            raw=await asyncio.wait_for(response.body(),timeout=5)
            if len(raw)>dm.MAX_BYTES:
                self.require_reconciliation("native_oversized")
                return
            data=dm.unwrap(json.loads(raw))
            if self.stop.is_set() or self.page.is_closed():
                return
            if not enabled():
                self.reason="disabled"
                self.stop.set()
                return
            if self.page.url.split("?",1)[0].rstrip("/")!=dm.PAGE:
                self.reason="navigation"
                self.stop.set()
                return
            if not account_allowed(self.identity):
                self.reason="guard"
                self.stop.set()
                return
            if name=="get-finder-username":
                observed=dm.identifier(data.get("finderUsername") or data.get("username") or data.get("finder_username") or data.get("finderUserName"))
                if observed!=self.self_uid:
                    self.reason="identity_changed"
                    self.stop.set()
            elif name=="get-session-info":
                values=data.get("sessionInfo")
                if isinstance(values,list):
                    self.last_session_response=int(time.time())
                    for row in values[:dm.MAX_THREADS]:
                        if isinstance(row,dict):
                            ident=dm.identifier(row.get("sessionId"))
                            if ident:
                                self.profiles[ident]=row
                    # Bounded in-memory identity cache; no customer body storage.
                    while len(self.profiles)>100:
                        self.profiles.pop(next(iter(self.profiles)))
                    # Session metadata can arrive after the message response.
                    # Revalidate and persist only rows now tied to this peer.
                    self.flush_pending_identity()
                    self.publish_status("observing")
            elif name in ("get-new-msg","get-history-msg"):
                if not isinstance(data.get("msg"),list):
                    changed=self.native_schema!="missing_msg_list"
                    self.native_schema="missing_msg_list"
                    if changed:
                        LOG.info("video-channel native response missing supported message list")
                        self.publish_status("observing",force=True)
                    # No false heartbeat, and do not advance a checkpoint on
                    # an unrecognized response. The guarded read reconciles.
                    self.cursor=None
                    self.last_full_at=None
                    return
                schema_changed=self.native_schema!="valid_msg_list"
                self.native_schema="valid_msg_list"
                self.prune_pending_identity()
                self.queue_pending_identity(data["msg"])
                # The first-party page may fetch history on a session change.
                # Observe only existing responses; never issue another request.
                # A history response is not evidence of a live incremental poll.
                if name=="get-new-msg":
                    first=self.last_response is None
                    self.last_response=int(time.time())
                    self.last_native_activity=time.monotonic()
                    first=first or self.network_failures>0
                    self.network_failures=0
                else:
                    first=self.last_history_response is None
                    self.last_history_response=int(time.time())
                rows=verified_rows(data,self.self_uid,self.profiles)
                threads=dm.normalize(rows,self.profiles,self.self_uid)
                first=first or schema_changed
                # Empty heartbeat replies must not erase the last evidence of
                # an incoming batch that failed verification or normalization.
                if data["msg"]:
                    received=min(len(data["msg"]),dm.MAX_ROWS)
                    verified=sum(len(t["messages"]) for t in threads)
                    first=first or (received,verified)!=(self.last_native_row_count,self.last_native_verified_count)
                    self.last_native_row_count=received
                    self.last_native_verified_count=verified
                    if received>verified:
                        LOG.info("video-channel native batch rows=%d verified_incoming=%d",received,verified)
                nontext=sum(1 for thread in threads for message in thread["messages"]
                            if message["msg_type"]=="nontext" or not message["text"].strip())
                first=first or nontext!=self.last_nontext_count
                self.last_nontext_count=nontext
                if threads:
                    result=dm.persist(self.identity.account_id,threads)
                    # Record only safe classifications of real, normalized
                    # message IDs. Empty poll replies cannot erase this evidence.
                    accepted={(t["conv_id"],m["msg_id"]) for t in threads for m in t["messages"]}
                    types=sorted({message_type(row) for row in rows if
                                  (dm.identifier(row.get("sessionId")),dm.identifier(row.get("svrMsgId") or row.get("msgId"))) in accepted})[:8]
                    if types:
                        first=first or types!=self.last_message_types
                        self.last_message_types=types
                        self.last_message_types_at=int(time.time())
                    if isinstance(result,dict) and type(result.get("added")) is int and result["added"]>0:
                        self.last_message=int(time.time())
                        first=True
                    LOG.info("video-channel native DM response persisted")
                self.publish_status("observing",force=first)
        except dm.ReadError as exc:
            self.reason="platform_error"
            self.stop.set()
            # Only report explicit auth/verification/rate-limit evidence,
            # never infer a challenge from malformed or unknown schemas.
            category=str(exc).split(":",1)[0]
            if category in ("logged_out","verification_required","rate_limited"):
                record_platform_failure(self.identity,error=category)
        except (ValueError,TypeError,TimeoutError):
            # The response could contain messages we failed to decode.
            # Discard the checkpoint so the guarded fallback reconciles history.
            self.cursor=None
            self.last_full_at=None
            self.reason="local_read_error"
            self.stop.set()
        except Exception:
            self.cursor=None
            self.last_full_at=None
            self.reason="local_read_error"
            self.stop.set()
            LOG.warning("video-channel native DM observer read failed")

    async def run(self):
        global _live
        try:
            while not self.stop.is_set() and not self.page.is_closed():
                if self.page.url.split("?",1)[0].rstrip("/")!=dm.PAGE:
                    self.reason="navigation"
                    break
                if not enabled():
                    self.reason="disabled"
                    break
                if not account_allowed(self.identity):
                    self.reason="guard"
                    break
                # A retained page is not proof of a working native receive
                # channel. Release a silent page; the existing guarded five-
                # minute fallback may establish a fresh one on a later run.
                if not self.collecting and time.monotonic()-self.last_native_activity>=IDLE_RESPONSE_SECONDS:
                    self.reason="response_idle"
                    break
                # A guarded reconciliation can supply verified session profiles
                # through release_borrow without a native session-info response.
                # Drain those rows on the next local tick, never issue a request.
                self.prune_pending_identity()
                if self.pending_identity_rows and not self.collecting:
                    try:
                        self.flush_pending_identity()
                    except Exception:
                        # A failed write must force historical reconciliation.
                        self.cursor=None
                        self.last_full_at=None
                        self.reason="local_read_error"
                        self.stop.set()
                        LOG.warning("video-channel pending identity reconciliation failed")
                        break
                self.publish_status("observing")
                try:
                    await asyncio.wait_for(self.stop.wait(),timeout=5)
                except TimeoutError:
                    pass
        finally:
            if self.reason is None:
                self.reason="closed" if self.page.is_closed() else "shutdown"
            self.stop.set()
            self.publish_status("stopped",force=True)
            self.detach()
            self.responses.clear()
            try:
                if self.pending is not None:
                    self.pending.cancel()
                    await asyncio.gather(self.pending,return_exceptions=True)
                # Bound lock acquisition as well as page cleanup, so a busy
                # unrelated task cannot keep this slot reserved indefinitely.
                async def release_page():
                    async with self.mgr.lock_for(self.identity.account_id):
                        await self.mgr.finish_page(self.identity,self.page)
                if not self.page.is_closed():
                    await asyncio.wait_for(release_page(),timeout=8)
            except Exception:
                try:
                    # This is the observer's own page, never a user tab.
                    await asyncio.wait_for(self.page.close(),timeout=3)
                except Exception:
                    pass
            finally:
                if _live is self:
                    _live=None
            LOG.info("video-channel native DM observer stopped: account=%s reason=%s last_response=%s last_message=%s",
                     self.identity.account_id,self.reason,self.last_response,self.last_message)


def borrow(mgr,identity):
    """Borrow only the observer's own live page inside the original read guard.

    Never navigate an arbitrary user tab or transfer a page to another account.
    A busy response consumer finishes normally; the next collection can reuse.
    """
    observer=_live
    if (observer is None or observer.mgr is not mgr or observer.stop.is_set()
            or observer.collecting or not enabled()
            or getattr(identity,"account_id",None)!=observer.identity.account_id
            or getattr(identity,"platform",None)!="shipinhao"
            or getattr(identity,"profile_dir",None)!=getattr(observer.identity,"profile_dir",None)
            or observer.page.is_closed()
            or observer.page.url.split("?",1)[0].rstrip("/")!=dm.PAGE
            or (observer.pending is not None and not observer.pending.done())
            or time.monotonic()-observer.last_native_activity>=IDLE_RESPONSE_SECONDS):
        return None
    observer.collecting=True
    return observer


def checkpoint_owner(mgr,identity,page,self_uid):
    observer=_live
    if (observer is not None and observer.mgr is mgr and observer.page is page
            and observer.identity.account_id==getattr(identity,"account_id",None)
            and observer.self_uid==self_uid and not observer.stop.is_set()):
        return observer
    return None


def release_borrow(observer, *, success, self_uid=None, profiles=None):
    # The original observer owns cleanup, including on failure.
    # A guarded reconciliation is not a native response; do not update
    # last_response or the passive idle deadline from this read.
    if not success or observer.self_uid!=self_uid:
        if observer.reason is None:
            observer.reason="identity_changed" if self_uid and observer.self_uid!=self_uid else "platform_error"
        observer.stop.set()
    elif not observer.stop.is_set():
        observer.profiles.update(profiles or {})
        while len(observer.profiles)>100:
            observer.profiles.pop(next(iter(observer.profiles)))
    observer.collecting=False


async def rotation_ready(mgr,identity):
    """One resident slot; retire the old idle observer only after a normal
    guarded collection for another account has already succeeded."""
    old=_live
    if old is None:
        return True
    ident=getattr(identity,"account_id",None)
    if (type(ident) is not int or ident<=0
            or getattr(identity,"platform",None)!="shipinhao"
            or old.mgr is not mgr or ident==old.identity.account_id
            or not enabled() or old.stop.is_set() or old.collecting
            or old.responses or (old.pending is not None and not old.pending.done())
            or old.task is None or old.task.done()
            or time.monotonic()-old.started_at<MIN_ROTATION_SECONDS):
        return False
    old.reason="rotation"
    old.stop.set()
    try:
        await asyncio.wait_for(asyncio.shield(old.task),timeout=12)
    except (TimeoutError,RuntimeError):
        return False
    return _live is None and old.page.is_closed() and enabled()


def retain(mgr,identity,page,self_uid,profiles):
    global _live
    # Called only after a successful authenticated, guarded collection
    # (history coverage may be bounded). One resident page per process;
    # any rotation must finish the old observer's cleanup first.
    if (_live is not None or not enabled() or not self_uid
            or type(getattr(identity,"account_id",None)) is not int
            or getattr(identity,"platform","")!="shipinhao"):
        return False
    observer=Observer(mgr,identity,page,self_uid,profiles)
    try:
        observer.attach()
        observer.task=asyncio.create_task(observer.run())
    except Exception:
        observer.detach()
        return False
    _live=observer
    observer.publish_status("observing",force=True)
    LOG.info("video-channel native DM observer started")
    return True
