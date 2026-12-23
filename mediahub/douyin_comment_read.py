"""Validate each native own-work page before a later request can reset its error."""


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
        seen={str(row["cid"]) for row in rows} | self._confirmed.keys()
        for root in rows:
            adjusted.append(root)
            # Different root-page variants expose embedded replies under
            # different names. Conflicting previews never suppress a read.
            variants=[root[k] for k in ("reply_comment","reply_comments","reply_comment_list")
                      if root.get(k) is not None]
            if not variants or any(value!=variants[0] for value in variants[1:]):
                continue
            inline=variants[0]
            total=root.get("reply_comment_total")
            if (not isinstance(inline,list) or not inline or len(inline)>100
                    or type(total) not in (str,int) or not str(total).isascii()
                    or not str(total).isdecimal() or len(str(total))>9 or int(total)<len(inline)):
                continue
            parent=str(root["cid"])
            try:
                replies=_rows({"status_code":0,"comments":inline},aweme_id,parent)
            except _PageRejected:
                continue
            ids={str(row["cid"]) for row in replies}
            if (len(ids)!=len(replies) or ids & seen or
                    any(not _usable_preview(row,aweme_id) for row in replies)):
                continue
            seen.update(ids)
            previews.extend(replies)
            if int(total)==len(ids) and all(root.get(key,0) in (0,"0") for key in
                    ("has_more_reply","reply_comment_has_more","reply_has_more")):
                adjusted[-1]=dict(root,reply_comment_total=0)
        self._remember(rows)
        self._remember(previews)
        self._preview_ids.update(str(v["cid"]) for v in previews)
        return self._page(dict(page,comments=adjusted),[],cursor)

    async def fetch_replies_page(self,aweme_id,comment_id,cursor=0,count=20):
        page=await super().fetch_replies_page(aweme_id,comment_id,cursor,count)
        if self.last_error:
            raise _PageRejected(self.last_error)
        rows=_rows(page,aweme_id,comment_id)
        for row in rows:
            cid=str(row["cid"])
            if cid in self._preview_ids:
                if str(self._confirmed[cid]["reply_id"])!=str(comment_id):
                    raise _PageRejected("scope_mismatch")
                if _usable_preview(row,aweme_id):
                    self._confirmed[cid]=row
                    self._preview_ids.discard(cid)
        return self._page(page,rows,cursor,comment_id)

    def _remember(self,rows):
        for row in rows:
            self._confirmed.setdefault(str(row["cid"]),row)

    async def read_work(self,item_id):
        self._confirmed={}
        self._preview_ids=set()
        self._pages={}
        try:
            await super().fetch_all_comments(item_id)
        except _PageRejected as exc:
            # The native loop would otherwise keep requesting replies and
            # overwrite last_error. Return only pages accepted before the gap.
            reason=str(exc)
            if reason in ("empty_body","http_403","http_406","http_429","http_461","http_471"):
                reason="risk_"+reason
            return list(self._confirmed.values()),reason
        except (TimeoutError,ConnectionError) as exc:
            return list(self._confirmed.values()),"network:"+type(exc).__name__
        except Exception:
            if not str(self.last_error).startswith("network:"):
                raise
            return list(self._confirmed.values()),self.last_error
        return list(self._confirmed.values()),""
