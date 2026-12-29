"""Read the logged-in creator's own video manager directly on the creator platform.

Use only native responses from the account's temporary tab. Do not replay a
rejected request, infer identity from a nickname, or copy authentication data.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from .ks_work_feed import ID_RE, ProfileFeed, self_web_id
from .work_timing import mark_creator_exclusions, mark_first_verified_page, mark_incomplete_rows

MANAGER = "https://cp.kuaishou.com/article/manage/video"
_USER_KEYS = ("encryptedUserId","encrypted_user_id","userId","userIdStr","user_id")
_AUTHOR_KEYS = ("authorId","encrypted_author_id","author_eid","author_id","ownerId","owner_id","encryptedAuthorId","authorEid")
_PHOTO_KEYS = ("encryptedPhotoId","encrypted_photo_id","photo_eid","photoEid","photoIdStr","photo_id_str","photoId","photo_id","photoID","workId","work_id")
_PHOTO_NODES = ("photo","photo_info","video_info","work_info","photoInfo","videoInfo","workInfo")
_LISTS = ("list","photos","photoList","videoList","works","worksList","items","records","feeds")
_OWNER_NO = re.compile(r"[1-9][0-9]{0,19}\Z")
_NUM = re.compile(r"[0-9]{1,18}\Z")


def _kind(url):
    try:
        u=urlsplit(url)
    except (TypeError,ValueError):
        return ""
    if u.scheme!="https" or u.netloc!="cp.kuaishou.com":
        return ""
    path=u.path.lower().rstrip("/")
    if not path.startswith(("/rest/","/api/")):
        return ""
    if re.search(r"/(recommend|search|draft|comment|fans|favorite|music|template|ad)(/|$)",path):
        return ""
    if re.search(r"/(?:(?:user|account|creator|profile|personal)/(?:info|profile|current|base|self|get|userinfo)|userinfo|currentuser)$",path):
        return "profile"
    if (re.search(r"/(works?|photos?|videos?|article|publish)(/|$)",path)
            and re.search(r"(list|manage|published|/page|/query|/feed)",path)):
        return "list"
    return ""


def _ids(row,keys):
    values=(str(row[key]) for key in keys if key in row)
    return {v for v in values if ID_RE.fullmatch(v) or _OWNER_NO.fullmatch(v)}


def _user_ids(node):
    # A principal may be the operator of a managed account. It is only
    # useful as a fallback when there is no explicit user identifier.
    return _ids(node,_USER_KEYS+("eid",)) or _ids(node,("principalId",))


def _owner_groups(envelope,kind):
    for node in envelope:
        if kind=="profile":
            yield _user_ids(node) or _ids(node,_AUTHOR_KEYS)
        else:
            yield _ids(node,_AUTHOR_KEYS+_USER_KEYS)
        for key in ("profile","userInfo","user","creatorInfo","owner","userProfile","accountInfo"):
            child=node.get(key)
            if isinstance(child,dict):
                yield _user_ids(child)
                if isinstance(child.get("profile"),dict):
                    yield _user_ids(child["profile"])


def _row_identity(row, *, secondary=False):
    """Separate the author from the operator/viewer attached to a work."""
    explicit=set()
    fallback=set()
    for node in (row,*(row.get(k) for k in _PHOTO_NODES)):
        if not isinstance(node,dict):
            continue
        explicit.update(_ids(node,_AUTHOR_KEYS))
        for key in ("author","authorInfo","author_info","owner"):
            author=node.get(key)
            if isinstance(author,dict):
                explicit.update(_ids(author,_AUTHOR_KEYS+_USER_KEYS+("id","eid")) or _user_ids(author))
        # A bare user or principal on a manager record is not necessarily
        # its author. It must never override a conflicting explicit author.
        fallback.update(_ids(node,_USER_KEYS))
        for key in ("userInfo","user"):
            user=node.get(key)
            if isinstance(user,dict):
                fallback.update(_user_ids(user) or _ids(user,("id",)))
    if explicit and not secondary:
        return "author",explicit
    if fallback:
        return "user",fallback
    return "principal",_ids(row,("principalId",))


def _historical_cover_ids(nodes, existing):
    """Read only a known public photo key from a first-party cover, never fetch it."""
    matches=set()
    if not existing or not any(_OWNER_NO.fullmatch(str(n.get(k,"")))
                               for n in nodes for k in _PHOTO_KEYS):
        return matches
    for node in nodes:
        for field in ("coverUrl","photoCoverUrl","cover_url"):
            value=node.get(field)
            if not isinstance(value,str) or len(value)>2048:
                continue
            try:
                url=urlsplit(value)
                if (url.scheme!="https" or not re.fullmatch(r"p[0-9]+\.a\.yximgs\.com",url.netloc)
                        or not url.path.startswith("/upic/")):
                    continue
                keys=parse_qs(url.query,keep_blank_values=True,max_num_fields=64).get("clientCacheKey",[])
            except ValueError:
                continue
            if len(keys)==1:
                match=re.fullmatch(r"(3[A-Za-z0-9]{14})(?:_ccc|_ev2)?\.jpg",keys[0])
                if match and match[1] in existing:
                    matches.add(match[1])
    return matches


_RESERVATION_NODES = ("scheduleInfo","schedule_info","scheduledPublishInfo","scheduled_publish_info",
                      "timingPublishInfo","timing_publish_info","reservePublishInfo","reserve_publish_info")
_PUBLISH_STATES = ("publishStatus","publish_status","publishState","publish_state","status",
                   "publishStatusText","publish_status_text","publishStatusDesc","publish_status_desc",
                   "statusText","status_text","statusDesc","status_desc","publishStateText","publish_state_text",
                   "scheduleStatusText","schedule_status_text","timingStatusText","timing_status_text")
_RESERVATION_TIMES = ("scheduledPublishTime","schedulePublishTime","scheduled_publish_time","schedule_publish_time",
                      "scheduledTime","scheduled_time","timingPublishTime","timing_publish_time",
                      "reservePublishTime","reserve_publish_time","scheduledAt","scheduled_at","publishTime","publish_time",
                      "photoPublishTime","photo_publish_time","publishedAt","published_at")


def _photo_refs(node):
    return {str(node[k]) for k in _PHOTO_KEYS if k in node}


def _paired_metadata(nodes):
    """Only treat a stats container as work metadata if it repeats the work ID."""
    ids=set().union(*(_photo_refs(n) for n in nodes))-{"","0","None"}
    if not ids:
        return []
    paired=[]
    for n in nodes:
        for key in ("photoData","photo_data","dataInfo","data_info"):
            meta=n.get(key)
            if not isinstance(meta,dict):
                continue
            own=_photo_refs(meta)
            if own and own<=ids:
                paired.append(meta)
    return paired


def _reservation_evidence(source):
    paired=_paired_metadata(source)
    details=paired+[node[key] for node in source+paired for key in ("publishInfo","publish_info") if isinstance(node.get(key),dict)]
    reservation=[node[key] for node in source+details for key in _RESERVATION_NODES if isinstance(node.get(key),dict)]
    # Metadata can veto a conflicting author but cannot establish ownership of a new work.
    authors=set()
    for node in details+reservation:
        role,owners=_row_identity(node)
        if role=="author":
            authors.update(owners)
    return _reservation_state(source+details+reservation,bool(reservation)),authors


def _reservation_state(nodes,has_reservation):
    """Classify explicit creator fields; all other return values are diagnostic categories."""
    states={value.strip().lower() for node in nodes for key in _PUBLISH_STATES
            if isinstance(value:=node.get(key),str)}
    for node in nodes:
        for key in _PUBLISH_STATES:
            value=node.get(key)
            if isinstance(value,dict):
                states.update(v.strip().lower() for name in ("text","label","name","statusText","desc","description","statusDesc","status_text")
                              if isinstance((v:=value.get(name)),str))
    # An early release may retain its original reservation timestamp.
    if states & {"published","publish_success","已发布","发布成功"}:
        return "published"
    if states & {"已取消预约","预约已取消","取消预约","已取消定时发布","schedule_canceled","schedule_cancelled"}:
        return "cancelled"
    # Accept creator status text only, never a caption or a bare numeric enum.
    # A past appointment or a cancellation is not evidence of a pending work.
    now=time.time()
    for status in states:
        stamp=r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?"
        match=(re.fullmatch(r"(?:将于|预计于|已预约于)\s*"+stamp+r"\s*(?:定时)?发布",status) or
               re.fullmatch(r"(?:预约发布|定时发布)(?:时间)?\s*[:：]?\s*"+stamp,status))
        if match:
            try:
                scheduled=datetime(*map(int,match.groups("0")),tzinfo=timezone(timedelta(hours=8)))
                if now+60 < scheduled.timestamp() < now+366*86400:
                    return "scheduled"
            except (ValueError,OverflowError,OSError):
                continue
    if states & {"scheduled","pending_publish","scheduled_publish","定时发布中","预约中","待定时发布",
                 "预约待发布","已预约发布","定时待发布","预约发布","定时发布","已预约","已定时","等待定时发布","待预约发布"}:
        return "scheduled"
    has_time=False
    for node in nodes:
        for key in _RESERVATION_TIMES:
            if key not in node:
                continue
            has_time=True
            value=node[key]
            if type(value) not in (str,int):
                continue
            stamp=str(value)
            if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?",stamp):
                seconds=int(stamp)//(1000 if len(stamp)==13 else 1)
            elif key in _PUBLISHED_TIMES:
                seconds=_work_seconds(stamp)
                if seconds is None:
                    continue
            elif 19<=len(stamp)<=40:
                try:
                    parsed=datetime.fromisoformat(stamp.replace("Z","+00:00"))
                    if parsed.tzinfo is None:
                        continue
                    seconds=parsed.timestamp()
                except (ValueError,OverflowError,OSError):
                    continue
            else:
                continue
            if now+60 < seconds < now+366*86400:
                return "scheduled"
    if has_time:
        return "unconfirmed_time"
    if any(key in node for node in nodes for key in _PUBLISH_STATES):
        if not states and any(type(node.get(key)) is int for node in nodes for key in _PUBLISH_STATES):
            return "unconfirmed_status_code"
        return "unconfirmed_status"
    if any(key in node for node in nodes for key in ("isScheduled","is_scheduled","isScheduledPublish","is_scheduled_publish")):
        return "unconfirmed_flag"
    return "unconfirmed_schedule_info" if has_reservation else "no_marker"


_PUBLISHED_TIMES=("publishTime","publish_time","photoPublishTime","photo_publish_time","publishedAt","published_at")


def _work_seconds(raw):
    """A manager publication field only. Never substitute the request or import time."""
    stamp=str(raw).strip()
    if re.fullmatch(r"[1-9][0-9]{9}(?:[0-9]{3})?",stamp):
        return int(stamp)//(1000 if len(stamp)==13 else 1)
    if not re.fullmatch(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?",stamp):
        return None
    try:
        text=re.sub(r"[/年月]","-",stamp.replace("日","")).replace("Z","+00:00")
        date,clock=re.split("[T ]",text,maxsplit=1)
        year,month,day=map(int,date.split("-"))
        parsed=datetime.fromisoformat(f"{year:04d}-{month:02d}-{day:02d}T{clock}")
        if not parsed.tzinfo:
            parsed=parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        seconds=int(parsed.timestamp())
        return seconds if 0<seconds<10**10 else None
    except (ValueError,OverflowError,OSError):
        return None


# Read only manager rows. The published time can be present in the UI
# even when the list response omits it. Never open a caption or a cover.
_ROW_REFS=r"""row=>{
    const attrs=['data-photo-id','data-photoid','data-video-id','data-work-id','data-photo-eid',
        'data-photo-id-str','data-encrypted-photo-id','data-row-key'];
    const ids=attrs.map(k=>'['+k+']').join(',');
    const nodes=[row,...row.querySelectorAll(ids),row.closest(ids)].filter(Boolean);
    const found=nodes.flatMap(n=>attrs.map(k=>n.getAttribute(k))).filter(Boolean);
    for(const a of row.querySelectorAll('a[href]')){
        let url;
        try {url=new URL(a.getAttribute('href'),document.baseURI);}catch(_){continue;}
        if(url.origin!=='https://cp.kuaishou.com')continue;
        const queries=[url.searchParams];
        if(url.hash.includes('?'))queries.push(new URLSearchParams(url.hash.slice(url.hash.indexOf('?')+1)));
        for(const params of queries)for(const name of ['photoId','photoID','photo_id','encryptedPhotoId',
                'encrypted_photo_id','photoEid','photo_eid','photoIdStr','photo_id_str','workId','work_id','videoId','video_id'])
            for(const id of params.getAll(name))if(id)found.push(id);
    }
    return found;
}"""

_RELEASE_ROWS=r"""targets=>{
    const refs="""+_ROW_REFS+r""";
    const clean=s=>s.replace(/[\s\u200b-\u200d\ufeff]/g,'');
    const visible=e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible' &&
        !e.closest('form,nav,aside,dialog,[role=dialog],[aria-hidden=true],[contenteditable=true]');
    const marks=[...document.querySelectorAll('span,div,p,td,strong,label,b,em,time,i')]
        .filter(n=>n.textContent.length<72 && n.textContent.includes('已发布') && visible(n) &&
            /^已发布(?:\d{4}[-/.年]|$)/.test(clean(n.innerText||'')));
    const hits=new Map(), lookup=new Map(targets.map(t=>[t.title,t]));
    const corroborated=new Set(), needsPeer=new Set(), conflicts=new Set();
    for(const el of marks.slice(0,180)){
        if(marks.some(m=>m!==el && el.contains(m)))continue;
        for(let row=el,d=0;row && row!==document.body && d<10;row=row.parentElement,d++){
            const raw=row.innerText||'';
            if(raw.length>3000 || raw.split('已发布').length>2 || /待发布|预约发布|定时发布|未通过|审核中|已取消/.test(raw))break;
            const matches=[...raw.matchAll(/(\d{4}-\d{2}-\d{2})\s+(\d\d:\d\d(?::\d\d)?)(?!\d)/g)];
            if(matches.length!==1)continue;
            const [match]=matches;
            const prefix=clean(raw.slice(0,match.index));
            if(!prefix.endsWith('已发布'))continue;
            const text=prefix.slice(0,-3).replace(/^(?:\d{1,2}:)?\d{2}:\d{2}/,'');
            const target=lookup.get(text);
            if(!target)continue;
            const found=refs(row);
            // Adjacent inline counter cells may have no separator in
            // innerText. Match the leading play cell, then both other
            // counters. Never use a coincidentally matching like count.
            const counters=[], walk=document.createTreeWalker(row,NodeFilter.SHOW_TEXT);
            for(let node;(node=walk.nextNode());){
                if(!(el.compareDocumentPosition(node)&Node.DOCUMENT_POSITION_FOLLOWING))continue;
                const value=clean(node.nodeValue).replace(/,/g,'');
                if(/^\d{1,15}$/.test(value) && visible(node.parentElement))counters.push(value);
            }
            if(!found.length && counters.length<3)continue;
            const sameMetrics=t=>t.plays && t.plays===counters[0] && t.pair &&
                t.pair===[counters[1],counters[2]].sort().join('/');
            const valid=found.length ? found.every(id=>target.ids.includes(id)) : sameMetrics(target);
            if(target.peer){
                // The two releases have identical captions. Require the other
                // verified row and its own minute when the new row has no ID.
                const peer=target.peer, minute=match[1]+' '+match[2].slice(0,5);
                const other=found.length ? found.every(id=>peer.ids.includes(id)) : sameMetrics(peer);
                if(other && !valid && minute===peer.minute && !corroborated.has(target.key)){
                    corroborated.add(target.key);
                    break;
                }
                if(!valid || other || minute===peer.minute)conflicts.add(target.key);
                if(!found.length)needsPeer.add(target.key);
            }
            hits.set(target.key,!valid || hits.has(target.key)?'':match[1]+' '+match[2]);
            break;
        }
    }
    return [...hits].filter(([key,stamp])=>stamp && !conflicts.has(key) &&
        (!needsPeer.has(key) || corroborated.has(key)));
}"""


def _caption_key(work):
    return re.sub(r"[\s\u200b-\u200d\ufeff]","",work.get("desc",""))


def _release_targets(works,links,known_times=None):
    known_times=known_times or {}
    groups={}
    for work in works:
        groups.setdefault(_caption_key(work),[]).append(work)

    def identity(work,title):
        item=work["item_id"]
        ids={item}
        for number,public in links.items():
            if item in (number,public):
                ids.update((number,public))
        pair=[str(work[k]) for k in ("like_count","comment_count") if k in work]
        return dict(key=item,title=title,ids=sorted(ids),plays=str(work.get("play_count") or ""),
                    pair="/".join(sorted(pair)) if len(pair)==2 else "")

    targets=[]
    for title,group in groups.items():
        missing=[w for w in group if not w.get("create_time") and w["item_id"] not in known_times]
        if not 6<=len(title)<2000 or len(missing)!=1 or len(group)>2:
            continue
        target=identity(missing[0],title)
        if len(group)==2:
            other=next(w for w in group if w is not missing[0])
            stamp=other.get("create_time") or known_times.get(other["item_id"],0)
            peer=identity(other,title)
            if (not 0<stamp<=time.time() or set(peer["ids"]) & set(target["ids"])
                    or any(type(w.get(k)) is not int or w[k]<0 for w in group
                           for k in ("play_count","like_count","comment_count"))
                    or any(not peer[k] or not target[k] or peer[k]==target[k] for k in ("plays","pair"))):
                continue
            peer["minute"]=datetime.fromtimestamp(stamp,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
            target["peer"]=peer
        targets.append(target)
    return targets


def _picker_caption(target,works,known_times):
    title=_caption_key(target)
    if not 6<=len(title)<2000:
        return ""
    group=[w for w in works if _caption_key(w)==title]
    if len(group)==1:
        return title
    minutes=[(w.get("create_time") or known_times.get(w["item_id"],0))//60 for w in group]
    return title if len(group)==2 and min(minutes)>0 and minutes[0]!=minutes[1] else ""


def _apply_releases(works,observed,publications,known_times=None):
    """Recheck against the complete catalog. Preserve better API precision."""
    applied=0
    eligible={t["key"]:t for t in _release_targets(works,{},known_times)}
    for work in works:
        key=work["item_id"]
        if key not in eligible or publications.get(key) in ("scheduled","cancelled"):
            continue
        target=eligible[key]
        stamps=observed.get((key,target["title"]),set())
        if len(stamps)==1 and (stamp:=_work_seconds(next(iter(stamps)))) and stamp<=time.time():
            peer=target.get("peer")
            if peer and stamp//60==_work_seconds(peer["minute"])//60:
                continue
            work.update(create_time=stamp,status="published")
            publications[key]="published"
            applied+=1
    return len(eligible),applied


def _work_id(row,existing):
    photos=[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
    photo=photos[0] if photos else row
    # Video metadata and the public ID can sit on different levels. A
    # numeric internal ID must not duplicate an existing public work.
    nodes=(*photos,row)
    identifiers=[str(n[k]) for k in _PHOTO_KEYS+("id",)
                 for n in nodes if (k!="id" or n is photo) and type(n.get(k)) in (str,int)
                 and re.fullmatch("[a-zA-Z0-9_-]{1,96}",str(n[k])) and str(n[k])!="0"]
    known=set(identifiers).intersection(existing)
    if not identifiers or len(known)>1:
        return None
    return next(iter(known)) if known else next((i for i in identifiers if not i.isdecimal()),identifiers[0])


def _cover_url(nodes):
    for node in nodes:
        candidates=[node.get(k) for k in ("coverUrl","photo_cover_url","photoCoverUrl","cover_url","webpCoverUrl","webp_cover_url")]
        for key in ("coverUrls","cover_urls"):
            values=node.get(key)
            if isinstance(values,list):
                candidates.extend(v.get("url") if isinstance(v,dict) else v for v in values[:12])
        for value in candidates:
            if (not isinstance(value,str) or not value.startswith("https://") or len(value)>2048
                    or re.search(r"[\x00-\x20\\]",value)):
                continue
            try:
                url=urlsplit(value)
                if url.hostname and url.username is None and url.password is None:
                    return value
            except ValueError:
                continue
    return ""


def _work(row,existing=()):
    ident=_work_id(row,existing)
    if not ident:
        return None
    nodes=(*(row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)),row)
    work={"item_id":ident}
    title=next((n[k] for n in nodes for k in ("caption","photoCaption","photo_caption","title")
                if isinstance(n.get(k),str) and n[k].strip()),"")
    if title:
        work["desc"]=title.strip()[:2000]
    paired=_paired_metadata(nodes)
    if cover:=_cover_url((*nodes,*paired)):
        work["cover_url"]=cover
    refs=set().union(*(_photo_refs(n) for n in nodes),{ident})-{"","0","None"}
    scopes=list(nodes)+[n[k] for n in nodes for k in ("stats","photoStats","statistics","photoData","photo_data","dataInfo",
                        "photoStatistics","videoStats","photo_stats","photo_statistics","video_stats","work_stats","data_info","photoStat","workStats")
                        if isinstance(n.get(k),dict) and _photo_refs(n[k])<=refs]
    timing=[*nodes,*(n[k] for n in nodes for k in ("publishInfo","publish_info") if isinstance(n.get(k),dict))]
    publication=[*timing,*paired,*(n[k] for n in paired for k in ("publishInfo","publish_info") if isinstance(n.get(k),dict))]
    # A stats timestamp dates the sample, not the publication. For an
    # explicitly released work a future appointment cannot be its release.
    for fields,aliases in ((publication,_PUBLISHED_TIMES),
                           (timing,("createTime","photoCreateTime","photo_create_time","create_time","timestamp"))):
        stamps={s for n in fields for k in aliases if k in n and (s:=_work_seconds(n[k])) is not None}
        if stamps:
            if fields is publication and _reservation_state(publication,False)=="published":
                stamps={s for s in stamps if s<=time.time()}
            if len(stamps)==1:
                work["create_time"]=stamps.pop()
            break
    for field,aliases in (("play_count",("viewCount","playCount","videoPlayCount","photoViewCount","photoPlayCount","playCnt","play_count","view_count","photo_play_count","photo_view_count","video_play_count")),
                          ("like_count",("realLikeCount","likeCount","photoLikeCount","likeCnt","like_count")),
                          ("comment_count",("commentCount","photoCommentCount","commentCnt","comment_count")),
                          ("share_count",("shareCount","photoShareCount","shareCnt","share_count")),
                          ("collect_count",("collectCount","favoriteCount","collect_count"))):
        count=next((int(n[k]) for n in scopes for k in aliases if _NUM.fullmatch(str(n.get(k,"")))),None)
        if count is not None:
            work[field]=count
    return work if len(work)>1 else None


def _previous_works(identity,known_times=None):
    """Anonymous manager rows can only update IDs already owned by this account."""
    account=getattr(identity,"account_id",None)
    if type(account) is not int or account<=0:
        return set()
    from app.db import get_session
    from app.models import AccountWork
    from sqlmodel import select
    with get_session() as session:
        fields=(AccountWork.item_id,) if known_times is None else (AccountWork.item_id,AccountWork.create_time)
        own=select(*fields).where(
            AccountWork.account_id==account,AccountWork.platform=="kuaishou")
        other=select(AccountWork.item_id).where(
            AccountWork.account_id!=account,AccountWork.platform=="kuaishou")
        rows=session.exec(own.where(AccountWork.item_id.not_in(other))).all()
        if known_times is None:
            return set(rows)
        known_times.update((item,stamp) for item,stamp in rows if stamp and 0<stamp<=time.time())
        return {item for item,_ in rows}


async def _live_number(page):
    """Observe the manager session without navigating or copying credentials."""
    try:
        from app.browser.ks_fetcher import _read_ks_creator_cookies, _is_ks_creator_auth_cookie
        cookies,checked=await _read_ks_creator_cookies(page.context)
    except Exception:
        return ""
    if not checked or not any(_is_ks_creator_auth_cookie(c.get("name","")) for c in cookies):
        return ""
    numbers={str(c.get("value","")) for c in cookies if c.get("name")=="userId"}
    number=next(iter(numbers)) if len(numbers)==1 else ""
    return number if _OWNER_NO.fullmatch(number) else ""


def _creator_number(identity):
    """Return only an account-bound CP userId, never a token or proof of live login."""
    aid=getattr(identity,"account_id",None)
    if type(aid) is not int or aid<=0 or getattr(identity,"platform","")!="kuaishou":
        return ""
    numbers=set()
    now=time.time()
    for state in getattr(identity,"bridge_states",()) or ():
        try:
            saved=json.loads(state)
        except (TypeError,ValueError):
            continue
        if not isinstance(saved,dict) or not isinstance(saved.get("cookies"),list):
            continue
        authenticated=False
        ids=set()
        for cookie in saved["cookies"]:
            if not isinstance(cookie,dict) or cookie.get("domain") not in (
                    ".kuaishou.com","cp.kuaishou.com",".cp.kuaishou.com"):
                continue
            if cookie.get("path","/")!="/" or not cookie.get("value"):
                continue
            try:
                expires=float(cookie.get("expires",-1))
            except (TypeError,ValueError):
                continue
            if not (expires==-1 or expires>now):
                continue
            name=str(cookie.get("name",""))
            if name=="kuaishou.web.cp.api_ph" or (name.startswith("kuaishou.web.cp.") and name.endswith("_st")):
                authenticated=True
            if name=="userId":
                ids.add(str(cookie["value"]))
        if authenticated:
            numbers.update(ids)
    number=next(iter(numbers)) if len(numbers)==1 else ""
    return number if _OWNER_NO.fullmatch(number) else ""


class ManagerFeed:
    def __init__(self,uid,number=""):
        self.expected={value for value in (uid,number) if ID_RE.fullmatch(value) or _OWNER_NO.fullmatch(value)}
        self.existing=set()
        self.verified=False
        self.pending=set()
        self.session_bound=False
        self.profile_number=""
        self.row_mismatch=False
        self.row_error=""
        self.unlinked=False
        self.anonymous=False
        self.error=""
        self.batches=[]
        self.start_page()

    def start_page(self):
        self.empty_list=False
        self.unknown_shape=False
        self.unreadable=False

    def missing_list_reason(self):
        if self.unknown_shape:
            return "ks_manager_shape"
        if self.unreadable:
            return "ks_manager_unreadable"
        return "ks_manager_empty" if self.empty_list else "ks_manager_absent"

    def consume(self,kind,body):
        if not isinstance(body,dict) or self.error:
            return
        data=body.get("data",body)
        envelope=[body]+([data] if isinstance(data,dict) and data is not body else [])
        # CP may wrap a paginated photo list. Only follow named containers,
        # carrying status and account evidence from every accepted level.
        if kind=="list" and isinstance(data,dict):
            for key in ("page","pageData","pageInfo","photoList","videoList","worksList"):
                child=data.get(key)
                if isinstance(child,dict) and any(isinstance(child.get(k),list) for k in _LISTS):
                    envelope.append(child)
        if any(n.get("success") is False or n.get("result") not in (None,1,"1") or
               n.get("code") not in (None,0,"0",200,"200") or n.get("errors") for n in envelope):
            failure=ProfileFeed()
            failure.reject_business("rest",envelope)
            self.error=("ks_manager_login" if failure.stop_reason=="logged_out" else
                        failure.stop_reason or "ks_manager_rejected")
            return
        # A numeric-only response can precede the profile pairing. Preserve
        # it until the rest of this account's responses have been processed.
        for owners in sorted(_owner_groups(envelope,kind),key=len,reverse=True):
            if not owners:
                continue
            if self.conflicts(owners|self.pending):
                self.error="ks_manager_owner_profile" if kind=="profile" else "ks_manager_owner_list"
                return
            if self.match(owners):
                # Some installations retain only the public creator ID. Pair
                # it with a number only within the very same CP profile node.
                if kind=="profile" and any(ID_RE.fullmatch(v) for v in owners & self.expected):
                    number=next((v for v in owners if v.isdecimal()),"")
                    if number:
                        self.profile_number=number
                self.expected.update(owners)
                self.pending.difference_update(owners)
                self.verified=True
            else:
                self.pending.update(owners)
        if kind!="list":
            return
        lists=[n[k] for n in envelope for k in _LISTS if isinstance(n.get(k),list)]
        if isinstance(data,list):
            lists.append(data)
        populated=[rows for rows in lists if rows]
        if not populated:
            self.empty_list |= bool(lists)
            self.unknown_shape |= not lists
            return
        batch=populated[0]
        if any(len(rows)>200 for rows in populated):
            self.error="ks_manager_oversize"
            return
        if any(rows!=batch for rows in populated[1:]):
            self.error="ks_manager_ambiguous"
            return
        self.batches.append(batch)

    def conflicts(self,ids):
        return any(len({x for x in self.expected|ids if x.isdecimal()==numeric})>1 for numeric in (True,False))

    def match(self,ids):
        return bool(self.expected & ids) and not self.conflicts(ids)

    def link_historical_author(self):
        """Link only an otherwise unknown numeric author on matching prior works.

        Two distinct public photo IDs must already belong exclusively to this
        account. Never use an internal row ID, a caption, or another account's
        photos. This does not authorize unidentified neighbours.
        """
        if (self.error or len(self.existing)<2 or not self.expected
                or any(i.isdecimal() for i in self.expected)):
            return
        authors=set()
        matches=set()
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                role,owners=_row_identity(row)
                if role!="author":
                    continue
                if self.conflicts(owners):
                    return
                numbers={v for v in owners if v.isdecimal()}
                if not numbers:
                    continue
                authors.update(numbers)
                if len(authors)>1 or self.pending-authors:
                    return
                # Require an explicit numeric author on the video itself.
                nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
                if not any(_ids(n,_AUTHOR_KEYS) & numbers for n in nodes):
                    continue
                public={str(n[k]) for n in nodes for k in _PHOTO_KEYS if k in n
                        and not str(n[k]).isdecimal() and str(n[k]) in self.existing}
                work=_work(row,self.existing)
                if len(public)==1 and work and work["item_id"] in public:
                    matches.update(public)
        if len(matches)>=2 and len(authors)==1:
            self.expected.update(authors)
            self.pending.difference_update(authors)

    def _work_links(self):
        """Correlate public and numeric photo IDs across this CP read only."""
        linked={}
        reverse={}
        covers=set()
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
                ids={str(n[k]) for n in nodes for k in _PHOTO_KEYS
                     if type(n.get(k)) in (str,int) and str(n[k])!="0"
                     and re.fullmatch("[a-zA-Z0-9_-]{1,96}",str(n[k]))}
                if len(nodes)>2:
                    generic={str(n["id"]) for n in nodes[1:] if type(n.get("id")) in (str,int)
                             and str(n["id"])!="0" and re.fullmatch("[a-zA-Z0-9_-]{1,96}",str(n["id"]))}
                    if len(generic)>1 or (ids and generic-ids):
                        return None
                numbers={v for v in ids if _OWNER_NO.fullmatch(v)}
                public={v for v in ids if not v.isdecimal()}
                hints=_historical_cover_ids(nodes,self.existing)
                if len(ids & self.existing)>1 or len(public|hints)>1 or len(numbers)>1:
                    return None
                if not numbers or not (public or hints):
                    continue
                if len(numbers)!=1 or len(public|hints)!=1:
                    return None
                number=next(iter(numbers))
                photo=next(iter(public|hints))
                if linked.setdefault(number,photo)!=photo or reverse.setdefault(photo,number)!=number:
                    return None
                if not public:
                    covers.add(number)
        # Never promote an anonymous row based on a thumbnail alone.
        if covers and (not self.session_bound or len(reverse.keys() & self.existing)<2):
            return None
        return linked

    def record_mismatch(self,stage="page",page=0):
        # Keep payloads, account numbers and photo IDs out of diagnostic logs.
        roles=set()
        shapes=set()
        usable=set()
        unresolved=parsed_unmatched=0
        matched=set()
        covers=set()
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                role,owners=_row_identity(row)
                if owners:
                    roles.add(role)
                    shapes.add((sum(v.isdecimal() for v in owners),sum(not v.isdecimal() for v in owners),
                                len(owners & self.expected)))
                work=_work(row,self.existing)
                if work and self._direct_history(row,work["item_id"]):
                    usable.add(work["item_id"])
                elif owners and not self.match(owners):
                    unresolved+=1
                    parsed_unmatched+=int(bool(work))
                nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
                matched.update(str(n[k]) for n in nodes for k in _PHOTO_KEYS
                               if k in n and str(n[k]) in self.existing)
                covers.update(_historical_cover_ids(nodes,self.existing))
        logging.getLogger(__name__).warning(
            "KS creator work evidence: reason=%s bound=%s profile_pair=%s roles=%s history=%d direct=%d cover=%d "
            "stage=%s page=%d usable=%d unresolved=%d user_shapes=%s omitted_rows=%d missing_id=%d "
            "parsed_unmatched=%d unparsed_unmatched=%d",
            self.row_error,self.session_bound,bool(self.profile_number),sorted(roles),
            len(self.existing),len(matched),len(covers),stage,page,len(usable),unresolved,sorted(shapes)[:8],self.incomplete,self.missing_id,
            parsed_unmatched,unresolved-parsed_unmatched)

    def _direct_history(self,row,photo):
        # A generic id may be a record ID. Require an unambiguous named
        # work key, exclusive to this account, with no competing public key.
        if photo not in self.existing:
            return False
        nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
        ids={str(n[k]) for n in nodes for k in _PHOTO_KEYS
             if type(n.get(k)) in (str,int) and str(n[k]) not in ("","0")}
        return ids & self.existing=={photo} and all(v==photo or v.isdecimal() and not photo.isdecimal()
                                                   for v in ids)

    def _known_user_rows(self):
        # Per-row user fields can describe different operators. This path
        # updates only existing works, never infers an alias for a neighbour.
        if not self.session_bound:
            return set()
        known=set()
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                role,owners=_row_identity(row)
                if self.match(owners):
                    continue
                work=_work(row,self.existing)
                if not work and role=="user" and owners & self.expected:
                    # No write and no alias evidence for a sparse bound row.
                    continue
                if not owners:
                    if not work or not self._direct_history(row,work["item_id"]):
                        return set()
                    continue
                if role!="user" or not work or not self._direct_history(row,work["item_id"]):
                    return set()
                known.add(work["item_id"])
        return known if len(known)>=2 else set()

    def _secondary_key(self,row,role,owners):
        # A row can carry the bound ID alongside the operator, or the same
        # operator in numeric and public form. Require the same field paths
        # and bound values on every row, including a potential new work.
        extra=owners-self.expected
        if role=="author" or not extra or len({v.isdecimal() for v in extra})!=len(extra):
            return None
        fields=set()
        for path in ("",*_PHOTO_NODES):
            node=row.get(path) if path else row
            if not isinstance(node,dict):
                continue
            for child in ("","userInfo","user"):
                source=node.get(child) if child else node
                if not isinstance(source,dict):
                    continue
                keys=_USER_KEYS+("eid","principalId","id") if child else _USER_KEYS+("principalId",)
                for key in keys:
                    if key in source and str(source[key]) in owners:
                        fields.add((path,child,key,str(source[key])))
        return (role,frozenset(fields)) if fields else None

    def _manager_alias(self,links):
        """Scope a secondary manager identifier to this response only.

        Never rewrite account identity. Only a live, matching CP login and
        two distinct unshared public works can correlate a field. A foreign
        explicit author, a mixed list, or conflicting profile always wins.
        """
        if not self.session_bound or len(self.existing)<2:
            return None
        alias=None
        matched=set()
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                role,owners=_row_identity(row)
                if not owners:
                    continue
                if role=="author":
                    if not self.match(owners):
                        return None
                    role,owners=_row_identity(row,secondary=True)
                    if not owners or self.match(owners):
                        continue
                if self.match(owners):
                    continue
                current=self._secondary_key(row,role,owners)
                if current is None:
                    return None
                if alias is not None and alias!=current:
                    return None
                alias=current
                nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
                work=_work(row,self.existing)
                if not work:
                    continue
                original=work["item_id"]
                photo=links.get(original,original)
                if (photo in self.existing and not photo.isdecimal()
                        and (self._direct_history(row,original) or
                             (original in links and any(str(n.get(k,""))==original
                                                        for n in nodes for k in _PHOTO_KEYS)))):
                    matched.add(photo)
        return alias if len(matched)>=2 else None

    def works(self,start=0,*,page_only=False):
        self.sparse_ids=set()
        self.id_only=0
        self.scheduled=self.cancelled=0
        self.publications={}
        scheduled,cancelled,published=set(),set(),set()
        self.row_mismatch=self.unlinked=self.anonymous=False
        self.incomplete=0
        self.missing_id=0
        self.missing_schedule_signals={}
        self.row_error=""
        if self.error or self.pending:
            return []
        links=self._work_links()
        if links is None:
            self.row_mismatch=True
            self.row_error="ks_manager_photo_link"
            return []
        alias=None
        known=set()
        checked_alias=False
        direct=set()
        sparse=[]
        out={}
        for batch in self.batches[start:]:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                role,owners=_row_identity(row)
                nodes=[row]+[row[k] for k in _PHOTO_NODES if isinstance(row.get(k),dict)]
                reservation,meta_authors=_reservation_evidence(nodes)
                if (role=="author" and self.conflicts(owners)) or self.conflicts(meta_authors):
                    self.row_mismatch=True
                    self.row_error="ks_manager_owner_row"
                    continue
                if meta_authors and not self.match(meta_authors):
                    self.unlinked=True
                    continue
                if reservation in ("scheduled","cancelled"):
                    if not self.match(owners) and (role=="author" or not (self.session_bound or self.verified)):
                        self.unlinked=True
                    item=_work_id(row,self.existing)
                    if item:
                        if item not in self.existing:
                            item=links.get(item,item)
                        (scheduled if reservation=="scheduled" else cancelled).add(item)
                    elif reservation=="scheduled":
                        self.scheduled+=1
                    else:
                        self.cancelled+=1
                    continue
                work=_work(row,self.existing)
                if not work:
                    if len(nodes)>1 or any(k in row for k in _PHOTO_KEYS+("photoStats","photoCaption","playCount","photoViewCount")):
                        # Never make a work from an ID alone. Keep the row in
                        # all ownership/link checks, then measure missing data
                        # after all pages and duplicate IDs have been merged.
                        ids={str(node[k]) for node in nodes for k in _PHOTO_KEYS
                             if type(node.get(k)) in (str,int) and str(node[k])!="0"
                             and re.fullmatch("[a-zA-Z0-9_-]{1,96}",str(node[k]))}
                        normalized={links.get(key,key) for key in ids}
                        bare=bool(ids) and all(set(node).issubset(_PHOTO_KEYS+_PHOTO_NODES+_USER_KEYS+_AUTHOR_KEYS+
                            ("id","user","userInfo","author","authorInfo","owner")) for node in nodes)
                        sparse.append((normalized,bare,reservation))
                        if role=="author" and not self.match(owners):
                            self.unlinked=True
                    continue
                original=work["item_id"]
                if original in links and original not in self.existing:
                    work["item_id"]=links[original]
                if owners and not self.match(owners):
                    if role!="author" and not checked_alias:
                        alias=self._manager_alias(links)
                        if not alias:
                            known=self._known_user_rows()
                        checked_alias=True
                    existing_user=role=="user" and original in known and self._direct_history(row,original)
                    if not existing_user and (not alias or self._secondary_key(row,role,owners)!=alias):
                        if self.conflicts(owners):
                            self.row_mismatch=True
                            if role=="author":
                                self.row_error="ks_manager_owner_row"
                            elif not self.row_error:
                                self.row_error="ks_manager_conflict_"+role
                        else:
                            self.unlinked=True
                        continue
                if not owners and not self.verified and work["item_id"] not in self.existing:
                    self.anonymous=True
                    continue
                if self._direct_history(row,original):
                    direct.add(original)
                if reservation=="published":
                    published.add(work["item_id"])
                    work["status"]="published"
                    if work.get("create_time",0)>time.time():
                        work.pop("create_time")
                saved=out.setdefault(work["item_id"],work)
                for key,value in work.items():
                    saved.setdefault(key,value)
        # Merge repeated manager responses by stable ID. An explicit release
        # wins over a stale appointment. A cancellation vetoes pending status.
        excluded=(scheduled|cancelled)-published
        self.publications={item:"cancelled" if item in cancelled else "scheduled" for item in excluded}
        for item in published:
            self.publications[item]="published"
            out[item]["status"]="published"
        for item,work in out.items():
            if item not in excluded and 0<work.get("create_time",0)<=time.time():
                self.publications[item]="published"
        self.scheduled+=len(scheduled-cancelled-published)
        self.cancelled+=len(cancelled-published)
        for item in excluded:
            out.pop(item,None)
            direct.discard(item)
        if sparse:
            sparse=[entry for entry in sparse if entry[0].isdisjoint(excluded)]
            self.sparse_ids=set().union(*(ids for ids,_,_ in sparse))
            omitted=[entry for entry in sparse if entry[0].isdisjoint(out)]
            self.incomplete=len(omitted)
            self.missing_id=sum(not ids for ids,_,_ in omitted)
            self.id_only=sum(bare for _,bare,_ in omitted)
            for ids,_,signal in omitted:
                if not ids:
                    self.missing_schedule_signals[signal]=self.missing_schedule_signals.get(signal,0)+1
            if self.incomplete and (not self.session_bound or (len(self.existing) if page_only else len(direct))<2):
                self.row_mismatch=True
                self.row_error=self.row_error or "ks_manager_rows"
        return list(out.values())


async def _confirm_profile(mgr,identity,feed):
    """Use the pinned creator's own profile once if its manager omitted the ID."""
    # The upstream normalizer discards numeric IDs. Observe only its
    # selected official self response, before normalization, in this call.
    evidence=ProfileFeed()
    def check_number(before,after):
        # The pinned reader calls this only on an authenticated creator profile.
        # A stable live ID may independently confirm a saved numeric binding.
        if any(value.isdecimal() for value in feed.expected):
            evidence.self_seen=True
        evidence.confirm_web_number(before,after)
    def check_profile(url,body):
        if _kind(url)=="profile":
            feed.consume("profile",body)
            # Do not pair a normalized nickname, a DOM guess or a public
            # identifier found only in an unrelated sibling response.
            if not feed.error and body.get("result") in (1,"1"):
                data=body.get("data")
                evidence.self_seen |= any(isinstance(node,dict) and self_web_id(node) in feed.expected
                                          for node in (body,data))
    try:
        from app.browser.ks_fetcher import fetch_ks_creator_profile
        raw,error=await fetch_ks_creator_profile(mgr,identity,block_media=True,profile_check=check_profile,
            number_check=check_number)
    except Exception:
        feed.error="ks_manager_route"
        return
    if error:
        if error.startswith("logged_out"):
            feed.error="ks_manager_login"
        elif error.startswith("rate_limit"):
            feed.error="rate_limit"
        elif error.startswith(("verification_required","risk_")):
            feed.error="ks_feed_forbidden"
        elif feed.verified:
            feed.error="ks_manager_unidentified"
        return
    if isinstance(raw,dict):
        feed.consume("profile",raw)
        if not feed.error and (evidence.profile_conflict or feed.conflicts(evidence.account_numbers|feed.pending)):
            feed.error="ks_manager_owner_session"
        elif not feed.error and feed.match(evidence.account_numbers):
            feed.pending.difference_update(evidence.account_numbers)
            feed.verified=True
        elif not feed.error and evidence.self_seen and self_web_id(raw) in feed.expected:
            feed.expected.update(evidence.account_numbers)
            feed.pending.difference_update(evidence.account_numbers)


async def read_creator_works(mgr,identity,uid,*,comment_item=None):
    """The manager is the first page, even if there is no public profile ID."""
    page=None
    saved=_creator_number(identity)
    feed=ManagerFeed(uid,saved)
    if feed.conflicts(set()):
        return [],"ks_manager_owner_saved"
    queue=asyncio.Queue(maxsize=64)
    page_number=1
    list_requests={}
    late_batches=[]

    def request_started(request):
        if (request.resource_type in ("xhr","fetch") and request.method in ("GET","POST")
                and _kind(request.url)=="list"):
            list_requests[request]=page_number

    def capture(resp):
        kind=_kind(resp.url)
        request=resp.request
        if not kind or request.resource_type not in ("xhr","fetch") or request.method not in ("GET","POST"):
            return
        origin=page_number
        if kind=="list":
            # Retain provenance across clicks. A late list still carries
            # ownership evidence but cannot acknowledge the next page.
            origin=list_requests.pop(request,None)
            if origin is None and resp.status not in (401,403,429):
                return
        if resp.status in (401,403,429):
            feed.error={401:"ks_manager_login",403:"ks_feed_forbidden",429:"rate_limit"}[resp.status]
        elif feed.error:
            return
        elif kind=="list" and resp.status>=400:
            feed.error="ks_feed_server" if resp.status>=500 else "ks_feed_rejected"
        elif resp.status!=200:
            if kind=="list":
                feed.unreadable=True
            return
        if queue.full():
            feed.error=feed.error or "ks_manager_unreadable"
        else:
            queue.put_nowait((origin,kind,resp))

    async def drain(previous):
        loop=asyncio.get_running_loop()
        # An empty initial response can precede the real list by seconds.
        # Allow a slow first render but retain the short successful-page path.
        end=loop.time()+(12 if previous==0 else 6)
        while not feed.error and loop.time()<end:
            try:
                wait=12
                if len(feed.batches)>previous:
                    wait=.35 if feed.verified or feed.works(previous) or (saved and initial==saved) else 1.5
                received_page,kind,resp=await asyncio.wait_for(queue.get(),min(wait,end-loop.time()))
            except asyncio.TimeoutError:
                break
            if feed.error:
                return
            late=kind=="list" and received_page!=page_number
            try:
                payload=await asyncio.wait_for(resp.json(),3)
            except Exception:
                # Transport and JSON decoding failures make this body unreadable.
                if kind=="list":
                    feed.unreadable=True
                continue
            if kind=="list" and not isinstance(payload,dict):
                feed.unknown_shape=True
                continue
            if late:
                flags=feed.empty_list,feed.unknown_shape,feed.unreadable
                count=len(feed.batches)
                feed.consume(kind,payload)
                late_batches.extend(feed.batches[count:])
                del feed.batches[count:]
                feed.empty_list,feed.unknown_shape,feed.unreadable=flags
            else:
                feed.consume(kind,payload)

    async def check():
        if feed.error:
            return feed.error
        if page.url.split("?",1)[0].split("#",1)[0].rstrip("/")!=MANAGER:
            return "ks_manager_login" if "login" in page.url or "passport" in page.url else "ks_manager_route"
        if await page.get_by_text(re.compile(r"^(扫码登录|立即登录|登录快手|请先登录|登录)$")).first.is_visible():
            return "ks_manager_login"
        if await page.get_by_text(re.compile(r"^(安全验证|请完成验证|操作频繁|滑动验证)")).first.is_visible():
            return "ks_feed_forbidden"
        return ""

    try:
        known_times={}
        feed.existing=_previous_works(identity,known_times)
        page=await mgr.new_page(identity,True)
        initial=await _live_number(page) if saved or ID_RE.fullmatch(uid or "") else ""
        page.on("request",request_started)
        page.on("response",capture)
        nav=await page.goto(MANAGER,wait_until="domcontentloaded",timeout=20000)
        if nav and nav.status>=400:
            return [],{401:"ks_manager_login",403:"ks_feed_forbidden",429:"rate_limit"}.get(nav.status,"ks_manager_route")
        if error:=await check():
            return [],error
        await drain(0)
        if error:=await check():
            return [],error
        # Bind anonymous rows only on a successful manager list in the
        # same signed-in CP session, never from a saved cookie alone.
        binding=saved or feed.profile_number
        if binding and any(feed.batches):
            current=await _live_number(page)
            if current and current!=binding:
                return [],"ks_manager_owner_session"
            if initial==current==binding:
                feed.session_bound=True
                feed.verified=True
        checked_creator=False
        verified_page=False
        previous=0
        seen_ids=set()
        seen_sparse=set()
        releases={}
        for index in range(20):
            if error:=await check():
                return [],error
            feed.link_historical_author()
            current_works=feed.works(previous,page_only=True)
            # Try at most one fresh self read on the creator platform, including
            # when numeric author IDs first appear on a later page.
            if (len(feed.batches)>previous and not checked_creator
                    and (feed.pending or feed.unlinked or feed.anonymous)):
                checked_creator=True
                await _confirm_profile(mgr,identity,feed)
                if not queue.empty():
                    await drain(previous)
                if error:=await check():
                    return [],error
                current_works=feed.works(previous,page_only=True)
            # A new first page may precede the two historical anchors.
            # Follow only the existing CP paginator, without accepting these
            # rows or marking a verified result until evidence is available.
            waiting=(feed.session_bound and len(feed.existing)>=2 and
                     feed.row_error=="ks_manager_conflict_user")
            if feed.row_mismatch and not waiting:
                feed.record_mismatch(page=page_number)
                return [],feed.row_error or "ks_manager_owner_row"
            if waiting:
                provisional={w["item_id"] for batch in feed.batches[previous:] for row in batch
                             if isinstance(row,dict) and (w:=_work(row,feed.existing))}
                if not provisional-seen_ids:
                    return [],"ks_manager_page_repeat"
                seen_ids.update(provisional)
            elif not current_works and (feed.scheduled or feed.cancelled) and not feed.incomplete and not feed.unlinked:
                # A scheduled-only page can precede published works.
                pass
            elif not current_works and feed.sparse_ids and feed.session_bound and not feed.unlinked:
                # Allow a sparse page to be resolved by another page, once per ID.
                if not feed.sparse_ids-seen_sparse:
                    return [],"ks_manager_page_repeat"
            elif not current_works:
                if feed.unlinked and not feed.pending:
                    return [],"ks_manager_row_unlinked"
                if feed.pending:
                    return [],"ks_manager_unlinked"
                if len(feed.batches)>previous:
                    return [],"ks_manager_rows" if feed.verified else "ks_manager_unidentified"
                reason=feed.missing_list_reason()
                if not index or reason!="ks_manager_empty":
                    return [],reason
                # A valid empty page can have a following page. Check its paginator too.
            else:
                page_ids={work["item_id"] for work in current_works}
                if page_ids<=seen_ids:
                    return [],"ks_manager_page_repeat"
                seen_ids.update(page_ids)
                if not verified_page:
                    mark_first_verified_page()
                    verified_page=True
            # Capture before pagination, then validate once more after all
            # ownership, late-response and appointment checks have passed.
            if feed.session_bound and not waiting and current_works:
                targets=_release_targets(current_works,feed._work_links() or {},known_times)
                if targets:
                    try:
                        titles={t["key"]:t["title"] for t in targets}
                        for attempt in range(2):
                            found=await asyncio.wait_for(page.evaluate(_RELEASE_ROWS,targets),1.5)
                            if found or attempt:
                                break
                            await page.wait_for_timeout(450)
                        for key,stamp in found:
                            if key in titles and isinstance(stamp,str):
                                releases.setdefault((key,titles[key]),set()).add(stamp)
                    except Exception:
                        # A delayed or unavailable DOM must not discard API rows.
                        logging.getLogger(__name__).debug("KS creator publication panel unavailable")
            # For one comment read keep the verified target row in the
            # current DOM. The full works job still traverses the catalog.
            if (comment_item is not None and feed.session_bound and not waiting
                    and any(w["item_id"]==comment_item for w in current_works)):
                break
            seen_sparse.update(feed.sparse_ids)
            buttons=page.locator('button[aria-label="下一页"],button[title="下一页"],.el-pagination button.btn-next,.ant-pagination-next button')
            count=await buttons.count()
            if count>1:
                return [],"ks_manager_route"
            if not count or not await buttons.first.is_visible() or not await buttons.first.is_enabled():
                break
            if await buttons.first.evaluate("el=>!!el.closest('[aria-disabled=true],.disabled,.is-disabled,.ant-pagination-disabled')"):
                break
            if await buttons.first.evaluate("el=>!!el.closest('a,form')"):
                return [],"ks_manager_route"
            if index==19:
                return [],"ks_manager_page_limit"
            previous=len(feed.batches)
            page_number+=1
            feed.start_page()
            await buttons.first.click(timeout=2500)
            await drain(previous)
        if error:=await check():
            return [],error
        if feed.row_mismatch:
            feed.record_mismatch("last_page",page_number)
            return [],feed.row_error or "ks_manager_owner_row"
        if feed.session_bound and await _live_number(page)!=binding:
            return [],"ks_manager_owner_session"
        if error:=await check():
            return [],error
        # The last live check yields to response callbacks. Never commit
        # against stale profile evidence or an unfinished final list.
        if not queue.empty():
            await drain(previous)
            if error:=await check():
                return [],error
        if list_requests or not queue.empty():
            return [],"ks_manager_unreadable"
        feed.batches.extend(late_batches)
        works=feed.works()
        if feed.row_mismatch:
            feed.record_mismatch("final",page_number)
            return [],feed.row_error or "ks_manager_owner_row"
        if feed.pending or feed.unlinked or feed.anonymous:
            return [],("ks_manager_unlinked" if feed.pending else
                       "ks_manager_row_unlinked" if feed.unlinked else "ks_manager_unidentified")
        if feed.session_bound and works:
            missing,applied=_apply_releases(works,releases,feed.publications,known_times)
            if missing:
                logging.getLogger(__name__).info("KS creator publication missing=%d matched=%d applied=%d",
                                                 missing,len(releases),applied)
        if comment_item is not None:
            # Keep the verified CP page open. Never hand a comment read off
            # to the public short-video reader or mark a work sync complete.
            target=next((w for w in works if w["item_id"]==comment_item),None)
            links=feed._work_links()
            if (not feed.session_bound or not binding or not target or links is None
                    or comment_item not in feed.existing or target.get("create_time",0)>time.time()):
                return [],"ks_comments_scope"
            aliases={comment_item}
            for number,public in links.items():
                if comment_item in (number,public):
                    aliases.update((number,public))
            if aliases & feed.existing!={comment_item}:
                return [],"ks_comments_scope"
            from .ks_creator_comments import read_manager_comments
            page.remove_listener("request",request_started)
            page.remove_listener("response",capture)
            cover,title=target.get("cover_url",""),target.get("desc","")
            if not cover or not title or sum((w.get("cover_url"),w.get("desc"))==(cover,title) for w in works)!=1:
                cover=title=""
            caption=_picker_caption(target,works,known_times)
            reserved=(feed.existing|set(links)|set(links.values())|{w["item_id"] for w in works})-aliases
            counts=[target.get(k) for k in ("play_count","like_count","comment_count")]
            counters=[str(n) for n in counts] if all(type(n) is int for n in counts) and counts[0]>0 else []
            return await read_manager_comments(page,binding,aliases,target.get("comment_count"),
                                               reserved=reserved,counters=counters,account_id=identity.account_id,
                                               cover=cover,title=title,caption=caption,
                                               published=target.get("create_time") or known_times.get(comment_item,0),
                                               minute=(comment_item,caption) in releases or
                                               (comment_item in known_times and known_times[comment_item]%60==0))
        tracked=mark_creator_exclusions(feed.scheduled,feed.missing_id,feed.publications)
        if (feed.scheduled or feed.cancelled) and not works:
            # Never signal an empty account to an untracked health probe.
            return [],"empty_confirmed" if tracked and not feed.incomplete else "ks_manager_rows"
        if feed.scheduled:
            logging.getLogger(__name__).info("KS creator scheduled: pending=%d published=%d",feed.scheduled,len(works))
        if feed.incomplete:
            if not mark_incomplete_rows(feed.incomplete):
                # Health probes and other readers without a coverage channel
                # must never treat a partial list as a complete snapshot.
                return [],"ks_manager_rows"
            logging.getLogger(__name__).warning(
                "KS creator partial: pages=%d verified=%d omitted_rows=%d missing_id=%d missing_fields=%d "
                "id_only=%d other_fields=%d parsed_outside_history=%d missing_id_markers=%s",
                page_number,len(works),feed.incomplete,feed.missing_id,feed.incomplete-feed.missing_id,
                feed.id_only,feed.incomplete-feed.missing_id-feed.id_only,
                sum(w["item_id"] not in feed.existing for w in works),feed.missing_schedule_signals)
        return works,""
    except Exception:
        return [],feed.error or "ks_manager_route"
    finally:
        if page is not None:
            try:
                page.remove_listener("request",request_started)
                page.remove_listener("response",capture)
            except Exception:
                pass
            try:
                await page.close()
            except Exception:
                pass
