"""Publication evidence from the Channels assistant's own post list."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit, parse_qs

from .metrics import publication_state

_BJ=timezone(timedelta(hours=8))
_METRICS=("play_count","comment_count","like_count","share_count","collect_count")
_TIMED=("scheduledTime","scheduleTime","scheduledPublishTime","schedulePublishTime","timingPublishTime",
        "timingTime","timedPublishTime","publishLaterTime","prePublishTime","publishPlanTime",
        "scheduledPostTime","schedulePostTime","timingPostTime","postLaterTime","planPublishTime",
        "reserveTime","appointmentTime","postScheduleTime","delayPublishTime","scheduledAt",
        "scheduleAt","publishScheduleTime","publishTimingTime","timingPublishTimestamp","scheduledPublishAt")
_ACTUAL=("actualPublishTime","realPublishTime","publishedAt","publishedTime","publishTime","publishAt","postTime")
_FLAGS=("isScheduled","isSchedule","isTiming","isTimed","isTimingPublish","isScheduledPublish",
        "isPublishLater","isPostLater","isPrePublish","isDelayPublish","isScheduledPost")
_STATES=("statusText","auditStatus","publishStatus","postStatus","publishStatusText","postStatusText",
         "statusDesc","postStatusDesc","publishStatusDesc","scheduleStatus","publishState","postState","status")
_LIVE={"已发布","已发表","发布成功","published","posted","publish_success"}


def _seconds(value):
    if type(value) is int or isinstance(value,str) and re.fullmatch(r"[0-9]{10,13}",value):
        value=int(value)
        if value>=10**12:
            value//=1000
        return value if 10**9<=value<10**10 else 0
    if isinstance(value,str) and len(value)<=40:
        try:
            dt=datetime.fromisoformat(value.strip().replace("Z","+00:00"))
            if dt.tzinfo is None:
                dt=dt.replace(tzinfo=_BJ)
            return _seconds(int(dt.timestamp()))
        except (ValueError,OSError,OverflowError):
            pass
    return 0


def _live_analytics(item,work,now):
    # Fresh post_list entries can have a complete live analytics block but
    # zero reads. Neither status=1 nor the uploader's creation time suffices.
    created=_seconds(item.get("createTime"))
    return (str(item.get("status"))=="1" and str(work.get("item_id","")).startswith("export/")
            and 0<created<=now and created==work.get("create_time")
            and all(type(item.get(k)) in (int,float) and 0<=item[k]<float("inf")
                    for k in ("yesterdayReadCount","avgPlayTimeSec","fastFlipRate","fullPlayRate")))


def normalize(item,work,*,now=None):
    """Only read publication metadata, never titles, hashtags or media descriptions."""
    if not work:
        return work
    now=int(time.time()) if now is None else now
    fields={}
    for obj in (item,*(item.get(k) for k in ("postInfo","publishInfo","scheduleInfo","timingInfo",
                                               "objectDesc","desc","post_info","publish_info"))):
        if isinstance(obj,dict):
            for key,v in obj.items():
                if isinstance(key,str) and isinstance(v,(int,str)) and v not in ("",0,"0"):
                    fields.setdefault(key.replace("_","").lower(),v)
    def get(k):
        return fields.get(k.lower())
    def stamp(keys):
        return next((ts for key in keys if (ts:=_seconds(get(key)))),0)
    labels={str(get(k)).strip().lower() for k in _STATES if get(k)}
    states={publication_state(1,label,now=now) for label in labels}
    actual=stamp(_ACTUAL)
    # Channels post_list supplies a top-level effectiveTime for queued posts.
    # createTime is then the upload time. Both queued and live rows use status=1.
    effective=_seconds(item.get("effectiveTime")) or _seconds(item.get("effective_time"))
    plan=effective or stamp(_TIMED)
    live=bool(labels & _LIVE) or str(get("isPublished")).lower() in ("true","1")
    waiting=("scheduled" in states or any(str(get(k)).lower() in ("true","1") for k in _FLAGS)
             or any(re.match(r"^(预约待发布|定时发布|预约发布|待定时发布|定时发表|待发表|预约发表|定时中|待发布|定时待发表|已定时发布|已定时发表)(?:$|[ ：:（(于])",x)
                    for x in labels))
    if "cancelled" in states:
        return dict(work,status="cancelled",create_time=0)
    if "unpublished" in states:
        return dict(work,status="unpublished_review",create_time=0)
    if effective>now and not live:
        return dict(work,status="scheduled",create_time=effective)
    if effective and not actual and not waiting and (work.get("create_time") or 0)<effective:
        # The appointment elapsed, but this is still the upload record.
        # Wait for the actual post or its platform publication timestamp.
        return dict(work,status="publication_unknown",create_time=0)
    if waiting and live:
        return dict(work,status="publication_unknown",create_time=0)
    if waiting or actual>now or (not live and plan>now):
        return dict(work,status="scheduled",create_time=plan or (actual if actual>now else 0))
    if (live or actual or any(work.get(k,0)>0 for k in _METRICS)
            or (not plan and not any(get(k) for k in (*_TIMED,"effectiveTime"))
                and _live_analytics(item,work,now))):
        return dict(work,status="published",create_time=actual or work["create_time"])
    if plan or str(work.get("item_id","")).startswith("export/"):
        # Creation alone does not establish a release. Clear it in the
        # published-time column; a later post list can supply the real time.
        return dict(work,status="publication_unknown",create_time=0)
    return work


def _cover(url):
    try:
        parts=urlsplit(url or "")
        if parts.hostname!="finder.video.qq.com":
            return ""
        keys=parse_qs(parts.query,max_num_fields=60).get("encfilekey",[])
        return keys[0] if len(keys)==1 and len(keys[0])>=16 else ""
    except ValueError:
        return ""


def overrides(db,*,follow_up=None):
    """Recover legacy placeholders without mutating or removing original records."""
    cols={x[1] for x in db.execute("PRAGMA table_info(accountwork)")}
    if not {"platform","account_id","item_id","status","desc","cover_url","create_time",
            "fetched_at",*_METRICS}<=cols:
        return {}
    groups=defaultdict(list)
    result={}
    for owner,item,status,title,url,created,seen,*counts in db.execute("""
        SELECT account_id,item_id,status,desc,cover_url,create_time,fetched_at,
               play_count,comment_count,like_count,share_count,collect_count
        FROM accountwork WHERE platform='shipinhao' AND item_id LIKE 'export/%'"""):
        key=(str(owner),item)
        code=str(status or "").strip().lower()
        observed=any(isinstance(n,int) and n>0 for n in counts)
        state=publication_state(created,code,seen)
        if not code and not observed and state=="published":
            result[key]="unconfirmed"
        cover=_cover(url)
        if cover and title and title.strip() and seen:
            groups[(str(owner),title,cover)].append((key,code,created,seen,observed,state))
    for pair in groups.values():
        if len(pair)!=2:
            continue
        old,new=sorted(pair,key=lambda r:r[3])
        if old[0]==new[0] or old[3]>=new[3] or old[4]:
            continue
        if (follow_up is not None and old[5]=="scheduled" and type(old[2]) is int
                and new[1]=="publication_unknown" and not new[4]):
            # A changed export ID alone is not publication proof. Give this
            # exact reservation one opportunity to acquire the live fields.
            follow_up.add((old[0][0],old[2]))
        if ((new[4] or new[1] in _LIVE) and new[5]=="published"
                and (old[0] in result or old[5] in ("scheduled","unconfirmed"))
                and (not old[2] or old[2]<=new[2])):
            result[old[0]]="superseded"
    return result


def legacy(source,accounts):
    if not any(key[0]=="shipinhao" for key in accounts) or not Path(source).is_file():
        return {}
    with closing(sqlite3.connect(Path(source).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return overrides(db)


# Only status labels from the same rendered cover row may supplement a missing
# schedule field. Do not click, fetch a detail, or read unrelated page text.
_VISIBLE=r"""()=> {
 const out=[];
 for(const img of [...document.images].slice(0,160)){
  if(!img.getClientRects().length)continue;
  let url;try{url=new URL(img.currentSrc||img.src)}catch{continue}
  if(url.hostname!=="finder.video.qq.com")continue;
  const key=url.searchParams.get("encfilekey");
  if(!key)continue;
  let box=img.parentElement;
  for(let depth=0;box&&depth<8;depth++,box=box.parentElement){
   if(box.querySelectorAll('img[src*="encfilekey"]').length>1)break;
   const labels=Array.from(box.querySelectorAll(
    '[class*="status"],[class*="state"],[class*="time"],[class*="schedule"],[class*="badge"],[class*="tag"]'
   )).filter(n=>n.getClientRects().length&&!n.closest('button,a,[role=button]'))
     .map(n=>(n.innerText||'').trim()).filter(t=>t.length<=65&&/^(?:定时发布|预约发布|预约待发布|定时发表|待定时发布|定时中|待发表|预约发表|待发布|定时待发表|将于.*(?:发布|发表)|已定时发布|已定时发表|已定时|已预约)(?:$|[ ：:（(于\d])/.test(t));
   if(labels.length){out.push([key,labels[0]]);break}
  }
 }
 return out;
}"""


async def read_labels(page,items):
    import asyncio
    if urlsplit(page.url).hostname!="channels.weixin.qq.com":
        return
    index=defaultdict(list)
    for item in items:
        desc=item.get("objectDesc") or item.get("desc") or {}
        media=(desc.get("media") if isinstance(desc,dict) else None) or item.get("media")
        first=media[0] if isinstance(media,list) and media and isinstance(media[0],dict) else {}
        key=_cover(first.get("coverUrl") or first.get("thumbUrl") or item.get("coverUrl"))
        if key:
            index[key].append(item)
    if not index:
        return
    async def read(frame):
        if urlsplit(frame.url).hostname=="channels.weixin.qq.com":
            return await frame.evaluate(_VISIBLE)
    try:
        results=await asyncio.wait_for(asyncio.gather(*(read(f) for f in page.frames[:6]),return_exceptions=True),1.2)
    except asyncio.TimeoutError:
        return
    for result in results:
        if not isinstance(result,list):
            continue
        for key,label in result:
            if len(index.get(key,()))!=1:
                continue
            item=index[key][0]
            desc=item.get("objectDesc") or item.get("desc") or {}
            if isinstance(desc,dict) and label in (desc.get("description"),desc.get("shortTitle")):
                continue
            item["isScheduled"]=True
            match=re.search(r"(20\d\d)[年/.-](\d{1,2})[月/.-](\d{1,2})日?\s+(\d{1,2}):(\d{2})",label)
            if match:
                try:
                    item.setdefault("scheduledTime",int(datetime(*map(int,match.groups()),tzinfo=_BJ).timestamp()))
                except ValueError:
                    pass
