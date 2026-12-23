"""Validate each native own-work page before a later request can reset its error."""


class _PageRejected(Exception):
    pass


def _rows(page, work_id, parent=None):
    if not isinstance(page,dict) or type(page.get("status_code")) not in (str,int):
        raise _PageRejected("invalid_response")
    if page["status_code"] not in (0,"0"):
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


class OwnWorkPages:
    """Mixin for the per-read client. Keep CreatorHub's pagination and pacing."""

    async def fetch_comments_page(self,aweme_id,cursor=0,count=20):
        page=await super().fetch_comments_page(aweme_id,cursor,count)
        if self.last_error:
            raise _PageRejected(self.last_error)
        rows=_rows(page,aweme_id)
        if not rows and not cursor and page.get("total") not in (0,"0"):
            raise _PageRejected("unverified_empty")
        self._remember(rows)
        return page

    async def fetch_replies_page(self,aweme_id,comment_id,cursor=0,count=20):
        page=await super().fetch_replies_page(aweme_id,comment_id,cursor,count)
        if self.last_error:
            raise _PageRejected(self.last_error)
        self._remember(_rows(page,aweme_id,comment_id))
        return page

    def _remember(self,rows):
        for row in rows:
            self._confirmed.setdefault(str(row["cid"]),row)

    async def read_work(self,item_id):
        self._confirmed={}
        try:
            await super().fetch_all_comments(item_id)
        except _PageRejected as exc:
            # The native loop would otherwise keep requesting replies and
            # overwrite last_error. Return only pages accepted before the gap.
            return list(self._confirmed.values()),str(exc)
        return list(self._confirmed.values()),""
