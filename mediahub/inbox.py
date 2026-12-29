"""Read-only local inbox queries, independent of the upstream UI asset."""
from urllib.parse import quote
from . import catalog
from .native_gateway import dm_sync_result
from .message_display import display_rows, display_message
from .contact_details import nickname_rows, phone_details, phone_search, matches_phone
import json
import logging
import time
from .diagnostics import task_detail, record
import re
from pathlib import Path

SUPPORTED=("douyin","xhs")
EXPERIMENTAL=("shipinhao",)
READABLE=SUPPORTED+EXPERIMENTAL

def _notice_refs(queue):
    """Read only recent references. One message may have several delivery routes."""
    if queue is None:
        return []
    now=int(time.time())
    return catalog.rows(queue.path,"""SELECT d.source_id AS id,d.event_id AS event,
        d.event_time AS stamp,d.platform,d.account,s.event_id IS NULL AND max(coalesce(d.queued_at,d.event_time))>=
            (SELECT event_time FROM dm_inbox_seen WHERE event_id='baseline') AS unseen
        FROM dm_delivery d LEFT JOIN dm_inbox_seen s USING(event_id)
        WHERE d.platform IN ('douyin','xhs') AND d.source_id>0 AND d.event_time BETWEEN ? AND ?
        GROUP BY d.source_id,d.event_id,d.event_time,d.platform,d.account,s.event_id""",
        (now-86400,now+300))


def _event_key(platform,account,conv,msg):
    from .dm_queue import message_identity
    return message_identity(dict(platform=platform,account_id=account,conv_id=conv,msg_id=msg))


def _inbox_view(queue,kwargs):
    """Join by exact source identity before filtering, sorting or applying the page limit.

    The notification worker can see a committed message many minutes before
    the platform supplies its conversation. Do not create a reply target.
    """
    refs=_notice_refs(queue)
    if not refs:
        return "",(),"dmconversation", "0"
    kwargs["functions"]=(*kwargs.get("functions",()),("mh_event",4,_event_key))
    sql="""WITH notified AS (
        SELECT m.platform,m.account_id,m.conv_id,m.create_time,m.id,m.text,
               json_extract(j.value,'$.unseen') AS unseen
        FROM json_each(?) j JOIN dmmessage m ON m.id=json_extract(j.value,'$.id')
        WHERE m.platform=json_extract(j.value,'$.platform')
          AND CAST(m.account_id AS TEXT)=json_extract(j.value,'$.account')
          AND m.create_time=json_extract(j.value,'$.stamp') AND m.direction='in'
          AND trim(m.conv_id)<>'' AND trim(m.msg_id)<>'' AND m.msg_id NOT LIKE 'last:%'
          AND mh_event(m.platform,m.account_id,m.conv_id,m.msg_id)=json_extract(j.value,'$.event')
    ), missing AS (
        SELECT m.*,row_number() OVER (PARTITION BY m.platform,m.account_id,m.conv_id
            ORDER BY m.create_time DESC,m.id DESC) AS rn,
            sum(m.unseen) OVER (PARTITION BY m.platform,m.account_id,m.conv_id) AS fresh
        FROM notified m WHERE NOT EXISTS (SELECT 1 FROM dmconversation c
            WHERE c.platform=m.platform AND c.account_id=m.account_id AND c.conv_id=m.conv_id
              AND c.last_time>=m.create_time)
    ), latest AS (
        SELECT m.platform,m.account_id,m.conv_id,r.id,r.text,r.create_time,
            CASE WHEN r.direction='out' THEN 0 ELSE m.fresh END AS fresh
        FROM missing m JOIN dmmessage r ON r.id=(
            SELECT x.id FROM dmmessage x WHERE x.platform=m.platform AND x.account_id=m.account_id
                AND x.conv_id=m.conv_id AND x.direction IN ('in','out') AND trim(x.msg_id)<>''
                AND x.msg_id NOT LIKE 'last:%' AND x.create_time BETWEEN m.create_time AND ?
            ORDER BY x.create_time DESC,x.id DESC LIMIT 1)
        WHERE m.rn=1
    ), visible AS (
        SELECT c.id,c.platform,c.account_id,c.conv_id,c.peer_uid,c.peer_sec_uid,c.peer_nickname,
            CASE WHEN m.id IS NULL THEN c.last_text ELSE m.text END AS last_text,
            coalesce(m.create_time,c.last_time) AS last_time,
            max(coalesce(c.unread_count,0),coalesce(m.fresh,0)) AS unread_count,0 AS waiting
        FROM dmconversation c LEFT JOIN latest m ON m.platform=c.platform
            AND m.account_id=c.account_id AND m.conv_id=c.conv_id
        UNION ALL
        SELECT m.id,m.platform,m.account_id,m.conv_id,'','','',m.text,m.create_time,m.fresh,1
        FROM latest m WHERE NOT EXISTS (SELECT 1 FROM dmconversation c
            WHERE c.platform=m.platform AND c.account_id=m.account_id AND c.conv_id=m.conv_id)
    ) """
    return sql,(json.dumps(refs,separators=(",",":")),int(time.time())+300),"visible","c.waiting"


def account_directory(source,accounts,*,queue=None):
    import sqlite3
    try:
        options={}
        prefix,args,table,_=_inbox_view(queue,options)
        counts=catalog.rows(source,prefix+f"""SELECT platform,account_id,
            SUM(CASE WHEN unread_count>0 THEN unread_count ELSE 0 END) AS unread,
            COUNT(CASE WHEN unread_count>0 THEN 1 END) AS unread_conversations
            FROM {table} WHERE platform IN ('douyin','xhs')
            GROUP BY platform,account_id""",args,**options)
        known=Path(source).is_file()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        counts=[]
        known=False
    lookup={(r["platform"],r["account_id"]):r for r in counts}
    result=[]
    for a in accounts:
        if a["platform"]=="kuaishou":
            continue
        supported=a["platform"] in SUPPORTED
        count=lookup.get((a["platform"],a["id"]),{})
        result.append({"id":a["id"],"platform":a["platform"],
            "name":a["alias"] or a["nickname"] or "未命名账号","status":a["status"],
            "supported":supported,"experimental":a["platform"] in EXPERIMENTAL,"unread":int(count.get("unread",0) or 0) if supported and known else None,
            "unread_conversations":int(count.get("unread_conversations",0) or 0) if supported and known else None})
    return result


def inbox_accounts(source):
    return [a for a in catalog.accounts(source) if a["platform"] in SUPPORTED]

def account(source, ident, *, experimental=False):
    if type(ident) is not int or ident<=0:
        raise ValueError("无效账号")
    found=next((a for a in catalog.accounts(source) if a["id"]==ident and a["platform"] in (READABLE if experimental else SUPPORTED)),None)
    if not found:
        raise ValueError("账号不存在或平台暂不支持")
    return found

def conversations(source, ident, *, queue=None):
    a=account(source,ident)
    if queue is not None:
        return [{key:r[key] for key in ("conv_id","peer_nickname","last_text","last_time","unread_count")}
                for r in aggregate_conversations(source,ident,queue=queue)]
    return display_rows(nickname_rows(source, """SELECT c.conv_id,__PEER_NAME__ AS peer_nickname,c.last_text,c.last_time,c.unread_count
        FROM dmconversation c WHERE c.account_id=? AND c.platform=?
        ORDER BY c.last_time DESC,c.id DESC LIMIT 200""",(ident,a["platform"])),"last_text",a["platform"])

# Explicit lead filters inspect locally stored, verified inbound messages only.
# Normal inbox refreshes do not scan historical message bodies.
def matches_display_phone(platform,text,number):
    # Never search hidden fields of a recognized structured emoji message.
    if platform=="kuaishou":
        return 0
    return matches_phone(display_message(platform,text),number)


def lead_filter(alias, enabled, number):
    if not enabled:
        return "",(),{}
    if alias not in ("c","l"):
        raise ValueError("invalid lead scope")
    sql=f""" AND EXISTS (SELECT 1 FROM dmmessage m
        WHERE m.account_id={alias}.account_id AND m.platform={alias}.platform
        AND m.conv_id={alias}.conv_id AND m.direction='in'
        AND COALESCE(TRIM(m.msg_id),'')!='' AND m.msg_id NOT LIKE 'last:%'
        AND mediahub_matches_phone(m.platform,m.text,?)=1)"""
    return sql,(number,),{"functions":(("mediahub_matches_phone",3,matches_display_phone),)}

def aggregate_conversations(source,ident=None,unread=False,search="",*,archived=False,leads=False,queue=None):
    """Show local conversations across the supported and video-channel accounts."""
    selected=account(source,ident,experimental=True) if ident is not None else None
    experiment=bool(selected and selected["platform"] in EXPERIMENTAL)
    if type(unread) is not bool or not isinstance(search,str) or len(search)>100:
        raise ValueError("无效会话筛选")
    search=search.strip()
    if type(archived) is not bool or type(leads) is not bool:
        raise ValueError("无效历史会话筛选")
    number=phone_search(search)
    if number:
        search=""
    if archived:
        if unread or experiment:
            return []
        return archived_conversations(source,ident,search,leads=leads,number=number)
    clause,extra,kwargs=lead_filter("c",leads or bool(number),number)
    prefix,args,table,waiting=_inbox_view(queue,kwargs)
    return display_rows(nickname_rows(source,prefix+f"""SELECT c.account_id,c.platform,c.conv_id,__PEER_NAME__ AS peer_nickname,
        {waiting} AS awaiting_summary,{waiting} AS archived,
        c.last_text,c.last_time,c.unread_count,
        COALESCE(NULLIF(a.alias,''),NULLIF(a.nickname,''),'未命名账号') AS account_name
        FROM {table} c JOIN douyinaccount a ON a.id=c.account_id AND a.platform=c.platform
        WHERE c.platform IN ('douyin','xhs','shipinhao')
        AND (? IS NULL OR c.account_id=?)
        AND (?=0 OR c.unread_count>0)
        AND (?='' OR instr(lower(__PEER_NAME__),lower(?))>0
        OR instr(lower(COALESCE(c.last_text,'')),lower(?))>0
        OR instr(lower(COALESCE(a.alias,'')),lower(?))>0
        OR instr(lower(COALESCE(a.nickname,'')),lower(?))>0)"""+clause+"""
        ORDER BY c.last_time DESC,c.id DESC LIMIT 200""",
        args+(ident,ident,int(unread),search,search,search,search,search)+extra,**kwargs),"last_text")

def archived_conversations(source,ident,search,*,leads=False,number=""):
    # Only real messages for existing supported accounts, never orphan summaries.
    # Query this larger history set only when the operator explicitly opens it.
    clause,extra,kwargs=lead_filter("l",leads or bool(number),number)
    return display_rows(catalog.rows(source,"""WITH latest AS (
        SELECT m.account_id,m.platform,m.conv_id,m.text,m.create_time,m.id,
        ROW_NUMBER() OVER (PARTITION BY m.account_id,m.platform,m.conv_id
                           ORDER BY m.create_time DESC,m.id DESC) AS rn
        FROM dmmessage m JOIN douyinaccount a ON a.id=m.account_id AND a.platform=m.platform
        WHERE COALESCE(m.direction,'')<>'hidden' AND m.platform IN ('douyin','xhs') AND m.conv_id!='' AND COALESCE(TRIM(m.msg_id),'')!=''
        AND m.msg_id NOT LIKE 'last:%' AND (? IS NULL OR m.account_id=?)
        AND NOT EXISTS (SELECT 1 FROM dmconversation c
            WHERE c.account_id=m.account_id AND c.platform=m.platform AND c.conv_id=m.conv_id)
        )
        SELECT l.account_id,l.platform,l.conv_id,'历史会话（联系人未知）' AS peer_nickname,
        l.text AS last_text,l.create_time AS last_time,0 AS unread_count,1 AS archived,
        COALESCE(NULLIF(a.alias,''),NULLIF(a.nickname,''),'未命名账号') AS account_name
        FROM latest l JOIN douyinaccount a ON a.id=l.account_id AND a.platform=l.platform
        WHERE l.rn=1 AND (?='' OR instr(lower(COALESCE(l.text,'')),lower(?))>0
            OR instr(lower(COALESCE(a.alias,'')),lower(?))>0
            OR instr(lower(COALESCE(a.nickname,'')),lower(?))>0)"""+clause+"""
        ORDER BY l.create_time DESC,l.id DESC LIMIT 200""",(ident,ident,search,search,search,search)+extra,**kwargs),"last_text")


def mark_read(wb,ident,conv_id):
    from contextlib import closing
    queue=getattr(wb,"dm_queue",None)
    a,c=conversation(wb.source,ident,conv_id,allow_archive=True)
    refs=_notice_refs(queue)
    seen=[]
    if refs:
        actual={r["id"]:(r["create_time"],_event_key(a["platform"],ident,conv_id,r["msg_id"]))
                for r in catalog.rows(wb.source,"""SELECT id,create_time,msg_id FROM dmmessage
                    WHERE platform=? AND account_id=? AND conv_id=? AND direction='in'
                    AND create_time>=? AND trim(msg_id)<>'' AND msg_id NOT LIKE 'last:%'""",
                    (a["platform"],ident,conv_id,min(r["stamp"] for r in refs)))}
        seen=[(r["event"],r["stamp"]) for r in refs if actual.get(r["id"])==(r["stamp"],r["event"])]
    if not c.get("archived"):
        wb.upstream_status.require()
        result=catalog.call(wb.upstream_port,
            f"/api/accounts/{ident}/dm/conversations/{quote(c['conv_id'],safe='')}/mark-read",timeout=25)
        if not isinstance(result,dict) or result.get("ok") is not True:
            raise ValueError("本地已读状态未确认")
    elif not seen:
        raise ValueError("会话不存在，请先同步")
    if seen:
        with closing(queue.connect()) as db,db:
            db.execute("DELETE FROM dm_inbox_seen WHERE event_id<>'baseline' AND event_time<?",(int(time.time())-86400,))
            db.executemany("INSERT OR IGNORE INTO dm_inbox_seen VALUES(?,?)",seen)
    return {"ok":True,"scope":"local"}

def conversation(source,ident,conv_id,*,experimental=False,allow_archive=False):
    a=account(source,ident,experimental=experimental)
    if not isinstance(conv_id,str) or not conv_id or len(conv_id)>1024 or any(ord(c)<32 for c in conv_id):
        raise ValueError("无效会话")
    rows=nickname_rows(source,"""SELECT c.conv_id,__PEER_NAME__ AS peer_nickname,c.peer_uid,c.peer_sec_uid
        FROM dmconversation c WHERE c.account_id=? AND c.platform=? AND c.conv_id=? ORDER BY c.id DESC LIMIT 1""",
        (ident,a["platform"],conv_id))
    if not rows:
        if allow_archive and a["platform"] in SUPPORTED and catalog.rows(source,
                """SELECT 1 FROM dmmessage WHERE account_id=? AND platform=? AND conv_id=?
                   AND COALESCE(direction,'')<>'hidden' AND COALESCE(TRIM(msg_id),'')!='' AND msg_id NOT LIKE 'last:%' LIMIT 1""",(ident,a["platform"],conv_id)):
            return a,{"conv_id":conv_id,"archived":True}
        raise ValueError("会话不存在，请先同步")
    return a,rows[0]

def messages(source,ident,conv_id,limit=30):
    a,c=conversation(source,ident,conv_id,experimental=True,allow_archive=True)
    if type(limit) is not int or not 10<=limit<=100:
        raise ValueError("消息数量必须为10至100")
    # Real message IDs supersede exact matching last-message placeholders.
    rows=catalog.rows(source, """SELECT id,direction,text,msg_type,create_time,
        CASE WHEN COALESCE(TRIM(msg_id),'')='' OR msg_id LIKE 'last:%' THEN 1 ELSE 0 END AS summary_only
        FROM dmmessage AS m WHERE account_id=? AND platform=? AND conv_id=?
        AND COALESCE(m.direction,'')<>'hidden'
        AND (?=0 OR (COALESCE(TRIM(msg_id),'')!='' AND msg_id NOT LIKE 'last:%'))
        AND (COALESCE(msg_id,'') NOT LIKE 'last:%' OR NOT EXISTS (
            SELECT 1 FROM dmmessage AS real WHERE real.account_id=m.account_id
            AND real.platform=m.platform AND real.conv_id=m.conv_id
            AND COALESCE(TRIM(real.msg_id),'')!=''
            AND real.msg_id NOT LIKE 'last:%' AND real.create_time=m.create_time
            AND real.direction=m.direction AND real.text=m.text))
        ORDER BY create_time DESC,id DESC LIMIT ?""",(ident,a["platform"],c["conv_id"],int(bool(c.get("archived"))),limit+1))
    window=display_rows(list(reversed(rows[:limit])),"text",a["platform"])
    phone_cache={}
    contacts={}
    for message in reversed(window):
        if message["direction"]=="in" and not message["summary_only"]:
            details=phone_details(message["text"],cache=phone_cache)
            if details:
                message["phones"]=details
                for phone in details:
                    if len(contacts)<20:
                        contacts.setdefault(phone["number"],phone)
    return {"messages":window,"contact_phones":list(contacts.values()),"has_more":len(rows)>limit,"limit":limit,
            "real_count":sum(not r["summary_only"] and r["direction"]!="system" for r in window),
            "summary_count":sum(bool(r["summary_only"]) for r in window),
            "peer_nickname":c.get("peer_nickname",""),"archived":bool(c.get("archived")),"read_only":a["platform"]=="shipinhao" and not c.get("peer_uid"),
            "can_reply":a["status"]=="active" and not c.get("archived") and ((a["platform"] in SUPPORTED and bool(c.get("peer_uid") or c.get("peer_sec_uid"))) or (a["platform"]=="shipinhao" and bool(c.get("peer_uid"))))}

def recall_window(wb,ident,conv_id,record_id,stamp):
    """Hand off to the platform's own UI. Never delete or assert recall locally."""
    a,c=conversation(wb.source,ident,conv_id,experimental=True)
    if (a["status"]!="active" or type(record_id) is not int or record_id<=0 or
            type(stamp) is not int or stamp<=0):
        raise ValueError("请确认账号有效并重新选择已发消息")
    found=catalog.rows(wb.source,"""SELECT id FROM dmmessage WHERE id=? AND account_id=?
        AND platform=? AND conv_id=? AND direction='out' AND create_time=?
        AND trim(msg_id)<>'' AND msg_id NOT LIKE 'last:%'""",
        (record_id,ident,a["platform"],c["conv_id"],stamp))
    if len(found)!=1:
        raise ValueError("未找到对应的已发消息，请刷新会话")
    result=catalog.call(wb.upstream_port,f"/api/accounts/{ident}/open-browser",{},timeout=40)
    if not isinstance(result,dict) or result.get("ok") is not True:
        raise ValueError("未确认账号窗口已打开，请检查平台登录状态")
    if result.get("opened_verification_url") or result.get("logged_out") or result.get("login_state") in ("verification","logged_out"):
        return {"state":"verification"}
    return {"state":"window_opened"}


def contact_history(source,ident,conv_id):
    """Explicit, bounded lookup of stored verified inbound phone messages."""
    a,c=conversation(source,ident,conv_id,experimental=True,allow_archive=True)
    if a["platform"]=="kuaishou":
        return {"phones":[],"truncated":False}
    rows=catalog.rows(source,"""SELECT text,create_time FROM dmmessage
        WHERE account_id=? AND platform=? AND conv_id=? AND direction='in'
        AND COALESCE(TRIM(msg_id),'')!='' AND msg_id NOT LIKE 'last:%'
        AND mediahub_matches_phone(platform,text,'')=1
        ORDER BY create_time DESC,id DESC LIMIT 501""",
        (ident,a["platform"],c["conv_id"]),
        functions=(("mediahub_matches_phone",3,matches_display_phone),))
    cache={}
    contacts={}
    truncated=len(rows)>500
    for row in rows[:500]:
        for phone in phone_details(display_message(a["platform"],row["text"]),cache=cache):
            number=phone["number"]
            if number in contacts:
                continue
            if len(contacts)>=100:
                truncated=True
                continue
            stamp=row["create_time"]
            contacts[number]={**phone,"last_seen":stamp if type(stamp) is int and stamp>0 else None}
    return {"phones":list(contacts.values()),"truncated":truncated}

REPLY_STATES=("draft","pending","doing","done","failed","uncertain","canceled")

def reply_status(source,ident,conv_id):
    a,c=conversation(source,ident,conv_id,experimental=True)
    rows=catalog.rows(source,"""SELECT id,status,created_at,done_at,next_allowed_at
        FROM accountactiontask WHERE account_id=? AND platform=? AND conv_id=?
        AND action='send_dm' AND source_rule_id IS NULL
        ORDER BY id DESC LIMIT 10""",(ident,a["platform"],c["conv_id"]))
    return [{**r,"status":r["status"] if r["status"] in REPLY_STATES else "unknown"}
            for r in rows]

def reply_payload(source,ident,conv_id,content):
    a,c=conversation(source,ident,conv_id,experimental=True)
    return _reply_payload(a,c,ident,content)


def _reply_payload(a,c,ident,content):
    if a["platform"]=="shipinhao" and not c["peer_uid"]:
        raise ValueError("视频号会话接收方未确认，请重新同步")
    if a["status"]!="active":
        raise ValueError("账号未登录")
    if not isinstance(content,str) or not 1<=len(content.strip())<=500:
        raise ValueError("回复内容必须为1至500字")
    return {"account_id":ident,"action":"send_dm","target_uid":c["peer_uid"] or "",
            "target_sec_uid":c["peer_sec_uid"] or "","target_nick":c["peer_nickname"] or "",
            "conv_id":c["conv_id"],"content":content.strip(),"run_now":True}

def sync(wb,ident):
    a=account(wb.source,ident)
    if a["status"]!="active":
        raise ValueError("账号未登录")
    wb.upstream_status.require()
    result=catalog.call(wb.upstream_port,f"/api/accounts/{ident}/dm/sync",timeout=120)
    return dm_sync_result(200,json.dumps(result).encode())

def history(wb,ident,conv_id):
    a,c=conversation(wb.source,ident,conv_id)
    if a["status"]!="active":
        raise ValueError("账号未登录")
    wb.upstream_status.require()
    result=catalog.call(wb.upstream_port,f"/api/accounts/{ident}/dm/conversations/{quote(conv_id,safe='')}/fetch-history",timeout=120)
    if not isinstance(result,dict) or result.get("ok") is not True:
        raise ValueError("历史消息同步未确认")
    return {"skipped":result.get("skipped") is True,"fetched":result.get("fetched",0)}

def reply(wb,ident,conv_id,text,key):
    a,c=conversation(wb.source,ident,conv_id,experimental=True)
    payload=_reply_payload(a,c,ident,text)
    if a["platform"]=="douyin" and getattr(wb,"douyin_reply_ready",False) is not True:
        raise ValueError("抖音会话适配未就绪，已停止发送，请检查更新并重启")
    if not (payload["target_uid"] or payload["target_sec_uid"]):
        raise ValueError("会话缺少接收方信息，请重新同步")
    if not isinstance(key,str) or not re.fullmatch(r"[a-f0-9]{32}",key):
        raise ValueError("无效发送编号")
    wb.upstream_status.require()
    logger=getattr(wb,"logger",None) or logging.getLogger("mediahub.workbench")
    context={"platform":a["platform"],"account_id":ident}
    started=time.perf_counter()
    task_detail(logger,"dm_send","dispatch",**context)
    try:
        result=catalog.call(wb.upstream_port,"/api/account-actions",payload,timeout=120,idempotency_key=key)
        if not isinstance(result,dict) or result.get("ok") is not True or type(result.get("id")) is not int or result["id"]<=0:
            raise ValueError("发送结果未确认")
    except Exception as exc:
        detail=record(logger,exc,"CreatorHub","手动私信发送",platform=a["platform"],account=str(ident))
        task_detail(logger,"dm_send","failed",**context,state="uncertain",
                    incident=detail.get("incident"),elapsed_ms=round((time.perf_counter()-started)*1000))
        raise
    state=result.get("status")
    state=state if state in REPLY_STATES else "unknown"
    sent=state=="done"
    task_detail(logger,"dm_send","finished",**context,task_id=result["id"],
                state=state,sent=int(sent),elapsed_ms=round((time.perf_counter()-started)*1000),
                source=result.get("method"))
    return {"id":result["id"],"status":state,"sent":sent}
