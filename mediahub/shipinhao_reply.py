"""Explicit, single-conversation Weixin Channels text reply.

Wire format evidence: dsxksss/wx_video_sdk (client.py and api_fields.py).
Reuse the logged-in browser only; no cookie export or external service.
"""
import asyncio
import json
import time
import uuid

from .shipinhao_dm import ORIGIN, PAGE, identifier, read, ReadError

SEND_URL=ORIGIN+"/cgi-bin/mmfinderassistant-bin/private-msg/send-private-msg"
UNCERTAIN="write_uncertain:视频号发送结果未确认，请先核对原版会话，勿重复发送"


def acknowledged(raw):
    """Recognize explicit zero business codes, never HTTP-only success."""
    if not isinstance(raw,dict):
        return False
    containers=[raw]
    data=raw.get("data")
    if isinstance(data,dict):
        containers.append(data)
    for envelope in tuple(containers):
        if "baseResp" in envelope:
            base=envelope["baseResp"]
            if not isinstance(base,dict):
                return False
            containers.append(base)
    codes=[obj[key] for obj in containers for key in ("errCode","errcode") if key in obj]
    return bool(codes) and all((type(code) is int and code==0) or (type(code) is str and code=="0") for code in codes)


async def send_text(mgr, identity, session_id, peer_uid, text, on_submit):
    if not identifier(session_id) or not identifier(peer_uid) or not isinstance(text,str) or not 1<=len(text.strip())<=500:
        return False,"invalid_target:视频号会话或回复内容无效"
    page=None
    submitted=False
    try:
        async with asyncio.timeout(100):
            page=await mgr.new_page(identity,block_media=False)
            await page.goto(PAGE,wait_until="domcontentloaded",timeout=30000)
            if not page.url.startswith(PAGE):
                return False,"logged_out:视频号私信页面未就绪"
            own=await read(page,"get-finder-username",{})
            self_uid=identifier(own.get("finderUsername") or own.get("username") or own.get("finder_username") or own.get("finderUserName"))
            if not self_uid or self_uid==peer_uid:
                return False,"invalid_target:无法确认视频号发送方"
            info=await read(page,"get-session-info",{"sessionId":[session_id]})
            rows=info.get("sessionInfo")
            matches=[row for row in rows if isinstance(row,dict) and identifier(row.get("sessionId"))==session_id] if isinstance(rows,list) else []
            if len(matches)!=1 or identifier(matches[0].get("username"))!=peer_uid:
                return False,"invalid_target:视频号会话接收方与本地记录不一致"
            if not page.url.startswith(PAGE):
                return False,"logged_out:视频号私信页面已改变"
            payload={"timestamp":str(int(time.time()*1000)),"_log_finder_id":self_uid,
                     "_log_finder_uin":"","rawKeyBuff":None,"pluginSessionId":None,"scene":7,"reqScene":7,
                     "msgPack":{"sessionId":session_id,"fromUsername":self_uid,"toUsername":peer_uid,
                                "msgType":1,"textMsg":{"content":text.strip()},"cliMsgId":str(uuid.uuid4())}}
            # Persist the upstream write receipt before dispatch. Never retry a
            # request after it may have reached the platform.
            on_submit()
            submitted=True
            response=await page.evaluate("""async ({url,payload})=>{
                if(location.origin!=="https://channels.weixin.qq.com" || !location.pathname.startsWith("/platform/private_msg"))
                    return {status:0};
                const ctrl=new AbortController();
                const timer=setTimeout(()=>ctrl.abort(),15000);
                try {
                    const r=await fetch(url,{method:"POST",credentials:"same-origin",redirect:"error",
                      headers:{"Content-Type":"application/json;charset=UTF-8","Accept":"application/json","X-Requested-With":"XMLHttpRequest"},
                      body:JSON.stringify(payload),signal:ctrl.signal});
                    const body=await r.text();
                    return {status:r.status,body:body.length<=65536?body:""};
                } finally {clearTimeout(timer);}
            }""",{"url":SEND_URL,"payload":payload})
            if not isinstance(response,dict) or response.get("status") not in (200,201):
                return False,UNCERTAIN
            raw=json.loads(response.get("body",""))
            if not isinstance(raw,dict):
                return False,UNCERTAIN
            # Require explicit business success, not merely an HTTP 2xx.
            if acknowledged(raw):
                return True,""
            return False,UNCERTAIN
    except ReadError as exc:
        return False,UNCERTAIN if submitted else str(exc)
    except Exception:
        return False,UNCERTAIN if submitted else "not_captured:视频号回复前置检查失败"
    finally:
        if page is not None:
            try:
                await asyncio.wait_for(mgr.finish_page(identity,page),timeout=8)
            except Exception:
                try:
                    await asyncio.wait_for(page.close(),timeout=3)
                except Exception:
                    pass


async def send_existing(mgr,identity,account_id,session_id,peer_uid,text,on_submit):
    from app.db import get_session
    from app.models import DouyinAccount,DmConversation
    from sqlmodel import select
    with get_session() as db:
        acc=db.get(DouyinAccount,account_id)
        conv=db.exec(select(DmConversation).where(DmConversation.account_id==account_id,
            DmConversation.platform=="shipinhao",DmConversation.conv_id==session_id)).first()
        if not acc or acc.platform!="shipinhao" or acc.status!="active" or not conv or not conv.peer_uid or conv.peer_uid!=peer_uid:
            return False,"invalid_target:视频号账号或会话身份未确认"
    return await send_text(mgr,identity,session_id,peer_uid,text,on_submit)
