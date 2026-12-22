"""Regressions for the .703 account log: site worker, no notifications tab."""
import asyncio
import os
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub import xhs_auto_notifications as auto
from mediahub import xhs_worker_scope as sw
from mediahub.diagnostics import task_detail
from mediahub.interaction_probe import InteractionProbe
from mediahub.logs import log_issue_summary
from test_xhs_auto_notifications import Page, RegistrationSession


def row(scope):return {"scopeURL":scope,"isDeleted":False}

def worker(scope):
    return SimpleNamespace(url="https://www.xiaohongshu.com/script/app-sw.js",evaluate=AsyncMock(return_value=scope))


class WorkerScope(unittest.IsolatedAsyncioTestCase):
    def test_document_family_matches_registration_not_script_directory(self):
        base="https://www.xiaohongshu.com"
        for scope in ("/","/notif","/notification","/notification/","/notification//","/notification?filter=all"):
            self.assertEqual(sw.scope_relation(base+scope),"covered")
        for scope in ("/explore/","/notification-other","/notification/child"):
            self.assertEqual(sw.scope_relation(base+scope),"disjoint")
        self.assertEqual(sw.scope_relation("https://creator.xiaohongshu.com/"),"foreign")
        for malformed in ("https://private@www.xiaohongshu.com/","https://mal formed.invalid/"):
            self.assertEqual(sw.scope_relation(malformed),"unknown")

    def test_extension_workers_are_separate_origins(self):
        own=worker("https://www.xiaohongshu.com/")
        ext="chrome-extension://"+"a"*32
        ctx=SimpleNamespace(service_workers=[SimpleNamespace(url=ext+"/worker.js"),own])
        self.assertEqual(sw.live_workers(ctx),(own,))
        for invalid in (ext+"@www.xiaohongshu.com/","chrome-extension://unknown/sw.js","",None):
            ctx.service_workers=[SimpleNamespace(url=invalid)]
            self.assertIsNone(sw.live_workers(ctx))

    async def test_read_only_private_tab_with_site_worker(self):
        base="https://www.xiaohongshu.com/"
        class Session(RegistrationSession):
            async def send(self,name,params=None):
                if name=="Network.enable":
                    self.sent.append(name)
                    return {}
                if name=="Network.setBypassServiceWorker" and params=={"bypass":True}:
                    self.sent.append(name)
                    return {}
                return await super().send(name)
        for rows in ([],[row(base)]):
            p=Page()
            session=Session(rows)
            p.context.new_cdp_session=AsyncMock(return_value=session)
            emit=p.emit
            def refresh(*args):
                # The registration may first appear or be reported again
                # while opening the notification page.
                session.callbacks["ServiceWorker.workerRegistrationUpdated"]({"registrations":[row(base)]})
                p.context.service_workers=[worker(base)]
                emit(*args)
            p.emit=refresh
            with tempfile.TemporaryDirectory() as tmp:
                db=Path(tmp)/"test.sqlite"
                InteractionProbe(db).configure(True,xhs_auto=True)
                result=await auto.collect_page(p,db,5,lambda:True,private_tab=True)
                self.assertEqual(result["categories"],3)
                self.assertEqual(result["state"],"ok")
                self.assertEqual(session.sent,["ServiceWorker.enable","Network.enable","Network.setBypassServiceWorker"])
                session.detach.assert_awaited_once()

    async def test_private_tab_never_overrides_missing_evidence(self):
        base="https://www.xiaohongshu.com/"
        for case in ("no_ack","malformed","lost","not_blank","worker_response"):
            p=Page()
            session=RegistrationSession([row(base)])
            original=session.send
            async def send(name,params=None):
                if name=="ServiceWorker.enable":
                    return await original(name)
                if case=="lost":
                    session.callbacks["close"]()
                if case=="malformed":
                    session.callbacks["ServiceWorker.workerRegistrationUpdated"]({"registrations":[{}]})
                return None if case=="no_ack" else {}
            session.send=send
            p.context.new_cdp_session=AsyncMock(return_value=session)
            if case=="not_blank":
                p.url=base
            if case=="worker_response":
                p.emit=lambda *_:p.handlers["response"](SimpleNamespace(request=SimpleNamespace(
                    method="GET",frame=p.main_frame),from_service_worker=True))
            with patch.object(auto,"save_observation") as save:
                result=await auto.collect_page(p,"unused",5,lambda:True,private_tab=True)
                self.assertEqual(result["reason"],sw.UNVERIFIED if case in ("lost","malformed") else sw.COVERED)
                save.assert_not_called()
                if case!="worker_response":
                    p.route.assert_not_awaited()

    async def test_disjoint_worker_allows_three_native_lists_without_manual_page(self):
        p=Page(); base="https://www.xiaohongshu.com"
        # Its script lives at an unrelated path; the *registered* scope is
        # decisive. A deleted old registration is not a live controller.
        session=RegistrationSession([row(base+"/assets/"),{"scopeURL":base+"/","isDeleted":True}])
        w=worker(base+"/assets/");p.context.service_workers=[w]
        p.context.new_cdp_session=AsyncMock(return_value=session)
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"test.sqlite"; cfg=InteractionProbe(db);cfg.configure(True,xhs_auto=True)
            result=await auto.collect_page(p,db,5,lambda:True)
            self.assertEqual(result,{"state":"ok","categories":3,"worker_scope":"disjoint"})
            self.assertEqual(p.clicks,["likes","connections"])
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("select count(*) from interaction_probe").fetchone()[0],3)
        self.assertEqual(session.sent,["ServiceWorker.enable"])
        w.evaluate.assert_awaited_once_with("() => self.registration.scope")
        session.detach.assert_awaited_once()

    async def test_covering_dormant_broken_or_unverified_registrations_do_not_navigate(self):
        base="https://www.xiaohongshu.com"
        for rows,live,reason in [
            ([row(base+"/")],[],sw.COVERED), # registered but currently asleep
            ([row(base+"/chat/")],[worker(base+"/")],sw.COVERED), # snapshot-vs-worker disagreement
            ([row(base+"/notification/")],[worker(base+"/chat/")],sw.COVERED),
            ([],[worker(base+"/chat/")],sw.UNVERIFIED), # missing inventory evidence
            ([{"scopeURL":None,"isDeleted":False}],[],sw.UNVERIFIED),
        ]:
            p=Page();s=RegistrationSession(rows);p.context.service_workers=live;p.goto=AsyncMock()
            p.context.new_cdp_session=AsyncMock(return_value=s)
            res=await auto.collect_page(p,"unused",5,lambda:True)
            self.assertEqual(res,{"state":"unsupported","categories":0,"reason":reason})
            p.goto.assert_not_awaited();p.route.assert_not_awaited();s.detach.assert_awaited_once()

        for missing in (None,AsyncMock(side_effect=RuntimeError("private"))):
            p=Page();p.context.new_cdp_session=missing;p.goto=AsyncMock()
            self.assertEqual((await auto.collect_page(p,"unused",5,lambda:True))["reason"],sw.UNVERIFIED)
            p.goto.assert_not_awaited()

    async def test_registration_change_worker_replacement_and_lost_session_stop(self):
        base="https://www.xiaohongshu.com/"
        for case,reason in [("change",sw.COVERED),("replacement",sw.CHANGED),("detach",sw.UNVERIFIED)]:
            p=Page();s=RegistrationSession([row(base+"chat/")]);w=worker(base+"chat/")
            p.context.service_workers=[w];p.context.new_cdp_session=AsyncMock(return_value=s)
            def changed(*_):
                if case=="change":
                    s.callbacks["ServiceWorker.workerRegistrationUpdated"]({"registrations":[row(base)]})
                elif case=="replacement":p.context.service_workers=[worker(base+"chat/")]
                else:s.callbacks["close"]()
            p.emit=changed
            with patch.object(auto,"save_observation") as save:
                self.assertEqual((await auto.collect_page(p,"unused",5,lambda:True))["reason"],reason)
                save.assert_not_called()
            self.assertEqual(p.clicks,[])

    def test_normal_scheduling_not_counted_as_platform_incident(self):
        logger=Mock()
        for outcome,why,signal in [("guarded","preflight","operation_pacing"),("guarded","preflight","kind_gap"),
                                   ("guarded","preflight","cooldown"),("unsupported",sw.COVERED,""),
                                   ("unsupported",sw.UNVERIFIED,"")]:
            task_detail(logger,"interaction_collect","finished",platform="xhs",interaction_phase="automation",
                        interaction_auto=outcome,xhs_auto_reason=why,defer_reason=signal,
                        worker_scope="https://private.invalid")
        entries=["2026-12-18 09:43:28,000 INFO detail "+c.args[1] for c in logger.info.call_args_list]
        self.assertIn('"defer_reason":"operation_pacing"',entries[0]);self.assertNotIn("private",str(entries))
        self.assertEqual({e["reason"] for e in log_issue_summary(entries)["issues"]},
                         {"平台风险冷却中",auto.AUTO_ISSUES[sw.COVERED],auto.AUTO_ISSUES[sw.UNVERIFIED]})

    async def test_real_chromium_reads_browser_scopes_even_from_a_different_tab(self):
        try:from playwright.async_api import async_playwright
        except ImportError:self.skipTest("Playwright unavailable")
        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); js=self.path=="/worker.js"
                self.send_header("Content-Type","application/javascript" if js else "text/html")
                self.end_headers();self.wfile.write(b'self.addEventListener("fetch",e=>e.respondWith(new Response("from worker")));' if js else b'fixture')
            def log_message(self,*_):pass
        async with async_playwright() as driver:
            binary=os.environ.get("MEDIAHUB_TEST_CHROMIUM") or shutil.which("google-chrome") or driver.chromium.executable_path
            if not Path(binary).is_file():self.skipTest("Chromium unavailable")
            browser=await driver.chromium.launch(executable_path=binary,args=["--disable-background-networking"])
            try:
                with ThreadingHTTPServer(("127.0.0.1",0),Fixture) as site:
                    thread=threading.Thread(target=site.serve_forever,daemon=True);thread.start()
                    try:
                        origin=f"http://127.0.0.1:{site.server_port}"
                        ctx=await browser.new_context(); setup=await ctx.new_page();await setup.goto(origin)
                        await setup.evaluate("navigator.serviceWorker.register('/worker.js',{scope:'/assets/'}).then(()=>true)")
                        self.assertTrue(ctx.service_workers)
                        temporary=await ctx.new_page();g=sw.WorkerScopeGuard(ctx,origin+"/notification")
                        try:
                            await g.prepare(temporary.main_frame)
                            self.assertTrue(g.disjoint);self.assertEqual(g.block(),"")
                            # Same exact script, different registration scope. The
                            # browser now reports it can control this document.
                            await setup.evaluate("navigator.serviceWorker.register('/worker.js',{scope:'/'}).then(()=>true)")
                            for _ in range(40):
                                if g.reason==sw.COVERED:break
                                await asyncio.sleep(.05)
                            self.assertEqual(g.reason,sw.COVERED)
                            self.assertEqual(temporary.url,"about:blank")
                        finally:await g.close()
                        # A new pass must reject before requesting the document.
                        g=sw.WorkerScopeGuard(ctx,origin+"/notification")
                        try:
                            await g.prepare(temporary.main_frame);self.assertEqual(g.block(),sw.COVERED)
                        finally:await g.close()
                        self.assertEqual(len(await setup.evaluate("navigator.serviceWorker.getRegistrations().then(r=>r.map(x=>x.scope))")),2)
                        await setup.evaluate("navigator.serviceWorker.ready.then(()=>true)")
                        regular=await ctx.new_page()
                        self.assertTrue((await regular.goto(origin+"/notification")).from_service_worker)
                        g=sw.WorkerScopeGuard(ctx,origin+"/notification")
                        try:
                            await g.prepare(temporary.main_frame)
                            await g.isolate_blank_tab(temporary)
                            self.assertTrue(g.network_only)
                            await temporary.route("**/*",lambda route:route.continue_())
                            response=await temporary.goto(origin+"/notification")
                            self.assertFalse(response.from_service_worker)
                            self.assertEqual(await response.text(),"fixture")
                            self.assertEqual(g.block(),"")
                            self.assertTrue((await regular.reload()).from_service_worker)
                        finally:
                            await g.close()
                        await ctx.close()
                    finally:
                        await asyncio.to_thread(site.shutdown);thread.join()
            finally:await browser.close()
