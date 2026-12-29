"""XHS notification reads and the shared, account-scoped notification scheduler."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, closing, suppress
from datetime import datetime, timezone
import math
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .xhs_worker_scope import HOME, COVERED, CHANGED, UNKNOWN, WorkerScopeGuard, live_workers
from .diagnostics import task_detail
from .interaction_probe import classify, notification_page, page_kind, describe, xhs_events, save_observation, MAX_BYTES, XHS_AUTOMATED_PAGES, XHS_STATE_JS
from .source_patch import blob_sha, source_file, replace_source, transform_staged

ROUTE="/api/mediahub/xhs-notification-read"
DOUYIN_ROUTE="/api/mediahub/douyin-notification-read"
TOKEN_ENV="MEDIAHUB_XHS_AUTO_TOKEN"
TOKEN_HEADER="X-MediaHub-XHS-Auto"
INTERVAL=300
ACTIVE_INTERVAL=180
ACTIVE_WINDOW=600
READ_GUARD=1800
# These retries only revisit the local preflight/lease. They do not shorten
# the interval between actual platform reads or override an upstream deadline.
LOCAL_RECHECK=60
# Queueing behind an account or shared network lease isn't a page read.
QUEUE_SECONDS=10
BRIDGE_SECONDS=65
PACING_SIGNALS={"kind_gap","operation_pacing"}
# These are local preflight denials, not network responses. Only a
# platform-supplied future deadline can schedule the next light preflight.
RECOVERY_SIGNALS={"cooldown","probe_gap"}
LABELS={"mentions":("评论和@","评论和＠","评论和@消息"),
        "likes":("赞和收藏","赞与收藏"),"connections":("新增关注","新增粉丝")}
OUTCOMES={"ok","partial","selector_missing","no_detail","auth_required","manual_window","guarded","unsupported","disabled","browser_error"}
PATH="app/api/account_browser.py"
SHA="f8b29664710569963bbda2aa9a0acb9d5005c383"

# All user-visible detail is selected from fixed labels. Neither WebView
# errors nor response text, hostnames or worker URLs belong in exported logs.
AUTO_ISSUES={
    "bridge_forbidden":"本机自动接收接口拒绝请求（403）",
    "bridge_missing":"本机自动接收接口未加载（404）",
    "bridge_http":"本机自动接收接口请求失败",
    "bridge_failed":"本机自动接收接口不可用或超时",
    "bridge_invalid":"本机自动接收接口返回格式异常",
    "runtime_unavailable":"本机账号浏览器或调度器未就绪",
    "service_worker_unknown":"通知页后台控制状态无法确认，已暂停",
    "service_worker_origin":"旧版本仅确认主站有后台程序，未核实通知页范围",
    "service_worker_scope_match":"网站后台程序覆盖通知页，仅保留被动接收",
    "service_worker_scope_unknown":"无法确认通知页的后台控制范围，已暂停自动读取",
    "service_worker_changed":"本轮读取期间后台控制状态发生变化，已停止",
    "login_missing":"小红书主站登录态不可用",
    "auth_route":"通知页要求重新登录或验证",
    "platform_http":"平台拒绝自动读取通知",
    "platform_rejected":"通知接口返回失败",
    "preflight":"账号暂缓读取，原因未确认",
    "account_guard":"未取得账号读取权限",
    "browser_context":"账号浏览器环境不可用",
    "page_create":"临时通知页创建失败",
    "page_load":"临时通知页加载失败",
    "page_changed":"临时通知页已离开通知地址",
    "read_failed":"通知明细未能读取",
    "schema_unknown":"通知接口未返回可识别的明细",
    "write_failed":"自动接收已识别明细，写入未确认",
    "refresh_unconfirmed":"仅确认到页面快照，尚未确认全部分类的新明细响应",
    "partial_tabs":"自动接收仅确认部分分类，未识别全部分类入口",
}


def enabled(path,platform="xhs"):
    if not path:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            if platform=="douyin":
                return db.execute("SELECT enabled,douyin_auto FROM interaction_config WHERE id=1").fetchone()==(1,1)
            return platform=="xhs" and db.execute("SELECT enabled,xhs_auto FROM interaction_config WHERE id=1").fetchone()==(1,1)
    except (OSError,ValueError,sqlite3.Error):
        return False

def token_matches(value):
    expected=os.environ.get(TOKEN_ENV,"")
    return (isinstance(value,str) and re.fullmatch(r"[a-f0-9]{64}",expected)
            and re.fullmatch(r"[a-f0-9]{64}",value) and hmac.compare_digest(expected,value))

def is_login_check(u):
    return (u.scheme=="https" and u.netloc in ("www.xiaohongshu.com","edith.xiaohongshu.com")
            and u.path=="/api/sns/web/v2/user/me")


def read_request_ok(request):
    # No POST/PUT/DELETE, beacons, unknown APIs, or arbitrary navigations.
    try:
        u=urlsplit(request.url)
        if request.method not in ("GET","HEAD","OPTIONS") or u.scheme!="https" or u.username or u.password or u.port not in (None,443):
            return False
        host=u.hostname or ""
        kind=request.resource_type
        if kind=="document":
            return request.method=="GET" and notification_page(request.url)
        known_api=classify("xhs",request.url) is not None or is_login_check(u)
        if request.method=="OPTIONS" or kind in ("fetch","xhr"):
            return known_api and request.method in ("GET","OPTIONS")
        return kind in ("script","stylesheet","font","image") and (
            host in ("www.xiaohongshu.com","static.xiaohongshu.com","fe.xiaohongshu.com")
            or host.endswith(".xhscdn.com"))
    except (AttributeError,TypeError,ValueError):
        return False

def badge_pattern(labels):
    # The first-party tab's accessible name may include an unread badge.
    # Anchor to the complete label; never match a substring in a message.
    names="|".join(re.escape(label) for label in labels)
    return re.compile(r"^(?:"+names+r")\s*(?:[0-9]{1,5}\+?)?$")


# Some first-party pages style a sibling group as tabs without assigning
# ARIA roles. A free-standing matching message is *not* a tab: require
# three visible and distinct adjacent labels in a tab-labelled container.
# Never return page text to the app or use a synthetic DOM click.
VISUAL_TAB_CHECK=r"""(leaf,labels)=>{
 const norm=v=>(v||"").trim().replace(/\s*[0-9]{1,5}\+?$/,"").trim();
 const shown=e=>e.getClientRects().length>0&&getComputedStyle(e).visibility==="visible";
 const blocked='a, input, textarea, select, form, [contenteditable="true"], [role="link"]';
 if(!shown(leaf)||leaf.closest(blocked))return false;
 function tabGroup(el){
  return el.matches('[role="tablist"]')||Array.from(el.classList).some(c=>
   /(?:^|[-_])tabs?(?:$|[-_])/i.test(c)||/^(?:tabs?)(?:List|Group|Nav|Container)$/.test(c));
 }
 for(let child=leaf,k=0;k<4&&child.parentElement;k++,child=child.parentElement){
  const group=child.parentElement;
  if(!tabGroup(group)||group.children.length>8||group.closest(blocked))continue;
  const items=Array.from(group.children).filter(e=>shown(e)&&e.textContent.trim());
  if(items.length!==3||!items.includes(child))continue;
  const indices=items.map(e=>{
   if(e.matches(blocked)||e.querySelector(blocked))return -1;
   return labels.findIndex(aliases=>aliases.includes(norm(e.textContent)));
  });
  if(indices.every(k=>k>=0)&&new Set(indices).size===3)return true;
 }
 return false;
}"""


async def find_label(page,labels):
    found=[]
    # Prefer the site’s exact accessible controls; never use substring matches.
    pattern=badge_pattern(labels)
    for kind in ("tab","button"):
        candidate=page.get_by_role(kind,name=pattern)
        count=await candidate.count()
        if count>1:
            return None
        if count==1 and await candidate.is_visible():
            found.append(candidate)
    if found:
        return found[0] if len(found)==1 else None
    group=page.get_by_role("tablist")
    groups=await group.count()
    if groups==1 and await group.is_visible():
        candidate=group.get_by_text(pattern)
        if await candidate.count()==1 and await candidate.is_visible():
            return candidate
    if groups:
        return None
    # Preserve the fail-closed behavior of backends without text locators.
    locate=getattr(page,"get_by_text",None)
    if locate is None:
        return None
    candidate=locate(pattern)
    if await candidate.count()==1 and await candidate.is_visible():
        try:
            verified=await asyncio.wait_for(candidate.evaluate(VISUAL_TAB_CHECK,list(LABELS.values()),timeout=500),timeout=.65)
        except Exception:
            return None
        if verified is True:
            return candidate
    return None


async def collect_page(page,path,account,allowed,*,private_tab=False):
    if not allowed():
        return {"state":"disabled","categories":0}
    guard=WorkerScopeGuard(page.context)
    try:
        await guard.prepare(page.main_frame)
        # A worker can first register during navigation, after the inventory.
        if private_tab and allowed():
            await guard.isolate_blank_tab(page)
        result=await _collect_guarded_page(page,path,account,allowed,guard)
        if guard.disjoint and not guard.network_only and not result.get("reason","").startswith("service_worker"):
            result["worker_scope"]="disjoint"
        return result
    finally:
        await guard.close()


async def _collect_guarded_page(page,path,account,allowed,guard):
    observed=set()
    http_categories=set()
    attempted=set()
    snapshots=set()
    verified_ids=set()
    tasks={}
    response_grace=1.5
    stop={}
    read_problem=""

    def result(state,reason=""):
        return {"state":state,"categories":len(observed),
                **({"reason":reason} if reason else {}),
                **({"verified_rows":len(verified_ids)} if verified_ids else {}),
                **({"snapshot_categories":len(snapshots),"http_categories":len(http_categories)} if snapshots else {})}

    def ready():
        if stop:
            return False
        if not allowed():
            stop.update(result("disabled"))
        elif reason:=guard.block():
            stop.update(result("unsupported",reason))
        return not stop

    def at_notification():
        if not ready():
            return False
        if not notification_page(page.url):
            if page_kind(page.url)=="auth_route":
                stop.update(result("auth_required","auth_route"))
            else:
                stop.update(result("browser_error","page_changed"))
        return not stop

    def check_status(status):
        if type(status) is int and 400<=status<=599 and not stop:
            stop.update(result("auth_required" if status==401 else "guarded","platform_http"),
                        blocked_status=status)

    async def gate(route):
        if route.request.resource_type=="document" and page_kind(route.request.url)=="auth_route" and not stop:
            stop.update(result("auth_required","auth_route"))
        if not ready() or not read_request_ok(route.request):
            await route.abort()
        else:
            await route.continue_()

    def persist(category,rows,status=None,schema=None,count=None):
        nonlocal read_problem
        if not at_notification():
            return
        if save_observation(path,"xhs",account,category,status,schema,count,rows,require_xhs_auto=True):
            observed.add(category)
            verified_ids.update(row[0] for row in rows)
            if status is None:
                snapshots.add(category)
            else:
                http_categories.add(category)
        else:
            read_problem="write_failed"

    async def read(response,category):
        nonlocal read_problem
        try:
            size=await asyncio.wait_for(response.header_value("content-length"),timeout=2)
            if size and size.isdecimal() and int(size)>MAX_BYTES:
                read_problem="read_failed"
                return
            raw=await asyncio.wait_for(response.body(),timeout=3)
            if len(raw)>MAX_BYTES or not ready():
                return
            payload=json.loads(raw)
            schema,count=describe(payload)
            if schema=="rejected":
                stop.update(result("guarded","platform_rejected"))
                return
            if category=="login":
                data=payload.get("data") if isinstance(payload,dict) else None
                if isinstance(data,dict) and data.get("guest") is True:
                    stop.update(result("auth_required","login_missing"))
                return
            if schema not in ("messageList","message_list") or count is None:
                read_problem="schema_unknown"
                return
            rows=xhs_events(category,payload)
            if count and not rows and not getattr(rows,"deleted",()):
                read_problem="schema_unknown"
                return
            persist(category,rows,200,schema,count)
        except Exception:
            read_problem="read_failed"

    def receive(response):
        nonlocal read_problem
        try:
            if stop or response.request.method!="GET" or response.request.frame!=page.main_frame:
                return
            if getattr(response,"from_service_worker",False) is True:
                stop.update(result("unsupported","service_worker_scope_match"))
                return
            category=classify("xhs",response.url)
            if not category and is_login_check(urlsplit(response.url)):
                category="login"
            if not category:
                return
            check_status(response.status)
            if response.status!=200 or stop:
                return
            if len(tasks)>=4:
                read_problem="read_failed"
                return
            task=asyncio.create_task(read(response,category))
            tasks[task]=category
            task.add_done_callback(lambda done:tasks.pop(done,None))
        except Exception:
            read_problem="read_failed"

    async def wait_briefly(category):
        nonlocal response_grace
        for _ in range(6):
            if not at_notification() or category in http_categories:
                break
            await asyncio.sleep(.25)
        # Switching tabs can abort a still-downloading response. Reuse
        # part of the final drain budget; do not initiate another request.
        pending=[task for task,name in tasks.items() if name==category and not task.done()]
        if pending and response_grace>0 and at_notification():
            loop=asyncio.get_running_loop()
            start=loop.time()
            await asyncio.wait(pending,timeout=response_grace)
            response_grace=max(0,response_grace-(loop.time()-start))
        # A server-rendered notification page may have no /you/ response.
        # Use the same bounded first-party state reader as the resident path.
        # Ignore placeholder empty arrays; they do not verify a category.
        if not at_notification() or len(http_categories)==len(LABELS):
            return
        try:
            snapshot=await asyncio.wait_for(page.evaluate(XHS_STATE_JS),timeout=1.5)
        except Exception:
            return
        if not at_notification() or not isinstance(snapshot,dict) or snapshot.get("sampleKind")!="notification":
            return
        for name in LABELS:
            if name not in observed:
                rows=xhs_events(name,snapshot.get(name))
                if rows or getattr(rows,"deleted",()):
                    persist(name,rows)

    if not ready():
        return stop
    XHS_AUTOMATED_PAGES.add(page)
    await page.route("**/*",gate)
    page.on("response",receive)
    try:
        try:
            response=await page.goto(HOME,wait_until="domcontentloaded",timeout=10_000)
            check_status(getattr(response,"status",None))
        except Exception:
            return stop or result("browser_error","page_load")
        if not at_notification():
            return stop
        await wait_briefly("mentions")
        selectors=False
        # An SSR snapshot is useful for dedup/history, but does not establish
        # that this round loaded the current list. Give the page a bounded
        # chance to hydrate after the first HTTP response, without reloading.
        if at_notification() and len(http_categories)!=len(LABELS):
            # A cold page can still be mounting all three tabs after the
            # initial response wait. Only extend the local checks on a blank
            # read, without navigating again or relaxing the control match.
            attempts=7 if observed or read_problem else 11
            for attempt in range(attempts):
                if not at_notification() or len(http_categories)==len(LABELS):
                    break
                for labels in LABELS.values():
                    if await find_label(page,labels) is None:
                        break
                else:
                    selectors=True
                    break
                if attempt+1<attempts:
                    await asyncio.sleep(.25 if attempt<6 else .5)
        if selectors:
            # The notification route opens on comments/@. If it only supplied
            # cached rows, visit the other categories first so selecting the
            # first tab again can load new rows rather than reselect itself.
            for category in ("likes","connections","mentions"):
                if not at_notification():
                    break
                if category in http_categories:
                    continue
                target=await find_label(page,LABELS[category])
                if target is None or not at_notification():
                    break
                try:
                    await target.click(timeout=1200)
                except Exception:
                    break
                attempted.add(category)
                await wait_briefly(category)
        if tasks:
            await asyncio.wait(tuple(tasks),timeout=1.5+response_grace)
            if any(not task.done() and name in LABELS for task,name in tasks.items()):
                read_problem="read_failed"
        if not at_notification():
            return stop
        if len(http_categories)==len(LABELS) and not read_problem:
            return result("ok")
        state="partial" if observed else "no_detail" if attempted or read_problem else "selector_missing"
        return result(state,read_problem or ("partial_tabs" if observed and not selectors else
                                              "refresh_unconfirmed" if snapshots-http_categories else ""))
    finally:
        page.remove_listener("response",receive)
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        # Do not leave an unattended polling page on an ordinary shared task tab.
        # The route guard is removed only after leaving the page or closing it.
        try:
            await page.goto("about:blank",wait_until="commit",timeout=2000)
        except Exception:
            try:
                await page.close()
            except Exception:
                pass
        if not page.is_closed() and page.url=="about:blank":
            try:
                await page.unroute("**/*",gate)
            finally:
                XHS_AUTOMATED_PAGES.discard(page)

ANCHOR='@router.post("/api/accounts/{account_id}/open-browser")'
# Released .697 installations already contain the old handler, not the
# original upstream file. Recognize only that exact blob and the upstream SHA.
LEGACY_SHA="8d31bc962261243d0638ee40de967d45bca1a779"
FASTAPI_IMPORT="from fastapi import APIRouter, HTTPException"
HANDLER=r'''@router.post("/api/mediahub/xhs-notification-read")
async def mediahub_xhs_notification_read(account_id: int, request: Request):
    from mediahub.xhs_auto_notifications import read_account, token_matches, TOKEN_HEADER
    if not token_matches(request.headers.get(TOKEN_HEADER)):
        raise HTTPException(403, "MediaHub bridge only")
    return await read_account(account_id,app_runtime,get_session,DouyinAccount,
                              account_profiles_service,login_sessions_service,OperationKind.READ_LIGHT)


'''


DOUYIN_HANDLER='''@router.post("/api/mediahub/douyin-notification-read")
async def mediahub_douyin_notification_read(account_id: int, request: Request):
    from mediahub.xhs_auto_notifications import read_account, token_matches, TOKEN_HEADER
    if not token_matches(request.headers.get(TOKEN_HEADER)):
        raise HTTPException(403, "MediaHub bridge only")
    return await read_account(account_id,app_runtime,get_session,DouyinAccount,
                              account_profiles_service,login_sessions_service,OperationKind.READ_LIGHT,
                              platform="douyin")


'''


REPORT_HANDLER='''@router.post("/api/mediahub/report-read")
async def mediahub_report_read(account_id: int, request: Request):
    from mediahub.xhs_auto_notifications import token_matches, TOKEN_HEADER
    if not token_matches(request.headers.get(TOKEN_HEADER)):
        raise HTTPException(403, "MediaHub bridge only")
    from mediahub.report_insights import read_creator
    return await read_creator(account_id,await request.json(),app_runtime,get_session,
                              DouyinAccount,login_sessions_service,OperationKind.READ_LIGHT)


'''


def pacing_delay(decision,now=None):
    """Only a known ordinary pacing decision has a short retry time.
    The pinned upstream uses naive UTC; never reinterpret it in local time.
    Missing/invalid or other risk signals retain the conservative backoff.
    """
    if getattr(decision,"signal",None) not in PACING_SIGNALS:
        return None
    return _deadline_seconds(decision,now)


def _deadline_seconds(decision,now=None,*,future=False):
    due=getattr(decision,"next_allowed_at",None)
    if not isinstance(due,datetime):
        return None
    try:
        if due.tzinfo is None:
            due=due.replace(tzinfo=timezone.utc)
        seconds=math.ceil((due-(now or datetime.now(timezone.utc))).total_seconds())
        if future and seconds<=0:
            return None
        return max(LOCAL_RECHECK,seconds) if seconds<=7*86400 else None
    except (ValueError,TypeError,OverflowError):
        return None


async def read_account(account_id,runtime,get_session,model,profiles,leases,kind,*,platform="xhs"):
    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    def outcome(state,reason=""):
        return {"state":state,"categories":0,**({"reason":reason} if reason else {})}

    def deferred(decision):
        delay=pacing_delay(decision)
        if platform=="douyin" and getattr(decision,"signal",None) in RECOVERY_SIGNALS:
            delay=_deadline_seconds(decision,future=True)
        return {**outcome("guarded","preflight"),"defer_reason":getattr(decision,"signal","unknown"),
                **({"retry_after_seconds":delay} if delay is not None else {})}

    def manual():
        return leases._lease_is_alive(runtime.open_browsers.get(account_id))

    def allowed():
        return enabled(path,platform) and not manual()

    def stopped():
        return outcome("manual_window" if manual() else "disabled")

    if not enabled(path,platform):
        return outcome("disabled")
    if runtime.browser is None or runtime.engine is None:
        return outcome("unsupported","runtime_unavailable")
    risk=runtime.engine.risk
    stage="account_guard"
    try:
        with get_session() as session:
            account=session.get(model,account_id)
            if (not account or account.platform!=platform or account.status!="active" or
                    not account.storage_state or
                    (platform=="xhs" and not profiles._xhs_has_read_login_state(account.storage_state))):
                return outcome("auth_required","login_missing")
            identity=runtime.browser.identity_for(account)
        if manual():
            return outcome("manual_window")
        decision=risk.preflight(account_id,kind)
        if not decision.allowed:
            return deferred(decision)
        async with AsyncExitStack() as stack:
            lease=runtime.engine.operation_guard(
                account_id,kind,f"{platform}-notifications:{account_id}",operation_target=identity)
            try:
                guarded=await asyncio.wait_for(stack.enter_async_context(lease),timeout=QUEUE_SECONDS)
            except asyncio.TimeoutError:
                # No navigation was started. Recheck the full preflight next time.
                return {**outcome("guarded","account_guard"),"defer_reason":"busy"}
            if not allowed():
                return stopped()
            decision=risk.preflight(account_id,kind)
            if not decision.allowed:
                return deferred(decision)
            stage="browser_context"
            async with runtime.browser.visible_action(guarded,keep_context=True):
                if not allowed():
                    return stopped()
                from app.windowing import CHROMIUM_WINDOW_CLASSES, capture_window_snapshot, send_window_to_back
                snapshot=capture_window_snapshot(CHROMIUM_WINDOW_CLASSES)
                context=await runtime.browser.context_for(guarded)
                if not allowed():
                    return stopped()
                if platform=="xhs" and live_workers(context) is None:
                    return outcome("unsupported","service_worker_unknown")
                # Do not activate, navigate or close a resident chat/manual tab.
                stage="page_create"
                from .xhs_window import background_tab,minimize,unattended
                quiet=platform=="xhs" and unattended(runtime.browser,guarded,context)
                page=None
                if quiet and context.pages:
                    anchor=context.pages[0]
                    await minimize(runtime.browser,guarded,context,anchor)
                    if not allowed():
                        return stopped()
                    try:
                        page=await background_tab(context,anchor)
                    except Exception:
                        if not allowed():
                            return stopped()
                if page is None:
                    page=await context.new_page()
                try:
                    if not allowed():
                        return stopped()
                    stage="page_load"
                    if not quiet or not await minimize(runtime.browser,guarded,context,page):
                        await asyncio.to_thread(send_window_to_back,snapshot,CHROMIUM_WINDOW_CLASSES,"",0.4)
                    if platform=="douyin":
                        from .douyin_auto_notifications import collect_page as collect_douyin
                        result=await asyncio.wait_for(collect_douyin(page,path,account_id,allowed),timeout=32)
                    else:
                        result=await collect_page(page,path,account_id,allowed,private_tab=True)
                finally:
                    if not page.is_closed():
                        with suppress(Exception):
                            await page.close()
                stage="account_guard"
                if result.get("state") in ("ok","partial") and result.get("categories",0):
                    risk.record_success(account_id,kind)
                elif type(result.get("blocked_status")) is int:
                    status=result["blocked_status"]
                    risk.record_failure(account_id,kind,RuntimeError(platform+" notification read HTTP "+str(status)),
                                        status_code=status)
                return result
    except Exception as exc:
        if platform=="douyin" and stage=="page_create" and type(exc).__name__=="TargetClosedError":
            return outcome("browser_error","target_closed")
        return outcome("guarded" if stage=="account_guard" else "browser_error",stage)


def transform(raw):
    lf=raw.replace(b"\r\n",b"\n")
    if blob_sha(lf)==LEGACY_SHA:
        start=lf.index(HANDLER.splitlines()[0].encode())
        canonical=lf[:start]+lf[lf.index(ANCHOR.encode(),start):]
        canonical=canonical.replace((FASTAPI_IMPORT+", Request").encode(),FASTAPI_IMPORT.encode(),1)
        raw=canonical.replace(b"\n",b"\r\n") if b"\r\n" in raw else canonical
    return transform_staged(raw,SHA,(
        ((FASTAPI_IMPORT,FASTAPI_IMPORT+", Request"),(ANCHOR,HANDLER+ANCHOR)),
        ((ANCHOR,DOUYIN_HANDLER+ANCHOR),),
        ((ANCHOR,REPORT_HANDLER+ANCHOR),),
    ),PATH)


def repair(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    return replace_source(target,raw,changed) if status=="applied" else status


def _notification_snapshot(path,platform,account,*,activity=False):
    """Check local commits only. Unknown state must not suppress delivery."""
    from .comment_inbox import NATIVE_COMMENT
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
            row=db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()
            revision=row[0] if row else None
            if not activity:
                return revision,False
            now=int(time.time())
            visible=""
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comment_deleted'").fetchone():
                visible=""" AND NOT EXISTS (SELECT 1 FROM comment_deleted z
                    WHERE z.platform=e.platform AND z.account_id=e.account_id
                      AND z.item_id=e.note_id AND z.comment_id=e.comment_id)"""
            # Only a recent, identifiable comment on this account can keep
            # the short cadence. Repeated snapshots never extend the window.
            recent=db.execute("""SELECT 1 FROM interaction_event e
                WHERE e.platform=? AND e.account_id=? AND e.event_time BETWEEN ? AND ?
                  AND e.received_at BETWEEN e.event_time AND ? AND """+NATIVE_COMMENT+visible+" LIMIT 1",
                (platform,account,now-ACTIVE_WINDOW,now,now)).fetchone()
            return revision,bool(recent)
    except (OSError,sqlite3.Error):
        return None,False


class NotificationAuto:
    """One scoped account per tick. Never runs in or blocks the inbox loop."""
    def __init__(self):
        self.due={}
        self.latest={}
        self._passive={}  # fixed reason, local monotonic expiry; never page or account credentials
        self.next_tick=0
        self.next_account_gap=0
        self._load_failed=set()

    def passive_accounts(self,accounts,selected=""):
        now=time.monotonic()
        passive=self._passive.copy()
        return [a["id"] for a in accounts if a.get("platform")=="xhs"
                and (not selected or str(a["id"])==selected)
                and passive.get(a["id"],0)>now]

    def tick(self,workbench):
        from . import catalog
        from .upstream_status import UpstreamUnavailable
        now=time.monotonic()
        if now<self.next_tick:
            return
        self.next_tick=now+15
        if not workbench.xhs_auto_token or not enabled(workbench.interaction_probe.path,self.platform):
            self._passive.clear()
            self.latest.clear()
            self._load_failed.clear()
            return
        if now<self.next_account_gap:
            return
        try:
            workbench.upstream_status.require()
            accounts=catalog.accounts(workbench.source,self.platform)
        except (OSError,UpstreamUnavailable):
            return
        current={a["id"] for a in accounts if a["status"]=="active" and type(a["id"]) is int and a["id"]>0}
        self._load_failed.intersection_update(current)
        self.due={key:value for key,value in self.due.items() if key in current}
        self._passive={key:value for key,value in self._passive.items() if key in current}
        self.latest={k:v for k,v in self.latest.items() if k in current}
        ready=sorted((a for a in current if self.due.get(a,0)<=now),key=lambda a:(self.due.get(a,0),a))
        if not ready:
            return
        if not enabled(workbench.interaction_probe.path,self.platform):
            return
        sync=getattr(workbench,"account_sync",None)
        reserve=getattr(sync,"begin_notification_read",None)
        for account in ready:
            if not callable(reserve) or reserve(account):
                break
            # Only retry local admission. Do not spend this account's
            # read interval or delay another account behind a work sync.
            self.due[account]=now+LOCAL_RECHECK
        else:
            return
        self.due[account]=now+INTERVAL
        self.next_account_gap=now+30
        state="browser_error";categories=0;retry_after=None
        reason_key=self.platform+"_auto_reason"
        details={reason_key:"bridge_invalid"}
        before=None
        try:
            before,_=_notification_snapshot(workbench.interaction_probe.path,self.platform,account)
            result=catalog.call(workbench.upstream_port,self.route+"?account_id="+str(account),{},
                                timeout=BRIDGE_SECONDS,xhs_auto_token=workbench.xhs_auto_token)
            if isinstance(result,dict) and isinstance(result.get("state"),str) and result["state"] in OUTCOMES:
                state=result["state"]
                count=result.get("categories")
                categories=count if type(count) is int and 0<=count<=3 else 0
                details={reason_key:result.get("reason"),"defer_reason":result.get("defer_reason"),
                         "worker_scope":result.get("worker_scope")}
                if self.platform=="douyin":
                    from .douyin_auto_notifications import READ_SOURCES
                    if result.get("douyin_read_source") in READ_SOURCES:
                        details["douyin_read_source"]=result["douyin_read_source"]
                delay=result.get("retry_after_seconds")
                if (state=="guarded" and details[reason_key]=="preflight" and
                        (details["defer_reason"] in PACING_SIGNALS or
                         (self.platform=="douyin" and details["defer_reason"] in RECOVERY_SIGNALS))
                        and type(delay) is int
                        and LOCAL_RECHECK<=delay<=7*86400):
                    retry_after=delay
                elif state=="guarded" and details[reason_key]=="account_guard" and details["defer_reason"]=="busy":
                    retry_after=LOCAL_RECHECK
                for key,out,lo,hi in (("blocked_status","remote_http",400,599),
                                      ("verified_rows","verified_rows",0,10000),
                                      ("snapshot_categories","snapshot_categories",0,3),("http_categories","http_categories",0,3)):
                    value=result.get(key)
                    if type(value) is int and lo<=value<=hi:
                        details[out]=value
        except HTTPError as exc:
            details={"http_status":exc.code,reason_key:{403:"bridge_forbidden",
                     404:"bridge_missing"}.get(exc.code,"bridge_http")}
            if exc.code in (401,403,404,429,503):
                state="unsupported" if exc.code in (403,404) else "guarded"
        except OSError:
            details={reason_key:"bridge_failed"}
        except ValueError:
            pass
        finally:
            if callable(reserve):
                sync.end_notification_read(account,read=state in ("ok","partial","no_detail","selector_missing"))
        # A single local navigation failure should not suppress a whole
        # half-hour of Douyin notifications. Never shorten a platform guard.
        load_failure=(self.platform=="douyin" and state=="browser_error"
                      and details.get(reason_key) in ("page_load","bridge_failed","target_closed") and "remote_http" not in details)
        if state in ("ok","partial"):
            self._load_failed.discard(account)
        # Startup may expose a worker before its origin is available. One
        # ordinary cycle later check the guard again, never skip the guard.
        worker_unknown=(self.platform=="xhs" and state=="unsupported" and details.get(reason_key)==UNKNOWN)
        # A missing XHS tab group can be transient. Spend at most one
        # ordinary interval on this before falling back to the long guard.
        tabs_missing=(self.platform=="xhs" and state=="selector_missing" and not categories
                      and not details.get(reason_key) and "remote_http" not in details)
        if (load_failure or worker_unknown or tabs_missing) and account not in self._load_failed:
            self._load_failed.add(account)
            self.due[account]=time.monotonic()+INTERVAL
        elif state=="manual_window":
            self.due[account]=time.monotonic()+LOCAL_RECHECK
        elif retry_after is not None:
            self.due[account]=time.monotonic()+retry_after
        elif state=="unsupported" and details.get(reason_key) in (COVERED,CHANGED):
            # A browser-local worker change is not a platform risk rejection.
            self.due[account]=time.monotonic()+INTERVAL
        elif state in ("auth_required","unsupported","guarded","selector_missing","browser_error"):
            self.due[account]=time.monotonic()+READ_GUARD
        rows_seen=details.get("verified_rows",0)>0
        unchanged=False
        if state=="ok" and categories and rows_seen and "remote_http" not in details:
            revision,active=_notification_snapshot(workbench.interaction_probe.path,self.platform,account,activity=True)
            unchanged=revision is not None and revision==before
            if active:
                self.due[account]=now+ACTIVE_INTERVAL
        # An unchanged success only repeats rows we already know. The local
        # revision reader and the periodic retry loop remain independent.
        if rows_seen and not unchanged:
            workbench.interaction_notify_wake.set()
            comments=getattr(workbench,"comment_notify_wake",None)
            if comments is not None:
                comments.set()
        if state=="unsupported" and details.get(reason_key)==COVERED:
            self._passive[account]=self.due[account]+60
        elif state!="manual_window" and retry_after is None:
            self._passive.pop(account,None)
        if self.platform=="douyin":
            from .douyin_auto_notifications import ISSUES
            reason=details.get(reason_key)
            self.latest[account]={"state":state,
                **({"hold":details["defer_reason"]} if state=="guarded" and details.get("defer_reason") in ("cooldown","probe_gap","probe_only","busy") else {}),"at":int(time.time()),"verified":details.get("verified_rows",0),
                "reason":reason if isinstance(reason,str) and reason in ISSUES else "",
                "read_source":details.get("douyin_read_source",""),
                "next_at":int(time.time()+max(0,self.due[account]-time.monotonic()))}
        task_detail(workbench.logger,"interaction_collect","finished",platform=self.platform,account_id=account,
                    interaction_phase="automation",interaction_auto=state,verified_categories=categories,
                    elapsed_ms=max(0,int((time.monotonic()-now)*1000)),delay_seconds=int(self.due[account]-now),
                    source="browser",**details)


class XHSAuto(NotificationAuto):
    platform="xhs"
    route=ROUTE


class DouyinAuto(NotificationAuto):
    platform="douyin"
    route=DOUYIN_ROUTE
