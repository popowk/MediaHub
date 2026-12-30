import sqlite3
import json
from contextlib import closing
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mediahub.comment_inbox import CommentInbox


class CommentInboxTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source=Path(tmp.name)/"upstream.sqlite"
        self.path=Path(tmp.name)/"local.sqlite"
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                CREATE TABLE douyinaccount(id INTEGER PRIMARY KEY,platform TEXT,alias TEXT,nickname TEXT,status TEXT);
                CREATE TABLE accountwork(id INTEGER PRIMARY KEY,platform TEXT,account_id INTEGER,item_id TEXT,desc TEXT,comment_count INTEGER,create_time INTEGER);
                CREATE TABLE commentrecord(id INTEGER PRIMARY KEY,platform TEXT,watch_id INTEGER,aweme_id TEXT,comment_id TEXT,text TEXT,user_nickname TEXT,create_time INTEGER,reply_to TEXT);
                INSERT INTO douyinaccount VALUES(1,'douyin','抖音号','','active'),(2,'xhs','','小红书号','active'),(3,'shipinhao','','视频号','active'),(4,'shipinhao','','其他账号','active');
                INSERT INTO accountwork VALUES(1,'douyin',1,'same','抖音作品',2,100),(2,'xhs',2,'same','小红书作品',3,200),(3,'shipinhao',3,'c','视频号作品',1,300),(4,'shipinhao',3,'ambiguous','重复作品',1,400),(5,'shipinhao',4,'ambiguous','重复作品',1,400);
                INSERT INTO commentrecord VALUES(1,'douyin',0,'same','m1','评论1','客户1',1000,''),(2,'douyin',0,'same','m1','评论1','客户1',1000,''),(3,'xhs',0,'same','m1','评论2','客户2',1001,''),(4,'shipinhao',0,'c','m3','评论3','客户3',1002,''),(5,'shipinhao',0,'ambiguous','m4','归属不明','客户4',1003,''),(6,'douyin',1,'same','m5','外部监控','客户5',1004,''),(7,'xhs',0,'same','','无ID','客户6',1005,'');
            """)
        self.inbox=CommentInbox(self.path)
        self.wb=SimpleNamespace(source=self.source,upstream_port=12345,upstream_status=Mock(),
                                stop_event=threading.Event(),logger=Mock())
        self.wb.upstream_status.status.return_value={"ready":True}

    def test_local_work_counts_ignore_filters_duplicates_and_external_watches(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                INSERT INTO douyinaccount VALUES(5,'kuaishou','','快手','active');
                INSERT INTO accountwork VALUES(6,'kuaishou',5,'c','作品',3,350),(7,'shipinhao',3,'new','待核对',1,120);
                INSERT INTO commentrecord VALUES
                    (30,'shipinhao',0,'c','m3','重复','',1002,''),
                    (31,'shipinhao',0,'c','old','未提供时间','',0,''),
                    (32,'shipinhao',1,'new','ext','外部','',1010,''),
                    (33,'shipinhao',0,'new','blank','   ','',0,''),
                    (34,'kuaishou',0,'c','m3','快手','',1011,''),
                    (35,'kuaishou',0,'c','','无编号','',1012,'');
            """)
        view=self.inbox.list(self.source,status="pending",search="不存在的关键词")
        self.assertEqual(view["comments"],[])
        self.assertEqual({w["work_id"]:w["local_comment_count"] for w in view["works"]
                          if "local_comment_count" in w},{3:2,6:1,7:0})
        self.assertEqual(self.inbox.list(self.source,"shipinhao","3")["works"][0]["local_comment_count"],2)

    def test_channels_body_without_time_stays_visible_as_history_only(self):
        baseline=self.inbox.summary(self.source)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(?,?,?,?,?,?,?,?,?)",[
                (21,"shipinhao",0,"c","ok","正文","",0,""),
                (22,"shipinhao",0,"c","blank"," \n　","",0,""),
                (23,"shipinhao",0,"c","", "缺编号","",0,""),
                (24,"shipinhao",1,"c","watch","外部监控","",0,""),
                (25,"shipinhao",0,"ambiguous","foreign","非唯一归属","",0,""),
                (26,"douyin",0,"same","unknown","其他平台","",0,"")])
        def ids(**kw):
            return [r["comment_id"] for r in self.inbox.list(self.source,**kw)["comments"]]
        self.assertEqual(ids(platform="shipinhao"),["m3","ok"])
        self.assertEqual(ids(platform="shipinhao",account="3",search="正文",status="history"),["ok"])
        self.assertNotIn("unknown",ids())
        self.assertNotIn("ok",ids(status="pending"))
        self.assertEqual(self.inbox.summary(self.source),baseline)
        self.inbox.mark(self.source,3,"ok",True)
        self.assertEqual(ids(platform="shipinhao",status="handled"),["ok"])
        self.assertEqual(self.inbox.summary(self.source),baseline)

    def test_read_only_reply_status_survives_restart_and_rejects_reused_task(self):
        from mediahub.exact_comment_reply import MARKER,reservation_key,digest_value
        target=dict(work_id=1,account_id=1,item_id="123",comment_id="456")
        receipt=dict(target,id=7,created_at="2026-01-01T00:00:00",content_hash=digest_value("reply"))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                CREATE TABLE tasksubmission(digest TEXT PRIMARY KEY,scope TEXT,response_json TEXT);
                CREATE TABLE commenttask(id INTEGER PRIMARY KEY,platform TEXT,content_source TEXT,
                    account_id INTEGER,aweme_id TEXT,target_comment_id TEXT,content TEXT,
                    created_at TEXT,status TEXT,result TEXT);
                UPDATE accountwork SET item_id='123' WHERE id=1;
                UPDATE commentrecord SET aweme_id='123',comment_id='456' WHERE id IN (1,2);
            """)
            self.assertEqual(self.inbox.reply_status(self.source,target),"none")
            db.execute("INSERT INTO tasksubmission VALUES(?,?,?)",
                (reservation_key("123","456"),"mediahub-exact-target-v1",json.dumps(receipt)))
            db.execute("INSERT INTO commenttask VALUES(7,'douyin',?,1,'123','456','reply',"
                       "'2026-01-01 00:00:00.000000','done','987')",(MARKER,))
        with patch("mediahub.comment_inbox.catalog.call") as call:
            restored=CommentInbox(self.path)
            self.assertEqual(restored.draft(self.source,1,"456")["reply_status"],"done")
            for sql in ("UPDATE commenttask SET content='other'","DELETE FROM commenttask",
                        "UPDATE tasksubmission SET response_json='invalid'"):
                with closing(sqlite3.connect(self.source)) as db,db:
                    db.execute(sql)
                self.assertEqual(restored.draft(self.source,1,"456")["reply_status"],"uncertain")
            call.assert_not_called()

    def test_native_notice_bridges_stale_counts_then_yields_to_real_record(self):
        import time
        from mediahub.interaction_probe import InteractionProbe
        probe=InteractionProbe(self.path)
        now=int(time.time())
        with closing(sqlite3.connect(self.source)) as db,db:
            for column in ("group_name","account_role","follower_count","aweme_count"):
                db.execute("ALTER TABLE douyinaccount ADD COLUMN "+column)
            db.execute("UPDATE accountwork SET comment_count=0 WHERE id=1")
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_inbox_baseline SET started=?",(now-100,))
            for ident,account,cid,title in [("1",1,"42","评论"),("2",1,"42","评论"),
                                           ("3",4,"43","评论"),("4",1,"","提到了你")]:
                db.execute("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title,comment_id)
                    VALUES('douyin',?,?,'mentions',?,'客户',?,'仓库咨询','same','作品',?)""",
                    (account,ident,now,title,cid))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        rows=self.inbox.list(self.source,status="pending",search="仓库")["comments"]
        self.assertEqual(len(rows),1)
        self.assertEqual(self.inbox.summary(self.source)["pending"],1)
        with self.assertRaises(ValueError):
            self.inbox.target(self.source,1,"42")
        probe.mark(self.source,"douyin",1,rows[0]["event_id"],True)
        self.assertEqual(self.inbox.summary(self.source)["pending"],0)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO commentrecord VALUES(20,'douyin',0,'same','42','仓库咨询原文','客户',?,'')",(now-8,))
        rows=self.inbox.list(self.source,status="handled",search="仓库")["comments"]
        self.assertEqual([c["text"] for c in rows],["仓库咨询原文"])
        self.assertNotIn("event_id",rows[0])
        self.assertEqual(self.inbox.summary(self.source)["pending"],0)

    def test_review_filter_and_batch(self):
        from mediahub.interaction_probe import InteractionProbe,xhs_events,save_observation
        import time
        probe=InteractionProbe(self.path)
        probe.configure(True,xhs_auto=True)
        row={"id":"task","time":int(time.time()),"itemInfo":{"type":"note_info","id":"same"},
             "commentInfo":{"id":"m1","illegalInfo":{"illegalStatus":"DELETED"}}}
        events=xhs_events("mentions",{"messageList":[row]})
        self.assertEqual(events,[])
        save_observation(self.path,"xhs",2,"mentions",200,"messageList",1,events)
        rows=self.inbox.list(self.source,status="deleted",search="客户2")["comments"]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["platform"],"xhs")
        self.assertEqual(self.inbox.list(self.source,status="deleted",platform="douyin")["comments"],[])
        with self.assertRaises(ValueError):
            self.inbox.handle_page(self.source,rows+[dict(rows[0],account_id=888)])
        self.assertFalse(self.inbox.list(self.source,status="handled")["comments"])
        self.inbox.handle_page(self.source,rows)
        self.assertEqual(len(self.inbox.list(self.source,status="handled")["comments"]),1)
        self.inbox.review_deleted(self.source,1,"m1",True)
        self.assertEqual(len(self.inbox.list(self.source,status="deleted")["comments"]),2)
        self.inbox.review_deleted(self.source,1,"m1",False)
        self.assertEqual(len(self.inbox.list(self.source,status="deleted")["comments"]),1)

    def test_only_verified_own_work_comments_and_no_invented_unread_counts(self):
        data=self.inbox.list(self.source)
        self.assertEqual({w["work_id"] for w in data["works"]},{1,2,3})
        self.assertEqual([r["text"] for r in data["comments"]],["评论3","评论2","评论1"])
        self.assertEqual(self.inbox.list(self.source,"xhs")["comments"][0]["account_name"],"小红书号")
        self.assertFalse(data["enabled"])
        with self.assertRaises(ValueError):
            self.inbox.list(self.source,"unsupported")

    def test_creator_ks_uses_separate_endpoint_and_local_history_only(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                INSERT INTO douyinaccount VALUES(5,'kuaishou','','快手号','active');
                UPDATE accountwork SET comment_count=0;
                INSERT INTO accountwork VALUES(6,'kuaishou',5,'same','作品',2,0),
                                               (7,'kuaishou',5,'pending','预约',5,11000);
                INSERT INTO commentrecord VALUES(8,'kuaishou',0,'same','m1','快手正文','客户',9998,'');
            """)
        self.assertEqual(self.inbox.next_work(self.source,10000)["work_id"],6)
        self.assertEqual(self.inbox.list(self.source,"kuaishou")["comments"][0]["text"],"快手正文")
        self.wb.notifications=Notifications()
        self.wb.notifications.add("群","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh")
        with patch("mediahub.notifications.time.time",return_value=9990):
            self.wb.notifications.configure_comments("群",True)
        self.wb.comment_notify_wake=Mock()
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":False,"added":1,"partial":True}) as call,patch(
                "mediahub.comment_notifications.deliver") as send:
            self.assertEqual(self.inbox.sync(self.wb,6)["state"],"partial")
            call.assert_called_once_with(12345,"/api/account-works/6/creator-comments/sync",timeout=120)
            self.wb.comment_notify_wake.set.assert_not_called()
            CommentNotifications(self.path).tick(self.wb)
            send.assert_not_called()
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO accountwork VALUES(8,'kuaishou',4,'same','冲突',1,300)")
        self.assertFalse(self.inbox.list(self.source,"kuaishou")["comments"])

    def test_no_dispatch_releases_only_this_reservation(self):
        self.inbox.configure(True)
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch.object(
                self.inbox,"sync",return_value={"state":"busy"}) as sync:
            self.inbox.run(self.wb)
            def later_pause(wb,work,*,origin):
                self.assertEqual(origin,"recent")
                with closing(self.inbox.connect()) as db,db:
                    db.execute("UPDATE comment_account_pause SET due=19000 WHERE account_id=3")
                return {"state":"unavailable"}
            sync.side_effect=later_pause
            self.inbox.run(self.wb)
            self.assertEqual([call.args[1] for call in sync.call_args_list],[3,3])
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=3").fetchone(),(19000,))

    def test_partial_preserves_explicit_restriction_even_on_progress(self):
        for index,(signal,expected) in enumerate((("risk_http_429","platform_hold"),("logged_out","auth_required"))):
            now=10000+index*20000
            with patch("mediahub.comment_inbox.time.time",return_value=now),patch(
                    "mediahub.comment_inbox.catalog.call",return_value={"partial":True,"added":1,
                    "error":"douyin_api_comments:"+signal,"retry_after_seconds":5000}):
                self.assertEqual(self.inbox.sync(self.wb,1),{"state":"partial","next_due":now+5000})
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT reason FROM comment_read_retry WHERE scope='account'").fetchone(),(expected,))
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=1").fetchone(),(now+5000,))

    def test_channels_management_messages_rotate_as_unverified(self):
        from mediahub import catalog
        from io import BytesIO
        from urllib.error import HTTPError
        for i,(detail,state) in enumerate((
                ("视频号评论管理页复查：有带作品标识的候选，未确认目标入口","unverified"),
                ("视频号评论管理页复查：未识别到带作品标识的选项或可见评论按钮","unverified"),
                ("视频号评论管理页滚动后仍无可见评论入口","unverified"),
                ("视频号评论入口作品标识不匹配","uncertain"))):
            body=BytesIO(json.dumps({"detail":"抓评论失败:"+detail+"(详情见服务端控制台日志)"}).encode())
            error=HTTPError("http://127.0.0.1",400,"failed",{},body)
            error.creatorhub_route="POST /api/account-works/3/comments/sync"
            error.creatorhub_reason=catalog.upstream_error_reason(error)
            with patch("mediahub.comment_inbox.time.time",return_value=10000+i*50000),patch(
                    "mediahub.comment_inbox.catalog.call",side_effect=error),self.assertRaises(HTTPError):
                self.inbox.sync(self.wb,3)
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT state FROM comment_inbox_scan WHERE account_id=3").fetchone(),(state,))
            error.close()

    def test_manual_sync_uses_exact_verified_native_work_and_persists_cooldown(self):
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":True,"fetched":1}) as call:
            self.assertEqual(self.inbox.sync(self.wb,3)["state"],"collected")
            call.assert_called_once_with(12345,"/api/account-works/3/comments/sync",timeout=120)
            self.assertEqual(CommentInbox(self.path).sync(self.wb,3)["state"],"deferred")
            with self.assertRaises(ValueError):
                self.inbox.sync(self.wb,4)
            self.assertEqual(call.call_count,1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=2 WHERE id=3")
        self.assertTrue(self.inbox.list(self.source,"shipinhao")["works"][0]["count_changed"])

    def test_uncertain_read_preserves_cooldown_and_auto_disabled_by_default(self):
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",side_effect=TimeoutError) as call:
            self.inbox.run(self.wb)
            call.assert_not_called()
            with self.assertRaises(TimeoutError):
                self.inbox.sync(self.wb,3)
            self.assertEqual(self.inbox.sync(self.wb,3)["state"],"deferred")
        self.inbox.configure(True)
        self.assertTrue(CommentInbox(self.path).enabled())

    def test_recovering_account_does_not_consume_a_comment_slot(self):
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                DELETE FROM accountwork WHERE id<>1;
                CREATE TABLE accountriskstate(account_id INTEGER PRIMARY KEY,risk_level INTEGER);
                INSERT INTO accountriskstate VALUES(1,1);
            """)
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,1,'partial')",(now-1,))
        self.inbox.configure(True)
        self.wb.account_sync=SimpleNamespace(risk_policy=lambda:(True,0))
        with patch("mediahub.comment_inbox.time.time",return_value=now),patch.object(self.inbox,"sync") as sync:
            self.inbox.run(self.wb)
            sync.assert_not_called()
        self.assertIsNone(self.inbox.next_work(self.source,now,cooldown_enabled=True,risk_window=0))
        self.assertEqual(self.inbox.next_work(self.source,now,cooldown_enabled=False)["work_id"],1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO accountwork VALUES(8,'xhs',2,'new','',1,?)",(now-60,))
        self.assertEqual(self.inbox.next_work(self.source,now,cooldown_enabled=True)["work_id"],8)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountriskstate SET risk_level=0")
        self.assertEqual(self.inbox.next_work(self.source,now+1,cooldown_enabled=True)["work_id"],1)
        with closing(self.inbox.connect()) as db:
            self.assertEqual(db.execute("SELECT due,state FROM comment_inbox_scan").fetchall(),[(now-1,"partial")])
            self.assertEqual(db.execute("SELECT count(*) FROM comment_account_pause").fetchone(),(0,))

    def test_direct_risk_pauses_only_automatic_direct_douyin_selection(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                ALTER TABLE douyinaccount ADD COLUMN exit_ip TEXT;
                ALTER TABLE douyinaccount ADD COLUMN proxy TEXT;
                CREATE TABLE riskevent(network_key TEXT,outcome TEXT,occurred_at TEXT);
                INSERT INTO riskevent VALUES('direct','risk',datetime(10000,'unixepoch'));
                UPDATE accountwork SET comment_count=0 WHERE platform!='douyin';
            """)
        self.assertIsNone(self.inbox.next_work(self.source,10242,rotate=True))
        self.assertEqual(self.inbox.next_work(self.source,10901)["work_id"],1)
        self.assertIsNone(self.inbox.next_work(self.source,10901,risk_window=3600))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=1 WHERE id=2")
        self.assertEqual(self.inbox.next_work(self.source,10242)["work_id"],2)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0 WHERE id=2")
            db.execute("UPDATE douyinaccount SET proxy='other' WHERE id=1")
        self.assertEqual(self.inbox.next_work(self.source,10242)["work_id"],1)

    def test_account_rotation_and_pacing_deadlines(self):
        self.inbox.configure(True)
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch.object(self.inbox,"sync") as sync:
            for _ in range(4):
                self.inbox.run(self.wb)
            self.assertEqual([c.args[1] for c in sync.call_args_list],[3,2,1])
        with patch("mediahub.comment_inbox.time.time",return_value=11000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"skipped":True,"reason":"kind_gap"}):
            self.assertEqual(self.inbox.sync(self.wb,1)["next_due"],11300)
        with patch("mediahub.comment_inbox.time.time",return_value=11000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"skipped":True,"reason":"operation_pacing","retry_after_seconds":900}):
            self.assertEqual(self.inbox.sync(self.wb,2)["next_due"],11900)

    def test_current_posts_get_bounded_early_checks_only_after_verified_publication(self):
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                ALTER TABLE accountwork ADD COLUMN status TEXT;
                ALTER TABLE accountwork ADD COLUMN fetched_at TEXT;
                DELETE FROM accountwork WHERE id NOT IN (1,3);
                UPDATE accountwork SET comment_count=0,status='scheduled',create_time=1999400,
                    fetched_at='1970-01-24 03:33:19';
            """)
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET status='',fetched_at='1970-01-24 02:00:00' WHERE id=1")
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET status='published' WHERE id=3")
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=1 WHERE id=3")
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],3)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0 WHERE id=3")
            db.execute("UPDATE accountwork SET fetched_at='1970-01-24 03:33:19' WHERE id=1")
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,0,'collected')",(now+300,))
        self.assertIsNone(self.inbox.next_work(self.source,now+899))
        self.assertEqual(self.inbox.next_work(self.source,now+900)["work_id"],1)
        self.assertIsNone(self.inbox.next_work(self.source,now+3*3600))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET status='',fetched_at='1970-01-24 03:33:19' WHERE id=1")
            db.execute("UPDATE accountwork SET create_time=?,comment_count=8 WHERE id=1",(now-20*3600,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_inbox_scan SET due=?,seen_count=8 WHERE account_id=1",(now-601,))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (3,6)",(now-30,))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id=1",(now-4500,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+300,))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+300)["work_id"],1)

    def test_active_older_conversation_uses_the_same_bounded_slot_then_expires(self):
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executescript("""
                ALTER TABLE accountwork ADD COLUMN status TEXT;
                ALTER TABLE accountwork ADD COLUMN fetched_at TEXT;
                DELETE FROM accountwork WHERE id<>1;
                UPDATE accountwork SET status='',fetched_at='1970-01-24 03:33:19';
                INSERT INTO accountwork VALUES(2,'douyin',1,'new','新作',0,1999200,'','1970-01-24 03:33:19');
            """)
            db.execute("UPDATE commentrecord SET create_time=? WHERE id=1",(now-500,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,2,'collected')",(now-600,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        self.assertEqual(self.inbox.next_work(self.source,now+4901)["work_id"],2)
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_inbox_scan SET due=?,state='partial'",(now+900,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],2)
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+1200,))
        self.assertIsNone(self.inbox.next_work(self.source,now))

    def test_repeated_risky_history_waits_for_fresh_evidence_not_a_timer(self):
        from mediahub.interaction_probe import InteractionProbe
        InteractionProbe(self.path)
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>1")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,2,'partial')",(now-10,))
            db.execute("INSERT INTO comment_read_retry VALUES('douyin',1,'work','same','empty_reply',4,?,'same',2)",(now-21610,))
            for account,item,stamp in ((1,"same",now-30000),(2,"same",now-1),(1,"different",now-1)):
                db.execute("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title,comment_id)
                    VALUES('douyin',?,?,'mentions',?,'','评论','咨询',?,'','42')""",
                    (account,str(stamp)+item,stamp,item))
        self.assertIsNone(self.inbox.next_work(self.source,now,rotate=True))
        self.assertIsNone(CommentInbox(self.path).next_work(self.source,now+3*86400))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=3")
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=2,create_time=?",(now-86400,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET create_time=100")
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE interaction_event SET event_time=? WHERE account_id=1 AND note_id='same'",(now-1,))
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+300,))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+300)["work_id"],1)

    def test_fast_notice_and_count_increase_win_rotation_but_keep_deadlines(self):
        from mediahub.interaction_probe import InteractionProbe
        InteractionProbe(self.path)
        now=2000000
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now-4,))
            db.execute("INSERT INTO comment_account_pause VALUES('shipinhao',3,?)",(now-8,))
            db.execute("INSERT INTO comment_inbox_scan VALUES('shipinhao',3,'c',?,0,'collected')",(now-300,))
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,2,'collected')",(now+15,))
            db.execute("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title,comment_id)
                    VALUES('douyin',1,'1','mentions',?,'客户','评论','咨询','same','作品','42')""",(now-10,))
        self.assertEqual(self.inbox.next_work(self.source,now,rotate=True)["work_id"],3)
        self.assertEqual(self.inbox.next_work(self.source,now+15,rotate=True)["work_id"],1)
        self.inbox.configure(True)
        self.inbox.next_tick=float("inf")
        with patch("mediahub.comment_inbox.threading.Thread") as worker:
            self.inbox.tick(self.wb)
            worker.assert_not_called()
            self.inbox.wake()
            self.inbox.tick(self.wb)
            worker.return_value.start.assert_called_once()

    def test_delay_measures_only_this_works_committed_native_rows(self):
        from mediahub.comment_inbox import _arrival_delay
        work={"platform":"douyin","item_id":"same"}
        self.assertIsNone(_arrival_delay(self.source,work,7660,7672))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("ALTER TABLE commentrecord ADD COLUMN created_at TEXT")
            db.execute("UPDATE commentrecord SET created_at=datetime(7671,'unixepoch')")
            db.execute("UPDATE commentrecord SET create_time=10 WHERE id IN (3,6)")
        self.assertEqual(_arrival_delay(self.source,work,7660,7672),6671)
        self.assertIsNone(_arrival_delay(self.source,work,7673,7999))

    def test_auto_reads_at_most_one_candidate(self):
        self.inbox.configure(True)
        with patch.object(self.inbox,"sync") as sync:
            self.inbox.run(self.wb)
            sync.assert_called_once_with(self.wb,3,origin="sweep")
        self.assertFalse(self.inbox.running)

    def test_account_filter_and_local_handled_status_survive_restart(self):
        import time
        stamp=int(time.time())+1
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (1,2,3)",(stamp,))
        scoped=self.inbox.list(self.source,account="1")
        self.assertEqual({w["work_id"] for w in scoped["works"]},{1})
        self.assertEqual(len(scoped["comments"]),1)
        self.assertEqual(scoped["comments"][0]["status"],"pending")
        self.assertEqual(len(scoped["accounts"]),4)
        self.inbox.mark(self.source,1,"m1",True)
        restored=CommentInbox(self.path)
        self.assertEqual(restored.list(self.source,"douyin")["comments"][0]["status"],"handled")
        self.assertEqual(restored.list(self.source,"xhs")["comments"][0]["status"],"pending")
        self.assertEqual(restored.list(self.source,"shipinhao")["comments"][0]["status"],"history")
        restored.mark(self.source,1,"m1",False)
        self.assertEqual(restored.list(self.source,"douyin")["comments"][0]["status"],"pending")
        for work_id,comment_id in ((4,"m4"),(1,"m5"),(3,"m1")):
            with self.assertRaises(ValueError):
                restored.mark(self.source,work_id,comment_id,True)
        with self.assertRaises(ValueError):
            restored.list(self.source,account="invalid")

    def test_pending_sidebar_count_deduplicates_and_excludes_handled_or_unowned_comments(self):
        import time
        stamp=int(time.time())+1
        self.assertEqual(self.inbox.summary(self.source),{"pending":0,"available":True})
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=?",(stamp,))
        self.assertEqual(self.inbox.summary(self.source),{"pending":3,"available":True})
        self.inbox.mark(self.source,2,"m1",True)
        self.assertEqual(CommentInbox(self.path).summary(self.source)["pending"],2)
        self.assertEqual(self.inbox.summary(self.source.with_name("missing.sqlite")),{"pending":0,"available":False})

    def test_comment_webhooks_are_opt_in_scoped_recent_and_deduplicated(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        import time
        now=int(time.time())+10
        n=Notifications()
        url="https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh"
        n.add("a",url,dm_enabled=True,platform="douyin",account="1")
        n.add("b",url,platform="xhs",account="2")
        self.wb.notifications=n
        worker=CommentNotifications(self.path)
        with patch("mediahub.comment_notifications.deliver") as send,patch(
                "mediahub.notifications.time.time",return_value=now-10):
            worker.tick(self.wb)
            send.assert_not_called()
            old_dm=n.routes()["a"]["route_id"]
            n.configure_comments("a",True)
            n.configure_comments("b",True)
            self.assertEqual(n.routes()["a"]["route_id"],old_dm)
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (1,2,3)",(now-5,))
            with patch("mediahub.comment_notifications.time.time",return_value=now):
                worker.tick(self.wb)
                self.assertEqual(send.call_count,2)
                messages=[c.args[1] for c in send.call_args_list]
                self.assertTrue(any("评论1" in m and "抖音号" in m for m in messages))
                self.assertTrue(any("评论2" in m and "小红书号" in m for m in messages))
                CommentNotifications(self.path).tick(self.wb)
                self.assertEqual(send.call_count,2)

    def test_uncertain_comment_delivery_not_replayed(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        import time
        now=int(time.time())+10
        n=Notifications()
        n.add("a","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="shipinhao")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-10):
            n.configure_comments("a",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (4,5)",(now-5,))
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch(
                "mediahub.comment_notifications.deliver",side_effect=TimeoutError) as send:
            CommentNotifications(self.path).tick(self.wb)
            CommentNotifications(self.path).tick(self.wb)
            send.assert_called_once()

    def test_reply_draft_is_scoped_persistent_and_never_marks_sent(self):
        self.assertEqual(self.inbox.draft(self.source,1,"m1")["draft"],"")
        saved=self.inbox.draft(self.source,1,"m1","您好，请问您需要哪种摄像头？")
        self.assertEqual(saved["target"]["user_nickname"],"客户1")
        restored=CommentInbox(self.path)
        self.assertEqual(restored.draft(self.source,1,"m1")["draft"],saved["draft"])
        self.assertEqual(restored.draft(self.source,2,"m1")["draft"],"")
        self.assertEqual(restored.list(self.source,"douyin")["comments"][0]["status"],"history")
        restored.draft(self.source,1,"m1","")
        self.assertEqual(restored.draft(self.source,1,"m1")["draft"],"")
        for work,comment,content in ((3,"m1","wrong"),(4,"m4","ambiguous"),(1,"m1","x"*2001)):
            with self.assertRaises(ValueError):
                restored.draft(self.source,work,comment,content)

    def test_pending_draft_filter_is_scoped_and_excludes_handled(self):
        self.inbox.draft(self.source,1,"m1","reply draft")
        self.inbox.draft(self.source,2,"m1","another draft")
        data=self.inbox.list(self.source,"douyin",status="draft")
        self.assertEqual([(r["comment_id"],r["has_draft"],r["status"]) for r in data["comments"]],[("m1",1,"history")])
        self.assertNotIn("reply draft",str(data))
        self.assertEqual(len(self.inbox.list(self.source,status="draft")["comments"]),2)
        self.inbox.mark(self.source,1,"m1",True)
        self.assertEqual(self.inbox.list(self.source,"douyin",status="draft")["comments"],[])
        self.inbox.mark(self.source,1,"m1",False)
        self.assertEqual(len(self.inbox.list(self.source,"douyin",status="draft")["comments"]),1)
        self.inbox.draft(self.source,1,"m1","")
        self.assertEqual(self.inbox.list(self.source,"douyin",status="draft")["comments"],[])
        self.assertEqual(len(self.inbox.list(self.source,"xhs",status="draft")["comments"]),1)

    def test_native_and_historical_handling_share_exact_owned_comment(self):
        import time
        from mediahub.interaction_probe import InteractionProbe,save_observation,xhs_events
        now=int(time.time())
        probe=InteractionProbe(self.path)
        probe.configure(True)
        def event(event_id):
            return xhs_events("mentions",{"messageList":[{"id":event_id,"time":now,
                "title":"评论","commentInfo":{"id":"m1","content":"评论2"},
                "itemInfo":{"id":"same","type":"note_info"}}]},now)
        self.assertTrue(save_observation(self.path,"xhs",2,"mentions",200,"messageList",1,event("native1")))
        self.assertTrue(save_observation(self.path,"xhs",3,"mentions",200,"messageList",1,event("other")))
        self.inbox.mark(self.source,2,"m1",True)
        self.assertTrue(save_observation(self.path,"xhs",2,"mentions",200,"messageList",1,event("native2")))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event WHERE account_id=2 AND handled_at IS NOT NULL").fetchone()[0],2)
            self.assertIsNone(db.execute("SELECT handled_at FROM interaction_event WHERE event_id='other'").fetchone()[0])
        with patch("mediahub.catalog.accounts",return_value=[{"id":2,"platform":"xhs","status":"active"}]):
            probe.mark(self.source,"xhs",2,"native1",False)
            self.assertEqual(self.inbox.list(self.source,"xhs")["comments"][0]["status"],"history")
            self.assertEqual(probe.list(self.source)["pending"],2)
            probe.mark(self.source,"xhs",2,"native2",True)
            self.assertEqual(self.inbox.list(self.source,"xhs")["comments"][0]["status"],"handled")
            self.assertEqual(probe.list(self.source)["pending"],0)
        self.assertEqual(self.inbox.list(self.source,"douyin")["comments"][0]["status"],"history")

    def test_explicit_douyin_reply_requires_confirmed_receipt_before_handling(self):
        from mediahub.exact_comment_reply import ROUTE
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET item_id='1234' WHERE id=1")
            db.execute("UPDATE commentrecord SET aweme_id='1234',comment_id='5678' WHERE id IN (1,2)")
        self.wb.exact_reply_token="a"*64
        key="b"*32
        from urllib.error import HTTPError
        from mediahub.catalog import EXACT_REPLY_CONFLICTS
        conflict=HTTPError("http://localhost",409,"secret",{},None)
        conflict.creatorhub_route="POST "+ROUTE
        conflict.creatorhub_reason=EXACT_REPLY_CONFLICTS["Existing reply reservation or task; reconcile before further sending"]
        with patch("mediahub.comment_inbox.catalog.call",side_effect=conflict) as call:
            result=self.inbox.send_reply(self.wb,1,"5678","reply",key)
            self.assertEqual(result["status"],"uncertain")
            self.assertIn("已有回复任务",result["message"])
            self.assertNotIn("secret",result["message"])
            self.assertEqual(call.call_count,1)
        with patch("mediahub.comment_inbox.catalog.call",return_value={"task_id":1,"status":"done","reply_id":"ok"}) as call:
            self.assertEqual(self.inbox.send_reply(self.wb,1,"5678","reply",key)["status"],"uncertain")
            self.assertEqual(self.inbox.list(self.source,"douyin")["comments"][0]["status"],"history")
            call.assert_called_once_with(12345,ROUTE,{"work_id":1,"comment_id":"5678","content":"reply"},
                                         timeout=90,idempotency_key=key,reply_token="a"*64)
        with patch("mediahub.comment_inbox.catalog.call",side_effect=TimeoutError) as call:
            self.assertEqual(self.inbox.send_reply(self.wb,1,"5678","reply",key)["status"],"uncertain")
            self.assertEqual(self.inbox.list(self.source,"douyin")["comments"][0]["status"],"history")
        with patch("mediahub.comment_inbox.catalog.call",return_value={"task_id":1,"status":"done","reply_id":"9012"}) as call:
            self.assertEqual(self.inbox.send_reply(self.wb,1,"5678","reply",key)["status"],"done")
            self.assertEqual(self.inbox.list(self.source,"douyin")["comments"][0]["status"],"handled")
            with self.assertRaises(ValueError):
                self.inbox.send_reply(self.wb,2,"m1","reply",key)
            with self.assertRaises(ValueError):
                self.inbox.send_reply(self.wb,1,"5678","reply","invalid")
            self.assertEqual(call.call_count,1)

    def test_reply_target_rejects_conflict_hidden_by_newer_identical_rows(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET reply_to='different-parent' WHERE id=1")
            db.execute("""INSERT INTO commentrecord VALUES
                (8,'douyin',0,'same','m1','评论1','客户1',1000,'')""")
        with self.assertRaisesRegex(ValueError,"原始记录不一致"):
            self.inbox.draft(self.source,1,"m1","reply")
        with self.assertRaisesRegex(ValueError,"原始记录不一致"):
            self.inbox.mark(self.source,1,"m1",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET reply_to='' WHERE id=1")
        self.assertEqual(self.inbox.draft(self.source,1,"m1","reply")["draft"],"reply")

    def test_reply_target_rejects_inactive_account(self):
        self.inbox.draft(self.source,1,"m1","existing")
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE douyinaccount SET status='invalid' WHERE id=1")
        with self.assertRaisesRegex(ValueError,"账号已失效"):
            self.inbox.draft(self.source,1,"m1","replacement")
        with self.assertRaisesRegex(ValueError,"账号已失效"):
            self.inbox.mark(self.source,1,"m1",True)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT content FROM comment_reply_draft").fetchone(),("existing",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_inbox_handled").fetchone()[0],0)

    def test_reply_target_rejects_conflicting_duplicate_rows(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET user_nickname='另一个客户' WHERE id=2")
        with self.assertRaises(ValueError):
            self.inbox.draft(self.source,1,"m1","reply")

    def test_comment_delivery_history_migrates_old_claims_and_records_latency(self):
        from mediahub.comment_notifications import CommentNotifications
        from mediahub.notifications import Notifications
        import time
        now=int(time.time())+10
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("""CREATE TABLE comment_notice_delivery(
                route_id TEXT NOT NULL,platform TEXT NOT NULL,account_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,comment_id TEXT NOT NULL,stamp REAL NOT NULL,state TEXT NOT NULL,
                PRIMARY KEY(route_id,platform,account_id,item_id,comment_id))""")
            db.execute("INSERT INTO comment_notice_delivery VALUES(?,?,?,?,?,?,?)",
                       ("old","douyin",1,"same","old",now-100,"sent"))
        worker=CommentNotifications(self.path)
        old=worker.history()["rows"][0]
        self.assertIsNone(old["delay_seconds"])
        self.assertIsNone(old["target"])
        n=Notifications()
        n.add("运营群","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="shipinhao")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-10):
            n.configure_comments("运营群",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id=4",(now-5,))
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch(
                "mediahub.comment_notifications.deliver") as send:
            worker.tick(self.wb)
            send.assert_called_once()
        history=worker.history()
        self.assertEqual(history["sent"],2)
        row=history["rows"][0]
        self.assertEqual(row["target"],"运营群")
        self.assertEqual(row["delay_seconds"],5)
        self.assertEqual(row["state"],"sent")
        self.assertGreaterEqual(row["elapsed_ms"],0)
        self.assertNotIn("abcdefgh",str(history))
        self.assertNotIn("评论3",str(history))

    def test_comment_delivery_rotates_busy_destinations(self):
        from mediahub.comment_notifications import CommentNotifications
        from mediahub.notifications import Notifications
        import time
        now=int(time.time())+10
        n=Notifications()
        for name in ("A","B"):
            n.add(name,"https://open.feishu.cn/open-apis/bot/v2/hook/"+name+"abcdefgh",platform="douyin")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-10):
            for name in ("A","B"):
                n.configure_comments(name,True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(?,?,?,?,?,?,?,?,?)",
                [(100+i,"douyin",0,"same","new"+str(i),"正文","客户",now-5,"") for i in range(12)])
        worker=CommentNotifications(self.path)
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch(
                "mediahub.comment_notifications.deliver") as send:
            self.assertTrue(worker.tick(self.wb))
            self.assertEqual(send.call_count,5)
            self.assertTrue(all(c.args[0]["url"].endswith("Aabcdefgh") for c in send.call_args_list))
            self.assertTrue(worker.tick(self.wb))
            self.assertEqual(send.call_count,10)
            self.assertTrue(all(c.args[0]["url"].endswith("Babcdefgh") for c in send.call_args_list[5:]))
            self.assertTrue(worker.tick(self.wb))
            self.assertTrue(worker.tick(self.wb))
            self.assertFalse(worker.tick(self.wb))
            self.assertEqual(send.call_count,24)
            self.assertFalse(worker.tick(self.wb))

    def test_automatic_collection_failure_has_structured_safe_diagnostics(self):
        self.inbox.configure(True)
        candidate={"work_id":1,"platform":"douyin","account_id":1,"next_due":0,"scan_state":"waiting","count_changed":False,"collection_trigger":"sweep"}
        with patch.object(self.inbox,"next_work",return_value=candidate),patch.object(
                self.inbox,"sync",side_effect=RuntimeError("secret customer payload")):
            self.inbox.run(self.wb)
        details=[json.loads(call.args[1]) for call in self.wb.logger.info.call_args_list
                 if call.args and call.args[0]=="detail %s"]
        failure=next(d for d in details if d.get("task")=="comment_collect" and d.get("stage")=="failed")
        self.assertEqual((failure["platform"],failure["account_id"],failure["work_id"]),
                         ("douyin",1,1))
        self.assertIn("elapsed_ms",failure)
        records=[json.loads(call.args[1]) for call in self.wb.logger.error.call_args_list
                 if call.args and call.args[0]=="failure %s"]
        self.assertTrue(records[0]["stack"])
        self.assertNotIn("secret customer payload",json.dumps(details+records))

    def test_comment_and_work_reads_only_exclude_same_account(self):
        from mediahub.account_sync import AccountSync
        sync=self.wb.account_sync=AccountSync(self.path)
        with closing(sync.connect()) as db,db:
            db.execute("INSERT INTO account_sync_run(account_id,platform,trigger,started,status) VALUES(3,'shipinhao','auto',10,'running')")
        self.assertNotEqual(self.inbox.next_work(self.source,2000)["account_id"],3)
        with patch("mediahub.comment_inbox.catalog.call") as call:
            self.assertEqual(self.inbox.sync(self.wb,3)["state"],"busy")
            call.assert_not_called()
        with closing(sync.connect()) as db,db:
            self.assertEqual(db.execute("SELECT count(*) FROM comment_inbox_scan").fetchone()[0],0)
            db.execute("UPDATE account_sync_run SET status='completed'")
        def during_read(*args,**kwargs):
            self.assertEqual(sync.submit(self.wb,3)["status"],"busy")
            self.assertTrue(sync.begin_comment_read(1))
            sync.end_comment_read(1)
            raise RuntimeError("simulated")
        with patch("mediahub.comment_inbox.catalog.call",side_effect=during_read):
            with self.assertRaisesRegex(RuntimeError,"simulated"):
                self.inbox.sync(self.wb,3)
        self.assertFalse(sync.comment_readers)

    def test_older_changed_work_outside_display_limit_has_priority(self):
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO accountwork VALUES(?,?,?,?,?,?,?)",
                [(i,"douyin",1,"new"+str(i),"作品",1,now-i) for i in range(10,260)])
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES(?,?,?,?,?,?)",
                       ("shipinhao",3,"c",now-1,0,"collected"))
        self.assertNotIn(3,{w["work_id"] for w in self.inbox.list(self.source)["works"]})
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],3)
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_inbox_scan SET due=? WHERE item_id='c'",(now+300,))
        self.assertNotEqual(self.inbox.next_work(self.source,now)["work_id"],3)

    def test_recent_unchanged_work_rechecked_without_bypassing_cooldown(self):
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>3")
            db.execute("UPDATE accountwork SET create_time=? WHERE id=3",(now-100,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES(?,?,?,?,?,?)",
                       ("shipinhao",3,"c",now-3600,1,"collected"))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+6*3600)["work_id"],3)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0 WHERE id=3")
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],3)

    def test_comment_pagination_deduplicates_before_limit_and_filters_full_history(self):
        import time
        now=int(time.time())+10
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(?,?,?,?,?,?,?,?,?)",
                [(1000+i,"douyin",0,"same","page"+str(i),"正文","客户",now+i,"") for i in range(205)])
            db.executemany("INSERT INTO commentrecord VALUES(?,?,?,?,?,?,?,?,?)",
                [(2000+i,"douyin",0,"same","page204","正文","客户",now+204,"") for i in range(205)])
        first=self.inbox.list(self.source,platform="douyin",status="pending")
        self.assertEqual(len(first["comments"]),200)
        self.assertTrue(first["has_more"])
        second=self.inbox.list(self.source,platform="douyin",status="pending",offset=200)
        self.assertEqual(len(second["comments"]),5)
        self.assertFalse(second["has_more"])
        self.assertFalse({x["comment_id"] for x in first["comments"]}&{x["comment_id"] for x in second["comments"]})
        self.inbox.mark(self.source,1,"page0",True)
        self.assertEqual([x["comment_id"] for x in self.inbox.list(self.source,status="handled")["comments"]],["page0"])
        self.assertEqual(self.inbox.list(self.source,status="history",platform="douyin")["comments"][0]["comment_id"],"m1")
        for args in ({"offset":-1},{"status":"unknown"}):
            with self.assertRaises(ValueError):
                self.inbox.list(self.source,**args)

    def test_invalid_upstream_comment_response_is_classified_as_task_failure(self):
        with patch("mediahub.comment_inbox.catalog.call",side_effect=ValueError("private upstream body")):
            with self.assertRaisesRegex(RuntimeError,"invalid comment sync response"):
                self.inbox.sync(self.wb,3)

    def test_duplicate_comments_cannot_fill_notification_scan_limit(self):
        from mediahub.comment_notifications import CommentNotifications
        from mediahub.notifications import Notifications
        import time
        now=int(time.time())+60
        n=Notifications()
        n.add("运营群","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="douyin")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-30):
            n.configure_comments("运营群",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.executemany("INSERT INTO commentrecord VALUES(?,?,?,?,?,?,?,?,?)",
                [(100+i,"douyin",0,"same","duplicate","重复记录","客户",now-20,"") for i in range(40)])
            db.execute("INSERT INTO commentrecord VALUES(500,'douyin',0,'same','other','另一条评论','客户',?,'')",(now-10,))
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch(
                "mediahub.comment_notifications.deliver") as send:
            CommentNotifications(self.path).tick(self.wb)
            self.assertEqual(send.call_count,2)
            self.assertTrue(any("另一条评论" in c.args[1] for c in send.call_args_list))

    def test_repeated_empty_reply_only_delays_that_work(self):
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',0,1,'partial')")
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":False,"partial":True,
                    "added":0,"error":"douyin_api_comments:risk_empty_body"}):
            self.assertEqual(self.inbox.sync(self.wb,1),{"state":"partial","next_due":17200})
        with closing(self.inbox.connect()) as db:
            self.assertEqual(db.execute("SELECT seen_count,state FROM comment_inbox_scan").fetchone(),(1,"partial"))
            self.assertEqual(db.execute("SELECT due FROM comment_account_pause").fetchone()[0],10900)

    def test_channels_old_count_gap_is_reconciled_once_after_deferred_deadlines(self):
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>3")
            db.execute("UPDATE accountwork SET comment_count=2")
            db.execute("INSERT INTO commentrecord VALUES(8,'shipinhao',1,'c','external','其他','作者',1002,'')")
            db.execute("INSERT INTO commentrecord VALUES(9,'shipinhao',0,'c','m3','重复','作者',1002,'')")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('shipinhao',3,'c',?,2,'collected')",(now,))
            db.execute("INSERT INTO channel_metadata_review VALUES(3,'c')")
            db.execute("INSERT INTO comment_account_pause VALUES('shipinhao',3,?)",(now+10,))
        self.assertIsNone(self.inbox.next_work(self.source,now-1))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+10)["work_id"],3)
        with patch("mediahub.comment_inbox.time.time",return_value=now+10),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":0,"source":"browser"}):
            self.assertEqual(self.inbox.sync(self.wb,3)["state"],"collected")
        self.assertIsNone(CommentInbox(self.path).next_work(self.source,now+86400))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=3")
        self.assertEqual(self.inbox.next_work(self.source,now+86400)["work_id"],3)

    def test_old_channels_gaps_use_one_due_read_without_notifying(self):
        now=2_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>3")
            db.execute("UPDATE commentrecord SET create_time=0 WHERE id=4")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('shipinhao',3,'c',?,1,'collected')",(now,))
            db.execute("INSERT INTO comment_account_pause VALUES('shipinhao',3,?)",(now+5,))
        self.assertIsNone(self.inbox.next_work(self.source,now-1))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+5)["work_id"],3)
        self.wb.comment_notify_wake=threading.Event()
        with patch("mediahub.comment_inbox.time.time",return_value=now+5),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":0,"repaired":1,"source":"browser"}):
            self.assertEqual(self.inbox.sync(self.wb,3)["state"],"collected")
        self.assertTrue(self.wb.creator_report_version)
        self.assertFalse(self.wb.comment_notify_wake.is_set())
        # A second missing field does not make it loop after restart.
        self.assertIsNone(CommentInbox(self.path).next_work(self.source,now+86400))

    def test_partial_keeps_previous_scan_and_only_wakes_on_inserts(self):
        self.wb.comment_notify_wake=threading.Event()
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',0,1,'collected')")
        for now,added in ((10000,1),(14000,0)):
            self.wb.comment_notify_wake.clear()
            with patch("mediahub.comment_inbox.time.time",return_value=now),patch(
                    "mediahub.comment_inbox.catalog.call",return_value={"ok":False,"partial":True,"added":added}):
                self.assertEqual(self.inbox.sync(self.wb,1),{"state":"partial","next_due":now+3600})
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT seen_count,state FROM comment_inbox_scan").fetchone(),(1,"partial"))
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause").fetchone()[0],now+900)
            self.assertEqual(self.wb.comment_notify_wake.is_set(),bool(added))

    def test_stop_before_comment_dispatch_does_not_consume_slot(self):
        self.inbox.configure(True)
        def status(**kwargs):
            if self.wb.upstream_status.status.call_count==2:
                self.wb.stop_event.set()
            return {"ready":True}
        self.wb.upstream_status.status.side_effect=status
        with patch("mediahub.comment_inbox.catalog.call") as post:
            self.inbox.run(self.wb)
            post.assert_not_called()
        self.assertTrue(self.wb.stop_event.is_set())
        with closing(self.inbox.connect()) as db:
            for table in ("comment_account_pause","comment_inbox_scan"):
                self.assertFalse(db.execute("SELECT * FROM "+table).fetchall())

    def test_closed_read_schedules_a_single_scoped_recheck_after_restart(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from mediahub.catalog import upstream_error_reason
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
        route="POST /api/account-works/1/comments/sync"
        def error(kind):
            body={"detail":"抓评论失败:打开作品页失败: "+kind+"('Mouse.move: private')(详情见服务端控制台日志)"}
            exc=HTTPError("http://127.0.0.1",400,"failed",{},BytesIO(json.dumps(body).encode()))
            exc.creatorhub_route=route
            exc.creatorhub_reason=upstream_error_reason(exc)
            return exc
        self.assertEqual(error("TimeoutError").creatorhub_reason,"作品页打开或加载失败")
        closed=error("TargetClosedError")
        self.assertNotIn("private",closed.creatorhub_reason)
        self.inbox.configure(True)
        with patch("mediahub.comment_inbox.time.time",return_value=10000) as now,patch(
                "mediahub.comment_inbox.catalog.call",side_effect=closed) as call:
            self.assertEqual(self.inbox.sync(self.wb,1),{"state":"deferred","next_due":10300})
            restored=CommentInbox(self.path)
            self.assertIsNone(restored.next_work(self.source,10299))
            self.assertEqual(restored.next_work(self.source,10300)["work_id"],1)
            now.return_value=10300
            restored.run(self.wb)
            self.assertEqual(call.call_count,2)
            self.assertIsNone(restored.next_work(self.source,13899))
            self.assertEqual(restored.next_work(self.source,13900)["work_id"],1)

    def test_interrupted_recheck_keeps_zero_count_work_after_429_or_timeout(self):
        from urllib.error import HTTPError
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
        for error in (HTTPError("http://127.0.0.1",429,"limited",{},None),TimeoutError()):
            with closing(self.inbox.connect()) as db,db:
                db.execute("INSERT OR REPLACE INTO comment_inbox_scan VALUES('douyin',1,'same',10000,0,'interrupted')")
            with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                    "mediahub.comment_inbox.catalog.call",side_effect=error),self.assertRaises(type(error)):
                self.inbox.sync(self.wb,1)
            self.assertIsNone(self.inbox.next_work(self.source,13599))
            self.assertEqual(CommentInbox(self.path).next_work(self.source,13600)["work_id"],1)

    def test_partial_browser_close_survives_pacing_before_successful_recheck(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
        self.wb.comment_notify_wake=Mock()
        responses=[dict(ok=True,source="browser_fallback",added=1,error="打开作品页失败: TargetClosedError('closed')"),
                   dict(ok=True,skipped=True,reason="kind_gap",retry_after_seconds=600),
                   dict(ok=True,source="browser",added=0)]
        with patch("mediahub.comment_inbox.time.time",return_value=10000) as now,patch(
                "mediahub.comment_inbox.catalog.call",side_effect=responses):
            self.assertEqual(self.inbox.sync(self.wb,1),{"state":"partial","next_due":10300})
            self.inbox.configure(True)
            now.return_value=10300
            CommentInbox(self.path).run(self.wb)
            self.assertIsNone(self.inbox.next_work(self.source,10899))
            self.assertEqual(self.inbox.next_work(self.source,10900)["work_id"],1)
            now.return_value=10900
            CommentInbox(self.path).run(self.wb)
            self.assertIsNone(self.inbox.next_work(self.source,12000))
            self.wb.comment_notify_wake.set.assert_called_once()

    def test_partial_with_zero_catalog_count_is_eligible_after_cooldown(self):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":False,"partial":True,"added":1}):
            self.inbox.sync(self.wb,1)
        self.assertIsNone(self.inbox.next_work(self.source,13599))
        self.assertEqual(self.inbox.next_work(self.source,13601)["work_id"],1)

    def test_sync_wakes_delivery_only_for_confirmed_new_comments(self):
        self.wb.comment_notify_wake=threading.Event()
        with patch("mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":0}):
            self.inbox.sync(self.wb,1)
        self.assertFalse(self.wb.comment_notify_wake.is_set())
        with patch("mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":1}):
            self.inbox.sync(self.wb,2)
        self.assertTrue(self.wb.comment_notify_wake.is_set())
        self.wb.comment_notify_wake.clear()
        with patch("mediahub.comment_inbox.catalog.call",side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.inbox.sync(self.wb,3)
        self.assertFalse(self.wb.comment_notify_wake.is_set())

    def test_channels_comment_http400_pauses_account_not_other_accounts(self):
        from urllib.error import HTTPError
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch(
                "mediahub.comment_inbox.catalog.call",side_effect=HTTPError(
                    "http://127.0.0.1",400,"failed",{},None)):
            with self.assertRaises(HTTPError):
                self.inbox.sync(self.wb,3)
        with closing(self.inbox.connect()) as db:
            self.assertEqual(db.execute("SELECT platform,account_id,due FROM comment_account_pause").fetchone(),
                             ("shipinhao",3,10900))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO accountwork VALUES(9,'shipinhao',3,'other','新作品',10,9999)")
        restored=CommentInbox(self.path)
        self.assertNotEqual(restored.next_work(self.source,10001)["account_id"],3)
        self.assertEqual(restored.next_work(self.source,10901)["work_id"],9)

    def test_isolated_work_failure_does_not_block_unrelated_works(self):
        from urllib.error import HTTPError
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO accountwork VALUES(9,'shipinhao',3,'other','新作品',10,9999)")
        for work,now,expected in [(3,10000,10300),(9,10301,11201),(1,10305,10605)]:
            error=HTTPError("http://127.0.0.1",400,"failed",{},None)
            error.creatorhub_route=f"POST /api/account-works/{work}/comments/sync"
            error.creatorhub_reason=("抖音作品页未收到可核实的评论列表，请检查登录和评论区加载情况"
                                      if work==1 else "视频号评论按钮缺少明确作品标识")
            with patch("mediahub.comment_inbox.time.time",return_value=now),patch(
                    "mediahub.comment_inbox.catalog.call",side_effect=error),self.assertRaises(HTTPError):
                self.inbox.sync(self.wb,work)
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=?",
                                             (1 if work==1 else 3,)).fetchone()[0],expected)
                self.assertIn((now+3600,None,"unverified"),list(db.execute(
                    "SELECT due,seen_count,state FROM comment_inbox_scan")))
            if work==3:
                self.assertEqual(CommentInbox(self.path).next_work(self.source,10301)["work_id"],9)

    def test_channels_first_page_retry_keeps_account_and_work_deadlines(self):
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
            db.executemany("INSERT INTO accountwork VALUES(?,'shipinhao',3,?,'',?,?)",
                           [(i,"v"+str(i),int(i in (10,73,74)),now-100+i) for i in range(10,75)])
        with closing(self.inbox.connect()) as db,db:
            db.executemany("INSERT INTO comment_inbox_scan VALUES('shipinhao',3,?,?,NULL,'unverified')",
                           [("v10",now-5000),("v73",now-300),("v74",now+120)])
            for item in ("v73","v74"):
                db.execute("INSERT INTO comment_read_retry VALUES('shipinhao',3,'work',?,'unverified_entry',1,?,?,1)",
                           (item,now-4000,item))
            db.execute("INSERT INTO comment_account_pause VALUES('shipinhao',3,?)",(now+30,))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+31)["work_id"],73)
        self.assertEqual(self.inbox.next_work(self.source,now+121)["work_id"],74)
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_read_retry SET level=2")
        self.assertEqual(self.inbox.next_work(self.source,now+121)["work_id"],10)

    def test_recent_retry_yields_to_history_without_changing_any_deadline(self):
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
            db.execute("INSERT INTO douyinaccount VALUES(5,'kuaishou','','快手','active')")
        for platform,account,level in (("shipinhao",3,3),("kuaishou",5,1)):
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("DELETE FROM accountwork")
                db.executemany("INSERT INTO accountwork VALUES(?,?,?,?,?,1,?)",
                    [(6,platform,account,"prior","",now-12*86400),(7,platform,account,"old","",now-10*86400),
                     (8,platform,account,"recent","",now-86400)])
            with closing(self.inbox.connect()) as db,db:
                db.executemany("INSERT INTO comment_inbox_scan VALUES(?,?,?,?,NULL,'unverified')",
                    [(platform,account,"prior",now+200),(platform,account,"old",now-5000),
                     (platform,account,"recent",now+40)])
                db.execute("INSERT INTO comment_read_retry VALUES(?,?,'work','recent','unverified_entry',?,?,'recent',1)",
                           (platform,account,level,now-25000))
                db.execute("INSERT INTO comment_read_retry VALUES(?,?,'account','','unverified_entry',4,?,'prior',1)",
                           (platform,account,now-3600))
                db.execute("INSERT INTO comment_account_pause VALUES(?,?,?)",(platform,account,now+20))
            self.assertIsNone(self.inbox.next_work(self.source,now))
            self.assertEqual(self.inbox.next_work(self.source,now+21)["work_id"],7)
            self.assertEqual(self.inbox.next_work(self.source,now+41)["work_id"],8)
            with closing(self.inbox.connect()) as db,db:
                db.execute("UPDATE comment_read_retry SET last_item='recent' WHERE scope='account'")
            self.assertEqual(self.inbox.next_work(self.source,now+41)["work_id"],7)

    def test_channels_scheduler_persists_repeated_scope_failures_between_works(self):
        from urllib.error import HTTPError
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
            db.executemany("INSERT INTO accountwork VALUES(?,'shipinhao',3,?,'',2,?)",
                           [(i,"work-"+str(i),now-100+i) for i in range(10,20)])
        self.inbox.configure(True)
        attempted=[]
        def fail(port,path,**kwargs):
            attempted.append(int(path.split("/")[3]))
            error=HTTPError("http://127.0.0.1",400,"failed",{},None)
            error.creatorhub_route="POST "+path
            error.creatorhub_reason="视频号评论按钮缺少明确作品标识"
            raise error
        with patch("mediahub.comment_inbox.time.time") as clock,patch("mediahub.comment_inbox.catalog.call",side_effect=fail) as read:
            for index,delay in enumerate((300,900,1800,3600,3600,3600,3600,3600),1):
                clock.return_value=now
                inbox=CommentInbox(self.path)
                inbox.run(self.wb)
                inbox.run(self.wb)
                self.assertEqual(read.call_count,index)
                with closing(inbox.connect()) as db:
                    self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=3").fetchone()[0],now+delay)
                self.assertIsNone(inbox.next_work(self.source,now+delay-1))
                now+=delay
            self.assertEqual(len(set(attempted)),8)
            self.assertEqual(self.wb.logger.error.call_count,8)
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("INSERT INTO accountwork VALUES(30,'shipinhao',4,'separate','',1,?)",(now-1,))
            self.assertEqual(inbox.next_work(self.source,now-1)["account_id"],4)
            clock.return_value=now
            read.side_effect=None
            read.return_value={"ok":True,"added":0}
            self.assertEqual(inbox.sync(self.wb,attempted[-1])["state"],"collected")
            read.side_effect=fail
            clock.return_value=now+300
            with self.assertRaises(HTTPError):
                inbox.sync(self.wb,10)
            with closing(inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=3").fetchone()[0],now+600)

    def test_first_empty_history_does_not_restart_cooling_when_account_pause_expires(self):
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>1")
            db.execute("UPDATE accountwork SET comment_count=32,create_time=?",(now-180*86400,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',?,30,'partial')",(now-3600,))
            db.execute("INSERT INTO comment_read_retry VALUES('douyin',1,'work','same','empty_reply',1,?,'same',32)",(now-7200,))
        restarted=CommentInbox(self.path)
        self.assertIsNone(restarted.next_work(self.source,now))
        self.assertIsNone(restarted.next_work(self.source,now+3*86400))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=31")
        self.assertIsNone(restarted.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=33")
        self.assertEqual(restarted.next_work(self.source,now)["work_id"],1)

    def test_alternating_empty_works_leave_new_comments_and_other_accounts_eligible(self):
        from mediahub.interaction_probe import InteractionProbe
        InteractionProbe(self.path)
        now=2_000_000_000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>1")
            db.execute("INSERT INTO douyinaccount VALUES(9,'douyin','其他','','active')")
            db.executemany("INSERT INTO accountwork VALUES(?,'douyin',?,?,'',?,100)",
                           [(8,1,"other-a",2),(9,1,"other-b",2),(10,9,"separate",0),(11,1,"fresh",0)])
        with closing(self.inbox.connect()) as db,db:
            for idx,item in enumerate(("same","other-a","other-b")):
                db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,?,0,2,'partial')",(item,))
                db.execute("INSERT INTO comment_read_retry VALUES('douyin',1,'work',?,'empty_reply',?,?,?,2)",
                           (item,4 if idx<2 else 1,now-3600*(2-idx),item))
        # Old works already require new evidence after the first empty
        # response. Exercise the separate account backoff on a recent one.
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET create_time=? WHERE item_id='other-b'",(now-86400,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],9)
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_read_retry SET level=2 WHERE identity='other-b'")
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'fourth',0,2,'partial')")
            db.execute("INSERT INTO comment_read_retry VALUES('douyin',1,'work','fourth','empty_reply',1,?,'fourth',2)",(now-3600,))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO accountwork VALUES(12,'douyin',1,'fourth','',2,100)")
        inbox=CommentInbox(self.path)
        self.assertIsNone(inbox.next_work(self.source,now+14399))
        self.assertIsNotNone(inbox.next_work(self.source,now+14400))
        with closing(sqlite3.connect(self.source)) as db,db:
            for work in (10,11,1,12):
                db.execute("UPDATE accountwork SET comment_count=comment_count+1 WHERE id=?",(work,))
                db.commit()
                self.assertEqual(inbox.next_work(self.source,now+3600)["work_id"],work)
                db.execute("UPDATE accountwork SET comment_count=comment_count-1 WHERE id=?",(work,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("""INSERT INTO interaction_event(platform,account_id,event_id,category,event_time,actor,title,
                body,note_id,note_title,comment_id) VALUES('douyin',1,'new','mentions',?,'','评论','新','same','','new')""",(now+2,))
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+20,))
        self.assertIsNone(inbox.next_work(self.source,now+15))
        self.assertEqual(inbox.next_work(self.source,now+20)["work_id"],1)
        with closing(self.inbox.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM comment_inbox_scan WHERE state='partial' AND due=0").fetchone()[0],4)

    def test_stalled_replies_back_off_per_work_without_hiding_new_comments(self):
        from mediahub.interaction_probe import InteractionProbe
        now=2_000_000_000
        InteractionProbe(self.path)
        self.wb.comment_notify_wake=Mock()
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0 WHERE id<>1")
            db.execute("INSERT INTO accountwork VALUES(9,'douyin',1,'fresh-work','',0,?)",(now,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'same',0,1,'collected')")
        empty={"partial":True,"added":0,"fetched":0,"error":"douyin_api_comments:risk_empty_body"}
        with patch("mediahub.comment_inbox.time.time") as clock,patch("mediahub.comment_inbox.catalog.call",return_value=empty) as read:
            for index,delay in enumerate((3600,7200,14400,21600,21600,21600,21600),1):
                clock.return_value=now
                inbox=CommentInbox(self.path)
                self.assertEqual(inbox.sync(self.wb,1),{"state":"partial","next_due":now+delay})
                clock.return_value=now+delay-1
                self.assertEqual(inbox.sync(self.wb,1)["state"],"deferred")
                self.assertEqual(read.call_count,index)
                with closing(inbox.connect()) as db:
                    self.assertEqual(db.execute("SELECT state,seen_count FROM comment_inbox_scan WHERE account_id=1").fetchone(),("partial",1))
                    self.assertEqual(db.execute("SELECT due FROM comment_account_pause WHERE account_id=1").fetchone()[0],now+900)
                now+=delay
            self.wb.comment_notify_wake.set.assert_not_called()
            ready=now-delay+901
            with closing(inbox.connect()) as db,db:
                db.execute("""INSERT INTO interaction_event(platform,account_id,event_id,category,event_time,actor,title,
                    body,note_id,note_title,comment_id) VALUES('douyin',1,'fresh','mentions',?,'','评论','新评论','fresh-work','','new')""",(ready,))
            self.assertEqual(inbox.next_work(self.source,ready)["work_id"],9)
            self.assertEqual(inbox.list(self.source,"douyin",status="pending")["comments"][0]["comment_id"],"new")
            clock.return_value=now
            read.return_value={"partial":True,"added":1}
            self.assertEqual(inbox.sync(self.wb,1)["state"],"partial")
            self.wb.comment_notify_wake.set.assert_called_once()
            clock.return_value=now+3600
            read.return_value=empty
            self.assertEqual(inbox.sync(self.wb,1)["next_due"],now+7200)

    def test_manual_reads_preserve_platform_hold_and_longer_native_deadline(self):
        self.wb.account_sync=Mock()
        self.wb.account_sync.begin_comment_read.return_value=True
        self.wb.account_sync.cooldowns.return_value={1:{"platform":"douyin","manual":True,"until":None}}
        with patch("mediahub.comment_inbox.time.time",return_value=10000),patch("mediahub.comment_inbox.catalog.call") as read:
            self.assertEqual(self.inbox.sync(self.wb,1)["reason"],"manual_review_required")
            read.assert_not_called()
            with closing(self.inbox.connect()) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM comment_inbox_scan").fetchone())
            self.wb.account_sync.cooldowns.return_value={}
            read.return_value={"partial":True,"added":0,"error":"douyin_api_comments:risk_empty_body",
                               "retry_after_seconds":100000}
            self.assertEqual(self.inbox.sync(self.wb,1),{"state":"partial","next_due":110000})
            with closing(self.inbox.connect()) as db:
                self.assertEqual(db.execute("SELECT due FROM comment_account_pause").fetchone()[0],110000)

    def test_comment_error_reason_is_allowlisted_and_route_scoped(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from mediahub.catalog import upstream_error_reason
        def exc(reason,route):
            error=HTTPError("http://127.0.0.1",400,"failed",{},
                            BytesIO(json.dumps({"detail":reason}).encode()))
            error.creatorhub_route=route
            return error
        route="POST /api/account-works/3/comments/sync"
        for code in ("no_response","decode_failed","secret"):
            actual=exc("抓评论失败:未拦截到评论("+code+")(详情见服务端控制台日志)",route)
            self.assertIn("未收到可核实",upstream_error_reason(actual))
            self.assertEqual(getattr(actual,"creatorhub_comment_failure",None),None if code=="secret" else code)
        self.assertEqual(upstream_error_reason(exc("抓评论失败:打开作品页失败: secret",route)),"作品页打开或加载失败")
        conflict=exc("Exact reply requires configured Douyin API mode","POST /api/mediahub/exact-comment-reply")
        conflict.code=409
        self.assertIn("抖音 API",upstream_error_reason(conflict))
        self.assertEqual(upstream_error_reason(exc("Exact reply requires configured Douyin API mode",route)),"")
        self.assertEqual(upstream_error_reason(exc("抓评论失败:未拦截到评论响应 secret",route)),
                         "未捕获评论接口响应")
        self.assertEqual(upstream_error_reason(exc("抓评论失败:视频号评论入口缺少明确作品标识 secret",route)),
                         "视频号评论按钮缺少明确作品标识")
        self.assertEqual(upstream_error_reason(exc("抓评论失败:视频号评论入口存在多个候选按钮 secret",route)),
                         "视频号评论入口存在多个候选按钮")
        self.assertEqual(upstream_error_reason(exc("抓评论失败:secret",route)),
                         "上游评论采集失败（未识别的原因）")
        self.assertEqual(upstream_error_reason(exc("抓评论失败:secret","POST /api/dm")),"")

    def test_old_work_uses_local_history_and_complete_notices_before_requesting_replies(self):
        from mediahub.interaction_probe import InteractionProbe
        now=2_000_000_000
        InteractionProbe(self.path)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>1")
            db.execute("UPDATE accountwork SET item_id='77',comment_count=1")
            db.execute("UPDATE commentrecord SET aweme_id='77' WHERE platform='douyin'")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'77',?,1,'collected')",(now-5000,))
            for event,cid,actor in (("one","99","客户"),("duplicate","99","客户")):
                db.execute("""INSERT INTO interaction_event(platform,account_id,event_id,category,event_time,actor,title,
                    body,note_id,note_title,comment_id) VALUES('douyin',1,?,'mentions',?,?,'评论','咨询','77','',?)""",
                    (event,now-1000,actor,cid))
        self.assertIsNone(self.inbox.next_work(self.source,now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=2")
        self.assertIsNone(self.inbox.next_work(self.source,now))
        # Duplicates and monitored comments cannot cover a third comment.
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=3")
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=2,create_time=?",(now-86400,))
        self.assertEqual(self.inbox.next_work(self.source,now)["work_id"],1)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET create_time=100")
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE interaction_event SET comment_id='' WHERE event_id='duplicate'")
        self.assertEqual(self.inbox.next_work(self.source,now)["collection_trigger"],"notice")
        with closing(self.inbox.connect()) as db,db:
            db.execute("DELETE FROM interaction_event WHERE comment_id=''")
            db.execute("UPDATE interaction_event SET account_id=4")
        self.assertEqual(self.inbox.next_work(self.source,now)["collection_trigger"],"growth")

    def test_late_notice_survives_prior_scan_and_keeps_first_arrival(self):
        import time
        from mediahub.interaction_probe import InteractionProbe,douyin_events,save_observation
        now=int(time.time())
        probe=InteractionProbe(self.path)
        probe.configure(True,douyin_auto=True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
            db.execute("UPDATE accountwork SET item_id='77' WHERE id=1")
            db.execute("ALTER TABLE commentrecord ADD COLUMN created_at TEXT")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'77',?,0,'collected')",(now-60,))
        def receive(nid,stamp):
            payload=[{"nid":nid,"create_time":now-1200,"aweme_id":"77",
                "comment":{"comment":{"user":{"nickname":"测试客户"},"cid":"55","text":"咨询"}}}]
            with patch("mediahub.interaction_probe.time.time",return_value=stamp):
                self.assertTrue(save_observation(self.path,"douyin",1,"notifications",200,
                                               "notice_list_v2",1,douyin_events(payload,stamp)))
        receive(1,now-30)
        self.assertEqual(self.inbox.next_work(self.source,now)["collection_trigger"],"notice")
        with closing(self.inbox.connect()) as db,db:
            db.execute("UPDATE comment_inbox_scan SET due=?",(now+300,))
        receive(1,now+10)
        self.assertIsNone(self.inbox.next_work(self.source,now+301))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("""INSERT INTO commentrecord VALUES(50,'douyin',0,'77','55','咨询','测试客户',?,
                '',datetime(?,'unixepoch'))""",(now-1200,now-4))
        # Even a second envelope with a different notification ID must not
        # trigger another read of an already stored, exact comment.
        receive(2,now)
        self.assertIsNone(self.inbox.next_work(self.source,now+301))
        accounts=[{"platform":"douyin","id":1,"status":"active","nickname":"测试账号"}]
        with patch("mediahub.catalog.accounts",return_value=accounts):
            rows=probe.list(self.source,"douyin","1","comments",timeline=True)["rows"]
        row,=[r for r in rows if r["comment_id"]=="55"]
        self.assertEqual((row["event_time"],row["received_at"],row["stored_at"]),(now-1200,now-30,now-4))

    def test_douyin_comment_centres_deliver_before_scan_and_claim_once(self):
        import time
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        from mediahub.interaction_probe import InteractionProbe,douyin_events,save_observation
        now=int(time.time())
        probe=InteractionProbe(self.path)
        probe.configure(True,douyin_auto=True)
        notifications=self.wb.notifications=Notifications()
        notifications.add("评论","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh")
        with patch("mediahub.notifications.time.time",return_value=now-60):
            notifications.configure_comments("评论",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET item_id='77',comment_count=0 WHERE id=1")
        def event(key,cid):
            return {"nid":key,"create_time":now-10,"aweme_id":"77",
                    "comment":{"comment":{"user":{"nickname":"客户"},"cid":cid,"text":"问题"+cid}}}
        rows=[event(1,"55"),event(2,"55"),event(3,"56"),event(4,"57"),event(5,"0")]
        for owner,payload in ((1,rows),(6,[event(6,"58")])):
            self.assertTrue(save_observation(self.path,"douyin",owner,"notifications",200,
                                           "notice_list_v2",len(payload),douyin_events(payload,now)))
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_deleted VALUES('douyin',1,'77','56','platform')")
            db.execute("UPDATE interaction_event SET handled_at=? WHERE comment_id='57'",(now,))
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+1800,))
        with closing(self.inbox.connect()) as db,db:
            db.execute("DELETE FROM comment_account_pause")
            db.execute("INSERT INTO comment_inbox_scan VALUES('douyin',1,'77',?,0,'collected')",(now-500,))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE accountwork SET comment_count=0")
        # A partial notice has no actionable ID and still needs a read.
        self.assertEqual(self.inbox.next_work(self.source,now)["collection_trigger"],"notice")
        with closing(self.inbox.connect()) as db,db:
            db.execute("DELETE FROM interaction_event WHERE comment_id=''")
        self.assertIsNone(self.inbox.next_work(self.source,now))
        self.assertEqual(self.inbox.next_work(self.source,now+900)["collection_trigger"],"notice")
        with closing(self.inbox.connect()) as db,db:
            db.execute("INSERT INTO comment_account_pause VALUES('douyin',1,?)",(now+1800,))
        with patch("mediahub.comment_notifications.deliver") as send,patch("mediahub.comment_inbox.catalog.call") as request:
            CommentNotifications(self.path).tick(self.wb)
            send.assert_called_once()
            self.assertIn("问题55",send.call_args.args[1])
            self.assertIn('"source":"native"',str(self.wb.logger.info.call_args_list))
            request.assert_not_called()
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("INSERT INTO commentrecord VALUES(50,'douyin',0,'77','55','补录','客户',?,'')",(now-14,))
            CommentNotifications(self.path).tick(self.wb)
            send.assert_called_once()

    def test_only_targeted_douyin_followup_uses_short_gap_after_success(self):
        from mediahub.account_sync import AccountSync,NOTICE_GAP
        self.wb.account_sync=sync=AccountSync(self.path)
        now=1800000000
        with closing(sync.connect()) as db,db:
            db.execute("""INSERT INTO account_sync_run(account_id,platform,trigger,started,status,finished)
                VALUES(1,'douyin','auto',?,'completed',?)""",(now-45,now))
        with patch("mediahub.comment_inbox.time.time",return_value=now+NOTICE_GAP-1) as clock,patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":0}) as request:
            def attempt(origin):
                return self.inbox.sync(self.wb,1,origin=origin)["state"]
            self.assertEqual(attempt("growth"),"busy")
            clock.return_value+=1
            for origin in ("recent","sweep","report","resume"):
                self.assertEqual(attempt(origin),"busy")
            with closing(sync.connect()) as db:
                db.isolation_level=None
                for account,status in ((2,"completed"),(1,"failed"),(1,"running")):
                    db.execute("UPDATE account_sync_run SET account_id=?,status=?",(account,status))
                    self.assertEqual(attempt("notice"),"busy")
                db.execute("UPDATE account_sync_run SET account_id=1,status='completed'")
                db.execute("INSERT INTO account_sync_plan VALUES(2,'xhs',1,1,?)",(now+90,))
                self.assertEqual(attempt("growth"),"busy")
                db.execute("DELETE FROM account_sync_plan")
            request.assert_not_called()
            self.assertEqual(attempt("growth"),"collected")
            request.assert_called_once()

    def test_sweep_budget_preserves_growth_and_staggers_automatic_video_reads(self):
        from mediahub.account_sync import AccountSync,VIDEO_COMMENT_GAP
        from mediahub.comment_inbox import SWEEP_GAP
        sync=self.wb.account_sync=AccountSync(self.path)
        now=2000000
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("DELETE FROM accountwork WHERE id<>1")
            db.execute("INSERT INTO accountwork VALUES(8,'douyin',1,'second','另一条',2,10)")
        with closing(sync.connect()) as db,db:
            db.execute("INSERT INTO account_sync_plan VALUES(2,'xhs',1,1,?)",(now+60,))
        self.inbox.configure(True)
        with patch("mediahub.comment_inbox.time.time",return_value=now) as clock,patch(
                "mediahub.comment_inbox.catalog.call",return_value={"ok":True,"added":0}) as request:
            self.inbox.run(self.wb)
            request.assert_not_called()
            with closing(sync.connect()) as db,db:
                db.execute("UPDATE account_sync_plan SET due=?",(now+3600,))
                db.execute("INSERT INTO account_sync_run(account_id,platform,trigger,started,status,finished) VALUES(2,'xhs','auto',?,'completed',?)",(now-20,now-10))
            self.inbox.run(self.wb)
            request.assert_not_called()
            clock.return_value=now+VIDEO_COMMENT_GAP
            def checking(*args,**kwargs):
                self.assertEqual(sync.submit(self.wb,2,"report")["status"],"busy")
                return {"ok":True,"added":0}
            request.side_effect=checking
            self.inbox.run(self.wb)
            request.assert_called_once()
            self.assertEqual(sync.submit(self.wb,2,"auto")["status"],"busy")
            self.assertEqual(AccountSync(self.path).submit(self.wb,2,"report")["status"],"busy")
            later=clock.return_value+301
            self.assertIsNone(self.inbox.next_work(self.source,later))
            self.assertEqual(self.inbox.next_work(self.source,clock.return_value+SWEEP_GAP)["work_id"],8)
            with closing(sqlite3.connect(self.source)) as db,db:
                db.execute("UPDATE accountwork SET comment_count=3 WHERE id=1")
            self.assertEqual(self.inbox.next_work(self.source,later)["collection_trigger"],"growth")

    def test_native_xhs_comment_push_is_scoped_and_deduped_with_history(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        from mediahub.interaction_probe import InteractionProbe,save_observation,xhs_events
        import time
        now=int(time.time())
        probe=InteractionProbe(self.path)
        probe.configure(True)
        notifications=Notifications()
        notifications.add("xhs","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="xhs",account="2")
        self.wb.notifications=notifications
        with patch("mediahub.notifications.time.time",return_value=now-60):
            notifications.configure_comments("xhs",True)
        def event(key,comment,note,body):
            return {"id":key,"time":now-10,"title":"评论了你的笔记","userInfo":{"nickname":"客户"},
                    "commentInfo":{"id":comment,"content":body},"itemInfo":{"type":"note_info","id":note}}
        rows=[event("n1","m1","same","来自原生通知"),event("n2","m1","same","重复评论"),
              event("n3","wrong","unowned","其他作品")]
        save_observation(self.path,"xhs",2,"mentions",200,"messageList",3,xhs_events("mentions",{"messageList":rows},now))
        save_observation(self.path,"xhs",1,"mentions",200,"messageList",3,xhs_events("mentions",{"messageList":rows},now))
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id=3",(now-10,))
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch("mediahub.comment_notifications.deliver") as send:
            worker=CommentNotifications(self.path)
            worker.tick(self.wb)
            worker.tick(self.wb)
            send.assert_called_once()
            self.assertIn("来自原生通知",send.call_args.args[1])
            self.assertIn("小红书号",send.call_args.args[1])
            self.assertNotIn("其他作品",send.call_args.args[1])


    def test_historical_comment_webhook_excludes_inactive_accounts(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        import time
        now=int(time.time())+10
        n=Notifications()
        n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-60):
            n.configure_comments("all",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE douyinaccount SET status='inactive' WHERE id=1")
            db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (1,2,3)",(now-10,))
        worker=CommentNotifications(self.path)
        with patch("mediahub.comment_notifications.time.time",return_value=now),patch("mediahub.comment_notifications.deliver") as send:
            worker.tick(self.wb)
            worker.tick(self.wb)
            send.assert_called_once()
            self.assertIn("小红书号",send.call_args.args[1])
            self.assertNotIn("抖音号",send.call_args.args[1])


    def test_comment_rate_limit_retry_persists_and_preserves_deduplication(self):
        from mediahub.notifications import Notifications
        from mediahub.comment_notifications import CommentNotifications
        from urllib.error import HTTPError
        import time
        now=int(time.time())+10
        n=Notifications()
        n.add("all","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="douyin")
        self.wb.notifications=n
        with patch("mediahub.notifications.time.time",return_value=now-60):
            n.configure_comments("all",True)
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("UPDATE commentrecord SET create_time=? WHERE id IN (1,2)",(now-10,))
        rejection=HTTPError("https://example.invalid",429,"rate limited",{"Retry-After":"90"},None)
        with patch("mediahub.comment_notifications.deliver",side_effect=[rejection,None]) as send:
            with patch("mediahub.comment_notifications.time.time",return_value=now):
                worker=CommentNotifications(self.path)
                worker.tick(self.wb)
                worker.tick(self.wb)
                self.assertEqual(worker.history()["retry"],1)
                self.assertEqual(send.call_count,1)
            with patch("mediahub.comment_notifications.time.time",return_value=now+89):
                CommentNotifications(self.path).tick(self.wb)
                self.assertEqual(send.call_count,1)
            with patch("mediahub.comment_notifications.time.time",return_value=now+90):
                worker=CommentNotifications(self.path)
                worker.tick(self.wb)
                worker.tick(self.wb)
                self.assertEqual(send.call_count,2)
                self.assertEqual(worker.history()["sent"],1)
                self.assertEqual(worker.history()["retry"],0)
                self.assertEqual(worker.history()["rows"][0]["attempts"],2)
