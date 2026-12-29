"""Verify video-channel comment response identity and success before accepting rows.

The native browser is the only source of responses. No new requests, guessed
endpoints, raw payload logs, or writes are introduced by this compatibility patch.
"""
from __future__ import annotations
import asyncio
import json
import re
import time
from urllib.parse import urlsplit, parse_qs
from .source_patch import transform_staged, source_file, replace_source

PATH="app/browser/channels_fetcher.py"
SHA="efad65040b8cd68f5206fbffe66e6702c6470b54"
ROW_KEYS=("commentInfo","comment_info","comment","comments","commentList",
          "comment_list","list","root_comments")
OBJECT_KEYS=("objectId","exportId","object_id","export_id","finderObjectId","finder_object_id",
             "finderExportId","finder_export_id")
CHILD_KEYS=("levelTwoComment","replyList","subComments","children")
_REPLY_FIELDS=CHILD_KEYS+("level_two_comment","reply_list","sub_comments")

def scalar(value):
    if type(value) is int and value>0:
        return str(value)
    if isinstance(value,str) and 0<len(value)<=512 and value.strip()==value:
        return value
    return ""

def ids(value):
    if not isinstance(value,dict):
        return set()
    return {v for key in OBJECT_KEYS if (v:=scalar(value.get(key)))}

_CANONICAL_TIME=("createtime","createTime","create_time","create_time_raw")
# Compare complete field names after normalizing lowerCamelCase and snake_case.
# Exclude work, moderation, relative, last-update and parent timestamps.
_TIME_KEYS=frozenset(("createtime","createtimeraw","createtimestamp","createdat","commenttime",
    "commenttimestamp","commentcreatetime","commentcreatetimestamp","commentcreatedat",
    "createtimems","createtimesec","commenttimems","commenttimesec","commentcreatetimems",
    "commentcreatetimesec","commenttimeus","createtimeus","commentdate","commentdatetime",
    "createtimestr","commenttimestr","commentcreatetimestr","createtimedesc","commenttimedesc",
    "createtimefmt","commenttimefmt","createtimeformat","commenttimeformat"))

def _comment_seconds(raw):
    """Only native absolute comment times. Never use collection or work time."""
    if isinstance(raw,dict) and set(raw)<= {"seconds","nanos"}:
        if type(raw.get("nanos",0)) is not int or not 0<=raw.get("nanos",0)<10**9:
            return 0
        raw=raw.get("seconds")
    if type(raw) is float and raw.is_integer():
        raw=int(raw)
    if type(raw) not in (int,str):
        return 0
    s=str(raw).strip()
    if re.fullmatch(r"[0-9]{10}(?:(?:[0-9]{3}){1,3}|\.[0-9]{1,9})?",s):
        stamp=int(s[:10])
    else:
        match=re.fullmatch(r"(20[0-9]{2})([-/.年])([0-9]{1,2})([-/.月])([0-9]{1,2})(日?)([T ])"
                           r"([0-9]{1,2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2})?",s)
        if not match:
            return 0
        year,sep,month,sep2,day,suffix,join,hour,minute,second,zone=match.groups()
        if (sep=="年" and (sep2!="月" or suffix!="日")) or (sep!="年" and (sep!=sep2 or suffix)):
            return 0
        if join=="T" and not zone:
            return 0
        from datetime import datetime
        try:
            absolute=f"{year}-{int(month):02d}-{int(day):02d}T{int(hour):02d}:{minute}:{second or '00'}"
            zone="+00:00" if zone=="Z" else zone or "+08:00"
            if int(zone[4:])>=60:
                return 0
            stamp=int(datetime.fromisoformat(absolute+zone).timestamp())
        except (ValueError,OverflowError):
            return 0
    return stamp if 1577836800<=stamp<=time.time()+300 else 0


def _row_times(row, shapes=None):
    stamps=set()
    minutes=set()
    found=False
    for key,value in row.items():
        if not isinstance(key,str):
            continue
        name=key.lower().replace("_","")
        if name not in _TIME_KEYS:
            if shapes is not None and ("time" in name or "date" in name or name.endswith("at")):
                family=name if name in ("time","timestamp","ctime","date","datetime","publishtime","addtime") else "other_time_field"
                _bump(shapes,family)
            continue
        found=True
        stamp=_comment_seconds(value)
        if stamp:
            if isinstance(value,str) and re.search(r"[T ][0-9]{1,2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})?$",value.strip()):
                minutes.add(stamp)
            else:
                stamps.add(stamp)
        elif shapes is not None:
            # Report only a bounded field family and type. Never copy keys,
            # calendar values, identities or response bodies into diagnostics.
            kind=("absent" if value in (None,"",0,"0") else "object" if isinstance(value,dict) else
                  "number" if type(value) in (int,float) or str(value).isdigit() else
                  "day_only" if re.fullmatch(r"20\d\d[-/.年]\d{1,2}[-/.月]\d{1,2}日?",str(value)) else
                  "short_date" if re.match(r"\d{1,2}[-/.月]\d{1,2}",str(value)) else "text")
            _bump(shapes,name+"_"+kind)
    if len(stamps)!=1 or minutes!={next(iter(stamps))//60*60}:
        stamps.update(minutes)
    if shapes is not None:
        if not found:
            _bump(shapes,"no_field")
        if len(stamps)>1:
            _bump(shapes,"conflict")
    return stamps


def _comment_fields(row,shapes=None):
    """Normalize one already-scoped comment. Never borrow from the parent."""
    clean=dict(row)
    times=_row_times(row,shapes)
    # The upstream parser takes the first nonempty field even on conflict.
    # Hand it one validated value or none, including when it would coerce
    # an invalid calendar date or a future timestamp to a positive number.
    for key in _CANONICAL_TIME:
        clean.pop(key,None)
    if len(times)==1:
        clean["createtime"]=next(iter(times))
    author=row.get("authorContact")
    if (not any(row.get(k) for k in ("nickname","userName","author_name"))
            and not (isinstance(author,dict) and author.get("nickname"))):
        names=[row.get(k) for k in ("nickName","authorNickname","authorNickName","commentNickname","commentNickName",
               "commentUserNickname","commenterNickname","fromNickname")]
        identity=("username","finderUsername","finder_username")
        actors={scalar(row.get(key)) for key in identity}-{""}
        for k in ("authorContact","author_contact","commentContact","commentUser","commentAuthor",
                  "commentUserInfo","commenter","fromContact","author"):
            profile=row.get(k)
            if isinstance(profile,dict):
                actors.update(scalar(profile.get(key)) for key in identity if scalar(profile.get(key)))
                names.extend(profile.get(n) for n in ("nickname","nickName","nick_name"))
        values={v.strip() for v in names if isinstance(v,str) and 0<len(v.strip())<=128}
        if len(actors)<=1 and len(values)==1:
            clean["nickname"]=next(iter(values))
    return clean


def _merge_reply_lists(row,previous,root,target):
    """The native flattener consumes only its first populated child list."""
    candidates=[row]
    if previous and {k:v for k,v in previous.items() if k not in _REPLY_FIELDS}=={
            k:v for k,v in row.items() if k not in _REPLY_FIELDS}:
        candidates.append(previous)
    keys=[k for k in _REPLY_FIELDS if isinstance(row.get(k),list)]
    merged={}
    rejected=set()
    for candidate in candidates:
        for k in _REPLY_FIELDS:
            children=candidate.get(k)
            if not isinstance(children,list):
                continue
            for child in children:
                if not isinstance(child,dict) or (ids(child) and ids(child)!=target):
                    continue
                names={scalar(child[i]) for i in ("commentId","comment_id","id") if i in child}
                if len(names)!=1 or (cid:=names.pop()) in ("","0",root):
                    continue
                owners={scalar(child[i]) for i in ("rootCommentId","root_comment_id") if i in child}
                parents={scalar(child[i]) for i in ("replyCommentId","parent_comment_id","reply_to")
                         if child.get(i) not in (None,"",0,"0")}
                if (owners and owners!={root}) or cid in parents or len(parents)>1 or (
                        not owners and parents and parents!={root}):
                    rejected.add(cid)
                    continue
                clean=_comment_fields(child)
                if merged.setdefault(cid,clean)!=clean:
                    rejected.add(cid)
    for k in keys:
        row.pop(k)
    if keys or merged:
        dest=next((k for k in keys if k in CHILD_KEYS),"levelTwoComment")
        row[dest]=[c for cid,c in merged.items() if cid not in rejected]


def fresh_channel_rows(rows, known):
    """Return new roots plus previously unseen replies on verified old roots."""
    fresh=[row for cid,row in rows.items() if cid not in known]
    seen=set(rows)
    pending={}
    for root,row in rows.items():
        for field in CHILD_KEYS:
            children=row.get(field)
            if not isinstance(children,list):
                continue
            for child in children:
                if not isinstance(child,dict):
                    continue
                keys={scalar(child[k]) for k in ("commentId","comment_id","id") if k in child}
                if len(keys)!=1 or not (cid:=keys.pop()) or cid=="0" or cid in known:
                    continue
                if root not in known:
                    # Native flattening will consume this thread directly.
                    seen.add(cid)
                    continue
                roots={scalar(child[k]) for k in ("rootCommentId","root_comment_id") if k in child}
                parents={scalar(child[k]) for k in ("replyCommentId","parent_comment_id","reply_to")
                         if child.get(k) not in (None,"",0,"0")}
                if (roots and roots!={root}) or len(parents)>1 or cid in parents or (
                        not roots and parents and parents!={root}):
                    seen.add(cid)
                    continue
                # Keep the native root linkage, but never expose a third
                # level to a second round of flattening by the caller.
                reply={k:v for k,v in child.items() if k not in CHILD_KEYS}
                reply["rootCommentId"]=root
                if pending.setdefault(cid,reply)!=reply:
                    seen.add(cid)
    fresh.extend(reply for cid,reply in pending.items() if cid not in seen)
    return fresh


def fill_channel_metadata(existing, incoming):
    """Only fill gaps in the same owned browser comment inside the write transaction."""
    if (existing.platform!="shipinhao" or existing.watch_id!=0 or
            existing.comment_id!=incoming.get("comment_id") or not existing.comment_id or
            not (existing.text or "").strip() or existing.text!=incoming.get("text") or
            (existing.reply_to or "")!=(incoming.get("reply_to") or "")):
        return False
    uid=existing.user_sec_uid or ""
    name=(existing.user_nickname or "").strip()
    candidate=incoming.get("user_nickname")
    candidate=candidate.strip() if isinstance(candidate,str) and len(candidate)<=128 else ""
    stamp=_comment_seconds(incoming.get("create_time"))
    if ((uid and uid!=incoming.get("user_sec_uid")) or (name and candidate and name!=candidate) or
            (existing.create_time and stamp and existing.create_time!=stamp)):
        return False
    changed=False
    if not name and candidate:
        existing.user_nickname=candidate
        changed=True
    if not existing.create_time and stamp:
        existing.create_time=stamp
        changed=True
    return changed


def request_ids(url, body):
    try:
        query=parse_qs(urlsplit(url).query,max_num_fields=100)
    except ValueError:
        return set()
    out={v for k in OBJECT_KEYS for raw in query.get(k,[]) if (v:=scalar(raw))}
    if isinstance(body,str) and len(body)<=256*1024:
        try:
            payload=json.loads(body)
        except ValueError:
            payload=None
        out.update(ids(payload))
        if isinstance(payload,dict):
            out.update(ids(payload.get("data")))
    return out

# Never rely on a title, list position or substring alone. Fallback evidence
# comes only from the current tab's official post list and expires with it.
def _assistant_path(url):
    """Only the native root and known same-origin micro apps, never URL substrings."""
    try:
        u=urlsplit(url)
        if u.scheme!="https" or u.netloc!="channels.weixin.qq.com" or u.fragment:
            return "",""
        match=re.fullmatch(r"/(?:(?:micro/(content|interaction)/)?cgi-bin/)?"
                           r"mmfinderassistant-bin/([A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/?",u.path)
        return ((match[1] or "root"),match[2]) if match else ("","")
    except (ValueError,TypeError):
        return "",""


def post_list(url):
    app,path=_assistant_path(url)
    return app in ("root","content") and bool(re.fullmatch(
        r"(?:post|statistic)/post_list(?:_v[1-9][0-9]?)?",path))


def _business_result(payload):
    """201 is also used for unsuccessful responses. Require a clear success
    code on the envelope, and reject contradictory nested status fields.
    """
    if not isinstance(payload,dict):
        return "invalid"
    codes=[]
    for obj in (payload,payload.get("baseResponse"),payload.get("base_response")):
        if not isinstance(obj,dict):
            continue
        if obj.get("success") is False:
            return "rejected"
        codes.extend(obj[k] for k in ("errCode","errcode","err_code","ret","retCode","code") if k in obj)
    data=payload.get("data")
    nested=[]
    if isinstance(data,dict):
        if data.get("success") is False:
            return "rejected"
        nested=[data[k] for k in ("errCode","errcode","err_code","ret","retCode","code") if k in data]
    if any(str(c).strip().lower() not in ("0","ok","success") for c in codes+nested):
        return "rejected"
    return "ok" if codes else "unknown"


def _auth_result(status,payload):
    if status in (401,403,429,461,471):
        return "denied"
    if status not in (200,201) or not isinstance(payload,dict):
        return "unknown"
    return _business_result(payload)


def _bump(counts,key):
    counts[key]=counts.get(key,0)+1


def _read_result(status,payload):
    if status not in (200,201):
        return "http_error"
    result=_business_result(payload)
    # Retain the native 200 response shape without an envelope code.
    return "ok" if status==200 and result=="unknown" else result


def _native_page(body,payload):
    """Confirm a native post page without retaining a URL or a request body."""
    if not isinstance(body,str) or len(body)>256*1024 or _business_result(payload)!="ok":
        return None
    try:
        request=json.loads(body)
    except (ValueError,RecursionError):
        return None
    data=payload.get("data")
    if not isinstance(request,dict) or not isinstance(data,dict):
        return None
    def number(source,*keys):
        values={str(source[k]) for k in keys if k in source}
        if len(values)==1:
            raw=values.pop()
            if re.fullmatch("[1-9][0-9]{0,6}",raw):
                return int(raw)
        return 0
    page=number(request,"currentPage","current_page")
    size=number(request,"pageSize","page_size")
    total=number(data,"totalCount","total_count")
    if not (page and 0<size<=500 and total and (page-1)*size<total):
        return None
    for fields,expected in ((("currentPage","current_page"),page),(("pageSize","page_size"),size)):
        if any(k in data for k in fields) and number(data,*fields)!=expected:
            return None
    arrays=[data[k] for k in ("list","post_list","object_list","objectList","object","feeds","posts")
            if isinstance(data.get(k),list) and data[k]]
    if len(arrays)!=1 or len(arrays[0])!=min(size,total-(page-1)*size):
        return None
    owners=set()
    for row in arrays[0]:
        if not isinstance(row,dict):
            return None
        keys={scalar(row.get(k)) for k in ("objectId","object_id")}-{"","0"}
        if not keys:
            keys={scalar(row.get(k)) for k in ("exportId","export_id")}-{"","0"}
        if len(keys)!=1 or keys & owners:
            return None
        owners.update(keys)
    return page,(total+size-1)//size


def post_identity(row):
    work=next((v for k in ("objectId","object_id","exportId","export_id","id") if (v:=scalar(row.get(k))) and v!="0"),"")
    desc=row.get("objectDesc") or row.get("object_desc") or row.get("desc")
    desc=desc if isinstance(desc,dict) else {}
    media=desc.get("media") or row.get("media")
    item=media[0] if isinstance(media,list) and media and isinstance(media[0],dict) else {}
    # The rendered list may choose the thumbnail and the short title.
    # Keep exact pairs for this one work, never title-only or URL prefixes.
    covers={v for source in (item,row) for key in ("coverUrl","thumbUrl","cover_url","thumb_url")
            if isinstance(v:=source.get(key),str) and v.startswith("https://") and len(v)<=4096}
    titles={" ".join(v.split()) for source in (desc,row)
            for key in ("description","shortTitle","short_title","title")
            if isinstance(v:=source.get(key),str) and 0<len(v.strip())<=512}
    return work,{(cover,title) for cover in covers for title in titles}


ENTRY_ROWS='tr,[role=row],li,[role=listitem],.post-item,.post-list-item,.feed-item,.finder-post-item,.weui-desktop-table__tr,.weui-desktop-table__row,.video-item,.post-card,div[data-row-key],div[data-rowkey],article,.weui-desktop-list__item,.finder-post-list__item,.post-list__item,.post-row,.video-card,.feed-card,.postItem,.feedItem,.videoItem,.postCard,div[data-object-id],div[data-export-id]'
# Indexed cards can be rendered using CSS modules or custom table elements.
ENTRY_ROWS+=',.weui-desktop-table__body-row,.weui-desktop-card__item,.finder-post-card,.finder-feed-item,div[data-objectid],div[data-exportid],div[data-finder-object-id],div[data-finder-export-id]'
ENTRY_ROWS+=', '+', '.join('div[class*="'+token+'"]' for token in
                         ('post-item_','postItem_','feed-item_','feedItem_','videoItem_','post-card_','postCard_','post-list-item_'))
# Do not treat arbitrary divs as works. Some indexed lists use generic
# rows rather than listitem roles. They still need a confirmed ID or a
# unique title + cover from the very same official post-list response.
_INDEXED_ROWS=(',[role=list] > div:not([role]),.weui-desktop-table__tbody > div,'
               'div[class*="list" i] > div:is([class*="item" i],[class*="row" i],[class*="card" i]),'
               'div[class*="table" i] > div[class*="row" i],'
               'div[class*="post" i] > div[data-id],div[class*="feed" i] > div[data-id],'
               'mp-table-row,mp-list-item,.weui-desktop-table__body > div[data-key],'
               'div:is([class*="item" i],[class*="card" i]):has(> [class*="cover" i]):has(> [class*="info" i])')
ENTRY_SELECTOR='button, a, [role="button"], [aria-label], [title], [class*="comment-count"], [class*="comment-btn"], li:text-is("评论管理"), [role="menuitem"]:text-is("评论管理"), [data-e2e="comment"], [class*="commentCount"], [class*="commentBtn"], [class*="comment-num"]'
ENTRY_SELECTOR+=', '+', '.join(f'{tag}:text-is("{label}")' for tag in ('span','div')
                              for label in ('评论管理','查看评论','查看全部评论','评论'))
ENTRY_SELECTOR+=', [class*="comment-action" i], [class*="commentAction"], [class*="comment-icon" i], [class*="commentIcon"]'
_INDEXED_COUNTERS=r', span:text-matches("^[0-9]{1,8}条评论$"), div:text-matches("^[0-9]{1,8}条评论$")'
_INDEXED_COUNTERS+=', span[class*="comment" i], div[class*="comment" i], [data-action="view-comments"]'
# Some counters expose the metric only on an immediate child icon.
# Select the wrapper, then require a single visible, named glyph, a
# numeric label and the same per-work identity checks as text controls.
_INDEXED_COUNTERS+=(', :is(div,span,button,[role=button]):has(> :is(i,span,svg)[class*="comment" i]),'
                    ' :is(div,span,button,[role=button]):has(> svg > use),'
                    ' [data-tooltip*="评论"],[data-original-title*="评论"],[data-title*="评论"],'
                    ' i[class*="comment" i],svg[class*="comment" i],svg:has(> use[href*="comment" i]),'
                    ' [class*="comment" i]:not(span,div,button,i,svg)')
ENTRY_MATCH=r"""(nodes, evidence) => {
    const {target,previews=[],aliases=[],indexed=false}=evidence;
    const accepted=new Set([target,...aliases]);
    const rowSelector=evidence.rowSelector;
    // A menu is a list of operations, not a nested list of works. A
    // genuine inner work (or any conflicting identity) still vetoes a click.
    const actionList='ul[role=menu],ol[role=menu],ul.action-menu,ul.operation-list,ul.weui-desktop-dropdown__list';
    const menuItem=e=>e.matches('li,[role=listitem]') && e.parentElement?.matches(actionList) &&
        !e.matches('.post-item,.post-list-item,.video-item,.post-card,.feed-item,[data-row-key],[data-rowkey]') &&
        !e.querySelector('img,video');
    const enclosing=e=>{
        let row=e?.closest(rowSelector);
        if(row && menuItem(row))row=row.parentElement.closest(rowSelector);
        return row;
    };
    const visibleRows=new Set(),linkedRows=new Set(),coveredRows=new Set(),titledRows=new Set();
    const paired=new Set(),shadow=new Set();
    let peerOverflow=0,duplicates=0,peers;
    // Locators see open shadow trees. Document.querySelectorAll alone can
    // count zero copies of a real work, or miss a duplicate in a sibling
    // component. Apply the same uniqueness check when pinning the node.
    const uniquePreview = row => {
        if(!peers){
            peers=[];
            const roots=[row.ownerDocument];
            let budget=16000;
            for(const root of roots){
                const elements=root.querySelectorAll('*');
                budget-=elements.length;
                if(budget<0){peerOverflow=1;return false;}
                for(const n of elements)if(n.shadowRoot)roots.push(n.shadowRoot);
                const candidates=root.querySelectorAll(rowSelector);
                if(roots.length>80 || peers.length+candidates.length>400){peerOverflow=1;return false;}
                peers.push(...candidates);
            }
            peers=peers.filter(p=>p.getClientRects().length && isTargetRow(p));
        }
        if(peers.length>1)duplicates=1;
        return !peerOverflow && peers.length===1 && peers[0]===row;
    };
    const isTargetRow = row => {
        if(!previews.length || !row.matches(rowSelector) ||
                [...row.querySelectorAll(rowSelector)].some(e=>!menuItem(e)))return false;
        const images=row.querySelectorAll('img,video[poster],[data-cover],[data-src],[data-original],[data-lazy-src]');
        const covers=row.querySelectorAll('[class*="cover" i],[class*="thumb" i],[style*="background"]');
        const labels=row.querySelectorAll('[title],[aria-label],td,span,p,div,[role=cell],[class*="title"],[class*="desc"]');
        if(images.length>12 || covers.length>12 || labels.length>100)return false;
        const urls=new Set([...images].flatMap(img=>[img.src,img.currentSrc,img.poster,img.dataset.cover,
            img.dataset.src,img.dataset.original,img.dataset.lazySrc]));
        const backgrounds=new Set([...covers].map(el=>getComputedStyle(el).backgroundImage));
        const texts=new Set([...labels].filter(el=>el.getClientRects().length && getComputedStyle(el).visibility==='visible')
            .flatMap(el=>[el.title,el.innerText,el.getAttribute("aria-label")])
            .filter(v=>typeof v==='string').map(v=>v.trim().replace(/\s+/g,' ')));
        const hasCover=cover=>urls.has(cover) || backgrounds.has('url("'+cover+'")');
        if(previews.some(([cover])=>hasCover(cover)))coveredRows.add(row);
        if(previews.some(([,title])=>texts.has(title)))titledRows.add(row);
        if(!previews.some(([cover,title])=>texts.has(title) && hasCover(cover)))return false;
        paired.add(row);
        if(row.getRootNode().host)shadow.add(row);
        return true;
    };
    const keys = ['objectId','exportId','object_id','export_id','finderObjectId','finder_object_id','finderExportId','finder_export_id'];
    const attrs = ['data-finder-objectid','data-finder-object_id','data-object-id','data-export-id','data-objectid','data-exportid','data-object_id','data-export_id','data-finder-object-id','data-finderobjectid','data-finder-export-id','data-finder-exportid','data-finderexportid'];
    const objectIds = el => {
        const out = new Set();
        for (const attr of attrs) {const v=el.getAttribute(attr);if(v)out.add(v);}
        if(el.matches(rowSelector)){
            // Generic row IDs are meaningful only for a work confirmed
            // in the current official post list. A conflicting ID blocks.
            const keysForRow=['data-row-key','data-rowkey'];
            if(indexed)keysForRow.push('data-id','data-key');
            for(const attr of keysForRow){
                const key=el.getAttribute(attr);
                if(key)out.add(key);
            }
        }
        const href=el.getAttribute('href');
        if(href)try{
            const u=new URL(href,document.baseURI);
            if(u.origin==='https://channels.weixin.qq.com'&&!u.username&&!u.password){
                const queries=[u.searchParams];
                if(/^#\/platform\/(post|interaction|comment)[/?]/.test(u.hash) && u.hash.includes('?'))
                    queries.push(new URLSearchParams(u.hash.slice(u.hash.indexOf('?')+1)));
                for(const params of queries)for(const k of keys)
                    for(const v of params.getAll(k))if(v)out.add(v);
            }
        }catch(_){}
        return out;
    };
    const indexes=[];
    let controls=0, unscoped=0, conflicts=0, glyphGate='';
    if(nodes.length>800)return {indexes,controls,unscoped,conflicts,overflow:true};
    for(let i=0;i<nodes.length;i++){
        const node=nodes[i], label=(node.innerText||'').trim();
        if(node===evidence.hovered)glyphGate='scope';
        const classes=String(node.getAttribute('class')||'');
        if(node.closest('[hidden],[aria-hidden=true],:disabled,[aria-disabled=true],form,[contenteditable=true]')||
           !node.getClientRects().length || getComputedStyle(node).visibility!=='visible')continue;
        if(evidence.scanRows){
            if(!node.matches(rowSelector) || enclosing(node.parentElement) || menuItem(node) ||
               [...node.querySelectorAll(rowSelector)].some(n=>!menuItem(n)))continue;
            visibleRows.add(node);
        }else{
            // The pinned native view also uses a plain li for its 评论管理
            // entry. Never click a container holding other controls.
            if(node.matches('li') && (label!=='评论管理'||node.querySelector(
                'a,button,input,textarea,select,form,[contenteditable=true],[role=button],[role=link]')))continue;
            const labels=[label,node.getAttribute('aria-label'),node.getAttribute('title')].filter(Boolean).map(v=>v.trim());
            const unsafe=/发送|回复|删除|编辑|关闭|开启|设置|举报|点赞|屏蔽|忽略|send|reply|delete|remove|edit|publish|toggle|disable|close|report|like|setting|block/i;
            let blocked=node.closest('[aria-pressed],[aria-checked],[role=switch],[role=checkbox]') || unsafe.test(label);
            for(let p=node;p && !blocked;p=p.parentElement){
                blocked=unsafe.test([p.id,p.getAttribute('class'),p.getAttribute('data-action'),
                    p.getAttribute('aria-label'),p.title,p.dataset.tooltip,p.dataset.originalTitle,p.dataset.title].join(' '));
                if(p.matches(rowSelector))break;
            }
            const tips='[role=tooltip],.weui-desktop-tooltip__bd,.weui-desktop-tooltip__inner,'+
                '.weui-desktop-popover__inner,.weui-desktop-popover__bd';
            if(blocked || node.closest(tips))continue;
            // A hover can reveal the only action label. Require either an
            // explicit accessible reference, a child, or a one-control WeUI
            // tooltip wrapper. A page-wide tooltip is never evidence.
            let described=false;
            if(evidence.indexedRoute && /comment/i.test(classes) && enclosing(node) &&
               evidence.hovered===node && !label && !node.closest('a,[data-action],[data-route],'+
                   '[class*="caption" i],[class*="title" i],[class*="desc" i]') &&
               !node.parentElement?.closest('button,[role=button],a') &&
               (node.matches('button,[role=button]') || getComputedStyle(node).cursor==='pointer') &&
               !node.querySelector('a,button,input,[role=button],[role=switch],[data-action],[aria-checked],[aria-pressed]')){
                const refs=(node.getAttribute('aria-describedby')||'').trim();
                const linked=new Set(node.querySelectorAll(tips));
                if(refs){
                    if(!/^[\w:-]{1,128}$/.test(refs))continue;
                    const matches=node.getRootNode().querySelectorAll('#'+CSS.escape(refs));
                    if(matches.length!==1 || !matches[0].matches(tips))continue;
                    linked.add(matches[0]);
                }
                const wrap=node.parentElement;
                if(wrap?.matches('.weui-desktop-tooltip,.weui-desktop-tooltip__wrp,.weui-desktop-popover,.weui-desktop-popover__wrp,[data-tooltip-wrapper]') &&
                   wrap.children.length===2){
                    for(const k of wrap.children)if(k!==node && k.matches(tips))linked.add(k);
                }
                const origin=enclosing(node);
                const hints=[...labels,node.dataset.tooltip,node.dataset.title,node.dataset.originalTitle,
                    node.dataset.content].filter(Boolean);
                // Some shadow components render the hint entirely in CSS.
                for(const part of ['::before','::after']){
                    const style=getComputedStyle(node,part);
                    if(style.display==='none' || style.visibility!=='visible' || style.opacity==='0')continue;
                    const text=style.content;
                    if(/^".*[\u4e00-\u9fff].*"$/.test(text))hints.push(text.slice(1,-1));
                }
                for(const tip of linked){
                    if(!tip.getClientRects().length || getComputedStyle(tip).visibility!=='visible' ||
                       getComputedStyle(tip).opacity==='0' || tip.closest('[hidden],[aria-hidden=true],[inert]') ||
                       tip.querySelector('button,a,input,[role=button],[data-action]') ||
                       (enclosing(tip) && enclosing(tip)!==origin))continue;
                    hints.push(tip.innerText.trim());
                }
                if(hints.length){
                    if(!hints.every(t=>/^(?:查看评论|查看全部评论|查看作品评论|评论管理|评论详情|评论列表|评论|作品评论)$/.test(t.trim())))continue;
                    described=true;
                }else if(!linked.size && !refs && !wrap?.matches('[data-action],[role=menuitem]') &&
                         ![...(wrap?.children||[])].some(k=>k!==node && k.matches(tips) && k.getClientRects().length) &&
                         !node.querySelector('[title],[aria-label],[data-tooltip],[onclick]') &&
                         !node.closest('[onclick],[role=menuitem],[data-url],[data-href],[data-link]')){
                    const explicit=/(?:^|\s)(?:view-comments?|comment-(?:list|detail|view)|icon-view-comments?)(?:\s|$)/i.test(classes);
                    // Shadow cards may separate the static metric from the
                    // drawer glyph. Require both on the same unique card and
                    // re-evaluate the action count after hover and at click.
                    const symbol=/(?:^|\s)(?:(?:(?:weui[-_]desktop|finder|post|video)[-_]+)?icon(?:[-_]+(?:btn|common|outline|line|post|video))?[-_]*comments?|comments?[-_]*icon)(?:[-_]+(?:line|outline|normal|fill|list|detail))?(?:\s|$)/i;
                    const changes=/write|add|create|open|switch|cancel|ban|hide|pin|manage|config|operation|permission|submit|compose|allow|forbid|mute|restrict|modify|change|关闭|允许|禁止|发表|权限|操作|设置/i;
                    // Native glyph sets can put the icon family in a separate
                    // class and end the symbol name in "-comment". Restrict
                    // this shape to an inert, empty glyph with a passive peer.
                    const terminal=/(?:^|\s)(?:(?:weui|wx|mp|finder|native|desktop|channels?|sns|post|feed|video|item|list|data|stat|icon|iconfont|common|drawer|detail|btn|view|outline|default|normal|line|fill|small|toolbar)[-_]+){1,8}comments?$/i.test(classes) &&
                        node.matches('i,[class*="icon" i]') && !node.childElementCount &&
                        !node.matches('[role],[tabindex],[aria-label],[title],[data-tooltip],[data-title],[data-original-title]') &&
                        !/toggle|push|enable|silent|filter|input|limit|lock|save|notify|clear|sort|audit|review|mark[-_]|link|destroy/i.test(classes);
                    // On some native cards two separate pictograms denote
                    // comments. Only trust the toolbar version when the
                    // passive one independently matches the official count.
                    const count=evidence.nativeCount;
                    const family=/(?:^|\s)(?:[a-z0-9]+[-_]+)*(?:icon|iconfont|weui|wx|mp|finder|channels?)[-_]+(?:[a-z0-9]+[-_]+)*comments?$/i;
                    const forbidden=/toggle|push|enable|silent|filter|input|limit|lock|save|notify|clear|sort|audit|review|mark[-_]|link|destroy|post[-_]new|[-_](?:new|off|on|set)[-_]|del[-_]|unpin|hide|deny|adjust|quick|permissions?|open|write|postreply/i;
                    const pairedGlyph=Number.isInteger(count) && count>0 && !node.childElementCount &&
                        node.matches('i,[class*="icon" i]') && /[-_]comments?$/i.test(classes) &&
                        !node.matches('[role]:not([role=img]),[data-content],[aria-live],[aria-disabled]') &&
                        !forbidden.test(classes) && !changes.test(classes.replace(/operation(?=[-_])/ig,'')) &&
                        (family.test(classes) || /(?:^|\s)(?:weui|iconfont|icon)[\w-]*\s/i.test(classes));
                    glyphGate=pairedGlyph?'counter_peer':terminal||symbol.test(classes)?'named_peer':'unrecognized';
                    if(!pairedGlyph && changes.test(classes))continue;
                    described=explicit;
                    if(!described && origin.getRootNode().host && uniquePreview(origin) &&
                       (symbol.test(classes) || terminal || pairedGlyph) && node.matches('i,svg,span,div,mp-icon,weui-icon') &&
                       getComputedStyle(node).cursor==='pointer' &&
                       !node.closest('[role=link],[aria-haspopup],[aria-expanded],[aria-controls],[disabled],'+
                           '[data-action],[data-route],[data-command],[data-event],form,[contenteditable]') &&
                       !node.querySelector(':not(path,use,g)') &&
                       !wrap?.querySelector(tips) && !wrap?.matches('[title],[aria-label],[data-tooltip]')){
                        const peers=[...origin.querySelectorAll('[class*="comment" i]')].filter(e=>
                            e.getClientRects().length && getComputedStyle(e).visibility==='visible' &&
                            !e.closest('[hidden],[aria-hidden=true],[inert]'));
                        const second=peers.find(e=>e!==node);
                        let corroborated=false;
                        if(pairedGlyph && peers.length===2 && second && !second.contains(node) && !node.contains(second) &&
                           second.matches('i,svg,span,div,[class*="icon" i]') && !second.closest('a,button,form,[role=button]')){
                            for(let el=second,d=0;el && d<3 && el!==origin && !el.contains(node);d++,el=el.parentElement){
                                if(el.querySelector('a,button,input,textarea,[data-action],[role=button],[role=switch]') ||
                                   el.closest('[hidden],[aria-hidden=true],[inert],[role=menu]'))break;
                                const metric=/^(?:评论(?:数)?\s*)?([1-9]\d{0,7})\s*(?:条(?:评论)?|次)?$/.exec((el.innerText||'').trim());
                                if(metric && Number(metric[1])===count && getComputedStyle(el).cursor!=='pointer'){
                                    corroborated=true;break;
                                }
                            }
                        }
                        glyphGate=peers.length!==2?'ambiguous_peers':corroborated?'matched_count':'no_count_match';
                        const related=[node,wrap,second,...node.querySelectorAll('*')].filter(Boolean);
                        const clean=related.every(e=>{
                            const hint=[e.id,e.getAttribute('class'),e.getAttribute('title'),e.getAttribute('aria-label'),
                                e.dataset.tooltip,e.dataset.content,e.getAttribute('href'),e.getAttribute('xlink:href')].join(' ');
                            const checked=corroborated?hint.replace(/\boperations?\b|operation(?=[-_])/ig,''):hint;
                            return !unsafe.test(hint) && !changes.test(checked) && (!corroborated || !forbidden.test(hint)) &&
                                !e.matches('[data-action],[onclick],[aria-pressed],[aria-checked],[role=switch],[role=checkbox]');
                        });
                        described=(corroborated || symbol.test(classes) || terminal) &&
                            peers.length===2 && peers.includes(node) && second && clean &&
                            (!(terminal || corroborated) || (!node.matches('[data-content]') && !node.closest('[aria-live],[role=menu]') &&
                                !origin.querySelector('form,textarea,[contenteditable=true]') &&
                                ![...origin.querySelectorAll('[class*="comment" i]')].some(e=>e!==node &&
                                    e.getClientRects().length && e.matches('button,a,[role=button],[aria-pressed],[aria-checked]')))) &&
                            getComputedStyle(second).cursor!=='pointer' &&
                            !second.closest('button,a,[role=button],[role=link],form,[contenteditable]') &&
                            !second.matches('[title],[aria-label],[data-tooltip],[data-title],[data-original-title]') &&
                            !second.querySelector('button,a,[role=button],[data-action],input');
                    }
                }
            }
            const knownLabel=labels.some(v=>/^(评论|评论管理|查看评论|查看全部评论|评论\s*[（(]?\d+[）)]?|\d+\s*评论)$/.test(v)) ||
                (indexed && labels.some(v=>/^\d{1,8}条评论$/.test(v)) && !!enclosing(node) &&
                 (node.matches('button,[role=button]') ||
                  !!node.closest('[class*="comment" i],[class*="metric" i],[class*="stat" i]')) &&
                 !node.closest('[class*="title" i],[class*="desc" i],[class*="caption" i],a'));
            const knownClass=/(^|\s)[\w-]*comment(?:-(?:count|btn|num)|Count|Btn)[\w-]*(\s|$)/.test(classes) ||
                node.getAttribute('data-e2e')==='comment';
            const metric=indexed && (node.getAttribute('data-action')==='view-comments' ||
                /(?:^|\s)(?:(?:post|feed|video|stat)[_-]+)?comment(?:s|[-_]?(?:number|total|metric))?(?:\s|$)/i.test(classes)) &&
                !node.closest('[class*="title" i],[class*="desc" i],[class*="caption" i]') &&
                !node.querySelector('[data-action],input,textarea,[aria-pressed],[aria-checked],[role=switch]');
            const number=/^\d{1,8}$/.test(label);
            let iconMetric=false;
            if(evidence.indexedRoute && number && enclosing(node) && node.matches('span,div,button,[role=button]') &&
               !node.closest('a,[class*="title" i],[class*="desc" i],[class*="caption" i]') &&
               !node.parentElement?.closest('button,[role=button],[role=menuitem]') &&
               !node.querySelector('[data-action],[onclick],[aria-pressed],[aria-checked],[role=switch],[role=checkbox]') &&
               (!node.dataset.action || node.dataset.action==='view-comments')){
                const glyphs=[...node.querySelectorAll(':scope > i,:scope > svg,:scope > span[class*="icon" i]')];
                const glyph=glyphs[0],use=glyph?.querySelector(':scope > use');
                const symbol=use?.getAttribute('href')||use?.getAttribute('xlink:href')||'';
                const named=/(?:^|\s)(?:[\w-]+[-_])?icon[-_]?comments?(?:\s|$)/i;
                const hint=[node.dataset.tooltip,node.dataset.originalTitle,node.dataset.title,...labels.slice(1)]
                    .filter(Boolean).map(s=>s.trim());
                const safeHint=s=>/^(?:查看)?评论(?:数|管理|详情)?$/.test(s);
                iconMetric=glyphs.length<=1 && node.childElementCount<=2 && hint.every(safeHint) &&
                    (!glyph || (glyph.getClientRects().length && getComputedStyle(glyph).visibility==='visible' &&
                     !unsafe.test([glyph.id,glyph.getAttribute('class'),glyph.getAttribute('aria-label'),glyph.title,
                         glyph.dataset.tooltip,glyph.dataset.title,symbol].join(' ')))) &&
                    ((glyph && named.test(glyph.getAttribute('class')||'')) ||
                     (/^#[\w-]+$/.test(symbol) && named.test(symbol.slice(1))) ||
                     hint.length>0);
            }
            const counter=number && (iconMetric || metric ||
                /(?:^|\s)[\w-]*comment(?:-?(?:action|icon))[\w-]*(?:\s|$)/i.test(classes));
            // The number itself can be a static sibling of an interactive
            // comment glyph. A static icon and number are not an action.
            let iconOnly=false;
            const group=node.parentElement;
            if(evidence.indexedRoute && !label && enclosing(node) && group?.matches('div,span') &&
               node.matches('i,svg,span,div') && getComputedStyle(node).cursor==='pointer' &&
               getComputedStyle(group).cursor!=='pointer' && /^\d{1,8}$/.test(group.innerText.trim()) &&
               group.childElementCount<=2 && !group.closest('button,a,[role=button],[role=menuitem],'+
                    '[class*="title" i],[class*="desc" i],[class*="caption" i],[data-action]') &&
               !group.querySelector('a,button,input,form,select,textarea,[role=button],[role=switch],'+
                    '[aria-pressed],[aria-checked],[data-action],[data-route],[data-url],[contenteditable]')){
                const hints=[node.title,node.getAttribute('aria-label'),node.dataset.tooltip,node.dataset.originalTitle,
                    node.dataset.title,group.title,group.getAttribute('aria-label')].filter(v=>typeof v==='string' && v.trim());
                const ref=node.querySelector(':scope > use')?.getAttribute('href')||'';
                const commentIcon=/(?:^|\s)(?:[\w-]+[-_])?icon[-_]?comments?(?:\s|$)/i;
                const marked=commentIcon.test(classes) || (/^#[\w-]+$/.test(ref) && commentIcon.test(ref.slice(1)));
                const count=[...group.children].filter(e=>e!==node);
                iconOnly=(marked || hints.some(v=>/^(?:查看评论|评论管理|查看全部评论)$/.test(v.trim()))) &&
                    hints.every(v=>/^(?:评论|查看评论|评论管理|查看全部评论)$/.test(v.trim())) &&
                    !unsafe.test(ref) && !node.querySelector('[title],[aria-label],[data-tooltip]') &&
                    count.every(e=>e.matches('span,div,small,b') && e.innerText.trim()===group.innerText.trim() &&
                        e.getClientRects().length && getComputedStyle(e).visibility==='visible' &&
                        !e.matches('[hidden],[aria-hidden=true]') && !e.querySelector('i,svg,img'));
            }
            if(!knownLabel && !counter && !iconOnly && !described && !(knownClass && /^\d*$/.test(label)))continue;
            if(counter && node.querySelector('[aria-pressed],[aria-checked],[role=switch],[role=checkbox]'))continue;
            if(counter || (!node.matches('button,a,[role=button],li,[role=menuitem],[aria-label],[title]') && !knownClass)){
                const ownButton=iconMetric && node.matches('button,[role=button]');
                if(!indexed || !enclosing(node) || (!ownButton && getComputedStyle(node).cursor!=='pointer') ||
                   (!ownButton && node.closest('button,a,[role=button],[role=menuitem]')) ||
                   node.parentElement?.closest('li')?.innerText.trim()==='评论管理' ||
                   node.querySelector('a,button,input,textarea,select,form,[role=button],[contenteditable]'))continue;
            }
            const link=node.closest('a[href]');
            if(link){
                let dest;
                try{dest=new URL(link.getAttribute('href'),document.baseURI);}catch(_){continue;}
                if(dest.origin!=='https://channels.weixin.qq.com'||dest.username||dest.password||
                   !['/platform/comment','/platform/interaction/comment'].includes(dest.pathname.replace(/\/$/,'')))continue;
            }
            controls++;
        }
        let scope=node, scoped=false;
        // A row's action menu may itself be a list. Only cross a menu
        // boundary inside a single work row, never a list of works.
        const workRow=enclosing(node);
        for(let depth=0;scope&&depth<10;depth++,scope=scope.parentElement){
            if(scope.matches('body,html,main,table,tbody,header,nav'))break;
            if(scope.matches('ul,ol') && (!workRow || !workRow.contains(scope) ||
               !scope.matches('[role=menu],.action-menu,.operation-list,.weui-desktop-dropdown__list')))break;
            const ids=objectIds(scope);
            const descendants=scope.querySelectorAll('a[href],[data-row-key],[data-rowkey],'+attrs.map(a=>'['+a+']').join(','));
            if(descendants.length>60)break;
            for(const child of descendants)for(const v of objectIds(child))ids.add(v);
            // Include the enclosing row even for a button with its own ID.
            // A nested link must not override conflicting row evidence.
            const row=enclosing(scope);
            if(row && (row!==scope || enclosing(row.parentElement)))continue;
            if(evidence.scanRows && ids.size)linkedRows.add(scope);
            if(!ids.size && isTargetRow(scope)){
                // A duplicate rendering must not choose a row by position.
                if(!uniquePreview(scope))break;
                // A host with a conflicting identity, action or a second
                // enclosing work is not an independent list component.
                let safe=true;
                for(let host=scope.getRootNode().host;host;host=host.getRootNode().host){
                    if(host.closest(rowSelector) || host.closest('a,button,form,nav,[hidden],[aria-hidden=true],'+
                        '[data-action],[role=button],[contenteditable=true]') ||
                        [...objectIds(host)].some(v=>!accepted.has(v))){safe=false;break;}
                }
                if(!safe)break;
                ids.add(target);
            }
            if(!ids.size && row)break;
            if(ids.size){
                scoped=true;
                if([...ids].every(id=>accepted.has(id)))indexes.push(i);
                else conflicts++;
                break;
            }
        }
        if(!scoped)unscoped++;
    }
    return {indexes:indexes.filter(i=>!indexes.some(j=>i!==j && nodes[j].contains(nodes[i]) &&
        nodes[j].matches('button,a,[role="button"]'))),controls,unscoped,conflicts,overflow:false,
        glyphGate,hoveredIndex:evidence.hovered?nodes.indexOf(evidence.hovered):-1,
        visible:visibleRows.size,linked:linkedRows.size,covers:coveredRows.size,titles:titledRows.size,
        paired:paired.size,shadow:shadow.size,duplicates,peerOverflow};
}"""

async def open_scoped_entry(page, target, click, probe=None, *, _tip=None):
    if not scalar(target):
        return "missing"
    # Only the official top-level page and its own HTTPS frames are evidence.
    if not _channels_frame(page):
        return "missing"
    if probe and (probe.object_id!=target or probe.hard_error or probe.verified):
        return "changed"
    evidence={"target":target,"rowSelector":ENTRY_ROWS,"previews":probe.previews() if probe else [],
              "indexed":bool(probe and probe.indexed_target()),
              "aliases":probe.entry_aliases() if probe else []}
    selector=ENTRY_SELECTOR
    if evidence["indexed"] and probe.route_target and probe.post_route:
        evidence["indexedRoute"]=True
        evidence["nativeCount"]=probe.target_count()
        evidence["rowSelector"]+=_INDEXED_ROWS
        selector+=_INDEXED_COUNTERS
    matches=[]
    controls=unscoped=conflicts=0
    incomplete=len(page.frames)>12
    for frame in page.frames[:12]:
        if not await _trusted_frame(page,frame):
            continue
        try:
            loc=frame.locator(selector)
            proof=dict(evidence,hovered=_tip[1]) if _tip and _tip[0]==frame else evidence
            found=await loc.evaluate_all(ENTRY_MATCH,proof)
            if _tip and _tip[0]==frame and probe:
                phase="video" if probe.post_route.endswith("/list") else "article"
                probe.entry_scans.setdefault(phase,{}).update(
                    glyphGate=found.get("glyphGate") or "not_in_scan",hasCount=bool(evidence.get("nativeCount")))
            controls+=found["controls"]
            unscoped+=found["unscoped"]
            conflicts+=found["conflicts"]
            incomplete=incomplete or found["overflow"] or found.get("peerOverflow") or found.get("duplicates")
            for index in found["indexes"]:
                # A virtualized list can insert other controls between the
                # full scan and the click. A positional locator would then
                # point elsewhere. Keep only the exact matched hover handle.
                if _tip:
                    same=_tip[0]==frame and found.get("hoveredIndex")==index
                    candidate=_tip[1].as_element() if same else None
                else:
                    candidate=loc.nth(index)
                matches.append((frame,candidate))
                if len(matches)>1:
                    return "ambiguous"
        except Exception:
            incomplete=True
    if probe and probe.post_route:
        phase="video" if probe.post_route.endswith("/list") else "article"
        stats=probe.entry_scans.setdefault(phase,{})
        stats.update(indexed=probe.route_target,controls=controls,
                     unscoped=unscoped,conflicts=conflicts,matches=len(matches))
    if incomplete:
        return "scan_incomplete"
    if not matches:
        # A global "评论管理" button can already be visible while the
        # indexed work's own control is still hidden until hover.
        if (probe and probe.post_route and probe.route_target and evidence["indexed"] and not probe.overflow
                and not stats.get("hover") and on_post_list(page.url,probe.post_route,allow_query=True)):
            revealed=await _reveal_post_controls(page,probe,evidence,stats)
            if isinstance(revealed,tuple):
                try:
                    return await open_scoped_entry(page,target,click,probe,_tip=revealed)
                finally:
                    await revealed[1].dispose()
            if revealed:
                return await open_scoped_entry(page,target,click,probe)
        if not controls:
            return "no_control"
        if unscoped:
            return "unscoped"
        if conflicts:
            return "identity_mismatch"
        return "missing"
    frame,candidate=matches[0]

    def changed(reason):
        if probe and probe.post_route:
            stats["recheck"]=reason
        return "changed"

    def same_work():
        return (_channels_frame(page) and (not probe or (
            not probe.hard_error and not probe.verified and not probe.overflow and
            probe.previews()==evidence["previews"] and probe.indexed_target()==evidence["indexed"] and
            probe.entry_aliases()==evidence["aliases"])) and
            (not _tip or (_tip[0]==frame and probe and probe.route_target and
             probe.target_count()==evidence.get("nativeCount") and
             on_post_list(page.url,probe.post_route,allow_query=True))))

    try:
        if candidate is None:
            return changed("different_node")
        if not await _trusted_frame(page,frame):
            return changed("frame")
        if not same_work():
            return changed("work")
        if _tip:
            evidence=dict(evidence,hovered=_tip[1])
        if not await candidate.is_visible():
            return changed("not_visible")
        if _tip:
            # Run the identical selector in the original frame. Recheck
            # uniqueness across the live controls, including ones inserted
            # since hover. The retained node itself must still be the winner.
            fresh=await frame.locator(selector).evaluate_all(ENTRY_MATCH,evidence)
            winner=fresh.get("hoveredIndex",-1)
            stats.update(finalGate=fresh.get("glyphGate") or "absent",
                         finalMatches=len(fresh["indexes"]),finalControls=fresh["controls"])
            if (fresh.get("overflow") or fresh.get("peerOverflow") or fresh.get("duplicates") or
                    winner<0 or fresh["indexes"]!=[winner]):
                return changed("list")
        elif await candidate.evaluate("(node,arg)=>("+ENTRY_MATCH+")([node],arg).indexes",evidence)!=[0]:
            return changed("control")
        if not same_work():
            return changed("work_after_scan")
        if _tip:
            stats["recheck"]="pinned"
        await click(candidate,page=page,timeout=2500)
        return "opened"
    except Exception:
        return "click_failed"

_PREVIEW_COUNTS=r"""(nodes,previews)=>{
    const counts={artSeen:0,titleSeen:0,overLimit:0};
    if(nodes.length>1800){counts.overLimit=1;return counts;}
    for(const n of nodes){
        if(!n.getClientRects().length || getComputedStyle(n).visibility!=='visible' ||
            n.closest('nav,aside,form,dialog,[aria-hidden=true]'))continue;
        const src=[n.src,n.currentSrc,n.poster,n.dataset.src,n.dataset.original,n.dataset.lazySrc,n.dataset.cover];
        const art=getComputedStyle(n).backgroundImage;
        if(previews.some(([u])=>src.includes(u) || art==='url("'+u+'")'))counts.artSeen++;
        const text=[n.title,n.getAttribute('aria-label'),n.innerText].filter(v=>v && v.length<=640)
            .map(v=>v.trim().replace(/\s+/g,' '));
        if(previews.some(([,t])=>text.includes(t)))counts.titleSeen++;
    }
    return counts;
}"""


# Diagnostic totals only. Do not collect titles, identifiers or attribute values.
_ROW_CONTROL_COUNTS=r"""(row,pick)=>{
    const candidates=[];
    const counts={numbers:0,pointers:0,glyphs:0,hints:0,hiddenHints:0,more:0,innerRoots:0,
                  hintActions:0,hintLabels:0,hintNumbers:0,hintLinks:0};
    for(const n of [...row.querySelectorAll('*')].slice(0,240)){
        if(n.shadowRoot)counts.innerRoots++;
        const text=(n.innerText||'').trim();
        const hint=/评论|comment/i.test([n.getAttribute('class'),n.getAttribute('title'),n.getAttribute('aria-label'),
            n.getAttribute('data-tooltip'),n.getAttribute('data-title'),n.getAttribute('data-original-title'),
            n.matches('use') && (n.getAttribute('href')||n.getAttribute('xlink:href'))].join(' '));
        if(!n.getClientRects().length || getComputedStyle(n).visibility!=='visible'){
            if(hint)counts.hiddenHints++;
            continue;
        }
        if(hint){
            counts.hints++;
            if(n.matches('button,[role=button]') || getComputedStyle(n).cursor==='pointer'){
                counts.hintActions++;
                if(!text && /comment/i.test(n.getAttribute('class')||'') &&
                   !n.closest('a,form,[contenteditable],[role=switch],[aria-pressed],[aria-checked],[data-action],'+
                       '[hidden],[aria-hidden=true],:disabled,[aria-disabled=true],[inert]') &&
                   !n.querySelector('button,a,input,[role=button],[data-action]'))candidates.push(n);
            }
            if(n.matches('[title],[aria-label],[data-tooltip],[data-title],[data-original-title]'))counts.hintLabels++;
            if(/^\d{1,8}$/.test(text))counts.hintNumbers++;
            if(n.closest('a'))counts.hintLinks++;
        }
        if(n.matches('i,svg,[class*="icon" i]'))counts.glyphs++;
        if(/^更多(?:操作)?$/.test(text))counts.more++;
        if(/^\d{1,8}$/.test(text)){
            counts.numbers++;
            if(n.matches('button,[role=button]') || getComputedStyle(n).cursor==='pointer')counts.pointers++;
        }
    }
    if(pick)return candidates.length===1 && counts.hintActions===1?candidates[0]:null;
    return counts;
}"""


async def _reveal_post_controls(page,probe,evidence,stats):
    """Hover once inside the unique indexed row. Never click the row itself."""
    rows=[]
    args={**evidence,"scanRows":True}
    shape=dict(visible=0,linked=0,covers=0,titles=0,paired=0,shadow=0,duplicates=0,peerOverflow=0)
    try:
        for frame in page.frames[:12]:
            if not await _trusted_frame(page,frame):
                continue
            loc=frame.locator(evidence["rowSelector"])
            found=await loc.evaluate_all(ENTRY_MATCH,args)
            if found["overflow"]:
                return False
            for key in shape:
                shape[key]+=found.get(key,0)
            rows.extend((frame,loc.nth(i)) for i in found["indexes"])
        stats.update(shape,rows=len(rows))
        if not rows and evidence["previews"] and "artSeen" not in stats:
            # Counts only, no URLs or captions. Distinguish a missing row
            # selector from an absent preview on a virtualized page.
            for frame in page.frames[:12]:
                if not await _trusted_frame(page,frame):
                    continue
                sources=frame.locator('img,video[poster],[data-cover],[data-src],[data-original],[data-lazy-src],'
                                      '[style*="background"],[class*="cover" i],[class*="thumb" i],'
                                      '[class*="title" i],[class*="desc" i],span,p,td,[title],[aria-label]')
                for k,v in (await sources.evaluate_all(_PREVIEW_COUNTS,evidence["previews"])).items():
                    stats[k]=stats.get(k,0)+v
        if len(rows)!=1 or len(page.frames)>12 or shape["peerOverflow"] or shape["duplicates"] or shape["paired"]>1:
            return False
        frame,row=rows[0]
        if not await _trusted_frame(page,frame):
            return False
        handle=await row.element_handle(timeout=600)
        try:
            if (not handle or await handle.evaluate("(node,arg)=>("+ENTRY_MATCH+")([node],arg).indexes",args)!=[0]
                    or not on_post_list(page.url,probe.post_route,allow_query=True)
                    or probe.hard_error or probe.verified or probe.overflow or not probe.route_target
                    or not probe.indexed_target() or probe.entry_aliases()!=evidence["aliases"]
                    or probe.previews()!=evidence["previews"]):
                return False
            stats["hover"]="attempted"
            await handle.hover(timeout=1100)
            await asyncio.sleep(0.35)
            stats["hover"]="done"
            if not probe.verified and not probe.hard_error and on_post_list(page.url,probe.post_route,allow_query=True):
                try:
                    counts=await handle.evaluate(_ROW_CONTROL_COUNTS)
                    stats["rowControls"]=counts
                    # A single class-only interactive glyph on an already
                    # matched work may expose a tooltip. Hover only, then
                    # repeat the normal identity and action checks.
                    if (counts.get("hintActions")==1 and not counts.get("hintLabels") and not counts.get("hintLinks")
                            and not counts.get("pointers") and not probe.overflow and not probe.hard_error
                            and await handle.evaluate("(node,arg)=>("+ENTRY_MATCH+")([node],arg).indexes",args)==[0]):
                        candidate=await handle.evaluate_handle(_ROW_CONTROL_COUNTS,True)
                        try:
                            icon=candidate.as_element()
                            if icon and await _trusted_frame(page,frame) and not probe.verified and not probe.hard_error:
                                stats["hintHover"]="attempted"
                                await icon.hover(timeout=700)
                                await asyncio.sleep(0.35)
                                stats["hintHover"]="done"
                                stats["hoverShape"]=await icon.evaluate("""n=>({
                                    groupNumber:/^[0-9]+$/.test((n.parentElement?.innerText||'').trim()),
                                    icon:n.matches('i,svg,[class*="icon" i]'),
                                    commentIcon:n.matches('.icon-comment,.comment-icon,.weui-desktop-icon-comment'),
                                    namedFirst:/icon[-_]*comments?/i.test(n.getAttribute('class')||''),
                                    namedLast:/comments?[-_]*icon/i.test(n.getAttribute('class')||''),
                                    namedToken:/[-_]comments?$/i.test(n.getAttribute('class')||''),
                                    vector:n.matches('svg')||!!n.querySelector('svg,use'),
                                    stateful:!!n.closest('[aria-expanded],[aria-controls],[role=switch],[aria-pressed],[aria-checked],[aria-haspopup]'),
                                    control:n.matches('button,[role=button]'),
                                    action:n.matches('[data-action],[onclick],[role=menuitem]'),
                                    siblingHint:!!n.parentElement?.querySelector('[class*="comment" i]:not(:hover)'),
                                    linked:n.hasAttribute('aria-describedby'),
                                    nearTip:!!n.parentElement?.querySelector('[role=tooltip],[class*="tooltip"],[class*="popover"]'),
                                    nested:!!n.parentElement?.closest('button,[role=button],a'),
                                    numericPeer:!![...(n.parentElement?.children||[])].find(
                                        p=>p!==n && /^[0-9]+$/.test((p.innerText||'').trim()))
                                })""")
                                if (not probe.overflow and not probe.hard_error and not probe.verified and
                                        on_post_list(page.url,probe.post_route,allow_query=True)):
                                    # Keep the exact hovered node even when a
                                    # tooltip changes layout and :hover moves.
                                    pinned,candidate=candidate,None
                                    return frame,pinned
                        finally:
                            if candidate:
                                await candidate.dispose()
                except Exception:
                    pass  # Diagnostics must not suppress the second scan.
            return on_post_list(page.url,probe.post_route,allow_query=True) and not probe.overflow
        finally:
            if handle:
                await handle.dispose()
    except Exception:
        return False

async def open_scoped_entry_when_ready(page, target, click, probe=None):
    """Give a late-rendering comment control one bounded second scan."""
    status=await open_scoped_entry(page, target, click, probe)
    if status!="no_control" and not (status=="unscoped" and probe is not None):
        return status
    await asyncio.sleep(0.6)
    return await open_scoped_entry(page, target, click, probe)



MANAGEMENT_PATH="/platform/interaction/comment"
MANAGEMENT_ROUTE="https://channels.weixin.qq.com"+MANAGEMENT_PATH
WORK_OPTION_SELECTOR='[role="option"], [role="listbox"] [data-objectid], [role="listbox"] [data-exportid], [role="listbox"] [data-object-id], [role="listbox"] [data-export-id], [role="listbox"] [data-finder-export-id], [role="listbox"] [data-finder-exportid], [role="listbox"] [data-finderexportid], [role="listbox"] [data-object_id], [role="listbox"] [data-export_id], [role="listbox"] [data-finder-object-id], [role="listbox"] [data-finder-objectid], [role="listbox"] [data-finderobjectid], [role="listbox"] [data-finder-object_id], [role="listbox"] li[data-row-key], [role="listbox"] li[data-rowkey]'
WORK_OPTION_MATCH=r"""(nodes,accepted)=>{
    const allowed=new Set(accepted);
    const hasHeading = node => {
        // Playwright locators pierce open shadow roots, document.querySelectorAll does not.
        for(let root=node.getRootNode();root;root=root.host?.getRootNode()){
            if([...root.querySelectorAll('h1,h2,[role=heading]')].some(h=>
                (h.innerText||'').trim()==='评论管理' && h.getClientRects().length))return true;
        }
        return false;
    };
    const attrs=['data-finder-export-id','data-finder-exportid','data-finderexportid','data-finder-object-id','data-finder-objectid','data-finderobjectid','data-finder-object_id','data-object-id','data-export-id','data-object_id','data-export_id','data-objectid','data-exportid','data-row-key','data-rowkey'];
    const hits=[];
    for(let i=0;i<nodes.length;i++){
        const n=nodes[i];
        if(!n.closest('[role=listbox]') || !hasHeading(n) || !n.getClientRects().length ||
           n.closest('a,button,form,[aria-disabled=true],[aria-hidden=true],[hidden]') ||
           n.querySelector('a,button,input,textarea,select,[role=button],[contenteditable=true]'))continue;
        if(!n.matches('[role=option]') && (n.closest('[role=option]') || !n.matches('li,[role=listitem]')))continue;
        const nested=n.querySelectorAll(attrs.map(a=>'['+a+']').join(','));
        if(nested.length>16 || n.querySelector('[role=option]'))continue;
        const ids=new Set([n,...nested].flatMap(el=>attrs.map(a=>el.getAttribute(a))).filter(Boolean));
        if(!ids.size || ![...ids].every(id=>allowed.has(id)))continue;
        hits.push(i);
    }
    return hits;
}"""

def on_management_page(url):
    try:
        parts=urlsplit(url)
        return parts.scheme=="https" and parts.netloc=="channels.weixin.qq.com" and parts.path.rstrip("/") in (MANAGEMENT_PATH,"/platform/comment")
    except ValueError:
        return False

def _channels_frame(frame):
    try:
        parts=urlsplit(frame.url)
        return parts.scheme=="https" and parts.netloc=="channels.weixin.qq.com"
    except ValueError:
        return False

async def _trusted_frame(page,frame,depth=0):
    """Allow an inherited same-origin frame only if its *parent* can access
    its document through ordinary browser origin checks. Never infer this
    from an about: URL, title, CSS class or the embedder URL alone.
    """
    if not _channels_frame(page) or depth>8:
        return False
    if _channels_frame(frame):
        return True
    if getattr(frame,"url","") not in ("about:blank","about:srcdoc"):
        return False
    parent=getattr(frame,"parent_frame",None)
    if parent is None or not await _trusted_frame(page,parent,depth+1):
        return False
    handle=None
    try:
        handle=await frame.frame_element()
        return (await handle.evaluate("""el=>{
            const d=el.contentDocument;
            return !!d && d.defaultView.origin==='https://channels.weixin.qq.com' &&
                el.ownerDocument.defaultView.top.location.origin==='https://channels.weixin.qq.com';
        }""")) is True
    except Exception:
        return False
    finally:
        if handle is not None:
            try:
                await handle.dispose()
            except Exception:
                pass


async def _management_matches(page,target,probe=None):
    """The native management list can be hosted in a same-origin Wujie frame."""
    frames=list(page.frames)
    if len(frames)>12:
        return None
    matches=[]
    remaining=800
    trusted=0
    for frame in frames:
        if not await _trusted_frame(page,frame):
            continue
        trusted+=1
        loc=frame.locator(WORK_OPTION_SELECTOR)
        remaining-=await loc.count()
        if remaining<0:
            return None
        indexes=await loc.evaluate_all(WORK_OPTION_MATCH,[target]+(probe.entry_aliases() if probe else []))
        matches.extend((frame,i) for i in indexes)
    # Capture only counts from a complete scan of the expected route. A changed
    # page, untrusted frame or interrupted scan isn't evidence of zero options.
    if probe is not None and trusted and on_management_page(page.url):
        probe.record_management_options(trusted,800-remaining)
    return matches

async def open_management_work(page,target,click,probe=None):
    """Select only a unique, independently identified work option in the confirmed UI."""
    if not scalar(target) or not on_management_page(page.url):
        return "missing"
    try:
        if probe and (probe.object_id!=target or probe.hard_error or probe.verified):
            return "changed"
        accepted=[target]+(probe.entry_aliases() if probe else [])
        matches=await _management_matches(page,target,probe)
        if matches is None:
            return "scan_incomplete"
        if len(matches)!=1:
            return "ambiguous" if matches else "no_control"
        frame,index=matches[0]
        candidate=frame.locator(WORK_OPTION_SELECTOR).nth(index)
        # Recheck all frames; a second matching frame is also ambiguous.
        if (await _management_matches(page,target,probe)!=matches or
            not await candidate.is_visible() or
            await candidate.evaluate("(node,target)=>("+WORK_OPTION_MATCH+")([node],target)",accepted)!=[0] or
            (probe and (probe.verified or probe.hard_error or [target]+probe.entry_aliases()!=accepted)) or
            not on_management_page(page.url) or not await _trusted_frame(page,frame)):
            return "changed"
    except Exception:
        return "scan_incomplete"
    try:
        await click(candidate,page=page,timeout=2500)
        return "opened"
    except Exception:
        return "click_failed"

async def open_comment_work_when_ready(page,target,click,probe=None,*,immediate=False):
    scan=open_scoped_entry if immediate else open_scoped_entry_when_ready
    status=await scan(page,target,click,probe)
    if status in ("no_control","unscoped","identity_mismatch","missing") and on_management_page(page.url):
        work_status=await open_management_work(page,target,click,probe)
        if work_status not in ("no_control","missing"):
            return work_status
    return status

# The caller's single-work HTTP request has a 120 s timeout. Keep room for
# draining, closing the page and returning the result, even across both lists.
_READ_WINDOW=90.0
_POST_WINDOW=12.0
_MOUNT_WINDOW=5.4
_COMMENT_WINDOW=5.4
_EXTRA_WAIT_LIMIT=24.0
_VISIBLE_POSTS=(":is(.post-item,.post-list-item,.finder-post-item,.feed-item,.video-item,.post-card,"
                "tr[data-object-id],tr[data-row-key],[role=row][data-object-id],li[data-object-id],li[data-export-id]):visible")


def _native_comment_counts(row):
    """Unrounded comment counts from this exact work in the current list."""
    result=set()
    def mapping(value):
        return value if isinstance(value,dict) else {}
    groups=[row,mapping(row.get("monotonicData")),
            mapping(mapping(row.get("objectExtend")).get("monotonicData"))]
    groups.extend(mapping(base.get("countInfo")) for base in groups[:])
    groups.extend((mapping(row.get("objectDesc")),mapping(row.get("counts_display"))))
    for fields in groups:
        for key in ("commentCount","comment_count","commentCountFmt"):
            value=fields.get(key)
            if isinstance(value,dict):
                value=value.get("commentCount")
            if type(value) in (int,str) and re.fullmatch(r"[0-9]{1,8}",str(value)):
                result.add(int(value))
    return result


class CommentCapture:
    def __init__(self, object_id):
        self.object_id=scalar(object_id)
        self._post_keys={}
        self._target_keys=set()
        self._comment_counts=set()
        self._entry_owners={}
        self._index_invalid=False
        self.started=time.monotonic()
        self.route_started=self.started
        self.post_route=""
        self.entry_scans={}
        self.route_target=False
        self.route_receipts=0
        self.route_page=None
        self.post_requests=0
        self.other_list_api={}
        self.content_lists=0
        self.auth_results={}
        self.response_status={}
        self.post_results={}
        self.menu_elements=0
        self.route_indexed=False
        self.page_advances=0
        self.pager_results={}
        self.post_menu_candidates=0
        self.post_request_failures=0
        self.video_list_interrupted=False
        self.post_reloads=0
        self._post_pending={}
        self.extra_wait=0.0
        self.wait_stages={}
        self.read_timeout=False
        self.post_responses=0
        self.post_scrolls=0
        self.post_sidebar_status="not_attempted"
        self.post_sidebar_opens=0
        self.post_row_peak=0
        self.rows={}
        self.time_shapes={}
        self.seen=0
        self.verified=0
        self.unscoped=0
        self.invalid=0
        self.list_shapes={}
        self.list_sources={}
        self.rejected=0
        self.overflow=False
        self.hard_error=""
        self.entry_status=""
        self.management_rescanned=False
        self.management_rescans=0
        self.option_peak=None
        self.trusted_frame_peak=0
        self.management_scroll_stop="not_observed"

    def enter_route(self,route):
        self.route_started=time.monotonic()
        self.post_route=route if route in _NATIVE_POST_LISTS else ""
        self.video_list_interrupted=False
        self.route_target=False
        self.route_indexed=False
        self.route_receipts=0
        self.route_page=None
        self._comment_counts.clear()

    def target_count(self):
        if self.indexed_target() and len(self._comment_counts)==1:
            return next(iter(self._comment_counts))

    def post_requested(self,request):
        if post_list(request.url):
            self.post_requests+=1
            if _assistant_path(request.url)[0]=="content":
                self.content_lists+=1
            if len(self._post_pending)>=32:
                self.overflow=True
            else:
                self._post_pending[request]=self.post_route
        elif self.post_route and getattr(request,"resource_type","") in ("xhr","fetch"):
            # Keep only category counts. No query strings, raw routes or identifiers.
            app,path=_assistant_path(request.url)
            if path:
                family=path.partition("/")[0]
                kind=family if family in ("post","statistic","comment","auth") else "other"
                if app!="root":
                    kind=app+"_"+kind
                self.other_list_api[kind]=self.other_list_api.get(kind,0)+1

    def post_failed(self,request):
        if request in self._post_pending:
            self.post_request_failures+=1
            route=self._post_pending.pop(request)
            if (route==self.post_route=="https://channels.weixin.qq.com/platform/post/list"
                    and _assistant_path(request.url)[1].startswith("post/")
                    and getattr(request,"failure",None) in (
                        "net::ERR_ABORTED","net::ERR_CONNECTION_RESET","net::ERR_TIMED_OUT",
                        "net::ERR_CONNECTION_CLOSED","net::ERR_NETWORK_CHANGED")):
                self.video_list_interrupted=True

    def _can_reopen_video(self,page,route):
        # A transport interruption in the official video list is distinct
        # from a real empty response or a server refusal. Never reissue a
        # comment request or infer a work from a DOM row number.
        return (self.video_list_interrupted and not self.post_reloads
                and self.post_route==route and on_post_list(page.url,route)
                and self.post_request_failures==1 and not self.post_responses
                and not self._post_pending and not self.seen and not self.verified
                and not self.hard_error and not self.overflow
                and set(self.auth_results)=={"ok"}
                and self.entry_status in ("missing","unscoped","identity_mismatch","no_control"))

    def response_read(self,request,outcome=None):
        route=self._post_pending.pop(request,None)
        if route and route==self.post_route and outcome!="no_index":
            self.route_receipts+=1
            self.route_page=outcome if isinstance(outcome,tuple) else None
            # The account-wide alias map can outlive the video list when
            # switching to articles. Only this route can stop its pager.
            if outcome=="target_indexed":
                self.route_target=True

    def post_busy(self):
        if not self.post_route:
            return bool(self.post_responses)
        return bool(self.route_receipts or self.post_route in self._post_pending.values()
                    or self.auth_results.get("rejected"))

    async def wait_native(self,page,route,stage,until,wait,login):
        start=time.monotonic()
        cutoff=min(until,self.started+_READ_WINDOW,start+max(0,_EXTRA_WAIT_LIMIT-self.extra_wait))
        key=("comment" if stage=="comment" else
             ("video_" if route.endswith("/list") else "article_")+stage)
        reason="budget"
        ticks=0
        mount_until=None
        try:
            while True:
                if self.hard_error or self.overflow:
                    reason="restricted" if self.hard_error else "overflow"
                    break
                if self.verified:
                    reason="verified"
                    break
                if page.is_closed() or login(page.url):
                    reason="closed_or_login"
                    break
                if stage!="comment":
                    if not on_post_list(page.url,route,allow_query=True):
                        reason="route_changed"
                        break
                    if self.route_receipts:
                        # A list response can beat the creator UI's render, especially
                        # after reopening an interrupted video list. Wait for rows
                        # inside the existing budget without another navigation.
                        if stage!="direct" or not self.route_target:
                            reason="response"
                            break
                        if mount_until is None:
                            mount_until=min(cutoff,time.monotonic()+1.8)
                        if time.monotonic()>=mount_until:
                            reason="response"
                            break
                    if len(page.frames)>12:
                        reason="frame_limit"
                        break
                    visible=False
                    for frame in page.frames:
                        try:
                            if await _trusted_frame(page,frame) and await frame.locator(_VISIBLE_POSTS).count():
                                visible=True
                                break
                        except Exception:
                            continue
                    if visible:
                        reason="response" if self.route_receipts else "rows_visible"
                        break
                elif not _channels_frame(page):
                    reason="route_changed"
                    break
                remaining=(mount_until if mount_until is not None else cutoff)-time.monotonic()
                if remaining<=0:
                    if stage!="comment" and self.route_receipts:
                        reason="response"
                    elif stage!="comment" and self.post_route in self._post_pending.values():
                        reason="request_pending"
                    break
                if (stage=="direct" and ticks and remaining>=2
                        and self._can_reopen_video(page,route)):
                    # One clean navigation inside the original time budget.
                    # All post indexing and response-scope checks still apply.
                    self.post_reloads+=1
                    await page.goto(route,wait_until="domcontentloaded",timeout=min(5000,int(remaining*1000)))
                    continue
                ticks+=1
                await wait(page,max(1,min(600,int(remaining*1000))))
        except asyncio.CancelledError:
            reason="cancelled"
            raise
        finally:
            elapsed=max(0,time.monotonic()-start)
            self.extra_wait+=elapsed
            self.wait_stages[key]={"stop":reason,"ms":round(elapsed*1000),"ticks":ticks}
        return reason,ticks

    def finish_management_scroll(self,page,stagnant):
        self.management_scroll_stop=("restricted" if self.hard_error else
                                     "verified_response" if self.verified else
                                     "route_changed" if not on_management_page(page.url) else
                                     "no_new_rows" if stagnant>=2 else "scroll_budget")

    def record_management_options(self,frames,options):
        self.trusted_frame_peak=max(self.trusted_frame_peak,frames)
        self.option_peak=max(self.option_peak or 0,options)

    async def recheck_management_entry(self,page,target,click):
        # Use ONLY the already-budgeted management-page scrolls. Stop on
        # ambiguity, a failed click, changed scope, or any verified response.
        if (self.management_rescans>=2 or self.hard_error or self.verified or
                self.entry_status not in ("no_control","missing","identity_mismatch","unscoped") or
                not on_management_page(page.url)):
            return False
        self.management_rescanned=True
        self.management_rescans+=1
        # Scrolling can attach a work ID to an already visible comment button
        # without loading a post index. Recheck the live DOM without another wait.
        if self.entry_status=="unscoped" and not (self.indexed_target() or self.preview() or self.option_peak):
            status=await open_comment_work_when_ready(page,target,click,self,immediate=True)
        else:
            status=await open_comment_work_when_ready(page,target,click,self)
        self.record_entry(status)
        return True

    def indexed_target(self):
        return not self._index_invalid and self._entry_owners.get(self.object_id)==self.object_id

    def entry_aliases(self):
        # Only a unique exportId paired with this objectId in this tab can
        # identify a control. It never certifies a comment response by itself.
        if not self.indexed_target():
            return []
        return sorted(k for k,v in self._entry_owners.items() if v==self.object_id and k!=v)

    def previews(self):
        if self._index_invalid or len(self._target_keys)>24:
            return []
        return [list(k) for k in sorted(self._target_keys) if self._post_keys.get(k)==self.object_id]

    def preview(self):
        pairs=self.previews()
        return pairs[0] if pairs else None

    def index_posts(self,status,payload,*,statistics=False):
        self.post_responses+=1
        if status in (401,403,429,461,471):
            self.hard_error="logged_out:视频号作品列表认证失败" if status==401 else "risk_http:视频号作品列表受限"
            return
        result=_read_result(status,payload)
        if result!="ok":
            _bump(self.post_results,result)
            return
        data=payload.get("data")
        data=data if isinstance(data,dict) else payload
        arrays=[data[k] for k in ("list","post_list","object_list","objectList","object","feeds","posts")
                if isinstance(data.get(k),list)]
        rows=next((v for v in arrays if v),[])
        _bump(self.post_results,"rows" if rows else "empty" if arrays else "unknown_shape")
        self.post_row_peak=max(self.post_row_peak,len(rows))
        if not rows:
            totals=[data[k] for k in ("totalCount","total_count") if k in data]
            # A successful stats-only response is not a mounted work list.
            # Keep the original bounded wait and sidebar checks. A confirmed
            # empty post list, failed request or unknown business result stops it.
            if (_business_result(payload)=="ok" and (statistics or not arrays)
                    and not any(str(v) in ("0","0.0") for v in totals)):
                return "no_index"
            return
        if len(rows)>500:
            self._index_invalid=True
            return
        target_here=False
        for row in rows:
            if not isinstance(row,dict):
                continue
            work,keys=post_identity(row)
            # Conflicting spellings of the same ID never identify a row.
            object_ids={scalar(row.get(k)) for k in ("objectId","object_id")}-{"","0"}
            export_ids={scalar(row.get(k)) for k in ("exportId","export_id")}-{"","0"}
            if len(object_ids)>1 or len(export_ids)>1:
                self._index_invalid=True
                return
            for identifier in object_ids|export_ids:
                if len(self._entry_owners)>=1000:
                    self._index_invalid=True
                    return
                # CreatorHub falls back to exportId for posts without objectId.
                # This permits only the exact stored ID, never a new alias.
                export_only=not object_ids and work==self.object_id and work in export_ids
                owner=work if work in object_ids or export_only else None
                # A page of other works can contain export IDs only. It
                # proves list progress, never a match to the requested work.
                if self.post_route and (owner or (not object_ids and work in export_ids)):
                    self.route_indexed=True
                if owner==self.object_id and identifier==owner:
                    target_here=True
                    self._comment_counts.update(_native_comment_counts(row))
                if self._entry_owners.setdefault(identifier,owner)!=owner:
                    self._entry_owners[identifier]=None
                if identifier==self.object_id and self._entry_owners[identifier]!=self.object_id:
                    self.hard_error="视频号评论作品归属未确认"
                    self.rows.clear()
                    self.verified=0
                    return
            for key in keys:
                if len(self._post_keys)>=4000 and key not in self._post_keys:
                    self._index_invalid=True
                    return
                if work==self.object_id:
                    self._target_keys.add(key)
                if self._post_keys.setdefault(key,work)!=work:
                    self._post_keys[key]=None
        if target_here and self.indexed_target():
            return "target_indexed"

    @staticmethod
    def matches(url):
        if post_list(url) or _assistant_path(url)[1] in ("auth/get_auth_info","auth/auth_data"):
            return True
        try:
            parsed=urlsplit(url)
            return (parsed.scheme=="https" and parsed.netloc=="channels.weixin.qq.com"
                    and ("mmfinderassistant-bin/comment/" in parsed.path
                         or parsed.path.endswith("/pc_findergetcommentlist")))
        except (ValueError,TypeError):
            return False

    def ingest(self,url,status,body,payload):
        if self.hard_error or not self.matches(url):
            return
        is_auth=_assistant_path(url)[1] in ("auth/get_auth_info","auth/auth_data")
        family="auth" if is_auth else "comment"
        if post_list(url):
            family="statistics" if _assistant_path(url)[1].startswith("statistic/") else "post"
        code=str(status) if type(status) is int and 100<=status<=599 else "other"
        _bump(self.response_status,family+"_"+code)
        if family in ("post","statistics"):
            outcome=self.index_posts(status,payload,statistics=family=="statistics")
            if (family=="post" and outcome is None and self.post_route and status in (200,201)
                    and not self.hard_error and not self._index_invalid):
                return _native_page(body,payload)
            return outcome
        if is_auth:
            result=_auth_result(status,payload)
            _bump(self.auth_results,result)
            if result=="denied":
                self.hard_error=("logged_out:视频号助手认证失败" if status==401 else "risk_http:视频号助手访问受限")
            return
        self.seen+=1
        if status not in (200,201):
            self.rejected+=1
            if status in (401,403,429,461,471):
                self.hard_error="logged_out:视频号评论接口认证失败" if status==401 else "risk_http:视频号评论接口受限"
            return
        if not isinstance(payload,dict):
            self.invalid+=1
            return
        if _read_result(status,payload)!="ok":
            self.rejected+=1
            return
        data=payload.get("data")
        envelope=data if isinstance(data,dict) else payload
        arrays=[envelope[k] for k in ROW_KEYS if isinstance(envelope.get(k),list)]
        raw=arrays[0] if arrays else None
        target={self.object_id} if self.object_id else set()
        shape="absent" if raw is None else "empty" if not raw else "rows"
        path=urlsplit(url).path.rstrip("/")
        family=("finder_list" if path.endswith("/pc_findergetcommentlist") else
                "assistant_list" if _assistant_path(url)[1]=="comment/list" else "other_comment")
        if raw==[] and any(arrays):
            # Some envelopes have both an empty alias and a populated list.
            # Never promote arbitrary generic rows, even on a scoped request.
            populated=[values for values in arrays if values]
            alternate=populated[0]
            if (target and family=="assistant_list" and len(alternate)<=1000 and
                    all(values==alternate for values in populated[1:]) and
                    all(isinstance(row,dict) and ids(row)==target and
                        all(scalar(row[k])==self.object_id for k in OBJECT_KEYS if k in row) and
                        all(row.get(k) in (None,"",0,"0") for k in
                            ("rootCommentId","root_comment_id","replyCommentId","parent_comment_id","reply_to")) and
                        scalar(row.get("commentId") or row.get("comment_id")) not in ("","0") and
                        len({scalar(row[k]) for k in ("commentId","comment_id","id") if k in row})==1
                        for row in alternate)):
                raw=alternate
                shape="scoped_alias"
            else:
                raw=None
                shape="conflicting_lists"
        _bump(self.list_shapes,shape)
        _bump(self.list_sources,family+"_"+shape)
        if raw is None or any(not isinstance(row,dict) for row in raw):
            self.invalid+=1
            return
        req=request_ids(url,body)
        rsp=ids(payload)|ids(envelope)
        if not target or (req and req!=target) or (rsp and rsp!=target):
            self.unscoped+=1
            return
        scoped=bool(req or rsp)
        if not raw:
            if scoped:
                self.verified+=1
            else:
                self.unscoped+=1
            return
        accepted=0
        for row in raw:
            row_ids=ids(row)
            if (row_ids and row_ids!=target) or (not row_ids and not scoped):
                self.unscoped+=1
                continue
            cid=scalar(row.get("commentId") or row.get("comment_id") or row.get("id"))
            if not cid:
                self.invalid+=1
                continue
            # Replies inherit only the verified parent scope; explicit
            # conflicting work IDs are never admitted.
            clean=_comment_fields(row,self.time_shapes)
            _merge_reply_lists(clean,self.rows.get(cid),cid,target)
            if len(self.rows)>=1000 and cid not in self.rows:
                self.overflow=True
                continue
            self.rows[cid]=clean
            accepted+=1
        if accepted:
            self.verified+=1

    def record_entry(self, status):
        """Keep the most actionable result across fallback native pages."""
        order=("","missing","no_control","identity_mismatch","unscoped",
               "scan_incomplete","ambiguous","click_failed","changed","opened")
        if status in order and order.index(status)>order.index(self.entry_status):
            self.entry_status=status

    def error(self):
        if self.hard_error:
            return self.hard_error
        if self.overflow:
            return "视频号评论读取不完整"
        if self.verified:
            return ""
        if self.rejected:
            return "视频号评论接口返回失败"
        if self.invalid:
            return "视频号评论响应结构异常"
        if self.unscoped:
            return "视频号评论作品归属未确认"
        if self.entry_status=="opened":
            return "视频号已打开目标评论入口但未捕获评论响应"
        if self.entry_status=="no_control" and self.management_rescanned:
            if self.option_peak is not None:
                return ("视频号评论管理页复查：有带作品标识的候选，未确认目标入口" if self.option_peak else
                        "视频号评论管理页复查：未识别到带作品标识的选项或可见评论按钮")
            return "视频号评论管理页滚动后仍无可见评论入口"
        entry_errors={
            "missing":"视频号评论入口未确认",
            "no_control":"视频号评论入口未找到可见评论按钮",
            "unscoped":"视频号评论入口缺少明确作品标识",
            "identity_mismatch":"视频号评论入口作品标识不匹配",
            "ambiguous":"视频号评论入口存在多个候选按钮",
            "changed":"视频号评论入口点击前已变化",
            "click_failed":"视频号评论入口点击失败",
            "scan_incomplete":"视频号评论入口扫描不完整",
        }
        if self.entry_status in entry_errors:
            return entry_errors[self.entry_status]
        return "未拦截到评论响应(若需采集公开作品评论及全量二级回复，请连接桌面微信 Finder CDP 协议通道)"

    def summary(self):
        return {"responses":self.seen,"verified":self.verified,"unscoped":self.unscoped,
                "invalid":self.invalid,"rejected":self.rejected,"rows":len(self.rows),
                "listShapes":dict(self.list_shapes),"listSources":dict(self.list_sources),
                "nativeWorkCount":self.target_count(),
                "replyRows":sum(len(r[k]) for r in self.rows.values() for k in CHILD_KEYS if isinstance(r.get(k),list)),
                "timeShapes":dict(self.time_shapes),
                "timedRows":sum(any(_comment_seconds(r.get(k)) for k in ("createtime","createTime","create_time","create_time_raw"))
                                for r in self.rows.values()),
                "namedRows":sum(bool(r.get("nickname") or r.get("userName") or r.get("author_name") or
                                  (isinstance(r.get("authorContact"),dict) and r["authorContact"].get("nickname")))
                                for r in self.rows.values()),
                "overflow":self.overflow,"restricted":bool(self.hard_error),
                "entry":self.entry_status or "not_attempted","management_rescanned":self.management_rescanned,
                "management_rescans":self.management_rescans,"option_peak":self.option_peak,
                "post_responses":self.post_responses,"post_peak":self.post_row_peak,"post_scrolls":self.post_scrolls,
                "post_indexed":self.indexed_target(),"preview_count":len(self.previews()),
                "post_requests":self.post_requests,"post_reloads":self.post_reloads,"post_request_failures":self.post_request_failures,
                "other_list_api":dict(self.other_list_api),"post_menu_candidates":self.post_menu_candidates,
                "content_lists":self.content_lists,"auth_results":dict(self.auth_results),
                "response_status":dict(self.response_status),"post_results":dict(self.post_results),
                "menu_elements":self.menu_elements,"page_advances":self.page_advances,
                "pager_results":dict(self.pager_results),"entry_scans":dict(self.entry_scans),
                "native_wait":self.wait_stages,"read_timeout":self.read_timeout,
                "post_sidebar":self.post_sidebar_status,"post_sidebar_opens":self.post_sidebar_opens,
                "trusted_frame_peak":self.trusted_frame_peak,"management_scroll_stop":self.management_scroll_stop}

EDITS=(( "    collected: Dict[str, dict] = {}\n    error = \"\"\n    api_seen: list = []\n    comment_resp_seen = 0\n    target_closed = False\n    page = await mgr.new_page(identity, block_media)\n\n    async def on_response(resp):\n        nonlocal comment_resp_seen\n        url = resp.url\n        _record_api_seen(api_seen, url, resp.status)\n        if COMMENT_API not in url and FINDER_COMMENT_API not in url:\n            return\n        comment_resp_seen += 1\n        try:\n            data = await resp.json()\n        except Exception:\n            return\n        for c in _dig_comments(data):\n            if not isinstance(c, dict):\n                continue\n            row_oid = str(_rf(c, \"objectId\", \"exportId\", default=\"\") or \"\")\n            if row_oid and object_id and row_oid != str(object_id):\n                continue\n            cid = str(_rf(c, \"commentId\", \"comment_id\", \"id\", default=\"\") or \"\")\n            if cid:\n                collected[cid] = c\n\n    page.on(\"response\", on_response)\n    try:\n        candidate_urls = (\n            f\"{COMMENT_MGMT_URL}?objectId={object_id}\",\n            f\"{POST_LIST_URL}?objectId={object_id}\",\n        )\n        for nav_url in candidate_urls:\n            await page.goto(nav_url, wait_until=\"domcontentloaded\", timeout=30000)\n            await human_wait(page, settle_ms)\n            if _is_login_url(page.url):\n                error = \"logged_out:视频号登录态已失效,请重新登录\"\n                break\n            if not collected:\n                await _click_in_frames(page, _OPEN_COMMENT_DRAWER_SEL, timeout=2500)\n                await human_wait(page, settle_ms)\n            stagnant = 0\n            for _ in range(max_scrolls):\n                before = len(collected)\n                await _scroll_all_frames(page, 3000)\n                await human_wait(page, settle_ms)\n                if len(collected) == before:\n                    stagnant += 1\n                    if stagnant >= 2:\n                        break\n                else:\n                    stagnant = 0\n            if collected:\n                break\n    except Exception as e:\n        error = f\"打开评论页失败: {e!r}\"\n        target_closed = _is_target_closed_error(e)\n    finally:\n        with suppress(Exception):\n            page.remove_listener(\"response\", on_response)\n        await _close_channels_page(mgr, identity, page)\n        if target_closed:\n            closer = getattr(mgr, \"close_context\", None)\n            if callable(closer):\n                with suppress(Exception):\n                    await closer(identity.key)\n\n    if not collected and not error and comment_resp_seen == 0:\n        error = \"未拦截到评论响应(若需采集公开作品评论及全量二级回复，请连接桌面微信 Finder CDP 协议通道)\"\n        _log.debug(\"视频号评论未命中 object_id=%s api_seen(%d)=%s\", object_id, len(api_seen), api_seen[:40])\n    new = [c for cid, c in collected.items() if cid not in known_cids]\n    return new, error", "    from mediahub.channels_comment_patch import CommentCapture\n    from urllib.parse import urlencode\n    capture = CommentCapture(object_id)\n    error = \"\"\n    target_closed = False\n    page = await mgr.new_page(identity, block_media)\n    pending = set()\n\n    async def read_response(resp):\n        try:\n            payload = await resp.json() if resp.status == 200 else None\n        except Exception:\n            payload = None\n        try:\n            body = resp.request.post_data\n        except Exception:\n            body = None\n        capture.ingest(resp.url, resp.status, body, payload)\n\n    def on_response(resp):\n        if not capture.matches(resp.url):\n            return\n        if len(pending) >= 32:\n            capture.overflow = True\n            return\n        task = asyncio.create_task(read_response(resp))\n        pending.add(task)\n        task.add_done_callback(pending.discard)\n\n    async def drain():\n        if pending:\n            done, waiting = await asyncio.wait(tuple(pending), timeout=3)\n            for task in done:\n                with suppress(Exception):\n                    task.result()\n            for task in waiting:\n                task.cancel()\n            if waiting:\n                capture.overflow = True\n                await asyncio.gather(*waiting, return_exceptions=True)\n\n    page.on(\"response\", on_response)\n    try:\n        # Open only known native views. A query parameter alone does not prove\n        # the UI honored the selected work; each response must prove scope.\n        query = urlencode({\"objectId\": str(object_id)})\n        for route in (COMMENT_MGMT_URL, *POST_LIST_URLS):\n            await page.goto(f\"{route}?{query}\", wait_until=\"domcontentloaded\", timeout=30000)\n            await human_wait(page, settle_ms)\n            await drain()\n            if _is_login_url(page.url):\n                error = \"logged_out:视频号登录态已失效,请重新登录\"\n                break\n            if capture.hard_error:\n                break\n            # Do not click an unscoped first comment button on a list of works.\n            # Keep navigation read-only until the correct work is established.\n            if route != COMMENT_MGMT_URL and not capture.verified:\n                continue\n            stagnant = 0\n            for _ in range(min(max_scrolls, 6)):\n                before = len(capture.rows)\n                await _scroll_all_frames(page, 3000)\n                await human_wait(page, settle_ms)\n                await drain()\n                if capture.hard_error:\n                    break\n                if len(capture.rows) == before:\n                    stagnant += 1\n                    if stagnant >= 2:\n                        break\n                else:\n                    stagnant = 0\n            if capture.verified or capture.hard_error:\n                break\n    except Exception as e:\n        error = f\"打开评论页失败: {type(e).__name__}\"\n        target_closed = _is_target_closed_error(e)\n    finally:\n        with suppress(Exception):\n            page.remove_listener(\"response\", on_response)\n        await drain()\n        await _close_channels_page(mgr, identity, page)\n        if target_closed:\n            closer = getattr(mgr, \"close_context\", None)\n            if callable(closer):\n                with suppress(Exception):\n                    await closer(identity.key)\n\n    if not error:\n        error = capture.error()\n    _log.info(\"视频号评论读取诊断 %s\", capture.summary())\n    new = [c for cid, c in capture.rows.items() if cid not in known_cids]\n    return new, error" ),)

# Upgrade the exact prior released patch in place, including existing installs.
ENTRY_EDITS=(
    ("    from mediahub.channels_comment_patch import CommentCapture", "    from mediahub.channels_comment_patch import CommentCapture, open_scoped_entry_when_ready"),
    ("            # Do not click an unscoped first comment button on a list of works.\n            # Keep navigation read-only until the correct work is established.\n            if route != COMMENT_MGMT_URL and not capture.verified:\n                continue", "            # Do not click an unscoped first comment button. Locate a\n            # verified target-work entry through the native DOM instead.\n            if not capture.verified and capture.entry_status!=\"opened\":\n                capture.entry_status=await open_scoped_entry_when_ready(\n                    page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator)\n                if capture.entry_status==\"opened\":\n                    await human_wait(page,settle_ms)\n                    await drain()\n            if capture.hard_error:\n                break\n            if route != COMMENT_MGMT_URL and not capture.verified and capture.entry_status!=\"opened\":\n                continue"),
)

ENTRY_RESULT_EDITS = ((
    "                capture.entry_status=await open_scoped_entry_when_ready(\n                    page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator)",
    "                capture.record_entry(await open_scoped_entry_when_ready(\n                    page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator))",
),)

MANAGEMENT_EDITS=(
    ("    from mediahub.channels_comment_patch import CommentCapture, open_scoped_entry_when_ready", "    from mediahub.channels_comment_patch import CommentCapture, MANAGEMENT_ROUTE, open_comment_work_when_ready"),
    ("for route in (COMMENT_MGMT_URL, *POST_LIST_URLS):", "for route in (MANAGEMENT_ROUTE, *POST_LIST_URLS):"),
    ("if route != COMMENT_MGMT_URL and not capture.verified and capture.entry_status!=\"opened\":", "if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!=\"opened\":"),
    ("capture.record_entry(await open_scoped_entry_when_ready(", "capture.record_entry(await open_comment_work_when_ready("),
)

# Reuse the native management route's *existing* bounded scroll. Previously
# each post-scroll wait only checked network results: an option/control that
# first appeared at hydration or via native lazy rendering was never examined.
# No extra navigation or scroll, no list-position matches, and no retry after
# an ambiguous control, failed click, restriction, or changed page.
RENDER_EDITS=((
    "    from mediahub.channels_comment_patch import CommentCapture, MANAGEMENT_ROUTE, open_comment_work_when_ready",
    "    from mediahub.channels_comment_patch import CommentCapture, MANAGEMENT_ROUTE, open_comment_work_when_ready, on_management_page",
),(
    "                if len(capture.rows) == before:",
    """                if (route==MANAGEMENT_ROUTE and not capture.verified and not capture.management_rescanned
                        and capture.entry_status in ("no_control","missing","identity_mismatch")
                        and on_management_page(page.url)):
                    capture.management_rescanned=True
                    capture.record_entry(await open_comment_work_when_ready(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator))
                    if capture.entry_status=="opened":
                        await human_wait(page,settle_ms)
                        await drain()
                    if capture.hard_error:
                        break
                if len(capture.rows) == before:""",
),)

# Keep the exact #194 deployed stage above for upgrades. The original loop
# already scrolls twice when rows have not changed, but only the first render
# was checked for a late work control. Reuse both scroll observations.
SECOND_RENDER_EDITS=((
    RENDER_EDITS[1][1].split('                    if capture.entry_status=="opened":')[0],
    """                if route==MANAGEMENT_ROUTE and await capture.recheck_management_entry(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator):
""",
),(
    "            if capture.verified or capture.hard_error:\n                break",
    """            if route==MANAGEMENT_ROUTE:
                capture.finish_management_scroll(page,stagnant)
            if capture.verified or capture.hard_error:
                break""",
),)

# Releases #132 and #142 installed the same two call sites before the
# readiness retry was introduced. Keep that exact stage in the replay chain:
# upgrading must still reverse to the pinned blob and replay byte-for-byte.
LEGACY_ENTRY_EDITS=tuple((before,after.replace("open_scoped_entry_when_ready","open_scoped_entry"))
                         for before,after in ENTRY_EDITS)
READY_EDITS=tuple((legacy,ready) for (_,legacy),(_,ready) in zip(LEGACY_ENTRY_EDITS,ENTRY_EDITS))

# The pinned CreatorHub also ships a direct object-scoped comment route.
# Try it only after the interaction view failed to resolve an entry. Stop on
# ambiguous controls, failed clicks and verified responses on every route.
DIRECT_ROUTE_EDITS=((
    "        for route in (MANAGEMENT_ROUTE, *POST_LIST_URLS):",
    """        for route in (MANAGEMENT_ROUTE, COMMENT_MGMT_URL, *POST_LIST_URLS):
            if capture.entry_status in ("opened","changed","click_failed","ambiguous","scan_incomplete"):
                break""",
),)

EVIDENCE_EDITS=((
    "                    page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator))",
    "                    page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))",
),)

# The old loop immediately skipped both post lists if only an unscoped
# control was visible. Give late-rendered rows a single bounded scroll.
POST_RENDER_EDITS=((
    """            if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!="opened":
                continue""",
    """            if (route in POST_LIST_URLS and max_scrolls>0 and not capture.verified
                    and capture.entry_status in ("unscoped","identity_mismatch")
                    and page.url.split("?",1)[0].rstrip("/")==route.rstrip("/")):
                await _scroll_all_frames(page, 1200)
                await human_wait(page, settle_ms)
                await drain()
                if _is_login_url(page.url):
                    error = "logged_out:视频号登录态已失效,请重新登录"
                    break
                if capture.hard_error:
                    break
                if not capture.verified and page.url.split("?",1)[0].rstrip("/")==route.rstrip("/"):
                    from mediahub.channels_comment_patch import open_scoped_entry
                    capture.record_entry(await open_scoped_entry(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))
                    if capture.entry_status=="opened":
                        await human_wait(page,settle_ms)
                        await drain()
                if capture.hard_error:
                    break
            if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!="opened":
                continue""",
),)

_POST_ROWS='tbody tr,[role=row],.post-item,.post-list-item,.feed-item,.finder-post-item,.weui-desktop-table__tr,.weui-desktop-table__row,.video-item,.post-card'
_WORK_PAGERS='mp-pagination,.weui-desktop-pagination,.ant-pagination,.rc-pagination'


async def advance_post_rows(page,route):
    """Scroll a visible work row, including rows inside a Wujie open shadow root."""
    if not on_post_list(page.url,route,allow_query=True) or len(page.frames)>12:
        return False
    for frame in page.frames:
        if not await _trusted_frame(page,frame):
            continue
        try:
            moved=await frame.locator(_POST_ROWS).evaluate_all("""rows=>{
                if(rows.length>500)return false;
                for(let i=rows.length-1;i>=0;--i){
                    const row=rows[i];
                    let hidden=false;
                    for(let n=row;n;n=n.assignedSlot || n.parentElement || n.parentNode?.host){
                        if(n.matches('[hidden],[inert],[aria-hidden=true],nav,aside,header,form,dialog,[role=dialog]')){
                            hidden=true;
                            break;
                        }
                    }
                    if(hidden || !row.getClientRects().length)continue;
                    if(!row.querySelector('img,[data-object-id],[data-export-id],[class*="cover"],[class*="comment"]')
                       && !row.matches('[data-object-id],[data-export-id],[data-row-key]'))continue;
                    const before=row.getBoundingClientRect().top;
                    row.scrollIntoView({block:'end',behavior:'instant'});
                    return Math.abs(row.getBoundingClientRect().top-before)>0.5;
                }
                return false;
            }""")
            if moved:
                return True
        except Exception:
            continue
    return False


# The native work reader recognizes these pager components and their "1 / 24"
# indicators. Require an explicit direction and work-list scope for this read.
_PAGER_STEP=r"""(nodes,{direction,target,heading,pagers,indexed,rowSelector,nativePage})=>{
    if(!nodes.length || nodes.length>160)return {stop:'pager_size'};
    const parent=n=>n.assignedSlot || n.parentElement || n.parentNode?.host;
    const chain=n=>{
        const result=[];
        for(;n && result.length<40;n=parent(n))result.push(n);
        return result;
    };
    const visible=n=>!!n.getClientRects().length && getComputedStyle(n).visibility==='visible';
    const excluded='form,dialog,[role=dialog],[aria-modal=true],header,aside,[hidden],[inert],[aria-hidden=true],[contenteditable]:not([contenteditable=false])';
    const pager=chain(nodes[0]).find(n=>n.matches(pagers));
    if(!pager || chain(pager).some(n=>n.matches(excluded)))return {stop:'pager_scope'};
    // Share the same card vocabulary as the indexed entry reader.
    // A bare list item, article or anonymous table row is not proof.
    const known=rowSelector.split(',').map(s=>s.trim()).filter(
        s=>!['tr','[role=row]','li','[role=listitem]','article'].includes(s));
    const selector=['tr[data-object-id]','tr[data-export-id]','[role=row][data-object-id]','li[data-object-id]',...known].join(',');
    const area=chain(pager).find(n=>n.matches('main,[role=main],section,article,.post-list,.post-list-container,.finder-post-list,[data-e2e="post-list"]')
        || (indexed && n.matches('div') && n.querySelector(selector)));
    if(!area)return {stop:'pager_area'};
    const rows=area.querySelectorAll(selector);
    if(rows.length>500)return {stop:'pager_rows'};
    const workRows=[...rows].filter(n=>visible(n) && !chain(n).some(p=>p.matches(excluded)));
    const nativeArea=area.matches('.post-list,.post-list-container,.finder-post-list,[data-e2e="post-list"]');
    const headings=area.querySelectorAll('h1,h2,[role=heading]');
    if(!nativeArea && !workRows.length &&
       (headings.length>30 || ![...headings].some(n=>visible(n) && n.innerText.trim()===heading)))return {stop:'pager_list'};
    const explicit=['data-object-id','data-objectid','data-export-id','data-exportid','data-finder-object-id'];
    const hasTarget=workRows.some(n=>{
        const nested=n.querySelectorAll(explicit.map(k=>'['+k+']').join(','));
        if(nested.length>16)return false;
        const ids=[n,...nested].flatMap(el=>explicit.map(k=>el.getAttribute(k))).filter(Boolean);
        return ids.length>0 && ids.every(id=>id===target);
    });
    const pairs=new Set(), indicators=[];
    const current=new Set();
    const weui=pager.matches('mp-pagination,.weui-desktop-pagination');
    const skip=/^(?:\s*(?:跳转|跳至|前往|到第)\s*\d{0,5}\s*页?\s*(?:确定|跳转)?\s*)$/;
    for(const n of nodes){
        if(!visible(n) || chain(n).some(x=>x.matches('[hidden],[inert],[aria-hidden=true]')))continue;
        const t=(n.innerText || '').trim().replace(/[\u200b-\u200d\ufeff]/g,'').replace(/／/g,'/');
        const ratio=/^([1-9]\d{0,4})\s*\/\s*([1-9]\d{0,4})$/.exec(t) ||
            (indexed && /^第\s*([1-9]\d{0,4})\s*页\s*[/，,]\s*共\s*([1-9]\d{0,4})\s*页$/.exec(t));
        if(ratio){
            pairs.add(ratio[1]+'/'+ratio[2]);
            if(!n.querySelector('button,[role=button],a,input'))indicators.push(n);
        }
        if(n.matches('[aria-current=page],.ant-pagination-item-active,.rc-pagination-item-active')){
            if(!/^[1-9]\d{0,4}$/.test(t))return {stop:'pager_current'};
            current.add(Number(t));
        }
    }
    // Some pagers expose the ratio as direct text. A directionless
    // icon still requires separately verified indicator geometry below.
    if(!pairs.size && indexed && pager.matches('mp-pagination,.weui-desktop-pagination')){
        const direct=[...pager.childNodes].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').trim();
        const pair=/^([1-9]\d{0,4})\s*\/\s*([1-9]\d{0,4})$/.exec(direct);
        if(pair)pairs.add(pair[1]+'/'+pair[2]);
    }
    // A component can split the indicator into siblings or use numeric
    // page buttons. Never infer the page count from a truncated button strip.
    let basis='ratio';
    if(!pairs.size && indexed && pager.matches('mp-pagination,.weui-desktop-pagination')){
        const text=(pager.innerText||'').trim().replace(/[\u200b-\u200d\ufeff]/g,'');
        const suffix=text.search(/跳转|跳至|前往|到第/);
        const raw=suffix>0 && skip.test(text.slice(suffix))?text.slice(0,suffix).trim():text;
        const split=/^(?:上一页\s*)?(?:第\s*)?([1-9]\d{0,4})\s*页?\s*[/／]\s*(?:共\s*)?([1-9]\d{0,4})\s*页?(?:\s*下一页)?$/.exec(raw);
        if(split){
            pairs.add(split[1]+'/'+split[2]);
            basis='split';
        }
    }
    if(!pairs.size && indexed && weui && (nativeArea || workRows.length)){
        // Some page selectors render the current page in a text field.
        // A jump-to input elsewhere in the pager is not the current page.
        for(const n of nodes){
            if(!visible(n) || !n.matches('input[aria-label="当前页"],input[aria-label="当前页码"],input[readonly]') ||
                !/^[1-9]\d{0,4}$/.test(n.value) || !n.parentElement || n.type==='hidden')continue;
            const wrap=n.parentElement;
            const total=/^\s*[/／]\s*([1-9]\d{0,4})\s*页?\s*$/.exec(wrap.innerText);
            if(!total || wrap.querySelectorAll('input').length!==1 || wrap.querySelector('button,a,[role=button]'))continue;
            pairs.add(n.value+'/'+total[1]);
            current.add(Number(n.value));
            if(visible(wrap))indicators.push(wrap);
            basis='field';
        }
    }
    if(indexed && nativePage && (nativeArea || workRows.length)){
        const [observed,maximum]=nativePage;
        if(pairs.size && !pairs.has(observed+'/'+maximum))return {stop:'pager_conflict'};
        if(!pairs.size && current.size===1 && current.has(observed)){
            pairs.add(observed+'/'+maximum);
            basis='indexed';
        }else if(!pairs.size && !current.size && !nodes.some(n=>visible(n) &&
                    /\d\s*[/／]|[/／]\s*\d|第\s*\d+\s*页/.test(n.innerText||''))){
            // An official list can have a direction-only pager. A complete
            // current response and a labelled next control are both required.
            pairs.add(observed+'/'+maximum);
            basis='native';
        }
    }
    if(pairs.size!==1)return {stop:pairs.size?'pager_conflict':current.size?'pager_current':'pager_ratio',
        shape:[Number(weui),Number(!!nativePage),Number(!!workRows.length),Number(indexed),
               Number(nodes.some(n=>n.matches('input'))),Number(nodes.some(n=>n.matches('[title],[aria-label]')))]};
    const [page,total]=[...pairs][0].split('/').map(Number);
    if(page>total || [...current].some(n=>n!==page) || (direction==='next'?page>=total:page<=1))return {stop:'pager_boundary'};
    const next=direction==='next';
    const label=next?'下一页':'上一页';
    const english=next?'next page':'previous page';
    const token=next?'.ant-pagination-next,.rc-pagination-next':'.ant-pagination-prev,.rc-pagination-prev';
    const opposite=next?'.ant-pagination-prev,.rc-pagination-prev':'.ant-pagination-next,.rc-pagination-next';
    // Native WeUI can render two icon buttons without direction text.
    // Only accept the pair on a confirmed, indexed work list. Require a
    // unique indicator between the two controls in both DOM and geometry.
    // A WeUI nav can be a shared container for both buttons. Count the
    // actual buttons in this case, never the nav or an inner icon twice.
    const button='button,[role=button],a:not([href])';
    const shell='.weui-desktop-icon-btn,.weui-desktop-pagination__nav,.weui-desktop-pagination__btn';
    const controlNodes=nodes.filter(n=>{
        if(!visible(n) || !n.matches(button+','+shell))return false;
        const parents=chain(n).slice(1);
        if(parents.some(p=>p.matches('a,button,[role=button]')))return false;
        if(n.matches(button))return true;
        return !n.querySelector('button,[role=button],a,'+shell);
    });
    const markers=indicators.filter(n=>!indicators.some(other=>other!==n && n.contains(other)));
    // A nav containing both buttons can expose the joined ratio while
    // the actual indicator is split across several child spans.
    if(indexed && !markers.length && (basis==='split' || basis==='ratio') && controlNodes.length===2){
        const [left,right]=controlNodes;
        if(left.parentElement===right.parentElement && left.getRootNode()===right.getRootNode() &&
                nodes.indexOf(left)<nodes.indexOf(right)){
            const between=left.ownerDocument.createRange();
            between.setStartAfter(left);
            between.setEndBefore(right);
            if(between.toString().replace(/\s/g,'').replace('／','/')===page+'/'+total &&
                    !between.cloneContents().querySelector('button,input,select,a,[role=button],[aria-hidden=true],[hidden]')){
                markers.push(between);
                basis='split';
            }
        }
    }
    let paired=null;
    if(indexed && (nativeArea || workRows.length) &&
       pager.matches('mp-pagination,.weui-desktop-pagination') &&
       controlNodes.length===2 && markers.length===1){
        const [left,right]=controlNodes, center=markers[0];
        const icon=n=>n.matches(shell) || !!n.querySelector(shell) ||
            (n.matches(button) && n.closest('.weui-desktop-pagination__nav') && !!n.querySelector('i,svg'));
        const unsafe='[data-action],[data-url],[href],[formaction],[data-route],[aria-pressed],[aria-checked],'+
            '[role=switch],[role=checkbox],[title],[aria-label],[data-tooltip],[download],[target]';
        const clean=n=>!n.querySelector('a,input,select,textarea,button,[role=button],'+unsafe) &&
            !chain(n).slice(0,chain(n).indexOf(pager)).some(e=>e.matches(unsafe)) &&
            ![n,...n.querySelectorAll('*')].some(e=>/send|delete|edit|remove|publish|toggle|like|reply|report|setting/i
                .test([e.id,e.getAttribute('class')].join(' '))) &&
            !n.innerText.trim() && icon(n);
        const a=left.getBoundingClientRect(), b=center.getBoundingClientRect(), c=right.getBoundingClientRect();
        const ordered=center.nodeType && nodes.indexOf(left)<nodes.indexOf(center) && nodes.indexOf(center)<nodes.indexOf(right);
        if(clean(left) && clean(right) && (ordered || (!center.nodeType && basis==='split')) && b.width>0 &&
           a.right<=b.left+1 && c.left>=b.right-1 && Math.max(a.top,b.top,c.top)<Math.min(a.bottom,b.bottom,c.bottom) &&
           (page!==1 || chain(left).slice(0,chain(left).indexOf(pager)).some(p=>
             p.matches(':disabled,[aria-disabled=true],[disabled],.disabled,.is-disabled') ||
             /(?:^|\s|[-_])disabled(?:$|\s|[-_])/.test(String(p.className))))){
            paired=next?right:left;
        }
    }
    // WeUI also renders event-only anchors. A real URL, a non-empty
    // script or an inline handler must never pass as list pagination.
    const placeholder=n=>n.matches('a[href]') &&
        (/^javascript:(?:;|void\(0\);?)$/i.test(n.getAttribute('href')) ||
         (n.getAttribute('href')==='#' && !n.ownerDocument.querySelector('base[href],base[target]')));
    const navAnchors=indexed && weui && nativePage && (workRows.length || nativeArea) &&
        ['native','indexed'].includes(basis) ? nodes.filter(n=>visible(n) && placeholder(n)) : [];
    const hits=[];
    for(let i=0;i<nodes.length;i++){
        const n=nodes[i];
        const anchor=navAnchors.includes(n) && getComputedStyle(n).cursor==='pointer' &&
            !n.closest('[onclick],[data-command],[data-event],[role=switch],[role=checkbox],[contenteditable]') &&
            !n.querySelector('[onclick],[href],[to],[data-href],[data-path],[data-command],[data-event]');
        // Some native pagers render both arrows as plain elements.
        // Require an explicit direction, never infer it from position.
        const plain=basis==='native' && indexed && weui && nativePage &&
            n.matches('span,div,i') && getComputedStyle(n).cursor==='pointer' &&
            !n.closest('a,button,[role=button],[role=switch],[role=checkbox],[role=link],[onclick],[contenteditable]') &&
            !n.querySelector('[role],[onclick],[contenteditable],[data-href],[href]');
        if(!(n.matches('button,[role=button],a:not([href])') || n===paired || plain || anchor ||
           (indexed && n.matches('.weui-desktop-pagination__nav,.weui-desktop-icon-btn'))) || !visible(n))continue;
        const path=chain(n);
        if(!path.includes(pager) || path.some(p=>p.matches(excluded+',:disabled,[aria-disabled=true],[disabled],[form],[formaction],[to],[data-href],[data-url],[data-route],[data-path],[download],[target],[data-action],[aria-pressed],[aria-checked]') ||
                (p.hasAttribute('href') && !(p===n && anchor)) ||
                /(?:^|\s|[-_])disabled(?:$|\s|[-_])/.test(String(p.className))))continue;
        if(n.querySelector('button,a,input,select,textarea,[role=button]') ||
           path.slice(1,path.indexOf(pager)).some(p=>p.matches('button,a,[role=button]')))continue;
        const controls=path.slice(0,path.indexOf(pager));
        const wrapper=controls.find(p=>p.matches(token));
        if(controls.some(p=>p.matches(opposite)))continue;
        if([...controls,...n.querySelectorAll('*')].some(k=>
                /send|delete|edit|remove|publish|toggle|like|reply|report|setting|删除|发送|关闭|举报|回复|点赞/i
                .test([k.id,k.getAttribute('class'),k.getAttribute('data-tooltip')].join(' '))))continue;
        const labels=[n.innerText,n.getAttribute('aria-label'),n.title,wrapper?.title];
        if(indexed && weui && (nativeArea || workRows.length)){
            for(const k of [...controls.slice(1),...n.querySelectorAll('[title],[aria-label]')]){
                if(n.contains(k) && !visible(k))continue;
                labels.push(k.getAttribute('aria-label'),k.getAttribute('title'));
            }
        }
        const captions=labels.filter(Boolean).map(v=>v.trim().toLowerCase()).filter(Boolean);
        const known=v=>v===label || v===english || (indexed && weui && v===(next?'下页':'上页'));
        const glyphs=next?['›','»','>','→']:['‹','«','<','←'];
        if(plain){
            const prev='.weui-desktop-pagination__prev,.weui-desktop-pagination__btn_prev,.pagination-prev';
            const forward='.weui-desktop-pagination__next,.weui-desktop-pagination__btn_next,.pagination-next';
            if(n.matches(next?prev:forward))continue;
            if(n.matches(next?forward:prev) && !captions.some(known)){
                const peers=nodes.filter(p=>p.matches(next?prev:forward) && visible(p));
                if(peers.length!==1 || peers[0].parentElement!==n.parentElement ||
                   (page===1 && !peers[0].matches('.disabled,.is-disabled,[disabled],[aria-disabled=true]')))continue;
                captions.push(label);
            }
        }
        if(anchor){
            const arrow=(e,right)=>{
                const token=right?'right':'left';
                return e.querySelector('.weui-desktop-icon_arrow-'+token+',.weui-desktop-icon-arrow-'+token+
                    ',.weui-desktop-icon_arrow_'+token+',.icon-arrow-'+token);
            };
            if(arrow(n,!next))continue;
            if(!captions.some(known)){
                const peer=navAnchors.filter(p=>p!==n && p.parentElement===n.parentElement && arrow(p,!next));
                if(arrow(n,next) && peer.length===1 && !arrow(peer[0],next) &&
                   (page!==1 || peer[0].matches('[disabled],[aria-disabled=true],.disabled,.is-disabled'))){
                    captions.push(label);
                }else if(n.innerText.trim()===String(page+(next?1:-1)) && captions.length===1){
                    const before=next?n.previousElementSibling:n.nextElementSibling;
                    if(!before || !visible(before) || before.innerText.trim()!==String(page) ||
                       !before.matches('[aria-current=page],.current,.active,.weui-desktop-pagination__num_current'))continue;
                    captions[0]=label;
                }else continue;
            }
        }
        if(basis==='native' && !captions.some(known))continue;
        if((n!==paired && !wrapper && !captions.some(known)) || captions.some(v=>!known(v) && !glyphs.includes(v)))continue;
        if(n.querySelector('[data-action],[data-url],[data-route],[formaction],[aria-pressed],[aria-checked],[role=switch]'))continue;
        if(controls.some(p=>p.hasAttribute('data-page') && p.getAttribute('data-page')!==String(page+(next?1:-1))))continue;
        hits.push(i);
    }
    return hits.length===1?{index:hits[0],page,total,hasTarget,basis}:
        {stop:hits.length?'pager_duplicate':'pager_buttons',
         shape:[Number(weui),Number(!!nativePage),Number(!!workRows.length),Number(indexed),
                Number(nodes.some(n=>n.matches('input'))),Number(nodes.some(n=>n.matches('[title],[aria-label]'))),
                Number(controlNodes.length===2),Number(markers.length===1),Number(!!paired),
                Number(controlNodes.length>2),Number(controlNodes.length===0),Number(basis==='native'),
                Number(nodes.some(n=>visible(n) && getComputedStyle(n).cursor==='pointer')),
                Number(nodes.some(n=>visible(n) && n.matches('[class*="next" i],[class*="prev" i]'))),
                Number(nodes.some(n=>visible(n) && n.matches('a[href]'))),Number(!!navAnchors.length),
                Number(navAnchors.some(n=>/^[0-9]+$/.test(n.innerText.trim()))),
                Number(navAnchors.some(n=>!n.innerText.trim() && n.querySelector('i,svg')))]};
}"""


async def _work_pager(page,route,target,direction,probe):
    match=None
    for frame in page.frames:
        if not await _trusted_frame(page,frame):
            continue
        if (frame!=page.main_frame and urlsplit(frame.url).path.startswith("/platform/")
                and not on_post_list(frame.url,route)):
            continue
        roots=frame.locator(f':is({_WORK_PAGERS}):visible')
        # mp-pagination can wrap a weui-desktop-pagination in an open root.
        leaves=await roots.evaluate_all("""nodes=>{
            if(nodes.length>8)return null;
            const nested=new Set();
            for(const n of nodes){
                for(let p=n.parentElement || n.parentNode?.host;p;p=p.parentElement || p.parentNode?.host){
                    if(nodes.includes(p))nested.add(p);
                }
            }
            return nodes.map((n,i)=>nested.has(n)?-1:i).filter(i=>i>=0);
        }""")
        if leaves is None or len(leaves)>1 or (leaves and match is not None):
            _bump(probe.pager_results,"ambiguous")
            return None
        if leaves:
            match=frame,roots.nth(leaves[0])
    if match is None:
        _bump(probe.pager_results,"not_visible")
        return None
    frame,pager=match
    children=pager.locator("*")
    evidence=await children.evaluate_all(_PAGER_STEP,{"direction":direction,"target":target,
                                         "indexed":bool(probe.route_indexed and probe.route_receipts),
                                         "pagers":_WORK_PAGERS,"heading":_NATIVE_POST_LISTS[route],
                                         "rowSelector":ENTRY_ROWS+(_INDEXED_ROWS if probe.route_indexed else ""),
                                         "nativePage":probe.route_page})
    if evidence and evidence.get("stop"):
        _bump(probe.pager_results,evidence["stop"])
        if evidence.get("shape"):
            for key,value in zip(("weui","native","cards","indexedList","input","label","twoControls",
                                  "indicator","paired","extraControls","noControls","noRatio",
                                  "pointer","directionClass","anchor","placeholder","pageLink","iconLink"),evidence["shape"]):
                if value==1:
                    _bump(probe.pager_results,key)
        return None
    if evidence:
        return frame,children.nth(evidence["index"]),evidence
    _bump(probe.pager_results,"no_confirmed_direction")
    return None


async def step_work_pager(page,route,probe,pending,origin=None):
    """Only continue through verified work pages while the native index advances."""
    def permitted():
        if (not on_post_list(page.url,route) or len(page.frames)>12 or pending or probe._post_pending
                or probe.verified or probe.overflow or probe.hard_error or probe._index_invalid
                or probe.post_route!=route or probe.entry_status not in ("missing","no_control","unscoped","identity_mismatch")):
            return False
        if probe.route_target:
            return False
        if origin is None:
            return ((not probe.route_receipts and not probe.post_responses)
                    or (probe.route_indexed and probe.route_receipts>0))
        if probe.route_receipts<=origin[6] or len(probe._entry_owners)<=origin[4]:
            return False
        if origin[3]:
            return origin[1]==1
        return origin[5] and probe.route_indexed
    if not permitted():
        _bump(probe.pager_results,"target_found" if probe.route_target else
              "pending" if pending or probe._post_pending else "no_progress" if origin else "not_eligible")
        return None
    direction="prev" if origin is not None and origin[3] else "next"
    pinned=None
    try:
        # A native page can finish before its pager mounts. Retry only
        # absence, never an ambiguous, disabled or already clicked control.
        # No new navigation. A changed list invalidates every prior check.
        def snapshot():
            return (page.url,probe.route_page,probe.route_receipts,probe.post_requests,
                    probe.post_responses,len(probe._entry_owners),probe.entry_status)
        initial=snapshot()
        absent=probe.pager_results.get("not_visible",0)
        found=await _work_pager(page,route,probe.object_id,direction,probe)
        late=False
        if (not found and probe.route_indexed and probe.route_receipts and not probe.auth_results.get("rejected")
                and (not probe.route_page or probe.route_page[0]<probe.route_page[1] or direction=="prev")
                and probe.pager_results.get("not_visible",0)>absent):
            start=time.monotonic()
            deadline=min(probe.started+_READ_WINDOW,start+_EXTRA_WAIT_LIMIT-probe.extra_wait)
            try:
                for delay in (150,350,750,1000):
                    if time.monotonic()+delay/1000>deadline:
                        break
                    await page.wait_for_timeout(delay)
                    if (not permitted() or snapshot()!=initial or probe.auth_results.get("rejected")
                            or time.monotonic()>deadline):
                        _bump(probe.pager_results,"render_changed")
                        return None
                    absent=probe.pager_results["not_visible"]
                    found=await _work_pager(page,route,probe.object_id,direction,probe)
                    if found:
                        late=True
                        break
                    if probe.pager_results["not_visible"]==absent:
                        return None
            finally:
                probe.extra_wait+=time.monotonic()-start
            if not found:
                _bump(probe.pager_results,"render_missing")
        if not found or snapshot()!=initial:
            return None
        frame,candidate,facts=found
        if probe.route_indexed and facts["hasTarget"]:
            return None
        if origin is not None and (frame!=origin[0] or facts["page"]!=origin[1]+1
                or facts["total"]!=origin[2] or facts["hasTarget"]):
            return None
        pinned=await candidate.element_handle(timeout=1000)
        if pinned is None:
            return None
        again=await _work_pager(page,route,probe.object_id,direction,probe)
        if (not again or again[0]!=frame or again[2]!=facts or
                not await again[1].evaluate("(node,pin)=>node===pin",pinned) or not permitted() or
                snapshot()!=initial or (late and probe.auth_results.get("rejected"))):
            return None
        before=len(probe._entry_owners)
        receipts=probe.route_receipts
        started_indexed=probe.route_indexed
        try:
            # An element handle preserves the checked receiver across rerenders.
            # Playwright verifies hit-target and enabled state immediately before dispatch.
            await pinned.click(timeout=1500)
        except Exception:
            return False
        if late:
            _bump(probe.pager_results,"render_recovered")
        _bump(probe.pager_results,"advanced")
        if facts.get("basis") in ("split","indexed","field","native"):
            _bump(probe.pager_results,facts["basis"])
        probe.page_advances+=1
        return frame,facts["page"],facts["total"],facts["hasTarget"],before,started_indexed,receipts
    except Exception:
        _bump(probe.pager_results,"changed")
        return None
    finally:
        if pinned is not None:
            try:
                await pinned.dispose()
            except Exception:
                pass


# Upgrade the already-patched entry point as well as the pinned source.
POST_PAGE_EDITS=((POST_RENDER_EDITS[0][1],"""            if (route in POST_LIST_URLS and max_scrolls>0 and not capture.verified
                    and capture.entry_status in ("unscoped","identity_mismatch","no_control","missing")):
                from mediahub.channels_comment_patch import advance_post_rows, open_scoped_entry
                for step in range(min(max_scrolls,6)):
                    if (page.url.split("?",1)[0].rstrip("/")!=route.rstrip("/") or capture.overflow
                            or capture.hard_error or capture.verified or capture.entry_status not in
                            ("unscoped","identity_mismatch","no_control","missing")):
                        break
                    before=len(capture._entry_owners)
                    if not await advance_post_rows(page,route):
                        if step:
                            break
                        await _scroll_all_frames(page,1200)
                    capture.post_scrolls+=1
                    await human_wait(page,settle_ms)
                    await drain()
                    if _is_login_url(page.url):
                        error="logged_out:视频号登录态已失效,请重新登录"
                        break
                    if (capture.hard_error or capture.verified or capture.overflow or
                            page.url.split("?",1)[0].rstrip("/")!=route.rstrip("/")):
                        break
                    capture.record_entry(await open_scoped_entry(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))
                    if capture.entry_status=="opened":
                        await human_wait(page,settle_ms)
                        await drain()
                        break
                    if len(capture._entry_owners)<=before or capture.indexed_target():
                        break
                if error or capture.hard_error or capture.overflow:
                    break
            if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!="opened":
                continue"""),)


# Keep the old staged edits reversible for in-place upgrades.
POST_PROGRESS_EDITS=(
    ('''            if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!="opened":
                continue
            stagnant = 0''',
     '''            if (route==COMMENT_MGMT_URL and on_management_page(page.url)
                    and not capture.verified and not capture.hard_error and not capture.overflow
                    and max_scrolls>0 and capture.entry_status in ("missing","unscoped","identity_mismatch","no_control")):
                await _scroll_all_frames(page,1200)
                await human_wait(page,settle_ms)
                await drain()
                if _is_login_url(page.url):
                    error="logged_out:视频号登录态已失效,请重新登录"
                    break
                if capture.hard_error or capture.overflow:
                    break
                if not capture.verified and on_management_page(page.url):
                    capture.record_entry(await open_comment_work_when_ready(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture,immediate=True))
                    if capture.entry_status=="opened":
                        await human_wait(page,settle_ms)
                        await drain()
                        if capture.hard_error:
                            break
            if route != MANAGEMENT_ROUTE and not capture.verified and capture.entry_status!="opened":
                continue
            stagnant = 0'''),
    ('            await page.goto(f"{route}?{query}", wait_until="domcontentloaded", timeout=30000)',
     '''            # Use the official list route without a selection query.
            # A comment still needs independent evidence for the exact object.
            destination = route if route in POST_LIST_URLS else f"{route}?{query}"
            await page.goto(destination, wait_until="domcontentloaded", timeout=30000)'''),
    ("                    if not await advance_post_rows(page,route):",
     """                    moved=await advance_post_rows(page,route)
                    if not moved:"""),
    ("                    if len(capture._entry_owners)<=before or capture.indexed_target():",
     "                    if not moved and len(capture._entry_owners)<=before:"),
)


_NATIVE_POST_LISTS = {
    "https://channels.weixin.qq.com/platform/post/list": "动态管理",
    "https://channels.weixin.qq.com/platform/post/finderNewLifePostList": "图文",
}


def on_post_list(url,route,*,allow_query=False):
    if route not in _NATIVE_POST_LISTS:
        return False
    try:
        parts=urlsplit(url)
        if parts.scheme!="https" or parts.netloc!="channels.weixin.qq.com":
            return False
        path=urlsplit(route).path
        if parts.fragment:
            return (not parts.query and parts.path in ("","/","/platform","/platform/",path,path+"/")
                    and parts.fragment in (path,path+"/"))
        return (allow_query or not parts.query) and parts.path in (path,path+"/")
    except ValueError:
        return False


_SIDEBAR = 'nav,aside,[role=navigation],[role=menu],[class*="sidebar" i],[class*="side-bar" i],[class*="menu" i]'
_MENU_CONTROL = 'a[href],button,[role=button],[role=menuitem],li,.weui-desktop-menu__link,.el-menu-item'
_MENU_KIND = """(node,{route,label,sidebar,panelId})=>{
    const parent=n=>n.assignedSlot || n.parentElement || n.parentNode?.host;
    const above=[];
    for(let p=parent(node);p;p=parent(p)){
        if(above.length>=64)return '';
        above.push(p);
    }
    const nav=above.find(p=>p.matches(sidebar));
    if(!nav || [node,...above].some(n=>n.matches('form,dialog,[role=dialog],[hidden],[inert],[aria-hidden=true],[aria-disabled=true],[contenteditable=true],:disabled,[disabled],[download],[form],[formaction]')))return '';
    const doc=node.ownerDocument;
    const root=node.getRootNode();
    if(panelId){
        const panel=root.getElementById(panelId);
        if(!panel || !above.includes(panel))return '';
    }
    const actions='a[href],button,input,select,textarea,[role=button],[role=menuitem],[contenteditable=true]';
    if(node.querySelector(actions+',.weui-desktop-menu__link,.el-menu-item'))return '';
    const ancestors=node.matches('a[href]')?'a[href],button,[role=button]':actions;
    if(above.some(n=>n.matches(ancestors+',[href],[to],[data-href],[data-url],[data-route],[data-path]')))return '';
    const plain=node.matches('div,span') && !node.matches('[role=button],[role=menuitem],.weui-desktop-menu__link,.el-menu-item');
    if(plain && (above.some(n=>n.matches('main,[role=main],li,.weui-desktop-menu__link,.el-menu-item'))
            || node.querySelector('div,span') || node.hasAttribute('target')))return '';
    const path=new URL(route).pathname;
    const exact=value=>{
        try{
            if(value.trim()!==value || value.includes('?'))return false;
            const u=new URL(value,doc.baseURI);
            if(u.origin!=='https://channels.weixin.qq.com' || u.username || u.password || u.search)return false;
            if(!u.hash)return [path,path+'/',route,route+'/'].includes(value);
            return ['/','/platform','/platform/',path,path+'/'].includes(u.pathname)
                && [path,path+'/'].includes(u.hash.slice(1));
        }catch{return false;}
    };
    const attrs=['href','to','data-href','data-url','data-path','data-route'].filter(k=>node.hasAttribute(k));
    if(attrs.some(k=>!node.getAttribute(k)?.trim() || !exact(node.getAttribute(k))))return '';
    const target=node.getAttribute('target') ?? (node.matches('a')?doc.querySelector('base[target]')?.target:'');
    if(target && target!=='_self')return '';
    if(node.matches('a[href]'))return 'link';
    if(node.matches('button') && node.type==='submit' && node.form)return '';
    const visible=(node.innerText || '').trim(),accessible=(node.getAttribute('aria-label') || '').trim();
    const named=name=>(visible===name || accessible===name) && (!visible || visible===name) && (!accessible || accessible===name);
    if(named(label))return 'item';
    if(!attrs.length && !panelId && named('内容管理') && node.getAttribute('aria-expanded')==='false'){
        const id=node.getAttribute('aria-controls')||'';
        if(!/^[A-Za-z_][A-Za-z0-9_:.-]{0,79}$/.test(id))return '';
        const panel=root.getElementById(id);
        if(panel && nav.contains(panel) && !panel.contains(node) &&
                root.querySelectorAll('[id="'+id+'"]').length===1)return 'expand';
    }
    return '';
}"""


async def mount_post_sidebar(page,route,click,probe):
    """Mount a native work list from a trusted sidebar before resolving the exact work."""
    def still_on_list():
        return (on_post_list(page.url,route) and
                not (probe.verified or probe.post_busy() or probe.hard_error or probe.overflow))
    if not still_on_list() or len(page.frames)>12:
        return "unavailable"
    work_rows=(":is(.post-item,.post-list-item,.finder-post-item,.feed-item,.video-item,.post-card,"
               "tr[data-object-id],tr[data-row-key],[role=row][data-object-id]):visible")
    label=_NATIVE_POST_LISTS[route]
    selector=(f':is({_SIDEBAR}) :is({_MENU_CONTROL}):visible,'
              f':is({_SIDEBAR}) :is(div,span):text-is("{label}"):visible,'
              f':is({_SIDEBAR}) :is(div,span):text-is("内容管理"):visible')
    args={"route":route,"label":_NATIVE_POST_LISTS[route],"sidebar":_SIDEBAR,"panelId":""}
    owner=None
    try:
        for attempt in range(2):
            leaves=[]
            parents=[]
            for frame in page.frames:
                if not await _trusted_frame(page,frame):
                    continue
                if await frame.locator(work_rows).count():
                    return "rows_visible"
                if owner is not None and frame!=owner:
                    continue
                items=frame.locator(selector)
                # Perform the classification in one frame evaluation. Keep the candidate
                # index only long enough to resolve and recheck the same DOM element.
                hits=await items.evaluate_all("""(nodes,args)=>{
                    if(nodes.length>100)return null;
                    const kind="""+_MENU_KIND+""";
                    return [nodes.length,nodes.map((n,i)=>[i,kind(n,args)]).filter(x=>x[1])];
                }""",args)
                if hits is None:
                    return "ambiguous"
                count,hits=hits
                probe.menu_elements=max(probe.menu_elements,count)
                probe.post_menu_candidates=max(probe.post_menu_candidates,len(hits))
                for index,kind in hits:
                    (parents if kind=="expand" else leaves).append((frame,items.nth(index),kind))
            matches=leaves or parents
            if not matches:
                return "no_link" if attempt==0 else "no_menu_item"
            if len(matches)!=1:
                return "ambiguous"
            frame,item,kind=matches[0]
            if (not await _trusted_frame(page,frame) or not await item.is_visible()
                    or await item.evaluate(_MENU_KIND,args)!=kind or not still_on_list()):
                return "changed"
            if kind!="expand":
                await click(item,page=page,timeout=2500)
                return "opened"
            panel_id=await item.evaluate("(n,arg)=>("+_MENU_KIND+")(n,arg)==='expand'?n.getAttribute('aria-controls'):null",args)
            if not panel_id or not still_on_list():
                return "changed"
            await click(item,page=page,timeout=2500)
            owner=frame
            args=dict(args,panelId=panel_id)
            await frame.locator('[id="'+panel_id+'"]').wait_for(state="visible",timeout=1200)
    except Exception:
        return "unavailable"
    return "no_menu_item"


POST_SIDEBAR_EDITS=((
    """                from mediahub.channels_comment_patch import advance_post_rows, open_scoped_entry
                for step in range(min(max_scrolls,6)):""",
    """                from mediahub.channels_comment_patch import advance_post_rows, mount_post_sidebar, open_scoped_entry
                if not capture.post_responses:
                    capture.post_sidebar_status=await mount_post_sidebar(
                        page,route,DEFAULT_HUMAN_ENGINE.click_locator,capture)
                    if capture.post_sidebar_status=="opened":
                        capture.post_sidebar_opens+=1
                        await human_wait(page,settle_ms)
                        await drain()
                        if _is_login_url(page.url):
                            error="logged_out:视频号登录态已失效,请重新登录"
                            break
                        if capture.hard_error or capture.overflow:
                            break
                        if not capture.verified and page.url.rstrip("/")==route:
                            capture.record_entry(await open_scoped_entry(
                                page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))
                            if capture.entry_status=="opened":
                                await human_wait(page,settle_ms)
                                await drain()
                for step in range(min(max_scrolls,6)):""",
),)


# Keep the previous native fetcher recognizable when upgrading an installed checkout.
POST_MENU_EDITS=(
    ("import advance_post_rows, mount_post_sidebar, open_scoped_entry",
     "import advance_post_rows, mount_post_sidebar, on_post_list, open_scoped_entry"),
    ('if not capture.verified and page.url.rstrip("/")==route:',
     'if not capture.verified and on_post_list(page.url,route):'),
    ('if (page.url.split("?",1)[0].rstrip("/")!=route.rstrip("/") or capture.overflow',
     'if (not on_post_list(page.url,route,allow_query=True) or capture.overflow'),
    ('page.url.split("?",1)[0].rstrip("/")!=route.rstrip("/")):',
     'not on_post_list(page.url,route,allow_query=True)):'),
)


POST_WAIT_EDITS=(
    ("    capture = CommentCapture(object_id)",
     "    from mediahub.channels_comment_patch import _READ_WINDOW, _POST_WINDOW, _MOUNT_WINDOW, _COMMENT_WINDOW\n"
     "    import time\n    capture = CommentCapture(object_id)"),
    ("        capture.ingest(resp.url, resp.status, body, payload)",
     "        capture.ingest(resp.url, resp.status, body, payload)\n        capture.response_read(getattr(resp,\"request\",None))"),
    ("    page.on(\"response\", on_response)\n    try:\n        # Open only known native views.",
     "    page.on(\"request\", capture.post_requested)\n    page.on(\"requestfailed\", capture.post_failed)\n"
     "    page.on(\"response\", on_response)\n    async def scan():\n        nonlocal error\n        # Open only known native views."),
    ("            await page.goto(destination, wait_until=\"domcontentloaded\", timeout=30000)",
     "            capture.enter_route(route)\n            await page.goto(destination, wait_until=\"domcontentloaded\", timeout=30000)"),
    ("""                if not capture.post_responses:
                    capture.post_sidebar_status=await mount_post_sidebar(""",
     """                initial,ticks=await capture.wait_native(page,route,"direct",capture.route_started+_POST_WINDOW,
                                                  human_wait,_is_login_url)
                if initial=="closed_or_login":
                    if _is_login_url(page.url):
                        error="logged_out:视频号登录态已失效,请重新登录"
                    break
                if capture.hard_error or capture.overflow:
                    break
                if (initial=="response" or (ticks and initial=="rows_visible")) and not capture.verified:
                    capture.record_entry(await open_scoped_entry(
                        page,str(object_id),DEFAULT_HUMAN_ENGINE.click_locator,capture))
                    if capture.entry_status=="opened":
                        await human_wait(page,settle_ms)
                        await drain()
                if initial=="budget" and not capture.post_busy() and not capture.verified:
                    capture.post_sidebar_status=await mount_post_sidebar("""),
    ("""                        capture.post_sidebar_opens+=1
                        await human_wait(page,settle_ms)
                        await drain()""",
     """                        capture.post_sidebar_opens+=1
                        mounted=time.monotonic()
                        await human_wait(page,settle_ms)
                        await drain()
                        await capture.wait_native(page,route,"sidebar",mounted+_MOUNT_WINDOW,
                                                  human_wait,_is_login_url)"""),
    ('''            if capture.verified or capture.hard_error:
                break
    except Exception as e:
        error = f"打开评论页失败: {type(e).__name__}"''',
     '''            if capture.verified or capture.hard_error:
                break
        if capture.entry_status=="opened" and not capture.verified and not error:
            await capture.wait_native(page,"","comment",time.monotonic()+_COMMENT_WINDOW,human_wait,_is_login_url)
    try:
        await asyncio.wait_for(scan(),timeout=max(0,_READ_WINDOW-(time.monotonic()-capture.started)))
    except asyncio.TimeoutError:
        capture.read_timeout=True
        error="视频号评论读取达到总时限"
    except Exception as e:
        error = f"打开评论页失败: {type(e).__name__}"'''),
    ("            page.remove_listener(\"response\", on_response)\n        await drain()",
     "            page.remove_listener(\"request\", capture.post_requested)\n"
     "            page.remove_listener(\"requestfailed\", capture.post_failed)\n"
     "            page.remove_listener(\"response\", on_response)\n        await drain()"),
)


# Preserve installed 773 fetchers as an exact reversible stage.
PAGER_EDITS=(
    ("import advance_post_rows, mount_post_sidebar, on_post_list, open_scoped_entry",
     "import advance_post_rows, mount_post_sidebar, on_post_list, open_scoped_entry, step_work_pager"),
    ("""                for step in range(min(max_scrolls,6)):
                    if (not on_post_list(page.url,route,allow_query=True) or capture.overflow""",
     """                pager_origin=None
                pager_finished=False
                for step in range(min(max_scrolls,6)):
                    if (not on_post_list(page.url,route,allow_query=True) or capture.overflow"""),
    ("""                    moved=await advance_post_rows(page,route)
                    if not moved:""",
     """                    moved=await advance_post_rows(page,route)
                    if not moved and not pager_finished:
                        page_step=await step_work_pager(page,route,capture,pending,pager_origin)
                        if page_step is False:
                            break
                        pager_finished=pager_origin is not None or page_step is None
                        if page_step is not None:
                            pager_origin=page_step
                            moved=True
                    if not moved:"""),
)


# Upgrade from 783 without altering the fingerprints of earlier installations.
INDEXED_PAGE_EDITS=(
    ("pager_finished=pager_origin is not None or page_step is None",
     "pager_finished=page_step is None or (pager_origin is not None and pager_origin[3])"),
)


# Keep older native installations reversible through their own exact stages.
RESPONSE_STATUS_EDITS=(
    ("payload = await resp.json() if resp.status == 200 else None",
     "payload = await resp.json() if resp.status in (200, 201) else None"),
    ("        capture.ingest(resp.url, resp.status, body, payload)\n        capture.response_read(getattr(resp,\"request\",None))",
     "        outcome = capture.ingest(resp.url, resp.status, body, payload)\n        capture.response_read(getattr(resp,\"request\",None), outcome)"),
)


# The comment pane's scroll budget is independent of the native work
# directory. Permit deeper numbered navigation only if every previous step
# was a confirmed, advancing page. Keep short caller budgets and timeouts.
DEEP_INDEX_EDITS=(
    ("""                pager_finished=False
                for step in range(min(max_scrolls,6)):""",
     """                pager_finished=False
                for step in range(12 if max_scrolls>=6 else max_scrolls):
                    deep=step>=6
                    if deep and (not pager_origin or pager_finished or pager_origin[3] or not pager_origin[5]
                                 or pager_origin[1]!=step or pager_origin[1]+1>=pager_origin[2]
                                 or capture.page_advances!=step or capture.route_target
                                 or capture.route_receipts<=pager_origin[6] or len(capture._entry_owners)<=pager_origin[4]):
                        break"""),
    ("""                    moved=await advance_post_rows(page,route)
                    if not moved and not pager_finished:""",
     """                    moved=False if deep else await advance_post_rows(page,route)
                    if not moved and not pager_finished:"""),
)


# A known parent can receive new replies long after the original read.
REPLY_DELTA_EDITS=(
    ("    new = [c for cid, c in capture.rows.items() if cid not in known_cids]",
     "    from mediahub.channels_comment_patch import fresh_channel_rows\n"
     "    new = fresh_channel_rows(capture.rows, known_cids)"),
)


PUBLICATION_EDITS=((
    "                    def _route_complete() -> bool:",
    """                    if current_route["ids"] and not post_errors:
                        try:
                            from mediahub.channels_publication import read_labels
                            await read_labels(page, [collected[k] for k in current_route["ids"] if k in collected])
                        except Exception:
                            _log.debug("Channels status labels unavailable")

                    def _route_complete() -> bool:"""),)


def transform(raw):
    return transform_staged(raw,SHA,(EDITS,LEGACY_ENTRY_EDITS,READY_EDITS,ENTRY_RESULT_EDITS,MANAGEMENT_EDITS,RENDER_EDITS,SECOND_RENDER_EDITS,DIRECT_ROUTE_EDITS,EVIDENCE_EDITS,POST_RENDER_EDITS,POST_PAGE_EDITS,POST_PROGRESS_EDITS,POST_SIDEBAR_EDITS,POST_MENU_EDITS,POST_WAIT_EDITS,PAGER_EDITS,INDEXED_PAGE_EDITS,RESPONSE_STATUS_EDITS,DEEP_INDEX_EDITS,REPLY_DELTA_EDITS,PUBLICATION_EDITS),PATH)

def repair(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    return replace_source(target,raw,changed) if changed is not None else status
