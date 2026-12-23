"""Own-work sync: use only explicit profile identity and known profile-list evidence.

No requests are made by this module. It consumes the profile supplied by the
existing logged-in reader and responses already delivered to its own-work tab.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, urlsplit

ID_RE=re.compile(r"3x[A-Za-z0-9]{1,126}\Z")
PROFILE_OPS=("visionProfilePhotoList","visionProfilePhotoListV2")
ERRORS={
    "ks_profile_changed":"快手作品页未停留在已确认的本人主页",
    "ks_feed_absent":"快手本人主页未收到已识别的作品列表响应",
    "ks_feed_unreadable":"快手作品列表响应不可读",
    "ks_feed_rejected":"快手作品列表请求未成功",
    "ks_feed_forbidden":"快手创作者平台拒绝访问，请检查账号授权或完成平台验证",
    "ks_feed_business":"快手主站返回业务失败，请在本人主页确认作品是否正常显示",
    "ks_graphql_business":"快手主页的 GraphQL 作品列表返回业务失败，请确认本人主页能正常展示作品",
    "ks_rest_business":"快手主页的 REST 作品列表返回业务失败，请确认本人主页能正常展示作品",
    "ks_web_expired":"旧版快手主站登录已过期，新版作品同步仅使用创作者平台",
    "ks_manager_login":"快手创作者平台登录已失效，请在 CreatorHub 重新登录该账号的创作者平台",
    "ks_manager_route":"快手创作者中心的作品管理页未能正常打开",
    "ks_manager_rejected":"快手创作者中心未允许读取作品列表，请检查该账号的登录和授权",
    "ks_manager_unlinked":"快手创作者平台账号编号未能关联，请重新登录该账号的创作者平台",
    "ks_manager_row_unlinked":"未能核实快手作品所属的创作者账号，请核对创作者平台登录账号",
    "ks_manager_unidentified":"快手作品列表缺少可核对的账号和历史作品编号，请检查创作者中心登录账号",
    "ks_manager_rows":"快手作品列表已返回，未匹配到本人作品编号或统计字段",
    "ks_manager_owner_saved":"快手保存的登录编号与本地账号不一致，请核对创作者平台登录账号",
    "ks_manager_owner_profile":"快手创作者资料与绑定的账号信息不一致，本轮未写入",
    "ks_manager_owner_list":"快手作品管理页返回的账号信息不一致，本轮未写入",
    "ks_manager_owner_session":"快手创作者登录账号发生变化或与资料不一致，本轮未写入",
    "ks_manager_photo_link":"快手数字作品编号与历史公开编号无法唯一核对，本轮未写入",
    "ks_manager_conflict_user":"快手创作者平台返回的用户编号与绑定身份冲突，本次未能用同一会话和历史作品核实归属",
    "ks_manager_conflict_principal":"快手作品中的操作账号编号未能与本账号的历史作品关联",
    "ks_manager_owner_row":"快手作品作者编号与绑定的账号不一致，本轮未写入",
    "ks_manager_owner":"快手创作者平台账号与本地绑定不一致，请核对创作者平台登录账号",
    "ks_manager_absent":"快手创作者平台未收到作品列表响应，已保留原作品",
    "ks_manager_unreadable":"快手创作者平台作品列表响应未能解析，已保留原作品",
    "ks_manager_empty":"快手创作者平台返回空作品列表，已保留原作品",
    "ks_manager_oversize":"快手创作者平台单页作品数超过 200，已保留原作品",
    "ks_manager_ambiguous":"快手创作者平台同一响应中的作品列表互不一致，已保留原作品",
    "ks_manager_page_repeat":"快手创作者平台翻页后作品重复，未能确认读完，已保留原作品",
    "ks_manager_page_limit":"快手创作者平台还有下一页，本轮已达 20 页上限，已保留原作品",
    "ks_manager_shape":"快手创作者中心未返回可识别的作品列表，已保留原作品",
    "ks_feed_server":"快手作品列表服务异常，本轮已停止翻页",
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
        self.interrupted=False
        self.business_error=""
        self.account_numbers=set()
        self.profile_conflict=False
        self.self_seen=False

    async def observe_self(self,resp,uid,payload=None):
        # The signed-in page already receives profile/get. Keep only the
        # numeric ID paired with this exact public ID for this sync.
        try:
            if self.kind(resp.url)!="self" or resp.status!=200 or resp.request.resource_type not in ("xhr","fetch"):
                return
            if any(k.lower() in ("userid","user_id","eid","encrypteduserid") for k,v in
                   parse_qsl(urlsplit(resp.url).query,max_num_fields=50)):
                return
            body=await resp.json() if payload is None else payload
            if not isinstance(body,dict) or body.get("result") not in (1,"1") or body.get("success") is False:
                return
            if body.get("code") not in (None,0,"0",200,"200") or body.get("errors"):
                return
            data=body.get("data")
            for node in (body,data,body.get("profile"),body.get("userProfile"),
                         data.get("profile") if isinstance(data,dict) else None):
                if not isinstance(node,dict):
                    continue
                public={str(node.get(k)) for k in ("eid","encryptedUserId","user_id")
                        if ID_RE.fullmatch(str(node.get(k)))}
                if not public:
                    continue
                if public!={uid}:
                    self.profile_conflict=True
                    return
                self.self_seen=True
                self.account_numbers.update(str(node[k]) for k in ("userId","user_id","userIdStr")
                                            if re.fullmatch(r"[1-9][0-9]{0,19}",str(node.get(k))))
        except Exception:
            return

    def confirm_web_number(self,before,after):
        # Only a confirmed self response and a stable userId can link aliases.
        if not self.self_seen:
            return
        first,last=set(before),set(after)
        if first and last and (first!=last or len(first)>1):
            self.profile_conflict=True
        elif len(first)==1 and first==last and re.fullmatch(r"[1-9][0-9]{0,19}",next(iter(first))):
            self.account_numbers.update(first)

    def mark(self,code):
        # A rejected response is never reclassified as an empty list. A list
        # with unrecognised rows is more informative than an unrelated schema.
        ranks=("ks_feed_absent","ks_feed_shape","ks_feed_empty","ks_feed_rows",
               "ks_feed_unreadable","ks_feed_rejected")
        if ranks.index(code)>ranks.index(self.reason): self.reason=code

    def reject(self,status=0):
        self.mark("ks_feed_rejected")
        if 500<=status<600:
            # Do not scroll/retry after a server error. Keep independently
            # successful pages and allow only the current page's own snapshot.
            self.interrupted=True
            return
        self.stop_reason={401:"logged_out",403:"ks_feed_forbidden",429:"rate_limit",
                          0:"ks_feed_business"}.get(status,"ks_feed_rejected")

    def accepts(self,resp,uid=""):
        # A profile tab can also load a different user's list. Never let
        # that list contribute works or invalidate a successful own read.
        if (getattr(resp.request,"method","GET") not in ("GET","POST") or
                resp.status in (204,301,302,303,307,308)):
            return False
        if not uid:
            return True
        keys=("userId","user_id","eid","encryptedUserId")
        try:
            ids=[v for k,v in parse_qsl(urlsplit(resp.url).query,max_num_fields=100) if k in keys]
            raw=resp.request.post_data or ""
            if len(raw)>262144:
                return False
            if raw.lstrip().startswith("{"):
                data=json.loads(raw)
                for obj in (data,data.get("variables")):
                    if isinstance(obj,dict):
                        ids.extend(obj.get(k) for k in keys)
            else:
                ids.extend(v for k,v in parse_qsl(raw,max_num_fields=100) if k in keys)
        except (ValueError,TypeError,RecursionError):
            return False
        return all(v==uid for v in ids if isinstance(v,str) and ID_RE.fullmatch(v))

    def reject_business(self,kind,objects):
        # Classify locally. Never persist platform messages or request bodies.
        values=[]
        for obj in objects:
            entries=[obj]
            errors=obj.get("errors")
            if isinstance(errors,list):
                for error in errors[:20]:
                    if isinstance(error,dict):
                        entries.extend((error,error.get("extensions")))
            for entry in entries:
                if isinstance(entry,dict):
                    values.extend(str(entry.get(k,""))[:256] for k in
                        ("result","code","errorCode","error_msg","errorMsg","msg","message"))
        detail=" ".join(values).lower()
        if re.search(r"\b401\b|unauthenticated|login|sign.?in|登录|登陆",detail):
            self.reject(401)
        elif re.search(r"\b429\b|rate.?limit|too many requests|频繁|限流",detail):
            self.reject(429)
        elif re.search(r"\b403\b|forbidden|captcha|verify|verification|风控|验证|无权|权限|禁止|访问受限|请求异常|安全检查",detail):
            self.reject(403)
        else:
            # Stop pagination. Only independently successful responses from
            # this same page may contribute, never the rejected body/cache.
            self.business_error="ks_"+kind+"_business"
            # Carry a bounded integer only, never a platform message or identifier.
            for key in ("errorCode","code","result"):
                codes={int(str(v)) for obj in objects if isinstance(obj,dict)
                       if isinstance((v:=obj.get(key)),(str,int))
                       and re.fullmatch(r"-?[0-9]{1,6}",str(v)) and int(v)!=(1 if key=="result" else 0)}
                if len(codes)==1:
                    self.business_error+=":code="+str(codes.pop())
                    break
            self.interrupted=True

    async def rendered(self,page,uid):
        if self.stop_reason or self.business_error or not self.on_own_page(page.url,uid):
            return []
        try:
            data=await page.evaluate(PROFILE_SNAPSHOT,uid)
        except Exception:
            return []
        if not isinstance(data,list) or self.stop_reason or self.business_error or not self.on_own_page(page.url,uid):
            return []
        return [row for row in data[:100] if isinstance(row,dict) and row.get("author_id")==uid
                and isinstance(row.get("photo"),dict) and isinstance(row["photo"].get("id"),str)
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}",row["photo"]["id"])]

    def kind(self,url):
        try:
            u=urlsplit(url)
            if u.scheme=="https" and u.netloc=="www.kuaishou.com":
                return {"/graphql":"graphql","/rest/v/profile/feed":"rest","/rest/v/profile/get":"self"}.get(u.path.rstrip("/"),"")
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
        if any(v.get("success") is False or v.get("errors") or
               v.get("result") not in (None,1,"1") for v in (data,*containers)):
            self.reject_business(kind,(data,*containers))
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


# Read only the account's already rendered profile query. Never traverse
# recommended/search feeds, request another page, or return the cache itself.
PROFILE_SNAPSHOT=r"""uid=>{
 if(location.origin!=="https://www.kuaishou.com"||location.pathname.replace(/\/$/,"")!=="/profile/"+uid)return [];
 const root=window.__APOLLO_STATE__,cache=root?.defaultClient||root;
 const query=cache?.ROOT_QUERY;
 if(!query||typeof query!=="object")return [];
 const resolve=x=>x&&typeof x.__ref==="string"?cache[x.__ref]:x;
 const result=[];
 for(const key of Object.keys(query).slice(0,300)){
  const m=/^visionProfilePhotoList(?:V2)?\((\{.*\})\)$/.exec(key);
  if(!m)continue;
  let args;try{args=JSON.parse(m[1]);}catch{continue;}
  if((args.userId??args.user_id)!==uid)continue;
  const bucket=resolve(query[key]);
  if(!Array.isArray(bucket?.feeds)||bucket.errors||bucket.success===false||
     ![1,"1",undefined,null].includes(bucket.result))continue;
  for(const ref of bucket.feeds.slice(0,100)){
   const feed=resolve(ref),photo=resolve(feed?.photo),author=resolve(feed?.author);
   if(!photo||(author?.id??author?.userId)!==uid)continue;
   const id=photo.id??photo.photoId, timestamp=photo.timestamp??photo.createTime;
   const viewCount=photo.viewCount??photo.playCount,likeCount=photo.realLikeCount??photo.likeCount;
   const {commentCount,shareCount}=photo;
   if(typeof id!=="string"||typeof photo.caption!=="string"||
      ![viewCount,likeCount,commentCount,shareCount,timestamp].every(n=>Number.isSafeInteger(n)&&n>=0)||!timestamp)continue;
   result.push({author_id:uid,photo:{id,caption:photo.caption.slice(0,2000),timestamp,
     coverUrl:typeof photo.coverUrl==="string"?photo.coverUrl:"",viewCount,likeCount,commentCount,shareCount,
     atlas:!!(photo.atlas||photo.imgUrls?.length)}});
   if(result.length>=100)return result;
  }
 }
 return result;
}"""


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


# Append a stage so existing v0.1.730 installations reverse to the same
# pinned upstream before reapplying. Search and third-party reads are unchanged.
PROFILE_RECOVERY=(
    ('        if kind == "" or (own_evidence is not None and own_evidence.stop_reason):',
     '        if kind == "" or (own_evidence is not None and (own_evidence.stop_reason or not own_evidence.accepts(resp))):'),
    ('            if own_evidence is not None and own_evidence.stop_reason:\n                break',
     '            if own_evidence is not None and (own_evidence.stop_reason or own_evidence.interrupted):\n                break'),
    ('            return [], None, "ks_profile_changed"\n        if not collected:',
     """            return [], None, "ks_profile_changed"
        if own_evidence is not None and not collected:
            for row in await own_evidence.rendered(page,user_id):
                collected.setdefault(row["photo"]["id"],row)
            if own_evidence.stop_reason:
                return [], None, own_evidence.stop_reason
            if not own_evidence.on_own_page(page.url,user_id):
                return [], None, "ks_profile_changed"
            if not collected and own_evidence.interrupted:
                return [], None, "ks_feed_server"
        if not collected:"""),
)
EDITS["app/browser/ks_fetcher.py"]+=PROFILE_RECOVERY

# Append stages to permit exact upgrades from both 730 and 731.
PROFILE_SCOPE=(
    ("not own_evidence.accepts(resp)", "not own_evidence.accepts(resp,user_id)"),
    ('            if not collected and own_evidence.interrupted:',
     """            if not collected and own_evidence.business_error:
                return [], None, own_evidence.business_error
            if not collected and own_evidence.interrupted:"""),
)
EDITS["app/browser/ks_fetcher.py"]+=PROFILE_SCOPE


# Keep the existing profile reader and its 736 patch stage intact. Only a
# non-auth, non-rate-limited REST 109 can select the logged-in video manager.
EDITS["app/browser/hub_works.py"]+=(
    ('    open_url = ""\n    if platform == "xhs":',
     '    open_url = ""\n    original_uid = uid\n    if platform == "xhs":'),
    ('            norm = _norm_ks_work',
     """            if not items and err == "ks_rest_business:code=109":
                from mediahub.ks_creator_works import read_creator_works
                return await read_creator_works(mgr, identity, uid, original_uid)
            norm = _norm_ks_work"""),
)


# Append rather than rewriting the installed 737 stages. The original blobs
# are still validated on every upgrade, including Windows line endings.
PROFILE_ID_EDITS=(
    ('async def fetch_ks_creator_profile(mgr: BrowserManager, identity: Identity,\n                                   timeout_ms: int = 15000, block_media: bool = False',
     'async def fetch_ks_creator_profile(mgr: BrowserManager, identity: Identity,\n                                   timeout_ms: int = 15000, block_media: bool = False, *, profile_check=None'),
    ('                norm = _normalize_ks_creator_profile(cand)',
     '                if profile_check is not None and resp.status == 200:\n                    profile_check(url, payload)\n                norm = _normalize_ks_creator_profile(cand)'),
    ('        kind = own_evidence.kind(resp.url) if own_evidence is not None else None',
     """        kind = own_evidence.kind(resp.url) if own_evidence is not None else None
        if kind=="self":
            await own_evidence.observe_self(resp,user_id)
            return"""),
)
EDITS["app/browser/ks_fetcher.py"]+=PROFILE_ID_EDITS
HUB_ID_EDITS=(
    ('            items, _author, err = await fetch_ks_videos(mgr, identity, uid, known,',
     '            own_feed = ProfileFeed()\n            items, _author, err = await fetch_ks_videos(mgr, identity, uid, known,'),
    ('open_url=open_url, own_evidence=ProfileFeed())','open_url=open_url, own_evidence=own_feed)'),
    ('                return await read_creator_works(mgr, identity, uid, original_uid)',
     """                ids = own_feed.account_numbers
                if original_uid.isdecimal():
                    ids.add(original_uid)
                if own_feed.profile_conflict or len(ids)>1:
                    return [], "ks_manager_owner"
                return await read_creator_works(mgr, identity, uid, next(iter(ids),original_uid))"""),
)
EDITS["app/browser/hub_works.py"]+=HUB_ID_EDITS


# The profile page need not load the signed-in user's own profile. If
# account IDs remain unresolved, retain evidence from the normal home
# reader before upstream normalizes away the numeric userId.
WEB_SELF_EDITS=(
    ('async def fetch_ks_self_profile(mgr: BrowserManager, identity: Identity,\n                                timeout_ms: int = 15000, block_media: bool = False',
     'async def fetch_ks_self_profile(mgr: BrowserManager, identity: Identity,\n                                timeout_ms: int = 15000, block_media: bool = False, *, self_check=None'),
    ('            up, keys = _extract_rest_profile(payload or {})',
     """            if self_check is not None and isinstance(payload, dict):
                evidence, expected_uid = self_check
                await evidence.observe_self(resp, expected_uid, payload)
            up, keys = _extract_rest_profile(payload or {})"""),
    ('        if has_login_btn is True:\n            # uid/passToken',
     """        if (self_check is not None and has_login_btn is False and has_web_auth
                and cookies_checked_after and any(_is_ks_web_auth_cookie(c.get("name", "")) for c in web_cks0)):
            self_check[0].confirm_web_number(
                [str(c.get("value") or "") for c in web_cks0 if c.get("name")=="userId"],
                [str(c.get("value") or "") for c in web_cks_after if c.get("name")=="userId"])
        if has_login_btn is True:
            # uid/passToken"""),
)
EDITS["app/browser/ks_fetcher.py"]+=WEB_SELF_EDITS


# Only expose a stable numeric userId from a confirmed creator session.
# Existing callers do not receive any extra fields or account state.
CREATOR_SELF_EDITS=(
    ("block_media: bool = False, *, profile_check=None",
     "block_media: bool = False, *, profile_check=None, number_check=None"),
    ("        if has_login_btn is True:\n            result = {}\n            logged_out = True\n        elif cookies_checked and not has_cp_auth:",
     """        if (number_check is not None and has_login_btn is False and has_cp_auth
                and cookies_checked_after and any(_is_ks_creator_auth_cookie(c.get("name","")) for c in cp_cks0)):
            number_check([str(c.get("value") or "") for c in cp_cks0 if c.get("name")=="userId"],
                         [str(c.get("value") or "") for c in cp_cks_after if c.get("name")=="userId"])
        if has_login_btn is True:
            result = {}
            logged_out = True
        elif cookies_checked and not has_cp_auth:"""),
)
EDITS["app/browser/ks_fetcher.py"]+=CREATOR_SELF_EDITS


# Keep old stages reversible for in-place upgrades. Installed own-work
# readers return from the creator manager before any public UID check.
CREATOR_ONLY_HUB=(
    ("""    original_uid = uid
    if platform == "xhs":
        # 小红书:站内「我」入口拿真实主页链接(带 xsec_token);失败再退回 uid 直开
        open_url, self_uid = await _self_profile_link(mgr, identity, "xhs")
        uid = uid or self_uid
    elif platform == "kuaishou" and (not uid or uid.isdigit()):
        # 快手:header 抓链接不稳(实测 href='');/profile 只认真实 3x id(纯数字 userId 会 404)。
        # 改用可靠法 —— cookie 数字 userId 反查本人 3x id(与「刷新资料」同一套 fetch_ks_self_profile)
        try:
            prof, perr = await fetch_ks_self_profile(mgr, identity)
            if perr == "logged_out":
                return [], "logged_out:登录态失效,请重新登录"
            from mediahub.ks_work_feed import self_web_id
            uid = self_web_id(prof,uid) if not perr else ""
        except Exception as e:
            uid = ""
            _log.warning("快手本人主页 ID 未能确认")
""",
     """    if platform == "kuaishou":
        from mediahub.ks_creator_works import read_creator_works
        return await read_creator_works(mgr, identity, uid)
    if platform == "xhs":
        # 小红书:站内「我」入口拿真实主页链接(带 xsec_token);失败再退回 uid 直开
        open_url, self_uid = await _self_profile_link(mgr, identity, "xhs")
        uid = uid or self_uid
"""),
    ("""        elif platform == "kuaishou":
            from mediahub.ks_work_feed import ID_RE, ProfileFeed
            if not ID_RE.fullmatch(uid):
                return [], "missing_uid:未取得本人主页 ID，请刷新资料后重试"
            own_feed = ProfileFeed()
            items, _author, err = await fetch_ks_videos(mgr, identity, uid, known,
                                                        max_scrolls=max_scrolls,
                                                        open_url=open_url, own_evidence=own_feed)
            if not items and err == "ks_rest_business:code=109":
                from mediahub.ks_creator_works import read_creator_works
                ids = own_feed.account_numbers
                if original_uid.isdecimal():
                    ids.add(original_uid)
                if own_feed.profile_conflict or len(ids)>1:
                    return [], "ks_manager_owner"
                return await read_creator_works(mgr, identity, uid, next(iter(ids),original_uid))
            norm = _norm_ks_work
        else:
            items, _author, err = await fetch_videos(mgr, identity, uid, known,
                                                     max_scrolls=max_scrolls)
""",
     """        else:
            # Kuaishou own works already returned from the creator manager.
            items, _author, err = await fetch_videos(mgr, identity, uid, known,
                                                     max_scrolls=max_scrolls)
"""),
)
EDITS["app/browser/hub_works.py"]+=CREATOR_ONLY_HUB

# A manual account refresh and the background health worker must agree
# with the works reader about which service the account is logged into.
EDITS["app/services/account_profiles.py"]=(
    ("""        elif platform == "kuaishou":
            ks_has_read_state = bool(a0.storage_state) and has_required_auth_cookies(
                "kuaishou", state, scope="read"
            )
            ks_has_creator_state = bool(creator_state) and has_required_auth_cookies(
                "kuaishou", creator_state, scope="creator"
            )
            if not ks_has_read_state and ks_has_creator_state:
                u, err = await fetch_ks_creator_profile(app_runtime.browser, identity)
                if u:
                    if await _sync_browser_state(
                        "kuaishou", identity, state, creator_state,
                        scope="creator", note="快手创作者浏览器登录态已同步"
                    ):
                        cookie_refreshed = True
                        keepalive_note = "快手创作者登录态已同步（仅发布可用）"
                    else:
                        keepalive_note = "快手创作者登录态有效（仅发布可用；主站读取需主站扫码）"
            else:
                u, err = await fetch_ks_self_profile(app_runtime.browser, identity)
                if u and await _sync_browser_state(
                    "kuaishou", identity, state, creator_state,
                    scope="read", note="快手浏览器登录态已保活同步"
                ):
                    cookie_refreshed = True
                    keepalive_note = "快手登录态已同步"
                elif not u and err == "logged_out" and creator_state:
                    cu, cerr = await fetch_ks_creator_profile(app_runtime.browser, identity)
                    if cu:
                        u, err = cu, ""
                        if await _sync_browser_state(
                            "kuaishou", identity, state, creator_state,
                            scope="creator", note="快手创作者浏览器登录态已同步"
                        ):
                            cookie_refreshed = True
                            keepalive_note = "快手创作者登录态已同步（主站已过期）"
                        else:
                            keepalive_note = "快手创作者登录态有效（主站已过期；仅发布可用）"
                    elif cerr:
                        err = cerr
""",
     """        elif platform == "kuaishou":
            u, err = await fetch_ks_creator_profile(app_runtime.browser, identity)
            if u:
                if await _sync_browser_state(
                    "kuaishou", identity, state, creator_state,
                    scope="creator", note="快手创作者浏览器登录态已同步"
                ):
                    cookie_refreshed = True
                    keepalive_note = "快手创作者登录态已同步"
                else:
                    keepalive_note = "快手创作者登录态有效"
"""),
)
EDITS["app/engine/health_probes.py"]=(
    ("""                elif platform == "kuaishou":
                    ks_has_read_state = bool(state) and has_required_auth_cookies(
                        "kuaishou", state, scope="read"
                    )
                    ks_has_creator_state = bool(creator_state) and has_required_auth_cookies(
                        "kuaishou", creator_state, scope="creator"
                    )
                    if not ks_has_read_state and ks_has_creator_state:
                        u, err = await fetch_ks_creator_profile(self.browser, identity)
                        if u:
                            if await sync_browser(
                                aid, "kuaishou", identity, state,
                                expected_creator_state=creator_state,
                                scope="creator",
                                note="快手创作者浏览器登录态已保活同步",
                            ):
                                cookie_refreshed = True
                                keepalive_notes.append("快手创作者登录态已同步（仅发布可用）")
                            else:
                                keepalive_notes.append("快手创作者登录态有效（仅发布可用；主站读取需主站扫码）")
                    else:
                        u, err = await fetch_ks_self_profile(self.browser, identity)
                        if u:
                            if await sync_browser(
                                aid, "kuaishou", identity, state,
                                expected_creator_state=creator_state,
                                scope="read",
                                note="快手浏览器登录态已保活同步",
                            ):
                                cookie_refreshed = True
                                keepalive_notes.append("快手登录态已同步")
                        elif err == "logged_out" and creator_state:
                            cu, cerr = await fetch_ks_creator_profile(self.browser, identity)
                            if cu:
                                u, err = cu, ""
                                if await sync_browser(
                                    aid, "kuaishou", identity, state,
                                    expected_creator_state=creator_state,
                                    scope="creator",
                                    note="快手创作者浏览器登录态已保活同步",
                                ):
                                    cookie_refreshed = True
                                    keepalive_notes.append("快手创作者登录态已同步（主站已过期）")
                                else:
                                    keepalive_notes.append("快手创作者登录态有效（主站已过期；仅发布可用）")
                            elif cerr:
                                err = cerr

""",
     """                elif platform == "kuaishou":
                    u, err = await fetch_ks_creator_profile(self.browser, identity)
                    if u:
                        if await sync_browser(
                            aid, "kuaishou", identity, state,
                            expected_creator_state=creator_state,
                            scope="creator",
                            note="快手创作者浏览器登录态已保活同步",
                        ):
                            cookie_refreshed = True
                            keepalive_notes.append("快手创作者登录态已同步")
                        else:
                            keepalive_notes.append("快手创作者登录态有效")
"""),
)
