"""Own-work sync: use only explicit profile identity and known profile-list evidence.

No requests are made by this module. It consumes the profile supplied by the
existing logged-in reader and responses already delivered to its own-work tab.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

ID_RE=re.compile(r"3x[A-Za-z0-9]{1,126}\Z")
PROFILE_OPS=("visionProfilePhotoList","visionProfilePhotoListV2")
ERRORS={
    "ks_profile_changed":"快手作品页未停留在已确认的本人主页",
    "ks_feed_absent":"快手本人主页未收到已识别的作品列表响应",
    "ks_feed_unreadable":"快手作品列表响应不可读",
    "ks_feed_rejected":"快手作品列表请求未成功",
    "ks_feed_shape":"快手作品列表结构未识别",
    "ks_feed_empty":"快手作品列表返回空数组，未确认账号没有作品",
    "ks_feed_rows":"快手作品列表含记录，但没有识别到作品",
}


def self_web_id(raw, previous=""):
    data=raw.get("profile",raw) if isinstance(raw,dict) else {}
    if not isinstance(data,dict):return ""
    values=[data.get(k) for k in ("eid","encryptedUserId","user_id","userId")]
    if previous.isascii() and previous.isdecimal() and any(
            (type(v) is int or isinstance(v,str) and v.isascii() and v.isdecimal())
            and str(v)!=previous for v in (data.get("userId"),data.get("user_id"))):
        return ""
    keys={v for v in values if isinstance(v,str) and ID_RE.fullmatch(v)}
    return next(iter(keys)) if len(keys)==1 else ""


class ProfileFeed:
    """Diagnostics contain no URLs, bodies, names, IDs, or arbitrary field names."""
    def __init__(self):
        self.reason="ks_feed_absent"
        self.stop_reason=""

    def mark(self,code):
        # A rejected response is never reclassified as an empty list. A list
        # with unrecognised rows is more informative than an unrelated schema.
        ranks=("ks_feed_absent","ks_feed_shape","ks_feed_empty","ks_feed_rows",
               "ks_feed_unreadable","ks_feed_rejected")
        if ranks.index(code)>ranks.index(self.reason): self.reason=code

    def reject(self,status=0):
        self.mark("ks_feed_rejected")
        self.stop_reason={401:"logged_out",429:"rate_limit"}.get(status,"ks_feed_rejected")

    def kind(self,url):
        try:
            u=urlsplit(url)
            if u.scheme=="https" and u.netloc=="www.kuaishou.com":
                return {"/graphql":"graphql","/rest/v/profile/feed":"rest"}.get(u.path.rstrip("/"),"")
        except (TypeError,ValueError):pass
        return ""

    def on_own_page(self,url,uid):
        try:
            p=urlsplit(url)
            return (p.scheme=="https" and p.netloc=="www.kuaishou.com"
                    and p.path.rstrip("/")==f"/profile/{uid}")
        except (TypeError,ValueError):
            return False

    def rows(self,kind,data,operation=""):
        if kind=="graphql" and operation not in ("",*PROFILE_OPS):return []
        if not isinstance(data,dict):
            if kind=="rest" or operation in PROFILE_OPS:self.mark("ks_feed_shape")
            return []
        inner=data.get("data")
        if kind=="rest":
            containers=[v for v in (data,inner) if isinstance(v,dict)]
            keys=("feeds","list","photos")
        elif kind=="graphql":
            containers=[]
            for k in PROFILE_OPS:
                v=inner.get(k) if isinstance(inner,dict) else None
                if isinstance(v,dict):containers.append(v)
                elif isinstance(v,list):containers.append({"feeds":v})
            if not containers and operation not in PROFILE_OPS:return []
            keys=("feeds",)
        else:return []
        if data.get("success") is False or data.get("errors") or any(
                v.get("result") not in (None,1,"1") for v in (data,*containers)):
            self.reject()
            return []
        seen=[v.get(k) for v in containers for k in keys if isinstance(v.get(k),list)]
        # Empty optional aliases must not hide a populated known list below.
        # Conflicting nonempty lists are ambiguous; do not mix their contents.
        populated=[rows for rows in seen if rows]
        if populated and all(rows==populated[0] for rows in populated[1:]):
            self.mark("ks_feed_rows")
            return populated[0]
        self.mark("ks_feed_shape" if not seen or populated else "ks_feed_empty")
        return []


# Exact final-stage edits over the pinned v0.14.1 source. Default fetches
# for search/other accounts remain unchanged; these apply only to own works.
EDITS={
"app/browser/hub_works.py":(
    ('            self3x = str(parse_ks_self_user(prof or {}).get("sec_uid") or "")\n            if self3x:\n                uid = self3x',
     '            from mediahub.ks_work_feed import self_web_id\n            uid = self_web_id(prof,uid) if not perr else ""'),
    ('            _log.warning("快手本人主页 ID 反查失败: %r", e)',
     '            uid = ""\n            _log.warning("快手本人主页 ID 未能确认")'),
    ('            items, _author, err = await fetch_ks_videos(mgr, identity, uid, known,\n                                                        max_scrolls=max_scrolls,\n                                                        open_url=open_url)',
     '            from mediahub.ks_work_feed import ID_RE, ProfileFeed\n            if not ID_RE.fullmatch(uid):\n                return [], "missing_uid:未取得本人主页 ID，请刷新资料后重试"\n            items, _author, err = await fetch_ks_videos(mgr, identity, uid, known,\n                                                        max_scrolls=max_scrolls,\n                                                        open_url=open_url, own_evidence=ProfileFeed())'),
),
"app/browser/ks_fetcher.py":(
    ('                          min_scrolls: int = 2\n                          ) -> Tuple[List[dict], Optional[dict], str]:',
     '                          min_scrolls: int = 2, *, own_evidence=None\n                          ) -> Tuple[List[dict], Optional[dict], str]:'),
    ('        if PROFILE_FEED_API in resp.url:\n            try:\n                data = await resp.json()\n            except Exception:\n                return\n            _update_ks_has_more(data)\n            items = _dig_rest_feeds(data)',
     '        kind = own_evidence.kind(resp.url) if own_evidence is not None else None\n        if kind == "" or (own_evidence is not None and own_evidence.stop_reason):\n            return\n        if kind == "rest" or (kind is None and PROFILE_FEED_API in resp.url):\n            if own_evidence is not None and resp.status!=200:\n                own_evidence.reject(resp.status)\n                return\n            try:\n                data = await resp.json()\n            except Exception:\n                if own_evidence is not None:own_evidence.mark("ks_feed_unreadable")\n                return\n            _update_ks_has_more(data)\n            items = own_evidence.rows("rest",data) if own_evidence is not None else _dig_rest_feeds(data)'),
    ('        _update_ks_has_more(data)\n        batch = []\n        for feed in _dig_feeds(data):',
     '        _update_ks_has_more(data)\n        batch = []\n        feeds=own_evidence.rows("graphql",data,op) if own_evidence is not None else _dig_feeds(data)\n        for feed in feeds:'),
    ('        if GRAPHQL_API not in resp.url:\n            return\n        try:\n            data = await resp.json()\n        except Exception:\n            return\n        _update_ks_has_more(data)',
     '        if GRAPHQL_API not in resp.url:\n            return\n        if own_evidence is not None and resp.status!=200:\n            if op in ("visionProfilePhotoList","visionProfilePhotoListV2"):own_evidence.reject(resp.status)\n            return\n        try:\n            data = await resp.json()\n        except Exception:\n            if own_evidence is not None and op in ("visionProfilePhotoList","visionProfilePhotoListV2"):own_evidence.mark("ks_feed_unreadable")\n            return\n        _update_ks_has_more(data)'),
    ('        if batch:\n            pages.append(batch)\n        up = _dig_profile(data)\n        if up and author is None:',
     '        if batch:\n            pages.append(batch)\n        up = _dig_profile(data) if isinstance(data, dict) else None\n        if up and author is None:'),
    ('        for scroll_index in range(scroll_limit):\n            before = len(collected)',
     '        for scroll_index in range(scroll_limit):\n            if own_evidence is not None and own_evidence.stop_reason:\n                break\n            before = len(collected)'),
    ('                if scroll_index + 1 >= min_scrolls and stagnant >= stagnant_limit:\n                    break\n            else:\n                stagnant = 0\n        final_url = page.url\n        if not collected:',
     '                if scroll_index + 1 >= min_scrolls and stagnant >= stagnant_limit:\n                    break\n            else:\n                stagnant = 0\n        final_url = page.url\n        if own_evidence is not None and own_evidence.stop_reason:\n            return [], None, own_evidence.stop_reason\n        if own_evidence is not None and not own_evidence.on_own_page(final_url, user_id):\n            if "passport" in final_url or "/login" in final_url:\n                return [], None, "logged_out"\n            return [], None, "ks_profile_changed"\n        if not collected:'),
    ('        _log.warning("快手主页未拦截到作品: final_url=%s api_seen=%d", final_url, len(api_seen))\n        _log.debug("快手主页 api_seen=%s", api_seen[:40])',
     '        if own_evidence is not None:\n            _log.warning("快手本人作品读取未成功: %s", own_evidence.reason)\n        else:\n            _log.warning("快手主页未拦截到作品: final_url=%s api_seen=%d", final_url, len(api_seen))\n            _log.debug("快手主页 api_seen=%s", api_seen[:40])'),
    ('                error = "empty_feed:快手主页未返回可识别的作品数据"',
     '                error = (own_evidence.reason if own_evidence is not None else "empty_feed:快手主页未返回可识别的作品数据")'),
),
}
