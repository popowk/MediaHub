"""Passive, opt-in discovery of native account notification responses.

No navigation, extra HTTP requests or platform read-marking calls.
Verified native events and bounded Douyin visible-panel snapshots remain
separate. Unclassified display text is read-only and expires with its snapshot.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError
from email.utils import parsedate_to_datetime
import weakref

from .source_patch import source_file, replace_source, transform_staged
from . import douyin_panel, webhook_gate
from .diagnostics import task_detail

PATH="app/browser/manager.py"
SHA="0722baf9feedf97b49d1235f2e516ec003123563"
EDITS=((
    '            if key in self._adspower_sessions:\n                self._adspower_sessions[key].last_used = self._last_used[key]\n            return ctx',
    '            if key in self._adspower_sessions:\n                self._adspower_sessions[key].last_used = self._last_used[key]\n            from mediahub.interaction_probe import attach\n            attach(ctx, identity)\n            return ctx',
),)
RESIDENT_EDITS=(
    ('            if old_key not in self._contexts:\n                return False\n            if new_key in self._contexts:',
     '            if old_key not in self._contexts:\n                return False\n            from mediahub.interaction_probe import detach\n            detach(self._contexts[old_key])\n            if new_key in self._contexts:'),
    ('        if minimized:\n            pages = list(getattr(ctx, "pages", ()) or ())\n            if pages:\n                await self._set_chromium_window_state(ctx, pages[0], "minimized")',
     '        from mediahub.interaction_probe import attach\n        attach(ctx, identity)\n        if minimized:\n            pages = list(getattr(ctx, "pages", ()) or ())\n            if pages:\n                await self._set_chromium_window_state(ctx, pages[0], "minimized")'),
)
ENDPOINTS={
    "douyin":{"/aweme/v1/web/notice/":"notifications","/aweme/v1/web/notice/count/":"unread_count"},
    "xhs":{"/api/sns/web/v1/you/mentions":"mentions","/api/sns/web/v1/you/likes":"likes",
           "/api/sns/web/v1/you/connections":"connections"},
}
HOSTS={"douyin":{"www.douyin.com"},"xhs":{"edith.xiaohongshu.com","www.xiaohongshu.com"}}
PAGE_HOSTS={"douyin":"www.douyin.com","xhs":"www.xiaohongshu.com"}
MAX_BYTES=512*1024
MAX_PENDING=4
OBSERVATION_LOG_INTERVAL=300
LIST_SCHEMAS=("notice_list_v2","notice_list","notices","message_list","messageList")
_contexts=weakref.WeakKeyDictionary()
XHS_AUTOMATED_PAGES=weakref.WeakSet()

def classify(platform,url):
    try:
        u=urlsplit(url)
        if u.scheme!="https" or u.netloc not in HOSTS.get(platform,set()):
            return None
        return ENDPOINTS.get(platform,{}).get(u.path)
    except (ValueError,TypeError):
        return None

def describe(data):
    # Count only explicitly recognized array shapes. Never confuse a missing
    # list with an empty list, and never store arbitrary keys or field values.
    if not isinstance(data,dict):
        return "invalid",None
    status=data.get("status_code")
    if type(status) is int and status!=0 or data.get("success") is False:
        return "rejected",None
    if type(data.get("code")) is int and data["code"]!=0:
        return "rejected",None
    # A wrapper count is not proof of a count-only response. Check both
    # envelope levels for a list before falling back to count diagnostics.
    objects=[obj for obj in (data,data.get("data")) if isinstance(obj,dict)]
    for obj in objects:
        for key in LIST_SCHEMAS:
            if isinstance(obj.get(key),list):
                return key,min(len(obj[key]),100000)
    for obj in objects:
        if any(type(obj.get(k)) is int for k in ("unread_count","unreadCount","count")) or isinstance(obj.get("interactive_group"),list):
            return "count_shape",None
    return "unknown",None

# Allowlisted candidate field names only. No arbitrary keys, identifiers,
# strings, numeric values, URLs or response bodies survive this inspection.
DOUYIN_SHAPE_FIELDS=("nid","nid_str","notice_id","notice_id_str","type","notice_type",
    "create_time","createTime","comment_notice","commentNotice","digg_notice",
    "diggNotice","follow_notice","followNotice","mention_notice","mentionNotice",
    "comment","reply_comment","replyComment","level1_comment","level1Comment",
    "parent_id","parentId","from_user","fromUser","user","users","aweme","item","item_id",
    "aweme_id","comment_id","cid","text","content","nickname","uid",
    "digg","follow","mention","collect","collect_notice","collectNotice","like","favorite",
    "user_list","userList","digg_user","follow_user","from_users","notice","notice_body")
DOUYIN_COUNT_FIELDS=("unread_count","unreadCount","count","interactive_group")
DOUYIN_SHAPE_TYPES=("object","array","string","integer","boolean","null","other")


def douyin_description(payload):
    """An empty compatibility array must not hide another populated list.

    This chooses only between the already allowlisted lists on the two
    recognized levels. It never maps a group or a numeric type to an event.
    """
    schema,count=describe(payload)
    if schema in LIST_SCHEMAS:
        for obj in (payload,payload.get("data")):
            if isinstance(obj,dict):
                for key in LIST_SCHEMAS:
                    rows=obj.get(key)
                    if isinstance(rows,list) and rows:
                        return key,min(len(rows),100000),rows
    return schema,count,[]


def _header_evidence(row):
    """Fixed field-presence labels only, no unknown names, type codes or values."""
    metadata={"nid","nid_str","notice_id","notice_id_str","type","create_time","createTime",
              "aweme_id","aweme_id_str","item_id","item_id_str"}
    fields=set(row)-metadata
    known=fields.intersection({"comment","comment_notice","comment_id","cid","digg","aweme",
                               "notice","content","text","title","system_notice","notice_body",
                               "message","is_deleted","deleted","comment_deleted","is_comment_deleted"})
    if fields-known:
        known.add("extra")
    return ",".join(sorted(known)) or "header"


def _notice_display(row):
    """Public display fields only. Never read quoted comments, URLs, JSON or actor metadata."""
    fields=("text","content","notice_text","notice_content","notice_title","title","description","subtitle")
    values=[]
    for key in ("notice_body","notice","notice_info","system_notice","general_notice","activity_notice",
                "biz_notice","notice_message","notification","message","template_notice","aweme_notice",
                "creator_notice","data_notice","notice_template","notice_v2","aggregate_notice"):
        obj=row.get(key)
        if isinstance(obj,dict):
            values.extend(obj.get(k) for k in fields)
        else:
            values.append(obj)
    values.extend(row.get(k) for k in fields)
    for value in values:
        if not isinstance(value,str) or len(value)>2000:
            continue
        value=" ".join(value.split())
        if (value and value.isprintable() and not value.startswith(("{","[","<"))
                and not any(x in value.lower() for x in ("://","www.","token=","cookie=","javascript:","data:"))):
            return value
    return ""


class DouyinNotices(list):
    """Only verified events are iterable or eligible for notification delivery."""
    def __init__(self,events,previews,deleted,details):
        self.deleted=tuple(sorted(deleted))
        self.removed=deleted
        self.details=details
        super().__init__(events.values())
        self.previews=[(key,*row) for key,row in previews.items() if key not in events][:20]


def douyin_events(rows,now=None):
    """Read explicit, single-actor notices only. No count or type inference."""
    now=int(time.time()) if now is None else now
    kinds=(("comment","mentions","评论"),("digg","likes","点赞"),
           ("follow","connections","关注"),("mention","mentions","提到了你"),
           ("collect","likes","收藏"))

    def identifier(obj,*fields):
        values={str(obj[k]) for k in fields if type(obj.get(k)) in (str,int)}
        if len(values)!=1:
            return ""
        value=values.pop()
        return value if 0<len(value)<=80 and value.isascii() and value.isdecimal() and value.strip("0") else ""

    def clean(value,limit):
        if not isinstance(value,str) or any(
                not c.isprintable() and c not in "\r\n\t" for c in value):
            return ""
        return " ".join(value.split())[:limit]

    events={}
    previews={}
    deleted={}
    details={}
    comment_flags=("comment_deleted","is_comment_deleted","isCommentDeleted")
    cid_keys=("cid","cid_str","comment_id","comment_id_str","commentId")
    for row in rows[:500]:
        if not isinstance(row,dict):
            continue
        key=identifier(row,"nid","nid_str","notice_id","notice_id_str")
        stamp=row.get("create_time",row.get("createTime"))
        if isinstance(stamp,str) and len(stamp) in (10,13) and stamp.isascii() and stamp.isdecimal():
            stamp=int(stamp)
        if not key or type(stamp) is not int:
            continue
        if stamp>=10**12:
            stamp//=1000
        if not now-30*86400<=stamp<=now+300:
            continue
        # V2 uses comment.comment for the new message. Siblings such as
        # reply_comment and level1_comment are context, not the sender.
        matches=[(row[k],category,title,kind) for kind,category,title in kinds
                 for k in (kind+"_notice",kind+"Notice",kind)
                 if isinstance(row.get(k),dict) and row[k]]
        if not matches and any(row.get(k) is True or row.get(k)==1 for k in comment_flags):
            matches=[({},"mentions","评论","comment")]
        if not matches and type(row.get("type")) is int and "aweme_id" in row:
            # A real notice header identifies a time, not a like or a follow.
            # Never retain raw JSON, type values, or speculative sender data.
            work=identifier(row,"aweme_id","aweme_id_str","item_id","item_id_str","awemeId","itemId")
            previews.setdefault(key,(stamp,work))
            if previews[key]==(stamp,work):
                display=_notice_display(row) if work else ""
                if display or key not in details:
                    details[key]=(display,_header_evidence(row))
        if len(matches)!=1:
            continue
        notice,category,title,kind=matches[0]
        comment=notice.get("comment") if kind=="comment" else {}
        if comment is None and any(k in obj for obj in (row,notice) for k in comment_flags):
            comment={}
        if not isinstance(comment,dict):
            continue
        aweme=notice.get("aweme") or notice.get("item")
        # Bind only a consistent work identity to a comment. Never borrow
        # the ID of a quoted comment or fall back to an unrelated work.
        work_keys=("aweme_id","item_id","aweme_id_str","item_id_str","awemeId","itemId")
        work_ids={identifier(obj,*work_keys) for obj in (row,notice,aweme,comment)
                  if isinstance(obj,dict) and any(key in obj for key in work_keys)}
        if len(work_ids)>1:
            continue
        work=next(iter(work_ids)) if len(work_ids)==1 else ""
        caption=clean(aweme.get("desc"),160) if work and isinstance(aweme,dict) else ""
        cid=identifier(comment,*cid_keys) if work else ""
        # The envelope cannot supply a missing comment ID. Disagreement
        # with the actual message must not acquire a delivery claim.
        if cid and any(str(obj[k])!=cid for obj in (row,notice) for k in cid_keys if k in obj):
            cid=""
        flags=[comment[k] for k in ("is_deleted","isDeleted","deleted") if k in comment]
        if kind=="comment":
            flags.extend(obj[k] for obj in (row,notice) for k in comment_flags if k in obj)
        if flags and any(type(v) not in (bool,int) or v!=0 for v in flags):
            # A generic notification deletion, missing item or literal text is
            # never evidence that a particular comment has been removed.
            ids={identifier(obj,*cid_keys) for obj in (row,notice,comment) if any(k in obj for k in cid_keys)}
            if (work and len(ids)==1 and "" not in ids
                    and all(str(obj[k]) in ids for obj in (row,notice,comment) for k in cid_keys if k in obj)
                    and all(type(v) in (bool,int) and v==1 for v in flags)
                    and all(str(obj[k])==work for obj in (row,notice,aweme,comment) if isinstance(obj,dict)
                            for k in (*work_keys,"awemeId","itemId") if k in obj)):
                original=clean(comment.get("text"),2000) if identifier(comment,*cid_keys) else ""
                if original in ("已删除","评论已删除","该评论已删除","该评论已被删除","[已删除]"):
                    original=""
                user=comment.get("user")
                author=clean(user.get("nickname"),100) if isinstance(user,dict) and original else ""
                pair=(work,ids.pop())
                if pair not in deleted or original and not deleted[pair][2]:
                    deleted[pair]=(key,stamp,original,author,caption)
            continue
        body=clean(comment.get("text"),2000)
        if kind=="comment" and not body:
            continue
        actors=set()
        user_ids=set()
        for user in (notice.get("from_user"),notice.get("fromUser"),notice.get("user"),notice.get("users"),
                     notice.get("user_list"),notice.get("userList"),comment.get("user")):
            if user is None:
                continue
            if isinstance(user,list) and len(user)==1:
                user=user[0]
            if not isinstance(user,dict):
                actors.clear()
                break
            actors.add(clean(user.get("nickname"),100))
            if user.get("uid") is not None:
                user_ids.add(str(user["uid"]))
        if len(actors)!=1 or "" in actors or len(user_ids)>1:
            continue
        actor=actors.pop()
        events.setdefault(key,(key,category,stamp,actor,title,body,work,caption,cid))
    return DouyinNotices(events,previews,deleted,details)


def douyin_previews(db,source,names,account):
    """Group the latest page by account and work, outside all actionable totals."""
    from . import catalog
    groups=[dict(r) for r in db.execute("""
        SELECT p.account_id,p.work_id,MAX(p.event_time) AS latest,COUNT(*) AS notices,p.display_text
        FROM interaction_douyin_preview p JOIN active_interaction_accounts a
          ON a.platform='douyin' AND p.account_id=a.account_id
        WHERE p.observed>=? AND (?='' OR CAST(p.account_id AS TEXT)=?)
          AND NOT EXISTS (SELECT 1 FROM interaction_event e WHERE e.platform='douyin'
              AND e.account_id=p.account_id AND e.event_id=p.event_id)
          AND NOT EXISTS (SELECT 1 FROM interaction_douyin_removed r
              WHERE r.account_id=p.account_id AND r.event_id=p.event_id AND r.work_id=p.work_id)
        GROUP BY p.account_id,p.work_id,CASE WHEN p.display_text<>'' THEN p.event_id ELSE '' END
        ORDER BY latest DESC LIMIT 100""",
        (int(time.time())-douyin_panel.MAX_AGE,account,account))]
    ids=sorted({g["work_id"] for g in groups if g["work_id"]})
    titles={}
    if ids and source:
        try:
            marks=",".join("?" for _ in ids)
            works=catalog.rows(source,f"""SELECT account_id,item_id,substr(desc,1,120) AS title
                FROM accountwork WHERE platform='douyin' AND item_id IN ({marks})""",ids)
            titles={(r["account_id"],str(r["item_id"])):r["title"] for r in works}
        except (sqlite3.Error,OSError):
            pass  # Optional titles must never block the inbox.
    for group in groups:
        account_id=group["account_id"]
        group["account_name"]=names[("douyin",account_id)]
        group["work_title"]=titles.get((account_id,group["work_id"])) or ""
    return groups


def douyin_shape(payload):
    if not isinstance(payload,dict):
        return {}
    schema,_,rows=douyin_description(payload)
    if schema=="count_shape":
        # Preserve only the layout of an unread response. Group counts are
        # not additive; a group/type number is never a notification ID.
        shape={}
        for obj in (payload,payload.get("data")):
            if not isinstance(obj,dict):
                continue
            for key in DOUYIN_COUNT_FIELDS:
                if type(obj.get(key)) is int:
                    shape[key]=["integer"]
            groups=obj.get("interactive_group")
            if isinstance(groups,list):
                shape["interactive_group"]=["array"]
                for group in groups[:10]:
                    if isinstance(group,dict):
                        for key in ("unread_count","unreadCount","count","type"):
                            if type(group.get(key)) is int:
                                shape["interactive_group[]."+key]=["integer"]
        return shape
    if schema not in LIST_SCHEMAS:
        return {}
    shape={}
    def remember(key,kind):
        if key in shape or len(shape)<96:
            shape.setdefault(key,set()).add(kind)
    def walk(obj,depth,prefix=""):
        if depth>3 or not isinstance(obj,dict):
            return
        for field in DOUYIN_SHAPE_FIELDS:
            if field not in obj:
                continue
            value=obj[field]
            kind=("object" if isinstance(value,dict) else "array" if isinstance(value,list)
                  else "string" if isinstance(value,str) else "boolean" if type(value) is bool
                  else "integer" if type(value) is int else "null" if value is None else "other")
            path=prefix+field
            remember(field,kind)
            if prefix:
                remember(path,kind)
            if isinstance(value,dict):
                walk(value,depth+1,path+".")
            elif isinstance(value,list) and depth<3:
                for child in value[:2]:
                    if isinstance(child,dict):
                        walk(child,depth+1,path+"[].")
    for row in rows[:10]:
        walk(row,0)
    return clean_douyin_shape({key:sorted(types) for key,types in sorted(shape.items())})


def clean_douyin_shape(shape):
    if not isinstance(shape,dict):
        return {}
    result={}
    allowed=DOUYIN_SHAPE_FIELDS+DOUYIN_COUNT_FIELDS
    for key,value in shape.items():
        if len(result)>=96:
            break
        if not isinstance(key,str) or len(key)>100:
            continue
        parts=key.split(".")
        if not 1<=len(parts)<=4 or parts[-1] not in allowed:
            continue
        if any(part.removesuffix("[]") not in allowed for part in parts[:-1]):
            continue
        if not isinstance(value,list) or not 0<len(value)<=len(DOUYIN_SHAPE_TYPES):
            continue
        if not all(isinstance(x,str) and x in DOUYIN_SHAPE_TYPES for x in value):
            continue
        candidate={**result,key:sorted(set(value))}
        if len(json.dumps(candidate,separators=(",",":")))<=8192:
            result=candidate
    return result


def douyin_unread(payload):
    """Only render an explicitly named unread total; groups are not totals."""
    schema,_=describe(payload)
    if schema!="count_shape":
        return {}
    values=[]
    for obj in (payload,payload.get("data")):
        if isinstance(obj,dict):
            for key in ("unread_count","unreadCount"):
                if key not in obj:
                    continue
                count=obj[key]
                if type(count) is not int or not 0<=count<=1000000:
                    return {}
                values.append(count)
    return {"unreadCount":values[0]} if values and len(set(values))==1 else {}


def interaction_source_state(platform, enabled, observations, unread):
    """Turn scoped metadata into source status without pretending to fetch."""
    if not enabled:
        return "off"
    feed=[o for o in observations if o["category"] in (("notifications",) if platform=="douyin" else ("mentions","likes","connections"))]
    lists=[o for o in feed if o["http_status"]==200 and o["schema_kind"] in LIST_SCHEMAS and o["rows_count"] is not None]
    if lists:
        if not any(o["rows_count"] for o in lists):
            return "list_empty"
        return "douyin_preview" if platform=="douyin" else "list_seen"
    if feed:
        return "list_unverified"
    if platform=="douyin" and observations and not any(o["category"]=="unread_count" and
            o["http_status"]==200 and o["schema_kind"]=="count_shape" for o in observations):
        return "douyin_unverified"
    if unread or any(o["category"]=="unread_count" and o["http_status"]==200 for o in observations):
        return "count_only"
    return "not_observed"


def xhs_resident_source_state(state, resident_states):
    """Explain resident-page evidence without assigning HTTP status to it."""
    if state not in ("not_observed","count_only","list_unverified"):
        return state
    choices=set(resident_states)
    if "notification_rows_seen" in choices:
        return "resident_rows_seen"
    if "notification_list_unverified" in choices:
        return "resident_list_unverified"
    if choices=={"notification_list_empty"}:
        return "resident_list_empty"
    if "notification_state_unavailable" in choices:
        return "resident_state_unavailable"
    if choices & {"count_page_only","no_notification_page"}:
        return "resident_page_missing"
    return state


class NotificationRows(list):
    """Keep deletion evidence separate from displayable or deliverable rows."""
    def __init__(self,rows,deleted):
        super().__init__(rows)
        self.deleted=tuple(deleted)


def xhs_events(category,payload,now=None):
    """Recognize the documented XHS notification state shape, with explicit
    snake-case API aliases. Do not guess identities, dates or notice types."""
    now=int(time.time()) if now is None else now
    if category not in ("mentions","likes","connections") or not isinstance(payload,dict):
        return []
    if payload.get("success") is False or payload.get("code",0)!=0:
        return []
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return []
    rows=data.get("messageList",data.get("message_list"))
    if not isinstance(rows,list):
        return []
    def string(value,limit):
        return value.strip()[:limit] if isinstance(value,str) else ""
    def ident(value):
        return value if isinstance(value,str) and 0<len(value)<=160 and value.isprintable() and value.strip()==value else ""
    def obj(row,*keys):
        for key in keys:
            if isinstance(row.get(key),dict):
                return row[key]
        return {}
    events={}
    deleted=set()
    for row in rows[:500]:
        if not isinstance(row,dict):
            continue
        key=ident(row.get("id"))
        stamp=row.get("time")
        if type(stamp) is not int:
            continue
        if stamp>=10**12:
            stamp//=1000
        if not key or not now-30*86400<=stamp<=now+300:
            continue
        user=obj(row,"userInfo","user_info","user")
        comment=obj(row,"commentInfo","comment_info")
        item=obj(row,"itemInfo","item_info")
        flag=obj(comment,"illegalInfo","illegal_info")
        if category=="mentions" and flag.get("illegalStatus",flag.get("illegal_status")) in ("DELETED","COMMENT_DELETED"):
            if item.get("type")=="note_info" and ident(item.get("id")) and ident(comment.get("id")):
                deleted.add((item["id"],comment["id"]))
            continue
        # Deleted or non-normal content is not surfaced.
        if any(obj(x,"illegalInfo","illegal_info").get("illegalStatus",
                obj(x,"illegalInfo","illegal_info").get("illegal_status","")) not in ("","NORMAL")
               for x in (comment,item)):
            continue
        title=string(row.get("title"),300)
        actor=string(user.get("nickname"),160)
        body=string(comment.get("content"),2000)
        if not title and not body:
            continue
        note_id=ident(item.get("id")) if item.get("type")=="note_info" else ""
        comment_id=ident(comment.get("id")) if category=="mentions" and body and note_id else ""
        events.setdefault(key,(key,category,stamp,actor,title,body,note_id,string(item.get("content"),300),comment_id))
    return NotificationRows(events.values(),deleted)

def http_observation_kind(platform,status,schema,count):
    if status!=200:
        return "http_failure"
    if schema=="count_shape":
        return "count_only"
    if schema in LIST_SCHEMAS and count is not None:
        if not count:
            return "empty_list"
        # Douyin row shapes are diagnostic only; never imply a parsed message.
        return "list_preview" if platform=="douyin" else "list_rows"
    return "unverified"


def observation_due(cache,key,stamp,signature):
    """Log meaningful changes and occasional confirmed, unchanged observations."""
    previous=cache.get(key)
    if previous:
        last_stamp,last_signature=previous
        if stamp<last_stamp or (signature==last_signature and stamp-last_stamp<OBSERVATION_LOG_INTERVAL):
            return False
    cache[key]=(stamp,signature)
    return True


def recent_douyin_comments(source,path,account,state,accounts,*,timeline=False):
    """Read a bounded view of verified own-work comments, never native events.

    This is a local projection only: do not mirror comment bodies into the
    notification DB, change handling state or enqueue an additional webhook.
    """
    from .comment_inbox import WORK_SQL
    if not source:
        return None
    try:
        now=int(time.time())
        with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            db.row_factory=sqlite3.Row
            db.execute("ATTACH DATABASE ? AS mh",(Path(path).resolve().as_uri()+"?mode=ro",))
            setting=db.execute("SELECT enabled FROM mh.comment_inbox_config WHERE id=1").fetchone()
            # The preview should never stall the native inbox on a large catalog.
            deadline=time.monotonic()+.25
            db.set_progress_handler(lambda:time.monotonic()>deadline,10000)
            rows=db.execute("""WITH recent AS (
                SELECT w.work_id,w.account_id,w.item_id,c.comment_id,c.create_time AS stamp,c.id AS source_id,
                  substr(CAST(c.text AS TEXT),1,240) AS body,substr(CAST(c.user_nickname AS TEXT),1,80) AS actor,
                  substr(CAST(w.title AS TEXT),1,120) AS title,
                  CASE WHEN h.comment_id IS NOT NULL THEN 'handled'
                       WHEN c.create_time>=(SELECT started FROM mh.comment_inbox_baseline WHERE id=1)
                       THEN 'pending' ELSE 'history' END AS status,
                  ROW_NUMBER() OVER (PARTITION BY w.account_id,w.item_id,c.comment_id
                                     ORDER BY c.create_time DESC,c.id DESC) AS rn
                FROM ("""+WORK_SQL+""" AND a.status='active') w JOIN commentrecord c
                  ON c.watch_id=0 AND c.platform=w.platform AND c.aweme_id=w.item_id
                LEFT JOIN mh.comment_inbox_handled h ON h.platform=w.platform AND h.account_id=w.account_id
                  AND h.item_id=w.item_id AND h.comment_id=c.comment_id
                WHERE (?='' OR CAST(w.account_id AS TEXT)=?) AND trim(w.item_id)<>''
                  AND trim(c.comment_id)<>'' AND typeof(c.create_time)='integer'
                  AND c.create_time BETWEEN ? AND ?)
                SELECT work_id,account_id,item_id,comment_id,stamp,body,actor,title,status FROM recent
                WHERE rn=1 AND (?='' OR status=?) ORDER BY stamp DESC,source_id DESC"""+("" if timeline else " LIMIT 5"),
                ("douyin","douyin",account,account,now-30*86400,now,state,state))
            return {"enabled":bool(setting and setting[0]),"rows":[
                {**dict(r),"account_name":accounts[r["account_id"]]} for r in rows if r["account_id"] in accounts]}
    except (sqlite3.Error,OSError,ValueError):
        # Missing legacy tables, lock contention or a cancelled scan are not
        # evidence of an empty response. Native diagnostics stay available.
        return {"available":False}


def comment_removed(db,key):
    return bool(key[-1] and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_deleted'").fetchone()
        and db.execute("""SELECT 1 FROM comment_deleted
            WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?""",key).fetchone())


def _project_work_rows(db,source,platform,account):
    """Read the same verified identities and baseline as the local comment inbox."""
    from .comment_inbox import WORK_SQL
    if not source:
        return False
    try:
        db.execute("ATTACH DATABASE ? AS src",(Path(source).resolve().as_uri()+"?mode=ro",))
        deadline=time.monotonic()+1
        db.set_progress_handler(lambda:time.monotonic()>deadline,10000)
        inserted="NULL"
        if any(c[1]=="created_at" for c in db.execute("PRAGMA src.table_info(commentrecord)")):
            inserted="CAST(strftime('%s',c.created_at) AS INTEGER)"
        db.execute("""INSERT OR IGNORE INTO work_rows
            SELECT w.platform,w.account_id,w.item_id,c.comment_id,w.work_id,c.text,c.user_nickname,w.title,
                coalesce(c.create_time,0),c.reply_to,h.handled_at,
                CASE WHEN h.handled_at IS NOT NULL THEN 'handled'
                    WHEN c.create_time>0 AND c.create_time>=(SELECT started FROM main.comment_inbox_baseline WHERE id=1)
                    THEN 'pending' ELSE 'history' END,"""+inserted+"""
            FROM ("""+WORK_SQL+""" AND a.status='active') w JOIN src.commentrecord c
                ON c.platform=w.platform AND c.aweme_id=w.item_id AND c.watch_id=0
            JOIN active_interaction_accounts a ON a.platform=w.platform AND a.account_id=w.account_id
            LEFT JOIN main.comment_inbox_handled h ON h.platform=w.platform AND h.account_id=w.account_id
                AND h.item_id=w.item_id AND h.comment_id=c.comment_id
            WHERE (?='' OR CAST(w.account_id AS TEXT)=?) AND trim(w.item_id)<>'' AND trim(c.comment_id)<>''
                AND ((typeof(c.create_time)='integer' AND c.create_time>0 AND c.create_time<=?)
                    OR (w.platform='shipinhao' AND coalesce(c.create_time,0)=0 AND trim(c.text)<>''))
            ORDER BY c.create_time DESC,c.id DESC""",(platform,platform,account,account,int(time.time())))
        return True
    except (sqlite3.Error,OSError,ValueError):
        return False
    finally:
        db.set_progress_handler(None,0)


class InteractionProbe:
    def __init__(self,path):
        self.path=Path(path)
        self.seen={}
        self.resident_seen={}
        self.douyin_failed_seen={}
        self.panel_seen={}
        self.diagnostics_started_at=int(time.time())
        self.next_tick=0.0
        self.next_maintenance=0.0
        self.event_signature=None
        self.route_offset=0
        with closing(sqlite3.connect(self.path,timeout=5)) as db,db:
            webhook_gate.initialize(db)
            douyin_panel.init(db)
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_douyin_preview(
                account_id INTEGER NOT NULL,event_id TEXT NOT NULL,event_time INTEGER NOT NULL,
                work_id TEXT NOT NULL,observed INTEGER NOT NULL,PRIMARY KEY(account_id,event_id))""")
            if "display_text" not in {r[1] for r in db.execute("PRAGMA table_info(interaction_douyin_preview)")}:
                db.execute("ALTER TABLE interaction_douyin_preview ADD COLUMN display_text TEXT NOT NULL DEFAULT ''")
            if "evidence" not in {r[1] for r in db.execute("PRAGMA table_info(interaction_douyin_preview)")}:
                db.execute("ALTER TABLE interaction_douyin_preview ADD COLUMN evidence TEXT NOT NULL DEFAULT ''")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_douyin_removed(
                account_id INTEGER NOT NULL,work_id TEXT NOT NULL,comment_id TEXT NOT NULL,event_id TEXT NOT NULL,
                event_time INTEGER NOT NULL,body TEXT NOT NULL,actor TEXT NOT NULL,note_title TEXT NOT NULL,
                PRIMARY KEY(account_id,work_id,comment_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_probe(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,category TEXT NOT NULL,
                http_status INTEGER NOT NULL,schema_kind TEXT NOT NULL,rows_count INTEGER,stamp INTEGER NOT NULL,
                PRIMARY KEY(platform,account_id,category))""")
            # No invented HTTP status for a request that failed before a response.
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_douyin_failure(
                account_id INTEGER PRIMARY KEY,stamp INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_shape(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,category TEXT NOT NULL,
                profile TEXT NOT NULL,stamp INTEGER NOT NULL,
                PRIMARY KEY(platform,account_id,category))""")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_event(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,event_id TEXT NOT NULL,
                category TEXT NOT NULL,event_time INTEGER NOT NULL,actor TEXT NOT NULL,
                title TEXT NOT NULL,body TEXT NOT NULL,note_id TEXT NOT NULL,note_title TEXT NOT NULL,
                PRIMARY KEY(platform,account_id,event_id))""")
            columns={row[1] for row in db.execute("PRAGMA table_info(interaction_event)")}
            if "comment_id" not in columns:
                db.execute("ALTER TABLE interaction_event ADD COLUMN comment_id TEXT NOT NULL DEFAULT ''")
            if "handled_at" not in columns:
                db.execute("ALTER TABLE interaction_event ADD COLUMN handled_at INTEGER")
            if "received_at" not in columns:
                # Existing rows have no reliable first-observation time.
                db.execute("ALTER TABLE interaction_event ADD COLUMN received_at INTEGER")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_unread(
                platform TEXT NOT NULL,account_id INTEGER NOT NULL,category TEXT NOT NULL,
                count INTEGER NOT NULL,stamp INTEGER NOT NULL,PRIMARY KEY(platform,account_id,category))""")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_resident_status(
                account_id INTEGER PRIMARY KEY,page_state TEXT NOT NULL,wake_reason TEXT NOT NULL,
                page_rows INTEGER NOT NULL,socket_signals INTEGER NOT NULL,sockets_observed INTEGER NOT NULL,stamp INTEGER NOT NULL)""")
            resident_columns={row[1] for row in db.execute("PRAGMA table_info(interaction_resident_status)")}
            if "page_evidence" not in resident_columns:
                db.execute("ALTER TABLE interaction_resident_status ADD COLUMN page_evidence TEXT NOT NULL DEFAULT '{}'")
            db.execute("CREATE INDEX IF NOT EXISTS interaction_recent ON interaction_event(event_time DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS interaction_account_recent ON interaction_event(platform,account_id,event_time DESC)")
            db.execute("CREATE TABLE IF NOT EXISTS interaction_revision(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO interaction_revision SELECT 1,CASE WHEN EXISTS(SELECT 1 FROM interaction_event) THEN 1 ELSE 0 END")
            db.execute("""CREATE TRIGGER IF NOT EXISTS interaction_revision_insert AFTER INSERT ON interaction_event
                BEGIN UPDATE interaction_revision SET revision=revision+1 WHERE id=1; END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS interaction_revision_enrich AFTER UPDATE OF comment_id ON interaction_event
                WHEN OLD.comment_id<>NEW.comment_id
                BEGIN UPDATE interaction_revision SET revision=revision+1 WHERE id=1; END""")
            db.execute("CREATE INDEX IF NOT EXISTS interaction_comment ON interaction_event(platform,account_id,note_id,comment_id)")
            db.execute("CREATE TABLE IF NOT EXISTS interaction_config(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))")
            db.execute("INSERT OR IGNORE INTO interaction_config(id,enabled) VALUES(1,0)")
            config_cols={row[1] for row in db.execute("PRAGMA table_info(interaction_config)")}
            if "douyin_auto" not in config_cols:
                db.execute("ALTER TABLE interaction_config ADD COLUMN douyin_auto INTEGER NOT NULL DEFAULT 1 CHECK(douyin_auto IN (0,1))")
            if "xhs_auto" not in config_cols:
                db.execute("ALTER TABLE interaction_config ADD COLUMN xhs_auto INTEGER NOT NULL DEFAULT 0 CHECK(xhs_auto IN (0,1))")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_delivery(
                route_id TEXT NOT NULL,platform TEXT NOT NULL,account_id INTEGER NOT NULL,event_id TEXT NOT NULL,
                category TEXT NOT NULL,target TEXT NOT NULL,stamp INTEGER NOT NULL,state TEXT NOT NULL,
                PRIMARY KEY(route_id,platform,account_id,event_id))""")
            columns={r[1] for r in db.execute("PRAGMA table_info(interaction_delivery)")}
            for name,kind in (("attempts","INTEGER NOT NULL DEFAULT 1"),("next_attempt","INTEGER"),("finished_at","REAL"),("elapsed_ms","INTEGER"),("event_time","INTEGER")):
                if name not in columns:
                    db.execute("ALTER TABLE interaction_delivery ADD COLUMN "+name+" "+kind)
            db.execute("CREATE INDEX IF NOT EXISTS interaction_delivery_stamp ON interaction_delivery(stamp DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS interaction_route_pause(
                route_id TEXT PRIMARY KEY,due INTEGER NOT NULL)""")
            self.logged_revision=db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()[0]

    def delivery_history(self):
        """Bounded metadata-only history, independent of current account status."""
        cutoff=int(time.time())-7*86400
        with closing(sqlite3.connect(self.path,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            rows=[dict(r) for r in db.execute("""SELECT d.target,d.platform,d.account_id,d.category,d.state,d.stamp,d.finished_at,
                d.attempts,d.next_attempt,d.elapsed_ms,COALESCE(d.event_time,e.event_time) AS event_time
                FROM interaction_delivery d LEFT JOIN interaction_event e ON e.platform=d.platform
                AND e.account_id=d.account_id AND e.event_id=d.event_id
                WHERE d.stamp>=? ORDER BY d.stamp DESC,d.rowid DESC LIMIT 100""",(cutoff,))]
            counts=dict(db.execute("SELECT state,COUNT(*) FROM interaction_delivery WHERE stamp>=? GROUP BY state",(cutoff,)).fetchall())
        for row in rows:
            row["delay_seconds"]=max(0,round((row["finished_at"] or row["stamp"])-row["event_time"])) if row["event_time"] is not None else None
        return {"rows":rows,**{state:counts.get(state,0) for state in ("sent","retry","failed","uncertain")}}

    @staticmethod
    def retry_due(exc,attempt,now):
        # Only an explicit HTTP 429 is eligible for automatic replay. A timeout,
        # connection reset or invalid response could follow successful delivery.
        if not isinstance(exc,HTTPError) or exc.code!=429:
            return None
        delay=60*2**(min(max(attempt,1),3)-1)
        value=exc.headers.get("Retry-After","") if exc.headers else ""
        try:
            if value.isdecimal():
                delay=max(delay,int(value))
            elif value:
                retry=parsedate_to_datetime(value)
                if retry.tzinfo is not None:
                    delay=max(delay,int(retry.timestamp()-now)+1)
        except (ValueError,TypeError,OverflowError):
            pass
        return now+min(delay,2**63-1-now)

    def deliver_optional(self,wb):
        from . import catalog
        from .notifications import deliver,beijing_time,PLATFORM_NAMES
        from .diagnostics import record,task_detail
        routes=wb.notifications.interaction_routes()
        if not routes or wb.stop_event.is_set():
            return False
        names={(a["platform"],a["id"]):a.get("alias") or a.get("nickname") or "未命名账号"
               for a in catalog.accounts(wb.source) if a["status"]=="active"}
        if not names:
            return False
        now=int(time.time())
        budget=5
        start=self.route_offset%len(routes)
        self.route_offset=(start+1)%len(routes)
        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
            enabled=db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()
            if not enabled or not enabled[0]:
                return False
            db.execute("DELETE FROM interaction_delivery WHERE stamp<?",(now-7*86400,))
            db.execute("DELETE FROM interaction_route_pause WHERE due<=?",(now,))
            db.execute("""UPDATE interaction_delivery SET state='failed',next_attempt=NULL
                WHERE state='retry' AND (stamp<? OR NOT EXISTS (SELECT 1 FROM interaction_event e
                    WHERE e.platform=interaction_delivery.platform AND e.account_id=interaction_delivery.account_id
                    AND e.event_id=interaction_delivery.event_id AND e.event_time>? AND e.handled_at IS NULL))""",(now-3600,now-3600))
        for name,category,route,platform,account in routes[start:]+routes[:start]:
            if not budget or wb.stop_event.is_set():
                break
            route_id=route.get("id")
            enabled_at=route.get("enabled_at")
            if not route_id or type(enabled_at) not in (int,float):
                continue
            with closing(sqlite3.connect(self.path,timeout=2)) as db:
                db.row_factory=sqlite3.Row
                if db.execute("SELECT 1 FROM interaction_route_pause WHERE route_id=? AND due>?",(route_id,now)).fetchone():
                    continue
                # Scope before LIMIT: stale accounts must not starve active routes.
                db.execute("CREATE TEMP TABLE active_interaction_accounts(platform TEXT,account_id INTEGER,PRIMARY KEY(platform,account_id)) WITHOUT ROWID")
                db.executemany("INSERT OR IGNORE INTO active_interaction_accounts VALUES(?,?)",names)
                rows=db.execute("""SELECT e.* FROM interaction_event e JOIN active_interaction_accounts a
                    ON a.platform=e.platform AND a.account_id=e.account_id
                    WHERE e.category=? AND e.event_time>? AND e.event_time<=? AND e.handled_at IS NULL
                    AND (?='' OR e.platform=?) AND (?='' OR CAST(e.account_id AS TEXT)=?)
                    AND NOT EXISTS (SELECT 1 FROM interaction_delivery d WHERE d.route_id=? AND d.platform=e.platform
                        AND d.account_id=e.account_id AND d.event_id=e.event_id
                        AND NOT (d.state='retry' AND d.attempts<3 AND COALESCE(d.next_attempt,0)<=?))
                    ORDER BY e.event_time,e.rowid LIMIT 20""",
                    (category,max(now-3600,enabled_at),now,platform,platform,account,account,route_id,now)).fetchall()
            for event in rows:
                if not budget or wb.stop_event.is_set():
                    break
                key=(event["platform"],event["account_id"])
                if key not in names:
                    continue
                target=wb.notifications.interaction_target(name,category,route_id)
                if target is None:
                    break
                with webhook_gate.reserve(self.path,target) as allowed:
                    if not allowed:
                        break
                    with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
                        db.execute("BEGIN IMMEDIATE")
                        enabled=db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()
                        if not enabled or not enabled[0]:
                            return False
                        if category=="mentions" and comment_removed(db,(*key,event["note_id"],event["comment_id"])):
                            continue
                        claimed=db.execute("""INSERT INTO interaction_delivery
                            (route_id,platform,account_id,event_id,category,target,stamp,state,attempts,event_time)
                            SELECT ?,platform,account_id,event_id,category,?,?,'uncertain',1,event_time FROM interaction_event
                            WHERE platform=? AND account_id=? AND event_id=? AND category=? AND handled_at IS NULL
                            ON CONFLICT(route_id,platform,account_id,event_id) DO UPDATE SET
                            state='uncertain',attempts=interaction_delivery.attempts+1,next_attempt=NULL
                            WHERE interaction_delivery.state='retry' AND interaction_delivery.attempts<3
                            AND interaction_delivery.next_attempt<=?""",
                            (route_id,name,now,*key,event["event_id"],category,now)).rowcount
                        attempt=db.execute("SELECT attempts FROM interaction_delivery WHERE route_id=? AND platform=? AND account_id=? AND event_id=?",
                            (route_id,*key,event["event_id"])).fetchone()[0] if claimed else 0
                    if not claimed:
                        continue
                    budget-=1
                    state="uncertain"
                    incident=None
                    retry_due=None
                    started=time.monotonic()
                    try:
                        message=("MediaHub 新互动提醒\n平台："+PLATFORM_NAMES[event["platform"]]+
                            "\n账号："+str(names[key])[:100]+"\n客户："+(event["actor"] or "未知客户")[:100]+
                            "\n时间（北京时间）："+beijing_time(event["event_time"])+
                            "\n互动内容："+event["title"][:300]+
                            ("\n作品："+event["note_title"][:160] if event["note_title"] else ""))
                        deliver(target,message)
                        state="sent"
                    except Exception as exc:
                        retry_due=self.retry_due(exc,attempt,int(time.time()))
                        if retry_due is not None:
                            state="retry" if attempt<3 and retry_due<event["event_time"]+3600 else "failed"
                        incident=record(wb.logger,exc,"互动通知","平台限流" if retry_due is not None else "发送结果未确认",platform=event["platform"],
                                        account=str(event["account_id"]),stage="interaction_delivery").get("incident")
                    finally:
                        elapsed=round((time.monotonic()-started)*1000)
                        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
                            db.execute("UPDATE interaction_delivery SET state=?,next_attempt=?,finished_at=?,elapsed_ms=? WHERE route_id=? AND platform=? AND account_id=? AND event_id=?",
                                       (state,retry_due if state=="retry" else None,time.time(),elapsed,route_id,*key,event["event_id"]))
                            if retry_due is not None:
                                webhook_gate.defer(db,target,retry_due)
                                db.execute("INSERT INTO interaction_route_pause VALUES(?,?) ON CONFLICT(route_id) DO UPDATE SET due=MAX(due,excluded.due)",(route_id,retry_due))
                        task_detail(wb.logger,"interaction_delivery","finished",platform=event["platform"],account_id=event["account_id"],
                                    incident=incident,state="deferred" if state=="retry" else state,elapsed_ms=elapsed,
                                    next_due=retry_due,delay_seconds=max(0,int(time.time()-event["event_time"])))
                    if retry_due is not None:
                        break
        return budget==0

    def configure(self,enabled,*,xhs_auto=None,douyin_auto=None):
        if type(enabled) is not bool or any(v is not None and type(v) is not bool for v in (xhs_auto,douyin_auto)):
            raise ValueError("无效互动接收设置")
        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
            db.execute("""UPDATE interaction_config SET enabled=?,xhs_auto=COALESCE(?,xhs_auto),
                          douyin_auto=COALESCE(?,douyin_auto) WHERE id=1""",(enabled,xhs_auto,douyin_auto))
        return {"enabled":enabled}

    def mark(self,source,platform,account,event_id,handled):
        self.mark_batch(source,[{"platform":platform,"account_id":account,"event_id":event_id}],handled)
        return {"handled":handled}

    def mark_batch(self,source,events,handled):
        """Validate both identity types before writing one local transaction."""
        from . import catalog
        from .comment_inbox import PLATFORMS,WORK_SQL,set_comment_handled
        if type(handled) is not bool or not isinstance(events,list) or not 1<=len(events)<=100:
            raise ValueError("每次请选择1至100条互动消息")
        keys=set()
        comments=set()
        for event in events:
            if not isinstance(event,dict):
                raise ValueError("无效互动消息")
            platform,account,event_id=event.get("platform"),event.get("account_id"),event.get("event_id")
            if (not isinstance(platform,str) or platform not in PLATFORMS or
                    type(account) is not int or not 0<account<=2**63-1):
                raise ValueError("无效互动处理设置")
            if "event_id" in event:
                if (platform not in ENDPOINTS or not isinstance(event_id,str) or not 0<len(event_id)<=160
                        or any(k in event for k in ("work_id","item_id","comment_id"))):
                    raise ValueError("无效互动消息标识")
                keys.add((platform,account,event_id))
            else:
                work,item,cid=event.get("work_id"),event.get("item_id"),event.get("comment_id")
                if (type(work) is not int or not 0<work<=2**63-1 or
                        any(not isinstance(v,str) or not v.strip() or len(v)>256 for v in (item,cid))):
                    raise ValueError("无效作品评论标识")
                comments.add((platform,account,work,item,cid))
        active={(a["platform"],a["id"]) for a in catalog.accounts(source) if a["status"]=="active"}
        if any(k[:2] not in active for k in keys|comments):
            raise ValueError("账号不可用，请刷新后重试")
        if comments:
            # Resolve the entire selection in one read-only source snapshot. As in
            # CommentInbox.target, conflicting observations must not pass as one.
            requested=sorted({(work,cid) for _,_,work,_,cid in comments})
            pairs=",".join("(?,?)" for _ in requested)
            params=[v for pair in requested for v in pair]
            matches=catalog.rows(source,"WITH wanted(work_id,cid) AS (VALUES "+pairs+""")
                SELECT DISTINCT w.platform,w.account_id,w.work_id,w.item_id,c.comment_id,
                    c.text,c.user_nickname,c.create_time,c.reply_to
                FROM ("""+WORK_SQL+""" AND a.status='active') w JOIN wanted t ON t.work_id=w.work_id
                JOIN commentrecord c ON c.platform=w.platform AND c.aweme_id=w.item_id
                    AND c.watch_id=0 AND c.comment_id=t.cid""",(*params,"",""))
            found={(r["platform"],r["account_id"],r["work_id"],r["item_id"],r["comment_id"]) for r in matches}
            if found!=comments or len(matches)!=len(comments):
                raise ValueError("评论不存在、归属已变化或记录不一致，请刷新后重试")
        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            changed=0
            stamp=int(time.time()) if handled else None
            selected=[]
            for key in sorted(keys):
                row=db.execute("""SELECT handled_at,category,note_id,comment_id,body FROM interaction_event
                    WHERE platform=? AND account_id=? AND event_id=?""",key).fetchone()
                if row is None:
                    raise ValueError("互动消息不存在，请刷新后重试")
                if row[1]=="mentions" and comment_removed(db,(*key[:2],row[2],row[3])):
                    raise ValueError("评论已删除，请刷新后重试")
                selected.append((key,row))
            shared={(p,a,item,cid) for p,a,_,item,cid in comments}
            has_history=bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_inbox_handled'").fetchone())
            if comments and not has_history:
                raise ValueError("评论状态暂不可用，请刷新后重试")
            for key in shared:
                if comment_removed(db,key):
                    raise ValueError("评论已删除，请刷新后重试")
                previous=db.execute("""SELECT 1 FROM comment_inbox_handled
                    WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?""",key).fetchone()
                changed+=int(bool(previous)!=handled)
            for key,row in selected:
                platform,account,_=key
                if (has_history and source is not None and platform in ("xhs","douyin") and row[1]=="mentions"
                        and row[2] and row[3] and row[4]):
                    works=catalog.rows(source,WORK_SQL+" AND a.status='active' AND w.account_id=? AND w.item_id=?",
                                       (platform,platform,account,row[2]))
                    if len(works)==1:
                        shared.add((platform,account,row[2],row[3]))
                if (row[0] is not None)!=handled:
                    db.execute("UPDATE interaction_event SET handled_at=? WHERE platform=? AND account_id=? AND event_id=?",(stamp,*key))
                    changed+=1
            for comment_key in sorted(shared):
                set_comment_handled(db,comment_key,handled,stamp if handled else int(time.time()))
        return {"handled":handled,"selected":len(keys)+len(comments),"changed":changed}

    def draft(self,source,platform,account,event_id,content=None):
        from . import catalog
        from .comment_inbox import WORK_SQL
        if platform not in ("xhs","douyin") or type(account) is not int or account<=0 or not isinstance(event_id,str) or not 0<len(event_id)<=160:
            raise ValueError("无效互动回复目标")
        if content is not None and (not isinstance(content,str) or len(content)>2000):
            raise ValueError("回复草稿最多2000字符")
        with closing(sqlite3.connect(self.path,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            event=db.execute("""SELECT * FROM interaction_event WHERE platform=? AND account_id=? AND event_id=?
                AND category='mentions' AND note_id<>'' AND comment_id<>'' AND body<>''""",(platform,account,event_id)).fetchone()
        if event is None:
            raise ValueError("此互动未确认评论与作品标识")
        works=catalog.rows(source,WORK_SQL+" AND a.status='active' AND w.account_id=? AND w.item_id=?",
                           (platform,platform,account,event["note_id"]))
        if len(works)!=1:
            raise ValueError("作品归属未确认或账号已失效")
        target={**works[0],"comment_id":event["comment_id"],"text":event["body"],"user_nickname":event["actor"],
                "comment_time":event["event_time"],"event_id":event_id}
        key=(platform,account,event["note_id"],event["comment_id"])
        # Shared local draft with the historical comment workflow. No platform send.
        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
            if comment_removed(db,key):
                raise ValueError("评论已删除")
            if content is not None:
                if content.strip():
                    db.execute("INSERT OR REPLACE INTO comment_reply_draft VALUES(?,?,?,?,?,?)",(*key,content,time.time()))
                else:
                    db.execute("DELETE FROM comment_reply_draft WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",key)
            row=db.execute("SELECT content FROM comment_reply_draft WHERE platform=? AND account_id=? AND item_id=? AND comment_id=?",key).fetchone()
        return {"target":target,"draft":row[0] if row else ""}

    def list(self,source,platform="",account="",category="",offset=0,state="",*,include_work_comments=True,timeline=False,search="",summary=False):
        from . import catalog
        platforms=("douyin","xhs","kuaishou","shipinhao") if timeline else tuple(ENDPOINTS)
        kinds=("","mentions","likes","connections")+(("comments","root","reply") if timeline else ())
        if (platform and platform not in platforms) or category not in kinds or len(search)>150:
            raise ValueError("无效互动通知筛选")
        if state not in (("","pending","handled","history","deleted","draft") if timeline else ("","pending","handled")):
            raise ValueError("无效互动处理状态")
        account=str(account)
        if account and (not account.isdecimal() or len(account)>18):
            raise ValueError("无效账号")
        accounts=[a for a in catalog.accounts(source) if a["platform"] in platforms and a["status"]=="active"]
        names={(a["platform"],a["id"]):a.get("alias") or a.get("nickname") or str(a["id"]) for a in accounts}
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA temp_store=MEMORY")
            enabled=db.execute("SELECT enabled,xhs_auto,douyin_auto FROM interaction_config WHERE id=1").fetchone()
            # Filter active account identities before counting or paginating.
            # The per-account retention cap is enforced at ingestion, not here.
            db.execute("CREATE TEMP TABLE active_interaction_accounts(platform TEXT,account_id INTEGER,PRIMARY KEY(platform,account_id)) WITHOUT ROWID")
            db.executemany("INSERT OR IGNORE INTO active_interaction_accounts VALUES(?,?)",names)
            cutoff=int(time.time())-30*86400
            # Project owned comments locally even when automatic reception is paused.
            # Avoid persisting a second copy or creating synthetic delivery IDs.
            available=True
            db.execute("""CREATE TEMP TABLE work_rows(platform TEXT,account_id INTEGER,note_id TEXT,
                comment_id TEXT,work_id INTEGER,body TEXT,actor TEXT,note_title TEXT,event_time INTEGER,
                reply_to TEXT,handled_at REAL,local_status TEXT,stored_at INTEGER,
                PRIMARY KEY(platform,account_id,note_id,comment_id)) WITHOUT ROWID""")
            if timeline and include_work_comments and category not in ("likes","connections"):
                available=_project_work_rows(db,source,platform,account)
            tables={r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
            deletion="""LEFT JOIN main.comment_deleted z ON z.platform=e.platform AND z.account_id=e.account_id
                    AND z.item_id=e.note_id AND z.comment_id=e.comment_id AND e.category='mentions'""" if "comment_deleted" in tables else ""
            if timeline and deletion and platform in ("","douyin") and category not in ("likes","connections"):
                # Read-only history only. Local work rows take precedence, followed
                # by the original notification. No delivery, draft or action ID.
                db.execute("""INSERT OR IGNORE INTO work_rows
                    SELECT 'douyin',r.account_id,r.work_id,r.comment_id,NULL,r.body,r.actor,r.note_title,
                        r.event_time,NULL,NULL,'deleted',NULL FROM main.interaction_douyin_removed r
                    JOIN active_interaction_accounts a ON a.platform='douyin' AND a.account_id=r.account_id
                    JOIN main.comment_deleted z ON z.platform='douyin' AND z.account_id=r.account_id
                        AND z.item_id=r.work_id AND z.comment_id=r.comment_id AND z.origin='platform'
                    WHERE r.event_time>=? AND (?='' OR CAST(r.account_id AS TEXT)=?)
                        AND NOT EXISTS (SELECT 1 FROM main.interaction_event n WHERE n.platform='douyin'
                            AND n.account_id=r.account_id AND n.note_id=r.work_id AND n.comment_id=r.comment_id
                            AND n.category='mentions' AND n.event_time>=?)""",(cutoff,account,account,cutoff))
            origin="z.origin" if deletion else "NULL"
            drafts="""LEFT JOIN main.comment_reply_draft d ON d.platform=e.platform AND d.account_id=e.account_id
                    AND d.item_id=e.note_id AND d.comment_id=e.comment_id AND e.category='mentions'""" if timeline and "comment_reply_draft" in tables else ""
            draft="d.comment_id IS NOT NULL" if drafts else "0"
            # Scope native duplicates to verified comment identities. Unidentified
            # notifications retain their own independent event IDs.
            db.execute("""CREATE TEMP TABLE inbox_rows AS WITH native AS (
                SELECT n.*,row_number() OVER identity AS rn,
                    min(n.received_at) OVER (identity ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS first_notice
                FROM main.interaction_event n JOIN active_interaction_accounts a USING(platform,account_id)
                WHERE n.event_time>=:cutoff AND (:platform='' OR n.platform=:platform)
                AND (:account='' OR CAST(n.account_id AS TEXT)=:account)
                WINDOW identity AS (PARTITION BY n.platform,n.account_id,
                    CASE WHEN :timeline AND n.category='mentions' AND n.note_id<>'' AND n.comment_id<>''
                         THEN '' ELSE n.event_id END,n.note_id,n.comment_id
                    ORDER BY n.event_time DESC,n.event_id DESC)),
                feed AS (
                SELECT n.platform,n.account_id,n.event_id,n.category,coalesce(w.event_time,n.event_time) AS event_time,
                    coalesce(nullif(w.actor,''),n.actor) AS actor,n.title,coalesce(nullif(w.body,''),n.body) AS body,
                    n.note_id,coalesce(nullif(w.note_title,''),n.note_title) AS note_title,n.comment_id,
                    coalesce(w.handled_at,n.handled_at) AS handled_at,w.work_id,w.local_status,w.reply_to,
                    n.first_notice AS received_at,w.stored_at
                FROM native n LEFT JOIN work_rows w ON n.category='mentions' AND w.platform=n.platform
                    AND w.account_id=n.account_id AND w.note_id=n.note_id AND w.comment_id=n.comment_id WHERE n.rn=1
                UNION ALL
                SELECT w.platform,w.account_id,'','mentions',w.event_time,w.actor,'',w.body,w.note_id,w.note_title,
                    w.comment_id,w.handled_at,w.work_id,w.local_status,w.reply_to,NULL,w.stored_at
                FROM work_rows w WHERE NOT EXISTS (SELECT 1 FROM main.interaction_event n
                    WHERE n.platform=w.platform AND n.account_id=w.account_id AND n.note_id=w.note_id
                    AND n.comment_id=w.comment_id AND n.category='mentions' AND n.event_time>=:cutoff))
                SELECT e.*,"""+origin+""" AS deleted_origin,"""+draft+""" AS has_draft,
                    CASE WHEN """+origin+""" IS NOT NULL THEN 'deleted'
                         WHEN e.handled_at IS NOT NULL THEN 'handled'
                         ELSE coalesce(e.local_status,'pending') END AS processing
                FROM feed e """+deletion+" "+drafts+"""
                WHERE (:category='' OR e.category=:category
                    OR (:category='comments' AND e.category='mentions' AND (e.work_id IS NOT NULL
                        OR (e.comment_id<>'' AND e.note_id<>'') OR (e.platform='douyin' AND e.title='评论')))
                    OR (:category='root' AND e.work_id IS NOT NULL AND coalesce(e.reply_to,'') IN ('','0'))
                    OR (:category='reply' AND coalesce(e.reply_to,'') NOT IN ('','0')))
                AND (:search='' OR instr(lower(coalesce(e.body,'')||char(10)||coalesce(e.actor,'')||char(10)
                    ||coalesce(e.note_title,'')||char(10)||e.comment_id||char(10)||e.note_id),lower(:search))>0)""",
                dict(timeline=timeline,cutoff=cutoff,platform=platform,account=account,category=category,search=search.strip()))
            totals=dict(db.execute("SELECT processing,count(*) FROM inbox_rows GROUP BY processing"))
            pending,handled=totals.get("pending",0),totals.get("handled",0)
            if summary:
                return {"available":available,"pending":pending}
            setting=db.execute("SELECT enabled FROM main.comment_inbox_config WHERE id=1").fetchone() if "comment_inbox_config" in tables else None
            condition="WHERE has_draft=1 AND processing NOT IN ('handled','deleted')" if state=="draft" else "WHERE processing=?" if state else ""
            args=(state,) if state and state!="draft" else ()
            filtered=db.execute("SELECT count(*) FROM inbox_rows "+condition,args).fetchone()[0]
            offset=min(max(0,int(offset)),max(0,((filtered-1)//100)*100))
            rows=db.execute("SELECT * FROM inbox_rows "+condition+"""
                ORDER BY event_time DESC,event_id DESC,platform,account_id,note_id,comment_id LIMIT 101 OFFSET ?""",
                (*args,offset)).fetchall()
            rows=[{**dict(row),"account_name":names[(row["platform"],row["account_id"])]} for row in rows]
            status=[{**dict(row),"account_name":names[(row["platform"],row["account_id"])]}
                    for row in db.execute("""SELECT p.* FROM interaction_probe p JOIN active_interaction_accounts a
                        ON a.platform=p.platform AND a.account_id=p.account_id ORDER BY p.stamp DESC LIMIT 500""")]
            unread=[{**dict(row),"account_name":names[(row["platform"],row["account_id"])]}
                    for row in db.execute("""SELECT u.* FROM interaction_unread u JOIN active_interaction_accounts a
                        ON a.platform=u.platform AND a.account_id=u.account_id
                        WHERE u.stamp>=? AND (?='' OR u.platform=?) AND (?='' OR CAST(u.account_id AS TEXT)=?)
                        ORDER BY u.stamp DESC LIMIT 500""",(int(time.time())-86400,platform,platform,account,account))]
            resident=[dict(row) for row in db.execute("""SELECT r.account_id,r.page_state
                FROM interaction_resident_status r JOIN active_interaction_accounts a
                  ON a.platform='xhs' AND a.account_id=r.account_id
                WHERE r.stamp>=? AND (?='' OR CAST(r.account_id AS TEXT)=?)
                ORDER BY r.stamp DESC LIMIT 300""",(max(int(time.time())-180,self.diagnostics_started_at),account,account))] if (enabled and enabled[0] and platform in ("","xhs")) else []
            failures=dict(db.execute("""SELECT f.account_id,f.stamp FROM interaction_douyin_failure f
                JOIN active_interaction_accounts a ON a.platform='douyin' AND a.account_id=f.account_id
                WHERE f.stamp>=? AND (?='' OR CAST(f.account_id AS TEXT)=?)""",
                (max(self.diagnostics_started_at,int(time.time())-86400),account,account))) if (
                    enabled and enabled[0] and platform in ("","douyin")) else {}
            panels=[] if category in ("comments","root","reply") else douyin_panel.previews(db,{i:n for (p,i),n in names.items() if p=='douyin' and (not account or str(i)==account)},
                category, bool(enabled and enabled[0]) and platform in ('','douyin'))
            previews=douyin_previews(db,source,names,account) if (
                enabled and enabled[0] and platform in ("","douyin") and not (category or state or offset)) else []
            if search:
                previews=[p for p in previews if search.strip().casefold() in
                          "\n".join((p["display_text"],p["work_id"],p["work_title"])).casefold()]
        panel_states={r['account_id']:r for r in panels if r['observed']>self.diagnostics_started_at and r['observed']>=int(time.time())-120}
        receiving=bool(enabled and enabled[0]);cutoff=int(time.time())-86400
        douyin_sources=[]
        source_status=[]
        douyin_comments={"available":False} if not available else None
        for name in ("douyin","xhs"):
            if platform and name!=platform:
                continue
            candidates=[a for a in accounts if a["platform"]==name and (not account or str(a["id"])==account)]
            scoped=[o for o in status if o["platform"]==name and o["stamp"]>=cutoff and (not account or str(o["account_id"])==account)]
            snapshots=[u for u in unread if u["platform"]==name]
            if candidates:
                cached_only=False
                if name=="xhs" and receiving:
                    # Keep history in the tables, but never present yesterday's
                    # list / badge as evidence that reception is working now.
                    fresh=max(self.diagnostics_started_at,int(time.time())-360)
                    scoped=[o for o in scoped if o["stamp"]>=fresh]
                    snapshots=[u for u in snapshots if u["stamp"]>=fresh]
                if name=="douyin" and receiving:
                    # Retained account snapshots are useful below, but cannot
                    # stand in for this process receiving a live notification.
                    prior=bool(scoped or snapshots)
                    scoped=[o for o in scoped if o["stamp"]>=self.diagnostics_started_at]
                    snapshots=[u for u in snapshots if u["stamp"]>=self.diagnostics_started_at]
                    cached_only=prior and not scoped and not snapshots
                    # A response for one account says nothing about the others.
                    for candidate in candidates:
                        ident=candidate["id"]
                        local=[o for o in scoped if o["account_id"]==ident]
                        counts=[u for u in snapshots if u["account_id"]==ident]
                        result=interaction_source_state(name,True,local,counts)
                        if ident in failures:
                            result="douyin_request_failed"
                        elif result=="count_only" and not any(u["stamp"]>=o["stamp"] for u in counts
                                for o in local if o["category"]=="unread_count"):
                            result="douyin_count_unknown"
                        elif result=="not_observed" and any(o["platform"]==name and o["account_id"]==ident for o in status):
                            result="douyin_cached"
                        panel=panel_states.get(ident)
                        if panel and panel["state"] in ("rows","unverified","empty"):
                            result="douyin_panel_"+panel["state"]
                        elif panel and panel["state"]=="closed" and result in ("count_only","douyin_count_unknown"):
                            result="douyin_count_panel_closed"
                        douyin_sources.append({"account_id":ident,"account_name":names[(name,ident)],"state":result})
                    if not timeline and include_work_comments and category in ("","mentions") and offset==0:
                        douyin_comments=recent_douyin_comments(source,self.path,account,state,
                            {a["id"]:names[(name,a["id"])] for a in candidates})
                hint="douyin_cached" if cached_only else interaction_source_state(name,receiving,scoped,snapshots)
                if name=="xhs" and receiving:
                    hint=xhs_resident_source_state(hint,[r["page_state"] for r in resident])
                source_status.append({"platform":name,"state":hint})
        return {"enabled":receiving,"douyin_auto":bool(enabled and enabled["douyin_auto"]),"xhs_auto":bool(enabled and enabled["xhs_auto"]),"rows":rows[:100],"has_more":len(rows)>100,"unread_snapshots":unread,"source_status":source_status,
                "pending":pending,"handled":handled,"total":filtered,"offset":offset,
                "accounts":[{"id":a["id"],"platform":a["platform"],"name":names[(a["platform"],a["id"])]} for a in accounts],
                "observations":status,"douyin_comments":douyin_comments,"douyin_sources":douyin_sources,
                "work_comments_available":available,"counts":totals,"comment_auto":bool(setting and setting[0]),"douyin_panels":panels if not (state or search or category in ("comments","root","reply")) else [],"douyin_previews":previews}

    def maintain(self):
        """Age out idle stores as well as busy accounts, at most hourly."""
        now=int(time.time())
        with closing(sqlite3.connect(self.path,timeout=2)) as db,db:
            db.execute("DELETE FROM interaction_douyin_removed WHERE event_time<?",(now-30*86400,))
            db.execute("DELETE FROM interaction_douyin_preview WHERE observed<?",(now-douyin_panel.MAX_AGE,))
            db.execute("UPDATE interaction_douyin_panel SET items='[]',snapshot_at=0 WHERE snapshot_at>0 AND snapshot_at<?",(now-douyin_panel.MAX_AGE,))
            for table,field,cutoff in (("interaction_douyin_panel","observed",now-douyin_panel.MAX_AGE),("interaction_event","event_time",now-30*86400),("interaction_probe","stamp",now-7*86400),("interaction_shape","stamp",now-7*86400),("interaction_douyin_failure","stamp",now-86400),("interaction_resident_status","stamp",now-7*86400),("interaction_unread","stamp",now-86400),("interaction_delivery","stamp",now-7*86400),("interaction_route_pause","due",now)):
                if db.execute(f"SELECT 1 FROM {table} WHERE {field}<? LIMIT 1",(cutoff,)).fetchone():
                    db.execute(f"DELETE FROM {table} WHERE {field}<?",(cutoff,))

    def observation_origin(self,stamp):
        # Stored stamps have one-second resolution. Treat the startup second
        # conservatively: it cannot prove that a response arrived after launch.
        return "historical_snapshot" if stamp<=self.diagnostics_started_at else "current_observation"

    def tick(self,logger):
        if time.monotonic()<self.next_tick:
            return
        self.next_tick=time.monotonic()+5
        if time.monotonic()>=self.next_maintenance:
            self.maintain()
            self.next_maintenance=time.monotonic()+3600
        # Only the Workbench process owns its rotating log. Log changed
        # observations and keep response bodies out of exported diagnostics.
        with closing(sqlite3.connect(self.path,timeout=.2)) as db:
            rows=db.execute("""SELECT p.platform,p.account_id,p.category,p.http_status,p.schema_kind,p.rows_count,p.stamp,s.profile
                FROM interaction_probe p LEFT JOIN interaction_shape s ON s.platform=p.platform AND s.account_id=p.account_id
                AND s.category=p.category AND s.stamp=p.stamp WHERE p.stamp>=? ORDER BY p.stamp DESC LIMIT 500""",(int(time.time())-7*86400,)).fetchall()
            previews={a:(profile,t) for a,profile,t in db.execute("""SELECT s.account_id,s.profile,s.stamp
                FROM interaction_shape s JOIN interaction_probe p ON p.platform=s.platform
                AND p.account_id=s.account_id AND p.category='notifications'
                WHERE s.platform='douyin' AND s.category='last_nonempty'
                AND s.stamp>? AND p.stamp-s.stamp BETWEEN 0 AND 60
                ORDER BY s.stamp DESC LIMIT 500""",(self.diagnostics_started_at,))}
            # A transactionally maintained revision avoids a full-table scan
            # on every idle tick and also notices newly verified comment IDs.
            signature=db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()[0]
            config=db.execute("SELECT enabled,xhs_auto FROM interaction_config WHERE id=1").fetchone()
            enabled=config[:1] if config else None
            failures=db.execute("""SELECT account_id,stamp FROM interaction_douyin_failure
                WHERE stamp>=? ORDER BY stamp DESC LIMIT 500""",(int(time.time())-86400,)).fetchall() if enabled==(1,) else []
            resident=db.execute("""SELECT account_id,page_state,wake_reason,page_rows,socket_signals,sockets_observed,stamp,page_evidence
                FROM interaction_resident_status WHERE stamp>=? ORDER BY stamp DESC LIMIT 300""",
                (int(time.time())-3600,)).fetchall() if enabled==(1,) else []
            panels=db.execute("SELECT account_id,state,observed FROM interaction_douyin_panel WHERE observed>=?",(int(time.time())-3600,)).fetchall() if enabled==(1,) else []
        visible={}
        closed={}
        for ident,pstate,stamp in panels:
            if pstate not in douyin_panel.STATES:continue
            origin=self.observation_origin(stamp)
            if pstate=="rows" and origin=="current_observation":visible[ident]=stamp
            if pstate=="closed" and origin=="current_observation":closed[ident]=stamp
            if observation_due(self.panel_seen,ident,stamp,(origin,pstate)):
                logger.info("interaction detail %s",json.dumps({"task":"interaction_collect","stage":"finished",
                    "interaction_phase":"page","platform":"douyin","account_id":ident,"douyin_panel_state":pstate,
                    "observation_origin":origin,"observed_at":stamp},separators=(",",":")))
        panel_accounts={a for a,_,_ in panels}
        self.panel_seen={k:v for k,v in self.panel_seen.items() if k in panel_accounts}
        changed=bool(enabled and enabled[0] and signature and signature!=self.event_signature)
        self.event_signature=signature if enabled and enabled[0] else None
        # This is a committed insert/enrichment delta, not a platform count,
        # a claim that every changed row is new, or a queued/sent notification.
        if (enabled==(1,) and type(signature) is int and type(self.logged_revision) is int
                and signature>self.logged_revision):
            task_detail(logger,"interaction_collect","finished",source="native",
                        interaction_phase="persist",persisted_changes=signature-self.logged_revision)
        self.logged_revision=signature
        failed=set()
        current_failures=set()
        for account,stamp in failures:
            if type(account) is not int or account<=0 or type(stamp) is not int or not 0<stamp<=time.time()+5:
                continue
            failed.add(account)
            origin=self.observation_origin(stamp)
            if origin=="current_observation":
                current_failures.add(account)
            if observation_due(self.douyin_failed_seen,account,stamp,origin):
                logger.info("interaction detail %s",json.dumps({
                    "task":"interaction_collect","stage":"failed","interaction_phase":"http",
                    "observation_origin":origin,"platform":"douyin","account_id":account,
                    "category":"notifications","http_observation":"request_failed","observed_at":stamp},
                    separators=(",",":")))
        self.douyin_failed_seen={k:v for k,v in self.douyin_failed_seen.items() if k in failed}
        detail_seen={a:t for p,a,c,_,_,_,t,_ in rows if p=="douyin" and c=="notifications"
                     and type(t) is int and self.diagnostics_started_at<t<=time.time()+5}
        active=set()
        for platform,account,category,status,schema,count,stamp,profile in rows:
            key=(platform,account,category)
            if platform not in ENDPOINTS or category not in ENDPOINTS[platform].values() or type(account) is not int or account<=0:
                continue
            if schema not in ("invalid","rejected","unknown","notice_list_v2","notice_list","notices","message_list","messageList","count_shape","oversized","read_timeout","read_error","backlog"):
                continue
            if type(status) is not int or not 100<=status<=599 or (count is not None and (type(count) is not int or not 0<=count<=100000)):
                continue
            if type(stamp) is not int or not 0<stamp<=time.time()+5:
                continue
            active.add(key)
            try:
                shape=clean_douyin_shape(json.loads(profile)) if platform=="douyin" and profile and len(profile)<=8192 else {}
            except (ValueError,TypeError,RecursionError):
                shape={}
            origin=self.observation_origin(stamp)
            coverage={}
            # A second, empty category may arrive before the 15s Workbench tick.
            # Keep that response empty; attach only the earlier structural evidence.
            if platform=="douyin" and category=="notifications" and not shape and account in previews:
                raw,t=previews[account]
                try:
                    earlier=clean_douyin_shape(json.loads(raw)) if isinstance(raw,str) and len(raw)<=8192 else {}
                except (ValueError,RecursionError):
                    earlier={}
                if earlier and type(t) is int and 0<=stamp-t<=60:
                    coverage.update(earlier_list_at=t,earlier_row_shape=earlier)
            fingerprint=(origin,status,schema,count,json.dumps(shape,sort_keys=True),coverage.copy())
            if not observation_due(self.seen,key,stamp,fingerprint):
                continue
            if platform=="douyin" and category=="unread_count" and schema=="count_shape" and origin=="current_observation":
                if account in visible and abs(visible[account]-stamp)<=120:coverage["panel_details_seen"]=True
                if account in closed and abs(closed[account]-stamp)<=15:coverage["panel_sample"]="closed"
                coverage["detail_request"]=("failed" if account in current_failures else
                    "response_seen" if detail_seen.get(account,0)>=stamp-OBSERVATION_LOG_INTERVAL else "not_observed")
            logger.info("interaction detail %s",json.dumps({
                "task":"interaction_collect","stage":"finished","interaction_phase":"http","observation_origin":origin,
                "platform":platform,"account_id":account,"category":category,"http_status":status,"schema_kind":schema,
                "http_observation":http_observation_kind(platform,status,schema,count),"rows_count":count,
                "observed_at":stamp,**coverage,**({("count_fields" if schema=="count_shape" else "row_shape"):shape}
                                       if shape else {})},separators=(",",":")))
        self.seen={k:v for k,v in self.seen.items() if k in active}
        seen=set()
        for account,state,wake,page_rows,signals,sockets,stamp,raw_evidence in resident:
            if type(account) is not int or account<=0 or state not in RESIDENT_STATES or wake not in RESIDENT_WAKES:
                continue
            if type(stamp) is not int or not 0<stamp<=time.time()+5:
                continue
            seen.add(account)
            origin=self.observation_origin(stamp)
            try:
                evidence=clean_page_evidence(json.loads(raw_evidence)) if len(raw_evidence)<=2048 else {}
            except (ValueError,TypeError,RecursionError):
                evidence={}
            # Page disposition changes are immediate; identical samples remain throttled.
            if not observation_due(self.resident_seen,account,stamp,
                                   (origin,state,page_rows,sockets,tuple(sorted(evidence.items())))):
                continue
            task_detail(logger,"interaction_collect","finished",platform="xhs",account_id=account,
                        interaction_phase="page",observation_origin=origin,observed_at=stamp,source="browser",
                        page_state=state,interaction_wake=wake,native_rows=page_rows,socket_signals=signals,sockets_observed=sockets,
                        xhs_auto_enabled=config==(1,1),**evidence)
        self.resident_seen={k:v for k,v in self.resident_seen.items() if k in seen}
        return changed

# Only read the already loaded native notification page. Never navigate, click,
# refresh or request a notification endpoint from this observer.
XHS_STATE_JS=r"""() => {
 if(location.protocol!=="https:"||location.host!=="www.xiaohongshu.com")return null;
 const path=location.pathname.replace(/\/$/,"");
 if(!["/notification","/explore"].includes(path))return null;
 const notification=window.__INITIAL_STATE__?.notification;
 const map=path==="/notification"?notification?.notificationMap:null;
 const counts=notification?.notificationCount;
 const str=(v,n)=>typeof v==="string"?v.slice(0,n):"";
 const ident=v=>typeof v==="string"&&v.length<=160?v:"";
 const status=o=>({illegalStatus:str(o?.illegalInfo?.illegalStatus,40)});
 const out={sampleKind:path==="/notification"?"notification":"explore"};
 if(counts&&typeof counts==="object"){
  out.counts={};
  for(const key of ["mentions","likes","connections","unreadCount"]){
   const n=counts[key];if(Number.isSafeInteger(n)&&n>=0&&n<=1000000)out.counts[key]=n;
  }
 }
 for(const tab of ["mentions","likes","connections"]){
  if(!Array.isArray(map?.[tab]?.messageList))continue;
  out[tab]={rowCount:Math.min(100,map[tab].messageList.length),messageList:map[tab].messageList.slice(0,100).filter(r=>r&&typeof r==="object").map(r=>{
   const u=r.userInfo||r.user||{},c=r.commentInfo||{},i=r.itemInfo||{};
   return {id:ident(r.id),time:Number.isSafeInteger(r.time)?r.time:null,title:str(r.title,300),
    userInfo:{nickname:str(u.nickname,160)},commentInfo:{id:ident(c.id),content:str(c.content,2000),illegalInfo:status(c)},
    itemInfo:{id:ident(i.id),type:str(i.type,40),content:str(i.content,300),illegalInfo:status(i)}};
  })};
 }
 return out;
}"""

def notification_page(url):
    try:
        u=urlsplit(url)
        return u.scheme=="https" and u.netloc=="www.xiaohongshu.com" and u.path.rstrip("/")=="/notification"
    except (ValueError,TypeError):
        return False

def count_page(url):
    try:
        u=urlsplit(url)
        return u.scheme=="https" and u.netloc=="www.xiaohongshu.com" and u.path.rstrip("/") in ("/notification","/explore")
    except (ValueError,TypeError):
        return False


def save_unread(path,account,counts,platform="xhs"):
    if not isinstance(counts,dict) or platform not in ("xhs","douyin") or type(account) is not int or account<=0:
        return False
    allowed=("mentions","likes","connections","unreadCount") if platform=="xhs" else ("unreadCount",)
    values=[(k,v) for k,v in counts.items() if k in allowed and type(v) is int and 0<=v<=1000000]
    if not values:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.5)) as db,db:
            if db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()!=(1,):
                return False
            now=int(time.time())
            db.executemany("""INSERT INTO interaction_unread VALUES(?,?,?,?,?)
                ON CONFLICT(platform,account_id,category) DO UPDATE SET count=excluded.count,stamp=excluded.stamp""",
                [(platform,account,key,value,now) for key,value in values])
        return True
    except (OSError,ValueError,sqlite3.Error):
        return False


def capture_enabled(path):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
            return db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()==(1,)
    except (OSError,ValueError,sqlite3.Error):
        return False

RESIDENT_STATES={"no_notification_page","count_page_only","notification_state_unavailable",
                 "notification_list_empty","notification_list_unverified","notification_rows_seen"}
RESIDENT_WAKES={"poll","socket_signal","notification_navigation"}


EVIDENCE_FIELDS=("tabs_live","tabs_notification","tabs_explore","tabs_auth_route","tabs_other_xhs",
                 "page_eval_timeout","page_eval_failed","page_route_changed","page_write_failed")

def clean_page_evidence(value):
    if not isinstance(value,dict):
        return {}
    return {key:value[key] for key in EVIDENCE_FIELDS
            if type(value.get(key)) is int and 0<=value[key]<=1000}

def page_kind(url):
    # Classify only, never retain original URL, query, title or page contents.
    if notification_page(url):
        return "notification"
    if count_page(url):
        return "explore"
    try:
        u=urlsplit(url)
        if u.scheme!="https" or u.username or u.password or u.port not in (None,443):
            return ""
        if not u.hostname or not (u.hostname=="xiaohongshu.com" or u.hostname.endswith(".xiaohongshu.com")):
            return ""
        return "auth_route" if u.path.strip("/").split("/",1)[0] in ("login","signin","verify","verification") else "other_xhs"
    except (ValueError,TypeError):
        return ""

def resident_page_kind(page):
    try:
        return "" if page.is_closed() else page_kind(page.url)
    except Exception:
        return ""

def resident_inventory(context):
    counts=dict.fromkeys(EVIDENCE_FIELDS,0)
    for page in context.pages:
        try:
            if page.is_closed():
                continue
            counts["tabs_live"]=min(1000,counts["tabs_live"]+1)
            kind=page_kind(page.url)
            if kind:
                key="tabs_"+kind
                counts[key]=min(1000,counts[key]+1)
        except Exception:
            continue
    return counts

def save_resident_status(path,account,state,reason,rows,signals,sockets,evidence=None):
    if state not in RESIDENT_STATES or reason not in RESIDENT_WAKES:
        return
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.5)) as db,db:
            if db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()!=(1,):
                return
            db.execute("""INSERT INTO interaction_resident_status
              (account_id,page_state,wake_reason,page_rows,socket_signals,sockets_observed,stamp,page_evidence)
              VALUES(?,?,?,?,?,?,?,?)
              ON CONFLICT(account_id) DO UPDATE SET page_state=excluded.page_state,wake_reason=excluded.wake_reason,
              page_rows=excluded.page_rows,socket_signals=excluded.socket_signals,sockets_observed=excluded.sockets_observed,
              stamp=excluded.stamp,page_evidence=excluded.page_evidence""",
                (account,state,reason,rows,signals,sockets,int(time.time()),json.dumps(clean_page_evidence(evidence))))
    except (OSError,ValueError,sqlite3.Error):
        return


def notification_socket(url):
    # A first-party WSS frame is only a local sampling hint, not proof of a
    # notification. Neither this URL nor frame contents are stored or logged.
    try:
        u=urlsplit(url)
        return (u.scheme=="wss" and u.port in (None,443) and u.username is None and u.password is None
                and bool(u.hostname and (u.hostname=="xiaohongshu.com" or u.hostname.endswith(".xiaohongshu.com"))))
    except (ValueError,TypeError):
        return False


def resident_pages(context):
    """Prioritize exact notification tabs before limiting first-party work."""
    eligible=[]
    for page in reversed(context.pages):
        try:
            if page not in XHS_AUTOMATED_PAGES and not page.is_closed() and count_page(page.url):
                eligible.append(page)
        except Exception:
            continue
    return sorted(eligible,key=lambda page:not notification_page(page.url))[:12]


def resident_watch_pages(context):
    """Observe main-frame transitions without ever sampling unrelated pages."""
    pages=resident_pages(context)
    for page in reversed(context.pages):
        if len(pages)>=12:
            break
        if page in pages or page in XHS_AUTOMATED_PAGES:
            continue
        try:
            if not page.is_closed() and (page.url=="about:blank" or
                    (urlsplit(page.url).netloc=="www.xiaohongshu.com" and page_kind(page.url)=="other_xhs")):
                pages.append(page)
        except (AttributeError,ValueError,TypeError):
            continue
    return pages


class ResidentSignal:
    """Observe only already-open first-party connections; never send frames."""
    def __init__(self,path,active):
        self.path=path
        self.active=active
        self.event=asyncio.Event()
        self.last_hint=-float("inf")
        self.reason="poll"
        self.signals=0
        self.pages={}
        self.sockets={}

    def wake(self,page,reason):
        # The event is just a local re-read hint; never load, focus, reload
        # or click a site page. A new document may not have a socket at all.
        now=time.monotonic()
        if (not self.active() or page in XHS_AUTOMATED_PAGES or
                not notification_page(page.url) or now-self.last_hint<5 or not capture_enabled(self.path)):
            return
        self.last_hint=now
        self.reason=reason
        if reason=="socket_signal":
            self.signals=min(1000000,self.signals+1)
        self.event.set()

    def opened(self,page):
        self.attach_page(page)
        self.wake(page,"notification_navigation")

    def attach_page(self,page):
        if page in self.pages or len(self.pages)>=12:
            return
        def navigated(frame):
            if frame is page.main_frame:
                self.wake(page,"notification_navigation")
        def socket_seen(socket):
            # Explore can open the same site socket before client-side navigation
            # to the notification tab. A frame still wakes only that exact tab.
            if not self.active() or page in XHS_AUTOMATED_PAGES or not count_page(page.url) or not notification_socket(getattr(socket,"url",None)):
                return
            if socket in self.sockets or len(self.sockets)>=24:
                return
            def frame(*_):
                self.wake(page,"socket_signal")
            def closed(*_):
                self.remove_socket(socket)
            socket.on("framereceived",frame)
            socket.on("close",closed)
            self.sockets[socket]=(page,frame,closed)
        def closed(*_):
            self.remove_page(page)
        page.on("websocket",socket_seen)
        page.on("close",closed)
        page.on("framenavigated",navigated)
        self.pages[page]=(socket_seen,closed,navigated)

    def refresh_pages(self,pages):
        desired=set(pages)
        for page in list(self.pages):
            if page not in desired:
                self.remove_page(page)
        for page in pages:
            self.attach_page(page)

    @staticmethod
    def remove(target,name,handler):
        try:
            target.remove_listener(name,handler)
        except Exception:
            pass

    def remove_socket(self,socket):
        handlers=self.sockets.pop(socket,None)
        if handlers:
            _,frame,closed=handlers
            self.remove(socket,"framereceived",frame)
            self.remove(socket,"close",closed)

    def remove_page(self,page):
        handlers=self.pages.pop(page,None)
        if handlers:
            self.remove(page,"websocket",handlers[0])
            self.remove(page,"close",handlers[1])
            self.remove(page,"framenavigated",handlers[2])
        for socket,values in list(self.sockets.items()):
            if values[0] is page:
                self.remove_socket(socket)

    def close(self):
        for page in list(self.pages):
            self.remove_page(page)
        self.event.clear()


async def sample_resident(context,path,account,active,seen,evidence=None):
    if not active() or not capture_enabled(path):
        seen.clear()
        return
    page_checks=resident_inventory(context)
    if evidence is not None:
        evidence.update(page_checks)
        page_checks=evidence
    count_seen=False
    notification_seen=False
    notification_lists=False
    notification_nonempty=False
    total_rows=0
    explore_seen=False
    pages=resident_pages(context)
    for page in pages:
        if not active():
            return
        before=resident_page_kind(page)
        if before not in ("explore","notification"):
            continue
        state=None
        after=before
        for attempt in range(2):
            try:
                state=await asyncio.wait_for(page.evaluate(XHS_STATE_JS),timeout=3)
            except asyncio.TimeoutError:
                page_checks["page_eval_timeout"]+=1
                state=None
            except Exception:
                page_checks["page_eval_failed"]+=1
                state=None
            if not active():
                return
            after=resident_page_kind(page)
            sampled=state.get("sampleKind") if isinstance(state,dict) else None
            changed=after!=before or (sampled is not None and sampled!=before)
            if not changed:
                break
            # Retry once in this pass for an actual switch to Notifications.
            # Never read after a redirect out, nor process the obsolete snapshot.
            page_checks["page_route_changed"]+=1
            state=None
            if attempt or after!="notification":
                break
            before=after
        try:
            notification_seen|=after=="notification"
            explore_seen|=after=="explore"
            if not isinstance(state,dict):
                continue
            counts=state.get("counts")
            if not count_seen and isinstance(counts,dict):
                signature=tuple(sorted((k,v) for k,v in counts.items() if k in ("mentions","likes","connections","unreadCount") and type(v) is int and 0<=v<=1000000))
                count_seen=bool(signature)
                previous=seen.get("counts")
                if signature and (not previous or previous[0]!=signature or time.monotonic()-previous[1]>=300):
                    if save_unread(path,account,counts):
                        seen["counts"]=(signature,time.monotonic())
            if not notification_page(page.url):
                continue
            for category in ("mentions","likes","connections"):
                if category not in state:
                    continue
                group=state[category]
                if isinstance(group,dict) and isinstance(group.get("messageList"),list):
                    notification_lists=True
                    declared=group.get("rowCount")
                    notification_nonempty |= bool(group["messageList"]) or (type(declared) is int and 0<declared<=100)
                events=xhs_events(category,state[category])
                total_rows+=len(events)
                removed=getattr(events,"deleted",())
                signature=(tuple(events),removed)
                if (events or removed) and seen.get(category)!=signature:
                    if save_observation(path,"xhs",account,category,None,None,None,events) is True:
                        seen[category]=signature
                    else:
                        page_checks["page_write_failed"]+=1
        except (Exception,):
            continue
    if page_checks["page_route_changed"]:
        # The live inventory corresponds to the post-navigation state.
        page_checks.update({key:value for key,value in resident_inventory(context).items() if key.startswith("tabs_")})
    stage=("notification_rows_seen" if total_rows else "notification_list_unverified" if notification_nonempty else
           "notification_list_empty" if notification_lists else
           "notification_state_unavailable" if notification_seen else "count_page_only" if explore_seen else "no_notification_page")
    return stage,total_rows


def save_observation(path,platform,account,category,status,schema,count,events=(),shape=None,*,require_xhs_auto=False,require_douyin_auto=False):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.5)) as db,db:
            # Recheck independent interaction opt-in immediately before persistence.
            if require_douyin_auto:
                if platform!="douyin" or require_xhs_auto:
                    return
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT enabled,douyin_auto FROM interaction_config WHERE id=1").fetchone()!=(1,1):
                    return
            elif require_xhs_auto:
                if platform!="xhs":
                    return
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT enabled,xhs_auto FROM interaction_config WHERE id=1").fetchone()!=(1,1):
                    return
            elif db.execute("SELECT enabled FROM interaction_config WHERE id=1").fetchone()!=(1,):
                return
            # A DOM snapshot is not an HTTP observation. Do not invent a
            # successful HTTP status or overwrite genuine transport diagnostics.
            if status is not None:
                observed=int(time.time())
                db.execute("""INSERT INTO interaction_probe VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(platform,account_id,category) DO UPDATE SET
                    http_status=excluded.http_status,schema_kind=excluded.schema_kind,
                    rows_count=excluded.rows_count,stamp=excluded.stamp""",
                    (platform,account,category,status,schema,count,observed))
                if platform=="douyin":
                    if category=="notifications":
                        db.execute("DELETE FROM interaction_douyin_failure WHERE account_id=?",(account,))
                    safe=clean_douyin_shape(shape)
                    if safe:
                        keys=[category]
                        if category=="notifications" and status==200 and schema in LIST_SCHEMAS and count:
                            keys.append("last_nonempty")
                        db.executemany("""INSERT INTO interaction_shape VALUES(?,?,?,?,?)
                            ON CONFLICT(platform,account_id,category) DO UPDATE SET profile=excluded.profile,stamp=excluded.stamp""",
                            [(platform,account,key,json.dumps(safe,separators=(",",":")),observed) for key in keys])
                    else:
                        db.execute("DELETE FROM interaction_shape WHERE platform=? AND account_id=? AND category=?",(platform,account,category))
            verified_douyin=(platform=="douyin" and category=="notifications" and status==200 and schema in LIST_SCHEMAS)
            if ((platform=="xhs" and category=="mentions" and status in (None,200)) or
                    (verified_douyin and count and isinstance(events,DouyinNotices))) and getattr(events,"deleted",()):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_deleted'").fetchone():
                    db.executemany("INSERT OR REPLACE INTO comment_deleted VALUES(?,?,?,?,'platform')",
                        [(platform,account,note,cid) for note,cid in events.deleted])
                    if verified_douyin:
                        db.executemany("""INSERT INTO interaction_douyin_removed VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(account_id,work_id,comment_id) DO UPDATE SET
                                body=excluded.body,actor=excluded.actor
                            WHERE interaction_douyin_removed.body='' AND excluded.body<>''""",
                            [(account,*pair,*data) for pair,data in events.removed.items()])
            if verified_douyin and (count==0 or isinstance(events,DouyinNotices)):
                previous={(k,t,w):text for k,t,w,text in db.execute("""SELECT event_id,event_time,work_id,display_text
                    FROM interaction_douyin_preview WHERE account_id=? AND observed>=? AND display_text<>''""",
                    (account,observed-douyin_panel.MAX_AGE))}
                db.execute("DELETE FROM interaction_douyin_preview WHERE account_id=?",(account,))
                if count:
                    snapshot=[]
                    for item in events.previews:
                        display,evidence=events.details[item[0]]
                        snapshot.append((account,*item,observed,display or previous.get(item,""),evidence))
                    db.executemany("""INSERT INTO interaction_douyin_preview
                        (account_id,event_id,event_time,work_id,observed,display_text,evidence)
                        VALUES(?,?,?,?,?,?,?)""",snapshot)
            if events and (verified_douyin or (platform=="xhs" and status in (None,200))):
                before=db.total_changes
                received=int(time.time())
                db.executemany("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title,comment_id,received_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(platform,account_id,event_id) DO UPDATE SET
                    comment_id=excluded.comment_id WHERE interaction_event.comment_id='' AND excluded.comment_id<>''
                    AND interaction_event.note_id=excluded.note_id AND interaction_event.category=excluded.category
                    AND interaction_event.title=excluded.title AND interaction_event.body=excluded.body
                    AND interaction_event.actor=excluded.actor AND interaction_event.event_time=excluded.event_time""",
                               [(platform,account,*event,received) for event in events[:500]])
                if db.total_changes!=before:
                    # Later native observations of an already handled own-work
                    # comment inherit its verified local handling state.
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_inbox_handled'").fetchone():
                        db.execute("""UPDATE interaction_event AS e SET handled_at=(
                            SELECT CAST(h.handled_at AS INTEGER) FROM comment_inbox_handled h
                            WHERE h.platform=e.platform AND h.account_id=e.account_id AND h.item_id=e.note_id AND h.comment_id=e.comment_id)
                            WHERE e.platform=? AND e.account_id=? AND e.category='mentions'
                            AND e.comment_id<>'' AND e.note_id<>'' AND e.handled_at IS NULL
                            AND EXISTS(SELECT 1 FROM comment_inbox_handled h WHERE h.platform=e.platform
                            AND h.account_id=e.account_id AND h.item_id=e.note_id AND h.comment_id=e.comment_id)""",(platform,account))
                    db.execute("""DELETE FROM interaction_event WHERE rowid IN (
                        SELECT rowid FROM interaction_event WHERE platform=? AND account_id=?
                        ORDER BY event_time DESC,rowid DESC LIMIT -1 OFFSET 2000)""",(platform,account))
        return True
    except (OSError,ValueError,sqlite3.Error):
        return False

def save_douyin_failure(path,account):
    """The browser reported a failed first-party list request, not HTTP 0."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.2)) as db,db:
            db.execute("""INSERT OR REPLACE INTO interaction_douyin_failure(account_id,stamp)
                SELECT ?,? WHERE EXISTS(SELECT 1 FROM interaction_config WHERE id=1 AND enabled=1)""",
                (account,int(time.time())))
    except (OSError,ValueError,sqlite3.Error):
        pass


def detach(context):
    try:
        old=_contexts.pop(context,None)
        if old:
            old[1]()
    except Exception:
        pass

def attach(context,identity):
    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    platform=getattr(identity,"platform",None)
    account=getattr(identity,"account_id",None)
    if not path or platform not in ENDPOINTS or type(account) is not int or account<=0:
        return
    try:
        previous=_contexts.get(context)
        identity_key=(platform,account)
        if previous and previous[0]==identity_key:
            return
        detach(context)
        pending=set()
        last_overflow={}
        active=True
        resident_task=None
        signal=None
        panel_wake=None
        panel_tabs=None
        def is_active():
            return active
        async def resident_loop():
            seen={}
            reason="poll"
            while active:
                try:
                    signal.refresh_pages(resident_watch_pages(context))
                    evidence={}
                    result=await sample_resident(context,path,account,is_active,seen,evidence)
                    if reason=="notification_navigation" and result and result[0]=="notification_state_unavailable":
                        await asyncio.sleep(1)
                        evidence={}
                        result=await sample_resident(context,path,account,is_active,seen,evidence)
                    if active and result is not None:
                        save_resident_status(path,account,result[0],reason,result[1],signal.signals,len(signal.sockets),evidence)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(signal.event.wait(),timeout=10)
                except asyncio.TimeoutError:
                    reason="poll"
                else:
                    signal.event.clear()
                    reason=signal.reason
                    # Page state often updates shortly after its own frame.
                    await asyncio.sleep(.6)
        # Restrict the source to native top-level first-party pages in this
        # account-owned context. Do not inspect arbitrary third-party responses.
        async def read(response,category):
            status=None
            try:
                status=response.status
                events=[]
                shape={}
                unread={}
                if type(status) is not int or not 100<=status<=599:
                    return
                if status!=200:
                    schema,count="rejected",None
                else:
                    size=await asyncio.wait_for(response.header_value("content-length"),timeout=2)
                    if size and size.isdecimal() and int(size)>MAX_BYTES:
                        schema,count="oversized",None
                    else:
                        raw=await asyncio.wait_for(response.body(),timeout=4)
                        if len(raw)>MAX_BYTES:
                            schema,count="oversized",None
                        else:
                            try:
                                payload=json.loads(raw)
                            except (ValueError,UnicodeError,RecursionError):
                                schema,count="invalid",None
                            else:
                                if platform=="douyin":
                                    schema,count,notices=douyin_description(payload)
                                    if category=="notifications" and notices:
                                        events=douyin_events(notices)
                                else:
                                    schema,count=describe(payload)
                                if platform=="xhs" and schema not in ("invalid","rejected","unknown"):
                                    events=xhs_events(category,payload)
                                elif platform=="douyin":
                                    shape=douyin_shape(payload)
                                    if category=="unread_count":
                                        unread=douyin_unread(payload)
                if active:
                    save_observation(path,platform,account,category,status,schema,count,events,shape)
                    if unread:
                        save_unread(path,account,unread,platform)
            except asyncio.TimeoutError:
                if active and type(status) is int and 100<=status<=599:
                    save_observation(path,platform,account,category,status,"read_timeout",None)
            except Exception:
                if active and type(status) is int and 100<=status<=599:
                    save_observation(path,platform,account,category,status,"read_error",None)

        def failed_request(request):
            try:
                if (not active or platform!="douyin" or classify(platform,request.url)!="notifications"
                        or request.method!="GET" or request.resource_type not in ("fetch","xhr")):
                    return
                frame=request.frame
                if frame!=frame.page.main_frame or id(frame.page) in douyin_panel.AUTO_PAGES:
                    return
                page=urlsplit(frame.url)
                if page.scheme=="https" and page.netloc==PAGE_HOSTS[platform]:
                    save_douyin_failure(path,account)
            except Exception:
                pass

        def receive(response):
            try:
                category=classify(platform,response.url)
                if not active or category is None:
                    return
                req=response.request
                if req.method!="GET" or req.resource_type not in ("fetch","xhr"):
                    return
                frame=req.frame
                if frame!=frame.page.main_frame or id(frame.page) in douyin_panel.AUTO_PAGES or (platform=="xhs" and frame.page in XHS_AUTOMATED_PAGES):
                    return
                page=urlsplit(frame.url)
                if page.scheme!="https" or page.netloc!=PAGE_HOSTS[platform]:
                    return
                # Avoid reading response bodies entirely when disabled.
                if not capture_enabled(path):
                    return
                if panel_wake is not None and category=="notifications":
                    panel_wake.set()
                # Do not let bursts of count polling occupy the last body
                # reader. A detail response may only be emitted once.
                if platform=="douyin" and category=="unread_count" and len(pending)>=MAX_PENDING-1:
                    return
                if len(pending)>=MAX_PENDING:
                    # Bound diagnostic writes under a burst of responses.
                    now=time.monotonic()
                    status=response.status
                    if type(status) is int and 100<=status<=599 and now-last_overflow.get(category,-60)>=30:
                        if save_observation(path,platform,account,category,status,"backlog",None):
                            last_overflow[category]=now
                    return
                task=asyncio.create_task(read(response,category))
                pending.add(task)
                task.add_done_callback(pending.discard)
            except Exception:
                return

        def close(*_):
            nonlocal active
            active=False
            for task in tuple(pending):
                task.cancel()
            pending.clear()
            if resident_task is not None:
                resident_task.cancel()
            if signal is not None:
                signal.remove(context,"page",signal.opened)
                signal.close()
            if platform=="douyin":
                if panel_tabs is not None:panel_tabs.close()
                ResidentSignal.remove(context,"requestfailed",failed_request)
            for event,handler in (("response",receive),("close",close)):
                try:
                    context.remove_listener(event,handler)
                except Exception:
                    pass
        context.on("response",receive)
        context.on("close",close)
        _contexts[context]=(identity_key,close)
        if platform=="douyin":
            context.on("requestfailed",failed_request)
            if hasattr(context,"pages"):
                loop=asyncio.get_running_loop()
                panel_wake=asyncio.Event()
                panel_tabs=douyin_panel.new_tab_wake(context,path,is_active,panel_wake)
                resident_task=loop.create_task(douyin_panel.observe(context,path,account,is_active,panel_wake,panel_tabs))
        if platform=="xhs":
            signal=ResidentSignal(path,is_active)
            context.on("page",signal.opened)
            signal.refresh_pages(resident_watch_pages(context))
            resident_task=asyncio.create_task(resident_loop())
    except Exception:
        # Diagnostic observer failure never affects the platform workflow.
        return

def transform(raw):
    from .xhs_window import WINDOW_EDITS,TASK_TAB_EDITS
    return transform_staged(raw,SHA,(EDITS,RESIDENT_EDITS,WINDOW_EDITS,TASK_TAB_EDITS),PATH)

def repair(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    return replace_source(target,raw,changed) if status=="applied" else status
