import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mediahub.interaction_probe import InteractionProbe, attach, detach, MAX_BYTES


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
