"""Read only visible creator controls and the list responses they generate.

No guessed endpoints, public-site fallback, synthetic identities or writes.
The manager has already verified both the current account and the work.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from .ks_creator_works import _PHOTO_KEYS, _PHOTO_NODES, _ROW_REFS, _live_number, _reservation_evidence, _work_seconds


_ENTRY=r"""input=>{
    const {ids,cover='',title='',mode='best',measure=false}=Array.isArray(input)?{ids:input}:input;
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible'
        && !e.closest('form,dialog,[role=dialog],[disabled],[aria-disabled=true],[aria-hidden=true],[contenteditable=true]');
    const attrs=['data-photo-id','data-photoid','data-work-id','data-video-id','data-row-key',
        'data-photo-eid','data-photo-id-str','data-encrypted-photo-id','data-photo-identifier'];
    const idSelector=attrs.map(k=>'['+k+']').join(',');
    const rowSelector='tr,[role=row],[role=listitem],.el-table__row,.ant-table-row,.photo-item,.work-item,.video-item,.article-item,.work-card,.photo-card,.article-card,.video-card,.ant-list-item,.ks-list-item,.workItem,.videoItem,.articleItem,.photoItem,article';
    const keys=['photoId','photoID','photo_id','encryptedPhotoId','encrypted_photo_id','photoEid',
        'photo_eid','photoIdStr','photo_id_str','workId','work_id','videoId','video_id'];
    const controls='a,button,[role=button],[role=menuitem],.el-menu-item,.ant-menu-item,.ks-menu-item,'+
        '[data-action="comment"],[aria-label*="评论"],[title*="评论"],[class*="comment"],[class*="Comment"],nav span,aside span,[role=menu] span';
    const navSelector='nav,aside,[role=navigation],[role=menu],.el-menu,.ant-menu,.ks-menu,[class*="sidebar" i],[class*="side-bar" i],[class*="sider" i],[class*="side-menu" i],[class*="left-menu" i],[class*="leftMenu" i],[class*="sideMenu" i]';
    const selected=new Set(), menus=new Set(), expand=new Set(), hover=new Set();
    const clickable='button,a,[role=button],[role=menuitem],.el-menu-item,.ant-menu-item,.ks-menu-item,[data-action="comment"]';
    const text=v=>(v||'').trim().replace(/\s+/g,' ');
    const unsafe=/reply|send|delete|remove|publish|update|block|edit|toggle|disable|close|report|ban[-_]|setting|like|thumb|heart|share|forward|pin[-_]|favorite|collect|switch|compose|restrict|upload|stick|download|follow/i;
    let observed=0, identified=0, conflicts=0, labels=0, counters=0, blocked=0;
    const read=(node,out)=>{
        for(const key of attrs)if(node.getAttribute(key))out.add(node.getAttribute(key));
        if(!node.matches('a[href]'))return;
        let u;
        try {u=new URL(node.getAttribute('href'),document.baseURI);}catch(_){return;}
        if(u.origin!=='https://cp.kuaishou.com'||u.username||u.password)return;
        const parts=[u.searchParams];
        if(u.hash.startsWith('#/') && u.hash.includes('?'))parts.push(new URLSearchParams(u.hash.slice(u.hash.indexOf('?')+1)));
        for(const query of parts)for(const k of keys)for(const v of query.getAll(k))if(v)out.add(v);
    };
    const knownRow=row=>row && !row.querySelector(rowSelector) && !row.closest(navSelector);
    // CSS cards can use a background or video poster and split the
    // caption into tags. Keep the full URL (including its query) and
    // exact normalized title from the same verified manager response.
    const probed=new Map();
    let covered=0,titled=0,paired=0;
    const exactPair=row=>{
        if(!row||!cover||!title)return false;
        if(probed.has(row))return probed.get(row);
        const sources=row.querySelectorAll('img,video[poster],[data-src],[data-original],[data-cover],[class*="cover" i],[class*="thumb" i],[style*="background"]');
        const labels=row.querySelectorAll('[title],[aria-label],span,p,td,div,[class*="title"],[class*="caption"]');
        if(sources.length>16 || labels.length>150)return false;
        const art=[...sources].some(img=>
            [img.src,img.currentSrc,img.poster,img.dataset.src,img.dataset.original,img.dataset.cover].includes(cover) ||
            getComputedStyle(img).backgroundImage==='url("'+cover+'")');
        const caption=[...labels].some(t=>visible(t) &&
            [t.getAttribute('title'),t.getAttribute('aria-label'),t.innerText].some(v=>text(v)===text(title)));
        if(art)covered++;
        if(caption)titled++;
        if(art && caption)paired++;
        probed.set(row,art && caption);
        return art && caption;
    };
    const inspectRow=(row,evidence)=>{
        const markers=row.querySelectorAll(idSelector+',a[href]');
        if(markers.length>50 || row.querySelector(rowSelector) || (row.matches('li') && row.querySelector('li')))return false;
        read(row,evidence);
        for(const sibling of markers)read(sibling,evidence);
        return true;
    };
    const candidates=new Set([...document.querySelectorAll(controls)].slice(0,3000));
    let mentions=0,rows=0,linked=0;
    // A CSS menu can have no button role. Inspect short, exact labels,
    // never arbitrary substrings in descriptions or comments.
    const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
    for(let i=0,n;i<5000 && (n=walker.nextNode());i++){
        const el=n.parentElement;
        if(!el || n.length>36 || !/评论|互动管理|粉丝互动/.test(n.nodeValue) ||
                !el.matches('span,div,li,p,strong,em,b,i'))continue;
        if(visible(el))mentions++;
        const owner=el.closest(clickable);
        if(owner)candidates.add(owner);
        else if(el.closest(navSelector) || el.closest(rowSelector+','+idSelector+',li'))candidates.add(el);
    }
    for(const icon of [...document.querySelectorAll('i[class*="comment" i],svg[class*="comment" i],use[href*="comment" i]')].slice(0,120)){
        const owner=icon.closest(clickable)||icon.closest('svg')?.parentElement||icon.parentElement;
        if(owner)candidates.add(owner);
    }
    for(const e of candidates){
        if(!visible(e)||e.parentElement?.closest(clickable)||e.querySelector('a,button,input,textarea,select'))continue;
        const label=[e.getAttribute('aria-label'),e.getAttribute('title'),e.innerText].map(s=>text(s).replace(/\s/g,'')).filter(Boolean);
        const menu=e.closest(navSelector);
        const forbidden=/删除|回复|发送|关闭|屏蔽|置顶|精选|发布|设置|举报|禁止|管理权限|拉黑|隐藏|私信|点赞|分享|收藏/;
        if(label.some(s=>forbidden.test(s)) || unsafe.test(e.getAttribute('data-action')||''))continue;
        if(menu && label.length && label.every(s=>/^(互动管理|粉丝互动)$/.test(s)) &&
                e.matches('[aria-expanded=false]:is([aria-controls],[aria-haspopup=menu])') && !e.closest('a')){
            expand.add(e);
            continue;
        }
        const named=label.some(s=>/^(?:(?:查看评论|评论管理|作品评论|全部评论|评论详情|评论列表|评论数?|收到的评论)(?:[:：]?[（(]?\d+条?[）)]?)?|\d+条评论)$/.test(s));
        const numeric=label.length && label.every(s=>/^\d+$/.test(s)) &&
            (/comment[-_ ]?(?:num|count|btn|link)/i.test(e.getAttribute("class")||'') ||
             !!e.querySelector('i[class*="comment" i],svg[class*="comment" i],use[href*="comment" i]'));
        if(!named && !numeric)continue;
        if(named)labels++;
        if(numeric)counters++;
        const action=[e.getAttribute("data-action"),e.getAttribute("class"),e.id,
            ...[...e.querySelectorAll('i,svg,use')].slice(0,8).map(v=>[v.getAttribute('class'),v.getAttribute('href')].join(" "))].join(" ");
        const container=e.closest('[data-action],[aria-pressed],[aria-checked],[role=switch],[role=checkbox]');
        if(container && (container.matches('[aria-pressed],[aria-checked],[role=switch],[role=checkbox]') ||
            !/^(?:comment|view[-_]?comments?|comments?[-_]?(?:list|detail|count|manage))$/i.test(container.getAttribute('data-action')||'')))continue;
        if(unsafe.test(action) ||
            (!e.matches(clickable) && getComputedStyle(e).cursor!=='pointer')){blocked++;continue;}
        if(!e.matches(clickable)){
            if(e.querySelector(clickable) || e.closest('[class*="caption" i],[class*="description" i],[class*="work-title" i]'))continue;
            let ambiguous=false;
            for(let p=e.parentElement;p && !p.matches(rowSelector+','+idSelector+','+navSelector);p=p.parentElement){
                if(unsafe.test([p.id,p.getAttribute("class"),p.getAttribute("data-action")].join(" ")) ||
                    forbidden.test(p.getAttribute("aria-label")||p.title||'') ||
                    (p.innerText?.length<36 && forbidden.test(p.innerText))){ambiguous=true;break;}
            }
            if(ambiguous)continue;
        }
        const a=e.closest('a'), inert=a && ['','#'].includes((a.getAttribute('href')||'').trim());
        if(a && (a.hasAttribute('download') || a.target && a.target!=='_self' || (!inert &&
            (a.origin!=='https://cp.kuaishou.com' || a.username || a.password || !/comment/i.test(a.pathname+a.hash)
             || unsafe.test(a.pathname+a.search+a.hash) || /create/i.test(a.pathname+a.search+a.hash)))))continue;
        observed++;
        const scope=e.closest(rowSelector)||e.closest(idSelector)||(!menu && e.closest('li'));
        const evidence=new Set();
        read(e,evidence);
        if(scope && !inspectRow(scope,evidence))continue;
        if(scope?.parentElement?.closest(idSelector+','+rowSelector))continue;
        const exact=exactPair(scope);
        if(evidence.size && ![...evidence].every(id=>ids.includes(id))){conflicts++;continue;}
        if(evidence.size || exact){selected.add(e);identified++;}
        else if(!scope && !inert && (a||menu) &&
                (label.some(s=>/^(评论管理|作品评论|收到的评论|评论列表)$/.test(s)) ||
                 (menu && label.every(s=>s==='评论') && (a || e.matches('[role=menuitem]')))))menus.add(e);
    }
    // Hover only a unique, verified work, never a link. Some managers
    // mount row actions lazily, so check identity again after the hover.
    if(!selected.size && !menus.size && !expand.size){
        for(const row of [...document.querySelectorAll(rowSelector+','+idSelector+',li')].slice(0,300)){
            if(!knownRow(row)||!visible(row)||row.closest('a,button')||row.parentElement?.closest(rowSelector+','+idSelector))continue;
            if(row.matches('li') && (row.closest('[role=menuitem]') || row.querySelector('li')))continue;
            rows++;
            const idsInRow=new Set();
            if(!inspectRow(row,idsInRow))continue;
            if(idsInRow.size)linked++;
            if(idsInRow.size?[...idsInRow].every(id=>ids.includes(id)):exactPair(row))hover.add(row);
        }
    }
    const options={work:selected,menu:menus,expand,hover};
    const pool=mode==='best'?(selected.size?selected:menus):options[mode];
    if(measure)return {work:selected.size,menu:menus.size,expand:expand.size,hover:hover.size,observed,identified,conflicts,labels,counters,blocked,
        rows,linked,mentions,covered,titled,paired,pairInput:Number(!!(cover && title))};
    return pool.size===1?[...pool][0]:null;
}"""


async def _locate(page,evidence,stats,*,expand=False):
    """Accept one visible CP frame and one exact control across all candidates."""
    frames=[page]
    for frame in page.frames:
        if frame==page.main_frame or not _origin(frame.url) or frame.parent_frame!=page.main_frame:
            continue
        if len(frames)>=8:
            return None
        owner=await frame.frame_element()
        if await owner.is_visible():
            frames.append(frame)
    stats["frames"]=len(frames)
    counts=[]
    for frame in frames:
        counts.append(await frame.evaluate(_ENTRY,dict(evidence,measure=True)))
    for key in ("work","menu","expand","hover","observed","conflicts","labels","counters","blocked",
                "rows","linked","mentions","covered","titled","paired","pairInput"):
        stats[key]=sum(c.get(key,0) for c in counts)
    for kind in ("work","menu","expand","hover"):
        if not stats[kind]:
            continue
        if stats[kind]!=1 or (kind in ("expand","hover") and not expand):
            return None
        frame=next(f for f,c in zip(frames,counts) if c[kind])
        if not _origin(frame.url):
            return None
        # Repeat all identity checks in the live DOM, pin the exact element.
        handle=await frame.evaluate_handle(_ENTRY,dict(evidence,mode=kind))
        node=handle.as_element()
        if node is not None:
            return frame,node,kind
        return None
    return None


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


def _response(response,*,replies=False):
    u=_origin(response.url)
    return bool(u and u.path.startswith(("/rest/","/api/")) and
                (re.search("comment",u.path,re.I) or replies and
                 re.search(r"/repl(?:y|ies)[/_-]?(?:list|query|page|feed)/?$",u.path,re.I)) and
                re.search(r"(list|query|page|feed|/comments?/?$)",u.path,re.I) and
                not re.search(r"(send|delete|remove|publish|create|like|block|report|search|recommend)",u.path,re.I)
                and response.request.method in ("GET","POST") and response.request.resource_type in ("xhr","fetch"))


def _ids(obj,*,response=False):
    """Ignore absent optional IDs only in responses. Requests fail closed."""
    def present(v):
        return not response or not (v is None or type(v) in (str,int) and v in ("","0",0))
    result=set()
    for node in [obj]+[obj[k] for k in _PHOTO_NODES if isinstance(obj.get(k),dict)]:
        for key in _PHOTO_KEYS+("videoId","video_id"):
            if key in node:
                values=node[key] if isinstance(node[key],list) else [node[key]]
                result.update(str(v) for v in values if present(v))
        if node is not obj and "id" in node and present(node["id"]):
            result.add(str(node["id"]))
    return result


def _paired_ids(node,aliases,reserved):
    """A CP object may carry both a public ID and an internal decimal ID.

    Only an explicit same-object pair anchored by a manager ID is proof.
    A request next to an unrelated response ID does not establish a link.
    """
    public={str(node[k]) for k in ("encryptedPhotoId","encrypted_photo_id","photoEid","photo_eid",
                                  "photoIdStr","photo_id_str","photoId","photo_id")
            if isinstance(node.get(k),str) and re.fullmatch(r"3[xX][a-zA-Z0-9_-]{13}",node[k])}
    numbers={str(node[k]) for k in ("photoId","photo_id","photoID","photoIdStr","photo_id_str")
             if type(node.get(k)) in (str,int) and re.fullmatch(r"[1-9][0-9]{8,19}",str(node[k]))}
    pair=public|numbers
    if (len(public)==len(numbers)==1 and aliases<=pair and aliases & pair and
            not (pair-aliases) & reserved):
        return pair
    return set()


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
    body=row.get("content") or row.get("text") or row.get("commentContent") or row.get("commentText")
    stamp=_work_seconds(row.get("timestamp") or row.get("createTime") or row.get("create_time")
                        or row.get("commentTimestamp") or row.get("commentTime"))
    if (not cid or parent is None or cid in (parent,root) or root and parent and root!=parent
            or not isinstance(body,str) or not body.strip() or not stamp or stamp>time.time()+300):
        return None
    user=next((row[k] for k in ("author","user","userInfo","authorInfo") if isinstance(row.get(k),dict)),{})
    name=next((d[k] for d in (row,user) for k in ("authorName","author_name","userName","nickname","name","authorNickName","userNickName")
               if isinstance(d.get(k),str) and d[k].strip()),"")
    likes=next((int(row[k]) for k in ("likedCount","realLikedCount","likeCount","like_count")
                if re.fullmatch("[0-9]{1,15}",str(row.get(k)))),0)
    return dict(comment_id=cid,text=body.strip(),user_nickname=name.strip(),like_count=likes,
                create_time=stamp,reply_to=parent or root)


_COMMENT_LISTS=("commentList","comments","list","items","records","rootComments","rootCommentsV2")
_SCOPED_CHILD_LISTS=("subCommentList","subCommentListV2","subCommentV2List","replyCommentList",
                     "replyComments","childComments","childCommentList")
_CHILD_LISTS=("subCommentsV2","subComments","subComment","replies","replyList",*_SCOPED_CHILD_LISTS)
_CHILD_COUNTS=("subCommentCount","replyCount","subCommentsCount")


def _pending_cursor(data,payload):
    return any(str(obj[k]).strip().lower() not in ("","0","none","no_more")
               for obj in (data,payload) for k in ("pcursor","nextCursor","next_cursor") if k in obj)


def _comment_counts_only(payload):
    """A successful count-only response carries no list to verify."""
    if not isinstance(payload,dict):
        return False
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return False
    outcomes=[str(obj[k]) in ok for obj in (payload,data) for k,ok in
              (("result",("1",)),("code",("0",)),("success",("True",))) if k in obj]
    counts=("commentCount","rootCommentCount","replyCount","totalCommentCount")
    allowed=set(_PHOTO_KEYS)|set(counts)|{"total","totalCount","result","code","success"}
    return bool(outcomes and all(outcomes) and data.keys()<=allowed and
                any(k in data for k in counts) and
                all(re.fullmatch(r"[0-9]{1,12}",str(data[k])) for k in counts if k in data) and
                (data is payload or payload.keys()<={"result","code","success","data"}))


def parse_page(payload,requested,aliases,expected,*,prior=None,reserved=frozenset(),stats=None,verified_pair=None):
    """Never use a work counter as proof of a readable or empty comment list."""
    stats=stats if stats is not None else {}

    def reject(where,ids=()):
        stats["rejected"]=where
        stats["extraNumber"]=sum(1 for v in ids if v not in aliases and v.isdecimal())
        stats["extraText"]=sum(1 for v in ids if v not in aliases and not v.isdecimal())
        return [],"ks_comments_scope"

    if not isinstance(payload,dict) or requested-aliases:
        return reject("payload")
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return [],"ks_comments_shape"
    statuses=[str(node[k]) in ok for node in (payload,data) for k,ok in
              (("result",("1",)),("code",("0",)),("success",("True",))) if k in node]
    if not statuses or not all(statuses):
        return [],"ks_comments_response"
    envelope=_ids(payload,response=True)|_ids(data,response=True)
    lists=[data[k] for k in _COMMENT_LISTS if isinstance(data.get(k),list)]
    if len(lists)!=1 or len(lists[0])>500:
        return [],"ks_comments_shape"
    stats["listRows"]=len(lists[0])
    stats["numeric"]=int(any(v.isdecimal() for v in aliases))
    if requested and len(aliases)==1:
        # Learn only within this read, never for the account or another
        # work. Two different mappings invalidate the complete page.
        pairs=set()
        for obj in (payload,data,*lists[0]):
            if not isinstance(obj,dict):
                continue
            for node in [obj]+[obj[k] for k in (*_PHOTO_NODES,"comment") if isinstance(obj.get(k),dict)]:
                pairs.update(_paired_ids(node,aliases,reserved))
        if verified_pair and aliases<=verified_pair:
            pairs.update(verified_pair)
        if len(pairs)>2:
            return reject("conflicting_pairs",pairs)
        if pairs:
            aliases=aliases|pairs
            stats["pairedId"]=1
    if envelope-aliases:
        return reject("envelope",envelope)
    scoped=bool(requested or envelope)
    rows=dict(prior or {})
    incomplete=False
    for entry in lists[0]:
        if not isinstance(entry,dict):
            incomplete=True
            continue
        row=entry["comment"] if isinstance(entry.get("comment"),dict) else entry
        ids=_ids(entry,response=True)|_ids(row,response=True)
        if ids-aliases:
            if scoped or ids & aliases:
                return reject("row",ids)
            continue
        if not scoped and not ids:
            continue
        record=_record(row)
        if not record:
            incomplete=True
            continue
        cid=record["comment_id"]
        nodes=(row,) if row is entry else (row,entry)
        variants=[(k,d[k]) for d in nodes for k in _CHILD_LISTS if isinstance(d.get(k),list)]
        explicit=any(k in _SCOPED_CHILD_LISTS or any(isinstance(v,dict) and isinstance(v.get("comment"),dict)
                        for v in values[:100]) for k,values in variants)
        if explicit and (_restriction(payload,data,*nodes) or record["reply_to"] or
                         _one(entry,("id","commentId","comment_id","commentIdStr")) not in ("",cid) or
                         _one(entry,_REPLY_PARENTS)!=""):
            incomplete=True
            continue
        if rows.setdefault(cid,record)!=record:
            return reject("duplicate")
        children=variants[0][1] if variants else []
        if any(other!=children for _,other in variants[1:]):
            incomplete=True
            stats["childConflict"]=1
            continue
        counts={str(d[k]) for d in nodes for k in _CHILD_COUNTS if k in d}
        if explicit and children:
            stats["childListRows"]=len(children)
            # The dedicated reply list also occurs nested inside a root.
            # Never infer its parent from array position or the work counter.
            if len(counts)>1 or any(not re.fullmatch("[0-9]{1,12}",v) or int(v)<len(children) for v in counts):
                incomplete=True
                continue
        seen=set()
        for child in children[:100]:
            if not isinstance(child,dict) or _ids(child,response=True)-aliases:
                incomplete=True
                continue
            # CP may wrap the child just as it wraps the top-level comment.
            # Reject conflicting identifiers and hidden rows in either layer.
            native=child["comment"] if isinstance(child.get("comment"),dict) else child
            if explicit:
                refs=_ids(child,response=True)|_ids(native,response=True)
                parents={_one(o,_REPLY_PARENTS) for o in (child,native)}-{""}
                if not refs or refs-aliases or parents!={cid} or _restriction(child,native):
                    incomplete=True
                    continue
            reply=_record(native,cid)
            if (not reply or (explicit and reply["create_time"]<record["create_time"]) or
                    (native is not child and _one(child,("id","commentId","comment_id","commentIdStr"))
                     not in ("",reply["comment_id"]))):
                incomplete=True
                continue
            key=reply["comment_id"]
            if rows.setdefault(key,reply)!=reply:
                return reject("reply")
            seen.add(key)
        incomplete |= len(children)>len(seen) or any(
            int(v)>len(seen) for v in counts if re.fullmatch("[0-9]{1,12}",v))
    more=_pending_cursor(data,payload) or any(str(d.get(k,"")).lower() in ("1","true")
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
    if requested and verified_pair is not None and stats.get("pairedId"):
        verified_pair.update(aliases)
    return list(rows.values()),"" if complete else "ks_comments_partial"


def _picker_stamp(payload,params,stats=None):
    """Recognise a CP video chooser response. It is never a comment page.

    None means a different payload. False is a conflict, "" an unrelated
    list. A nonempty stamp certifies the exact work ID and unique title in
    this list. Keep minute precision unless CP actually supplies seconds.
    """
    if not isinstance(payload,dict):
        return None
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return None
    statuses=[str(node[k]) in ok for node in (payload,data) for k,ok in
              (("result",("1",)),("code",("0",)),("success",("True",))) if k in node]
    names=("photoList","photoInfoList","photos","videoList","works","worksList","list","items","records")
    lists=[data[k] for k in names if isinstance(data.get(k),list)]
    if not statuses or not all(statuses) or len(lists)!=1 or not 0<len(lists[0])<=200:
        return None
    ids=set(params["ids"])
    if (_ids(payload,response=True)|_ids(data,response=True))-ids:
        return None
    matches=[]
    ids_seen=titles_seen=0
    for row in lists[0]:
        if not isinstance(row,dict) or any(k in row for k in (
                "commentId","comment_id","comment","commentContent","content","text","comments")):
            return None
        nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
        refs=_ids(row,response=True)
        titles={re.sub(r"[\s\u200b-\u200d\ufeff]","",n[k]) for n in nodes
                for k in ("caption","photoCaption","photo_caption","title") if isinstance(n.get(k),str) and n[k].strip()}
        if not refs or not titles:
            return None
        same_title=params["caption"] in titles
        titles_seen+=int(same_title)
        if not refs & ids:
            if same_title and any(i.isdecimal()==j.isdecimal() for i in ids for j in refs):
                return False
            continue
        ids_seen+=1
        if refs-ids or titles!={params["caption"]}:
            return False
        if _reservation_evidence(nodes)[0] in ("scheduled","cancelled"):
            return False
        for keys in (("publishTime","publish_time","photoPublishTime","photo_publish_time","publishedAt","published_at",
                      "publishTimestamp","photoPublishTimestamp","publishTimeMs"),
                     ("createTime","photoCreateTime","photo_create_time","create_time","timestamp","photoTimestamp")):
            values={_work_seconds(n[k]) for n in nodes for k in keys if k in n}
            if values:
                break
        if not values:
            # A picker row may contain the photo ID and caption but no
            # timestamp. The visible card must still match the stored minute.
            matches.append(params["when"])
            continue
        if len(values)!=1 or None in values:
            return False
        stamp=values.pop()
        if stamp>time.time():
            return False
        label=datetime.fromtimestamp(stamp,timezone(timedelta(hours=8))).strftime("%Y-%m-%d%H:%M:%S")
        if not label.startswith(params["when"]):
            return False
        matches.append(params["when"] if params["when"] and label.endswith(":00") else label)
    if stats is not None:
        stats.update(listId=ids_seen,listTitle=titles_seen)
    if len(matches)>1 or titles_seen>1:
        return False
    return matches[0] if matches else ""


_MANAGE="https://cp.kuaishou.com/article/comment"
_PICK=r"""({caption,when,ids,mode,counters=[],listBound=false})=>{
    const clean=s=>(s||'').replace(/[\s\u200b-\u200d\ufeff]/g,'');
    const blocked='a,[href],form,[role=link],[disabled],[aria-disabled=true],[aria-hidden=true],[contenteditable=true],input,textarea,[download],[target]';
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible' &&
        !e.closest('[aria-hidden=true]');
    const labels=[...document.querySelectorAll('button,[role=button]')].filter(e=>visible(e) &&
        clean(e.innerText)==='选择视频' && !e.closest(blocked) && !e.querySelector(blocked));
    const open=labels.length===1?labels[0]:null;
    if(mode==='open')return open;
    const list=/作品列表共\d+个作品/.test(clean(document.body.innerText));
    if(!caption || (!when && mode!=='advance' && !(mode==='stamp' && listBound)) || (mode==='active' ? (!open || list) : !list))return null;
    const matches=new Set();
    const refsFor="""+_ROW_REFS+r""";
    const clock=/^\d{4}-\d\d-\d\d\d\d:\d\d(?::\d\d)?$/;
    const nodes=document.querySelectorAll('time,span,div,p,small,li,strong,label,td');
    const diag={dates:0,atTime:0,fullTitle:0,metrics:0,safe:0};
    if(nodes.length>6000)return null;
    if(mode==='advance'){
        // Only the chooser may scroll. Never advance a document or a
        // global comment list to hunt for an unverified work.
        const headers=[...document.querySelectorAll('div,span,header,h1,h2,h3,h4,p,strong,section')]
            .filter(n=>n.textContent.length<72 && visible(n) &&
                /^作品列表共[\d,]+个作品$/.test(clean(n.innerText)));
        const heads=headers.filter(h=>!headers.some(n=>h!==n && h.contains(n)));
        if(heads.length!==1)return 'heading';
        const dates=[...nodes].filter(n=>n.textContent.length<=48 && visible(n) &&
            clock.test(clean(n.innerText)) && ![...n.children].some(c=>clean(c.innerText)===clean(n.innerText)));
        for(let sheet=heads[0].parentElement,d=0;sheet && d<9;sheet=sheet.parentElement,d++){
            if(sheet===document.body || sheet===document.documentElement || sheet.contains(open) ||
                sheet.closest('form,nav,aside,[contenteditable=true]'))break;
            const stamps=dates.filter(n=>sheet.contains(n));
            if(stamps.length<2)continue;
            if(when && stamps.some(n=>clean(n.innerText).startsWith(when)))return 'present';
            const candidates=[];
            for(let n=stamps[0].parentElement;n && sheet.contains(n);n=n.parentElement){
                if(n.clientHeight>0 && n.scrollHeight>n.clientHeight+1 && stamps.every(s=>n.contains(s)) &&
                    /^(auto|scroll|overlay)$/.test(getComputedStyle(n).overflowY) &&
                    !n.matches('a,button,form,[role=button],[contenteditable=true]'))candidates.push(n);
            }
            if(candidates.length>1)return 'ambiguous';
            if(!candidates.length)continue;
            const box=candidates[0], before=box.scrollTop;
            if(box.scrollHeight-box.clientHeight<=before+1)return 'end';
            box.scrollTo({top:box.scrollHeight,behavior:'instant'});
            return box.scrollTop>before+1?'moved':'stalled';
        }
        return 'no_box';
    }
    for(const stamp of nodes){
        if(stamp.textContent.length>48 || !clock.test(clean(stamp.textContent)) || !visible(stamp))continue;
        const shown=clean(stamp.innerText);
        if(!clock.test(shown) || [...stamp.children].some(c=>clean(c.textContent)===shown))continue;
        if(stamp.parentElement && clock.test(clean(stamp.parentElement.textContent)) &&
           clean(stamp.parentElement.textContent)!==shown)continue;
        diag.dates++;
        if(!shown.startsWith(when))continue;
        diag.atTime++;
        let counted=false;
        // Only the isolated timestamp may select a video. Captions and
        // thumbnails are public navigation, never a selection control.
        for(let row=stamp.parentElement,d=0;row && row!==document.body && d<9;row=row.parentElement,d++){
            const raw=clean(row.innerText);
            if(raw.length>2500 || (raw.match(/\d{4}-\d\d-\d\d/g)||[]).length!==1 ||
               /预约发布|待发布|未通过|作品列表共|已取消/.test(raw))break;
            const before=raw.split(clean(stamp.innerText))[0].replace(/^(?:\d{1,2}:)?\d\d:\d\d/,'');
            if(before!==caption)continue;
            if(!counted){diag.fullTitle++;counted=true;}
            const refs=refsFor(row);
            if(refs.some(id=>!ids.includes(id)))return null;
            if(mode!=='active'){
                if(when.length===15 && !refs.length && !listBound){
                    // Without an exact picker ID + caption, still require
                    // three independent counters on the same visible card.
                    if(counters.length!==3 || !counters[0])continue;
                    const seen=[], walk=document.createTreeWalker(row,NodeFilter.SHOW_TEXT);
                    for(let n;(n=walk.nextNode());){
                        if(!(stamp.compareDocumentPosition(n)&Node.DOCUMENT_POSITION_FOLLOWING))continue;
                        const value=clean(n.nodeValue).replace(/^(?:播放量?|点赞数?|评论数?)[：:]?/,'').replace(/,/g,'');
                        if(/^\d{1,15}$/.test(value) && visible(n.parentElement))seen.push(value);
                    }
                    if(seen.length<3)continue;
                    if(seen.length!==3 || counters[0]!==seen[0] ||
                       seen.slice(1).sort().join('/')!==counters.slice(1).sort().join('/'))return null;
                }
                diag.metrics++;
                // Some picker rows split the clock across plain spans.
                // Never follow a link or a nested action inside the stamp.
                const actions=blocked+',button,[role=button],[data-action]';
                if(stamp.closest(actions) || stamp.querySelector(actions+',[onclick],[tabindex]') ||
                   stamp.querySelector(':not(span,time,small,strong,b,em,br)') ||
                   getComputedStyle(stamp).cursor!=='pointer')return null;
                diag.safe++;
                let sheet=row.parentElement;
                while(sheet && sheet!==document.body && !/作品列表共\d+个作品/.test(clean(sheet.innerText)))
                    sheet=sheet.parentElement;
                if(!sheet || sheet===document.body || sheet.contains(open))return null;
            }
            matches.add(stamp);
            break;
        }
    }
    if(mode==='diagnose')return diag;
    if(mode==='stamp')return matches.size===1 && diag.fullTitle===1 ? clean([...matches][0].innerText):null;
    if(listBound && mode==='row' && diag.atTime!==1)return null;
    return matches.size===1?[...matches][0]:null;
}"""


_VISIBLE_COMMENTS=r"""({params,items,number,measure=false,replyPanel=null})=>{
    // The chooser must have closed on this exact CP work. Do not treat
    // a selected row, an account-wide list or a matching count as proof.
    const selected=("""+_PICK+r""")({...params,mode:'active'});
    if(!selected)return -1;
    const workRefs="""+_ROW_REFS+r""";
    const clean=v=>(v||'').trim().replace(/[\s\u200b\ufeff]+/g,' ');
    const hidden='nav,aside,dialog,form,header,button,a[href],textarea,input,[contenteditable=true],'+
        '[aria-hidden=true],[hidden],[inert],[role=dialog],[role=listbox]';
    const visible=n=>n.getClientRects().length && !n.closest(hidden) &&
        getComputedStyle(n).visibility==='visible' && getComputedStyle(n).opacity!=='0';
    const keys=['data-comment-id','data-commentid','data-comment-id-str','data-comment_id','data-cid'];
    const key=keys.map(k=>'['+k+']').join(',');
    const hasId=(n,id)=>keys.some(k=>n.getAttribute(k)===id);
    let scope=document;
    if(replyPanel){
        const panels=document.querySelectorAll('#'+CSS.escape(replyPanel.id));
        if(panels.length!==1 || !visible(panels[0]))return -1;
        const row=panels[0].parentElement?.closest(key);
        const roots=row?keys.filter(k=>row.hasAttribute(k)).map(k=>row.getAttribute(k)):[];
        if(!roots.length || roots.some(v=>!v || v!==replyPanel.root) ||
           workRefs(row).some(v=>v!==number && !params.ids.includes(v)))return -1;
        scope=panels[0];
    }
    const nodes=scope.querySelectorAll('li,tr,td,p,pre,span,div,section,article,strong,b,em,[data-comment-id],[data-commentid],[data-comment-id-str],[data-comment_id],[data-cid]');
    if(nodes.length>9000)return -2;
    const texts=new Map(), used=new Set(), leaves=new Map();
    const counts={repeated:0,emojiRows:0,inlineActions:0,missingWithId:0,missingWithToken:0};
    // Positions stay in this one evaluation. Never log comment IDs or text.
    const positions=[],corroborated=[];
    let absent=false;
    const finish=issue=>measure?{matched:used.size,issue,positions,corroborated,...counts}:used.size;
    // innerText drops inline emoji. Reconstruct only short visible fragments
    // with an exact platform token. Never substitute arbitrary image alt text.
    const inline=n=>{
        const out=[];
        let count=0,emojis=0;
        const marker='[class*="emoji" i],[class*="emoticon" i],[data-emoji]';
        const token=/^(?:\[[^\s[\]]{1,18}\]|\p{Regional_Indicator}{2}|\p{Extended_Pictographic}\uFE0F?\p{Emoji_Modifier}?(?:\u200D\p{Extended_Pictographic}\uFE0F?\p{Emoji_Modifier}?){0,6})$/u;
        const visit=(p,depth)=>{
            if(++count>48 || depth>5)return false;
            if(p.nodeType===Node.TEXT_NODE){out.push(p.data);return true;}
            if(p.nodeType!==Node.ELEMENT_NODE || !visible(p))return false;
            if(p.tagName==='IMG'){
                if(!p.matches(marker) && !p.parentElement?.matches('span:is('+marker+'),i:is('+marker+')'))return false;
                const labels=[p.alt,p.title,p.dataset.emoji].filter(v=>token.test(v||''));
                if(!labels.length || new Set(labels).size!==1)return false;
                out.push(labels[0]);emojis++;return true;
            }
            if(p.tagName==='BR'){out.push(' ');return true;}
            return p.matches('span,b,em,strong,i,small') && [...p.childNodes].every(k=>visit(k,depth+1));
        };
        if(![...n.childNodes].every(p=>visit(p,0)) || !emojis)return null;
        counts.emojiRows++;
        return clean(out.join(''));
    };
    // A compact row may put the reply/action buttons immediately
    // after a bare text node. Do not strip literal words from a body.
    const isolated=n=>{
        const children=[...n.childNodes].filter(k=>k.nodeType!==Node.COMMENT_NODE &&
            (k.nodeType!==Node.TEXT_NODE || clean(k.data)));
        if(children.length<2 || children.length>5 || children[0].nodeType!==Node.TEXT_NODE ||
           !children.slice(1).every(k=>k.nodeType===Node.ELEMENT_NODE &&
              k.matches('button,[role=button]') && k.getClientRects().length &&
              /^(?:回复|复制|收起|展开|展开全文)$/.test(clean(k.innerText)) &&
              !k.querySelector('a,img,input,textarea,[data-comment-id],[data-commentid],[data-comment-id-str],[data-comment_id],[data-cid]')))return null;
        const range=n.ownerDocument.createRange();
        range.selectNodeContents(children[0]);
        if(!range.getClientRects().length || !clean(n.innerText).startsWith(clean(children[0].data)))return null;
        counts.inlineActions++;
        return clean(children[0].data);
    };
    // A folded plain-text row may carry the entire comment as its
    // accessible title. The prefix alone cannot match. The full label
    // must match a returned body, still subject to author/time/ID proof.
    const unfolded=(n,t)=>{
        if(!t || n.childElementCount || !/^(?:.{4,})(?:…|\.{3})$/u.test(t))return t;
        const prefix=t.replace(/(?:…+|\.{3})$/u,'').trimEnd();
        const labels=['title','aria-label'].map(k=>clean(n.getAttribute(k))).filter(Boolean);
        if(prefix.length<4 || new Set(labels).size!==1 || !labels[0].startsWith(prefix) ||
           labels[0].length<=prefix.length || !bodies.has(labels[0]) ||
           [...bodies].filter(v=>v.startsWith(prefix)).length!==1)return t;
        return labels[0];
    };
    const bodies=new Set(items.map(x=>clean(x.body)));
    for(const n of nodes){
        if(!visible(n) || n.contains(selected) || n.textContent.length>2600)continue;
        const t=n.querySelector('img')?inline(n):
            (n.querySelector(':scope > button,:scope > [role=button]') && isolated(n))||clean(n.innerText);
        if(t)texts.set(n,unfolded(n,t));
    }
    // In compact CP rows the body can be a bare text node alongside
    // author and time. Require both metadata fields and the entire visible
    // body in a single row before considering this additional layout.
    const compact=new Set();
    if(measure && !replyPanel && items.length<=30){
        for(const n of nodes){
            if(!visible(n) || n.contains(selected) || n.childNodes.length>12 || n.textContent.length>2600 ||
               !n.matches('li,tr,article,[role=listitem],[data-comment-id],[data-cid],[class*="comment-item"],[class*="commentItem"]') ||
               n.querySelector('li,tr,article,[role=listitem],form,input,textarea,[contenteditable=true]'))continue;
            const words=[...n.childNodes].filter(c=>c.nodeType===Node.TEXT_NODE && clean(c.data));
            if(words.length!==1 || !bodies.has(clean(words[0].data)))continue;
            const range=document.createRange();
            range.selectNodeContents(words[0]);
            if(!range.getClientRects().length || !clean(n.innerText).includes(clean(words[0].data)))continue;
            const body=clean(words[0].data);
            const matches=items.filter(x=>clean(x.body)===body);
            if(matches.length!==1 || !clean(matches[0].name) || clean(matches[0].name)===body)continue;
            const parts=[...n.children].filter(k=>visible(k) && !k.querySelector('button,a,img') &&
                k.matches('span,strong,small,time,b,em'));
            if(parts.some(k=>clean(k.innerText)===clean(matches[0].name)) &&
               parts.some(k=>k.matches('time') && clean(k.innerText).replace(/\//g,'-')
                    .replace(/(\d{2}:\d{2}):\d{2}$/, '$1')===matches[0].minute && clean(k.innerText)!==clean(matches[0].name))){
                texts.set(n,body);
                compact.add(n);
            }
        }
    }
    for(const [el,t] of texts){
        if(bodies.has(t) && ![...el.children].some(n=>texts.get(n)===t))leaves.set(el,t);
    }
    counts.repeated=items.length-bodies.size;
    for(const [index,{id,body,name,minute}] of items.entries()){
        const message=clean(body), author=clean(name), hits=new Set(), supported=new Set();
        let anchor=null;
        if(items[index].requireId){
            if(!replyPanel)return finish('metadata');
            const marked=[...scope.querySelectorAll(key)].filter(e=>hasId(e,id));
            if(marked.length!==1 || !visible(marked[0]) ||
               keys.some(k=>marked[0].hasAttribute(k) && marked[0].getAttribute(k)!==id))return finish('metadata');
            anchor=marked[0];
        }
        const same=items.filter(x=>x.id!==id && clean(x.body)===message);
        let bodiesSeen=0;
        for(const [el,t] of leaves){
            if(t!==message)continue;
            if(++bodiesSeen>60)return finish('overflow');
            const owner=el.closest(key);
            let seekOwner=false;
            for(let n=el,d=0;n && n!==document.body && (!replyPanel || scope.contains(n)) && d<8;n=n.parentElement,d++){
                if(compact.has(el) && n!==el)break;
                if(seekOwner && !owner.contains(n))break;
                if(n.contains(selected) || n.textContent.length>4000 || !visible(n) ||
                    workRefs(n).some(v=>v!==number && !params.ids.includes(v)))break;
                const tags=[n,...n.querySelectorAll(key),n.closest(key)].filter(e=>e && (!replyPanel || scope.contains(e)));
                const refs=tags.flatMap(e=>keys.map(k=>e.getAttribute(k))).filter(Boolean);
                if(refs.some(v=>v!==id))break;
                const subrows=n.querySelectorAll('li,tr,[role=listitem],[class*="comment-item"],[class*="commentItem"]');
                if(subrows.length>1 || (seekOwner && [...subrows].some(r=>!r.contains(el))))break;
                if(seekOwner && n!==owner)continue;
                const parts=[...n.querySelectorAll('span,p,div,a,strong,small,time,td,li,tr,section,article,[data-comment-id],[data-commentid],[data-comment-id-str],[data-comment_id],[data-cid]')];
                if(parts.length>70)break;
                // One visible message per proof. Two identical bodies may
                // occur in distinct rows, never borrow a sibling's author.
                if(parts.some(k=>k!==el && !k.contains(el) && leaves.has(k)))break;
                const inRow=k=>!seekOwner || (typeof k.checkVisibility==='function' &&
                    !k.closest('button,[role=button],form,[inert],[aria-hidden=true],[hidden]') &&
                    k.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
                const named=author && author!==message && parts.some(k=>k!==el && !k.contains(el) && inRow(k) &&
                    !el.contains(k) && clean(k.innerText)===author && k.getClientRects().length &&
                    getComputedStyle(k).visibility==='visible' && !k.closest('[hidden],[aria-hidden=true]'));
                const dated=parts.some(k=>k!==el && !k.contains(el) && !el.contains(k) && visible(k) && inRow(k) &&
                    clean(k.innerText).replace(/\//g,'-').replace(/(\d{2}:\d{2}):\d{2}$/, '$1')===minute);
                const exact=refs.length && tags.some(e=>e.contains(el) && hasId(e,id));
                // A reused phrase requires independent metadata that uniquely
                // matches one of the returned comments, or its exact ID.
                const metadata=(compact.has(el) && n===el) || (named && !same.some(x=>clean(x.name)===author)) ||
                    (dated && !same.some(x=>x.minute===minute));
                if(anchor ? exact && anchor.contains(el) : exact || metadata){
                    hits.add(el);
                    if(metadata)supported.add(el);
                    // The body may inherit its exact ID before the author or time
                    // is in scope. Inspect only that same, unambiguous row.
                    if(exact && !metadata && !seekOwner && owner && n!==owner && owner.contains(n) &&
                       (!replyPanel || scope.contains(owner)) && !owner.querySelector(key) &&
                       keys.every(k=>!owner.hasAttribute(k) || owner.getAttribute(k)===id)){
                        seekOwner=true;
                        continue;
                    }
                    break;
                }
            }
        }
        if(!hits.size && !bodiesSeen && measure){
            // Classify the gap without logging comment IDs, bodies or names.
            if([...nodes].some(n=>visible(n) && id && hasId(n,id)))
                counts.missingWithId++;
            if(/\[[^\s[\]]{1,18}\]|\p{Extended_Pictographic}/u.test(message))counts.missingWithToken++;
            absent=true;
            continue;
        }
        if(hits.size!==1)return finish(hits.size?'ambiguous':bodiesSeen?'metadata':'body');
        const [hit]=hits;
        if(used.has(hit))return finish('reuse');
        used.add(hit);
        positions.push(index);
        if(supported.has(hit))corroborated.push(index);
    }
    return finish(absent?'body':'');
}"""


_REPLY_DISCLOSURE=r"""({params,roots,numbers,measure=false})=>{
    if(!("""+_PICK+r""")({...params,mode:'active'}))return measure?'selection':null;
    const refsFor="""+_ROW_REFS+r""";
    const key='[data-comment-id],[data-commentid],[data-comment-id-str],[data-comment_id],[data-cid]',hits=[];
    const clean=v=>(v||'').replace(/[\s\u200b\ufeff]+/g,'');
    const labelled=n=>{
        const text=clean(n.innerText),aria=clean(n.getAttribute('aria-label')),title=clean(n.title),label=text||aria;
        if(!/^(?:(?:展开|查看更多|查看全部|查看)(?:共?\d+条)?回复|共\d+条回复|(?:展开|查看)回复(?:\(\d+\)|（\d+）))$/.test(label) || n.hasAttribute('aria-labelledby') ||
           (aria && aria!==label) || (title && title!==label))return false;
        for(const child of n.querySelectorAll('[aria-label],[aria-labelledby],[title],img[alt],svg title')){
            if(child.hasAttribute('aria-labelledby'))return false;
            const labels=[child.getAttribute('aria-label'),child.getAttribute('title'),child.getAttribute('alt')];
            if(child.matches('svg title'))labels.push(child.textContent);
            if(labels.map(clean).some(v=>v && v!==label))return false;
        }
        return true;
    };
    const controls=document.querySelectorAll('button[type=button][aria-expanded=false][aria-controls]');
    for(const b of controls){
        const unsafe=/发送|举报|删除|屏蔽|发布|管理|拉黑|赞|置顶|表单|send|publish|submit|delete|remove|block|report|like|edit|pin|compose/i;
        if(!b.getClientRects().length || getComputedStyle(b).visibility!=='visible' || b.form ||
           b.closest('form,a,[href],[hidden],[inert],[disabled],[aria-hidden=true],[aria-disabled=true],[contenteditable=true],dialog,[role=dialog]') ||
           b.querySelector('a,input,textarea,button,[href]') || b.hasAttribute('formaction') ||
           b.closest('[onclick],[formaction],[aria-pressed],[aria-checked]') ||
           [b.title,b.getAttribute('aria-label'),b.id,b.className].some(v=>unsafe.test(v||'')) ||
           !labelled(b))continue;
        let badAction=false;
        for(let n=b;n && n!==document.body;n=n.parentElement){
            if(n.hasAttribute('data-action') && !/^(?:view|expand|show|list|load)[-_]?(?:repl(?:y|ies)|sub[-_]?comments?)$/i.test(n.dataset.action)){
                badAction=true;break;
            }
        }
        if(badAction)continue;
        const row=b.closest(key), id=b.getAttribute('aria-controls');
        if(!id || /\s/.test(id) || document.querySelectorAll('#'+CSS.escape(id)).length!==1 ||
           document.querySelectorAll('[aria-controls="'+CSS.escape(id)+'"]').length!==1)continue;
        const panel=document.getElementById(id);
        if(!row || row.querySelector(key) || panel===b || !row.contains(panel) ||
           panel.getClientRects().length || row.closest('nav,aside,[role=listbox]'))continue;
        const ids=['data-comment-id','data-commentid','data-comment-id-str','data-comment_id','data-cid'].filter(k=>row.hasAttribute(k)).map(k=>row.getAttribute(k));
        if(ids.length && ids.every(id=>id && id===ids[0] && roots.includes(id)) &&
           refsFor(row).every(id=>params.ids.includes(id)||numbers.includes(id)))hits.push(b);
    }
    if(measure){
        if(hits.length)return hits.length===1?'late':'multiple';
        if([...controls].some(labelled))return 'unverified';
        // Diagnostic only. Never use a plain text node as a click target.
        for(const n of document.querySelectorAll('button,[role=button],span,div,a')){
            if(n.childElementCount || n.textContent.length>48 || !n.getClientRects().length || !labelled(n))continue;
            return n.closest(key)?'row_label':'loose_label';
        }
        if(measure==='shape'){
            // Describe only the already visible rows. This branch never returns a control.
            const found=new Set(),seen=new Set(),rows=document.querySelectorAll(key);
            if(rows.length>500)return {kind:'absent',layout:'limited'};
            for(const row of rows){
                const ids=['data-comment-id','data-commentid','data-comment-id-str','data-comment_id','data-cid'].filter(k=>row.hasAttribute(k)).map(k=>row.getAttribute(k));
                if(!ids.length || ids.some(v=>v!==ids[0] || !roots.includes(v)) || !row.getClientRects().length ||
                   row.closest('[hidden],[inert],[aria-hidden=true]') || getComputedStyle(row).visibility!=='visible' ||
                   refsFor(row).some(v=>!numbers.includes(v) && !params.ids.includes(v)))continue;
                if(seen.has(ids[0]))return {kind:'absent',layout:'ambiguous_root'};
                seen.add(ids[0]);
                const badges=row.querySelectorAll('summary,button,a,span,div,[role=button],[aria-controls],[aria-expanded]');
                if(badges.length>160)return {kind:'absent',layout:'limited'};
                for(const el of badges){
                    if(el.closest(key)!==row || !el.getClientRects().length || el.closest('[hidden],[inert],[aria-hidden=true]') ||
                       getComputedStyle(el).visibility!=='visible')continue;
                    if(el.matches('summary'))found.add('summary');
                    if(el.matches('[aria-expanded],[aria-controls]'))found.add('aria');
                    if(el.childElementCount || el.textContent.length>32)continue;
                    const label=clean(el.innerText);
                    if(/^(?:共|全部)?\d+条回复$/.test(label))found.add('reply_count');
                    if(label==='回复')found.add('reply_action');
                }
            }
            const layout=['summary','aria','reply_count','reply_action'].find(v=>found.has(v));
            return {kind:'absent',layout:layout||(seen.size?'keyed_no_marker':'no_keyed_root'),keyed:seen.size};
        }
        return 'absent';
    }
    return hits.length===1?hits[0]:null;
}"""


_REPLY_PARENTS=("rootCommentId","parentCommentId","replyToCommentId","parent_id","reply_to")


def _restriction(*objects):
    for obj in objects:
        for key,value in obj.items():
            name=key.replace("_","").lower()
            if name in ("deleted","isdeleted","isdelete","hidden","ishidden","ishide","blocked","isblocked",
                        "private","isprivate","removed","isremoved","masked","ismasked","isfiltered","isfolded"):
                if str(value).lower() not in ("0","false"):
                    return "restricted"
            elif name in ("visible","isvisible","canview","canread","ispublic","showcomment","isshow"):
                if str(value).lower() not in ("1","true"):
                    return "restricted"
            elif name in ("visibility","commentstatus","status","auditstatus","reviewstatus","moderationstatus"):
                if str(value).lower() not in ("public","normal","published","approved","visible"):
                    return "status"
    return ""


def _native_replies(payload,request,root,aliases,numbers,published,*,require_dom_ids=None):
    """Require both the exact requested work and a matching native parent."""
    parents=_REPLY_PARENTS
    if (_ids(request)!=aliases or
            _one(request,parents)!=root or
            not isinstance(payload,dict)):
        return [],False
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return [],False
    accepted=aliases|numbers
    codes=[str(n[k]) in allowed for n in (payload,data) for k,allowed in
           (("result",("1",)),("code",("0",)),("success",("True",))) if k in n]
    work=_ids(payload,response=True)|_ids(data,response=True)
    if not codes or not all(codes) or work-accepted or _restriction(payload,data):
        return [],False
    envelopes={_one(n,parents) for n in (payload,data)}-{""}
    reply_lists=_CHILD_LISTS
    lists=[data[k] for k in (*_COMMENT_LISTS,*reply_lists) if isinstance(data.get(k),list)]
    if envelopes-{root} or len(lists)!=1 or not 0<len(lists[0])<=30:
        return [],False
    rows={}
    unlabelled=set()
    for entry in lists[0]:
        if not isinstance(entry,dict):
            return [],False
        native=entry.get("comment",entry)
        if not isinstance(native,dict):
            return [],False
        row_work=work|_ids(entry,response=True)|_ids(native,response=True)
        if row_work-accepted or _restriction(entry,native):
            return [],False
        if not row_work & aliases:
            if (row_work or require_dom_ids is None or not any(data.get(k) is lists[0] for k in reply_lists)
                    or any(_ids(obj) for obj in (payload,data,entry,native))):
                return [],False
        parent_ids=envelopes|({_one(entry,parents),_one(native,parents)}-{""})
        if parent_ids!={root}:
            return [],False
        row=_record(native,root)
        if (not row or row["create_time"]<published or row["comment_id"] in rows or
                native is not entry and _one(entry,("id","comment_id","commentId","commentIdStr")) not in ("",row["comment_id"])):
            return [],False
        rows[row["comment_id"]]=row
        if not row_work:
            unlabelled.add(row["comment_id"])
    if require_dom_ids is not None:
        require_dom_ids.update(unlabelled)
    flags=[str(n[k]).lower() for n in (data,payload) for k in ("hasMore","has_more","hasNext") if k in n]
    totals=[str(n[k]) for n in (data,payload) for k in ("total","totalCount","replyCount") if k in n]
    terminal=bool(flags and all(v in ("0","false") for v in flags) and not _pending_cursor(data,payload)
                  and all(v==str(len(rows)) for v in totals))
    return list(rows.values()),terminal


def _all_replies_accounted(entries,replies):
    """Each native root must explicitly account for all its own replies."""
    for entry in entries:
        row=entry["comment"] if isinstance(entry.get("comment"),dict) else entry
        cid=_one(row,("comment_id","commentId","commentIdStr","id"))
        totals={str(n[k]) for n in (row,entry) for k in _CHILD_COUNTS if k in n}
        if not cid or totals!={str(sum(r["reply_to"]==cid for r in replies))}:
            return False
    return True


def _visible_items(rows):
    beijing=timezone(timedelta(hours=8))
    return [dict(id=v["comment_id"],body=v["text"],name=v["user_nickname"],
                 minute=datetime.fromtimestamp(v["create_time"],beijing).strftime("%Y-%m-%d %H:%M")) for v in rows]


def _reply_fields(request,*,root_list=False):
    def unique(pairs):
        result=dict(pairs)
        if len(result)!=len(pairs):
            raise ValueError("duplicate")
        return result
    try:
        query=parse_qs(urlsplit(request.url).query,keep_blank_values=True,max_num_fields=64)
        if any(len(v)!=1 for v in query.values()):
            return {}
        fields={k:v[0] for k,v in query.items()}
        if request.method=="POST" and request.post_data:
            if len(request.post_data)>16384:
                return {}
            body=json.loads(request.post_data,object_pairs_hook=unique)
            if not isinstance(body,dict):
                return {}
            nested=[k for k,v in body.items() if isinstance(v,(dict,list))]
            if nested:
                if len(nested)!=1 or nested[0] not in ("params","data","filter"):
                    return {}
                inner=body.pop(nested[0])
                if (not isinstance(inner,dict) or any(isinstance(v,(dict,list)) for v in inner.values()) or
                        not _ids(inner) or (not root_list and not _one(inner,_REPLY_PARENTS)) or body.keys() & inner.keys()):
                    return {}
                body.update(inner)
            if fields.keys() & body.keys():
                return {}
            fields.update(body)
        return fields
    except (ValueError,TypeError):
        return {}


def _root_route(request):
    """Classify only requests already issued by the CP picker, never send one."""
    origin=_origin(request.url)
    if (not origin or request.resource_type not in ("xhr","fetch") or request.method not in ("GET","POST")
            or not re.fullmatch(r"/(?:rest|api)/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+/?",origin.path)):
        return False
    path=origin.path.lower()
    if re.search(r"history|delete|archive|block|trash|review|audit|repl[yi]|moderation|hidden|hide|filter|"
                 r"removed|private|fold|reject|spam|search|recommend|send|publish|create|like|report|"
                 r"sub[_/-]?comment|/(?:sub|child|children|nested|pending|restricted|flagged|invisible|mask)/",path):
        return False
    # The same read may be a single compound operation or several path
    # segments. Match complete components, not a substring of an action.
    parts=path.strip("/").split("/")
    for i,part in enumerate(parts):
        if "comment" not in part:
            continue
        # A comment namespace can precede the operation name. Do not
        # concatenate the two into e.g. "commentgetphotocommentlist".
        if part in ("comment","comments") and len(parts)-i in (2,3):
            operation=parts[i+1].replace("_","").replace("-","")
            version=len(parts)-i==2 or re.fullmatch(r"v[1-9][0-9]?",parts[-1])
            if version and re.fullmatch(
                    r"(?:(?:get|query)(?:(?:photo|video|work|root)?comments?)?|(?:photo|video|work|root)?comments?)"
                    r"list(?:by(?:photo|video|work)(?:id)?)?",operation):
                return True
        suffix="".join(parts[i:]).replace("_","").replace("-","")
        return bool(re.fullmatch(
            r"(?:get|query|list)?(?:photo|video|work|root)?comments?"
            r"(?:(?:photo|video|work|root)?(?:list|query|page|feed)(?:by(?:photo|video|work)(?:id)?)?)?"
            r"(?:v[1-9][0-9]?)?",suffix))
    return False


def _root_form(request):
    """Only emit a bounded vocabulary for unmatched CP requests."""
    origin=_origin(request.url)
    if not origin:
        return "other"
    parts=origin.path.lower().strip("/").split("/")
    start=next((i for i,p in enumerate(parts) if "comment" in p),None)
    if start is None:
        return "other"
    allowed={"comment","comments","photo","video","work","list","page","query","get","feed",
             "root","manage","manager","by","id","all","reply","review","search","filter","detail"}
    def category(p):
        if p in allowed:
            return p
        if re.fullmatch("v[0-9]+",p):
            return "version"
        return "compound" if "comment" in p else "other"
    return "/".join(category(part) for part in parts[start:start+5])


def _root_operation(request):
    """Classify a compound CP operation using fixed words only."""
    origin=_origin(request.url)
    if not origin:
        return "other"
    components=origin.path.rstrip("/").lower().split("/")
    part=next((p for p in reversed(components) if "comment" in p),"").replace("-","").replace("_","")
    if not part or len(part)>96:
        return "other"
    words=re.findall(r"comments?|photos?|videos?|works?|authors?|roots?|repl(?:y|ies)|list|query|page|feed|"
                     r"get|by|ids?|all|received|receive|manage(?:ment|r)?|creator|detail|info|count|first|"
                     r"type|status|filter|hidden|review|audit|search|sub|parent|child|v[0-9]+",part)
    if not words or len(words)>12:
        return "other"
    labels=["version" if re.fullmatch("v[0-9]+",w) else w for w in words]
    return ("" if "".join(words)==part else "unmapped/")+"/".join(labels)


def _first_page_issue(fields,aliases):
    if _ids(fields)!=aliases:
        return "scope"
    issues=set()
    for key,value in fields.items():
        name=key.replace("_","").lower()
        if key in (*_PHOTO_KEYS,"videoId","video_id"):
            continue
        if name in ("page","pageno","pagenum","pagenumber"):
            if str(value)!="1":
                issues.add("page")
        elif name in ("cursor","pcursor","nextcursor","pageindex","offset"):
            if str(value) not in ("","0"):
                issues.add("cursor")
        elif name in ("pagesize","limit","count"):
            if not re.fullmatch(r"[1-9][0-9]{0,2}",str(value)):
                issues.add("limit")
        elif name in ("commentid","commentidstr","startcommentid","mincommentid","commentcursor",
                      "lastcommenttime","beforecommentid","aftercommentid"):
            # Empty locator fields are used on an initial, unpositioned
            # creator list. Any nonzero ID or cursor still disqualifies it.
            if value is not None and (type(value) not in (str,int) or str(value) not in ("","0")):
                issues.add("cursor")
        elif name in ("keyword","searchword","searchkeyword","commentkeyword","commentcontent"):
            if value is not None and value!="":
                issues.add("filter")
        elif name in ("filter","status","commentstatus","commenttype","type","visibility","tab"):
            issues.add("filter")
        elif name in ("sort","order","orderby","sorttype","sortorder","ordertype","sortby"):
            # Ordering the verified first page does not change its scope.
            if value is None or value=="":
                continue
            order=str(value).lower().replace("_","")
            if type(value) not in (str,int) or order not in (
                    "0","1","2","asc","desc","ascend","descend","time","hot","latest","newest","default",
                    "createtime","timestamp","timedesc","timeasc","createtimedesc","createtimeasc",
                    "commenttime","commenttimedesc","commenttimeasc"):
                issues.add("sort")
        elif name in ("isfirst","isfirstpage","firstpage"):
            if str(value).lower() not in ("1","true"):
                issues.add("page")
        elif name in ("lastid","lastcommentid","lasttime","starttime","endtime","lasttimestamp","maxid",
                      "nextpagecursor","startcursor","pagecursor","subcursor"):
            if value is not None and str(value) not in ("","0"):
                issues.add("cursor")
        elif name in ("subcommentcount","subcommentsize","subcommentpagesize","replysize","replycount"):
            if not re.fullmatch(r"0|[1-9][0-9]?",str(value)):
                issues.add("limit")
        elif name in ("userid","authorid","accountid","ownerid"):
            issues.add("identity")
        else:
            issues.add("other")
    return "/".join(sorted(issues))


def _ordinary_first_page(request,aliases):
    return not _first_page_issue(_reply_fields(request,root_list=True),aliases)


async def _inline_replies(page,params,roots,numbers,aliases,entries,batch,stats):
    """CP may load replies with the selection. Do not open a second control.
    Only accept a single independently bound, visible thread for this work.
    """
    if len(batch)!=1:
        return [],False
    response,fields=batch[0]
    root=_one(fields,_REPLY_PARENTS)
    parent=next((r for r in roots if r["comment_id"]==root and not r["reply_to"]),None)
    if not parent or response.url!=response.request.url or response.status!=200:
        return [],False
    replies,terminal=_native_replies(await response.json(),fields,root,aliases,numbers,parent["create_time"])
    if (not replies or not terminal or not _all_replies_accounted(entries,replies)
            or any(r["comment_id"] in {v["comment_id"] for v in roots} for r in replies)):
        return [],False
    items=_visible_items([*roots,*replies])
    origin=_origin(page.url)
    if not origin or origin.path.rstrip("/")!="/article/comment":
        return [],False
    seen=await page.evaluate(_VISIBLE_COMMENTS,dict(params=params,items=items,number=next(iter(numbers)),measure=True))
    if (not isinstance(seen,dict) or seen.get("issue")!="" or seen.get("matched")!=len(items)
            or seen.get("positions")!=list(range(len(items)))):
        return [],False
    stats["replyState"]="inline_verified"
    return replies,True


async def _expand_confirmed_replies(page,params,roots,numbers,aliases,published,stats=None):
    stats=stats if stats is not None else {}
    stats["replyState"]="control"
    arguments=dict(params=params,roots=[r["comment_id"] for r in roots],numbers=sorted(numbers))
    handle=await page.evaluate_handle(_REPLY_DISCLOSURE,arguments)
    button=handle.as_element()
    if button is None and stats.get("childHint")=="positive":
        # A root row can render before its disclosure. Stay in the existing
        # deadline, recheck the selection and never repeat a click or request.
        await handle.dispose()
        await page.wait_for_timeout(240)
        handle=await page.evaluate_handle(_REPLY_DISCLOSURE,arguments)
        button=handle.as_element()
        if button is None:
            await handle.dispose()
            kind=await page.evaluate(_REPLY_DISCLOSURE,dict(arguments,measure="shape"))
            if isinstance(kind,dict):
                layout=kind.get("layout")
                if layout in ("limited","ambiguous_root","summary","aria","reply_count","reply_action","keyed_no_marker","no_keyed_root"):
                    stats["replyLayout"]=layout
                if type(kind.get("keyed")) is int and 0<=kind["keyed"]<=len(roots):
                    stats["replyKeyed"]=kind["keyed"]
                kind=kind.get("kind")
            if kind in ("selection","late","multiple","unverified","row_label","loose_label","absent"):
                stats["replyControl"]=kind
            if kind=="late":
                handle=await page.evaluate_handle(_REPLY_DISCLOSURE,arguments)
                button=handle.as_element()
                if button is None:
                    await handle.dispose()
    if button is None:
        stats["replyState"]="no_control"
        return [],False
    proof=await button.evaluate("(b,args)=>{if(("+_REPLY_DISCLOSURE+")(args)!==b)return null;"
                               "const r=b.closest('[data-comment-id],[data-commentid],[data-comment-id-str],[data-comment_id],[data-cid]');"
                               "return {root:r.dataset.commentId||r.dataset.commentid||r.dataset.commentIdStr||r.getAttribute('data-comment_id')||r.getAttribute('data-cid'),id:b.getAttribute('aria-controls')};}",arguments)
    if not isinstance(proof,dict) or proof.get("root") not in arguments["roots"] or not proof.get("id"):
        stats["replyState"]="control_changed"
        return [],False
    root=proof["root"]
    pending={}
    results=asyncio.Queue(maxsize=4)
    def started(request):
        if not _origin(request.url) or request.resource_type not in ("xhr","fetch"):
            return
        fields=_reply_fields(request)
        if len(pending)<16 and _ids(fields)==aliases and _one(fields,_REPLY_PARENTS)==root:
            pending[id(request)]=(request,fields)
            stats["replyRequests"]=stats.get("replyRequests",0)+1
    def finished(response):
        match=pending.pop(id(response.request),None)
        readable=_response(response,replies=True)
        if (readable or match and _origin(response.url)) and response.status in (401,403,429,461,471):
            stats["replyStop"]="login" if response.status==401 else "hold"
            if not results.full():
                results.put_nowait(None)
            return
        if not readable:
            if match:
                stats["replyOtherPath"]=stats.get("replyOtherPath",0)+1
            return
        if match:
            stats["replyResponses"]=stats.get("replyResponses",0)+1
            if response.status!=200:
                stats["replyHttp"]=stats.get("replyHttp",0)+1
            elif not results.full():
                results.put_nowait((response,match[1]))
            else:
                stats["replyDropped"]=stats.get("replyDropped",0)+1
    page.on("request",started)
    page.on("response",finished)
    try:
        stats["replyState"]="click"
        await button.click(timeout=650)
        stats["replyState"]="waiting"
        for _ in range(4):
            # The caller bounds this whole expansion, including rendering.
            # An unrelated request must never consume its queue or shorten it.
            result=await results.get() if not stats.get("replyStop") else None
            if result is None or stats.get("replyStop"):
                return [],False
            response,fields=result
            try:
                payload=await response.json()
            except Exception:
                stats["replyInvalidJson"]=stats.get("replyInvalidJson",0)+1
                continue
            require_dom_ids=set()
            rows,terminal=_native_replies(payload,fields,root,aliases,numbers,published,require_dom_ids=require_dom_ids)
            if rows:
                stats["replyState"]="render"
                items=_visible_items(rows)
                for item in items:
                    if item["id"] in require_dom_ids:
                        item["requireId"]=True
                args=dict(params=params,items=items,number=next(iter(numbers)),measure=True,replyPanel=proof)
                for delay in (0,120):
                    if delay:
                        await page.wait_for_timeout(delay)
                    origin=_origin(page.url)
                    if not origin or origin.path.rstrip("/")!="/article/comment":
                        return [],False
                    visible=await page.evaluate(_VISIBLE_COMMENTS,args)
                    if (isinstance(visible,dict) and visible.get("issue")=="" and visible.get("matched")==len(rows)
                            and visible.get("positions")==list(range(len(rows))) and not stats.get("replyStop")):
                        stats["replyState"]="verified"
                        return rows,terminal
                return [],False
            stats["replyRejected"]=stats.get("replyRejected",0)+1
        stats["replyState"]="response_limit"
        return [],False
    finally:
        page.remove_listener("request",started)
        page.remove_listener("response",finished)


def _undated_caption(account,aliases):
    """A repeated title may be checked against an exact CP ID, never used alone."""
    from app.db import get_session
    from app.models import AccountWork
    from sqlmodel import select
    from .ks_creator_works import _caption_key
    with get_session() as db:
        rows=db.exec(select(AccountWork.account_id,AccountWork.desc,AccountWork.create_time).where(
            AccountWork.platform=="kuaishou",AccountWork.item_id.in_(list(aliases))).limit(2)).all()
        if len(rows)!=1:
            return ""
        owner,title,stamp=rows[0]
        if owner!=account or stamp or not isinstance(title,str):
            return ""
        key=_caption_key({"desc":title})
        return key if 6<=len(key)<2000 else ""


def _prior_roots(account,item,number,ids):
    """No comments leave this query's caller. Ownership is rechecked at commit."""
    from app.db import get_session
    from app.models import AccountWork, CommentRecord
    from sqlmodel import select
    with get_session() as db:
        owners=db.exec(select(AccountWork.item_id,AccountWork.account_id).where(
            AccountWork.platform=="kuaishou",AccountWork.item_id.in_([item,number]))).all()
        if [tuple(o) for o in owners]!=[(item,account)]:
            return None
        local=db.exec(select(CommentRecord).where(
            CommentRecord.platform=="kuaishou",CommentRecord.watch_id==0,
            CommentRecord.comment_id.in_(ids)).limit(len(ids)+1)).all()
        return [(v.aweme_id,v.comment_id,v.text,v.user_nickname,v.create_time,v.reply_to) for v in local]


def _scoped_roots(account,item,number,rows,positions,entries,data,payload):
    """Prove a CP photo ID for this selected response only, never as an alias.

    For a single unrendered row, compare every other visible root to the
    previous import. No association by counter, text alone or list order.
    """
    if type(account) is not int or account<=0 or len(positions)<2 or len(rows)!=len(positions)+1:
        return "insufficient"
    flags=[str(obj[k]).lower() for obj in (data,payload) for k in ("hasMore","has_more","hasNext") if k in obj]
    totals=[str(obj[k]) for obj in (data,payload) for k in ("total","totalCount","commentCount") if k in obj]
    cursors=[str(obj[k]).lower() for obj in (data,payload) for k in ("pcursor","nextCursor","next_cursor") if k in obj]
    if any(k not in ("no_more","","0","none") for k in cursors):
        return "pagination"
    if "no_more" in cursors:
        flags.append("false")
    if not flags or any(f not in ("0","false") for f in flags) or any(t!=str(len(rows)) for t in totals):
        return "pagination"
    if not any(data.get(k) is entries for k in ("commentList","comments","rootComments","rootCommentsV2")):
        return "list_type"
    if denied:=_restriction(payload,data):
        return denied
    for entry,parsed in zip(entries,rows):
        row=entry.get("comment",entry)
        if (not isinstance(row,dict) or _record(row)!=parsed or parsed["reply_to"] or not parsed["user_nickname"]
                or _one(entry,("id","commentId","comment_id","commentIdStr")) not in ("",parsed["comment_id"])):
            return "row"
        for obj in (entry,row):
            if (any(obj.get(k) for k in _CHILD_LISTS)
                    or any(str(obj[k])!="0" for k in _CHILD_COUNTS if k in obj)
                    or _one(obj,_REPLY_PARENTS)!=""):
                return "thread"
            if denied:=_restriction(obj):
                return denied
    ids=[row["comment_id"] for row in rows]
    try:
        prior=_prior_roots(account,item,number,ids)
    except Exception:
        return "history_unavailable"
    if prior is None or len(prior) not in (len(positions),len(rows)):
        return "owner_or_count"
    needed={rows[i]["comment_id"] for i in positions}
    if len({rows[i]["user_nickname"] for i in positions})<2:
        return "authors"
    current={v["comment_id"]:v for v in rows}
    for work,cid,text,name,stamp,parent in prior:
        anchor=current.pop(cid,None)
        if (work!=item or parent not in ("","0",None) or not anchor or
                (text,name,stamp)!=(anchor["text"],anchor["user_nickname"],anchor["create_time"])):
            return "conflict"
        needed.discard(cid)
    return "matched" if not needed else "insufficient"


async def _confirmed_visible(page,params,payload,target,aliases,expected,published,reserved,stats,*,account_id=None,page_bound=False):
    """Validate the returned page against the selected CP card and rendered rows.

    No alias survives this response. The regular parser continues to reject
    an unrelated numeric work ID even on a request carrying the public ID.
    """
    stats["proof"]="selection"
    if not isinstance(payload,dict):
        return []
    data=payload.get("data",payload)
    if not isinstance(data,dict):
        return []
    # Validated below against the bound response as well. An omitted work
    # counter cannot certify completion, even if the comment API gives a total.
    if expected is None:
        totals={int(data[k]) for k in ("total","totalCount","commentCount")
                if re.fullmatch(r"[1-9][0-9]{0,6}",str(data.get(k)))}
        if len(totals)==1:
            expected=totals.pop()
            stats["countSource"]="response"
    conditions=(
        ("card",bool(params.get("caption") and params.get("when"))),
        ("aliases",set(params.get("ids",[]))==aliases and len(aliases)==1),
        ("request",target==aliases),
        ("public_id",len(target)==1 and bool(re.fullmatch(r"3[xX][a-zA-Z0-9_-]{13}",next(iter(target))))),
        ("count",type(expected) is int and 0<expected<=10**6),
        ("time",0<published<=time.time()),
        ("picker",stats.get("picker") in ("current","selected")),
        ("chooser",stats.get("picker")!="selected" or (stats.get("listId"),stats.get("listTitle"))==(1,1)),
    )
    for issue,valid in conditions:
        if not valid:
            stats["selectionIssue"]=issue
            return []
    stats["proof"]="envelope"
    if (_ids(payload,response=True)|_ids(data,response=True))-aliases:
        return []
    lists=[data[k] for k in _COMMENT_LISTS if isinstance(data.get(k),list)]
    stats.update(proof="list_size",expected=expected)
    if len(lists)!=1 or not 0<len(lists[0])<=min(expected,30):
        return []
    numbers=set()
    for entry in lists[0]:
        if not isinstance(entry,dict):
            return []
        row=entry["comment"] if isinstance(entry.get("comment"),dict) else entry
        refs=(_ids(entry,response=True)|_ids(row,response=True))-aliases
        nodes=[entry,row]+[n[k] for n in (row,entry) for k in _PHOTO_NODES if isinstance(n.get(k),dict)]
        explicit={str(n[k]) for n in nodes for k in ("photoId","photo_id","photoID","photoIdStr","photo_id_str")
                  if type(n.get(k)) in (str,int) and re.fullmatch(r"[1-9][0-9]{8,19}",str(n[k]))}
        if len(refs)!=1 or refs!=explicit or refs & reserved:
            stats["proof"]="photo"
            return []
        numbers.update(refs)
    if len(numbers)!=1:
        stats["proof"]="mixed"
        return []
    children={}
    rows,reason=parse_page(payload,target,aliases|numbers,expected,reserved=reserved,stats=children)
    for field in ("childListRows","childConflict"):
        if field in children:
            stats[field]=children[field]
    if len(lists[0])<expected:
        counts=[str(node[k]) for entry in lists[0] for node in (entry,entry.get("comment") or {})
                if isinstance(node,dict) for k in _CHILD_COUNTS if k in node]
        stats["childHint"]=("absent" if not counts else "none" if set(counts)=={"0"} else
                            "positive" if any(re.fullmatch("[1-9][0-9]{0,11}",v) for v in counts) else "unknown")
        if stats["childHint"]=="positive":
            # Only shape information from this scoped response. An unknown
            # container is not a reply and must not supply a work or parent.
            shapes=set()
            for entry in lists[0]:
                for node in (entry,entry.get("comment")):
                    if not isinstance(node,dict):
                        continue
                    for k,v in node.items():
                        if not isinstance(k,str) or k in _CHILD_COUNTS or not re.search(r"repl|sub_?comment|child",k,re.I):
                            continue
                        if isinstance(v,list):
                            shapes.add("rows" if v else "empty_list")
                        elif isinstance(v,dict):
                            shapes.add("object" if v else "empty_object")
                        else:
                            shapes.add("scalar" if v else "empty")
            stats["childShape"]="/".join(sorted(shapes)) or "count_only"
    # A work counter can include replies absent from the visible list.
    # Salvage a short batch only for an explicit chooser selection followed by
    # one matching request. Every returned root must be valid, distinct and
    # visibly confirmed. Never turn a truncated or mixed response into success.
    flags=[str(source[k]).lower() for source in (payload,data) for k in ("hasMore","has_more","hasNext") if k in source]
    more=_pending_cursor(data,payload) or any(v in ("1","true") for v in flags)
    open_page=(more and page_bound and all(v in ("0","false","1","true") for v in flags) and
               any(data.get(k) is lists[0] for k in ("commentList","comments","rootComments","rootCommentsV2")) and
               not _restriction(payload,data) and not any(_restriction(e,e.get("comment",e)) for e in lists[0]
                                                         if isinstance(e.get("comment",e),dict)))
    short=(reason=="ks_comments_partial" and 0<len(rows)==len(lists[0])<=expected
           and (open_page or (len(rows)<expected and not more))
           and stats.get("picker")=="selected" and stats.get("videoList")==1 and stats.get("scoped")==1
           and not any(v.get("reply_to") for v in rows)
           and (open_page or all(v in ("0","false") for v in flags))
           and not any(source.get(key) for entry in lists[0]
                       for source in (entry,entry.get("comment") if isinstance(entry.get("comment"),dict) else {})
                       for key in _CHILD_LISTS))
    if (not short and (reason or len(rows)!=expected)) or any(v["create_time"]<published for v in rows):
        stats["proof"]="incomplete"
        stats["parsed"]=len(rows)
        stats["beforePublish"]=int(any(v["create_time"]<published for v in rows))
        return []
    items=_visible_items(rows)
    root_positions=[i for i,row in enumerate(rows) if not row["reply_to"]]
    stats["proof"]="render"
    for delay in (0,300,550):
        subset=corroborated=None
        if delay:
            await page.wait_for_timeout(delay)
        origin=_origin(page.url)
        if not origin or origin.path.rstrip("/")!="/article/comment":
            return []
        seen=await page.evaluate(_VISIBLE_COMMENTS,dict(params=params,items=items,number=next(iter(numbers)),measure=True))
        if short and not isinstance(seen,dict):
            return []
        if isinstance(seen,dict):
            issue=seen.get("issue")
            if issue not in ("","body","metadata","ambiguous","overflow","reuse"):
                return []
            if issue:
                stats["rowIssue"]=issue
            else:
                stats.pop("rowIssue",None)
            for key in ("repeated","emojiRows","inlineActions","missingWithId","missingWithToken"):
                if type(seen.get(key)) is int and 0<=seen[key]<=9000:
                    stats[key]=seen[key]
            # A missing body is not a conflicting identity. Only the
            # positively matched rows from the final single snapshot may
            # survive, never a union of transient or ambiguous evidence.
            if (issue=="body" and not short and stats.get("picker")=="selected"
                    and stats.get("videoList")==1 and stats.get("scoped")==1
                    and len(lists[0])==len(root_positions)
                    and (len(root_positions)==len(rows) or (children.get("childListRows") and
                         seen.get("positions")==root_positions and seen.get("missingWithId")==0))
                    and seen.get("repeated")==0):
                subset=seen.get("positions")
                corroborated=seen.get("corroborated")
            seen=seen.get("matched")
            if issue and seen==len(rows):
                return []
        if type(seen) is not int:
            return []
        stats["rendered"]=seen
        if seen==len(rows):
            stats["proof"]="visible_partial" if short else "visible"
            if short:
                stats["counterGap"]=expected-len(rows)
                if open_page:
                    stats["rootMore"]=1
            return rows
    if (isinstance(subset,list) and 2<=seen==len(subset)<len(rows)
            and all(type(i) is int and 0<=i<len(rows) for i in subset)
            and subset==sorted(set(subset))):
        # Collapsed children do not invalidate separately rendered roots.
        # Never send a child through the historical root-only proof.
        if len(root_positions)<len(rows):
            stats.update(proof="roots_only",counterGap=expected-seen)
            return [rows[i] for i in subset]
        stats["allAnchorsVerified"]=int(subset==corroborated)
        if (account_id and subset==corroborated and stats.get("afterSelect")==1 and stats.get("exactTime")==1
                and stats.get("missingWithId")==0 and not stats.get("countSource") and len(rows)==seen+1):
            stats["localProof"]=_scoped_roots(account_id,next(iter(target)),next(iter(numbers)),rows,subset,
                                               lists[0],data,payload)
            if stats["localProof"]=="matched":
                stats.update(proof="creator_roots",nativeRows=len(rows))
                return rows
        stats.update(proof="visible_partial",counterGap=expected-seen)
        return [rows[i] for i in subset]
    stats["proof"]="card" if seen<0 else "rows"
    return []


async def _select_video(page,params,stats,check,chooser=None):
    original=params
    async def find(mode):
        if not _origin(page.url) or _origin(page.url).path.rstrip("/")!="/article/comment":
            return None
        handle=await page.evaluate_handle(_PICK,dict(params,mode=mode))
        return handle.as_element()

    for delay in (250,550,850):
        await page.wait_for_timeout(delay)
        if error:=await check():
            return error
        if await find("active") is not None:
            stats["picker"]="current"
            return ""
        button=await find("open")
        if button is not None:
            break
    else:
        stats["picker"]="absent"
        return ""
    stats["picker"]="open"
    waiting_for_stamp=False
    await button.click(timeout=1400)
    for turn,delay in enumerate((350,600,700,750)):
        await page.wait_for_timeout(delay)
        if error:=await check():
            return error
        fresh=False
        while chooser:
            response=chooser.pop(0)
            try:
                payload=await asyncio.wait_for(response.json(),timeout=0.5)
            except Exception:
                # Optional metadata. Keep the normal verified card path.
                continue
            info={}
            more=_picker_stamp(payload,params,info)
            if more is None:
                continue
            stats["videoList"]=1
            stats["lists"]=stats.get("lists",0)+1
            fresh=True
            if not params.get("listBound") or more:
                stats.update(info)
            if more is False:
                stats["picker"]="conflict"
                return "ks_comments_scope"
            waiting_for_stamp=bool(not more and not params["when"]
                                   and info.get("listId")==info.get("listTitle")==1)
            if more:
                stats["exactTime"]=int(len(more)==18)
                params=dict(params,when=more,listBound=True)
        # The chooser response can arrive before its cards mount. Recheck
        # the DOM only on the existing bounded turns. A replacement list
        # invalidates the hint. Never use this as a publication timestamp.
        if (waiting_for_stamp and _origin(page.url)
                and _origin(page.url).path.rstrip("/")=="/article/comment"):
            shown=await page.evaluate(_PICK,dict(params,listBound=True,mode="stamp"))
            if isinstance(shown,str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{4}:[0-9]{2}(?::[0-9]{2})?",shown):
                stamp=_work_seconds(shown[:10]+" "+shown[10:])
                if stamp and stamp<=time.time():
                    waiting_for_stamp=False
                    stats.update(visibleTime=1,exactTime=int(len(shown)==18))
                    params=dict(params,when=shown,listBound=True)
        node=await find("row") if params["when"] else None
        if node is None:
            if (turn<3 and stats.get("scrolls",0)<2 and (fresh or not stats.get("scrolls"))
                    and stats.get("listId")==stats.get("listTitle")==0 and not params.get("listBound")
                    and _origin(page.url) and _origin(page.url).path.rstrip("/")=="/article/comment"):
                result=await page.evaluate(_PICK,dict(params,mode="advance"))
                if result in ("moved","end","heading","no_box","stalled","ambiguous","present"):
                    stats["scroll"]=result
                    if result=="moved":
                        stats["scrolls"]=stats.get("scrolls",0)+1
            continue
        # Pin the node and confirm it still belongs to the same row.
        if not await node.evaluate("(el,args)=>("+_PICK+")(args)===el",dict(params,mode="row")):
            return "ks_comments_scope"
        stats["picker"]="selecting"
        await node.click(timeout=1400)
        if not original["when"]:
            # Carry the verified chooser timestamp into the visible card
            # and comment chronology checks only after pinning the row.
            original.update(when=params["when"],listBound=True)
        stats["picker"]="selected"
        break
    else:
        if _origin(page.url) and _origin(page.url).path.rstrip("/")=="/article/comment":
            result=await page.evaluate(_PICK,dict(params,mode="diagnose"))
            if isinstance(result,dict):
                for field in ("dates","atTime","fullTitle","metrics","safe"):
                    if type(result.get(field)) is int:
                        stats[field]=result[field]
        return "ks_comments_entry"
    return ""


async def read_manager_comments(page,binding,aliases,expected,*,cover="",title="",caption="",published=0,
                                minute=False,reserved=frozenset(),counters=(),account_id=None):
    evidence=dict(ids=sorted(aliases),cover=cover,title=title)
    stats={}
    queue=asyncio.Queue(maxsize=12)
    chooser=[]
    selection_responses=set()
    root_requests=[]
    inline_requests={}
    inline_responses=[]
    def started(request):
        if stats.get("picker") not in ("selecting","selected"):
            return
        if not _root_route(request):
            # Observe only reads initiated by the picker, never construct
            # a reply URL or click an unverified reply action.
            origin=_origin(request.url)
            if (origin and request.method in ("GET","POST") and request.resource_type in ("xhr","fetch")
                    and re.search(r"/(?:get)?(?:repl(?:y|ies)|sub[-_]?comments?|child[-_]?comments?)[/_-]?(?:list|page|query|feed)/?$",
                                  origin.path,re.I) and not re.search(r"history|review|audit|hidden|moderation",origin.path,re.I)):
                fields=_reply_fields(request)
                if _ids(fields)==aliases and _one(fields,_REPLY_PARENTS) and len(inline_requests)<4:
                    inline_requests[id(request)]=(request,fields)
            return
        fields=_reply_fields(request,root_list=True)
        if _ids(fields)==aliases and _one(fields,_REPLY_PARENTS)=="":
            if len(root_requests)<12:
                root_requests.append(request)
            else:
                stats["rootRequestOverflow"]=1

    deadline=asyncio.get_running_loop().time()+12
    received=0
    blocked=""
    when=(datetime.fromtimestamp(published,timezone(timedelta(hours=8))).strftime(
        "%Y-%m-%d%H:%M" if minute else "%Y-%m-%d%H:%M:%S") if 0<published<=time.time() else "")

    def capture(response):
        nonlocal blocked
        inline=inline_requests.get(id(response.request))
        if not _response(response,replies=bool(inline)):
            return
        if response.status in (403,429,461,471):
            blocked="ks_comments_hold"
        elif response.status==401:
            blocked="ks_comments_login"
        if inline and inline[0] is response.request:
            if len(inline_responses)<4:
                inline_responses.append((response,inline[1]))
            return
        if not queue.full():
            queue.put_nowait(response)
            if stats.get("picker") in ("selecting","selected"):
                selection_responses.add(id(response))
            if response.status==200 and stats.get("picker")=="open" and len(chooser)<3 and _origin(response.request.url):
                chooser.append(response)

    async def check():
        if stats.get("replyStop"):
            return "ks_comments_login" if stats["replyStop"]=="login" else "ks_comments_hold"
        if blocked:
            return blocked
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
        nonlocal received,published,caption
        if error:=await check():
            return [],error
        await page.route("**/*",creator_only)
        # The network list frequently finishes before the table is mounted.
        for delay in (0,550,1100):
            if delay:
                await page.wait_for_timeout(delay)
            if error:=await check():
                return [],error
            found=await _locate(page,evidence,stats,expand=delay==550)
            if not found:
                if stats.get("work",0)>1 or stats.get("menu",0)>1:
                    break
                continue
            frame,node,kind=found
            if not _origin(frame.url) or not await node.is_visible():
                return [],"ks_comments_entry"
            if kind=="hover":
                await node.hover(timeout=1500)
                stats["hovered"]=1
                continue
            if kind=="expand":
                await node.click(timeout=1500)
                continue
            if kind=="work":
                page.on("response",capture)
                await node.click(timeout=2400)
            break
        # CP's interaction menu is collapsed on first render. Use only
        # the verified manager route, never the work title or public site.
        if not found or kind!="work":
            if stats.get("work") or stats.get("menu",0)>1 or stats.get("expand",0)>1:
                return [],"ks_comments_entry"
            # A verified CP work can lack a release date locally. Let the
            # CP chooser supply it, but never select by caption alone.
            # The works feed suppresses non-unique captions. Only recover a
            # local hint for an undated work. The picker must independently
            # prove ID + full title + timestamp before any row can be selected.
            undated=bool(not published and aliases and type(expected) is int and expected>0)
            if undated and not caption and type(account_id) is int and account_id>0:
                try:
                    caption=_undated_caption(account_id,aliases)
                except Exception:
                    stats["localCaption"]="unavailable"
                else:
                    stats["localCaption"]="candidate" if caption else "missing"
            recover=bool(undated and caption)
            can_select=bool(caption and when) or recover
            if not found and not can_select:
                return [],"ks_comments_entry"
            if error:=await check():
                return [],error
            frame=page
            page.on("request",started)
            page.on("response",capture)
            stats["manager"]=1
            nav=await page.goto(_MANAGE,wait_until="domcontentloaded",timeout=5500)
            if nav and nav.status>=400:
                return [],{401:"ks_comments_login",403:"ks_comments_hold",429:"ks_comments_hold"}.get(
                    nav.status,"ks_comments_response")
            if can_select:
                if recover:
                    stats["chooserTime"]=0
                params=dict(caption=caption,when=when,ids=sorted(aliases),counters=counters)
                error=await _select_video(page,params,stats,check,chooser)
                if error:
                    return [],error
                if recover:
                    stamp=params["when"]
                    published=_work_seconds(stamp[:10]+" "+stamp[10:])
                    if not published or not params.get("listBound") or stats.get("picker")!="selected":
                        return [],"ks_comments_entry"
                    stats["chooserTime"]=1
        reason="ks_comments_response"
        combined={}
        verified_pair=set()
        advanced=0
        gap=False
        for _ in range(12):
            if not combined and queue.empty() and stats.get("picker")=="open" and stats.get("videoList"):
                reason="ks_comments_entry"
                break
            try:
                response=await asyncio.wait_for(queue.get(),timeout=4 if not received else (1.2 if combined else 2.5))
            except asyncio.TimeoutError:
                break
            received+=1
            if response.status in (403,429,461,471):
                return [],"ks_comments_hold"
            if response.status==401:
                return [],"ks_comments_login"
            if response.status!=200 or not _origin(response.request.url):
                continue
            if stats.get("chooserTime") and id(response) not in selection_responses:
                # Ignore the default feed and picker metadata preceding selection.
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
                stats["other"]=stats.get("other",0)+1
                reason="ks_comments_scope"
                continue
            try:
                payload=await response.json()
            except Exception:
                continue
            data=payload.get("data",payload) if isinstance(payload,dict) else None
            explicit_comments=("commentList","comments","rootComments","rootCommentsV2",*_CHILD_LISTS)
            chooser_response=None
            if (stats.get("videoList") and isinstance(data,dict) and
                    not any(k in node for node in (data,payload) for k in explicit_comments)):
                chooser_response=_picker_stamp(payload,params)
            if not target and chooser_response is not None:
                reason="ks_comments_entry" if stats.get("picker")=="open" else reason
                continue
            selected_photos=(chooser_response not in (None,False) and
                             any(isinstance(data.get(k),list) for k in ("photoList","photoInfoList","photos","videoList","works","worksList")) and
                             not any(k in node for node in (data,payload) for k in _COMMENT_LISTS))
            if (target==aliases and (selected_photos or (_comment_counts_only(payload) and
                    not (_ids(payload,response=True)|_ids(data,response=True))-aliases))):
                if _ordinary_first_page(request,aliases):
                    root_requests[:]=[entry for entry in root_requests if entry is not request]
                stats["metadataResponses"]=stats.get("metadataResponses",0)+1
                continue
            stats["scoped"]=stats.get("scoped",0)+int(bool(target))
            page_rows,reason=parse_page(payload,target,aliases,expected,prior=combined,
                                        reserved=reserved,stats=stats,verified_pair=verified_pair)
            if reason=="ks_comments_scope" and stats.get("rejected")=="row":
                stats["afterSelect"]=int(id(response) in selection_responses)
            if (reason=="ks_comments_scope" and not combined and not gap and stats.get("rejected")=="row"
                    and target and stats.get("scoped")==1 and stats.get("extraNumber")==1 and not stats.get("extraText")
                    and (stats.get("picker")=="current" or id(response) in selection_responses)):
                if error:=await check():
                    return [],error
                bound=(len(root_requests)==1 and root_requests[0] is request and response.url==request.url and
                       not stats.get("rootRequestOverflow") and _ordinary_first_page(request,aliases))
                stats["selectedRootRequest"]=int(bound)
                if not bound:
                    fields=_reply_fields(request,root_list=True)
                    stats["rootIssue"]=("redirect" if response.url!=request.url else
                        "fields" if _ids(fields)!=aliases else "parent" if _one(fields,_REPLY_PARENTS)!="" else
                        "route" if not _root_route(request) else
                        "not_tracked" if not any(q is request for q in root_requests) else
                        "overlap" if len(root_requests)!=1 or stats.get("rootRequestOverflow") else "parameters")
                    if stats["rootIssue"]=="route":
                        stats["rootForm"]=_root_form(request)
                        stats["rootOperation"]=_root_operation(request)
                    if stats["rootIssue"] in ("route","parameters"):
                        rejected=_first_page_issue(fields,aliases)
                        stats["rootFirst"]=int(not rejected)
                        if rejected:
                            stats["rootParams"]=rejected
                            # Fixed categories only, no parameter names or values.
                            if "other" in rejected:
                                unknown=[k.replace("_","").lower() for k,v in fields.items()
                                         if _first_page_issue({"photoId":next(iter(aliases)),k:v},aliases)=="other"]
                                stats["extraFields"]=len(unknown)
                                stats["extraKinds"]="/".join(sorted({next((tag for tag in
                                    ("page","time","cursor","order","sort","reply","comment","token","client","source","type","filter","id")
                                    if tag in k),"other") for k in unknown}))
                confirmed=await _confirmed_visible(page,params,payload,target,aliases,expected,published,reserved,stats,
                                                   account_id=account_id if bound else None,page_bound=bound)
                if error:=await check():
                    return [],error
                if stats.get("localProof")=="matched" and (len(root_requests)!=1 or stats.get("rootRequestOverflow")):
                    return [],"ks_comments_scope"
                if confirmed:
                    stats.pop("rejected",None)
                    partial=(type(expected) is not int or len(confirmed)<expected or bool(stats.get("rootMore")))
                    remaining=deadline-asyncio.get_running_loop().time()-.45
                    if partial:
                        stats["replyBudgetMs"]=max(0,int(1000*remaining))
                        if stats.get("rootMore"):
                            stats["replyState"]="more_root_pages"
                        elif remaining<=1:
                            stats["replyState"]="budget"
                        elif stats.get("proof")!="visible_partial" or stats.get("rendered")!=stats.get("listRows") or stats.get("rendered")!=len(confirmed):
                            stats["replyState"]="root_proof"
                        elif stats.get("scoped")!=1 or stats.get("afterSelect")!=1:
                            stats["replyState"]="selection"
                        else:
                            stats["replyState"]="work_scope"
                    if partial and stats["replyState"]=="work_scope":
                        data=payload.get("data",payload)
                        lists=[data[k] for k in _COMMENT_LISTS if isinstance(data.get(k),list)]
                        numbers=set()
                        for entry in lists[0]:
                            numbers.update(_ids(entry,response=True))
                            if isinstance(entry.get("comment"),dict):
                                numbers.update(_ids(entry["comment"],response=True))
                        numbers-=aliases
                        if len(numbers)==1 and not numbers & reserved:
                            try:
                                if inline_requests and stats.get("childHint")=="positive":
                                    stats["replyState"]="inline_unconfirmed"
                                    replies,terminal=[],False
                                    if len(inline_requests)==1:
                                        replies,terminal=await asyncio.wait_for(
                                            _inline_replies(page,params,confirmed,numbers,aliases,lists[0],inline_responses,stats),
                                            timeout=min(remaining,1.65))
                                        if len(inline_requests)!=1 or len(inline_responses)!=1:
                                            replies,terminal=[],False
                                else:
                                    replies,terminal=await asyncio.wait_for(
                                        _expand_confirmed_replies(page,params,confirmed,numbers,aliases,published,stats),
                                        timeout=min(remaining,1.65))
                            except asyncio.TimeoutError:
                                stats["replyTimeout"]=1
                                if stats.get("replyState")=="waiting":
                                    if not stats.get("replyRequests"):
                                        stats["replyState"]="no_matching_request"
                                    elif stats.get("replyResponses"):
                                        stats["replyState"]="no_usable_response"
                                    else:
                                        stats["replyState"]="other_path" if stats.get("replyOtherPath") else "no_matching_response"
                                replies,terminal=[],False
                            except Exception:
                                stats["replyError"]=1
                                replies,terminal=[],False
                            if error:=await check():
                                return [],error
                            existing={r["comment_id"] for r in confirmed}
                            if replies and not any(r["comment_id"] in existing for r in replies):
                                stats["replyRows"]=len(replies)
                                confirmed=[*confirmed,*replies]
                                flags=[str(n[k]).lower() for n in (data,payload) for k in
                                       ("hasMore","has_more","hasNext") if k in n]
                                totals=[int(data[k]) for k in ("total","totalCount","commentCount")
                                        if re.fullmatch(r"[0-9]{1,12}",str(data.get(k)))]
                                partial=not (terminal and flags and all(v in ("0","false") for v in flags)
                                             and type(expected) is int and len(confirmed)==expected
                                             and all(n in (len(lists[0]),expected) for n in totals)
                                             and _all_replies_accounted(lists[0],replies))
                    return confirmed,("ks_comments_partial" if partial else "")
                return [],reason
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
            if not _origin(frame.url):
                return [],"ks_comments_scope"
            handle=await frame.evaluate_handle(_NEXT)
            button=handle.as_element()
            if button is None:
                break
            advanced+=1
            await button.click(timeout=2000)
        if error:=await check():
            return [],error
        if combined:
            stats.setdefault("replyState","no_rendered_root_proof")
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
            if stats.get("manager"):
                page.remove_listener("request",started)
            await page.unroute("**/*",creator_only)
        except Exception:
            pass
        logging.getLogger(__name__).info("KS creator comments responses=%d verified=%d state=%s controls=%s",
                                         received,len(rows),reason or "complete",stats)
    return rows,reason
