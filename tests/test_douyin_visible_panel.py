"""A synthetic first-party UI, never a live Douyin account or network request."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from mediahub import douyin_panel as panel
from mediahub.interaction_probe import InteractionProbe, detach, attach


def row(actor="示例客户", action="关注了你", when="昨天", body=""):
    category=panel.ACTIONS[action]
    return {"actor":actor,"category":category,"action":action,"body":body,"time_label":when}


class PanelStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.sqlite"
        self.clock=self.enterContext(patch("time.time",return_value=1797500000))
        self.probe=InteractionProbe(self.path)
        self.clock.return_value+=5
        self.enterContext(patch("mediahub.catalog.accounts",return_value=[
            {"id":2,"platform":"douyin","alias":"账号甲","status":"active"},
            {"id":5,"platform":"douyin","alias":"账号乙","status":"active"},
            {"id":6,"platform":"douyin","alias":"停用","status":"inactive"}]))

    def test_visible_rows_separate_from_pending_delivery_filters_and_history(self):
        panel.store(self.path,2,"rows",[row()])
        self.probe.configure(True)
        self.assertEqual(self.probe.list(None,"douyin","2")["douyin_panels"],[])
        panel.store(self.path,2,"rows",[row(),row(action="赞了你的作品")])
        panel.store(self.path,5,"rows",[row("另一个")])
        panel.store(self.path,6,"rows",[row("停用的")])
        a=self.probe.list(None,"douyin","2","likes")
        self.assertEqual([(g["account_id"],[r["action"] for r in g["rows"]]) for g in a["douyin_panels"]],
                         [(2,["赞了你的作品"])])
        self.assertEqual((a["rows"],a["pending"],a["total"]),([],0,0))
        self.assertEqual(a["douyin_sources"][0]["state"],"douyin_panel_rows")
        self.assertEqual(self.probe.list(None,"xhs")["douyin_panels"],[])
        self.assertEqual(self.probe.list(None,"douyin",state="pending")["douyin_panels"],[])
        self.assertEqual({p["account_id"] for p in self.probe.list(None,"douyin")["douyin_panels"]},{2,5})
        with closing(sqlite3.connect(self.path)) as d:
            self.assertTrue(all(d.execute("SELECT COUNT(*) FROM "+t).fetchone()==(0,) for t in
                ("interaction_event","interaction_delivery","interaction_probe","interaction_unread")))
        logger=Mock()
        self.probe.tick(logger)
        logs=str(logger.info.call_args_list)
        self.assertIn("douyin_panel_state",logs)
        self.assertNotIn("示例客户",logs);self.assertNotIn("赞了你的作品",logs)
        self.clock.return_value+=300
        panel.store(self.path,2,"closed",[])
        a=self.probe.list(None,"douyin","2")["douyin_panels"][0]
        self.assertEqual(a["state"],"closed");self.assertEqual(len(a["rows"]),2)
        self.clock.return_value+=86401
        self.probe.maintain()
        self.assertEqual(self.probe.list(None,"douyin")["douyin_panels"],[])

    def test_no_persistence_after_disable_and_clear_on_confirmed_empty(self):
        self.probe.configure(True)
        panel.store(self.path,2,"rows",[row()])
        self.clock.return_value+=5
        panel.store(self.path,2,"rows",[dict(row(),action="回关")])
        a=self.probe.list(None,"douyin","2")["douyin_panels"][0]
        self.assertEqual((a["state"],len(a["rows"])),("unverified",1))
        panel.store(self.path,2,"empty",[])
        self.assertEqual(self.probe.list(None,"douyin")["douyin_panels"][0]["rows"],[])
        self.probe.configure(False)
        panel.store(self.path,2,"rows",[row()])
        self.probe.configure(True)
        self.assertEqual(self.probe.list(None,"douyin")["douyin_panels"][0]["rows"],[])

    async def test_opt_in_real_attachment_captures_existing_page_and_cancels_on_detach(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        class Context:
            def __init__(self,pages):self.pages=pages;self.handlers={}
            def on(self,k,v):self.handlers[k]=v
            def remove_listener(self,k,v):
                if self.handlers.get(k)==v:self.handlers.pop(k)
        p=SimpleNamespace(url="https://www.douyin.com/user/self",is_closed=lambda:False,
            evaluate=AsyncMock(return_value={"state":"rows","rows":[row()]}))
        wrong=SimpleNamespace(url="https://www.douyin.com.attacker.invalid/user",is_closed=lambda:False,evaluate=AsyncMock())
        c=Context([p,wrong])
        self.probe.configure(True)
        with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(self.path)}):
            attach(c,SimpleNamespace(platform="douyin",account_id=2))
            try:
                for _ in range(50):
                    if self.probe.list(None,"douyin")["douyin_panels"]:break
                    await asyncio.sleep(.01)
                self.assertEqual(self.probe.list(None,"douyin")["douyin_panels"][0]["rows"],[row()])
                self.assertFalse(wrong.evaluate.await_count);p.evaluate.assert_awaited_once()
            finally:
                detach(c);await asyncio.sleep(0)
            self.assertFalse(c.handlers)

    async def test_tab_navigation_in_flight_cannot_write(self):
        class P:
            url="https://www.douyin.com/"
            def is_closed(self):return False
            async def evaluate(self,script):
                self.url="https://some.example/"
                event.set()
                return {"state":"rows","rows":[row()]}
        event=asyncio.Event()
        self.probe.configure(True)
        task=asyncio.create_task(panel.observe(type("C",(),{"pages":[P()]})(),self.path,2,lambda:True,asyncio.Event()))
        await asyncio.wait_for(event.wait(),1)
        await asyncio.sleep(.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertFalse(self.probe.list(None,"douyin")["douyin_panels"])  # navigation is not evidence of closure


try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright=None


@unittest.skipUnless(sync_playwright,"optional: Playwright")
class VisiblePanelChromium(unittest.TestCase):
    def test_action_boundaries_and_screenshot_style_rows(self):
        with sync_playwright() as pw:
            engine=os.getenv("MEDIAHUB_TEST_CHROMIUM")
            if not engine and not Path(pw.chromium.executable_path).is_file():
                self.skipTest("optional: install Playwright Chromium first")
            browser=pw.chromium.launch(executable_path=engine)
            p=browser.new_page(viewport={"width":1280,"height":900})
            private="<div><h2>私信</h2><p>不应出现在结果中的聊天</p></div>"
            header='<div class="bar"><b>互动消息</b><span>全部消息</span></div>'
            rows='<div class="rows"><div><b>示例甲</b> <small>你的关注</small><p>「项目概况」 #测试</p><span>在发布作品时提到了你 06:00</span></div><div><b>示例乙</b> <small>粉丝</small><p>赞了你的作品</p><time>昨天</time></div><div><b>示例丙</b><p>关注了你</p><time>昨天</time><button>回关</button></div></div>'
            html='<style>aside{width:360px;position:fixed;right:20px;top:20px}.bar{display:flex;justify-content:space-between}</style>'+private+'<aside>'+header+rows+'</aside><main>主页示例<p>关注了你</p><time>昨天</time></main>'
            p.route("**/*",lambda r:r.fulfill(status=200,content_type="text/html; charset=utf-8",body=html))
            p.goto("https://www.douyin.com/user/self")
            d=p.evaluate(panel.SCRIPT)
            self.assertEqual(d["state"],"rows");self.assertEqual(d["rows"],[
                row("示例甲","在发布作品时提到了你","06:00","「项目概况」 #测试"),
                row("示例乙","赞了你的作品"),row("示例丙")])
            self.assertNotIn("私信",json.dumps(d,ensure_ascii=False))
            # A fourth rendered card just outside the native scroll area is not visible.
            p.locator(".rows").evaluate("""n=>{n.style.height=n.offsetHeight+'px';n.style.overflow='auto';
                const spacer=document.createElement('div');spacer.style.height='250px';n.append(spacer);
                const clone=n.firstElementChild.cloneNode(true);clone.querySelector('b').textContent='不应采集';n.append(clone)}""")
            self.assertEqual(p.evaluate(panel.SCRIPT),d)
            p.locator("aside").evaluate("(x)=>x.style.display='none'")
            self.assertEqual(p.evaluate(panel.SCRIPT),{"state":"closed","rows":[]})
            p.locator("aside").evaluate("(x)=>x.style.display='block'")
            p.locator(".rows").evaluate("(x)=>x.textContent='未识别的 UI 状态'")
            self.assertEqual(p.evaluate(panel.SCRIPT),{"state":"unverified","rows":[]})
            p.locator(".rows").evaluate("(x)=>x.textContent='暂无消息'")
            self.assertEqual(p.evaluate(panel.SCRIPT),{"state":"empty","rows":[]})
            p.goto("https://fixture.invalid/")
            self.assertEqual(p.evaluate(panel.SCRIPT),{"state":"wrong_page","rows":[]})
            browser.close()

    def test_visible_snapshot_reaches_real_workbench_not_pending(self):
        from http.server import ThreadingHTTPServer
        from test_unified_gateway import FixtureHandler, running
        from test_interaction_douyin_entry import seed
        from mediahub.web import Workbench,create_server
        import time
        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
            engine=os.getenv("MEDIAHUB_TEST_CHROMIUM")
            if not engine and not Path(pw.chromium.executable_path).is_file():
                self.skipTest("optional: install Playwright Chromium first")
            browser=pw.chromium.launch(executable_path=engine)
            try:
                root=Path(tmp);source=root/"source.sqlite"
                seed(source,int(time.time()))
                upstream=ThreadingHTTPServer(("127.0.0.1",0),FixtureHandler)
                upstream.received=[]
                with running(upstream):
                    workbench=Workbench(source,root/"data"/"metrics.sqlite",upstream.server_address[1])
                    try:
                        workbench.interaction_probe.configure(True)
                        panel.store(workbench.interaction_probe.path,1,"rows",[row(),row(action="赞了你的作品")])
                        with running(create_server(workbench,0)) as base:
                            page=browser.new_page()
                            page.goto(base)
                            page.locator('[data-tab="interaction-view"]').click()
                            region=page.get_by_role("region",name="抖音互动面板明细")
                            expect(region).to_be_visible()
                            expect(region.locator("tbody tr")).to_have_count(2)
                            expect(region).to_contain_text("示例客户")
                            expect(region).to_contain_text("昨天")
                            expect(page.locator("#interaction-status")).to_contain_text("待处理 0")
                            page.locator("#interaction-category").select_option("likes")
                            expect(region.locator("tbody tr")).to_have_count(1)
                            expect(region).to_contain_text("赞了你的作品")
                            page.locator("#interaction-state").select_option("pending")
                            expect(region).to_be_hidden()
                            self.assertFalse(upstream.received)
                    finally:
                        for handler in list(workbench.logger.handlers):
                            workbench.logger.removeHandler(handler);handler.close()
            finally:
                browser.close()


class AutomaticPanel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"auto.sqlite"
        self.probe=InteractionProbe(self.path)
        self.probe.configure(True)
        self.enterContext(patch("mediahub.catalog.accounts",return_value=[
            {"id":i,"status":"active","platform":"douyin"} for i in (2,4,6)]))

    def test_transient_load_failure_does_not_silence_one_account_for_half_an_hour(self):
        from mediahub import xhs_auto_notifications as auto
        worker=auto.DouyinAuto()
        wb=Mock(xhs_auto_token="token",upstream_port=1,source=None,interaction_probe=self.probe)
        transient={"state":"browser_error","reason":"page_load"}
        replies=[transient,{"state":"guarded","reason":"preflight","defer_reason":"kind_gap",
                           "retry_after_seconds":60},transient,{"state":"ok","categories":1},
                 transient,{**transient,"blocked_status":429}]
        with patch("mediahub.catalog.accounts",return_value=[{"id":4,"status":"active","platform":"douyin"}]), \
                patch.object(auto.time,"monotonic") as clock,patch("mediahub.catalog.call",side_effect=replies):
            now=100
            for delay in (auto.INTERVAL,60,auto.READ_GUARD,auto.INTERVAL,auto.INTERVAL,auto.READ_GUARD):
                clock.return_value=now
                worker.tick(wb)
                now+=delay
                self.assertEqual(worker.due[4],now)
                if now==100+auto.INTERVAL:
                    self.assertEqual(worker.latest[4]["reason"],"page_load")

    def test_closed_creation_rechecks_once_without_shortening_remote_or_unknown_guards(self):
        from mediahub import xhs_auto_notifications as auto
        worker=auto.DouyinAuto()
        wb=Mock(xhs_auto_token="token",upstream_port=1,source=None,interaction_probe=self.probe)
        closed={"state":"browser_error","reason":"target_closed"}
        replies=[dict(closed,reason="page_create"),dict(closed,blocked_status=429),closed,closed]
        with patch("mediahub.catalog.accounts",return_value=[{"id":4,"status":"active","platform":"douyin"}]), \
                patch.object(auto.time,"monotonic") as now,patch("mediahub.catalog.call",side_effect=replies):
            stamp=100
            for wait in (auto.READ_GUARD,auto.READ_GUARD,auto.INTERVAL,auto.READ_GUARD):
                now.return_value=stamp
                worker.tick(wb)
                stamp+=wait
                self.assertEqual(worker.due[4],stamp)
            self.assertEqual(worker.latest[4]["reason"],"target_closed")

    def test_bridge_timeout_rechecks_once_then_backs_off(self):
        from mediahub import xhs_auto_notifications as auto
        worker=auto.DouyinAuto()
        wb=Mock(xhs_auto_token="token",upstream_port=1,source=None,interaction_probe=self.probe)
        with patch("mediahub.catalog.accounts",return_value=[{"id":4,"status":"active","platform":"douyin"}]), \
                patch.object(auto.time,"monotonic") as clock,patch("mediahub.catalog.call",side_effect=TimeoutError) as call:
            now=100
            for delay in (auto.INTERVAL,auto.READ_GUARD):
                clock.return_value=now
                worker.tick(wb)
                now+=delay
                self.assertEqual(worker.due[4],now)
                self.assertEqual(worker.latest[4]["reason"],"bridge_failed")
                # The bridge includes the shared lease and the 32s panel read.
                # A local timeout must not cut off an admitted read.
                timeout=call.call_args.kwargs["timeout"]
                self.assertEqual(timeout,auto.BRIDGE_SECONDS)
                self.assertGreater(timeout,auto.QUEUE_SECONDS+32)
                self.assertLess(timeout,auto.INTERVAL)

    def test_switches_and_three_account_rotation(self):
        from mediahub import xhs_auto_notifications as auto
        scheduler=auto.DouyinAuto()
        wb=Mock(xhs_auto_token="token",upstream_port=1,source=None,interaction_probe=self.probe)
        self.assertTrue(auto.enabled(self.path,"douyin"))
        self.assertFalse(auto.enabled(self.path,"xhs"))
        from mediahub.interaction_probe import douyin_events,save_observation
        stamp=int(auto.time.time())
        def collect(port,route,*args,**kwargs):
            if route.endswith("account_id=2"):
                return {"state":"no_detail","reason":"count_only"}
            if route.endswith("account_id=6"):
                return {"state":"guarded","reason":"platform_http","blocked_status":429}
            # The real bridge commits before returning its count. Returning
            # a count alone leaves the revision unchanged and cannot wake delivery.
            self.assertEqual(route,auto.DOUYIN_ROUTE+"?account_id=4")
            rows=douyin_events([{"nid":1,"create_time":stamp,"aweme_id":"77",
                "comment":{"comment":{"user":{"nickname":"测试客户"},"cid":"55","text":"咨询"}}}],stamp)
            self.assertTrue(save_observation(self.path,"douyin",4,"notifications",200,"notice_list_v2",1,rows))
            return {"state":"ok","verified_rows":1,"categories":1}
        with patch.object(auto.time,"monotonic",return_value=100) as clock,patch("mediahub.catalog.call",
                side_effect=collect) as call:
            for t in (100,120,140,160,180):
                clock.return_value=t
                scheduler.tick(wb)
            self.assertEqual([c.args[1] for c in call.call_args_list],
                             [auto.DOUYIN_ROUTE+"?account_id="+str(i) for i in (2,4,6)])
            self.assertEqual(scheduler.latest[2]["reason"],"count_only")
            self.assertEqual(scheduler.due[6],180+auto.READ_GUARD)
            wb.interaction_notify_wake.set.assert_called_once()
            wb.comment_notify_wake.set.assert_called_once()
            self.assertEqual(scheduler.due[4],140+auto.ACTIVE_INTERVAL)
            clock.return_value=scheduler.due[4]
            scheduler.tick(wb)
            self.assertEqual(call.call_count,4)
            wb.interaction_notify_wake.set.assert_called_once()
            wb.comment_notify_wake.set.assert_called_once()
            self.probe.configure(True,douyin_auto=False,xhs_auto=True)
            self.assertTrue(auto.enabled(self.path))
            self.assertFalse(auto.enabled(self.path,"douyin"))
            clock.return_value=600
            scheduler.tick(wb)
            self.assertEqual(call.call_count,4)
            self.assertFalse(scheduler.latest)
            self.probe.configure(False,douyin_auto=True)
            self.assertFalse(auto.enabled(self.path,"douyin"))

    def test_only_site_read_requests(self):
        from types import SimpleNamespace
        from mediahub.douyin_auto_notifications import read_request_ok,HOME
        def req(url,method="GET",kind="fetch"):
            return read_request_ok(SimpleNamespace(url=url,method=method,resource_type=kind))
        endpoint=HOME+"aweme/v1/web/notice/"
        self.assertTrue(req(HOME,kind="document"))
        self.assertTrue(req(endpoint+"?cursor=0"))
        self.assertTrue(req(endpoint+"count/"))
        self.assertTrue(req(endpoint+"?is_mark_read=0"))
        for query in ("is_mark_read=1","is_mark_read=0&is_mark_read=1","%69s_mark_read=true",
                      "MARK_READ=1","is_read=","mark_as_read=yes"):
            self.assertFalse(req(endpoint+"?"+query))
            self.assertFalse(req(endpoint+"?"+query,kind="image"))
        for method in ("POST","PUT","DELETE"):
            self.assertFalse(req(endpoint,method))
        for url in (endpoint+"read/",endpoint+"clear/",HOME+"aweme/v1/web/comment/publish/",
                    "https://www.douyin.com.invalid/aweme/v1/web/notice/"):
            self.assertFalse(req(url))

    async def test_account_lease_and_opt_out(self):
        from mediahub import xhs_auto_notifications as auto
        from mediahub import douyin_auto_notifications as dy
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import sys
        lease=Mock()
        account=SimpleNamespace(platform="douyin",status="active",storage_state="local")
        page=Mock(is_closed=Mock(return_value=False),close=AsyncMock())
        ctx=Mock(new_page=AsyncMock(return_value=page))
        runtime=Mock(open_browsers={})
        runtime.browser.context_for=AsyncMock(return_value=ctx)
        runtime.engine.operation_guard.return_value=nullcontext("guarded")
        runtime.browser.visible_action.return_value=nullcontext()
        runtime.engine.risk.preflight.return_value=SimpleNamespace(allowed=True)
        async def run():
            return await auto.read_account(2,runtime,lambda:nullcontext(SimpleNamespace(get=lambda *_:account)),
                object,Mock(),lease,"READ_LIGHT",platform="douyin")
        with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(self.path)}),patch.dict(
                sys.modules,{"app.windowing":Mock()}),patch.object(dy,"collect_page",return_value={"state":"ok","categories":1}) as read:
            lease._lease_is_alive.return_value=True
            self.assertEqual((await run())["state"],"manual_window")
            ctx.new_page.assert_not_awaited()
            lease._lease_is_alive.return_value=False
            self.assertEqual((await run())["state"],"ok")
            read.assert_awaited_once()
            page.close.assert_awaited_once()
            self.probe.configure(True,douyin_auto=False)
            self.assertEqual((await run())["state"],"disabled")
            ctx.new_page.assert_awaited_once()

    async def test_temporary_tab_opens_notice_receives_list_and_blocks_writes(self):
        from mediahub import douyin_auto_notifications as dy
        import time
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("optional: Playwright")
        async with async_playwright() as pw:
            engine=os.getenv("MEDIAHUB_TEST_CHROMIUM") or pw.chromium.executable_path
            if not Path(engine).is_file():
                self.skipTest("optional: install Playwright Chromium first")
            browser=await pw.chromium.launch(executable_path=engine)
            try:
                ctx=await browser.new_context()
                visited=[]
                html="""<html><meta charset="utf-8"><header><button id="open">通知</button></header>
                <div id="preview"></div><script>
                document.getElementById("open").onmouseenter=()=>{
                  fetch('/aweme/v1/web/notice/mark_read/',{method:'POST'}).catch(()=>{});
                  fetch('/aweme/v1/web/notice/count/');
                  fetch('/aweme/v1/web/notice/?cursor=0');
                };
                </script></html>"""
                async def fixture(route):
                    req=route.request
                    visited.append((req.method,req.url))
                    if req.url==dy.HOME:
                        await route.fulfill(content_type="text/html; charset=utf-8",body=html)
                    elif "count/" in req.url:
                        await route.fulfill(json={"interactive_group":[]})
                    else:
                        await route.fulfill(json={"notice_list_v2":[{"nid":"99","create_time":int(time.time()),
                            "comment":{"comment":{"text":"测试评论","user":{"nickname":"客户"}}}}]})
                await ctx.route("**/*",fixture)
                manual=await ctx.new_page()
                for i in (2,4,6,2):
                    temp=await ctx.new_page()
                    res=await dy.collect_page(temp,self.path,i,lambda:True)
                    self.assertEqual(res,{"state":"ok","categories":1,"verified_rows":1,"douyin_read_source":"page"})
                    self.assertTrue(temp.is_closed())
                self.assertEqual(ctx.pages,[manual])
                self.assertEqual(manual.url,"about:blank")
                self.assertTrue(all(m=="GET" and "mark_read" not in u for m,u in visited))
                self.assertEqual(sum("cursor=0" in u for m,u in visited),4)
                data=self.probe.list(None,"douyin",include_work_comments=False)
                self.assertEqual(data["pending"],3)
                self.assertEqual({row["account_id"] for row in data["rows"]},{2,4,6})
                self.assertFalse(panel.AUTO_PAGES)
            finally:
                await browser.close()

    def test_supplement_scope_and_numeric_times(self):
        from mediahub import douyin_auto_notifications as dy
        from mediahub.interaction_probe import douyin_events
        from urllib.parse import parse_qs,urlsplit
        from mediahub.diagnostics import task_detail
        query=urlsplit(dy.FIRST_PAGE)
        self.assertEqual((query.netloc,query.path),("","/aweme/v1/web/notice/"))
        params=parse_qs(query.query)
        self.assertEqual(params["notice_group"],["700"])
        self.assertEqual(params["is_mark_read"],["0"])
        item={"nid_str":"30","create_time":"1797500000000","digg_notice":{"users":[{"nickname":"甲"}]}}
        self.assertEqual(douyin_events([item],1797500001)[0][:4],("30","likes",1797500000,"甲"))
        item["digg_notice"]["users"].append({"nickname":"乙"})
        self.assertEqual(douyin_events([item],1797500001),[])
        logger=Mock()
        for evidence in ("supplement","page","private"):
            task_detail(logger,"interaction_collect","finished",interaction_phase="automation",
                        platform="douyin",douyin_read_source=evidence)
        self.assertIn("supplement",str(logger.info.call_args_list))
        self.assertNotIn("private",str(logger.info.call_args_list))

    async def test_missing_native_detail_triggers_one_read_only_list_request(self):
        from mediahub import douyin_auto_notifications as dy
        from mediahub import xhs_auto_notifications as auto
        from urllib.parse import urlsplit,parse_qs
        import time
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("optional: Playwright")
        async with async_playwright() as pw:
            engine=os.getenv("MEDIAHUB_TEST_CHROMIUM") or pw.chromium.executable_path
            if not Path(engine).is_file():
                self.skipTest("optional: install Playwright Chromium first")
            browser=await pw.chromium.launch(executable_path=engine)
            try:
                ctx=await browser.new_context()
                html="""<html><meta charset="utf-8"><header><button id="open">通知</button></header>
                <div id="panel"></div>
                <script>
                 document.getElementById('open').onmouseenter=()=>{
                   document.getElementById('panel').textContent='互动消息';
                   fetch('/aweme/v1/web/notice/?is_mark_read=1').catch(()=>{});
                 };
                </script></html>"""
                seen=[]
                async def fixture(route):
                    req=route.request
                    if req.url==dy.HOME:
                        await route.fulfill(content_type="text/html; charset=utf-8",body=body)
                        return
                    seen.append((req.method,req.url))
                    if "/notice/count/" in req.url:
                        await route.fulfill(json={"interactive_group":[{"type":3,"count":1}]})
                    elif mode=="limited":
                        await route.fulfill(status=429,body="limited")
                    elif mode=="reject":
                        await route.fulfill(json={"status_code":5,"notice_list":[]})
                    elif mode=="empty":
                        await route.fulfill(json={"status_code":0,"notice_list_v2":[]})
                    else:
                        await route.fulfill(json={"status_code":0,"notice_list":[],"notice_list_v2":[
                            {"nid_str":"2701","create_time":str(int(time.time())),
                             "digg_notice":{"users":[{"nickname":"示例用户"}]}}]})
                await ctx.route("**/*",fixture)
                for mode in ("no_detail","count_only","empty","limited","reject","login"):
                    seen.clear()
                    body=html
                    if mode=="count_only":
                        body=html.replace("notice/?is_mark_read=1","notice/count/")
                    elif mode in ("empty","limited"):
                        body=html.replace("notice/?is_mark_read=1","notice/?cursor=0")
                    elif mode=="login":
                        body=html.replace("互动消息","登录后查看消息")
                    with self.subTest(mode=mode):
                        page=await ctx.new_page()
                        res=await dy.collect_page(page,self.path,2,lambda:auto.enabled(self.path,"douyin"))
                        self.assertTrue(page.is_closed())
                        self.assertTrue(all(method=="GET" and "is_mark_read=1" not in url for method,url in seen))
                        extra=[url for _,url in seen if parse_qs(urlsplit(url).query).get("is_mark_read")==["0"]]
                        self.assertEqual(len(extra),int(mode in ("no_detail","count_only","reject")))
                        if mode in ("no_detail","count_only"):
                            self.assertEqual(res,{"state":"ok","categories":1,"verified_rows":1,
                                                  "douyin_read_source":"supplement"})
                        if mode=="limited":
                            self.assertEqual(res["blocked_status"],429)
                        if mode=="empty":
                            self.assertEqual(res["verified_rows"],0)
                        if mode=="reject":
                            self.assertEqual(res["reason"],"platform_rejected")
                        if mode=="login":
                            self.assertEqual(res["state"],"auth_required")
                data=self.probe.list(None,"douyin",include_work_comments=False)
                self.assertEqual(data["pending"],1)
                self.assertEqual(data["rows"][0]["event_id"],"2701")
            finally:
                await browser.close()
