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
    InteractionProbe, MAX_PENDING, attach, detach, douyin_description, douyin_events, douyin_shape, save_observation,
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

    async def test_verified_notice_response_reaches_the_inbox_once_per_account(self):
        self.probe.configure(True)
        stamp=self.clock.return_value
        actor={"nickname":"测试用户"}
        rows=[{"nid":100,"create_time":stamp,"comment_notice":{"from_user":actor,
                 "aweme":{"aweme_id":"77","desc":"标题"},"comment":{"cid":"55","text":"问题"}}},
              {"notice_id_str":"101","createTime":stamp*1000,"diggNotice":{"user":[actor]}},
              {"nid_str":"102","create_time":stamp,"follow_notice":{"user":actor}},
              {"notice_id":"103","create_time":stamp,"mention_notice":{"from_user":actor}}]
        payload={"notice_list":[],"data":{"notice_list_v2":rows}}
        async def observe():
            detail=SimpleNamespace(request=self.request(),url=self.request().url,status=200,
                header_value=AsyncMock(return_value=None),body=AsyncMock(return_value=json.dumps(payload).encode()))
            self.ctx.handlers["response"](detail)
            for _ in range(80):
                if self.read("SELECT 1 FROM interaction_probe WHERE stamp="+str(self.clock.return_value)):
                    return
                await asyncio.sleep(.005)
            self.fail("missing notification observation")
        await observe()
        def inbox(**options):
            return self.probe.list(None,"douyin",include_work_comments=False,**options)
        self.assertEqual(inbox(account="2")["pending"],4)
        self.assertEqual(inbox(account="4")["total"],0)
        self.assertEqual([r["actor"] for r in inbox(category="likes")["rows"]],["测试用户"])
        event=next(r for r in inbox(category="mentions")["rows"] if r["event_id"]=="100")
        self.assertEqual((event["note_id"],event["comment_id"],event["body"]),("77","55","问题"))
        self.probe.mark(None,"douyin",2,"100",True)
        self.clock.return_value+=1
        await observe()
        self.assertEqual(inbox()["total"],4)
        self.assertEqual(inbox(state="handled")["rows"][0]["event_id"],"100")
        self.assertEqual(inbox(state="pending")["total"],3)
        self.probe.configure(False)
        self.assertFalse(save_observation(self.path,"douyin",4,"notifications",200,"notice_list",4,
                                          douyin_events(rows)))
        self.assertEqual(inbox(account="4")["total"],0)

    def test_v2_nested_comment_uses_actual_author_and_text(self):
        now=self.clock.return_value
        actor={"nickname":"留言人","uid":"10"}
        inner={"cid":"55","text":"这款怎么安装","aweme_id":"77","user":actor}
        outer={"comment":inner,"content":"平台摘要","aweme":{"aweme_id":"77","desc":"作品标题"},
               "reply_comment":{"text":"旧内容","user":{"nickname":"被引用人"}}}
        row={"nid":9007199254740993,"nid_str":"9007199254740993","create_time":now,
             "type":123,"aweme_id":"77","comment":outer}
        events=douyin_events([row,row])
        self.assertEqual(events,[("9007199254740993","mentions",now,"留言人","评论",
                                  "这款怎么安装","77","作品标题","55")])
        self.assertEqual(events.previews,[])
        alternate={"text":inner["text"],"user":actor,"cid_str":"55","aweme_id_str":"77"}
        self.assertEqual(douyin_events([{**row,"comment":{**outer,"comment":alternate}}]),events)
        camel={"text":inner["text"],"user":actor,"commentId":"55","awemeId":"77"}
        self.assertEqual(douyin_events([{**row,"comment":{**outer,"comment":camel}}]),events)
        self.assertEqual(douyin_events([{**row,"cid":"56"}])[0][-1],"")
        for change in ({"comment":{**outer,"comment":None}},{"aweme_id":"88"},{"awemeId":"88"},
                       {"comment":{**outer,"user":{**actor,"uid":"11"}}},
                       {"digg":{"user":actor}},{"nid_str":"9"}):
            self.assertFalse(douyin_events([{**row,**change}]))
        self.assertEqual(douyin_events([{"nid":14,"create_time":now,"digg":{"user_list":[actor]}}])[0][1],"likes")
        self.assertNotIn("留言人",json.dumps(douyin_shape({"notice_list_v2":[row]}),ensure_ascii=False))

    def test_v2_header_previews_are_bounded_and_never_actionable(self):
        now=self.clock.return_value
        self.probe.configure(True,douyin_auto=True)
        def header(i):
            return {"nid":i,"nid_str":str(i),"create_time":now,"type":300,
                    "aweme_id":"77","secret":"never store"}
        def save(rows,account=4):
            self.assertTrue(save_observation(self.path,"douyin",account,"notifications",200,
                "notice_list_v2",len(rows),douyin_events(rows),require_douyin_auto=True))
        def previews(**scope):
            return self.probe.list(None,include_work_comments=False,**scope)["douyin_previews"]
        save([header(1),header(1),header(2),{**header(3),"create_time":now-31*86400}])
        self.assertEqual(previews()[0]["notices"],2)
        self.assertEqual(previews()[0]["latest"],now)
        source=self.path.with_name("works.db")
        with closing(sqlite3.connect(source)) as db,db:
            db.executescript("""
                CREATE TABLE accountwork(platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT);
                INSERT INTO accountwork VALUES('douyin',4,'77','目标作品'),('douyin',2,'77','另一账号'),
                    ('xhs',4,'77','其他平台');
            """)
        result=self.probe.list(source,include_work_comments=False)
        self.assertEqual(result["douyin_previews"][0]["work_title"],"目标作品")
        self.assertEqual(self.probe.list(None,"douyin",include_work_comments=False)["total"],0)
        self.assertEqual(self.read("SELECT * FROM interaction_event"),[])
        self.assertEqual(self.read("SELECT * FROM interaction_delivery"),[])
        self.assertNotIn("never store",str(self.read("SELECT * FROM interaction_douyin_preview")))
        for scope in ({"state":"pending"},{"category":"likes"},{"account":"2"},{"platform":"xhs"}):
            self.assertEqual(previews(**scope),[])
        save([header(i) for i in range(1,101)],6)
        self.assertEqual(previews(account="6")[0]["notices"],20)
        save([header(1),{**header(1),"follow":{"user":{"nickname":"客户"}}}])
        self.assertEqual(previews(account="4"),[])
        self.assertEqual(self.probe.list(None,"douyin",include_work_comments=False)["pending"],1)
        save([header(1)])
        self.assertEqual(previews(account="4"),[])
        save([],6)
        self.assertEqual(previews(),[])
        save([header(3)])
        self.probe.configure(False)
        self.assertEqual(previews(),[])
        self.clock.return_value+=86401
        self.probe.maintain()
        self.assertEqual(self.read("SELECT * FROM interaction_douyin_preview"),[])

    def test_ambiguous_notices_and_count_payloads_do_not_become_events(self):
        now=self.clock.return_value
        actor={"nickname":"测试用户"}
        row={"nid":"123","create_time":now,"follow_notice":{"user":actor}}
        for change in ({"nid":None},{"notice_id_str":"124"},{"create_time":now+601},
                       {"create_time":now-31*86400},{"digg_notice":{"user":actor}},
                       {"follow_notice":{"user":[actor,actor]}},{"follow_notice":{}},
                       {"follow_notice":{"from_user":actor,"user":[actor,actor]}},
                       {"follow_notice":{"from_user":actor,"user":{"nickname":"其他人"}}},
                       {"follow_notice":{"user":{"nickname":"bad\x00name"}}}):
            self.assertEqual(douyin_events([{**row,**change}]),[])
        self.assertEqual(douyin_events([{"nid":"123","create_time":now,"type":2,"count":12}]),[])
        self.assertEqual(douyin_events([{"nid":12,"create_time":now,"comment_notice":{"user":actor}}]),[])
        self.probe.configure(True)
        save_observation(self.path,"douyin",2,"unread_count",200,"count_shape",1,douyin_events([row]))
        self.assertFalse(self.read("SELECT 1 FROM interaction_event"))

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
