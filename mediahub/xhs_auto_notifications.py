"""Opt-in, bounded browser reads of the three observed XHS notification lists."""
from __future__ import annotations

import asyncio
from contextlib import closing
import hmac
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .diagnostics import task_detail
from .interaction_probe import classify, notification_page, page_kind, describe, xhs_events, save_observation, MAX_BYTES, XHS_AUTOMATED_PAGES
from .source_patch import source_file, replace_source, transform_staged

ROUTE="/api/mediahub/xhs-notification-read"
TOKEN_ENV="MEDIAHUB_XHS_AUTO_TOKEN"
TOKEN_HEADER="X-MediaHub-XHS-Auto"
HOME="https://www.xiaohongshu.com/notification"
INTERVAL=300
READ_GUARD=1800
LABELS={"mentions":("评论和@","评论和＠","评论和@消息"),
        "likes":("赞和收藏","赞与收藏"),"connections":("新增关注","新增粉丝")}
OUTCOMES={"ok","partial","selector_missing","no_detail","auth_required","manual_window","guarded","unsupported","disabled","browser_error"}
PATH="app/api/account_browser.py"
SHA="15a4b16c6fad9a679bb7daaaa9496937eed8cf38"

def enabled(path):
    if not path:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            return db.execute("SELECT enabled,xhs_auto FROM interaction_config WHERE id=1").fetchone()==(1,1)
    except (OSError,ValueError,sqlite3.Error):
        return False

def token_matches(value):
    expected=os.environ.get(TOKEN_ENV,"")
    return (isinstance(value,str) and re.fullmatch(r"[a-f0-9]{64}",expected)
            and re.fullmatch(r"[a-f0-9]{64}",value) and hmac.compare_digest(expected,value))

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
        known_api=classify("xhs",request.url) is not None or (
            host in ("www.xiaohongshu.com","edith.xiaohongshu.com") and u.path=="/api/sns/web/v2/user/me")
        if request.method=="OPTIONS" or kind in ("fetch","xhr"):
            return known_api and request.method in ("GET","OPTIONS")
        return kind in ("script","stylesheet","font","image") and (
            host in ("www.xiaohongshu.com","static.xiaohongshu.com","fe.xiaohongshu.com")
            or host.endswith(".xhscdn.com"))
    except (AttributeError,TypeError,ValueError):
        return False

async def find_label(page,labels):
    found=[]
    for label in labels:
        # The text of an incoming comment is not a control. Prefer semantic
        # tabs or native buttons; fail closed rather than click arbitrary text.
        for kind in ("tab","button"):
            exact=page.get_by_role(kind,name=label,exact=True)
            if await exact.count()==1 and await exact.is_visible():
                found.append(exact)
    if found:
        return found[0] if len(found)==1 else None
    group=page.get_by_role("tablist",exact=True)
    if await group.count()!=1 or not await group.is_visible():
        return None
    for label in labels:
        exact=group.get_by_text(label,exact=True)
        if await exact.count()==1 and await exact.is_visible():
            found.append(exact)
    return found[0] if len(found)==1 else None

async def collect_page(page,path,account,allowed):
    if not allowed() or getattr(page.context,"service_workers",[]):
        return {"state":"unsupported","categories":0}
    observed=set()
    attempted=set()
    failures=set()
    blocked_auth=False
    tasks=set()
    async def gate(route):
        nonlocal blocked_auth
        if route.request.resource_type=="document" and page_kind(route.request.url)=="auth_route":
            blocked_auth=True
        if not allowed() or not read_request_ok(route.request):
            await route.abort()
        else:
            await route.continue_()
    async def read(response,category):
        try:
            status=response.status
            if status in (401,403,406,429,461,471):
                failures.add(status)
                return
            if status!=200 or not allowed():
                return
            size=await asyncio.wait_for(response.header_value("content-length"),timeout=2)
            if size and size.isdecimal() and int(size)>MAX_BYTES:
                return
            raw=await asyncio.wait_for(response.body(),timeout=3)
            if len(raw)>MAX_BYTES or not allowed() or not notification_page(page.url):
                return
            import json
            payload=json.loads(raw)
            schema,count=describe(payload)
            if schema not in ("messageList","message_list") or count is None:
                return
            rows=xhs_events(category,payload)
            if count and not rows:
                return
            if save_observation(path,"xhs",account,category,status,schema,count,rows,require_xhs_auto=True):
                observed.add(category)
        except Exception:
            return
    def receive(response):
        try:
            category=classify("xhs",response.url)
            if (category is None or len(tasks)>=4 or response.request.method!="GET" or
                    response.request.frame!=page.main_frame):
                return
            task=asyncio.create_task(read(response,category))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        except Exception:
            return
    async def wait_briefly(category=None):
        for _ in range(6):
            if not allowed() or failures or (category in observed):
                break
            await asyncio.sleep(.25)
    XHS_AUTOMATED_PAGES.add(page)
    await page.route("**/*",gate)
    page.on("response",receive)
    try:
        try:
            await page.goto(HOME,wait_until="domcontentloaded",timeout=10_000)
        except Exception:
            return {"state":"auth_required" if blocked_auth or failures else "browser_error","categories":len(observed),
                    **({"blocked_status":min(failures)} if failures else {})}
        if not notification_page(page.url) or getattr(page.context,"service_workers",[]):
            return {"state":"auth_required","categories":len(observed)}
        await wait_briefly("mentions")
        choices={}
        if not failures:
            # Require all three exact and unique visible labels before clicking.
            # This fails closed on another layout instead of guessing a control.
            for category,labels in LABELS.items():
                choices[category]=await find_label(page,labels)
        if all(choices.values()) and len(choices)==len(LABELS):
            for category,labels in LABELS.items():
                if not allowed() or failures or not notification_page(page.url):
                    break
                if category in observed:
                    continue
                target=await find_label(page,labels)
                if target is None:
                    break
                try:
                    await target.click(timeout=1200)
                except Exception:
                    break
                attempted.add(category)
                await wait_briefly(category)
        if tasks:
            await asyncio.wait(tuple(tasks),timeout=3)
        count=len(observed)
        state=("guarded" if failures else "disabled" if not allowed() else "ok" if count==len(LABELS)
               else "partial" if count else "selector_missing" if not attempted else "no_detail")
        return {"state":state,"categories":count,**({"blocked_status":min(failures)} if failures else {})}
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
HANDLER=r'''@router.post("/api/mediahub/xhs-notification-read")
async def mediahub_xhs_notification_read(account_id: int, request: Request):
    import os
    from mediahub.xhs_auto_notifications import collect_page, enabled, token_matches, TOKEN_HEADER
    if not token_matches(request.headers.get(TOKEN_HEADER)):
        raise HTTPException(403, "MediaHub bridge only")
    path=os.environ.get("MEDIAHUB_NOTIFICATION_DB")
    if not enabled(path):
        return {"state":"disabled","categories":0}
    if app_runtime.browser is None or app_runtime.engine is None:
        return {"state":"unsupported","categories":0}
    with get_session() as s:
        acc=s.get(DouyinAccount,account_id)
        if (not acc or acc.platform!="xhs" or acc.status!="active" or
                not account_profiles_service._xhs_has_read_login_state(acc.storage_state)):
            return {"state":"auth_required","categories":0}
        identity=app_runtime.browser.identity_for(acc)
    if login_sessions_service._lease_is_alive(app_runtime.open_browsers.get(account_id)):
        return {"state":"manual_window","categories":0}
    risk=app_runtime.engine.risk
    if not risk.preflight(account_id,OperationKind.READ_LIGHT).allowed:
        return {"state":"guarded","categories":0}
    def allowed():
        return enabled(path) and not login_sessions_service._lease_is_alive(app_runtime.open_browsers.get(account_id))
    try:
        async with app_runtime.engine.operation_guard(
                account_id,OperationKind.READ_LIGHT,f"xhs-notifications:{account_id}",
                operation_target=identity) as guarded:
            if not allowed():
                return {"state":"disabled","categories":0}
            if not risk.preflight(account_id,OperationKind.READ_LIGHT).allowed:
                return {"state":"guarded","categories":0}
            async with app_runtime.browser.visible_action(guarded,keep_context=True):
                if not allowed():
                    return {"state":"disabled","categories":0}
                context=await app_runtime.browser.context_for(guarded)
                if not allowed() or getattr(context,"service_workers",[]):
                    return {"state":"unsupported","categories":0}
                from app.windowing import CHROMIUM_WINDOW_CLASSES, capture_window_snapshot, send_window_to_back
                snapshot=capture_window_snapshot(CHROMIUM_WINDOW_CLASSES)
                # A separate short-lived tab must not redirect an existing DM
                # or foreground account tab. The profile/network lease is shared.
                page=await context.new_page()
                try:
                    await asyncio.to_thread(send_window_to_back,snapshot,CHROMIUM_WINDOW_CLASSES,"",0.4)
                    result=await collect_page(page,path,account_id,allowed)
                finally:
                    if not page.is_closed():
                        with suppress(Exception):
                            await page.close()
                if result.get("state") in ("ok","partial") and result.get("categories",0):
                    risk.record_success(account_id,OperationKind.READ_LIGHT)
                elif type(result.get("blocked_status")) is int:
                    risk.record_failure(account_id,OperationKind.READ_LIGHT,
                                        RuntimeError("XHS notification read HTTP "+str(result["blocked_status"])))
                return result
    except Exception:
        return {"state":"guarded","categories":0}


'''
def transform(raw):
    return transform_staged(raw,SHA,((("from fastapi import APIRouter, HTTPException",
        "from fastapi import APIRouter, HTTPException, Request"),(ANCHOR,HANDLER+ANCHOR)),),PATH)

def repair(source):
    target=source_file(source,PATH)
    if target is None:
        return "skipped_missing_or_unsafe"
    raw=target.read_bytes()
    changed,status=transform(raw)
    return replace_source(target,raw,changed) if status=="applied" else status

class XHSAuto:
    """One scoped account per tick. Never runs in or blocks the inbox loop."""
    def __init__(self):
        self.due={}
        self.next_tick=0
        self.next_account_gap=0

    def tick(self,workbench):
        from . import catalog
        from .upstream_status import UpstreamUnavailable
        now=time.monotonic()
        if now<self.next_tick:
            return
        self.next_tick=now+15
        if not workbench.xhs_auto_token or not enabled(workbench.interaction_probe.path):
            return
        if now<self.next_account_gap:
            return
        try:
            workbench.upstream_status.require()
            accounts=catalog.accounts(workbench.source,"xhs")
        except (OSError,UpstreamUnavailable):
            return
        current={a["id"] for a in accounts if a["status"]=="active" and type(a["id"]) is int and a["id"]>0}
        self.due={key:value for key,value in self.due.items() if key in current}
        ready=sorted((a for a in current if self.due.get(a,0)<=now),key=lambda a:(self.due.get(a,0),a))
        if not ready:
            return
        account=ready[0]
        self.due[account]=now+INTERVAL
        self.next_account_gap=now+30
        if not enabled(workbench.interaction_probe.path):
            return
        state="browser_error";categories=0
        try:
            result=catalog.call(workbench.upstream_port,ROUTE+"?account_id="+str(account),{},
                                timeout=35,xhs_auto_token=workbench.xhs_auto_token)
            if isinstance(result,dict) and result.get("state") in OUTCOMES:
                state=result["state"]
                count=result.get("categories")
                categories=count if type(count) is int and 0<=count<=3 else 0
        except HTTPError as exc:
            if exc.code in (401,403,404,429,503):
                state="unsupported" if exc.code in (403,404) else "guarded"
        except (OSError,ValueError):
            pass
        if state in ("auth_required","manual_window","unsupported","guarded","selector_missing","browser_error"):
            self.due[account]=now+READ_GUARD
        task_detail(workbench.logger,"interaction_collect","finished",platform="xhs",account_id=account,
                    interaction_phase="automation",interaction_auto=state,verified_categories=categories,source="browser")
