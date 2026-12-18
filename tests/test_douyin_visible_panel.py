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
