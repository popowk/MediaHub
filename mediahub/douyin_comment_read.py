"""Validate each native own-work page before a later request can reset its error."""

from random import randrange


class _PageRejected(Exception):
    pass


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
    for row in comments:
        if type(row.get("cid")) not in (int,str) or not str(row["cid"] or "").strip():
            raise _PageRejected("invalid_response")
        if parent is not None and str(row.get("reply_id") or "")!=str(parent):
            raise _PageRejected("scope_mismatch")
    return comments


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
    for key in ("create_time","text") if check_text else ("create_time",):
        left,right=previous.get(key),current.get(key)
        if left and right and str(left)!=str(right):
            return True
    left=(previous.get("user") or {}).get("sec_uid")
    right=(current.get("user") or {}).get("sec_uid")
    return bool(left and right and left!=right)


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
            raise _PageRejected("page_limit")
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
        partial_preview=False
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
            self._complete_previews.discard(parent)
            total=root.get("reply_comment_total")
            if (type(total) in (int,str) and str(total).isascii() and
                    str(total).isdecimal() and len(str(total))<=9):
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
            if not variants or any(not isinstance(v,list) or len(v)>100 for v in variants):
                continue
            inline=variants[0]
            same_lists=all(v==inline for v in variants[1:])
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
                    if cid in in_list or (cid in unique and unique[cid]!=child):
                        unique[cid]=None
                    else:
                        unique[cid]=child
                    in_list.add(cid)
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
                if ("aweme_id" not in child and "item_id" not in child and
                        str(root.get("aweme_id",root.get("item_id"))) == str(aweme_id) and
                        str(child.get("reply_id",""))==parent and str(child.get("parent_comment_id",parent))==parent):
                    child=dict(child,aweme_id=aweme_id)
                if not _convertible(child) or not _usable_preview(child,aweme_id):
                    continue
                try:
                    _rows({"status_code":0,"comments":[child]},aweme_id,parent)
                except _PageRejected:
                    continue
                if repeated and _conflicting_rows(prior,child):
                    self._reject_cid(cid)
                    continue
                accepted.append(child)
                seen.add(cid)
            previews.extend(accepted)
            expected=self._expected.get(parent,0)
            if accepted and same_lists and len(accepted)==len(inline)==expected and all(root.get(key,0) in (0,"0") for key in
                    ("has_more_reply","reply_comment_has_more","reply_has_more")):
                adjusted[-1]=dict(root,reply_comment_total=0)
                self._complete_previews.add(parent)
            elif accepted:
                partial_preview=partial_preview or expected>0
                if len(accepted)>expected or not same_lists:
                    self._uncertain.setdefault(parent,set()).update(str(v["cid"]) for v in accepted)
        self._remember(rows)
        self._remember(previews)
        self._preview_ids.update(str(v["cid"]) for v in previews)
        if partial_preview:
            # The native loop stops on the first empty body. Give the other
            # incomplete parents on this same authenticated page a turn on a
            # normally admitted read. Never send anything after a restriction.
            pending=[i for i,root in enumerate(adjusted)
                     if int(root.get("reply_comment_total") or 0)>0]
            if len(pending)>1:
                offset=randrange(len(pending))
                ordered=[adjusted[i] for i in pending[offset:]+pending[:offset]]
                for i,root in zip(pending,ordered):
                    adjusted[i]=root
        return self._page(dict(page,comments=adjusted),[],cursor)

    async def fetch_replies_page(self,aweme_id,comment_id,cursor=0,count=20):
        page=await super().fetch_replies_page(aweme_id,comment_id,cursor,count)
        if self.last_error:
            # Counts only: distinguish an unsupported preview from a
            # partially covered thread without logging comments or IDs.
            if self.last_error=="empty_body":
                import logging
                logging.getLogger(__name__).info(
                    "Douyin reply page empty expected=%d previews=%d first_page=%s",
                    self._expected.get(str(comment_id),0),sum(
                        str(c.get("reply_id"))==str(comment_id) for c in self._confirmed.values()),not cursor)
            raise _PageRejected(self.last_error)
        rows=_rows(page,aweme_id,comment_id)
        for row in rows:
            cid=str(row["cid"])
            if not self._claim(cid,str(comment_id)):
                raise _PageRejected("scope_mismatch")
            if cid in self._preview_ids:
                if _convertible(row) and _usable_preview(row,aweme_id):
                    if _conflicting_rows(self._confirmed[cid],row,check_text=False):
                        self._reject_cid(cid)
                        raise _PageRejected("scope_mismatch")
                    self._confirmed[cid]=row
                    self._preview_ids.discard(cid)
        result=self._page(page,rows,cursor,comment_id)
        # Check distinct coverage at the end of this read. A short thread
        # must not prevent other parents from being read at native pacing.
        unconfirmed=self._uncertain.get(str(comment_id))
        if unconfirmed is not None:
            unconfirmed.difference_update(str(row["cid"]) for row in rows if _convertible(row))
            if not result["has_more"] and not unconfirmed:
                del self._uncertain[str(comment_id)]
        if not result["has_more"] and not cursor and not rows and page.get("total") in (0,"0"):
            self._expected.pop(str(comment_id),None)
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
                if self._parents[cid]=="" or self._parents.get(self._parents[cid])==""]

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

    async def _read_windows(self,item_id):
        from app.pacing import PagePacer, jittered_sleep
        pacer=PagePacer(0.55)
        cursor=0
        visited=set()
        # One page of lookahead keeps the next page's independently scoped
        # previews even if a detail request stops this read. _page validates
        # every cursor and enforces the pinned 30-root / 12-reply page caps.
        while True:
            pending={}
            for _ in range(2):
                await pacer.step()
                page=await self.fetch_comments_page(item_id,cursor)
                for root in page["comments"]:
                    if int(root.get("reply_comment_total") or 0)>0:
                        pending[str(root["cid"])]=None
                if not page["has_more"]:
                    break
                cursor=page["cursor"]
            for parent in pending:
                if parent in visited or parent in self._complete_previews or self._parents.get(parent)!="":
                    continue
                visited.add(parent)
                reply_cursor=0
                while True:
                    await jittered_sleep(0.35,ratio=0.4,min_delay=0.12)
                    detail=await self.fetch_replies_page(item_id,parent,reply_cursor)
                    if not detail["has_more"]:
                        break
                    reply_cursor=detail["cursor"]
            if not page["has_more"]:
                return

    async def read_work(self,item_id):
        self._confirmed={}
        self._parents={}
        self._complete_previews=set()
        self._preview_ids=set()
        self._bad_fields=False
        self._expected={}
        self._uncertain={}
        self._pages={}
        try:
            await self._read_windows(item_id)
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
        counts={}
        for row in self._confirmed.values():
            key=str(row.get("reply_id") or "")
            counts[key]=counts.get(key,0)+1
        if self._bad_fields:
            return self._accepted_rows(),"invalid_response"
        incomplete=bool(self._uncertain) or any(counts.get(parent,0)<n for parent,n in self._expected.items())
        return self._accepted_rows(),"reply_incomplete" if incomplete else ""
