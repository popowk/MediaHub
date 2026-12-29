import asyncio
from contextlib import asynccontextmanager, closing, nullcontext
import json
import os
import sqlite3
import sys
import time
from urllib.error import HTTPError
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub import xhs_auto_notifications as auto
from mediahub.interaction_probe import InteractionProbe, save_resident_status
from mediahub.logs import log_issue_summary


def req(url,method="GET",kind="xhr",frame=None):
    return SimpleNamespace(url=url,method=method,resource_type=kind,frame=frame)


class RegistrationSession:
    def __init__(self,rows=()):
        self.rows=list(rows);self.callbacks={};self.sent=[];self.detach=AsyncMock()
    def on(self,name,fn):self.callbacks[name]=fn
    async def send(self,name):
        self.sent.append(name)
        if name!="ServiceWorker.enable":raise AssertionError(name)
        self.callbacks["ServiceWorker.workerRegistrationUpdated"]({"registrations":self.rows})


class Page:
    def __init__(self,labels=True):
        self.url="about:blank";self.main_frame=object();self.context=SimpleNamespace(
            service_workers=[],new_cdp_session=AsyncMock(return_value=RegistrationSession()))
        self.labels=labels;self.handlers={};self.clicks=[]
        self.route=AsyncMock();self.unroute=AsyncMock()
    def is_closed(self):return False
    def on(self,key,fn):self.handlers[key]=fn
    def remove_listener(self,key,fn):self.handlers.pop(key,None)
    async def goto(self,url,**opts):
        self.url=url
        if url==auto.HOME:self.emit("mentions")
    def emit(self,category,status=200):
        path="https://edith.xiaohongshu.com/api/sns/web/v1/you/"+category
        self.handlers["response"](SimpleNamespace(request=req(path,frame=self.main_frame),url=path,status=status,
                                header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=b'{"data":{"messageList":[]}}')))
    def get_by_role(self,role,*,name=None,exact=False):
        category=next((key for key,labels in auto.LABELS.items() if name and name.fullmatch(labels[0]+" 99+")),None)
        async def click(**opts):
            self.clicks.append(category)
            self.emit(category)
        return SimpleNamespace(count=AsyncMock(return_value=int(self.labels and category is not None and role=="tab")),
                               is_visible=AsyncMock(return_value=True),click=click)


class NotificationReadBoundary(unittest.IsolatedAsyncioTestCase):
    def test_request_guard_denies_platform_writes_and_unknown_gets(self):
        likes="https://edith.xiaohongshu.com/api/sns/web/v1/you/likes"
        self.assertTrue(auto.read_request_ok(req(likes)))
        self.assertTrue(auto.read_request_ok(req(likes,"OPTIONS","other")))
        self.assertFalse(auto.read_request_ok(req(likes,"POST")))
        self.assertFalse(auto.read_request_ok(req("https://edith.xiaohongshu.com/api/mark-read")))
        self.assertFalse(auto.read_request_ok(req("https://counterfeit.invalid/api/sns/web/v1/you/likes")))
        self.assertFalse(auto.read_request_ok(req("https://www.xiaohongshu.com/login",kind="document")))
        self.assertTrue(auto.read_request_ok(req(auto.HOME,kind="document")))

    async def test_fresh_browser_pass_reads_three_categories_without_manual_tab(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"notifications.sqlite"
            state=InteractionProbe(path)
            state.configure(True,xhs_auto=True)
            page=Page()
            result=await auto.collect_page(page,path,4,lambda:True)
            self.assertEqual(result,{"state":"ok","categories":3})
            self.assertEqual(page.clicks,["likes","connections"])
            self.assertEqual(page.url,"about:blank")
            self.assertEqual(page.handlers,{})
            self.assertNotIn(page,auto.XHS_AUTOMATED_PAGES)
            page.unroute.assert_awaited_once()

    async def test_inflight_category_is_drained_before_switch_without_another_request(self):
        page=Page()
        emit=page.emit
        async def slow_body():
            await asyncio.sleep(1.65)
            if page.clicks:
                raise ConnectionError("tab changed")
            return b'{"data":{"messageList":[]}}'
        def send(category):
            if category!="mentions":
                return emit(category)
            emit(category)  # A fast empty list must not hide an in-flight list.
            url="https://edith.xiaohongshu.com/api/sns/web/v1/you/mentions"
            page.handlers["response"](SimpleNamespace(request=req(url,frame=page.main_frame),url=url,status=200,
                header_value=AsyncMock(return_value=None),body=slow_body))
        page.emit=send
        with patch.object(auto,"save_observation",return_value=True):
            result=await auto.collect_page(page,"unused",4,lambda:True)
        self.assertEqual(result,{"state":"ok","categories":3})
        self.assertEqual(page.clicks,["likes","connections"])

    async def test_unknown_layout_or_platform_rejection_does_not_click_retry(self):
        for selector,status,result in [
                (False,200,{"state":"partial","categories":1,"reason":"partial_tabs"}),
                (True,429,{"state":"guarded","categories":0,"blocked_status":429,"reason":"platform_http"})]:
            page=Page(selector)
            if status==429:
                raw=page.emit
                page.emit=lambda category:raw(category,status)
            with patch.object(auto,"save_observation",return_value=True):
                self.assertEqual(await auto.collect_page(page,"unused",4,lambda:True),result)
            self.assertFalse(page.clicks)

    def test_opt_in_stops_with_master_switch_and_scheduler_spaces_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"notifications.sqlite"
            probe=InteractionProbe(path)
            probe.configure(True)
            self.assertFalse(auto.enabled(path))
            self.assertFalse(auto.save_observation(path,"xhs",2,"likes",200,"messageList",0,require_xhs_auto=True))
            probe.configure(True,xhs_auto=True)
            self.assertTrue(auto.enabled(path))
            cfg=auto.XHSAuto()
            client=SimpleNamespace(xhs_auto_token="secret",interaction_probe=probe,upstream_port=9999,source="db",
                                   logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
            with patch("mediahub.catalog.accounts",return_value=[{"id":2,"status":"active"},{"id":4,"status":"active"}]),patch(
                 "mediahub.catalog.call",return_value={"state":"auth_required","categories":0}) as call,patch.object(auto.time,"monotonic",return_value=400) as clock:
                cfg.tick(client);self.assertEqual(call.call_count,1)
                self.assertGreater(cfg.due[2],400+auto.INTERVAL)
                clock.return_value=420;cfg.tick(client);self.assertEqual(call.call_count,1)
                clock.return_value=450;cfg.tick(client);self.assertEqual(call.call_count,2)
                probe.configure(False)
                clock.return_value=550;cfg.tick(client);self.assertEqual(call.call_count,2)


class AutoNotificationRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path=Path(directory.name)/"notifications.sqlite"
        self.probe=InteractionProbe(self.path)
        self.probe.configure(True,xhs_auto=True)

    def test_badges_do_not_relax_category_match_to_arbitrary_text(self):
        pattern=auto.badge_pattern(auto.LABELS["mentions"])
        for text in ("评论和@","评论和＠ 6","评论和@消息99+"):
            self.assertIsNotNone(pattern.search(text))
        for text in ("收到评论和@","评论和@234567","评论和@消息 删除"):
            self.assertIsNone(pattern.search(text))

    async def test_late_tab_group_uses_same_page_and_validates_three_categories(self):
        page=Page(False)
        raw=page.goto
        async def delayed(url,**options):
            if url==auto.HOME:
                page.url=url  # No initial response or rendered rows.
            else:
                await raw(url,**options)
        page.goto=AsyncMock(side_effect=delayed)
        wait=asyncio.sleep
        async def mount(delay):
            if delay==.5:
                page.labels=True
            await wait(0)
        with patch.object(auto.asyncio,"sleep",side_effect=mount):
            result=await auto.collect_page(page,self.path,5,lambda:True)
        self.assertEqual(result,{"state":"ok","categories":3})
        self.assertEqual(page.clicks,["likes","connections","mentions"])
        self.assertEqual([c.args[0] for c in page.goto.await_args_list],[auto.HOME,"about:blank"])

    async def test_unrelated_worker_does_not_disable_notifications(self):
        page=Page()
        page.context.service_workers=[SimpleNamespace(url="https://creator.xiaohongshu.com/sw.js")]
        self.assertEqual((await auto.collect_page(page,self.path,5,lambda:True))["categories"],3)
        self.assertEqual(page.clicks,["likes","connections"])

    async def test_unknown_or_current_origin_workers_stop_before_navigation(self):
        for worker,reason in [(object(),"service_worker_unknown"),
                              (SimpleNamespace(url="https://www.xiaohongshu.com:443/sw.js"),"service_worker_scope_unknown")]:
            page=Page()
            page.context.service_workers=[worker]
            page.goto=AsyncMock()
            self.assertEqual((await auto.collect_page(page,self.path,5,lambda:True))["reason"],reason)
            page.goto.assert_not_awaited()

    async def test_rendered_data_without_http_is_deduplicated_and_no_false_empty_category(self):
        page=Page(False)
        page.emit=lambda category:None
        event={"id":"event-123","time":int(time.time()),"title":"private"}
        snapshot={"sampleKind":"notification","mentions":{"messageList":[event,event]},
                  "likes":{"messageList":[]},"connections":{"messageList":[dict(event,id="evt-2")]}}
        page.evaluate=AsyncMock(return_value=snapshot)
        with patch.object(auto.asyncio,"sleep",new=AsyncMock()):
            for _ in range(2):
                result=await auto.collect_page(page,self.path,5,lambda:True)
                self.assertEqual(result,{"state":"partial","categories":2,"verified_rows":2,
                                         "snapshot_categories":2,"http_categories":0,"reason":"partial_tabs"})
                self.assertNotIn("private",str(result))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM interaction_event").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM interaction_probe").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT revision FROM interaction_revision WHERE id=1").fetchone()[0],2)

    async def test_login_guard_or_worker_change_never_click_or_commit(self):
        for case in ("worker","guest","401","redirect","disabled","rejected"):
            page=Page()
            permitted=True
            async def goto(url,**opts):
                nonlocal permitted
                page.url=url
                if url!=auto.HOME:return
                if case=="worker":
                    page.context.service_workers=[SimpleNamespace(url="https://www.xiaohongshu.com/sw")]
                elif case=="redirect":
                    page.url="https://www.xiaohongshu.com/verify"
                elif case=="disabled":
                    permitted=False
                elif case=="401":
                    return SimpleNamespace(status=401)
                else:
                    link="https://edith.xiaohongshu.com/api/sns/web/"+("v2/user/me" if case=="guest" else "v1/you/likes")
                    raw=b'{"data":{"guest":true}}' if case=="guest" else b'{"success":false}'
                    page.handlers["response"](SimpleNamespace(request=req(link,frame=page.main_frame),url=link,status=200,
                                              header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=raw)))
            page.goto=goto
            page.evaluate=AsyncMock()
            with patch.object(auto,"save_observation") as save:
                out=await auto.collect_page(page,self.path,5,lambda:permitted)
                self.assertEqual(out["state"],{"worker":"unsupported","disabled":"disabled",
                                                "rejected":"guarded"}.get(case,"auth_required"))
                save.assert_not_called()
            self.assertFalse(page.clicks)
            page.evaluate.assert_not_awaited()
            self.assertNotIn(page,auto.XHS_AUTOMATED_PAGES)

    async def test_isolated_tab_only_and_account_guard_are_both_required(self):
        account=SimpleNamespace(platform="xhs",status="active",storage_state="private")
        leases=Mock()
        leases._lease_is_alive.return_value=False
        profiles=Mock()
        profiles._xhs_has_read_login_state.return_value=True
        runtime=SimpleNamespace(open_browsers={},engine=Mock(),browser=Mock())
        identity=object()
        runtime.browser.identity_for.return_value=identity
        @asynccontextmanager
        async def lease(*args,**opts):
            yield identity
        runtime.engine.operation_guard=lease
        runtime.browser.visible_action=lease
        page=Page()
        page.close=AsyncMock()
        context=SimpleNamespace(service_workers=[],new_page=AsyncMock(return_value=page))
        runtime.browser.context_for=AsyncMock(return_value=context)
        risk=runtime.engine.risk
        async def run():
            return await auto.read_account(5,runtime,lambda:nullcontext(SimpleNamespace(get=lambda *_:account)),
                                           object,profiles,leases,"READ_LIGHT")
        with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(self.path)}),patch.dict(
                sys.modules,{"app.windowing":Mock()}):
            risk.preflight.side_effect=[SimpleNamespace(allowed=True),SimpleNamespace(allowed=False,signal="cooldown")]
            self.assertEqual((await run())["defer_reason"],"cooldown")
            runtime.browser.context_for.assert_not_awaited()
            risk.preflight.side_effect=None
            risk.preflight.return_value=SimpleNamespace(allowed=True)
            leases._lease_is_alive.return_value=True
            self.assertEqual((await run())["state"],"manual_window")
            leases._lease_is_alive.return_value=False
            @asynccontextmanager
            async def slow(*args,**kw):
                await asyncio.sleep(60)
                yield identity
            runtime.engine.operation_guard=slow
            with patch.object(auto,"QUEUE_SECONDS",.01):
                self.assertEqual(await run(),{"state":"guarded","categories":0,
                                              "reason":"account_guard","defer_reason":"busy"})
            runtime.browser.context_for.assert_not_awaited()
            risk.record_failure.assert_not_called()
            runtime.engine.operation_guard=lease
            context.service_workers=[object()]
            self.assertEqual((await run())["reason"],"service_worker_unknown")
            context.new_page.assert_not_awaited()
            context.service_workers=[]
            self.assertEqual((await run())["state"],"ok")
            risk.record_success.assert_called_once_with(5,"READ_LIGHT")
            context.new_page.assert_awaited_once()
            page.close.assert_awaited_once()

    def test_actual_worker_coverage_is_exposed_only_for_current_xhs_account(self):
        worker=auto.XHSAuto()
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        options=[{"id":5,"platform":"xhs"},{"id":6,"platform":"xhs"},{"id":5,"platform":"douyin"}]
        covered={"state":"unsupported","categories":0,"reason":"service_worker_scope_match"}
        with patch.object(auto.time,"monotonic",return_value=100), patch("mediahub.catalog.accounts",
                return_value=[{"id":5,"status":"active"}]), patch("mediahub.catalog.call",return_value=covered):
            worker.tick(wb)
            self.assertEqual(worker.passive_accounts(options),[5])
            self.assertEqual(worker.passive_accounts(options,"6"),[])
            self.assertEqual(worker.due[5],100+auto.INTERVAL)
            with patch.object(auto,"enabled",return_value=False):
                worker.next_tick=0
                worker.tick(wb)
            self.assertEqual(worker.passive_accounts(options),[])
        with patch.object(auto.time,"monotonic",return_value=200), patch("mediahub.catalog.accounts",
                return_value=[{"id":5,"status":"active"}]), patch("mediahub.catalog.call",return_value=covered):
            worker.due.clear()
            worker.tick(wb)
            self.assertEqual(worker.passive_accounts(options),[5])
        with patch.object(auto.time,"monotonic",return_value=200+auto.INTERVAL+61):
            self.assertEqual(worker.passive_accounts(options),[])

    def test_missing_tabs_retry_once_until_verified_and_never_shorten_platform_guard(self):
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        worker=auto.XHSAuto()
        missing={"state":"selector_missing","categories":0}
        with patch.object(auto.time,"monotonic",return_value=100) as clock, patch("mediahub.catalog.accounts",
                return_value=[{"id":5,"status":"active"}]), patch("mediahub.catalog.call") as read:
            for reply,delay in ((missing,auto.INTERVAL),(missing,auto.READ_GUARD),
                                ({"state":"ok","categories":3},auto.INTERVAL),
                                (dict(missing,blocked_status=429),auto.READ_GUARD),
                                (missing,auto.INTERVAL)):
                read.return_value=reply
                worker.tick(wb)
                self.assertEqual(worker.due[5],clock.return_value+delay)
                clock.return_value=worker.due[5]+1

    def test_unknown_worker_has_one_normal_recheck_before_long_guard(self):
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        worker=auto.XHSAuto()
        with patch.object(auto.time,"monotonic",return_value=100) as clock, patch("mediahub.catalog.accounts",
                return_value=[{"id":5,"status":"active"}]), patch("mediahub.catalog.call",
                return_value={"state":"unsupported","reason":"service_worker_unknown"}):
            worker.tick(wb)
            self.assertEqual(worker.due[5],100+auto.INTERVAL)
            clock.return_value=worker.due[5]+1
            worker.tick(wb)
            self.assertEqual(worker.due[5],clock.return_value+auto.READ_GUARD)

    async def test_douyin_light_preflight_uses_only_explicit_recovery_deadline(self):
        from datetime import datetime,timedelta,timezone
        account=SimpleNamespace(platform="douyin",status="active",storage_state="private")
        self.probe.configure(True,douyin_auto=True)
        runtime=SimpleNamespace(open_browsers={},engine=Mock(),browser=Mock())
        leases=Mock()
        leases._lease_is_alive.return_value=False
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        for signal,secs in (("cooldown",890),("probe_gap",240),("manual_review_required",700),
                            ("cooldown",-30),("cooldown",3600)):
            decision=SimpleNamespace(allowed=False,signal=signal,
                next_allowed_at=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(seconds=secs))
            runtime.engine.risk.preflight.return_value=decision
            with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(self.path)}):
                result=await auto.read_account(5,runtime,lambda:nullcontext(SimpleNamespace(get=lambda *_:account)),
                    object,Mock(),leases,"READ_LIGHT",platform="douyin")
            runtime.engine.operation_guard.assert_not_called()
            worker=auto.DouyinAuto()
            with patch.object(auto.time,"monotonic",return_value=100),patch("mediahub.catalog.accounts",
                    return_value=[{"id":5,"status":"active"}]),patch("mediahub.catalog.call",return_value=result):
                worker.tick(wb)
            delay=secs if secs>0 and signal!="manual_review_required" else auto.READ_GUARD
            self.assertAlmostEqual(worker.due[5],100+delay,delta=1)

    def test_live_notification_reserves_only_its_account_and_preserves_due_video(self):
        from mediahub.account_sync import AccountSync,NOTICE_GAP
        sync=AccountSync(self.path)
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           account_sync=sync,source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()))
        with closing(sync.connect()) as db,db:
            db.execute("INSERT INTO account_sync_plan VALUES(5,'xhs',1,1,990)")
        def read(*args,**kwargs):
            self.assertEqual(sync.submit(wb,5,"auto",now=1000)["status"],"busy")
            self.assertFalse(sync.begin_comment_read(5,automatic=True))
            self.assertTrue(sync.begin_notification_read(6))
            sync.end_notification_read(6,read=False)
            return {"state":"ok","categories":3,"verified_rows":0}
        with patch.object(auto.time,"monotonic",return_value=100) as clock,patch("mediahub.catalog.accounts",
                return_value=[{"id":5,"status":"active"}]),patch("mediahub.catalog.call",side_effect=read):
            auto.XHSAuto().tick(wb)
            clock.return_value=100+NOTICE_GAP-1
            self.assertEqual(sync.submit(wb,5,"report",now=1001)["status"],"busy")
            with closing(sync.connect()) as db:
                self.assertEqual(db.execute("SELECT due FROM account_sync_plan WHERE account_id=5").fetchone()[0],990)
                self.assertEqual(db.execute("SELECT count(*) FROM account_sync_run").fetchone()[0],0)
            clock.return_value+=1
            self.assertTrue(sync.begin_notification_read(5))
            sync.end_notification_read(5,read=False)
            self.assertFalse(sync._notification_busy(5))

    def test_recent_comment_accelerates_only_its_owner_and_duplicates_stay_quiet(self):
        from mediahub.interaction_probe import save_observation,douyin_events
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()),
                           interaction_notify_wake=Mock(),comment_notify_wake=Mock())
        start=int(time.time())
        payload=[{"nid":1,"create_time":start-1,"aweme_id":"81",
                  "comment":{"comment":{"user":{"nickname":"测试客户"},"cid":"90","text":"咨询"}}}]
        def read(*args,**kwargs):
            self.assertTrue(save_observation(self.path,"douyin",5,"notifications",200,
                "notice_list_v2",1,douyin_events(payload,int(time.time()))))
            return {"state":"ok","categories":1,"verified_rows":1}
        worker=auto.DouyinAuto()
        with patch.object(auto.time,"time",return_value=start) as wall,patch.object(auto.time,"monotonic",
                return_value=100) as clock,patch("mediahub.catalog.accounts",return_value=[
                {"id":5,"status":"active"}]),patch("mediahub.catalog.call",side_effect=read) as call:
            worker.tick(wb)
            self.assertEqual(worker.due[5],100+auto.ACTIVE_INTERVAL)
            self.assertFalse(auto._notification_snapshot(self.path,"douyin",6,activity=True)[1])
            self.assertFalse(auto._notification_snapshot(self.path,"xhs",5,activity=True)[1])
            clock.return_value=worker.due[5]+1
            wall.return_value=start+auto.ACTIVE_INTERVAL+1
            worker.tick(wb)
            self.assertEqual(call.call_count,2)
            wb.interaction_notify_wake.set.assert_called_once()
            wb.comment_notify_wake.set.assert_called_once()
            clock.return_value=100+auto.ACTIVE_WINDOW+5
            wall.return_value=start+auto.ACTIVE_WINDOW+5
            worker.tick(wb)
            self.assertEqual(worker.due[5],clock.return_value+auto.INTERVAL)
            wb.comment_notify_wake.set.assert_called_once()

    def test_verified_rows_wake_delivery_and_auth_keeps_long_guard(self):
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=Mock(),upstream_status=SimpleNamespace(require=Mock()),
                           interaction_notify_wake=Mock(),comment_notify_wake=Mock())
        for reply,delay in (({"state":"partial","categories":1,"verified_rows":2},auto.INTERVAL),
                            ({"state":"auth_required","reason":"login_missing"},auto.READ_GUARD),
                            ({"state":"guarded","reason":"account_guard","defer_reason":"busy"},auto.LOCAL_RECHECK),
                            ({"state":"guarded","reason":"platform_http","blocked_status":429},auto.READ_GUARD)):
            worker=auto.XHSAuto()
            with patch.object(auto.time,"monotonic",return_value=100), patch("mediahub.catalog.accounts",
                    return_value=[{"id":5,"status":"active"}]), patch("mediahub.catalog.call",return_value=reply):
                worker.tick(wb)
                self.assertEqual(worker.due[5],100+delay)
        wb.interaction_notify_wake.set.assert_called_once_with()
        wb.comment_notify_wake.set.assert_called_once_with()

    def test_diagnostics_distinguish_local_403_404_platform_rejection_and_normal_idle(self):
        logger=Mock()
        wb=SimpleNamespace(xhs_auto_token="secret",interaction_probe=self.probe,upstream_port=9999,
                           source=None,logger=logger,upstream_status=SimpleNamespace(require=Mock()))
        cases=[HTTPError("private",403,"private",{},None),HTTPError("private",404,"private",{},None),
               {"state":"guarded","reason":"platform_http","blocked_status":403,"unsafe":"private"},
               {"state":"unsupported","reason":"private","snapshot_categories":9000}]
        with patch("mediahub.catalog.accounts",return_value=[{"id":5,"status":"active"}]),patch(
                "mediahub.catalog.call",side_effect=cases):
            for _ in cases:
                auto.XHSAuto().tick(wb)
        self.probe.diagnostics_started_at=0
        save_resident_status(self.path,5,"no_notification_page","poll",0,0,0,{"tabs_live":1,"tabs_other_xhs":1})
        self.probe.tick(logger)
        lines=["2026-12-17 10:00:00,000 INFO detail "+call.args[1] for call in logger.info.call_args_list]
        self.assertNotIn("private",str(lines))
        self.assertNotIn("snapshot_categories",str(lines))
        self.assertIn('"xhs_auto_enabled":true',lines[-1])
        issues=log_issue_summary(lines)["issues"]
        self.assertEqual({row["reason"] for row in issues},
                         {auto.AUTO_ISSUES["bridge_forbidden"],auto.AUTO_ISSUES["bridge_missing"],
                          "平台拒绝自动读取通知（HTTP 403）","自动接收通道未就绪"})
