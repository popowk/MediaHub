"""Read the Douyin site's own interaction list in one disposable account tab."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import re
from urllib.parse import parse_qsl, urlsplit

from . import douyin_panel
from .interaction_probe import (MAX_BYTES, LIST_SCHEMAS, classify, douyin_description,
    douyin_events, douyin_shape, save_observation)

HOME="https://www.douyin.com/"
# The all-notifications first page is requested at most once, in the same
# temporary first-party tab. Leave session management to the browser.
FIRST_PAGE=("/aweme/v1/web/notice/?device_platform=webapp&aid=6383&channel=channel_pc_web"
            "&is_new_notice=1&is_mark_read=0&notice_group=700&count=20&min_time=0&max_time=0")
READ_LIST=r"""async path => {
 if (window!==top || location.origin!=="https://www.douyin.com" ||
     !["/","/recommend","/user/self"].includes(location.pathname))return -1;
 try {
  const response=await fetch(path,{method:"GET",mode:"same-origin",credentials:"same-origin",
    redirect:"error",cache:"no-store",signal:AbortSignal.timeout(4500)});
  // The bounded native response listener is the sole body reader.
  return response.status;
 } catch { return 0; }
}"""
READ_SOURCES=("page","supplement")
ISSUES={
    "bridge_failed":"抖音本机通知接口不可用或超时",
    "target_closed":"创建抖音通知页时浏览器已关闭",
    "page_load":"抖音临时通知页加载失败",
    "entry_missing":"未找到抖音网页顶部的通知入口",
    "count_only":"抖音本轮只返回了未读分组",
    "panel_only":"已读取抖音面板预览，缺少可核实的通知编号或时间",
    "detail_missing":"打开抖音通知后未收到明细",
    "supplement_failed":"抖音通知列表补读未收到有效响应",
    "list_timeout":"抖音网页已请求通知列表，但未及时返回",
    "list_invalid":"抖音通知列表响应格式无效",
    "list_oversized":"抖音通知列表超出读取上限",
    "platform_rejected":"抖音通知接口拒绝读取",
    "platform_http":"抖音通知接口返回错误",
    "login_missing":"抖音主站登录态不可用",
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
        if own and url.path.startswith("/aweme/"):
            if req.resource_type not in ("fetch","xhr") and req.method!="OPTIONS":
                return False
            # A GET can also acknowledge notifications. Examine *all* flag
            # occurrences, including encoded names and conflicting duplicates.
            for key,value in parse_qsl(url.query,keep_blank_values=True,max_num_fields=150):
                if key.lower() in ("is_mark_read","mark_read","mark_as_read","is_read") and value!="0":
                    return False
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
        evidence={}
        result=await _read(page,path,account,allowed,session,evidence)
        return {**result,**evidence}
    finally:
        # Close before detaching the tab-only network guard.
        with suppress(Exception):
            await page.close()
        if session is not None:
            with suppress(Exception):
                await session.detach()
        douyin_panel.AUTO_PAGES.discard(id(page))


async def _read(page,path,account,allowed,session,evidence):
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
            if req.method=="GET" and classify("douyin",req.url)=="notifications":
                if req.frame!=page.main_frame:
                    await route.abort()
                    return
                evidence.setdefault("douyin_read_source","page")
            await route.fallback()
        else:
            await route.abort()

    async def read(response):
        try:
            size=await response.header_value("content-length")
            if size and size.isdecimal() and int(size)>MAX_BYTES:
                seen.add("oversized")
                return
            raw=await asyncio.wait_for(response.body(),timeout=3)
            if len(raw)>MAX_BYTES:
                seen.add("oversized")
                return
            if not ready() or not douyin_panel.page_ok(page.url):
                return
            payload=json.loads(raw)
            schema,count,rows=douyin_description(payload)
            if schema=="rejected" or (isinstance(payload,dict) and str(payload.get("status_code",0))!="0"):
                stop.update(outcome("guarded","platform_rejected"))
                return
            events=douyin_events(rows)
            if not save_observation(path,"douyin",account,"notifications",200,schema,count,
                                    events,douyin_shape(payload),require_douyin_auto=True):
                stop.update(outcome("browser_error","write_failed"))
                return
            if schema in LIST_SCHEMAS:
                seen.add("rows" if rows else "empty")
            else:
                seen.add("invalid")
            ids.update(row[0] for row in events)
            categories.update(row[1] for row in events)
        except asyncio.TimeoutError:
            seen.add("timeout")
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

    async def login_prompt():
        return await page.get_by_text(re.compile(
            r"^(?:请完成安全验证|请完成下方验证|扫码登录|登录后查看消息|登录后查看通知)$")).first.is_visible()

    def awaiting_list():
        return not detail.is_set() and not pending and "douyin_read_source" not in evidence

    async def supplement():
        # Only after the toolbar was seen or the page supplied a count.
        # No extra request for an empty, rejected or still-running native list.
        if not ready() or not awaiting_list():
            return
        if not douyin_panel.page_ok(page.url) or await login_prompt():
            stop.update(outcome("auth_required","verification"))
            return
        if not ready() or not awaiting_list():
            return
        evidence["douyin_read_source"]="supplement"
        try:
            status=await asyncio.wait_for(page.evaluate(READ_LIST,FIRST_PAGE),timeout=5)
        except Exception:
            status=0
        if status==-1:
            stop.update(outcome("auth_required","verification"))
        elif type(status) is int and status>0:
            check(status)
            if status==200 and ready():
                await settle(1.0)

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
            if await login_prompt():
                return outcome("auth_required","verification")
            if not awaiting_list():
                break
            entry=await control(page,"通知")
            if entry:
                break
            await asyncio.sleep(.35)
        if entry and ready() and awaiting_list():
            await entry.hover(timeout=1400)
            await settle(1.4)
            # Some layouts open on hover. Do not close an already open panel.
            if ready() and awaiting_list() and not await page.get_by_text("互动消息",exact=True).first.is_visible():
                if await entry.evaluate(CONTROL,"通知") and ready() and awaiting_list():
                    await entry.click(timeout=1400)
                    await settle(1.2)
        if ready() and awaiting_list():
            tab=await control(page,"互动消息")
            if tab and await tab.get_attribute("aria-selected")!="true" and ready() and awaiting_list():
                await tab.click(timeout=1300)
                await settle(1.5)
        if not detail.is_set() and ready():
            if "douyin_read_source" in evidence:
                await settle(2.5)
            elif entry or "count" in seen:
                await supplement()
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
        if seen.intersection({"empty","rows","invalid","oversized","timeout"})=={"empty"}:
            return outcome("ok",categories=1,verified_rows=0)
        if "oversized" in seen:
            return outcome("no_detail","list_oversized")
        if "timeout" in seen:
            return outcome("no_detail","list_timeout")
        if "invalid" in seen:
            return outcome("no_detail","list_invalid")
        if "rows" in seen or detail.is_set():
            return outcome("no_detail","schema_unknown")
        if "douyin_read_source" in evidence:
            return outcome("no_detail","supplement_failed" if evidence["douyin_read_source"]=="supplement" else "list_timeout")
        return outcome("selector_missing","entry_missing")
    finally:
        page.remove_listener("response",response_received)
        for task in tuple(pending):
            task.cancel()
        await asyncio.gather(*pending,return_exceptions=True)
