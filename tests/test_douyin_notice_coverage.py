"""Offline Douyin diagnostics: never infer native notices from traffic counts."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mediahub.interaction_probe import (
    InteractionProbe, MAX_PENDING, attach, detach, douyin_description, douyin_shape, save_observation,
)
from mediahub.logs import log_issue_summary


class Observer:
    def __init__(self):
        self.handlers={}
    def on(self,key,handler):
        self.handlers[key]=handler
    def remove_listener(self,key,handler):
        if self.handlers.get(key)==handler:
            del self.handlers[key]


class DouyinNoticeCoverage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"state.db"
        self.clock=self.enterContext(patch("mediahub.interaction_probe.time.time",return_value=1797470000))
        self.probe=InteractionProbe(self.path)
        self.clock.return_value+=5
        self.enterContext(patch.dict(os.environ,{"MEDIAHUB_NOTIFICATION_DB":str(self.path)}))
        self.enterContext(patch("mediahub.catalog.accounts",return_value=[
            {"id":i,"platform":"douyin","alias":"private-account","status":"active"} for i in (2,4,6)]))
        self.ctx=Observer()
        attach(self.ctx,SimpleNamespace(platform="douyin",account_id=2))
        self.addCleanup(detach,self.ctx)
        self.frame=SimpleNamespace(url="https://www.douyin.com/?private")
        self.frame.page=SimpleNamespace(main_frame=self.frame)

    def request(self,**overrides):
        return SimpleNamespace(**{"method":"GET","resource_type":"fetch","frame":self.frame,
            "url":"https://www.douyin.com/aweme/v1/web/notice/?private",**overrides})

    def tick(self):
        self.probe.next_tick=0
        logger=Mock()
        self.assertFalse(self.probe.tick(logger))
        lines=["2026-12-17 10:02:10,000 INFO "+(c.args[0] % c.args[1]) for c in logger.info.call_args_list]
        self.assertNotIn("private",str(lines))
        return [json.loads(c.args[1]) for c in logger.info.call_args_list],log_issue_summary(lines)

    def read(self,query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    def test_no_fabricated_status_or_count_when_transport_fails(self):
        failed=self.ctx.handlers["requestfailed"]
        failed(self.request())
        self.probe.configure(True)
        for req in (self.request(method="POST"),self.request(resource_type="document"),
                    self.request(url="https://www.douyin.com/aweme/v1/web/notice/count/"),
                    self.request(url="https://www.douyin.com.evil/aweme/v1/web/notice/"),
                    self.request(frame=SimpleNamespace(page=self.frame.page,url=self.frame.url,child=True))):
            failed(req)
        self.assertFalse(self.read("SELECT * FROM interaction_douyin_failure"))
        failed(self.request())
        self.assertFalse(self.read("SELECT * FROM interaction_probe"))
        records,issues=self.tick()
        self.assertEqual(records[0]["http_observation"],"request_failed")
        self.assertNotIn("http_status",records[0])
        self.assertEqual(issues["issues"][0]["reason"],"通知列表请求失败，未确认完整响应")
        self.assertEqual(self.probe.list(None,"douyin","2")["douyin_sources"][0]["state"],"douyin_request_failed")
        self.assertFalse(self.tick()[0])
        save_observation(self.path,"douyin",2,"notifications",200,"notice_list",0)
        self.assertEqual(self.probe.list(None,"douyin","2")["douyin_sources"][0]["state"],"list_empty")
        detach(self.ctx)
        self.assertFalse(self.ctx.handlers)
        failed(self.request())
        self.assertFalse(self.read("SELECT * FROM interaction_douyin_failure"))

    def test_multi_account_coverage_is_local_and_counts_are_not_events(self):
        self.probe.configure(True)
        for account in (2,6):
            save_observation(self.path,"douyin",account,"unread_count",200,"count_shape",None,
                             shape=douyin_shape({"interactive_group":[{"type":13,"name":"private"}]}))
        save_observation(self.path,"douyin",6,"notifications",200,"notice_list",0)
        result=self.probe.list(None,"douyin")
        self.assertEqual({r["account_id"]:r["state"] for r in result["douyin_sources"]},
                         {2:"douyin_count_unknown",4:"not_observed",6:"list_empty"})
        self.assertFalse(self.probe.list(None,"xhs")["douyin_sources"])
        self.assertEqual((result["rows"],result["pending"],result["unread_snapshots"]),([],0,[]))
        records,issues=self.tick()
        self.assertEqual({r["account_id"]:r["detail_request"] for r in records if "detail_request" in r},
                         {2:"not_observed",6:"response_seen"})
        self.assertEqual([(r["reason"],r["count"]) for r in issues["issues"]],[("仅见未读分组，未确认总数或通知明细",1)])
        self.probe.configure(False)
        self.assertFalse(self.probe.list(None,"douyin")["douyin_sources"])

    async def test_count_burst_leaves_room_for_detail_and_short_lived_shape(self):
        self.probe.configure(True)
        gate=asyncio.Event()
        async def slow():
            await gate.wait()
            return b'{"interactive_group":[]}'
        receive=self.ctx.handlers["response"]
        for _ in range(MAX_PENDING+2):
            receive(SimpleNamespace(request=self.request(),status=200,header_value=AsyncMock(return_value=None),
                url="https://www.douyin.com/aweme/v1/web/notice/count/",body=AsyncMock(side_effect=slow)))
        payload={"notice_list_v2":[],"data":{"notice_list_v2":[{"nid":"private","unknown":"private"}]}}
        self.assertEqual(douyin_description(payload)[:2],("notice_list_v2",1))
        self.assertEqual(douyin_description({**payload,"status_code":1})[:2],("rejected",None))
        detail=SimpleNamespace(request=self.request(),url=self.request().url,status=200,
            header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=json.dumps(payload).encode()))
        receive(detail)
        try:
            for _ in range(60):
                if self.read("SELECT 1 FROM interaction_shape WHERE category='notifications'"):
                    break
                await asyncio.sleep(.005)
            detail.body.assert_awaited_once()
            self.assertEqual(self.read("SELECT schema_kind,rows_count FROM interaction_probe WHERE category='notifications'"),
                             [("notice_list_v2",1)])
            self.clock.return_value+=1
            save_observation(self.path,"douyin",2,"notifications",200,"notice_list",0)
            rows,_=self.tick()
            self.assertEqual((rows[0]["rows_count"],rows[0]["earlier_row_shape"]),(0,{"nid":["string"]}))
            self.assertFalse(self.read("SELECT * FROM interaction_event"))
            self.assertFalse(self.read("SELECT * FROM interaction_delivery"))
            self.assertNotIn("private",str(self.read("SELECT * FROM interaction_shape")))
        finally:
            gate.set()
            detach(self.ctx)
            await asyncio.sleep(0)
