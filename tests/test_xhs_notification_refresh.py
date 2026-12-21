"""XHS automatic notifications: stale SSR vs this round, UI readiness and pacing."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub import xhs_auto_notifications as auto
from mediahub.interaction_probe import InteractionProbe
from test_xhs_auto_notifications import Page, req


class FreshPass(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"notifications.sqlite"
        self.probe=InteractionProbe(self.path)
        self.probe.configure(True,xhs_auto=True)

    def cached(self):
        return {"sampleKind":"notification",**{key:{"messageList":[{"id":"old-"+key,
                "time":int(time.time()),"title":"fixture"}]} for key in auto.LABELS}}

    async def test_cached_categories_do_not_prevent_fresh_load_or_duplicate_delivery(self):
        for run in range(2):
            p=Page()
            p.evaluate=AsyncMock(return_value=self.cached())
            def respond(category):
                # Landing SSR is cached; switching the actual tabs causes the
                # native list to return fresh IDs. No switch/reload from user.
                if not p.clicks:
                    return
                link="https://edith.xiaohongshu.com/api/sns/web/v1/you/"+category
                payload=json.dumps({"data":{"messageList":[{"id":"new-"+category,
                    "time":int(time.time()),"title":"fixture"}]}}).encode()
                p.handlers["response"](SimpleNamespace(request=req(link,frame=p.main_frame),url=link,
                    status=200,header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=payload)))
            p.emit=respond
            # Let response tasks actually run when shortening fixture waits.
            sleep=asyncio.sleep
            async def advance(_):await sleep(0)
            with patch.object(auto.asyncio,"sleep",new=advance):
                result=await auto.collect_page(p,self.path,3,lambda:True)
            self.assertEqual(p.clicks,["likes","connections","mentions"])
            self.assertEqual((result["state"],result["http_categories"],result["snapshot_categories"]),("ok",3,3))
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("select count(*) from interaction_event").fetchone()[0],6)
                self.assertEqual(db.execute("select revision from interaction_revision").fetchone()[0],6)

    async def test_snapshot_only_is_never_advertised_as_all_refreshed(self):
        p=Page()
        p.emit=lambda *_:None
        p.evaluate=AsyncMock(return_value=self.cached())
        with patch.object(auto.asyncio,"sleep",new=AsyncMock()):
            result=await auto.collect_page(p,self.path,3,lambda:True)
        self.assertEqual((result["state"],result["http_categories"],result["reason"]),
                         ("partial",0,"refresh_unconfirmed"))
        self.assertEqual(len(p.clicks),3)

    def test_release_from_manual_or_short_pacing_not_a_30_minute_platform_retry(self):
        wb=SimpleNamespace(xhs_auto_token="local-test-only",interaction_probe=self.probe,upstream_port=1,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        # Do not shorten a long cooldown, use hints from another guard, or
        # poll the platform if the master switch is disabled.
        for result,delay in [
            ({"state":"manual_window"},60),
            ({"state":"guarded","reason":"preflight","defer_reason":"kind_gap","retry_after_seconds":113},113),
            ({"state":"guarded","reason":"preflight","defer_reason":"cooldown","retry_after_seconds":60},1800),
            ({"state":"guarded","reason":"platform_http","blocked_status":429,"retry_after_seconds":60},1800),
            ({"state":"unsupported","retry_after_seconds":60},1800),
            ({"state":"auth_required","reason":"login_missing"},1800),
        ]:
            cfg=auto.XHSAuto()
            with patch("mediahub.catalog.accounts",return_value=[{"id":3,"status":"active"}]),patch(
                    "mediahub.catalog.call",side_effect=[result,{"state":"ok","categories":3}]) as call,patch.object(
                    auto.time,"monotonic",return_value=1000) as now:
                cfg.tick(wb)
                self.assertEqual(cfg.due[3],1000+delay)
                now.return_value=1030; cfg.tick(wb)
                self.assertEqual(call.call_count,1)
                now.return_value=1000+delay; cfg.tick(wb)
                self.assertEqual(call.call_count,2)
                self.assertEqual(cfg.due[3],1000+delay+300)
        now=datetime(2026,12,18,8,tzinfo=timezone.utc)
        for offset,expected in ((-1,60),(0.1,60),(85.3,86),(9900,9900)):
            due=(now+timedelta(seconds=offset)).replace(tzinfo=None)
            self.assertEqual(auto.pacing_delay(SimpleNamespace(signal="operation_pacing",next_allowed_at=due),now),expected)
        self.assertIsNone(auto.pacing_delay(SimpleNamespace(signal="unknown",next_allowed_at=now),now))


class RealBrowserFixture(unittest.IsolatedAsyncioTestCase):
    async def test_native_style_late_tabs_and_new_row_arrive_without_manual_refresh(self):
        # Do not install a browser for an ordinary checkout. All traffic in
        # this optional browser test is fulfilled by the local fixture; there
        # is no platform account, notification POST or external connection.
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("Playwright unavailable")
        system=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or shutil.which("google-chrome")
        async with async_playwright() as driver:
            browser_bin=system or driver.chromium.executable_path
            if not Path(browser_bin).is_file() and Path("/usr/lib/chromium/chromium").is_file():
                browser_bin=shutil.which("chromium") or browser_bin
            if not Path(browser_bin).is_file():self.skipTest("Chromium unavailable")
            browser=await driver.chromium.launch(executable_path=browser_bin,headless=True,
                                                  args=["--disable-background-networking"])
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/"fixture.sqlite";store=InteractionProbe(path);store.configure(True,xhs_auto=True)
                    ctx=await browser.new_context()
                    clicks=[]
                    docs=[]
                    phase=0
                    async def fulfill(route):
                        request=route.request
                        if request.url==auto.HOME:
                            docs.append(phase)
                            snapshot={k:{"messageList":[{"id":"old-"+k,"time":int(time.time()),"title":"fixture"}]}
                                      for k in auto.LABELS}
                            # SPA hydration delayed beyond the initial snapshot observation.
                            page_js=("window.__INITIAL_STATE__={notification:{notificationMap:"+json.dumps(snapshot)+"}};"
                                "setTimeout(()=>{let bar=document.createElement('div');bar.className='notification-tabs';"
                                "for(const [name,txt] of Object.entries("+json.dumps({k:v[0] for k,v in auto.LABELS.items()})+"))"
                                "{let t=document.createElement('div');let l=document.createElement('span');l.textContent=txt;"
                                "t.append(l);t.onclick=()=>fetch('/api/sns/web/v1/you/'+name);bar.append(t);}"
                                "document.body.append(bar)},1750);")
                            await route.fulfill(status=200,content_type="text/html",body="<html><body><script>"+page_js+"</script></body></html>")
                        elif request.url.split("/")[-1] in auto.LABELS and request.method=="GET":
                            k=request.url.split("/")[-1]
                            clicks.append((phase,k))
                            row={"id":"new-"+k+"-"+str(phase),"time":int(time.time()),"title":"fixture"}
                            await route.fulfill(status=200,content_type="application/json",body=json.dumps({"data":{"messageList":[row]}}))
                        else:
                            await route.abort()
                    await ctx.route("**/*",fulfill)
                    # Keep the production read-only gate; allowed requests
                    # fall back to the offline fixture instead of the network.
                    class FixturePage:
                        def __init__(self,page):self.page=page
                        def __getattr__(self,attr):return getattr(self.page,attr)
                        async def route(self,pattern,gate):
                            async def handler(route):
                                await gate(SimpleNamespace(request=route.request,abort=route.abort,continue_=route.fallback))
                            self.handler=handler
                            await self.page.route(pattern,handler)
                        async def unroute(self,pattern,handler):
                            await self.page.unroute(pattern,self.handler)
                    for phase in (1,2):
                        page=await ctx.new_page()
                        try:
                            result=await auto.collect_page(FixturePage(page),path,3,lambda:True)
                            self.assertEqual((result["state"],result.get("http_categories"),result.get("snapshot_categories")),
                                             ("ok",3,3))
                        finally:await page.close()
                    self.assertEqual(docs,[1,2]);self.assertEqual(clicks,[(n,k) for n in (1,2)
                                                                         for k in ("likes","connections","mentions")])
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(db.execute("select count(*) from interaction_event").fetchone()[0],9)
                    # Three messages with the same wording are not tab controls.
                    page=await ctx.new_page()
                    for body in ("<article><p>评论和@</p><p>赞和收藏</p><p>新增关注</p></article>",
                                 "<div class='tabs'><div>评论和@</div><a href='/'><span>赞和收藏</span></a><div>新增关注</div></div>"):
                        await page.set_content(body)
                        self.assertIsNone(await auto.find_label(page,auto.LABELS["likes"]))
                    await ctx.close()
            finally:await browser.close()


class BackgroundWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_automatic_local_account_windows_are_minimized(self):
        import sys
        from mediahub.xhs_window import minimize
        context=object()
        page=object()
        identity=SimpleNamespace(platform="xhs",key="test",account_id=5)
        browser=SimpleNamespace(_contexts={"test":context},_backend_by_key={"test":"cdp"},
            _chromium_window_state=AsyncMock(return_value="normal"),
            _set_chromium_window_state=AsyncMock(return_value=True))
        manual={}
        services=SimpleNamespace(login_sessions=SimpleNamespace(_lease_is_alive=bool))
        with patch.dict(sys.modules,{"app":SimpleNamespace(runtime=SimpleNamespace(open_browsers=manual)),
                                     "app.services":services}):
            self.assertTrue(await minimize(browser,identity,context,page))
            browser._set_chromium_window_state.assert_awaited_once_with(context,page,"minimized")
            browser._chromium_window_state.return_value="minimized"
            self.assertTrue(await minimize(browser,identity,context,page))
            browser._chromium_window_state.return_value="normal"
            manual[5]=True
            self.assertFalse(await minimize(browser,identity,context,page))
            manual.clear()
            self.assertFalse(await minimize(browser,identity,object(),page))
            browser._backend_by_key["test"]="adspower"
            self.assertFalse(await minimize(browser,identity,context,page))
            browser._set_chromium_window_state.assert_awaited_once()

    async def test_background_task_respects_manual_handoff(self):
        from mediahub import xhs_window
        page=Mock()
        page.is_closed.return_value=False
        ctx=SimpleNamespace(pages=[page])
        with patch.object(xhs_window,"unattended",side_effect=[False,True,False,True,True]), \
                patch.object(xhs_window,"minimize",new_callable=AsyncMock) as minimize, \
                patch.object(xhs_window,"background_tab",new_callable=AsyncMock) as create:
            self.assertIsNone(await xhs_window.background_task_tab(None,None,ctx))
            minimize.assert_not_awaited()
            self.assertIsNone(await xhs_window.background_task_tab(None,None,ctx))
            create.assert_not_awaited()
            self.assertIs(await xhs_window.background_task_tab(None,None,ctx),create.return_value)
            create.assert_awaited_once_with(ctx,page)

    async def test_exact_disposable_tab_in_resident_browser(self):
        from mediahub.xhs_window import background_tab
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("Playwright unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            async with async_playwright() as driver:
                exe=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or driver.chromium.executable_path
                if not Path(exe).is_file():
                    self.skipTest("Chromium unavailable")
                ctx=await driver.chromium.launch_persistent_context(tmp,executable_path=exe,headless=True,
                                                                     args=["--disable-background-networking"])
                try:
                    anchor=ctx.pages[0]
                    await anchor.set_content("<title>resident</title>")
                    tab=await background_tab(ctx,anchor)
                    self.assertIsNot(tab,anchor)
                    self.assertEqual(tab.url,"about:blank")
                    await tab.close()
                    self.assertEqual(ctx.pages,[anchor])
                    self.assertEqual(await anchor.title(),"resident")
                finally:
                    await ctx.close()
