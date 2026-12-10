"""Read-only local inbox queries, independent of the upstream UI asset."""
from urllib.parse import quote
from . import catalog
from .native_gateway import dm_sync_result
import json
import re

SUPPORTED=("douyin","xhs")
EXPERIMENTAL=("kuaishou",)
READABLE=SUPPORTED+EXPERIMENTAL

def account_directory(source,accounts):
    import sqlite3
    try:
        counts=catalog.rows(source,"""SELECT platform,account_id,
            SUM(CASE WHEN unread_count>0 THEN unread_count ELSE 0 END) AS unread,
            COUNT(CASE WHEN unread_count>0 THEN 1 END) AS unread_conversations
            FROM dmconversation WHERE platform IN ('douyin','xhs')
            GROUP BY platform,account_id""")
        known=True
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        counts=[]
        known=False
    lookup={(r["platform"],r["account_id"]):r for r in counts}
    result=[]
    for a in accounts:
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

def conversations(source, ident):
    a=account(source,ident)
    return catalog.rows(source, """SELECT conv_id,peer_nickname,last_text,last_time,unread_count
        FROM dmconversation WHERE account_id=? AND platform=?
        ORDER BY last_time DESC,id DESC LIMIT 200""",(ident,a["platform"]))

def aggregate_conversations(source,ident=None,unread=False,search=""):
    """Experimental summaries only appear in an explicitly selected account."""
    selected=account(source,ident,experimental=True) if ident is not None else None
    experiment=bool(selected and selected["platform"] in EXPERIMENTAL)
    if type(unread) is not bool or not isinstance(search,str) or len(search)>100:
        raise ValueError("无效会话筛选")
    search=search.strip()
    return catalog.rows(source,"""SELECT c.account_id,c.platform,c.conv_id,c.peer_nickname,
        c.last_text,c.last_time,c.unread_count,
        COALESCE(NULLIF(a.alias,''),NULLIF(a.nickname,''),'未命名账号') AS account_name
        FROM dmconversation c JOIN douyinaccount a ON a.id=c.account_id AND a.platform=c.platform
        WHERE (c.platform IN ('douyin','xhs') OR (?=1 AND c.platform='kuaishou'))
        AND (? IS NULL OR c.account_id=?)
        AND (?=0 OR c.unread_count>0)
        AND (?='' OR instr(lower(COALESCE(c.peer_nickname,'')),lower(?))>0
        OR instr(lower(COALESCE(c.last_text,'')),lower(?))>0
        OR instr(lower(COALESCE(a.alias,'')),lower(?))>0
        OR instr(lower(COALESCE(a.nickname,'')),lower(?))>0)
        ORDER BY c.last_time DESC,c.id DESC LIMIT 200""",
        (int(experiment),ident,ident,int(unread),search,search,search,search,search))

def mark_read(wb,ident,conv_id):
    a,c=conversation(wb.source,ident,conv_id)
    wb.upstream_status.require()
    result=catalog.call(wb.upstream_port,
        f"/api/accounts/{ident}/dm/conversations/{quote(c['conv_id'],safe='')}/mark-read",timeout=25)
    if not isinstance(result,dict) or result.get("ok") is not True:
        raise ValueError("本地已读状态未确认")
    return {"ok":True,"scope":"local"}

def conversation(source,ident,conv_id,*,experimental=False):
    a=account(source,ident,experimental=experimental)
    if not isinstance(conv_id,str) or not conv_id or len(conv_id)>1024 or any(ord(c)<32 for c in conv_id):
        raise ValueError("无效会话")
    rows=catalog.rows(source,"""SELECT conv_id,peer_nickname,peer_uid,peer_sec_uid
        FROM dmconversation WHERE account_id=? AND platform=? AND conv_id=? LIMIT 1""",
        (ident,a["platform"],conv_id))
    if not rows:
        raise ValueError("会话不存在，请先同步")
    return a,rows[0]

def messages(source,ident,conv_id,limit=30):
    a,c=conversation(source,ident,conv_id,experimental=True)
    if type(limit) is not int or not 10<=limit<=100:
        raise ValueError("消息数量必须为10至100")
    if a["platform"] in EXPERIMENTAL:
        # Generic upstream parsing does not establish direction or message ID.
        # Expose only the conversation preview, never pretend it is history.
        rows=catalog.rows(source,"SELECT last_text,last_time FROM dmconversation WHERE account_id=? AND platform=? AND conv_id=? LIMIT 1",(ident,a["platform"],c["conv_id"]))
        return {"messages":[],"has_more":False,"limit":limit,"experimental":True,"preview":rows[0] if rows else None}
    # Real message IDs supersede exact matching last-message placeholders.
    rows=catalog.rows(source, """SELECT id,direction,text,msg_type,create_time,
        CASE WHEN msg_id LIKE 'last:%' THEN 1 ELSE 0 END AS summary_only
        FROM dmmessage AS m WHERE account_id=? AND platform=? AND conv_id=?
        AND (msg_id NOT LIKE 'last:%' OR NOT EXISTS (
            SELECT 1 FROM dmmessage AS real WHERE real.account_id=m.account_id
            AND real.platform=m.platform AND real.conv_id=m.conv_id
            AND real.msg_id NOT LIKE 'last:%' AND real.create_time=m.create_time
            AND real.direction=m.direction AND real.text=m.text))
        ORDER BY create_time DESC,id DESC LIMIT ?""",(ident,a["platform"],c["conv_id"],limit+1))
    window=list(reversed(rows[:limit]))
    return {"messages":window,"has_more":len(rows)>limit,"limit":limit,
            "real_count":sum(not r["summary_only"] for r in window),
            "summary_count":sum(bool(r["summary_only"]) for r in window)}

REPLY_STATES=("draft","pending","doing","done","failed","uncertain","canceled")

def reply_status(source,ident,conv_id):
    a,c=conversation(source,ident,conv_id)
    rows=catalog.rows(source,"""SELECT id,status,created_at,done_at,next_allowed_at
        FROM accountactiontask WHERE account_id=? AND platform=? AND conv_id=?
        AND action='send_dm' AND source_rule_id IS NULL
        ORDER BY id DESC LIMIT 10""",(ident,a["platform"],c["conv_id"]))
    return [{**r,"status":r["status"] if r["status"] in REPLY_STATES else "unknown"}
            for r in rows]

def reply_payload(source,ident,conv_id,content):
    a,c=conversation(source,ident,conv_id)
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
    payload=reply_payload(wb.source,ident,conv_id,text)
    if not (payload["target_uid"] or payload["target_sec_uid"]):
        raise ValueError("会话缺少接收方信息，请重新同步")
    if not isinstance(key,str) or not re.fullmatch(r"[a-f0-9]{32}",key):
        raise ValueError("无效发送编号")
    wb.upstream_status.require()
    result=catalog.call(wb.upstream_port,"/api/account-actions",payload,timeout=120,idempotency_key=key)
    if not isinstance(result,dict) or result.get("ok") is not True or type(result.get("id")) is not int:
        raise ValueError("发送结果未确认")
    state=result.get("status")
    return {"id":result["id"],"status":state if state in REPLY_STATES else "unknown",
            "sent":state=="done" and result.get("ran") is True}
