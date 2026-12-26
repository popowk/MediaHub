"""Read only visible creator controls and the list responses they generate.

No guessed endpoints, public-site fallback, synthetic identities or writes.
The manager has already verified both the current account and the work.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit

from .ks_creator_works import _PHOTO_KEYS, _PHOTO_NODES, _live_number, _work_seconds


_ENTRY=r"""ids=>{
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible'
        && !e.closest('form,dialog,[role=dialog],[disabled],[aria-disabled=true],[aria-hidden=true],[contenteditable=true]');
    const attrs=['data-photo-id','data-work-id','data-video-id','data-row-key','data-photo-eid'];
    const keys=['photoId','photo_id','encryptedPhotoId','photoEid','workId','work_id','videoId'];
    const selected=new Set(), menus=new Set();
    const controls='a,button,[role=button],[role=menuitem],.el-menu-item,.ant-menu-item,[data-action="comment"]';
    for(const e of [...document.querySelectorAll(controls)].slice(0,2500)){
        if(!visible(e) || e.parentElement?.closest('button,[role=button],a') || e.querySelector('a,button,input'))continue;
        const label=(e.getAttribute('aria-label')||e.title||e.innerText||'').replace(/\s/g,'');
        if(!/^(?:查看评论|评论管理|作品评论|全部评论|评论)(?:[（(]?\d+[）)]?)?$/.test(label))continue;
        const a=e.closest('a');
        if(a && (a.origin!=='https://cp.kuaishou.com' || !/comment/i.test(a.pathname+a.hash)
            || /reply|send|create|delete|remove|publish/i.test(a.pathname+a.hash) ||
            a.hasAttribute('download') || (a.target && a.target!=='_self')))continue;
        const evidence=new Set();
        if(a)for(const key of keys)for(const v of new URL(a.href).searchParams.getAll(key))evidence.add(v);
        const row=e.closest('tr,[role=row],li,.el-table__row,.ant-table-row,[data-photo-id],[data-work-id],[data-video-id],[data-row-key],[data-photo-eid]');
        for(const node of [e,row])if(node)for(const k of attrs)if(node.hasAttribute(k))evidence.add(node.getAttribute(k));
        if(evidence.size && [...evidence].every(x=>ids.includes(x)))selected.add(e);
        else if(!evidence.size && /^(?:评论管理|作品评论)$/.test(label) &&
             (a || e.closest('nav,aside,[role=menu]')))menus.add(e);
    }
    return selected.size===1?[...selected][0]:!selected.size && menus.size===1?[...menus][0]:null;
}"""


_NEXT=r"""()=>{
    const options=[...document.querySelectorAll('button[aria-label="下一页"],button[title="下一页"],button.btn-next,.ant-pagination-next button')]
        .filter(e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible'
            && !e.closest('a,form,[disabled],[aria-disabled=true],[aria-hidden=true],.disabled,.is-disabled,.ant-pagination-disabled')
            && (e.closest('[data-comment-list],.comment-list,.comment-manage') ||
                (/comment/i.test(location.pathname+location.hash) && document.body.innerText.includes('评论管理'))));
    return options.length===1?options[0]:null;
}"""


def _origin(url):
    try:
        u=urlsplit(url)
        return u if u.scheme=="https" and u.netloc=="cp.kuaishou.com" else None
    except ValueError:
        return None


def _response(response):
    u=_origin(response.url)
    return bool(u and u.path.startswith(("/rest/","/api/")) and
                re.search("comment",u.path,re.I) and
                re.search(r"(list|query|page|feed|/comments?/?$)",u.path,re.I) and
                not re.search(r"(send|delete|remove|publish|create|like|block|report|search|recommend)",u.path,re.I)
                and response.request.method in ("GET","POST") and response.request.resource_type in ("xhr","fetch"))


def _ids(obj):
    """Use photo identifiers only. authorId/userId may be the commenter."""
    result=set()
    for node in [obj]+[obj[k] for k in _PHOTO_NODES if isinstance(obj.get(k),dict)]:
        for key in _PHOTO_KEYS+("videoId","video_id"):
            if key in node:
                values=node[key] if isinstance(node[key],list) else [node[key]]
                result.update(str(v) for v in values)
        if node is not obj and "id" in node:
            result.add(str(node["id"]))
    return result


def _one(obj,names):
    if any(k in obj and obj[k] is not None and type(obj[k]) not in (int,str) for k in names):
        return None
    found={str(obj[k]) for k in names if k in obj and obj[k] not in (None,"","0",0)}
    if len(found)==1 and re.fullmatch(r"[\w-]{1,96}",next(iter(found)),re.ASCII):
        return next(iter(found))
    return None if found else ""


def _record(row,root=""):
    cid=_one(row,("comment_id","commentId","commentIdStr","id"))
    parent=_one(row,("replyToCommentId","reply_to","parentCommentId","rootCommentId","parent_id"))
    body=row.get("content") or row.get("text") or row.get("commentContent")
    stamp=_work_seconds(row.get("timestamp") or row.get("createTime") or row.get("create_time"))
    if (not cid or parent is None or cid in (parent,root) or root and parent and root!=parent
            or not isinstance(body,str) or not body.strip() or not stamp or stamp>time.time()+300):
        return None
    user=next((row[k] for k in ("author","user","userInfo","authorInfo") if isinstance(row.get(k),dict)),{})
    name=next((d[k] for d in (row,user) for k in ("authorName","author_name","userName","nickname","name")
               if isinstance(d.get(k),str) and d[k].strip()),"")
    likes=next((int(row[k]) for k in ("likedCount","realLikedCount","likeCount","like_count")
                if re.fullmatch("[0-9]{1,15}",str(row.get(k)))),0)
    return dict(comment_id=cid,text=body.strip(),user_nickname=name.strip(),like_count=likes,
                create_time=stamp,reply_to=parent or root)


def parse_page(payload,requested,aliases,expected,*,prior=None):
    """Never use a work counter as proof of a readable or empty comment list."""
    if not isinstance(payload,dict) or requested-aliases:
        return [],"ks_comments_scope"
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return [],"ks_comments_shape"
    statuses=[str(node[k]) in ok for node in (payload,data) for k,ok in
              (("result",("1",)),("code",("0",)),("success",("True",))) if k in node]
    if not statuses or not all(statuses):
        return [],"ks_comments_response"
    envelope=_ids(payload)|_ids(data)
    if envelope-aliases:
        return [],"ks_comments_scope"
    lists=[data[k] for k in ("commentList","comments","list","items","records","rootComments","rootCommentsV2")
           if isinstance(data.get(k),list)]
    if len(lists)!=1 or len(lists[0])>500:
        return [],"ks_comments_shape"
    scoped=bool(requested or envelope)
    rows=dict(prior or {})
    incomplete=False
    for entry in lists[0]:
        if not isinstance(entry,dict):
            incomplete=True
            continue
        row=entry["comment"] if isinstance(entry.get("comment"),dict) else entry
        ids=_ids(entry)|_ids(row)
        if ids-aliases:
            if scoped or ids & aliases:
                return [],"ks_comments_scope"
            continue
        if not scoped and not ids:
            continue
        record=_record(row)
        if not record:
            incomplete=True
            continue
        cid=record["comment_id"]
        if rows.setdefault(cid,record)!=record:
            return [],"ks_comments_scope"
        children=next((d[k] for d in (row,entry) for k in
                       ("subCommentsV2","subComments","subComment","replies","replyList")
                       if isinstance(d.get(k),list)),[])
        seen=set()
        for child in children[:100]:
            if not isinstance(child,dict) or _ids(child)-aliases:
                incomplete=True
                continue
            reply=_record(child,cid)
            if not reply:
                incomplete=True
                continue
            key=reply["comment_id"]
            if rows.setdefault(key,reply)!=reply:
                return [],"ks_comments_scope"
            seen.add(key)
        incomplete |= len(children)>len(seen) or any(
            int(row[k])>len(seen) for k in ("subCommentCount","replyCount","subCommentsCount")
            if re.fullmatch("[0-9]{1,12}",str(row.get(k))))
    more=any(str(d.get(k,"")).lower() in ("1","true")
             for d in (data,payload) for k in ("hasMore","has_more","hasNext"))
    totals=[int(data[k]) for k in ("total","totalCount","commentCount")
            if scoped and re.fullmatch("[0-9]{1,12}",str(data.get(k)))]
    terminal=not more and any(str(data.get(k,"")).lower() in ("0","false")
                              for k in ("hasMore","has_more","hasNext"))
    if not rows:
        if scoped and not lists[0] and expected==0 and totals and max(totals)==0 and terminal:
            return [],""
        return [],"ks_comments_shape" if scoped else "ks_comments_scope"
    complete=(scoped and not incomplete and not more and len(rows)>=max([expected or 0,*totals])
              and (expected or totals or terminal))
    return list(rows.values()),"" if complete else "ks_comments_partial"


async def read_manager_comments(page,binding,aliases,expected):
    queue=asyncio.Queue(maxsize=12)
    received=0

    def capture(response):
        if _response(response) and not queue.full():
            queue.put_nowait(response)

    async def check():
        u=_origin(page.url)
        if not u or "login" in u.path or await _live_number(page)!=binding:
            return "ks_comments_login"
        if await page.get_by_text(re.compile(r"^(安全验证|请完成验证|操作频繁|滑动验证)")).first.is_visible():
            return "ks_comments_hold"
        return ""

    async def creator_only(route):
        if route.request.is_navigation_request() and not _origin(route.request.url):
            await route.abort()
        else:
            await route.fallback()

    async def read():
        nonlocal received
        if error:=await check():
            return [],error
        handle=await page.evaluate_handle(_ENTRY,sorted(aliases))
        node=handle.as_element()
        if node is None:
            return [],"ks_comments_entry"
        await page.route("**/*",creator_only)
        page.on("response",capture)
        await node.click(timeout=2400)
        reason="ks_comments_response"
        combined={}
        advanced=0
        gap=False
        for _ in range(12):
            try:
                response=await asyncio.wait_for(queue.get(),timeout=5 if not received else 1.2)
            except asyncio.TimeoutError:
                break
            received+=1
            if response.status in (403,429,461,471):
                return [],"ks_comments_hold"
            if response.status==401:
                return [],"ks_comments_login"
            if response.status!=200 or not _origin(response.request.url):
                continue
            request=response.request
            target=_ids(parse_qs(urlsplit(request.url).query,keep_blank_values=True))
            if request.method=="POST" and request.post_data is not None:
                try:
                    body=request.post_data_json
                except Exception:
                    continue
                if not isinstance(body,dict):
                    continue
                target.update(_ids(body))
                for k in ("params","data","filter"):
                    if isinstance(body.get(k),dict):
                        target.update(_ids(body[k]))
            if target-aliases:
                reason="ks_comments_scope"
                continue
            try:
                payload=await response.json()
            except Exception:
                continue
            page_rows,reason=parse_page(payload,target,aliases,expected,prior=combined)
            if reason and not page_rows:
                if combined and reason=="ks_comments_scope":
                    return [],reason
                continue
            if error:=await check():
                return [],error
            previous=len(combined)
            combined={r["comment_id"]:r for r in page_rows}
            if not reason and not gap:
                return page_rows,""
            data=payload.get("data",payload)
            more=any(str(d.get(k,"")).lower() in ("1","true")
                     for d in (data,payload) for k in ("hasMore","has_more","hasNext"))
            # Do not repeatedly load a global inbox to hunt for an old work.
            # Only paginate an explicitly scoped native comment list.
            if not (target or _ids(payload) or _ids(data)):
                gap=True
            if not queue.empty():
                continue
            if not more or gap or advanced>=2 or len(combined)<=previous:
                break
            handle=await page.evaluate_handle(_NEXT)
            button=handle.as_element()
            if button is None:
                break
            advanced+=1
            await button.click(timeout=2000)
        if error:=await check():
            return [],error
        return (list(combined.values()),"ks_comments_partial") if combined else ([],reason)

    reason="ks_comments_response"
    rows=[]
    try:
        rows,reason=await asyncio.wait_for(read(),timeout=12)
    except Exception:
        return [],reason
    finally:
        try:
            page.remove_listener("response",capture)
            await page.unroute("**/*",creator_only)
        except Exception:
            pass
        logging.getLogger(__name__).info("KS creator comments responses=%d verified=%d state=%s",
                                         received,len(rows),reason or "complete")
    return rows,reason
