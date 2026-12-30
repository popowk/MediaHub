"""Read-only video-channel inbox adapter for an explicitly selected account.

Uses the account's existing CreatorHub browser session and same-origin helper
read endpoints. No credential extraction, signature generation, send endpoints
or external service. Endpoint/field evidence: social-harvest's public
weixin-channels documentation and shared.js (Apache-2.0); this is an
independent bounded Python implementation, not copied adapter source.
"""
import asyncio
from collections import defaultdict
from datetime import datetime
import json
import re
import time
from urllib.parse import urlsplit

ORIGIN="https://channels.weixin.qq.com"
PAGE=ORIGIN+"/platform/private_msg"
PREFIX="/micro/interaction/cgi-bin/mmfinderassistant-bin/private-msg/"
READS={"get-history-msg","get-new-msg","get-session-info","get-finder-username"}
MAX_BYTES=4*1024*1024
MAX_PAGES=3
MAX_NEW_PAGES=2
MAX_ROWS=1000
MAX_THREADS=30
COLLECTION_TIMEOUT=100
FULL_RECONCILE_SECONDS=900


class CollectionBatch(list):
    """Private in-process checkpoint, never included in HTTP response/logs."""
    def __init__(self, rows, observer, cursor, full_at):
        super().__init__(rows)
        self.observer=observer
        self.cursor=cursor
        self.full_at=full_at

    def committed(self,account_id):
        from .shipinhao_live import checkpoint_owner
        observer=self.observer
        if (observer.identity.account_id==account_id and checkpoint_owner(
                observer.mgr,observer.identity,observer.page,observer.self_uid) is observer):
            observer.cursor=self.cursor
            observer.last_full_at=self.full_at


class ReadError(ValueError):
    def __init__(self,message,*,business_code=""):
        super().__init__(message)
        self.business_code=business_code


def identifier(value):
    if isinstance(value,bool) or not isinstance(value,(str,int)):
        return ""
    result=str(value)
    return result if 0<len(result)<=512 and not any(ord(c)<32 for c in result) else ""


def timestamp(value):
    if isinstance(value,bool) or not isinstance(value,(int,str)):
        return 0
    try:
        n=int(value)
    except (ValueError,TypeError):
        return 0
    if n>10**12:
        n//=1000
    return n if 0<n<=int(time.time())+300 else 0


def unwrap(raw):
    if not isinstance(raw,dict):
        raise ReadError("invalid_response:视频号响应格式异常")
    data=raw.get("data",raw)
    if not isinstance(data,dict):
        raise ReadError("invalid_response:视频号响应格式异常")
    base=data.get("baseResp",raw.get("baseResp",{}))
    if not isinstance(base,dict):
        raise ReadError("invalid_response:视频号响应格式异常")
    for value in (raw.get("errCode",raw.get("errcode",0)),base.get("errcode",base.get("errCode",0))):
        if value not in (0,"0",None):
            # Do not return raw platform errors, which may include private data.
            message=" ".join(str(x) for x in (raw.get("message",""),raw.get("errmsg",""),raw.get("errMsg",""),base.get("errmsg",""),base.get("errMsg",""))).lower()
            code=str(value) if not isinstance(value,bool) and re.fullmatch(r"-?[0-9]{1,12}",str(value)) else ""
            suffix="; business_code="+code if code else ""
            if any(x in message for x in ("验证","权限","受限","verify","verification","forbidden")):
                raise ReadError("verification_required:视频号权限或验证限制"+suffix)
            if any(x in message for x in ("登录态失效","登录态已失效","登录失效","登录过期","未登录","请登录","重新登录",
                                          "login expired","login required","not logged in","please login","session expired","unauthenticated","authentication expired")):
                raise ReadError("logged_out:视频号登录态失效"+suffix)
            raise ReadError("upstream_error:视频号读取接口返回错误"+suffix,business_code=code)
    return data


def direction(row,self_uid,peer_uid):
    sender=identifier(row.get("fromUsername") or row.get("fromUserName"))
    receiver=identifier(row.get("toUsername") or row.get("toUserName"))
    if self_uid and sender==self_uid and receiver!=self_uid:
        return "out"
    if self_uid and receiver==self_uid and sender!=self_uid:
        return "in"
    if peer_uid and sender==peer_uid and receiver!=peer_uid:
        return "in"
    if peer_uid and receiver==peer_uid and sender!=peer_uid:
        return "out"
    return "unknown"


GREETING_MARKER="[打招呼]"


def message_content(row):
    """Recognize explicit greeting envelopes, never guess numeric message types.

    The actual greeting schema remains to be verified against a live account.
    An unrecognized nontext message retains its identity and notification.
    """
    text_msg=row.get("textMsg")
    body=text_msg.get("content") if isinstance(text_msg,dict) else None
    greeting=row.get("greetingMsg")
    explicit=isinstance(greeting,dict) or any(
        isinstance(row.get(key),str) and row[key].strip().lower() in ("greeting","打招呼")
        for key in ("msgType","messageType","type"))
    if explicit:
        content=greeting.get("content") if isinstance(greeting,dict) else None
        # Native envelopes may carry explicit greeting metadata and a textMsg
        # body at the same time. Preserve the actual text and greeting type.
        if isinstance(content,str) and content.strip():
            return content,"greeting"
        return (body if isinstance(body,str) and body.strip() else GREETING_MARKER),"greeting"
    if isinstance(body,str) and body.strip():
        return body,"text"
    return "","nontext"


def prefer_existing_body(existing, candidate):
    # Do not overwrite actual content with a synthetic greeting placeholder.
    return bool(existing and existing.strip() and
                (not candidate.strip() or
                 (candidate==GREETING_MARKER and existing!=GREETING_MARKER)))


def normalize(rows,profiles,self_uid):
    groups=defaultdict(dict)
    conflicts=set()
    for row in rows:
        if not isinstance(row,dict):
            continue
        conv=identifier(row.get("sessionId"))
        # Never manufacture IDs from text or nickname; JSON is parsed in Python
        # so 64-bit platform IDs remain exact.
        mid=identifier(row.get("svrMsgId") or row.get("msgId") or row.get("seq"))
        stamp=timestamp(row.get("ts"))
        if not conv or not mid or not stamp:
            continue
        info=profiles.get(conv,{})
        peer=identifier(info.get("username"))
        body,kind=message_content(row)
        candidate={"msg_id":mid,"direction":direction(row,self_uid,peer),
                   "text":body[:16000],"msg_type":kind,"create_time":stamp}
        key=(conv,mid)
        if key in conflicts:
            continue
        existing=groups[conv].get(mid)
        if existing is not None:
            # History and incremental reads may overlap. Retain verified
            # direction and known content rather than accepting a sparse copy.
            # Contradictory timestamps/directions are not safe to notify.
            known={existing["direction"],candidate["direction"]}-{"unknown"}
            if existing["create_time"]!=stamp or len(known)>1:
                conflicts.add(key)
                groups[conv].pop(mid,None)
                continue
            if known:
                candidate["direction"]=next(iter(known))
            if prefer_existing_body(existing["text"],candidate["text"]):
                candidate["text"]=existing["text"]
                candidate["msg_type"]=existing["msg_type"]
        groups[conv][mid]=candidate
    output=[]
    for conv,by_id in groups.items():
        if not by_id:
            continue
        messages=sorted(by_id.values(),key=lambda m:(m["create_time"],m["msg_id"]))[-100:]
        latest=messages[-1]
        info=profiles.get(conv,{})
        nick=info.get("nickname")
        output.append({"conv_id":conv,"peer_uid":identifier(info.get("username")),
                       "peer_nickname":nick[:256] if isinstance(nick,str) else "",
                       "last_text":latest["text"],"last_time":latest["create_time"],
                       "messages":messages})
    return sorted(output,key=lambda c:c["last_time"],reverse=True)[:MAX_THREADS]


def _login_page(url):
    target=urlsplit(url)
    return (target.scheme=="https" and target.netloc=="channels.weixin.qq.com" and
            ("login" in target.path.lower().split("/") or target.path.lower().rstrip("/")=="/login.html"))


async def read(page,name,payload):
    if name in READS and _login_page(page.url):
        raise ReadError("logged_out:视频号跳转至登录页; stage="+name)
    if name not in READS or urlsplit(page.url).netloc!="channels.weixin.qq.com" or not page.url.startswith(ORIGIN+"/"):
        raise ReadError("unavailable:视频号页面或读取接口未确认")
    try:
        result=await page.evaluate("""async ({url,payload,maxBytes}) => {
        const ctrl=new AbortController();
        const timeout=setTimeout(()=>ctrl.abort(),15000);
        try {
            const r=await fetch(url,{method:"POST",credentials:"same-origin",redirect:"error",
                headers:{"Content-Type":"application/json;charset=UTF-8","Accept":"application/json","X-Requested-With":"XMLHttpRequest"},
                body:JSON.stringify(payload),signal:ctrl.signal});
            if(!r.ok)return {status:r.status};
            const body=await r.text();
            return body.length<=maxBytes?{status:r.status,body}:{status:413};
        } finally {clearTimeout(timeout);}
    }""",{"url":ORIGIN+PREFIX+name,"payload":payload,"maxBytes":MAX_BYTES})
    except Exception:
        if _login_page(page.url):
            raise ReadError("logged_out:视频号跳转至登录页; stage="+name) from None
        raise ReadError("not_captured:视频号浏览器请求失败; stage="+name) from None
    if not isinstance(result,dict):
        raise ReadError("invalid_response:视频号读取响应异常; stage="+name)
    status=result.get("status")
    suffix="; stage="+name+("; remote_http="+str(status) if type(status) is int and 100<=status<=599 else "")
    if status in (401,403):
        raise ReadError("verification_required:视频号登录或权限检查"+suffix)
    if status==429:
        raise ReadError("rate_limited:视频号请求频率受限"+suffix)
    # The POST read endpoints may return HTTP 201 as well as 200.
    # A successful transport still requires valid JSON and business/schema checks.
    if status not in (200,201) or not isinstance(result.get("body"),str):
        raise ReadError("upstream_error:视频号读取请求未完成"+suffix)
    try:
        return unwrap(json.loads(result["body"]))
    except (ValueError,TypeError) as exc:
        if isinstance(exc,ReadError):
            # These identity failures sometimes precede a login redirect.
            # Observe the existing page only. A business code alone cannot
            # invalidate an account or justify another platform request.
            if name=="get-finder-username" and exc.business_code in ("300342","300334"):
                for _ in range(4):
                    if _login_page(page.url) or not page.url.startswith(PAGE):
                        break
                    await asyncio.sleep(.25)
                if _login_page(page.url):
                    raise ReadError("logged_out:视频号跳转至登录页; business_code="+exc.business_code+suffix) from None
            raise ReadError(str(exc)+suffix) from None
        raise ReadError("invalid_response:视频号读取响应异常"+suffix) from None


async def read_pages(page,name,cursor,max_pages,max_rows):
    rows=[]
    seen={cursor}
    for _ in range(max_pages):
        data=await read(page,name,{"cookie":cursor})
        batch=data.get("msg")
        if not isinstance(batch,list):
            raise ReadError("invalid_response:视频号消息字段未确认; stage="+name)
        remaining=max_rows-len(rows)
        rows.extend(batch[:remaining])
        nxt=data.get("cookie")
        continuing=data.get("isContinue",False)
        if continuing not in (False,True,0,1):
            raise ReadError("invalid_response:视频号分页状态未确认; stage="+name)
        if len(batch)>remaining:
            return rows,cursor,False
        if not continuing:
            # Terminal page may carry the cursor required for get-new-msg.
            if isinstance(nxt,str) and 0<len(nxt)<=8192:
                cursor=nxt
            return rows,cursor,True
        if not isinstance(nxt,str) or not nxt or len(nxt)>8192 or nxt in seen or len(rows)>=max_rows:
            return rows,cursor,False
        seen.add(nxt)
        cursor=nxt
    return rows,cursor,False


async def collect(mgr,identity):
    from .shipinhao_live import borrow,release_borrow,checkpoint_owner
    page=None
    retained=False
    observer=None
    success=False
    self_uid=None
    profiles={}
    try:
        async with asyncio.timeout(COLLECTION_TIMEOUT):
            observer=borrow(mgr,identity)
            if observer is not None:
                page=observer.page
                retained=True
            else:
                page=await mgr.new_page(identity,block_media=False)
                await page.goto(PAGE,wait_until="domcontentloaded",timeout=30000)
            if not page.url.startswith(ORIGIN+"/platform/private_msg"):
                # Unexpected navigation alone is not proof of expired login.
                if _login_page(page.url):
                    return [],"logged_out:视频号跳转至登录页; stage=navigate"
                return [],"invalid_response:视频号私信页面未就绪; stage=navigate"
            own=await read(page,"get-finder-username",{})
            self_uid=identifier(own.get("finderUsername") or own.get("username") or own.get("finder_username") or own.get("finderUserName"))
            if not self_uid:
                return [],"invalid_response:无法确认视频号登录账号字段; stage=get-finder-username"
            if observer is not None and (observer.stop.is_set() or self_uid!=observer.self_uid):
                return [],"invalid_response:视频号常驻页面身份已变化; stage=get-finder-username"
            now=time.monotonic()
            checkpoint=None
            full_at=now
            prior=observer.cursor if observer is not None else None
            prior_full=observer.last_full_at if observer is not None else None
            incremental=bool(prior and prior_full is not None
                             and 0<=now-prior_full<FULL_RECONCILE_SECONDS)
            # Invalidate the old checkpoint before any read. Only a committed
            # batch can establish the next one, including an empty batch.
            if observer is not None:
                observer.cursor=None
                observer.last_full_at=None
            if incremental:
                rows,end,complete=await read_pages(page,"get-new-msg",prior,MAX_NEW_PAGES,MAX_ROWS)
                limited=not complete
                full_at=prior_full
                if complete and end and end!=prior:
                    checkpoint=end
            else:
                rows,cursor,complete=await read_pages(page,"get-history-msg","",MAX_PAGES,MAX_ROWS)
                # Use the terminal history cursor for the new-message read.
                # Never advance past a truncated window or ambiguous cursor.
                limited=not complete
                if complete and cursor and len(rows)<MAX_ROWS:
                    fresh,end,fresh_complete=await read_pages(page,"get-new-msg",cursor,MAX_NEW_PAGES,MAX_ROWS-len(rows))
                    rows.extend(fresh)
                    limited=not fresh_complete
                    if fresh_complete and end and end!=cursor:
                        checkpoint=end
                elif complete and len(rows)>=MAX_ROWS:
                    limited=True
            # Bound session lookups to the most recent observed conversations.
            candidates=normalize(rows,{},self_uid)
            profiles={}
            if candidates:
                info=await read(page,"get-session-info",{"sessionId":[c["conv_id"] for c in candidates]})
                if not isinstance(info.get("sessionInfo"),list):
                    # A successful transport/business response lacking optional
                    # customer metadata must not discard verified message rows.
                    # Actual auth/risk/transport errors from read() still stop.
                    from .shipinhao_live import verified_rows
                    known_profiles=observer.profiles if observer is not None else {}
                    accepted_rows=verified_rows({"msg":rows},self_uid,known_profiles)
                    if not accepted_rows:
                        raise ReadError("invalid_response:视频号会话信息字段未确认; stage=get-session-info")
                    rows=accepted_rows
                    profiles={c["conv_id"]:known_profiles[c["conv_id"]] for c in candidates
                              if c["conv_id"] in known_profiles}
                    limited=True
                else:
                    wanted={c["conv_id"] for c in candidates}
                    profiles={identifier(r.get("sessionId")):r for r in info["sessionInfo"]
                              if isinstance(r,dict) and identifier(r.get("sessionId")) in wanted}
            result=normalize(rows,profiles,self_uid)
            if (rows or limited) and not result:
                return [],"not_captured:视频号消息读取不完整，未确认空会话; stage=normalize"
            # Mark a bounded or partially normalized collection explicitly.
            accepted=sum(len(c["messages"]) for c in result)
            identities=set()
            invalid=0
            for row in rows:
                conv=identifier(row.get("sessionId")) if isinstance(row,dict) else ""
                mid=identifier(row.get("svrMsgId") or row.get("msgId") or row.get("seq")) if isinstance(row,dict) else ""
                if conv and mid and timestamp(row.get("ts")):
                    identities.add((conv,mid))
                else:
                    invalid+=1
            # Repeated copies of the same message are ordinary deduplication,
            # not evidence that the collected message window was truncated.
            limited=limited or invalid>0 or accepted<len(identities)
            for thread in result:
                thread["collection_limited"]=limited
            # Bounded history is not a failed authentication. A busy account
            # may always exceed the history/thread limits; that must not
            # permanently prevent passive observation of new native responses.
            # No cursor is advanced and scheduled reconciliation is unchanged.
            # Malformed rows, in contrast, are not evidence of a valid baseline.
            if observer is not None and observer.stop.is_set():
                return [],"not_captured:视频号常驻监听已停止; stage=normalize"
            success=invalid==0 and (not limited or bool(result))
            # Partial metadata recovery never establishes a new cursor;
            # the next guarded reconciliation will retry the full history.
            if success and observer is None:
                from .shipinhao_live import retain,rotation_ready
                if await rotation_ready(mgr,identity):
                    retained=retain(mgr,identity,page,self_uid,profiles)
            # Keep opaque cursor only in memory on the same resident page.
            # No checkpoint for incomplete, ambiguous or unknown-direction
            # results; historical reconciliation remains the safe fallback.
            owner=checkpoint_owner(mgr,identity,page,self_uid)
            if (owner is not None and success and not limited and checkpoint
                    and not getattr(owner,"network_failures",0)
                    and all(m["direction"] in ("in","out") for c in result for m in c["messages"])):
                return CollectionBatch(result,owner,checkpoint,full_at),""
            return result,""
    except ReadError as exc:
        return [],str(exc)
    except TimeoutError:
        return [],"not_captured:视频号采集超出本轮时限"
    except Exception:
        return [],"not_captured:视频号私信页面读取失败"
    finally:
        if observer is not None:
            release_borrow(observer,success=success,self_uid=self_uid,profiles=profiles)
        if page is not None and not retained:
            try:
                await asyncio.wait_for(mgr.finish_page(identity,page),timeout=8)
            except Exception:
                try:
                    await asyncio.wait_for(page.close(),timeout=3)
                except Exception:
                    pass


def merge_message(msg,row):
    """Merge a stable message without degrading a previously known body."""
    changed=False
    def assign(key,value):
        nonlocal changed
        if getattr(msg,key,None)!=value:
            setattr(msg,key,value)
            changed=True
    if row["direction"]!="unknown" or msg.direction not in ("in","out") or msg.id is None:
        assign("direction",row["direction"])
    # History and native responses can have different levels of detail.
    # An empty/nontext copy must not erase previously captured text.
    if not prefer_existing_body(msg.text,row["text"]):
        assign("text",row["text"])
        assign("msg_type",row["msg_type"])
    assign("create_time",row["create_time"])
    return changed


def existing_messages(session,model,select,account_id,conv,rows):
    """Read only the current batch's message IDs, scoped to its conversation."""
    ids=list(dict.fromkeys(row["msg_id"] for row in rows))
    existing={}
    # Stay well below SQLite's traditional 999 bound-parameter limit even
    # when a future caller supplies a larger batch than normalize() does.
    for start in range(0,len(ids),200):
        matches=session.exec(select(model).where(model.account_id==account_id,
            model.platform=="shipinhao",model.conv_id==conv,
            model.msg_id.in_(ids[start:start+200])).order_by(model.id)).all()
        for msg in matches:
            existing.setdefault(msg.msg_id,msg)
    return existing


def persist(account_id,threads):
    # Run inside the pinned CreatorHub process; use its existing transaction.
    from app.db import get_session
    from app.models import DouyinAccount,DmConversation,DmMessage
    from sqlmodel import select
    added=0
    count=0
    with get_session() as s:
        acc=s.get(DouyinAccount,account_id)
        if acc is None or acc.platform!="shipinhao" or acc.status!="active":
            raise ReadError("账号不存在或未登录")
        for thread in threads:
            conv=thread["conv_id"]
            c=s.exec(select(DmConversation).where(DmConversation.account_id==account_id,
                    DmConversation.platform=="shipinhao",DmConversation.conv_id==conv)).first()
            if c is None:
                c=DmConversation(account_id=account_id,platform="shipinhao",conv_id=conv)
            c.peer_uid=thread["peer_uid"] or c.peer_uid
            c.peer_nickname=thread["peer_nickname"] or c.peer_nickname
            if thread["last_time"]>c.last_time:
                c.last_time=thread["last_time"]
                c.last_text=thread["last_text"]
            elif thread["last_time"]==c.last_time and (thread["last_text"].strip() or not (c.last_text or "").strip()):
                c.last_text=thread["last_text"]
            c.fetched_at=datetime.utcnow()
            s.add(c)
            existing=existing_messages(s,DmMessage,select,account_id,conv,thread["messages"])
            for row in thread["messages"]:
                msg=existing.get(row["msg_id"])
                new=msg is None
                if new:
                    msg=DmMessage(account_id=account_id,platform="shipinhao",conv_id=conv,msg_id=row["msg_id"])
                    existing[row["msg_id"]]=msg
                    added+=1
                changed=merge_message(msg,row)
                if new or changed:
                    s.add(msg)
                count+=1
        s.commit()
    # Advance only after the source transaction successfully committed.
    # A failed write or process restart must fall back to history.
    if isinstance(threads,CollectionBatch):
        threads.committed(account_id)
    return {"ok":True,"fetched":len(threads),"added":added,"messages":count,"source":"browser",
            "partial":any(t.get("collection_limited",False) for t in threads),
            "under_ten":sum(len(t["messages"])<10 for t in threads)}
