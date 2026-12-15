import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from mediahub.interaction_probe import InteractionProbe,classify,describe,save_observation

class InteractionProbeTest(unittest.TestCase):
    def test_endpoint_is_exact_first_party(self):
        self.assertEqual(classify("douyin","https://www.douyin.com/aweme/v1/web/notice/?x=secret"),"notifications")
        self.assertEqual(classify("xhs","https://edith.xiaohongshu.com/api/sns/web/v1/you/mentions"),"mentions")
        for url in ("https://www.douyin.com.evil/aweme/v1/web/notice/",
                    "https://www.douyin.com/aweme/v1/web/notice/del/",
                    "http://www.douyin.com/aweme/v1/web/notice/"):
            self.assertIsNone(classify("douyin",url))

    def test_schema_distinguishes_missing_and_empty(self):
        self.assertEqual(describe({"status_code":0,"notice_list":[]}),("notice_list",0))
        self.assertEqual(describe({"status_code":0,"notice_list":[],"notice_list_v2":[{"unknown":"private"}]}),("notice_list_v2",1))
        self.assertEqual(describe({"success":True,"data":{"message_list":[{"content":"private"}]}}),("message_list",1))
        self.assertEqual(describe({"code":0,"data":{}}),("unknown",None))
        self.assertEqual(describe({"status_code":5,"notice_list":[]}),("rejected",None))

    def test_opt_in_and_low_volume_no_payload_logging(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            logger=Mock()
            self.assertEqual(probe.configure(False),{"enabled":False})
            save_observation(path,"xhs",5,"mentions",200,"message_list",1)
            probe.tick(logger)
            logger.info.assert_not_called()
            self.assertEqual(probe.configure(True),{"enabled":True})
            save_observation(path,"xhs",5,"mentions",200,"message_list",1)
            probe.next_tick=0
            probe.tick(logger)
            self.assertEqual(json.loads(logger.info.call_args.args[1])["rows_count"],1)
            probe.next_tick=0
            probe.tick(logger)
            logger.info.assert_called_once()

    def test_xhs_normalization_and_deduplication(self):
        import time
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        row={"id":"n1","type":"comment/item","title":"评论了你的笔记","time":now,
             "userInfo":{"nickname":"甲","xsecToken":"SECRET"},
             "commentInfo":{"id":"c1","content":"你好","illegalInfo":{"illegalStatus":"NORMAL"}},
             "itemInfo":{"id":"f1","type":"note_info","content":"作品","xsecToken":"SECRET"}}
        payload={"success":True,"code":0,"data":{"messageList":[row,row,{**row,"id":"n2","time":now-40*86400},
            {**row,"id":"n3","commentInfo":{"content":"不可见","illegalInfo":{"illegalStatus":"NOT_NORMAL"}}}]}}
        events=xhs_events("mentions",payload,now)
        self.assertEqual(len(events),1)
        self.assertNotIn("SECRET",str(events))
        self.assertEqual(events[0][5],"你好")
        self.assertEqual(events[0][-1],"c1")
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            for account in (5,5,6):
                save_observation(path,"xhs",account,"mentions",200,"messageList",1,events)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM interaction_event").fetchone()[0],2)

    def test_interaction_config_independent_of_history_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("CREATE TABLE comment_inbox_config(id INTEGER PRIMARY KEY,enabled INTEGER)")
                db.execute("INSERT INTO comment_inbox_config VALUES(1,1)")
            save_observation(path,"xhs",5,"mentions",200,"messageList",1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM interaction_probe").fetchone()[0],0)
            probe.configure(True)
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("UPDATE comment_inbox_config SET enabled=0")
            save_observation(path,"xhs",5,"mentions",200,"messageList",1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM interaction_probe").fetchone()[0],1)
            self.assertEqual(InteractionProbe(path).configure(False),{"enabled":False})
            with self.assertRaises(ValueError):
                probe.configure("true")

    def test_mark_is_local_and_scoped(self):
        import time
        from unittest.mock import patch
        from mediahub.comment_inbox import CommentInbox
        from mediahub.interaction_probe import xhs_events
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            CommentInbox(path)
            probe=InteractionProbe(path)
            probe.configure(True)
            now=int(time.time())
            events=xhs_events("mentions",{"messageList":[{"id":"n","time":now,"title":"评论",
                "commentInfo":{"id":"c","content":"正文"},"itemInfo":{"id":"work","type":"note_info"}}]},now)
            save_observation(path,"xhs",5,"mentions",200,"messageList",1,events)
            with patch("mediahub.catalog.accounts",return_value=[{"id":5,"platform":"xhs","status":"active"}]):
                self.assertEqual(probe.list(None)["pending"],1)
                with self.assertRaises(ValueError):
                    probe.mark(None,"xhs",6,"n",True)
                self.assertEqual(probe.mark(None,"xhs",5,"n",True),{"handled":True})
                self.assertEqual(probe.list(None)["pending"],0)
                self.assertEqual(probe.mark(None,"xhs",5,"n",False),{"handled":False})
                self.assertEqual(probe.list(None)["pending"],1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM comment_inbox_handled").fetchone()[0],0)

    def test_new_event_wakes_delivery_even_if_list_length_unchanged(self):
        import time
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            logger=Mock()
            for key in ("a","b"):
                rows=xhs_events("connections",{"messageList":[{"id":key,"time":now,"title":"关注了你"}]},now)
                save_observation(path,"xhs",5,"connections",200,"messageList",1,rows)
                probe.next_tick=0
                self.assertTrue(probe.tick(logger))
            probe.next_tick=0
            self.assertFalse(probe.tick(logger))

    def test_optional_interaction_delivery_opt_in_scope_and_uncertain_dedup(self):
        import time,threading
        from types import SimpleNamespace
        from unittest.mock import patch,Mock
        from mediahub.notifications import Notifications
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            n=Notifications()
            n.add("bot","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="xhs",account="5")
            wb=SimpleNamespace(notifications=n,source=None,stop_event=threading.Event(),logger=Mock())
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.configure_interaction("bot","likes",True)
            for account in (5,6):
                for category in ("likes","connections"):
                    events=xhs_events(category,{"messageList":[{"id":category,"time":now-1,"title":"互动"}]},now)
                    save_observation(path,"xhs",account,category,200,"messageList",1,events)
            with patch("mediahub.catalog.accounts",return_value=[{"id":5,"platform":"xhs","status":"active","nickname":"账号甲"},{"id":6,"platform":"xhs","status":"active"}]),patch("mediahub.notifications.deliver",side_effect=TimeoutError) as send:
                probe.deliver_optional(wb)
                probe.deliver_optional(wb)
                send.assert_called_once()
                self.assertIn("账号甲",send.call_args.args[1])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT state FROM interaction_delivery").fetchall(),[("uncertain",)])

    def test_resident_page_state_without_navigation_or_http_status(self):
        import asyncio,time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from mediahub.interaction_probe import sample_resident,notification_page
        now=int(time.time())
        self.assertFalse(notification_page("https://www.xiaohongshu.com.evil/notification"))
        self.assertFalse(notification_page("https://www.xiaohongshu.com/explore"))
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            page=Mock()
            page.url="https://www.xiaohongshu.com/notification"
            page.is_closed.return_value=False
            page.evaluate=AsyncMock(return_value={"connections":{"messageList":[
                {"id":"n1","time":now,"title":"关注了你","user":{"nickname":"甲"}}]}})
            context=SimpleNamespace(pages=[page])
            seen={}
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            page.evaluate.assert_not_awaited()
            probe.configure(True)
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            self.assertEqual(page.evaluate.await_count,2)
            page.goto.assert_not_called()
            page.reload.assert_not_called()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM interaction_event").fetchone()[0],1)
                self.assertEqual(db.execute("SELECT count(*) FROM interaction_probe").fetchone()[0],0)
            probe.configure(False)
            asyncio.run(sample_resident(context,path,5,lambda:True,seen))
            self.assertFalse(seen)

    def test_native_reply_draft_requires_exact_own_work_and_shares_history_draft(self):
        import time
        from unittest.mock import patch
        from mediahub.comment_inbox import CommentInbox
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            CommentInbox(path)
            probe=InteractionProbe(path)
            probe.configure(True)
            rows=xhs_events("mentions",{"messageList":[{"id":"n","time":now,"title":"评论了你的笔记",
                "commentInfo":{"id":"c1","content":"你好"},"itemInfo":{"id":"note","type":"note_info"}}]},now)
            save_observation(path,"xhs",5,"mentions",200,"messageList",1,rows)
            work={"platform":"xhs","account_id":5,"item_id":"note","work_id":7,"title":"作品","account_name":"账号"}
            with patch("mediahub.catalog.rows",return_value=[work]) as lookup:
                result=probe.draft(None,"xhs",5,"n","谢谢")
                self.assertEqual(result["draft"],"谢谢")
                self.assertEqual(result["target"]["comment_id"],"c1")
                self.assertEqual(lookup.call_args.args[-1],("xhs","xhs",5,"note"))
                self.assertEqual(probe.draft(None,"xhs",5,"n")["draft"],"谢谢")
                with self.assertRaises(ValueError):
                    probe.draft(None,"xhs",6,"n","wrong")
            with patch("mediahub.catalog.rows",return_value=[]):
                with self.assertRaises(ValueError):
                    probe.draft(None,"xhs",5,"n","wrong")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT content FROM comment_reply_draft WHERE platform='xhs' AND account_id=5 AND item_id='note' AND comment_id='c1'").fetchone(),("谢谢",))
                self.assertIsNone(db.execute("SELECT handled_at FROM interaction_event").fetchone()[0])


    def test_pagination_and_pending_use_active_account_scope_before_limit(self):
        import time
        from unittest.mock import patch
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            # Inactive accounts have newer events than active ones. The two
            # active accounts also exceed the old global 2000-row limit.
            with closing(sqlite3.connect(path)) as db,db:
                rows=[]
                for account,count,stamp in ((5,1100,now-100),(6,1100,now-100),(99,2000,now-1)):
                    rows.extend(("xhs",account,str(i),"likes",stamp,"","liked","","","",stamp if i==0 else None)
                                for i in range(count))
                db.executemany("""INSERT INTO interaction_event
                    (platform,account_id,event_id,category,event_time,actor,title,body,note_id,note_title,handled_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",rows)
            active=[{"id":i,"platform":"xhs","status":"active"} for i in (5,6)]
            with patch("mediahub.catalog.accounts",return_value=active):
                first=probe.list(None)
                self.assertEqual(len(first["rows"]),100)
                self.assertEqual(first["pending"],2198)
                self.assertTrue(first["has_more"])
                self.assertNotIn(99,[r["account_id"] for r in first["rows"]])
                tail=probe.list(None,offset=2100)
                self.assertEqual(len(tail["rows"]),100)
                self.assertFalse(tail["has_more"])
                self.assertEqual(tail["pending"],2198)
                self.assertEqual(probe.list(None,account="5")["pending"],1099)
                self.assertEqual(probe.list(None,category="mentions")["pending"],0)
                self.assertEqual(probe.list(None,offset=10**30)["offset"],2100)
                pending=probe.list(None,state="pending")
                self.assertEqual((pending["total"],pending["pending"],pending["handled"]),(2198,2198,2))
                self.assertTrue(all(row["handled_at"] is None for row in pending["rows"]))
                handled=probe.list(None,state="handled",offset=100)
                self.assertEqual((handled["total"],handled["offset"],len(handled["rows"])),(2,0,2))
                self.assertTrue(all(row["handled_at"] is not None for row in handled["rows"]))
                self.assertEqual(probe.list(None,account="5",state="handled")["total"],1)
                self.assertEqual(probe.list(None,category="mentions",state="pending",offset=100)["offset"],0)
                with self.assertRaises(ValueError):
                    probe.list(None,state="invalid")
            with patch("mediahub.catalog.accounts",return_value=[]):
                self.assertEqual(probe.list(None)["pending"],0)
                self.assertEqual(probe.list(None)["rows"],[])


    def test_archived_accounts_cannot_starve_active_webhook_route(self):
        import time,threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from mediahub.notifications import Notifications
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            n=Notifications()
            n.add("bot","https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh",platform="xhs")
            with patch("mediahub.notifications.time.time",return_value=now-60):
                n.configure_interaction("bot","likes",True)
            wb=SimpleNamespace(notifications=n,source=None,stop_event=threading.Event(),logger=Mock())
            old=xhs_events("likes",{"messageList":[{"id":str(i),"time":now-30,"title":"旧账号"} for i in range(25)]},now)
            new=xhs_events("likes",{"messageList":[{"id":"new","time":now-1,"title":"新互动"}]},now)
            save_observation(path,"xhs",99,"likes",200,"messageList",len(old),old)
            save_observation(path,"xhs",5,"likes",200,"messageList",1,new)
            with patch("mediahub.catalog.accounts",return_value=[{"id":5,"platform":"xhs","status":"active","nickname":"有效账号"}]),patch("mediahub.notifications.deliver") as send:
                probe.deliver_optional(wb)
                probe.deliver_optional(wb)
                send.assert_called_once()
                self.assertIn("有效账号",send.call_args.args[1])
                self.assertIn("新互动",send.call_args.args[1])
                self.assertNotIn("旧账号",send.call_args.args[1])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT account_id,state FROM interaction_delivery").fetchall(),[(5,"sent")])


    def test_batch_mark_is_atomic_scoped_and_idempotent(self):
        import time
        from unittest.mock import patch
        from mediahub.interaction_probe import xhs_events
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"state.db"
            probe=InteractionProbe(path)
            probe.configure(True)
            rows=xhs_events("likes",{"messageList":[{"id":"a","time":now,"title":"点赞"},
                {"id":"b","time":now,"title":"收藏"}]},now)
            for account in (5,6):
                save_observation(path,"xhs",account,"likes",200,"messageList",2,rows)
            a={"platform":"xhs","account_id":5,"event_id":"a"}
            b={**a,"event_id":"b"}
            active=[{"id":5,"platform":"xhs","status":"active"}]
            with patch("mediahub.catalog.accounts",return_value=active):
                with self.assertRaises(ValueError):
                    probe.mark_batch(None,[a,{**a,"event_id":"z"}],True)
                self.assertEqual(probe.list(None)["pending"],2)
                with self.assertRaises(ValueError):
                    probe.mark_batch(None,[a,{**a,"account_id":6}],True)
                self.assertEqual(probe.mark_batch(None,[a,b,a],True),{"handled":True,"selected":2,"changed":2})
                self.assertEqual(probe.mark_batch(None,[a,b],True)["changed"],0)
                self.assertEqual(probe.list(None)["pending"],0)
                self.assertEqual(probe.mark_batch(None,[a],False)["changed"],1)
                self.assertEqual(probe.list(None)["pending"],1)
                with self.assertRaises(ValueError):
                    probe.mark_batch(None,[a]*101,True)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM interaction_event WHERE account_id=6 AND handled_at IS NOT NULL").fetchone()[0],0)
