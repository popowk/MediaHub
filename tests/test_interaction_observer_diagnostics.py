import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mediahub.interaction_probe import (
    InteractionProbe, MAX_BYTES, attach, detach, save_observation, save_resident_status, xhs_events,
)


class Context:
    def __init__(self):
        self.handlers={}
        self.pages=[]
    def on(self,event,handler):
        self.handlers[event]=handler
    def remove_listener(self,event,handler):
        if self.handlers.get(event)==handler:
            del self.handlers[event]


class InteractionObserverDiagnosticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_response_is_not_an_empty_notice_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            context=Context()
            frame=SimpleNamespace(url="https://www.douyin.com/")
            frame.page=SimpleNamespace(main_frame=frame)
            request=SimpleNamespace(method="GET",resource_type="xhr",frame=frame)
            def response(size=None,body=b"{}",error=None):
                return SimpleNamespace(url="https://www.douyin.com/aweme/v1/web/notice/",status=200,
                    request=request,header_value=AsyncMock(return_value=size),
                    body=AsyncMock(return_value=body,side_effect=error))
            async def check(resp,expected):
                context.handlers["response"](resp)
                for _ in range(50):
                    await asyncio.sleep(.005)
                    with closing(sqlite3.connect(path)) as db:
                        row=db.execute("SELECT schema_kind,rows_count FROM interaction_probe").fetchone()
                    if row and row[0]==expected:
                        self.assertEqual(row[1],None)
                        return
                self.fail("missing diagnostic "+expected)
            with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(path)}):
                attach(context,SimpleNamespace(platform="douyin",account_id=5))
                try:
                    disabled=response(body=b"private")
                    context.handlers["response"](disabled)
                    await asyncio.sleep(.01)
                    disabled.body.assert_not_awaited()
                    probe.configure(True)
                    large=response(size=str(MAX_BYTES+1))
                    await check(large,"oversized")
                    large.body.assert_not_awaited()
                    await check(response(body=b"not json private"),"invalid")
                    await check(response(error=TimeoutError()),"read_timeout")
                    await check(response(error=RuntimeError("private")),"read_error")
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0],0)
                        self.assertNotIn("private",str(db.execute("SELECT * FROM interaction_probe").fetchall()))
                finally:
                    detach(context)

    async def test_native_douyin_unread_snapshot_surfaces_without_a_fake_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            context=Context()
            frame=SimpleNamespace(url="https://www.douyin.com/")
            frame.page=SimpleNamespace(main_frame=frame)
            request=SimpleNamespace(method="GET",resource_type="fetch",frame=frame)
            url="https://www.douyin.com/aweme/v1/web/notice/count/"
            response=SimpleNamespace(url=url,status=200,request=request,header_value=AsyncMock(return_value=None),
                                     body=AsyncMock(return_value=b'{"status_code":0,"data":{"unread_count":4,"private":"unused"}}'))
            accounts=[{"id":5,"platform":"douyin","status":"active"},{"id":6,"platform":"xhs","status":"active"}]
            with patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(path)}),patch("mediahub.catalog.accounts",return_value=accounts):
                attach(context,SimpleNamespace(platform="douyin",account_id=5))
                try:
                    self.assertEqual(probe.list(None,"douyin")["source_status"],[{"platform":"douyin","state":"off"}])
                    probe.configure(True)
                    context.handlers["response"](response)
                    for _ in range(60):
                        await asyncio.sleep(.005)
                        result=probe.list(None)
                        if result["unread_snapshots"]:
                            break
                    self.assertEqual(result["unread_snapshots"][0]["count"],4)
                    self.assertEqual(result["rows"],[])
                    self.assertEqual(result["pending"],0)
                    self.assertEqual(result["source_status"],[{"platform":"douyin","state":"count_only"},
                                                            {"platform":"xhs","state":"not_observed"}])
                    self.assertEqual(probe.list(None,"xhs")["unread_snapshots"],[])
                    self.assertEqual(probe.list(None,"douyin",account="6")["source_status"],[])
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0],0)
                        self.assertNotIn("unused",str(db.execute("SELECT * FROM interaction_unread").fetchall()))
                finally:
                    detach(context)

    async def test_empty_list_unrecognized_list_and_count_have_distinct_states(self):
        from mediahub.interaction_probe import save_observation
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            accounts=[{"id":5,"platform":"douyin","status":"active"},{"id":6,"platform":"xhs","status":"active"}]
            with patch("mediahub.catalog.accounts",return_value=accounts):
                save_observation(path,"douyin",5,"unread_count",200,"count_shape",None)
                self.assertEqual(probe.list(None,"douyin")["source_status"][0]["state"],"count_only")
                save_observation(path,"douyin",5,"notifications",200,"notice_list",3)
                self.assertEqual(probe.list(None,"douyin")["source_status"][0]["state"],"douyin_preview")
                save_observation(path,"xhs",6,"likes",200,"messageList",0)
                self.assertEqual(probe.list(None,"xhs")["source_status"][0]["state"],"list_empty")
                save_observation(path,"xhs",6,"likes",403,"rejected",None)
                self.assertEqual(probe.list(None,"xhs")["source_status"][0]["state"],"list_unverified")

    async def test_first_party_socket_frame_is_a_bounded_local_hint_without_reading_content(self):
        from mediahub.interaction_probe import ResidentSignal, notification_socket
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            self.assertFalse(notification_socket("wss://www.xiaohongshu.com.evil.test/ws"))
            self.assertFalse(notification_socket("wss://other.test@www.xiaohongshu.com/ws"))
            self.assertFalse(notification_socket("ws://www.xiaohongshu.com/ws"))
            self.assertTrue(notification_socket("wss://www.xiaohongshu.com/ws"))
            page=Context();page.url="https://www.xiaohongshu.com/notification"
            socket=Context();socket.url="wss://www.xiaohongshu.com/ws?private=DO_NOT_KEEP"
            foreign=Context();foreign.url="wss://www.xiaohongshu.com.evil/ws"
            signal=ResidentSignal(path,lambda:True)
            signal.attach_page(page)
            page.handlers["websocket"](foreign)
            self.assertNotIn("framereceived",foreign.handlers)
            page.handlers["websocket"](socket)
            fn=socket.handlers["framereceived"]
            fn(object())
            self.assertFalse(signal.event.is_set())
            probe.configure(True)
            with patch("mediahub.interaction_probe.time.monotonic",return_value=100.0):
                fn(object())
                fn(object())
                self.assertEqual(signal.signals,1)
                self.assertTrue(signal.event.is_set())
                signal.event.clear()
            page.url="https://www.xiaohongshu.com/explore"
            with patch("mediahub.interaction_probe.time.monotonic",return_value=200.0):
                fn(object())
                self.assertFalse(signal.event.is_set())
            signal.close()
            self.assertEqual(page.handlers,{})
            self.assertEqual(socket.handlers,{})

    async def test_resident_diagnostic_records_state_not_native_events_and_requires_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            logger=Mock()
            save_resident_status(path,6,"no_notification_page","poll",0,0,0)
            probe.tick(logger)
            self.assertEqual(logger.info.call_count,0)
            probe.configure(True)
            save_resident_status(path,6,"notification_rows_seen","socket_signal",3,1,1)
            probe.next_tick=0
            self.assertFalse(probe.tick(logger))
            data=json.loads(logger.info.call_args.args[1])
            self.assertEqual((data["task"],data["interaction_wake"],data["native_rows"],data["sockets_observed"]),("interaction_collect","socket_signal",3,1))
            probe.next_tick=0
            probe.tick(logger)
            self.assertEqual(logger.info.call_count,1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0],0)

    async def test_notification_page_not_dropped_after_twelve_unrelated_tabs(self):
        from mediahub.interaction_probe import ResidentSignal, resident_pages, sample_resident
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            def open_page(url,data=None):
                page=Context()
                page.url=url
                page.is_closed=lambda: False
                page.evaluate=AsyncMock(return_value=data or {})
                return page
            foreign=[open_page("https://www.xiaohongshu.com.invalid/notification") for _ in range(18)]
            explore=[open_page("https://www.xiaohongshu.com/explore") for _ in range(15)]
            actual=open_page("https://www.xiaohongshu.com/notification",{"likes":{"messageList":[]}})
            context=Context()
            context.pages=foreign+explore+[actual]
            chosen=resident_pages(context)
            self.assertEqual(len(chosen),12)
            self.assertIs(chosen[0],actual)
            signal=ResidentSignal(path,lambda:True)
            for page in foreign[:12]:
                signal.attach_page(page)
            signal.refresh_pages(chosen)
            self.assertIn(actual,signal.pages)
            self.assertTrue(all(not p.handlers for p in foreign))
            try:
                self.assertEqual(await sample_resident(context,path,6,lambda:True,{}),("notification_list_empty",0))
                actual.evaluate.assert_awaited_once()
                self.assertTrue(all(page.evaluate.await_count==0 for page in foreign))
            finally:
                signal.close()

    def test_launch_diagnostic_records_only_fixed_fields(self):
        from mediahub.diagnostics import task_detail
        logger=Mock()
        task_detail(logger,"interaction_collect","finished",platform="xhs",account_id=5,
                    interaction_phase="open",interaction_open="authenticated",
                    url="SHOULD_NOT_STORE",cookie="SHOULD_NOT_STORE",identity="SHOULD_NOT_STORE")
        result=json.loads(logger.info.call_args.args[1])
        self.assertEqual(result,{"task":"interaction_collect","stage":"finished","account_id":5,
                                 "platform":"xhs","interaction_phase":"open","interaction_open":"authenticated"})


class InteractionLogPhasesTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"state.db"
        self.logger=Mock()
        clock=patch("mediahub.interaction_probe.time.time",return_value=1797470000)
        self.clock=clock.start()
        self.addCleanup(clock.stop)
        self.probe=InteractionProbe(self.path)
        self.probe.configure(True)

    def tick(self):
        self.logger.reset_mock()
        self.probe.next_tick=0
        changed=self.probe.tick(self.logger)
        return changed,[json.loads(c.args[1]) for c in self.logger.info.call_args_list]

    def shift(self, seconds):
        self.clock.return_value+=seconds

    def test_restart_separates_cached_observations_from_current_checks(self):
        self.shift(1)
        stamp=self.clock.return_value
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0)
        save_observation(self.path,"douyin",5,"unread_count",200,"count_shape",None)
        self.shift(30)
        self.probe=InteractionProbe(self.path)
        changed,rows=self.tick()
        self.assertFalse(changed)
        self.assertEqual([r["interaction_phase"] for r in rows],["http","page"])
        self.assertTrue(all(r["observed_at"]==stamp and r["observation_origin"]=="historical_snapshot" for r in rows))
        self.assertEqual(rows[0]["http_observation"],"count_only")
        self.assertIsNone(rows[0]["rows_count"])
        self.assertEqual(self.tick(),(False,[]))

        self.shift(1)
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0)
        save_observation(self.path,"douyin",5,"unread_count",200,"count_shape",None)
        changed,rows=self.tick()
        self.assertFalse(changed)
        self.assertEqual(len(rows),2)
        self.assertTrue(all(r["observation_origin"]=="current_observation" for r in rows))

    def test_unchanged_page_logs_bounded_heartbeat_and_immediate_state_changes(self):
        self.shift(1)
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0)
        self.assertEqual(len(self.tick()[1]),1)
        for _ in range(9):
            self.shift(30)
            save_resident_status(self.path,6,"no_notification_page","poll",0,0,0)
            self.assertEqual(self.tick(),(False,[]))
        self.shift(30)
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0)
        self.assertEqual(self.tick()[1][0]["page_state"],"no_notification_page")
        self.assertEqual(self.tick(),(False,[]))
        self.shift(1)
        save_resident_status(self.path,6,"notification_list_empty","socket_signal",0,1,1)
        row=self.tick()[1][0]
        self.assertEqual((row["page_state"],row["interaction_wake"]),("notification_list_empty","socket_signal"))
        self.shift(1)
        save_resident_status(self.path,6,"no_notification_page","poll",0,1,0)
        self.assertEqual(self.tick()[1][0]["page_state"],"no_notification_page")

    def test_storage_delta_is_not_http_count_and_does_not_mark_snapshot_as_new(self):
        self.shift(1)
        data={"messageList":[{"id":"private-event","time":self.clock.return_value,"title":"private-title",
            "userInfo":{"nickname":"private-user"},"itemInfo":{"id":"private-note","type":"note_info"},
            "commentInfo":{"content":"private-message"}}]}
        rows=xhs_events("mentions",data,now=self.clock.return_value)
        self.assertEqual(len(rows),1)
        save_observation(self.path,"xhs",6,"mentions",200,"messageList",1,rows)
        changed,log=self.tick()
        self.assertTrue(changed)
        self.assertEqual([r["interaction_phase"] for r in log],["persist","http"])
        self.assertEqual(log[0]["persisted_changes"],1)
        self.assertNotIn("queued",log[0])
        self.assertEqual(log[1]["rows_count"],1)
        self.assertEqual(log[1]["http_observation"],"list_rows")
        self.assertNotIn("private",json.dumps(log))

        self.shift(1)
        save_observation(self.path,"xhs",6,"mentions",200,"messageList",1,rows)
        self.assertEqual(self.tick(),(False,[]))

        data["messageList"][0]["commentInfo"]["id"]="private-comment"
        enriched=xhs_events("mentions",data,now=self.clock.return_value)
        save_observation(self.path,"xhs",6,"mentions",None,None,None,enriched)
        changed,log=self.tick()
        self.assertTrue(changed)
        self.assertEqual([r["interaction_phase"] for r in log],["persist"])
        self.assertEqual(log[0]["persisted_changes"],1)

        self.shift(30)
        self.probe=InteractionProbe(self.path)
        changed,log=self.tick()
        self.assertTrue(changed, "logging must not change the existing worker wake after restart")
        self.assertEqual([r["interaction_phase"] for r in log],["http"])
        self.assertEqual(log[0]["observation_origin"],"historical_snapshot")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_delivery").fetchone()[0],0)

    def test_page_evidence_is_allowlisted_and_transition_logged_immediately(self):
        self.shift(1)
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0,{"tabs_live":1,"tabs_other_xhs":1,"url":"PRIVATE","page_write_failed":-1})
        _,rows=self.tick()
        self.assertEqual(rows[0]["tabs_live"],1)
        self.assertNotIn("url",rows[0])
        self.assertNotIn("page_write_failed",rows[0])
        self.shift(30)
        save_resident_status(self.path,6,"no_notification_page","poll",0,0,0,{"tabs_live":1,"tabs_auth_route":1})
        _,rows=self.tick()
        self.assertEqual(rows[0]["tabs_auth_route"],1)
