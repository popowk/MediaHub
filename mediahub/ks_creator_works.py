"""Read the logged-in creator's own video manager directly on the creator platform.

Use only native responses from the account's temporary tab. Do not replay a
rejected request, infer identity from a nickname, or copy authentication data.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from urllib.parse import urlsplit

from .ks_work_feed import ID_RE, ProfileFeed, self_web_id

MANAGER = "https://cp.kuaishou.com/article/manage/video"
_OWNER_KEYS = ("eid","encryptedUserId","encrypted_user_id","authorId","author_id","userId","userIdStr","user_id","ownerId","principalId")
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


def _ids(row):
    out=set()
    for key in _OWNER_KEYS:
        value=str(row.get(key,""))
        if ID_RE.fullmatch(value) or _OWNER_NO.fullmatch(value):
            out.add(value)
    return out


def _owner_groups(envelope):
    # Bind aliases only when the same owner object exposes both. Do not
    # combine identifiers from siblings, arbitrary nested rows or counters.
    for node in envelope:
        yield _ids(node)
        for key in ("profile","userInfo","user","creatorInfo","owner","userProfile","accountInfo"):
            child=node.get(key)
            if isinstance(child,dict):
                yield _ids(child)
                if isinstance(child.get("profile"),dict):
                    yield _ids(child["profile"])


def _work(row,existing=()):
    photo=next((row[k] for k in ("photo","photoInfo","videoInfo","workInfo") if isinstance(row.get(k),dict)),row)
    # Video metadata and the public ID can sit on different levels. A
    # numeric internal ID must not duplicate an existing public work.
    nodes=(row,) if photo is row else (photo,row)
    identifiers=[str(n[k]) for k in ("encryptedPhotoId","photoEid","photoIdStr","photoId","photo_id","id")
                 for n in nodes if (k!="id" or n is photo) and type(n.get(k)) in (str,int)
                 and re.fullmatch("[a-zA-Z0-9_-]{1,96}",str(n[k])) and str(n[k])!="0"]
    known=set(identifiers).intersection(existing)
    if not identifiers or len(known)>1:
        return None
    ident=next(iter(known)) if known else next((i for i in identifiers if not i.isdecimal()),identifiers[0])
    if not any(k in n for n in nodes for k in ("caption","title","photoCaption","createTime","timestamp",
                                              "publishTime","photoCreateTime","coverUrl","photoCoverUrl","viewCount","playCount","photoViewCount")):
        return None
    work={"item_id":ident}
    for field,aliases in (("desc",("caption","photoCaption","title")),("cover_url",("coverUrl","photoCoverUrl","cover_url"))):
        val=next((n[k] for n in nodes for k in aliases if isinstance(n.get(k),str) and n[k].strip()),"")
        if field=="desc" and val:
            work[field]=val.strip()[:2000]
        elif field=="cover_url" and val.startswith("https://") and len(val)<=2048:
            work[field]=val
    scopes=[photo,row]+[n[k] for n in (photo,row) for k in ("stats","photoStats","statistics","photoData","dataInfo")
                        if isinstance(n.get(k),dict)]
    for field,aliases in (("create_time",("publishTime","timestamp","createTime","photoCreateTime","create_time")),
                          ("play_count",("viewCount","playCount","videoPlayCount","photoViewCount","photoPlayCount","playCnt")),
                          ("like_count",("realLikeCount","likeCount","photoLikeCount","likeCnt")),
                          ("comment_count",("commentCount","photoCommentCount","commentCnt")),
                          ("share_count",("shareCount","photoShareCount","shareCnt")),
                          ("collect_count",("collectCount","favoriteCount"))):
        count=next((int(n[k]) for n in scopes for k in aliases if _NUM.fullmatch(str(n.get(k,"")))),None)
        if count is not None:
            if field=="create_time":
                if count>10**12:
                    count//=1000
                if not 0<count<10**10:
                    continue
            work[field]=count
    return work if len(work)>1 else None


def _previous_works(identity):
    """Anonymous manager rows can only update IDs already owned by this account."""
    account=getattr(identity,"account_id",None)
    if type(account) is not int or account<=0:
        return set()
    from app.db import get_session
    from app.models import AccountWork
    from sqlmodel import select
    with get_session() as session:
        return set(session.exec(select(AccountWork.item_id).where(
            AccountWork.account_id==account,AccountWork.platform=="kuaishou")).all())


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
        self.row_mismatch=False
        self.unlinked=False
        self.anonymous=False
        self.error=""
        self.batches=[]

    def consume(self,kind,body):
        if not isinstance(body,dict) or self.error:
            return
        data=body.get("data",body)
        envelope=[body]+([data] if isinstance(data,dict) and data is not body else [])
        if any(n.get("success") is False or n.get("result") not in (None,1,"1") or
               n.get("code") not in (None,0,"0",200,"200") or n.get("errors") for n in envelope):
            failure=ProfileFeed()
            failure.reject_business("rest",envelope)
            self.error=("ks_manager_login" if failure.stop_reason=="logged_out" else
                        failure.stop_reason or "ks_manager_rejected")
            return
        # A numeric-only response can precede the profile pairing. Preserve
        # it until the rest of this account's responses have been processed.
        for owners in sorted(_owner_groups(envelope),key=len,reverse=True):
            if not owners:
                continue
            if self.conflicts(owners|self.pending):
                self.error="ks_manager_owner"
                return
            if self.match(owners):
                self.expected.update(owners)
                self.pending.difference_update(owners)
                self.verified=True
            else:
                self.pending.update(owners)
        if kind!="list":
            return
        batch=data if isinstance(data,list) else next((n[k] for n in reversed(envelope)
                      for k in _LISTS if isinstance(n.get(k),list) and n[k]),[])
        if len(batch)>200:
            self.error="ks_manager_shape"
            return
        self.batches.append(batch)

    def conflicts(self,ids):
        return any(len({x for x in self.expected|ids if x.isdecimal()==numeric})>1 for numeric in (True,False))

    def match(self,ids):
        return bool(self.expected & ids) and not self.conflicts(ids)

    def works(self):
        if self.error or self.pending:
            return []
        self.row_mismatch=self.unlinked=self.anonymous=False
        out={}
        for batch in self.batches:
            for row in batch:
                if not isinstance(row,dict):
                    continue
                owners=_ids(row)
                for key in ("author","photo","photoInfo","videoInfo","workInfo"):
                    obj=row.get(key)
                    if isinstance(obj,dict):
                        owners.update(_ids(obj))
                        if key=="author":
                            owners.update(_ids({"userId":obj.get("id")}))
                if owners and not self.match(owners):
                    if self.conflicts(owners):
                        self.row_mismatch=True
                    else:
                        self.unlinked=True
                    continue
                work=_work(row,self.existing)
                if not work:
                    continue
                if not owners and not self.verified and work["item_id"] not in self.existing:
                    self.anonymous=True
                    continue
                out.setdefault(work["item_id"],work)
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
        if evidence.profile_conflict or feed.conflicts(evidence.account_numbers|feed.pending):
            feed.error="ks_manager_owner"
        elif not feed.error and feed.match(evidence.account_numbers):
            feed.pending.difference_update(evidence.account_numbers)
            feed.verified=True
        elif not feed.error and evidence.self_seen and self_web_id(raw) in feed.expected:
            feed.expected.update(evidence.account_numbers)
            feed.pending.difference_update(evidence.account_numbers)


async def read_creator_works(mgr,identity,uid):
    """The manager is the first page, even if there is no public profile ID."""
    page=None
    feed=ManagerFeed(uid,_creator_number(identity))
    if feed.conflicts(set()):
        return [],"ks_manager_owner"
    queue=asyncio.Queue(maxsize=64)

    def capture(resp):
        kind=_kind(resp.url)
        if kind and resp.request.resource_type in ("xhr","fetch") and resp.request.method in ("GET","POST"):
            if resp.status in (401,403,429):
                feed.error={401:"ks_manager_login",403:"ks_feed_forbidden",429:"rate_limit"}[resp.status]
            elif resp.status==200 and not queue.full():
                queue.put_nowait((kind,resp))

    async def drain(previous):
        loop=asyncio.get_running_loop()
        end=loop.time()+6
        while not feed.error and loop.time()<end:
            try:
                wait=6
                if len(feed.batches)>previous:
                    wait=.35 if feed.verified or feed.works() else 1.5
                kind,resp=await asyncio.wait_for(queue.get(),min(wait,end-loop.time()))
            except asyncio.TimeoutError:
                break
            try:
                payload=await asyncio.wait_for(resp.json(),3)
            except (ValueError,asyncio.TimeoutError):
                continue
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
        feed.existing=_previous_works(identity)
        page=await mgr.new_page(identity,True)
        page.on("response",capture)
        nav=await page.goto(MANAGER,wait_until="domcontentloaded",timeout=20000)
        if nav and nav.status>=400:
            return [],{401:"ks_manager_login",403:"ks_feed_forbidden",429:"rate_limit"}.get(nav.status,"ks_manager_route")
        if error:=await check():
            return [],error
        await drain(0)
        if error:=await check():
            return [],error
        checked_creator=False
        before=0
        for index in range(20):
            if error:=await check():
                return [],error
            works=feed.works()
            # Try at most one fresh self read on the creator platform, including
            # when numeric author IDs first appear on a later page.
            if (any(feed.batches) and not checked_creator and not feed.row_mismatch
                    and (feed.pending or feed.unlinked or feed.anonymous)):
                checked_creator=True
                await _confirm_profile(mgr,identity,feed)
                if not queue.empty():
                    await drain(0)
                if error:=await check():
                    return [],error
                works=feed.works()
            if not works:
                if feed.row_mismatch:
                    return [],"ks_manager_owner"
                if feed.unlinked and not feed.pending:
                    return [],"ks_manager_row_unlinked"
                if feed.pending:
                    return [],"ks_manager_unlinked"
                if any(feed.batches):
                    return [],"ks_manager_rows" if feed.verified else "ks_manager_unidentified"
                return [],"ks_manager_shape"
            if len(works)<=before or index==19:
                break
            before=len(works)
            buttons=page.locator('button[aria-label="下一页"],button[title="下一页"],.el-pagination button.btn-next,.ant-pagination-next button')
            if await buttons.count()!=1 or not await buttons.first.is_visible() or not await buttons.first.is_enabled():
                break
            if await buttons.first.evaluate("el=>!!el.closest('a,form,[aria-disabled=true],.disabled,.is-disabled,.ant-pagination-disabled')"):
                break
            previous=len(feed.batches)
            await buttons.first.click(timeout=2500)
            await drain(previous)
        if error:=await check():
            return [],error
        return feed.works(),""
    except Exception:
        return [],feed.error or "ks_manager_route"
    finally:
        if page is not None:
            try:
                page.remove_listener("response",capture)
            except Exception:
                pass
            try:
                await page.close()
            except Exception:
                pass
