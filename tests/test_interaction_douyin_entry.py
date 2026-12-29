"""Douyin work comments can be verified without writing native events."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from mediahub.interaction_probe import (
    describe, douyin_events, douyin_shape, douyin_unread, save_observation,
)
from mediahub.web import Workbench, create_server
from test_unified_gateway import OPENER, running, FixtureHandler
from http.server import ThreadingHTTPServer


def seed(source, now):
    with closing(sqlite3.connect(source)) as db,db:
        db.executescript("""
            CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform TEXT,alias TEXT,nickname TEXT,
                status TEXT,group_name TEXT,account_role TEXT,follower_count INTEGER,aweme_count INTEGER);
            CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,
                item_id TEXT,desc TEXT,comment_count INTEGER,create_time INTEGER);
            CREATE TABLE commentrecord(id INTEGER PRIMARY KEY,platform TEXT,watch_id INTEGER,aweme_id TEXT,
                comment_id TEXT,text TEXT,user_nickname TEXT,create_time INTEGER,reply_to TEXT);
            INSERT INTO douyinaccount VALUES(1,'douyin','甲','','active','','',0,1),
                (2,'douyin','乙','','active','','',0,1),(3,'douyin','不可见','','inactive','','',0,1),
                (4,'xhs','小红书','','active','','',0,1);
            INSERT INTO accountwork VALUES(1,'douyin',1,'one','作品甲',2,1),
                (2,'douyin',2,'two','作品乙',1,1),(3,'douyin',3,'three','停用',1,1),
                (4,'xhs',4,'one','其他平台',1,1),(5,'douyin',2,'dup','冲突',1,1),
                (6,'douyin',1,'dup','重复',1,1);
        """)
        db.executemany("INSERT INTO commentrecord VALUES(NULL,?,?,?,?,?,'演示',?,'')", [
            ("douyin",0,"one","a","客户留言",now-15),
            ("douyin",0,"one","a","客户留言",now-15),
            ("douyin",0,"two","a","第二个账号",now-10),
            ("douyin",1,"one","watch","监控内容",now-9),
            ("douyin",0,"one","","无标识",now-8),
            ("xhs",0,"one","a","不同平台",now-7),
            ("douyin",0,"three","b","已停用",now-6),
            ("douyin",0,"dup","c","归属不明",now-5),
            ("douyin",0,"one","old","已过期",now-31*86400),
        ])


class DouyinInteractionEntryTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.now=int(time.time())
        self.source=root/"source.db"
        seed(self.source,self.now)
        upstream=ThreadingHTTPServer(("127.0.0.1",0),FixtureHandler)
        upstream.received=[]
        self.enterContext(running(upstream))
        self.wb=Workbench(self.source,root/"data"/"metrics.db",upstream.server_address[1])
        self.addCleanup(self.close_logs)
        self.probe=self.wb.interaction_probe
        self.path=self.probe.path
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE comment_inbox_baseline SET started=?",(self.now-12,))
        self.base=self.enterContext(running(create_server(self.wb,0)))

    def close_logs(self):
        for handler in list(self.wb.logger.handlers):
            self.wb.logger.removeHandler(handler)
            handler.close()

    def inbox(self,query=""):
        with OPENER.open(self.base+"/api/interaction-inbox?"+query,timeout=5) as response:
            return json.load(response)

    def test_scope_filters_and_separate_totals_via_local_http(self):
        self.assertIsNone(self.inbox()["douyin_comments"])
        self.probe.configure(True)
        with patch("mediahub.catalog.call") as request:
            result=self.inbox()
            self.assertEqual([r["body"] for r in result["douyin_comments"]["rows"]],["第二个账号","客户留言"])
            self.assertFalse(result["douyin_comments"]["enabled"])
            self.assertEqual((result["rows"],result["pending"],result["total"]),([],0,0))
            self.assertEqual(self.inbox("platform=douyin&state=pending")["douyin_comments"]["rows"][0]["account_id"],2)
            self.assertEqual(self.inbox("account=1&state=pending")["douyin_comments"]["rows"],[])
            for q in ("platform=xhs","account=3","category=likes","category=connections"):
                self.assertIsNone(self.inbox(q)["douyin_comments"])
            self.wb.comment_inbox.configure(True)
            self.wb.comment_inbox.mark(self.source,1,"a",True)
            preview=self.inbox("platform=douyin&account=1&category=mentions&state=handled")["douyin_comments"]
            self.assertTrue(preview["enabled"])
            self.assertEqual([r["body"] for r in preview["rows"]],["客户留言"])
            request.assert_not_called()
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("interaction_event","interaction_delivery","comment_notice_delivery"):
                self.assertEqual(db.execute("SELECT count(*) FROM "+table).fetchone()[0],0)

    def test_native_only_workbench_read_skips_comment_projection(self):
        self.probe.configure(True)
        with patch("mediahub.interaction_probe.recent_douyin_comments") as projection:
            data=self.inbox("include_work_comments=0")
            projection.assert_not_called()
            self.assertIsNone(data["douyin_comments"])
            self.assertTrue(data["enabled"])
            self.assertEqual([r["account_id"] for r in data["douyin_sources"]],[1,2])
        # The old integration endpoint still returns work comments on demand.
        self.assertEqual(len(self.inbox()["douyin_comments"]["rows"]),2)

    def test_preview_limit_and_missing_comment_schema_do_not_break_native(self):
        self.probe.configure(True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(NULL,'douyin',0,'one',?,'正常','演示',?,'')",
                           [(str(i),self.now-i) for i in range(10)])
        self.assertEqual(len(self.inbox()["douyin_comments"]["rows"]),5)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DROP TABLE commentrecord")
        save_observation(self.path,"douyin",1,"notifications",200,"notice_list",0)
        result=self.inbox("platform=douyin")
        self.assertFalse(result["douyin_comments"]["available"])
        self.assertEqual(result["source_status"][0]["state"],"list_empty")

    def test_timeline_deduplicates_before_pagination_without_creating_notifications(self):
        self.probe.configure(True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(NULL,'douyin',0,'one',?,'正常','演示',?,'')",
                           [(str(i),self.now-i) for i in range(100)])
        save_observation(self.path,"douyin",2,"notifications",200,"notice_list",1,
            [("nid","mentions",self.now-150,"昵称","评论","通知内容","two","作品乙","a")])
        first=self.inbox("timeline=1")
        self.assertEqual((first["total"],len(first["rows"]),first["pending"]),(104,100,15))
        second=self.inbox("timeline=1&offset=100")
        self.assertEqual(len(second["rows"]),4)
        rows=first["rows"]+second["rows"]
        self.assertEqual(second["rows"][-1]["comment_id"],"old")
        matching=[r for r in rows if r["note_id"]=="two"]
        self.assertEqual(len(matching),1)
        self.assertEqual((matching[0]["event_id"],matching[0]["work_id"],matching[0]["body"]),("nid",2,"第二个账号"))
        self.assertEqual(self.inbox("timeline=1&platform=xhs")["total"],1)
        self.assertEqual(self.inbox("timeline=1&search=old")["total"],1)
        self.assertEqual(self.inbox("timeline=1&account=1&state=pending")["total"],13)
        self.assertEqual(self.inbox()["total"],1)

    def test_confirmed_deletion_preserves_history_without_pending_or_duplicate(self):
        self.probe.configure(True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET item_id='99' WHERE id=2")
            db.execute("UPDATE commentrecord SET aweme_id='99',comment_id='88' WHERE aweme_id='two'")
        row={"nid":"50","create_time":self.now,"aweme_id":"99","comment":{"comment":{
            "cid":"88","text":"已删除","user":{"nickname":"客户"}}}}
        def observe(status=200):
            save_observation(self.path,"douyin",2,"notifications",status,"notice_list",1,douyin_events([row]))
        observe()
        before=self.wb.comment_inbox.summary(self.source)["pending"]
        comment=row["comment"]["comment"]
        comment.clear()
        comment.update(cid="88",is_deleted=True,aweme_id="98")
        observe()
        comment["aweme_id"]="99"
        observe(403)
        self.assertEqual(self.inbox("timeline=1&state=pending&account=2")["total"],1)
        observe()
        self.assertEqual(self.inbox("timeline=1&state=pending&account=2")["total"],0)
        self.assertEqual(self.inbox("timeline=1&account=2")["rows"][0]["deleted_origin"],"platform")
        self.assertEqual(self.wb.comment_inbox.summary(self.source)["pending"],before-1)
        self.assertEqual(len(self.wb.comment_inbox.list(self.source,status="deleted")["comments"]),1)

    def test_removed_first_seen_and_unclassified_notices(self):
        self.probe.configure(True)
        header={"nid":"50","type":300,"create_time":self.now,"aweme_id":"99"}
        removed={"cid":"88","is_deleted":True,"text":"原始留言","user":{"nickname":"甲"}}
        def observe(*items):
            self.assertTrue(save_observation(self.path,"douyin",2,"notifications",200,
                "notice_list_v2",len(items),douyin_events(items)))
        def page(scope=""):
            return self.inbox("timeline=1&account=2"+scope)
        def deleted():
            return page("&state=deleted&category=comments")["rows"]
        baseline=page()["pending"]
        observe({**header,"deleted":True,"cid":"88","notice_body":{"text":"作品数据更新"}},
                {**header,"nid":"52","notice":{"content":"https://example.test/?token=secret"}},
                {**header,"nid":"53","content":"第二条通知"})
        self.assertEqual(deleted(),[])
        self.assertCountEqual([p["display_text"] for p in page()["douyin_previews"]],["作品数据更新","","第二条通知"])
        observe(header)
        self.assertEqual(page("&search=99")["douyin_previews"][0]["display_text"],"作品数据更新")
        observe({**header,"aweme_id":"98"})
        self.assertEqual(page()["douyin_previews"][0]["display_text"],"")
        observe({**header,"cid":"89","comment":{"comment":removed}},
                {**header,"comment":{"comment":{**removed,"deleted":False}}})
        self.assertEqual(deleted(),[])
        observe({**header,"comment":{"comment":removed}})
        observe({**header,"comment":{"comment":{"cid":"88","is_deleted":True}}})
        observe(header)
        self.assertEqual(page()["douyin_previews"],[])
        self.assertEqual(page()["pending"],baseline)
        self.assertEqual([(x["body"],x["actor"],x["deleted_origin"]) for x in deleted()],
                         [("原始留言","甲","platform")])
        self.assertFalse(self.inbox("timeline=1&account=1&state=deleted")["rows"])
        observe({**header,"nid":"51","is_comment_deleted":True,"comment_id":"89","content":"摘要"})
        self.assertCountEqual([x["body"] for x in deleted()],["原始留言",""])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event").fetchone()[0],0)

    def test_all_platforms_remain_searchable_with_reception_paused(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            for i,platform in ((8,"kuaishou"),(9,"shipinhao")):
                db.execute("INSERT INTO douyinaccount VALUES(?,?,?,?,'active','','',0,1)",(i,platform,"账号",""))
                db.execute("INSERT INTO accountwork VALUES(?,?,?,'one','作品',1,1)",(i,platform,i))
                db.execute("INSERT INTO commentrecord VALUES(NULL,?,0,'one','a','正文','演示',?,'parent')",
                           (platform,self.now if i==8 else 0))
        self.assertEqual(self.inbox("timeline=1&category=reply")["total"],2)
        self.assertEqual(self.inbox("timeline=1&category=comments")["total"],6)
        self.assertEqual(self.inbox("timeline=1&platform=shipinhao&state=history")["total"],1)
        self.assertEqual(self.inbox("timeline=1&platform=kuaishou&state=pending")["total"],1)
        self.wb.comment_inbox.draft(self.source,9,"a","草稿")
        self.assertEqual(self.inbox("timeline=1&state=draft")["rows"][0]["work_id"],9)
        self.assertEqual(self.inbox("timeline=1&category=likes")["total"],0)

    def test_counts_are_structural_only_and_prior_run_is_not_live(self):
        counts={"interactive_group":[{"count":321,"type":232,"tracking":"PRIVATE"}],"count":313}
        shape=douyin_shape(counts)
        self.assertEqual(shape,{"interactive_group":["array"],"interactive_group[].type":["integer"],
                                "interactive_group[].count":["integer"],"count":["integer"]})
        self.assertEqual(douyin_unread(counts),{})
        with patch("mediahub.interaction_probe.time.time",return_value=self.now-60):
            self.probe.configure(True)
            save_observation(self.path,"douyin",1,"unread_count",200,"count_shape",None,shape=shape)
        self.assertEqual(self.inbox("platform=douyin")["source_status"][0]["state"],"douyin_cached")
        logger=Mock()
        self.probe.tick(logger)
        report=json.loads(logger.info.call_args.args[1])
        self.assertEqual(report["count_fields"],shape)
        self.assertEqual(report["observation_origin"],"historical_snapshot")
        self.assertNotIn("PRIVATE",json.dumps(report))
        save_observation(self.path,"douyin",1,"unread_count",200,"unknown",None)
        self.assertEqual(self.inbox("platform=douyin")["source_status"][0]["state"],"douyin_unverified")
        payload={**counts,"data":{"notice_list_v2":[{"nid":"PRIVATE"}]}}
        self.assertEqual(describe(payload),("notice_list_v2",1))
        self.assertEqual(douyin_shape(payload),{"nid":["string"]})
        self.assertEqual(douyin_unread(payload),{})
