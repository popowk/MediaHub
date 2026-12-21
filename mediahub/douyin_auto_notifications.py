"""Read the Douyin site's own interaction list in one disposable account tab."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import re
from urllib.parse import urlsplit

from . import douyin_panel
from .interaction_probe import (MAX_BYTES, LIST_SCHEMAS, classify, douyin_description,
    douyin_events, douyin_shape, save_observation)

HOME="https://www.douyin.com/"
ISSUES={
    "entry_missing":"未找到抖音网页顶部的通知入口",
    "count_only":"抖音本轮只返回了未读分组",
    "panel_only":"已读取抖音面板预览，缺少可核实的通知编号或时间",
    "detail_missing":"打开抖音通知后未收到明细",
    "schema_unknown":"抖音通知列表有内容，尚未识别到独立消息",
    "isolation":"未确认抖音临时页的只读隔离",
    "verification":"抖音账号需要手动验证",
}

def read_request_ok(req):
    """No write verbs, media playback, mark-read, tracking or arbitrary APIs."""
    try:
        url=urlsplit(req.url)
        if req.method not in ("GET","HEAD","OPTIONS") or url.scheme!="https" or url.username is not None or url.port not in (None,443):
            return False
        own=url.netloc=="www.douyin.com"
        if req.resource_type=="document":
            return own and req.method=="GET" and url.path in ("/","/recommend","/user/self")
        if req.resource_type in ("fetch","xhr") or req.method=="OPTIONS":
            return own and (bool(classify("douyin",req.url)) or url.path in (
                "/aweme/v1/web/user/profile/self/","/aweme/v1/web/user/profile/other/",
                "/aweme/v1/web/user/self/","/aweme/v1/web/user/info/"))
        return req.resource_type in ("script","stylesheet","font","image") and (
            own or (url.hostname or "").endswith((".douyinpic.com",".douyinstatic.com",
                ".douyincdn.com",".byteimg.com",".bytedance.com",".bytegoofy.com",
                ".bytedancecdn.com",".bytescm.com",".douyin.com",".bytetos.com")))
    except (ValueError,AttributeError,TypeError):
        return False


# Match only a single visible notification control in the desktop toolbar.
# Never click rows, conversations, user posts, clear/read-all controls or links.
CONTROL=r"""(n, label) => {
 if (location.origin!=="https://www.douyin.com" || window!==top ||
     n.closest('a[href],input,textarea,form,[contenteditable=true],article,main,li[role=listitem],[hidden],[aria-hidden=true]')) return false;
 const r=n.getBoundingClientRect();
 if(!r.width||!r.height||r.width>220||r.height>110||r.top<0||r.right>innerWidth+1||
    r.top>(label==="互动消息"?260:130))return false;
 const text=(n.innerText||n.getAttribute("aria-label")||n.title||"").trim().replace(/\s*\d+\+?$/u,"");
 if(text!==label)return false;
 if(label==="互动消息")return !!n.closest('[role=tab],button,[role=button],[role=tablist]');
 return !!n.closest('header,nav,[role=banner],[role=navigation],[data-e2e*="notice"],[data-e2e*="notification"]')
     || (r.left>innerWidth*0.5 && r.top<95);
}"""


async def control(page,label):
    pattern=re.compile("^"+label+r"(?:\s*\d+\+?)?$")
    for locator in (page.get_by_text(pattern),page.get_by_role("button",name=pattern)):
        if not 1<=await locator.count()<=8:
            continue
        matches=[]
        for item in await locator.element_handles():
            if await item.is_visible() and await item.evaluate(CONTROL,label):
                matches.append(item)
        if matches:
            return matches[0] if len(matches)==1 else None


def outcome(state,reason="",**fields):
    return {"state":state,"categories":0,**({"reason":reason} if reason else {}),**fields}


async def collect_page(page,path,account,allowed):
    if not allowed():
        return outcome("disabled")
    if page.url!="about:blank":
        return outcome("unsupported","isolation")
    session=None
    douyin_panel.AUTO_PAGES.add(id(page))
    try:
        try:
            session=await page.context.new_cdp_session(page)
            await session.send("Network.enable")
            ack=await session.send("Network.setBypassServiceWorker",{"bypass":True})
        except Exception:
            return outcome("unsupported","isolation")
        if ack!={} or page.url!="about:blank":
            return outcome("unsupported","isolation")
        if not callable(getattr(page,"route_web_socket",None)):
            return outcome("unsupported","isolation")
        async def close_socket(ws):
            await ws.close()
        await page.route_web_socket("**/*",close_socket)
        return await _read(page,path,account,allowed,session)
    finally:
        # Close before detaching the tab-only network guard.
        with suppress(Exception):
            await page.close()
        if session is not None:
            with suppress(Exception):
                await session.detach()
        douyin_panel.AUTO_PAGES.discard(id(page))


async def _read(page,path,account,allowed,session):
    stop={}
    pending=set()
    detail=asyncio.Event()
    ids=set()
    seen=set()
    categories=set()

    def lost(*_):
        if not stop:
            stop.update(outcome("unsupported","isolation"))
    session.on("close",lost)

    def ready():
        if not stop and not allowed():
            stop.update(outcome("disabled"))
        return not stop

    def check(status):
        if type(status) is int and 400<=status<=599 and not stop:
            stop.update(outcome("auth_required" if status==401 else "guarded",
                                "platform_http",blocked_status=status))

    async def gate(route):
        req=route.request
        if req.resource_type=="document" and req.frame!=page.main_frame:
            await route.abort()
            return
        if req.resource_type=="document" and not read_request_ok(req) and not stop:
            stop.update(outcome("auth_required","verification"))
        if not stop and read_request_ok(req) and (req.resource_type in ("script","stylesheet","font","image") or ready()):
            await route.fallback()
        else:
            await route.abort()

    async def read(response):
        try:
            size=await response.header_value("content-length")
            if size and size.isdecimal() and int(size)>MAX_BYTES:
                return
            raw=await asyncio.wait_for(response.body(),timeout=3)
            if len(raw)>MAX_BYTES or not ready() or not douyin_panel.page_ok(page.url):
                return
            payload=json.loads(raw)
            schema,count,rows=douyin_description(payload)
            if schema=="rejected":
                stop.update(outcome("guarded","platform_rejected"))
                return
            events=douyin_events(rows)
            if not save_observation(path,"douyin",account,"notifications",200,schema,count,
                                    events,douyin_shape(payload),require_douyin_auto=True):
                stop.update(outcome("browser_error","write_failed"))
                return
            if schema in LIST_SCHEMAS:
                seen.add("rows" if rows else "empty")
            ids.update(row[0] for row in events)
            categories.update(row[1] for row in events)
        except Exception:
            seen.add("invalid")
        finally:
            detail.set()

    def response_received(response):
        try:
            req=response.request
            if stop or req.method!="GET" or req.frame!=page.main_frame:
                return
            category=classify("douyin",response.url)
            if not category:
                return
            if response.from_service_worker:
                lost()
                return
            check(response.status)
            if response.status!=200 or stop:
                return
            if category=="unread_count":
                seen.add("count")
            elif category=="notifications" and len(pending)<4:
                task=asyncio.create_task(read(response))
                pending.add(task)
                task.add_done_callback(pending.discard)
        except Exception:
            return

    async def settle(seconds):
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(detail.wait(),timeout=seconds)

    await page.route("**/*",gate)
    page.on("response",response_received)
    try:
        if not ready():
            return stop
        try:
            doc=await page.goto(HOME,wait_until="domcontentloaded",timeout=10000)
            check(getattr(doc,"status",None))
        except Exception:
            return stop or outcome("browser_error","page_load")
        entry=None
        for _ in range(12):
            if not ready():
                return stop
            if not douyin_panel.page_ok(page.url):
                return outcome("auth_required","verification")
            if await page.get_by_text(re.compile(r"^(?:请完成安全验证|请完成下方验证|扫码登录|登录后查看消息)$")).first.is_visible():
                return outcome("auth_required","verification")
            if detail.is_set():
                break
            entry=await control(page,"通知")
            if entry:
                break
            await asyncio.sleep(.35)
        if entry and ready() and not detail.is_set():
            await entry.hover(timeout=1400)
            await settle(1.4)
            # Some layouts open on hover. Do not close an already open panel.
            if ready() and not detail.is_set() and not await page.get_by_text("互动消息",exact=True).first.is_visible():
                if await entry.evaluate(CONTROL,"通知") and ready():
                    await entry.click(timeout=1400)
                    await settle(1.2)
        if ready() and not detail.is_set():
            tab=await control(page,"互动消息")
            if tab and await tab.get_attribute("aria-selected")!="true" and ready():
                await tab.click(timeout=1300)
                await settle(1.5)
        if pending:
            await asyncio.wait(tuple(pending),timeout=3)
        if not ready():
            return stop
        if ids:
            return outcome("ok",categories=len(categories),verified_rows=len(ids))
        if douyin_panel.page_ok(page.url) and ready():
            panel=await page.evaluate(douyin_panel.SCRIPT)
            rows=douyin_panel.sanitize(panel.get("rows"))
            if rows and ready():
                douyin_panel.store(path,account,"rows",rows,require_auto=True)
                return outcome("partial","panel_only",panel_rows=len(rows))
        if "empty" in seen and "rows" not in seen:
            return outcome("ok",categories=1,verified_rows=0)
        if "rows" in seen or detail.is_set():
            return outcome("no_detail","schema_unknown")
        if "count" in seen:
            return outcome("no_detail","count_only")
        return outcome("no_detail","detail_missing") if entry else outcome("selector_missing","entry_missing")
    finally:
        page.remove_listener("response",response_received)
        for task in tuple(pending):
            task.cancel()
        await asyncio.gather(*pending,return_exceptions=True)
