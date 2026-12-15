"""Verify video-channel comment response identity and success before accepting rows.

The native browser is the only source of responses. No new requests, guessed
endpoints, raw payload logs, or writes are introduced by this compatibility patch.
"""
from __future__ import annotations
import json
from urllib.parse import urlsplit, parse_qs
from .source_patch import transform_staged, source_file, replace_source

PATH="app/browser/channels_fetcher.py"
SHA="efad65040b8cd68f5206fbffe66e6702c6470b54"
ROW_KEYS=("commentInfo","comment_info","comment","comments","commentList",
          "comment_list","list","root_comments")
OBJECT_KEYS=("objectId","exportId","object_id","export_id")
CHILD_KEYS=("levelTwoComment","replyList","subComments","children")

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

class CommentCapture:
    def __init__(self, object_id):
        self.object_id=scalar(object_id)
        self.rows={}
        self.seen=0
        self.verified=0
        self.unscoped=0
        self.invalid=0
        self.rejected=0
        self.overflow=False
        self.hard_error=""

    @staticmethod
    def matches(url):
        try:
            parsed=urlsplit(url)
            return (parsed.scheme=="https" and parsed.hostname=="channels.weixin.qq.com"
                    and ("mmfinderassistant-bin/comment/" in parsed.path
                         or parsed.path.endswith("/pc_findergetcommentlist")))
        except (ValueError,TypeError):
            return False

    def ingest(self,url,status,body,payload):
        if not self.matches(url):
            return
        self.seen+=1
        if status!=200:
            self.rejected+=1
            if status in (401,403,429,461,471):
                self.hard_error="logged_out:视频号评论接口认证失败" if status==401 else "risk_http:视频号评论接口受限"
            return
        if not isinstance(payload,dict):
            self.invalid+=1
            return
        data=payload.get("data")
        envelope=data if isinstance(data,dict) else payload
        for obj in (payload,envelope):
            if obj.get("success") is False or any(
                key in obj and obj[key] not in (0,"0",None,"") for key in ("errCode","err_code","errcode")):
                self.rejected+=1
                return
        raw=next((envelope[k] for k in ROW_KEYS if isinstance(envelope.get(k),list)),None)
        if raw is None or any(not isinstance(row,dict) for row in raw):
            self.invalid+=1
            return
        target={self.object_id} if self.object_id else set()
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
            clean=dict(row)
            for key in CHILD_KEYS:
                children=clean.get(key)
                if isinstance(children,list):
                    clean[key]=[child for child in children if isinstance(child,dict)
                                and (not ids(child) or ids(child)==target)]
            if len(self.rows)>=1000 and cid not in self.rows:
                self.overflow=True
                continue
            self.rows[cid]=clean
            accepted+=1
        if accepted:
            self.verified+=1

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
        return "未拦截到评论响应(若需采集公开作品评论及全量二级回复，请连接桌面微信 Finder CDP 协议通道)"

    def summary(self):
        return {"responses":self.seen,"verified":self.verified,"unscoped":self.unscoped,
                "invalid":self.invalid,"rejected":self.rejected,"rows":len(self.rows),
                "overflow":self.overflow,"restricted":bool(self.hard_error)}

EDITS=(( "    collected: Dict[str, dict] = {}\n    error = \"\"\n    api_seen: list = []\n    comment_resp_seen = 0\n    target_closed = False\n    page = await mgr.new_page(identity, block_media)\n\n    async def on_response(resp):\n        nonlocal comment_resp_seen\n        url = resp.url\n        _record_api_seen(api_seen, url, resp.status)\n        if COMMENT_API not in url and FINDER_COMMENT_API not in url:\n            return\n        comment_resp_seen += 1\n        try:\n            data = await resp.json()\n        except Exception:\n            return\n        for c in _dig_comments(data):\n            if not isinstance(c, dict):\n                continue\n            row_oid = str(_rf(c, \"objectId\", \"exportId\", default=\"\") or \"\")\n            if row_oid and object_id and row_oid != str(object_id):\n                continue\n            cid = str(_rf(c, \"commentId\", \"comment_id\", \"id\", default=\"\") or \"\")\n            if cid:\n                collected[cid] = c\n\n    page.on(\"response\", on_response)\n    try:\n        candidate_urls = (\n            f\"{COMMENT_MGMT_URL}?objectId={object_id}\",\n            f\"{POST_LIST_URL}?objectId={object_id}\",\n        )\n        for nav_url in candidate_urls:\n            await page.goto(nav_url, wait_until=\"domcontentloaded\", timeout=30000)\n            await human_wait(page, settle_ms)\n            if _is_login_url(page.url):\n                error = \"logged_out:视频号登录态已失效,请重新登录\"\n                break\n            if not collected:\n                await _click_in_frames(page, _OPEN_COMMENT_DRAWER_SEL, timeout=2500)\n                await human_wait(page, settle_ms)\n            stagnant = 0\n            for _ in range(max_scrolls):\n                before = len(collected)\n                await _scroll_all_frames(page, 3000)\n                await human_wait(page, settle_ms)\n                if len(collected) == before:\n                    stagnant += 1\n                    if stagnant >= 2:\n                        break\n                else:\n                    stagnant = 0\n            if collected:\n                break\n    except Exception as e:\n        error = f\"打开评论页失败: {e!r}\"\n        target_closed = _is_target_closed_error(e)\n    finally:\n        with suppress(Exception):\n            page.remove_listener(\"response\", on_response)\n        await _close_channels_page(mgr, identity, page)\n        if target_closed:\n            closer = getattr(mgr, \"close_context\", None)\n            if callable(closer):\n                with suppress(Exception):\n                    await closer(identity.key)\n\n    if not collected and not error and comment_resp_seen == 0:\n        error = \"未拦截到评论响应(若需采集公开作品评论及全量二级回复，请连接桌面微信 Finder CDP 协议通道)\"\n        _log.debug(\"视频号评论未命中 object_id=%s api_seen(%d)=%s\", object_id, len(api_seen), api_seen[:40])\n    new = [c for cid, c in collected.items() if cid not in known_cids]\n    return new, error", "    from mediahub.channels_comment_patch import CommentCapture\n    from urllib.parse import urlencode\n    capture = CommentCapture(object_id)\n    error = \"\"\n    target_closed = False\n    page = await mgr.new_page(identity, block_media)\n    pending = set()\n\n    async def read_response(resp):\n        try:\n            payload = await resp.json() if resp.status == 200 else None\n        except Exception:\n            payload = None\n        try:\n            body = resp.request.post_data\n        except Exception:\n            body = None\n        capture.ingest(resp.url, resp.status, body, payload)\n\n    def on_response(resp):\n        if not capture.matches(resp.url):\n            return\n        if len(pending) >= 32:\n            capture.overflow = True\n            return\n        task = asyncio.create_task(read_response(resp))\n        pending.add(task)\n        task.add_done_callback(pending.discard)\n\n    async def drain():\n        if pending:\n            done, waiting = await asyncio.wait(tuple(pending), timeout=3)\n            for task in done:\n                with suppress(Exception):\n                    task.result()\n            for task in waiting:\n                task.cancel()\n            if waiting:\n                capture.overflow = True\n                await asyncio.gather(*waiting, return_exceptions=True)\n\n    page.on(\"response\", on_response)\n    try:\n        # Open only known native views. A query parameter alone does not prove\n        # the UI honored the selected work; each response must prove scope.\n        query = urlencode({\"objectId\": str(object_id)})\n        for route in (COMMENT_MGMT_URL, *POST_LIST_URLS):\n            await page.goto(f\"{route}?{query}\", wait_until=\"domcontentloaded\", timeout=30000)\n            await human_wait(page, settle_ms)\n            await drain()\n            if _is_login_url(page.url):\n                error = \"logged_out:视频号登录态已失效,请重新登录\"\n                break\n            if capture.hard_error:\n                break\n            # Do not click an unscoped first comment button on a list of works.\n            # Keep navigation read-only until the correct work is established.\n            if route != COMMENT_MGMT_URL and not capture.verified:\n                continue\n            stagnant = 0\n            for _ in range(min(max_scrolls, 6)):\n                before = len(capture.rows)\n                await _scroll_all_frames(page, 3000)\n                await human_wait(page, settle_ms)\n                await drain()\n                if capture.hard_error:\n                    break\n                if len(capture.rows) == before:\n                    stagnant += 1\n                    if stagnant >= 2:\n                        break\n                else:\n                    stagnant = 0\n            if capture.verified or capture.hard_error:\n                break\n    except Exception as e:\n        error = f\"打开评论页失败: {type(e).__name__}\"\n        target_closed = _is_target_closed_error(e)\n    finally:\n        with suppress(Exception):\n            page.remove_listener(\"response\", on_response)\n        await drain()\n        await _close_channels_page(mgr, identity, page)\n        if target_closed:\n            closer = getattr(mgr, \"close_context\", None)\n            if callable(closer):\n                with suppress(Exception):\n                    await closer(identity.key)\n\n    if not error:\n        error = capture.error()\n    _log.info(\"视频号评论读取诊断 %s\", capture.summary())\n    new = [c for cid, c in capture.rows.items() if cid not in known_cids]\n    return new, error" ),)

def transform(raw):
    return transform_staged(raw,SHA,(EDITS,),PATH)

def repair(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    return replace_source(target,raw,changed) if changed is not None else status
