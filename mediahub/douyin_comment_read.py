"""Validate each native own-work page before a later request can reset its error."""

from collections import Counter, OrderedDict, deque
import logging
import time
from random import randrange


# Short-lived scheduling hints only. They contain no comment bodies and
# never certify coverage. Platform and account cooldowns still take priority.
_EMPTY_THREADS=OrderedDict()


class _PageRejected(Exception):
    pass


def _deleted(row):
    return any(type(row.get(k)) in (bool,int) and row[k]==1 for k in ("is_deleted","isDeleted","deleted"))


def _native_id(value):
    return (type(value) in (str,int) and 0<len(str(value))<=80 and str(value).isascii()
            and str(value).isdecimal() and bool(str(value).strip("0")))


def _verified_deletion(row,work_id,parent):
    # A tombstone needs its own work and comment IDs. Never infer a
    # deletion from a missing row, a status code or the comment text.
    cid=str(row["cid"])
    work_keys=("aweme_id","item_id","aweme_id_str","item_id_str","awemeId","itemId")
    if (not _native_id(work_id) or not _native_id(cid) or
            not any(k in row for k in work_keys) or
            any(str(row[k])!=str(work_id) for k in work_keys if k in row) or
            any(str(row[k])!=cid for k in ("cid_str","comment_id","comment_id_str","commentId") if k in row) or
            any(type(row[k]) not in (bool,int) or row[k]!=1 for k in ("is_deleted","isDeleted","deleted") if k in row)):
        return False
    links=[str(row[k]) for k in ("reply_id","root_comment_id","parent_comment_id") if k in row]
    if parent is None:
        return all(v in ("0","",cid) for v in links) and str(row.get("reply_id","")) in ("","0")
    return _native_id(parent) and cid!=str(parent) and bool(links) and all(v==str(parent) for v in links)


def save_deleted_comments(account_id,item_id,deleted,existing):
    """Only annotate existing local records in a revalidated own-work scope."""
    import logging
    import os
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    if not path or type(account_id) is not int or account_id<=0 or not _native_id(item_id):
        return
    keys={(account_id,str(item_id),row.comment_id) for row in existing
          if row.platform=="douyin" and row.watch_id==0 and str(row.aweme_id)==str(item_id)
          and _native_id(row.comment_id) and deleted.get(row.comment_id)==(row.reply_to or "")}
    if not keys:
        return
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=.5)) as db,db:
            db.executemany("INSERT OR REPLACE INTO comment_deleted VALUES('douyin',?,?,?,'platform')",keys)
    except (OSError,sqlite3.Error):
        logging.getLogger(__name__).warning("Could not save Douyin deletion markers count=%d",len(keys))


def _rows(page, work_id, parent=None):
    if not isinstance(page,dict) or type(page.get("status_code")) not in (str,int):
        raise _PageRejected("invalid_response")
    if page["status_code"] not in (0,"0"):
        if str(page["status_code"]) in ("8","300011","300012","300013","300015","300031","-510001"):
            raise _PageRejected("risk_verification_required")
        raise _PageRejected("business_rejected")
    comments=page.get("comments")
    if "comments" in page and comments is None and page.get("total") in (0,"0") and page.get("has_more") in (0,"0"):
        comments=[]
    if not isinstance(comments,list) or (not comments and page.get("has_more") not in (0,"0")):
        raise _PageRejected("invalid_response")
    for record in (page,*comments):
        if not isinstance(record,dict):
            raise _PageRejected("invalid_response")
        if any(str(record[key])!=str(work_id) for key in ("aweme_id","item_id") if key in record):
            raise _PageRejected("scope_mismatch")
    accepted=[]
    for row in comments:
        if type(row.get("cid")) not in (int,str) or not str(row["cid"] or "").strip():
            raise _PageRejected("invalid_response")
        if _deleted(row):
            if not _verified_deletion(row,work_id,parent):
                raise _PageRejected("scope_mismatch")
            if parent is not None:
                row=dict(row,reply_id=str(parent))
        # Some detail rows and root previews identify their thread only
        # through root_comment_id. An explicit reply_id, including zero,
        # cannot be overridden. Require independent work and body evidence.
        if (parent is not None and "reply_id" not in row and
                str(row.get("root_comment_id") or "")==str(parent) and
                str(row.get("parent_comment_id",parent))==str(parent) and
                _convertible(row) and _usable_preview(row,work_id)):
            row=dict(row,reply_id=str(parent))
        if parent is not None and (str(row.get("reply_id") or "")!=str(parent) or
                (row.get("root_comment_id") not in (None,"") and str(row["root_comment_id"])!=str(parent))):
            raise _PageRejected("scope_mismatch")
        accepted.append(row)
    return accepted


def _convertible(row):
    # A malformed count, author or text in one raw row would otherwise
    # make the upstream parser or the SQLite commit reject the whole page.
    if row.get("text") is not None and not isinstance(row["text"],str):
        return False
    author=row.get("user")
    if author is not None and (not isinstance(author,dict) or
            (author.get("nickname") is not None and not isinstance(author["nickname"],str))):
        return False
    for key in ("digg_count","create_time"):
        value=row.get(key)
        if value is None or value=="":
            continue
        if type(value) not in (int,str) or not str(value).isascii() or not str(value).isdecimal() or len(str(value))>18:
            return False
    return True


def _usable_preview(row,work_id):
    # A CID-only placeholder would be stored forever but hidden by the
    # inbox. Require the native parser's display fields before deduplication.
    if (str(row.get("aweme_id",row.get("item_id")))!=str(work_id) or
            not isinstance(row.get("text"),str) or not row["text"].strip() or
            not isinstance(row.get("user"),dict) or
            not isinstance(row["user"].get("nickname"),str) or not row["user"]["nickname"].strip()):
        return False
    stamp=str(row.get("create_time"))
    likes=str(row.get("digg_count") or 0)
    return (stamp.isascii() and stamp.isdecimal() and len(stamp)<=10 and int(stamp)>0 and
            likes.isascii() and likes.isdecimal() and len(likes)<=18)


def _conflicting_rows(previous,current,*,check_text=True):
    if _deleted(previous)!=_deleted(current):
        return True
    for key in ("create_time","text") if check_text else ("create_time",):
        left,right=previous.get(key),current.get(key)
        if left and right and str(left)!=str(right):
            return True
    left=(previous.get("user") or {}).get("sec_uid")
    right=(current.get("user") or {}).get("sec_uid")
    return bool(left and right and left!=right)


def _same_preview(left,right):
    if left==right:
        return True
    # Only the mutable like count may differ between these two copies.
    return (isinstance(left,dict) and isinstance(right,dict) and
            _convertible(left) and _convertible(right) and
            dict(left,digg_count=0)==dict(right,digg_count=0))


def _identifier_only_reply(row):
    fields={key for key,value in row.items() if value}
    if row.get("create_time")=="0":
        fields.discard("create_time")
    if isinstance(row.get("text"),str) and not row["text"].strip():
        fields.discard("text")
    if isinstance(row.get("user"),dict) and not any(row["user"].values()):
        fields.discard("user")
    return fields<={"cid","aweme_id","item_id","reply_id","root_comment_id","parent_comment_id","digg_count"}


def fill_missing_comment(existing,observed):
    """Repair only an empty field of a re-observed, identical native comment."""
    if (existing.platform!="douyin" or existing.watch_id!=0 or existing.comment_id!=observed.get("comment_id") or
            (existing.reply_to or "")!=(observed.get("reply_to") or "") or
            not existing.user_sec_uid or existing.user_sec_uid!=observed.get("user_sec_uid") or
            not (observed.get("text") or "").strip() or not 0<observed.get("create_time",0)<10**10 or
            (existing.create_time and existing.create_time!=observed["create_time"]) or
            ((existing.text or "").strip() and existing.text!=observed["text"])):
        return False
    if (existing.text or "").strip() and existing.create_time:
        return False
    existing.text=observed["text"]
    existing.create_time=observed["create_time"]
    return True


class OwnWorkPages:
    """Mixin for the per-read client. Keep CreatorHub's pagination and pacing."""

    def _page(self,page,rows,cursor,parent=None):
        self._remember(rows)
        more=page.get("has_more")
        if more in (0,"0"):
            return dict(page,has_more=0)
        if more not in (1,"1"):
            raise _PageRejected("invalid_pagination")
        next_cursor=str(page.get("cursor") or "")
        if not next_cursor.isdecimal() or int(next_cursor)<=int(cursor):
            raise _PageRejected("invalid_pagination")
        count=self._pages.get(parent,0)+1
        self._pages[parent]=count
        if count>=(12 if parent else 30):
            # A local page cap stops this cursor. Other identified parents
            # remain eligible and the work as a whole stays incomplete.
            self._limit_hit=True
            return dict(page,has_more=0)
        return dict(page,has_more=1,cursor=int(next_cursor))

    async def fetch_comments_page(self,aweme_id,cursor=0,count=20):
        page=await super().fetch_comments_page(aweme_id,cursor,count)
        if self.last_error:
            raise _PageRejected(self.last_error)
        rows=_rows(page,aweme_id)
        if not rows and not cursor and page.get("total") not in (0,"0"):
            raise _PageRejected("unverified_empty")
        # The root response can already include all replies. Check each
        # preview against its work and parent before using it. Only suppress
        # a native request when the distinct IDs cover the stated total.
        adjusted=[]
        previews=[]
        root_ids={str(row["cid"]) for row in rows}
        seen=root_ids | self._confirmed.keys()
        # Index every candidate before accepting any of them. A CID
        # claimed by two roots must never be attributed by list order.
        for root in rows:
            self._claim(str(root["cid"]),"")
            for key in ("reply_comment","reply_comments","reply_comment_list"):
                items=root.get(key)
                if isinstance(items,list) and len(items)<=100:
                    for c in items:
                        if isinstance(c,dict) and c.get("cid"):
                            cid=str(c["cid"])
                            # A malformed preview can repeat a top-level CID.
                            # Never let it invalidate a verified native root.
                            if cid in root_ids or self._parents.get(cid)=="":
                                seen.add(cid)
                                continue
                            if not self._claim(cid,str(root["cid"])):
                                seen.add(cid)
        for root in rows:
            adjusted.append(root)
            parent=str(root["cid"])
            previous_total=self._expected.get(parent)
            total=root.get("reply_comment_total")
            valid_total=(type(total) in (int,str) and str(total).isascii() and
                         str(total).isdecimal() and len(str(total))<=9)
            if valid_total:
                self._expected[parent]=max(self._expected.get(parent,0),int(total))
            elif total is not None and total!="":
                # Native pagination calls int(total) on every root. Suppress
                # only that conversion, never mark the thread verified empty.
                self._bad_fields=True
                adjusted[-1]={k:v for k,v in root.items() if k!="reply_comment_total"}
            # Different root-page variants expose embedded replies under
            # different names. Conflicting previews never suppress a read.
            variants=[root[k] for k in ("reply_comment","reply_comments","reply_comment_list")
                      if root.get(k) is not None]
            no_more=all(root.get(k,0) in (0,"0") for k in
                        ("has_more_reply","reply_comment_has_more","reply_has_more"))
            # A duplicate count-only root does not contradict an exact
            # complete preview already observed during this same read.
            if variants or not no_more or not valid_total or int(total)!=previous_total:
                self._complete_previews.discard(parent)
            if not variants or any(not isinstance(v,list) or len(v)>100 for v in variants):
                continue
            inline=variants[0]
            same_lists=all(len(v)==len(inline) and all(_same_preview(a,b) for a,b in zip(inline,v))
                           for v in variants[1:])
            # Different native preview fields can overlap. Preserve identical
            # observations across fields and reject internally duplicated or
            # contradictory IDs before validating each remaining reply.
            unique={}
            for variant in variants:
                in_list=set()
                for child in variant:
                    if not isinstance(child,dict):
                        continue
                    cid=str(child.get("cid") or "")
                    if cid in in_list or (cid in unique and not _same_preview(unique[cid],child)):
                        unique[cid]=None
                    else:
                        unique[cid]=child
                    in_list.add(cid)
            self._preview_peak[parent]=max(self._preview_peak.get(parent,0),len(unique))
            accepted=[]
            for cid,child in unique.items():
                prior=self._confirmed.get(cid)
                repeated=cid in self._preview_ids and self._parents.get(cid)==parent
                if not child or (cid in seen and not repeated):
                    continue
                # Some nested previews omit the redundant work ID. Only
                # inherit it from an explicitly scoped native parent when
                # the child independently names this exact parent.
                if str(child.get("root_comment_id",parent))!=parent:
                    continue
                if (not _deleted(child) and "aweme_id" not in child and "item_id" not in child and
                        str(root.get("aweme_id",root.get("item_id"))) == str(aweme_id) and
                        (str(child.get("reply_id",""))==parent or
                         ("reply_id" not in child and str(child.get("root_comment_id",""))==parent
                          and str(child.get("parent_comment_id",""))==parent)) and
                        str(child.get("parent_comment_id",parent))==parent):
                    child=dict(child,aweme_id=aweme_id)
                if not _convertible(child) or not (_deleted(child) or _usable_preview(child,aweme_id)):
                    continue
                try:
                    child=_rows({"status_code":0,"comments":[child]},aweme_id,parent)[0]
                except _PageRejected:
                    continue
                if repeated and _conflicting_rows(prior,child):
                    self._reject_cid(cid)
                    continue
                accepted.append(child)
                seen.add(cid)
            previews.extend(accepted)
            expected=self._expected.get(parent,0)
            if accepted and same_lists and len(accepted)==len(inline)==expected and no_more:
                adjusted[-1]=dict(root,reply_comment_total=0)
                self._complete_previews.add(parent)
            elif accepted and (len(accepted)>expected or not same_lists):
                self._uncertain.setdefault(parent,set()).update(str(v["cid"]) for v in accepted)
        self._remember(rows)
        self._remember(previews)
        self._preview_ids.update(str(v["cid"]) for v in previews)
        return self._page(dict(page,comments=adjusted),[],cursor)

    async def fetch_replies_page(self,aweme_id,comment_id,cursor=0,count=20):
        page=await super().fetch_replies_page(aweme_id,comment_id,cursor,count)
        if self.last_error:
            # Counts only: distinguish an unsupported preview from a
            # partially covered thread without logging comments or IDs.
            if self.last_error=="empty_body":
                if not cursor and self._scope:
                    key=(*self._scope,str(comment_id))
                    _EMPTY_THREADS[key]=(self._expected.get(str(comment_id)),time.monotonic()+12*3600)
                    _EMPTY_THREADS.move_to_end(key)
                    if len(_EMPTY_THREADS)>1024:
                        _EMPTY_THREADS.popitem(last=False)
                logging.getLogger(__name__).info(
                    "Douyin reply page empty expected=%d previews=%d first_page=%s preview_candidates=%d root_pages=%d",
                    self._expected.get(str(comment_id),0),sum(
                        str(c.get("reply_id"))==str(comment_id) for c in self._confirmed.values()),not cursor,
                    self._preview_peak.get(str(comment_id),0),self._root_pages)
            raise _PageRejected(self.last_error)
        rows=_rows(page,aweme_id,comment_id)
        observed=[]
        for row in rows:
            cid=str(row["cid"])
            if not self._claim(cid,str(comment_id)):
                raise _PageRejected("scope_mismatch")
            if _convertible(row) and _identifier_only_reply(row):
                if cid not in self._confirmed:
                    self._uncertain.setdefault(str(comment_id),set()).add(cid)
                continue
            observed.append(row)
            if cid in self._preview_ids:
                if _convertible(row) and (_deleted(row) or _usable_preview(row,aweme_id)):
                    if _conflicting_rows(self._confirmed[cid],row,check_text=False):
                        self._reject_cid(cid)
                        raise _PageRejected("scope_mismatch")
                    self._confirmed[cid]=row
                    self._preview_ids.discard(cid)
        result=self._page(page,observed,cursor,comment_id)
        # Check distinct coverage at the end of this read. A short thread
        # must not prevent other parents from being read at native pacing.
        unconfirmed=self._uncertain.get(str(comment_id))
        if unconfirmed is not None:
            unconfirmed.difference_update(str(row["cid"]) for row in observed if _convertible(row))
            if not result["has_more"] and not unconfirmed:
                del self._uncertain[str(comment_id)]
        if not result["has_more"] and not cursor and not rows and page.get("total") in (0,"0"):
            parent=str(comment_id)
            previews={cid for cid in self._preview_ids if cid in self._confirmed and self._parents.get(cid)==parent}
            if previews:
                # Keep both pieces of evidence from this read. An explicit
                # zero cannot resolve the discrepancy with a verified reply.
                self._uncertain.setdefault(parent,set()).update(previews)
            else:
                self._expected.pop(parent,None)
        return result

    def _claim(self,cid,parent):
        if self._parents.setdefault(cid,parent)==parent:
            return True
        self._reject_cid(cid)
        return False

    def _reject_cid(self,cid):
        self._parents[cid]=None
        self._confirmed.pop(cid,None)
        self._preview_ids.discard(cid)
        self._bad_fields=True

    def _accepted_rows(self):
        # A later root page can invalidate a parent's identity, including
        # descendants that an earlier page had already placed in the cache.
        return [row for cid,row in self._confirmed.items()
                if not _deleted(row) and (self._parents[cid]=="" or self._parents.get(self._parents[cid])=="")]

    def _remember(self,rows):
        for row in rows:
            if self._parents.get(str(row["cid"])) is None:
                continue
            if not _convertible(row):
                self._bad_fields=True
                continue
            cid=str(row["cid"])
            if cid in self._confirmed and _conflicting_rows(self._confirmed[cid],row):
                self._reject_cid(cid)
            else:
                self._confirmed.setdefault(cid,row)

    async def _read_pages(self,item_id):
        from app.pacing import PagePacer, jittered_sleep
        pacer=PagePacer(0.55)
        cursor=0
        while True:
            await pacer.step()
            page=await self.fetch_comments_page(item_id,cursor)
            self._root_pages+=1
            if not page["has_more"]:
                break
            cursor=page["cursor"]

        # Decide after the final admitted root page: a later page can supply
        # a complete preview, increase a total, or invalidate a claimed ID.
        covered=Counter(self._parents[cid] for cid in self._preview_ids
                        if cid in self._confirmed)
        gaps={p:total-covered[p] for p,total in self._expected.items()
              if total>0 and self._parents.get(p)==""
              and (p not in self._complete_previews or covered[p]!=total or p in self._uncertain)}
        parents=sorted(gaps,key=gaps.get,reverse=True)
        if len(parents)>1:
            # Even a one-reply gap gets a chance before a repeatedly empty
            # thread. Remaining first pages start with the largest gaps.
            parents.insert(0,parents.pop(randrange(len(parents))))
        if self._scope:
            # Never let an unchanged, previously empty first page repeatedly
            # stop every other thread. Check previews on every admitted run.
            # A changed total or expired hint restores normal eligibility.
            eligible=[]
            now=time.monotonic()
            for p in parents:
                key=(*self._scope,p)
                hint=_EMPTY_THREADS.get(key)
                if hint and hint[0]==self._expected[p] and now<hint[1]:
                    continue
                _EMPTY_THREADS.pop(key,None)
                eligible.append(p)
            self._deferred=len(parents)-len(eligible)
            if self._deferred:
                logging.getLogger(__name__).info(
                    "Douyin replies deferred=%d eligible=%d previews=%d",
                    self._deferred,len(eligible),len(self._preview_ids))
            # Existing IDs affect ordering only, never count as fresh data.
            known=getattr(self,"known_comments",set())
            recent={self._parents[c] for c in self._preview_ids if c not in known}
            parents=sorted(eligible,key=lambda p:p in known and p not in recent)
        pending=deque((p,0) for p in parents)
        while pending:
            parent,cursor=pending.popleft()
            await jittered_sleep(0.35,ratio=0.4,min_delay=0.12)
            detail=await self.fetch_replies_page(item_id,parent,cursor)
            if detail["has_more"]:
                pending.append((parent,detail["cursor"]))

    async def read_work(self,item_id):
        self.deleted={}
        owner=getattr(self,"reply_scope",None)
        self._scope=(*owner,str(item_id)) if owner and _native_id(item_id) else None
        self._deferred=0
        self._confirmed={}
        self._parents={}
        self._complete_previews=set()
        self._preview_ids=set()
        self._preview_peak={}
        self._root_pages=0
        self._bad_fields=False
        self._limit_hit=False
        self._expected={}
        self._uncertain={}
        self._pages={}
        try:
            await self._read_pages(item_id)
        except _PageRejected as exc:
            # The native loop would otherwise keep requesting replies and
            # overwrite last_error. Return only pages accepted before the gap.
            reason=str(exc)
            if reason in ("empty_body","http_403","http_406","http_429","http_461","http_471"):
                reason="risk_"+reason
            return self._accepted_rows(),reason
        except (TimeoutError,ConnectionError) as exc:
            return self._accepted_rows(),"network:"+type(exc).__name__
        except Exception:
            if not str(self.last_error).startswith("network:"):
                raise
            return self._accepted_rows(),self.last_error
        accepted=self._accepted_rows()
        if self._bad_fields:
            return accepted,"invalid_response"
        if self._limit_hit:
            return accepted,"page_limit"
        self.deleted={cid:self._parents[cid] for cid,row in self._confirmed.items() if _deleted(row)}
        counts=Counter(self._parents[cid] for cid in self._confirmed)
        incomplete=bool(self._deferred or self._uncertain) or any(counts.get(parent,0)<n for parent,n in self._expected.items())
        return accepted,"reply_incomplete" if incomplete else ""
