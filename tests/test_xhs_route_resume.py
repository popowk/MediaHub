"""Resume passive reads on real, account-owned notification page transitions."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mediahub import interaction_probe as probe

HOST="https://www.xiaohongshu.com"
HOME=HOST+"/notification"

class Tab:
    def __init__(self,url):
        self.url=url;self.main_frame=object();self.events={}
    def is_closed(self):return False
    def on(self,event,fn):self.events[event]=fn
    def remove_listener(self,event,fn):
        if self.events.get(event) is fn:self.events.pop(event)


class PassiveResume(unittest.IsolatedAsyncioTestCase):
    async def test_route_transition_requires_main_frame_opt_in_and_existing_native_page(self):
        src=Tab(HOST+"/user/profile/fixture")
        observer=probe.ResidentSignal("unused",lambda:True)
        ctx=SimpleNamespace(pages=[src,Tab("https://foreign.invalid/notification")])
        self.assertEqual(probe.resident_pages(ctx),[])
        observer.refresh_pages(probe.resident_watch_pages(ctx))
        self.assertEqual(set(observer.pages),{src})
        src.url=HOME
        nav=src.events["framenavigated"]
        with patch.object(probe,"capture_enabled",return_value=False):
            nav(src.main_frame);self.assertFalse(observer.event.is_set())
        with patch.object(probe,"capture_enabled",return_value=True):
            nav(object());self.assertFalse(observer.event.is_set())
            probe.XHS_AUTOMATED_PAGES.add(src)
            try:
                nav(src.main_frame);self.assertFalse(observer.event.is_set())
            finally:probe.XHS_AUTOMATED_PAGES.discard(src)
            for other in (HOST+"/verify",HOST+"/login","https://other.example/notification",HOST+"/chat"):
                src.url=other;nav(src.main_frame);self.assertFalse(observer.event.is_set())
            src.url=HOME
            nav(src.main_frame);self.assertTrue(observer.event.is_set())
            self.assertEqual((observer.reason,observer.signals),("notification_navigation",0))
            observer.event.clear()
            nav(src.main_frame);self.assertFalse(observer.event.is_set())
        observer.close();self.assertFalse(src.events)

    async def test_old_list_cannot_mask_missing_page_after_restart_or_quiet_period(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"events.db";store=probe.InteractionProbe(p);store.configure(True)
            accounts=[{"platform":"xhs","id":5,"status":"active","name":"fixture"}]
            with patch("mediahub.catalog.accounts",return_value=accounts):
                now=int(time.time())
                for old,start in [(now-1,now),(now-361,now-400)]:
                    store.diagnostics_started_at=start
                    with closing(sqlite3.connect(p)) as db,db:
                        db.execute("INSERT OR REPLACE INTO interaction_probe VALUES('xhs',5,'likes',200,'messageList',1,?)",(old,))
                    probe.save_resident_status(p,5,"no_notification_page","poll",0,0,0)
                    data=store.list(None,"xhs","5")
                    self.assertEqual(data["source_status"],[{"platform":"xhs","state":"resident_page_missing"}])
                    self.assertEqual(data["observations"][0]["rows_count"],1)
                probe.save_observation(p,"xhs",5,"likes",200,"messageList",1)
                self.assertEqual(store.list(None,"xhs","5")["source_status"][0]["state"],"list_seen")

    async def test_existing_page_spa_navigation_and_delayed_state_resumes_without_new_request(self):
        try:from playwright.async_api import async_playwright
        except ImportError:self.skipTest("Playwright unavailable")
        async with async_playwright() as driver:
            binary=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or driver.chromium.executable_path
            if not Path(binary).is_file():self.skipTest("Chromium unavailable")
            browser=await driver.chromium.launch(executable_path=binary,args=["--disable-background-networking"])
            try:
                ctx=await browser.new_context(); requests=[]
                async def fixture(route):
                    requests.append((route.request.method,route.request.resource_type))
                    await route.fulfill(status=200,content_type="text/html",body="<html><body>fixture</body></html>")
                await ctx.route("**/*",fixture)
                page=await ctx.new_page();await page.goto(HOST+"/user/profile/fixture")
                with tempfile.TemporaryDirectory() as tmp:
                    p=Path(tmp)/"synthetic.db";db=probe.InteractionProbe(p);db.configure(True)
                    with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(p)}):
                        probe.attach(ctx,SimpleNamespace(platform="xhs",account_id=5))
                        try:
                            def status():
                                with closing(sqlite3.connect(p)) as conn:
                                    return conn.execute("SELECT page_state,wake_reason,page_rows FROM interaction_resident_status WHERE account_id=5").fetchone()
                            for _ in range(100):
                                if status():break
                                await asyncio.sleep(.025)
                            self.assertEqual(status(),("no_notification_page","poll",0))
                            before=list(requests)
                            await page.evaluate("""() => {
                              history.pushState({}, '', '/notification');
                              setTimeout(() => {window.__INITIAL_STATE__={notification:{notificationMap:{
                                likes:{messageList:[{id:'fixture-1',title:'fixture',time:Math.floor(Date.now()/1000)}]}}}};}, 1050);
                            }""")
                            # Fails with the previous observer (up to 30s, or a user action).
                            for _ in range(100):
                                if status()==("notification_rows_seen","notification_navigation",1):break
                                await asyncio.sleep(.05)
                            self.assertEqual(status(),("notification_rows_seen","notification_navigation",1))
                            self.assertEqual(requests,before)
                            with closing(sqlite3.connect(p)) as conn:
                                self.assertEqual(conn.execute("SELECT platform,account_id,event_id FROM interaction_event").fetchall(),
                                                 [("xhs",5,"fixture-1")])
                        finally:probe.detach(ctx)
                await ctx.close()
            finally:await browser.close()
