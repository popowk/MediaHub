"""Replay the real count-only/closed sequence without any platform traffic."""
from contextlib import closing
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from mediahub import douyin_panel as panel
from mediahub.interaction_probe import InteractionProbe, attach, detach, save_observation
from mediahub.logs import log_issue_summary


class CountAndClosed(unittest.TestCase):
    def test_same_account_and_recent_panel_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch("time.time",return_value=1001000) as now:
            p=InteractionProbe(Path(tmp)/"i.db")
            p.configure(True)
            shape={"interactive_group":["array"],"interactive_group[].type":["integer"]}
            now.return_value+=10
            panel.store(p.path,1,"closed",[])
            now.return_value+=30
            panel.store(p.path,2,"closed",[])
            for n in (1,2,3):
                save_observation(p.path,"douyin",n,"unread_count",200,"count_shape",None,shape=shape)
            logger=Mock();p.tick(logger)
            records=[json.loads(c.args[1]) for c in logger.info.call_args_list if c.args[0]=="interaction detail %s"]
            counts={r["account_id"]:r for r in records if r.get("category")=="unread_count"}
            self.assertEqual(counts[2]["panel_sample"],"closed")
            self.assertNotIn("panel_sample",counts[1]);self.assertNotIn("panel_sample",counts[3])
            summary=log_issue_summary(['2026-12-18 10:42:26,256 INFO interaction detail '+json.dumps(r) for r in counts.values()])
            reasons={r["reason"]:r["count"] for r in summary["issues"]}
            self.assertEqual(reasons,{"仅见未读分组，同期采样未见互动面板":1,"仅见未读分组，未确认总数或通知明细":2})


try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright=None


@unittest.skipUnless(async_playwright,"optional: Playwright")
class CachedPanel(unittest.IsolatedAsyncioTestCase):
    async def test_brief_real_render_no_detail_request_is_captured_between_polls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"i.db";probe=InteractionProbe(path);probe.configure(True)
            async with async_playwright() as pw:
                engine=os.getenv("MEDIAHUB_TEST_CHROMIUM") or pw.chromium.executable_path
                if not Path(engine).is_file():self.skipTest("optional: install Playwright Chromium")
                browser=await pw.chromium.launch(executable_path=engine)
                try:
                    context=await browser.new_context(viewport={"width":1200,"height":760})
                    page=await context.new_page();requests=[]
                    async def fixture(route):
                        requests.append(route.request.url)
                        await route.fulfill(content_type="text/html; charset=utf-8",body="<html><body><main>主页</main></body></html>")
                    await context.route("**/*",fixture)
                    await page.goto("https://www.douyin.com/user/self")
                    expected=list(requests)
                    with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(path)}):
                        attach(context,SimpleNamespace(account_id=2,platform="douyin"))
                        try:
                            loop=asyncio.get_running_loop();first=loop.time()+3
                            while loop.time()<first:
                                with closing(sqlite3.connect(path)) as db:
                                    rec=db.execute("select state from interaction_douyin_panel where account_id=2").fetchone()
                                if rec==("closed",):break
                                await asyncio.sleep(.03)
                            self.assertEqual(rec,("closed",))
                            # This represents the user's native panel opening. It
                            # disappears in under 2s without a new HTTP response.
                            await page.evaluate("""()=>setTimeout(()=>{
                              const box=document.createElement('aside');
                              box.style='position:fixed;right:10px;top:10px;width:340px';
                              box.innerHTML='<div><b>互动消息</b> <span>全部消息</span></div><ul><li><b>样例账号</b><p>赞了你的作品</p><time>昨天</time></li></ul>';
                              document.body.append(box);setTimeout(()=>box.remove(),1400);
                            },180)""")
                            loop=asyncio.get_running_loop();until=loop.time()+4
                            while loop.time()<until:
                                with closing(sqlite3.connect(path)) as db:
                                    rec=db.execute("select state,items from interaction_douyin_panel where account_id=2").fetchone()
                                if rec and rec[0]=="rows":break
                                await asyncio.sleep(.04)
                            self.assertTrue(rec and rec[0]=="rows",rec)
                            self.assertEqual(json.loads(rec[1])[0]["actor"],"样例账号")
                            self.assertEqual(requests,expected)
                            with closing(sqlite3.connect(path)) as db:
                                for table in ("interaction_event","interaction_delivery","interaction_probe"):
                                    self.assertEqual(db.execute("select count(*) from "+table).fetchone()[0],0)
                        finally:
                            detach(context);await asyncio.sleep(.1)
                finally:
                    await browser.close()

    async def test_new_tab_after_idle_can_show_and_dismiss_cached_panel(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"i.db";probe=InteractionProbe(path);probe.configure(True)
            async with async_playwright() as pw:
                engine=os.getenv("MEDIAHUB_TEST_CHROMIUM") or pw.chromium.executable_path
                if not Path(engine).is_file():self.skipTest("optional: install Playwright Chromium")
                browser=await pw.chromium.launch(executable_path=engine)
                try:
                    context=await browser.new_context(viewport={"width":1200,"height":760})
                    urls=[]
                    async def fixture(route):
                        urls.append(route.request.url)
                        html="""<aside style="width:320px"><div><b>互动消息</b> <span>全部消息</span></div>
                        <ul><li><b>新标签账号</b><p>关注了你</p><time>今天</time></li></ul></aside>
                        <script>setTimeout(()=>document.querySelector('aside').remove(),2300)</script>"""
                        await route.fulfill(content_type="text/html; charset=utf-8",body=html)
                    await context.route("**/*",fixture)
                    with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(path)}):
                        # Attach before any page exists; no platform network
                        # event or periodic scan occurs during this short view.
                        attach(context,SimpleNamespace(account_id=2,platform="douyin"))
                        try:
                            await asyncio.sleep(.06)
                            page=await context.new_page()
                            await page.goto("https://www.douyin.com/user/self")
                            loop=asyncio.get_running_loop();until=loop.time()+3
                            rec=None
                            while loop.time()<until:
                                with closing(sqlite3.connect(path)) as db:
                                    rec=db.execute("select items from interaction_douyin_panel where account_id=2 and state='rows'").fetchone()
                                if rec:break
                                await asyncio.sleep(.04)
                            self.assertTrue(rec)
                            self.assertEqual(json.loads(rec[0])[0]["actor"],"新标签账号")
                            self.assertEqual(urls,["https://www.douyin.com/user/self"])
                            with closing(sqlite3.connect(path)) as db:
                                for table in ("interaction_event","interaction_delivery"):
                                    self.assertEqual(db.execute("select count(*) from "+table).fetchone()[0],0)
                        finally:
                            detach(context);await asyncio.sleep(.12)
                finally:
                    await browser.close()
